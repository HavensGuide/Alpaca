"""News scoring pipeline: fetch only what's missing -> score -> build time series.

A run takes tickers, a date range, a bucket size (granularity) and a scorer:

1. Align the range to whole buckets.
2. For each ticker, subtract the ranges already fetched (the coverage ledger). Tickers
   with identical gaps are fetched together in one multi-symbol request. Gaps are
   fetched in chunks; each chunk is recorded as covered as soon as it completes, so an
   interrupted run resumes where it stopped. The newest ``RECENT_LAG`` is never marked
   covered, because providers can still publish or update recent stories.
3. Score every article in range that has no score from this scorer yet.
4. Rebuild the run's buckets for each ticker and replace them in ``news_series``.

Nothing is stored twice: articles are keyed by provider id, links and scores by their
pairs, buckets by (ticker, scorer, granularity, bucket start).
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import and_, delete, exists, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..broker import NY, BrokerError
from .scorers import NewsScorer, ScorerRegistry
from .store import Article, ArticleTicker, NewsStore, Run, Score, SeriesPoint, now_ts

log = logging.getLogger("alpaca_manager")

CHUNK = timedelta(days=30)        # fetch long gaps in pieces, checkpointing each
RECENT_LAG = timedelta(minutes=15)  # never mark the newest stories as final
MAX_SYMBOLS_PER_REQUEST = 20
_GRAN = re.compile(r"^(\d+)(s|min|h|D|W)$")
GRANULARITY_PRESETS = ["1min", "5min", "15min", "30min", "1h", "4h", "1D", "1W"]


# --------------------------------------------------------------------------- #
# Buckets
# --------------------------------------------------------------------------- #
def parse_granularity(g: str) -> tuple[int, str]:
    m = _GRAN.match(str(g).strip())
    if not m:
        raise ValueError(f"Granularity '{g}' is not valid - use e.g. 30s, 1min, 15min, 1h, 4h, 1D, 1W")
    n, unit = int(m.group(1)), m.group(2)
    if n < 1:
        raise ValueError("Granularity must be at least 1")
    if unit in ("D", "W") and n != 1:
        raise ValueError("Use 1D or 1W for daily/weekly buckets")
    if unit == "s" and n < 10:
        raise ValueError("The finest granularity is 10s")
    return n, unit


def _localize(local: pd.DatetimeIndex) -> pd.DatetimeIndex:
    return local.tz_localize(NY, ambiguous=np.ones(len(local), dtype=bool),
                             nonexistent="shift_forward").tz_convert("UTC")


def bucket_bounds(ts: np.ndarray | list[int], granularity: str) -> tuple[np.ndarray, np.ndarray]:
    """(bucket start, bucket end) in UTC seconds for each timestamp, aligned to New York time."""
    n, unit = parse_granularity(granularity)
    idx = pd.to_datetime(np.asarray(ts, dtype="int64"), unit="s", utc=True)
    local = idx.tz_convert(NY).tz_localize(None)
    if unit == "D":
        start, step = local.normalize(), pd.Timedelta(days=1)
    elif unit == "W":
        start, step = local.normalize() - pd.to_timedelta(local.weekday, unit="D"), pd.Timedelta(days=7)
    else:
        step = pd.Timedelta(**{{"s": "seconds", "min": "minutes", "h": "hours"}[unit]: n})
        start = local.floor(step)
    s_utc, e_utc = _localize(start), _localize(start + step)
    # as_unit("s"): pandas may hold timestamps at s/ms/us/ns resolution internally.
    return s_utc.as_unit("s").asi8, e_utc.as_unit("s").asi8


def align_range(start: int, end: int, granularity: str) -> tuple[int, int]:
    s, _ = bucket_bounds([start], granularity)
    _, e = bucket_bounds([max(start, end - 1)], granularity)
    return int(s[0]), int(e[0])


# --------------------------------------------------------------------------- #
# Run parameters
# --------------------------------------------------------------------------- #
@dataclass
class RunParams:
    tickers: list[str]
    start: datetime
    end: datetime
    granularity: str = "1h"
    scorer: str = "lexicon"
    extra: dict = field(default_factory=dict)

    def validate(self, registry: ScorerRegistry) -> None:
        if not self.tickers:
            raise ValueError("Give at least one ticker")
        parse_granularity(self.granularity)
        registry.get(self.scorer)
        if self.end <= self.start:
            raise ValueError("The end must be after the start")
        if self.start < datetime(2015, 1, 1, tzinfo=timezone.utc):
            raise ValueError("Alpaca news starts in 2015")


def _mentions(ticker: str, headline: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z]){re.escape(ticker)}(?![A-Za-z])", headline or ""))


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #
class NewsPipeline:
    def __init__(self, store: NewsStore, registry: ScorerRegistry):
        self.store = store
        self.registry = registry
        self._scorers: dict[str, NewsScorer] = {}
        self.lock = threading.Lock()  # one run per database at a time

    def scorer(self, key: str) -> NewsScorer:
        if key not in self._scorers:
            self._scorers[key] = self.registry.get(key)()
        return self._scorers[key]

    def create_run(self, p: RunParams) -> int:
        with self.store.sessions() as s:
            r = Run(tickers=p.tickers, start_ts=int(p.start.timestamp()), end_ts=int(p.end.timestamp()),
                    granularity=p.granularity, scorer=self.registry.get(p.scorer).storage_key())
            s.add(r)
            s.commit()
            return r.id

    def _update(self, run_id: int, **fields) -> None:
        with self.store.sessions() as s:
            s.execute(update(Run).where(Run.id == run_id).values(**fields))
            s.commit()

    def execute(self, run_id: int, broker, p: RunParams) -> dict:
        with self.lock:
            try:
                result = self._execute(run_id, broker, p)
                self._update(run_id, status="done", stage="Done", progress=1.0, finished_ts=now_ts(), **result)
                return result
            except Exception as exc:
                msg = str(exc) if isinstance(exc, (BrokerError, ValueError)) else f"{type(exc).__name__}: {exc}"
                log.error("News run %s failed: %s", run_id, traceback.format_exc())
                self._update(run_id, status="failed", error=msg, finished_ts=now_ts())
                raise

    def _execute(self, run_id: int, broker, p: RunParams) -> dict:
        tickers = sorted({t.strip().upper() for t in p.tickers if t.strip()})
        scorer_cls = self.registry.get(p.scorer)
        skey = scorer_cls.storage_key()
        start, end = align_range(int(p.start.timestamp()), int(p.end.timestamp()), p.granularity)
        now = now_ts()
        fetch_end = min(end, now)
        final_until = int((datetime.now(timezone.utc) - RECENT_LAG).timestamp())
        self._update(run_id, status="running", stage="Checking what's already stored", progress=0.0,
                     start_ts=start, end_ts=end)

        # ---- 1. fetch only the gaps -------------------------------------
        with self.store.sessions() as s:
            gaps = {t: self.store.gaps(s, t, start, fetch_end) for t in tickers}
        groups: dict[tuple, list[str]] = {}
        for t, g in gaps.items():
            if g:
                groups.setdefault(tuple(g), []).append(t)
        chunks = []
        for g, ts in groups.items():
            for i in range(0, len(ts), MAX_SYMBOLS_PER_REQUEST):
                batch = ts[i:i + MAX_SYMBOLS_PER_REQUEST]
                for a, b in g:
                    cur = a
                    while cur < b:
                        nxt = min(b, cur + int(CHUNK.total_seconds()))
                        chunks.append((batch, cur, nxt))
                        cur = nxt
        requests, new_articles, fetched = 0, 0, []
        for i, (batch, a, b) in enumerate(chunks):
            self._update(run_id, stage=f"Fetching news {i + 1}/{len(chunks)}: {', '.join(batch[:4])}"
                                       f"{'…' if len(batch) > 4 else ''} "
                                       f"{datetime.fromtimestamp(a, timezone.utc):%Y-%m-%d}",
                         progress=0.6 * i / max(1, len(chunks)), requests=requests, new_articles=new_articles)
            for page in broker.iter_news(batch, datetime.fromtimestamp(a, timezone.utc),
                                         datetime.fromtimestamp(b, timezone.utc)):
                requests += 1
                with self.store.sessions() as s:
                    new_articles += self.store.upsert_articles(s, page)
                    s.commit()
            # Checkpoint: this chunk is complete for every ticker in the batch.
            with self.store.sessions() as s:
                for t in batch:
                    self.store.add_coverage(s, t, a, min(b, final_until))
                s.commit()
            fetched += [[t, a, b] for t in batch]

        # ---- 2. score what isn't scored yet -----------------------------
        self._update(run_id, stage="Scoring articles", progress=0.6, requests=requests,
                     new_articles=new_articles, ranges_fetched=fetched)
        scorer = self.scorer(p.scorer)
        with self.store.sessions() as s:
            in_range = select(ArticleTicker.article_id).where(
                ArticleTicker.ticker.in_(tickers), ArticleTicker.created_ts >= start, ArticleTicker.created_ts < end)
            todo = s.execute(select(Article.id, Article.headline, Article.summary).where(
                Article.id.in_(in_range),
                ~exists().where(and_(Score.article_id == Article.id, Score.scorer == skey)))).all()
        scored = 0
        bs = max(1, scorer.batch_size)
        for i in range(0, len(todo), bs):
            part = todo[i:i + bs]
            values = scorer.score_batch([{"headline": h, "summary": sm} for _, h, sm in part])
            if len(values) != len(part):
                raise ValueError(f"Scorer {p.scorer} returned {len(values)} scores for {len(part)} articles")
            rows = [{"article_id": aid, "scorer": skey, "score": float(max(-1.0, min(1.0, v))),
                     "scored_ts": now_ts()} for (aid, _, _), v in zip(part, values)]
            with self.store.sessions() as s:
                s.execute(sqlite_insert(Score).values(rows).on_conflict_do_nothing())
                s.commit()
            scored += len(part)
            self._update(run_id, progress=0.6 + 0.3 * (i + len(part)) / len(todo), scored=scored)

        # ---- 3. rebuild time series ------------------------------------
        self._update(run_id, stage="Building time series", progress=0.9, scored=scored)
        buckets = 0
        for t in tickers:
            buckets += self.rebuild_series(t, skey, p.granularity, start, end, run_id)
        return {"requests": requests, "new_articles": new_articles, "scored": scored, "buckets": buckets,
                "ranges_fetched": fetched}

    def rebuild_series(self, ticker: str, skey: str, granularity: str, start: int, end: int,
                       run_id: int | None = None) -> int:
        with self.store.sessions() as s:
            rows = s.execute(select(ArticleTicker.created_ts, Score.score, Article.headline).join(
                Score, and_(Score.article_id == ArticleTicker.article_id, Score.scorer == skey)).join(
                Article, Article.id == ArticleTicker.article_id).where(
                ArticleTicker.ticker == ticker, ArticleTicker.created_ts >= start,
                ArticleTicker.created_ts < end)).all()
            s.execute(delete(SeriesPoint).where(
                SeriesPoint.ticker == ticker, SeriesPoint.scorer == skey, SeriesPoint.granularity == granularity,
                SeriesPoint.bucket_ts >= start, SeriesPoint.bucket_ts < end))
            if rows:
                df = pd.DataFrame(rows, columns=["ts", "score", "headline"])
                df["w"] = [1.0 if _mentions(ticker, h) else 0.5 for h in df["headline"]]
                b_start, b_end = bucket_bounds(df["ts"].to_numpy(), granularity)
                df["b"], df["be"] = b_start, b_end
                df["ws"] = df["score"] * df["w"]
                g = df.groupby("b")
                agg = pd.DataFrame({
                    "be": g["be"].first(), "count": g.size(), "mean": g["score"].mean(),
                    "wmean": g["ws"].sum() / g["w"].sum(), "pos": g["score"].apply(lambda x: int((x > 0.1).sum())),
                    "neg": g["score"].apply(lambda x: int((x < -0.1).sum())),
                    "min": g["score"].min(), "max": g["score"].max()})
                agg["neutral"] = agg["count"] - agg["pos"] - agg["neg"]
                s.add_all(SeriesPoint(
                    ticker=ticker, scorer=skey, granularity=granularity, bucket_ts=int(b), bucket_end_ts=int(r.be),
                    count=int(r["count"]), mean=round(float(r["mean"]), 5), weighted_mean=round(float(r.wmean), 5),
                    pos=int(r.pos), neg=int(r.neg), neutral=int(r.neutral), min_score=float(r["min"]),
                    max_score=float(r["max"]), run_id=run_id, updated_ts=now_ts()) for b, r in agg.iterrows())
            s.commit()
            return 0 if not rows else len(agg)

    # ---- reading ---------------------------------------------------------- #
    def series(self, tickers: list[str], skey: str, granularity: str, start: int, end: int) -> dict:
        with self.store.sessions() as s:
            rows = s.scalars(select(SeriesPoint).where(
                SeriesPoint.ticker.in_(tickers), SeriesPoint.scorer == skey, SeriesPoint.granularity == granularity,
                SeriesPoint.bucket_ts >= start, SeriesPoint.bucket_ts < end).order_by(SeriesPoint.bucket_ts)).all()
            # The newest stories are re-checked on every run by design, so a gap inside
            # the most recent window doesn't make a range "incomplete".
            check_end = min(end, now_ts() - 2 * int(RECENT_LAG.total_seconds()))
            gaps = {t: self.store.gaps(s, t, start, check_end) if check_end > start else []
                    for t in tickers}
        out = {t: [] for t in tickers}
        for r in rows:
            out[r.ticker].append({"t": r.bucket_ts, "end": r.bucket_end_ts, "count": r.count, "mean": r.mean,
                                  "wmean": r.weighted_mean, "pos": r.pos, "neg": r.neg, "neutral": r.neutral})
        return {"series": out, "gaps": {t: g for t, g in gaps.items()},
                "complete": all(not g for g in gaps.values())}

    def articles(self, tickers: list[str], skey: str, start: int, end: int, limit: int = 200) -> list[dict]:
        with self.store.sessions() as s:
            q = select(Article, Score.score).join(ArticleTicker, ArticleTicker.article_id == Article.id).outerjoin(
                Score, and_(Score.article_id == Article.id, Score.scorer == skey)).where(
                ArticleTicker.ticker.in_(tickers), ArticleTicker.created_ts >= start,
                ArticleTicker.created_ts < end).order_by(ArticleTicker.created_ts.desc()).limit(limit * 3)
            seen, out = set(), []
            for a, score in s.execute(q).all():
                if a.id in seen:
                    continue
                seen.add(a.id)
                out.append({"id": a.id, "t": a.created_ts, "headline": a.headline, "source": a.source,
                            "url": a.url, "symbols": a.symbols, "score": score})
                if len(out) >= limit:
                    break
            return out


def load_series(ticker: str, granularity: str = "1D", scorer: str = "lexicon-v1", provider: str = "alpaca",
                start=None, end=None, data_dir: Path | None = None) -> pd.DataFrame:
    """Read a stored sentiment series as a DataFrame - for strategies and notebooks.

    The index is each bucket's END time (when its value became known), so joining it
    to price bars with ``series.reindex(bars.index, method="ffill")`` never looks ahead.
    """
    from ..config import Settings

    settings = Settings() if data_dir is None else Settings(data_dir=Path(data_dir))
    store = NewsStore(news_db_path(settings.data_dir, provider))
    s_ts = int(pd.Timestamp(start, tz="UTC").timestamp()) if start is not None else 0
    e_ts = int(pd.Timestamp(end, tz="UTC").timestamp()) if end is not None else 2**31 - 1
    with store.sessions() as s:
        rows = s.execute(select(SeriesPoint.bucket_ts, SeriesPoint.bucket_end_ts, SeriesPoint.count,
                                SeriesPoint.mean, SeriesPoint.weighted_mean, SeriesPoint.pos, SeriesPoint.neg).where(
            SeriesPoint.ticker == ticker.upper(), SeriesPoint.scorer == scorer,
            SeriesPoint.granularity == granularity, SeriesPoint.bucket_ts >= s_ts,
            SeriesPoint.bucket_ts < e_ts).order_by(SeriesPoint.bucket_ts)).all()
    df = pd.DataFrame(rows, columns=["start", "end", "count", "mean", "weighted_mean", "pos", "neg"])
    df.index = pd.to_datetime(df["end"], unit="s", utc=True)
    df["start"] = pd.to_datetime(df["start"], unit="s", utc=True)
    return df.drop(columns=["end"])


def news_db_path(data_dir: Path, provider: str) -> Path:
    return Path(data_dir) / ("news.db" if provider == "alpaca" else f"news_{provider}.db")


# --------------------------------------------------------------------------- #
# Service: one pipeline per provider, runs executed on a background worker
# --------------------------------------------------------------------------- #
class NewsService:
    def __init__(self, data_dir: Path, plugin_dir: Path | None = None):
        self.data_dir = Path(data_dir)
        self.registry = ScorerRegistry(plugin_dir)
        self._pipelines: dict[str, NewsPipeline] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None

    @staticmethod
    def provider_for(account) -> str:
        return "demo" if account.mode == "demo" else "alpaca"

    def pipeline(self, provider: str) -> NewsPipeline:
        with self._lock:
            if provider not in self._pipelines:
                store = NewsStore(news_db_path(self.data_dir, provider))
                # Runs left unfinished by a previous app session can't resume their thread.
                with store.sessions() as s:
                    s.execute(update(Run).where(Run.status.in_(["queued", "running"])).values(
                        status="failed", error="Interrupted (the app stopped). Run again - "
                                                "finished parts are kept and won't be refetched.",
                        finished_ts=now_ts()))
                    s.commit()
                self._pipelines[provider] = NewsPipeline(store, self.registry)
            return self._pipelines[provider]

    def submit(self, provider: str, broker, p: RunParams) -> int:
        p.validate(self.registry)
        pipe = self.pipeline(provider)
        run_id = pipe.create_run(p)
        with self._lock:
            self._queue.put((pipe, run_id, broker, p))
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._work, name="news-runs", daemon=True)
                self._worker.start()
        return run_id

    def run_now(self, provider: str, broker, p: RunParams) -> tuple[int, dict]:
        p.validate(self.registry)
        pipe = self.pipeline(provider)
        run_id = pipe.create_run(p)
        return run_id, pipe.execute(run_id, broker, p)

    def _work(self) -> None:
        while True:
            try:
                pipe, run_id, broker, p = self._queue.get(timeout=5)
            except queue.Empty:
                with self._lock:  # exit only if nothing was queued meanwhile
                    if self._queue.empty():
                        self._worker = None
                        return
                continue
            try:
                pipe.execute(run_id, broker, p)
            except Exception:  # recorded on the run already
                pass

    def wait_idle(self, timeout: float = 30) -> None:
        """Tests: block until queued runs finish."""
        import time

        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self._queue.empty() and all(not pp.lock.locked() for pp in self._pipelines.values()):
                time.sleep(0.05)
                if self._queue.empty() and all(not pp.lock.locked() for pp in self._pipelines.values()):
                    return
            time.sleep(0.05)
