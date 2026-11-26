"""API routes for the news sentiment pipeline."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .broker import NY
from .news import GRANULARITY_PRESETS, NewsService, RunParams, align_range, parse_granularity
from .news.store import Article, Run
from .schemas import _symbol


def parse_when(v: str | None, default: datetime | None = None) -> datetime:
    """'2026-01-05' -> NY midnight; '2026-01-05T09:30' -> NY local; aware strings kept."""
    if v in (None, ""):
        if default is None:
            raise ValueError("A date is required")
        return default
    ts = pd.Timestamp(v)
    if ts.tzinfo is None:
        ts = ts.tz_localize(NY)
    return ts.tz_convert("UTC").to_pydatetime()


class NewsRunIn(BaseModel):
    account_id: int
    tickers: list[str] = Field(min_length=1, max_length=500)
    start: str
    end: str | None = None
    granularity: str = "1h"
    scorer: str = "lexicon"

    @field_validator("tickers")
    @classmethod
    def _tickers(cls, v):
        return list(dict.fromkeys(_symbol(t) for t in v))

    @field_validator("granularity")
    @classmethod
    def _gran(cls, v):
        parse_granularity(v)
        return v


def register(app: FastAPI, *, db, get_account, broker_call, engine, news: NewsService) -> None:
    def ctx(s: Session, account_id: int):
        acct = get_account(s, account_id)
        provider = news.provider_for(acct)
        return acct, provider, news.pipeline(provider)

    def tickers_arg(v: str) -> list[str]:
        try:
            out = list(dict.fromkeys(_symbol(t) for t in v.split(",") if t.strip()))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not out:
            raise HTTPException(422, "Give at least one ticker")
        return out[:200]

    def range_args(start: str | None, end: str | None, granularity: str) -> tuple[int, int]:
        try:
            parse_granularity(granularity)
            e = parse_when(end, datetime.now(timezone.utc))
            s = parse_when(start)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return align_range(int(s.timestamp()), int(e.timestamp()), granularity)

    def run_out(r: Run, provider: str) -> dict:
        return {"id": r.id, "provider": provider, "tickers": r.tickers, "start": r.start_ts, "end": r.end_ts,
                "granularity": r.granularity, "scorer": r.scorer, "status": r.status, "stage": r.stage,
                "progress": r.progress, "requests": r.requests, "new_articles": r.new_articles,
                "scored": r.scored, "buckets": r.buckets, "ranges_fetched": len(r.ranges_fetched or []),
                "error": r.error, "created": r.created_ts, "finished": r.finished_ts}

    @app.get("/api/news/scorers")
    def news_scorers():
        news.registry.reload()
        return {"scorers": news.registry.describe(), "errors": news.registry.errors,
                "granularities": GRANULARITY_PRESETS}

    @app.post("/api/news/runs", status_code=202)
    def start_news_run(body: NewsRunIn, s: Session = Depends(db)):
        acct, provider, _ = ctx(s, body.account_id)
        broker = broker_call(engine.broker_for, acct)
        try:
            p = RunParams(body.tickers, parse_when(body.start),
                          parse_when(body.end, datetime.now(timezone.utc)), body.granularity, body.scorer)
            run_id = news.submit(provider, broker, p)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        engine.record(f"News scoring run #{run_id} queued: {', '.join(body.tickers[:6])}"
                      f"{'…' if len(body.tickers) > 6 else ''} at {body.granularity} ({body.scorer})",
                      account_id=acct.id, source="News")
        return {"id": run_id, "provider": provider}

    @app.get("/api/news/runs")
    def list_news_runs(account_id: int, limit: int = 30, s: Session = Depends(db)):
        _, provider, pipe = ctx(s, account_id)
        with pipe.store.sessions() as ns:
            rows = ns.scalars(select(Run).order_by(Run.id.desc()).limit(min(limit, 200))).all()
        return [run_out(r, provider) for r in rows]

    @app.get("/api/news/runs/{run_id}")
    def get_news_run(run_id: int, account_id: int, s: Session = Depends(db)):
        _, provider, pipe = ctx(s, account_id)
        with pipe.store.sessions() as ns:
            r = ns.get(Run, run_id)
        if r is None:
            raise HTTPException(404, "Run not found")
        return run_out(r, provider)

    def scorer_key(key: str) -> str:
        try:
            return news.registry.get(key).storage_key()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/news/series")
    def news_series(account_id: int, tickers: str, granularity: str = "1h", scorer: str = "lexicon",
                    start: str | None = None, end: str | None = None, combine: bool = False,
                    s: Session = Depends(db)):
        _, provider, pipe = ctx(s, account_id)
        ts = tickers_arg(tickers)
        a, b = range_args(start, end, granularity)
        out = pipe.series(ts, scorer_key(scorer), granularity, a, b)
        out.update(provider=provider, start=a, end=b, granularity=granularity)
        if combine:
            agg: dict[int, dict] = {}
            for pts in out["series"].values():
                for p in pts:
                    g = agg.setdefault(p["t"], {"t": p["t"], "end": p["end"], "count": 0, "sum": 0.0, "wsum": 0.0,
                                                "pos": 0, "neg": 0, "neutral": 0})
                    g["count"] += p["count"]
                    g["sum"] += p["mean"] * p["count"]
                    g["wsum"] += p["wmean"] * p["count"]
                    for k in ("pos", "neg", "neutral"):
                        g[k] += p[k]
            out["combined"] = [{"t": g["t"], "end": g["end"], "count": g["count"], "mean": round(g["sum"] / g["count"], 5),
                                "wmean": round(g["wsum"] / g["count"], 5), "pos": g["pos"], "neg": g["neg"],
                                "neutral": g["neutral"]} for _, g in sorted(agg.items())]
        return out

    @app.get("/api/news/articles")
    def news_articles(account_id: int, tickers: str, start: str | None = None, end: str | None = None,
                      scorer: str = "lexicon", limit: int = 100, s: Session = Depends(db)):
        _, _, pipe = ctx(s, account_id)
        a, b = range_args(start, end, "1min")
        return pipe.articles(tickers_arg(tickers), scorer_key(scorer), a, b, max(1, min(limit, 500)))

    @app.get("/api/news/coverage")
    def news_coverage(account_id: int, tickers: str | None = None, s: Session = Depends(db)):
        _, provider, pipe = ctx(s, account_id)
        with pipe.store.sessions() as ns:
            from .news.store import Coverage

            q = select(Coverage.ticker).distinct()
            names = tickers_arg(tickers) if tickers else [t for (t,) in ns.execute(q).all()]
            cov = {t: pipe.store.coverage(ns, t) for t in sorted(names)}
            n_articles = ns.scalar(select(func.count()).select_from(Article))
        return {"provider": provider, "db": str(pipe.store.path), "articles": n_articles,
                "db_bytes": pipe.store.path.stat().st_size if pipe.store.path.exists() else 0,
                "coverage": {t: [list(x) for x in v] for t, v in cov.items()}}
