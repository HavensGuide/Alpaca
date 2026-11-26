"""SQLite storage for the news pipeline: articles, fetch coverage, scores, time series, runs.

One database file per news provider ("alpaca" -> news.db, "demo" -> news_demo.db), so
simulated demo headlines never mix with real ones. All timestamps are stored as
integer Unix seconds (UTC) to avoid timezone ambiguity.

Guarantees:
- An article is stored once (primary key = provider article id).
- An (article, ticker) link and an (article, scorer) score are stored once.
- A time-series bucket (ticker, scorer, granularity, bucket start) is stored once;
  re-running replaces it.
- ``news_coverage`` records which [start, end) ranges have been fully fetched per
  ticker, so the same range is never requested from the provider twice.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (JSON, Float, ForeignKey, Index, Integer, String, Text, create_engine, delete,
                        event, select)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def now_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())


class NewsBase(DeclarativeBase):
    pass


class Article(NewsBase):
    __tablename__ = "news_articles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # provider's article id
    created_ts: Mapped[int] = mapped_column(Integer, index=True)
    updated_ts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    headline: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(100), default="")
    author: Mapped[str] = mapped_column(String(200), default="")
    url: Mapped[str] = mapped_column(Text, default="")
    symbols: Mapped[list] = mapped_column(JSON, default=list)
    fetched_ts: Mapped[int] = mapped_column(Integer, default=now_ts)


class ArticleTicker(NewsBase):
    """Which tickers an article is tagged with (created time copied for fast range scans)."""

    __tablename__ = "news_article_tickers"

    article_id: Mapped[int] = mapped_column(ForeignKey("news_articles.id", ondelete="CASCADE"), primary_key=True)
    ticker: Mapped[str] = mapped_column(String(20), primary_key=True)
    created_ts: Mapped[int] = mapped_column(Integer)

    __table_args__ = (Index("ix_ticker_time", "ticker", "created_ts"),)


class Coverage(NewsBase):
    """A [start_ts, end_ts) range fully fetched for one ticker. Kept merged."""

    __tablename__ = "news_coverage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(20), index=True)
    start_ts: Mapped[int] = mapped_column(Integer)
    end_ts: Mapped[int] = mapped_column(Integer)


class Score(NewsBase):
    __tablename__ = "news_scores"

    article_id: Mapped[int] = mapped_column(ForeignKey("news_articles.id", ondelete="CASCADE"), primary_key=True)
    scorer: Mapped[str] = mapped_column(String(60), primary_key=True)  # key incl. version, e.g. lexicon-v1
    score: Mapped[float] = mapped_column(Float)
    scored_ts: Mapped[int] = mapped_column(Integer, default=now_ts)


class SeriesPoint(NewsBase):
    """One time bucket of aggregated sentiment for a ticker."""

    __tablename__ = "news_series"

    ticker: Mapped[str] = mapped_column(String(20), primary_key=True)
    scorer: Mapped[str] = mapped_column(String(60), primary_key=True)
    granularity: Mapped[str] = mapped_column(String(10), primary_key=True)
    bucket_ts: Mapped[int] = mapped_column(Integer, primary_key=True)  # bucket start (UTC seconds)
    bucket_end_ts: Mapped[int] = mapped_column(Integer)  # when the bucket's value is final
    count: Mapped[int] = mapped_column(Integer)
    mean: Mapped[float] = mapped_column(Float)
    weighted_mean: Mapped[float] = mapped_column(Float)  # headline mentions weigh double
    pos: Mapped[int] = mapped_column(Integer)
    neg: Mapped[int] = mapped_column(Integer)
    neutral: Mapped[int] = mapped_column(Integer)
    min_score: Mapped[float] = mapped_column(Float)
    max_score: Mapped[float] = mapped_column(Float)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_ts: Mapped[int] = mapped_column(Integer, default=now_ts)


class Run(NewsBase):
    __tablename__ = "news_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tickers: Mapped[list] = mapped_column(JSON, default=list)
    start_ts: Mapped[int] = mapped_column(Integer)
    end_ts: Mapped[int] = mapped_column(Integer)
    granularity: Mapped[str] = mapped_column(String(10))
    scorer: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|running|done|failed
    stage: Mapped[str] = mapped_column(String(100), default="")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    requests: Mapped[int] = mapped_column(Integer, default=0)  # pages requested from the provider
    ranges_fetched: Mapped[list] = mapped_column(JSON, default=list)  # [[ticker, start, end], ...]
    new_articles: Mapped[int] = mapped_column(Integer, default=0)
    scored: Mapped[int] = mapped_column(Integer, default=0)
    buckets: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_ts: Mapped[int] = mapped_column(Integer, default=now_ts)
    finished_ts: Mapped[int | None] = mapped_column(Integer, nullable=True)


# --------------------------------------------------------------------------- #
# Interval helpers (pure, tested)
# --------------------------------------------------------------------------- #
def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for s, e in sorted(i for i in intervals if i[1] > i[0]):
        if out and s <= out[-1][1]:  # overlapping or touching
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def subtract_intervals(start: int, end: int, covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Parts of [start, end) not inside any covered interval."""
    gaps, cur = [], start
    for s, e in merge_intervals(covered):
        if e <= cur:
            continue
        if s >= end:
            break
        if s > cur:
            gaps.append((cur, min(s, end)))
        cur = max(cur, e)
        if cur >= end:
            break
    if cur < end:
        gaps.append((cur, end))
    return gaps


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #
class NewsStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(f"sqlite:///{self.path}", connect_args={"check_same_thread": False})

        @event.listens_for(self.engine, "connect")
        def _pragmas(dbapi_conn, _):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

        NewsBase.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)

    # -- coverage --------------------------------------------------------- #
    def coverage(self, s, ticker: str) -> list[tuple[int, int]]:
        rows = s.execute(select(Coverage.start_ts, Coverage.end_ts).where(Coverage.ticker == ticker)).all()
        return merge_intervals([(a, b) for a, b in rows])

    def gaps(self, s, ticker: str, start: int, end: int) -> list[tuple[int, int]]:
        return subtract_intervals(start, end, self.coverage(s, ticker))

    def add_coverage(self, s, ticker: str, start: int, end: int) -> None:
        if end <= start:
            return
        merged = merge_intervals(self.coverage(s, ticker) + [(start, end)])
        s.execute(delete(Coverage).where(Coverage.ticker == ticker))
        s.add_all(Coverage(ticker=ticker, start_ts=a, end_ts=b) for a, b in merged)

    # -- articles --------------------------------------------------------- #
    def upsert_articles(self, s, articles: list[dict]) -> int:
        """Insert new articles (by id) and their ticker links. Returns how many were new."""
        if not articles:
            return 0
        ids = [a["id"] for a in articles]
        existing = set(s.scalars(select(Article.id).where(Article.id.in_(ids))))
        new = 0
        for a in articles:
            if a["id"] in existing:
                # Provider updated an article we already have: refresh text, keep id.
                if a.get("updated_ts"):
                    res = s.execute(Article.__table__.update().where(Article.id == a["id"]).where(
                        (Article.updated_ts.is_(None)) | (Article.updated_ts < a["updated_ts"])).values(
                        headline=a.get("headline") or "", summary=a.get("summary") or "",
                        updated_ts=a["updated_ts"]))
                    if res.rowcount:  # text changed -> old scores are stale, rescore later
                        s.execute(delete(Score).where(Score.article_id == a["id"]))
            else:
                s.add(Article(id=a["id"], created_ts=a["created_ts"], updated_ts=a.get("updated_ts"),
                              headline=a.get("headline") or "", summary=a.get("summary") or "",
                              source=a.get("source") or "", author=a.get("author") or "",
                              url=a.get("url") or "", symbols=a.get("symbols") or []))
                existing.add(a["id"])
                new += 1
        s.flush()
        links = [{"article_id": a["id"], "ticker": t, "created_ts": a["created_ts"]}
                 for a in articles for t in set(a.get("symbols") or [])]
        if links:
            s.execute(sqlite_insert(ArticleTicker).values(links).on_conflict_do_nothing())
        return new
