"""News sentiment pipeline: no duplicates, no double fetching, correct buckets."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from alpaca_manager.broker import AlpacaBroker, DemoBroker
from alpaca_manager.news import (LexiconScorer, NewsScorer, NewsService, RunParams, align_range, bucket_bounds,
                                 merge_intervals, parse_granularity, subtract_intervals)
from alpaca_manager.news.store import Article, ArticleTicker, Coverage, Score, SeriesPoint

UTC = timezone.utc


def dt(*a):
    return datetime(*a, tzinfo=UTC)


class CountingBroker:
    """Wraps the demo broker and records every news request."""

    def __init__(self, fail_after: int | None = None):
        self.inner = DemoBroker(seed=1)
        self.calls = []
        self.fail_after = fail_after

    def iter_news(self, symbols, start, end):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise RuntimeError("network down")
        self.calls.append((tuple(symbols), int(start.timestamp()), int(end.timestamp())))
        yield from self.inner.iter_news(symbols, start, end)


@pytest.fixture
def svc(tmp_path):
    return NewsService(tmp_path)


def counts(svc):
    st = svc.pipeline("demo").store
    with st.sessions() as s:
        return {m.__tablename__: s.scalar(select(func.count()).select_from(m))
                for m in (Article, ArticleTicker, Score, SeriesPoint)}


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_interval_math():
    assert merge_intervals([(5, 10), (0, 3), (3, 4), (9, 12)]) == [(0, 4), (5, 12)]
    assert subtract_intervals(0, 20, [(5, 10), (12, 15)]) == [(0, 5), (10, 12), (15, 20)]
    assert subtract_intervals(6, 9, [(5, 10)]) == []
    assert subtract_intervals(0, 10, []) == [(0, 10)]


def test_granularity_and_buckets_follow_new_york_time():
    assert parse_granularity("15min") == (15, "min")
    for bad in ("2D", "5s", "15m", "hourly"):
        with pytest.raises(ValueError):
            parse_granularity(bad)
    # 14:37 UTC on 1 Jul 2026 (EDT) -> 15-min bucket 14:30-14:45 UTC
    t = int(dt(2026, 7, 1, 14, 37).timestamp())
    s, e = bucket_bounds([t], "15min")
    assert (s[0], e[0]) == (int(dt(2026, 7, 1, 14, 30).timestamp()), int(dt(2026, 7, 1, 14, 45).timestamp()))
    # Daily buckets start at New York midnight: 04:00 UTC in summer, 05:00 UTC in winter.
    s, _ = bucket_bounds([int(dt(2026, 7, 1, 3, 0).timestamp())], "1D")  # 23:00 NY on 30 Jun
    assert s[0] == int(dt(2026, 6, 30, 4).timestamp())
    s, e = bucket_bounds([int(dt(2026, 1, 15, 12).timestamp())], "1D")
    assert (s[0], e[0]) == (int(dt(2026, 1, 15, 5).timestamp()), int(dt(2026, 1, 16, 5).timestamp()))
    # The day clocks change (8 Mar 2026) is a 23-hour bucket.
    s, e = bucket_bounds([int(dt(2026, 3, 8, 12).timestamp())], "1D")
    assert e[0] - s[0] == 23 * 3600
    # Weekly buckets start Monday.
    s, _ = bucket_bounds([int(dt(2026, 11, 26, 15).timestamp())], "1W")  # Thursday
    assert s[0] == int(dt(2026, 11, 23, 5).timestamp())  # Monday 23 Nov, 00:00 New York (EST)
    assert align_range(int(dt(2026, 7, 1, 14, 37).timestamp()), int(dt(2026, 7, 1, 15, 1).timestamp()), "1h") == (
        int(dt(2026, 7, 1, 14).timestamp()), int(dt(2026, 7, 1, 16).timestamp()))


def test_lexicon_scorer():
    sc = LexiconScorer()
    pos, neg, neutral, negated = sc.score_batch([
        {"headline": "Acme beats estimates, raises guidance", "summary": "Strong growth"},
        {"headline": "Acme shares plunge after downgrade", "summary": "Lawsuit adds to concerns"},
        {"headline": "Acme to present at conference", "summary": ""},
        {"headline": "Acme did not miss estimates", "summary": ""},
    ])
    assert pos > 0.5 and neg < -0.5 and neutral == 0.0 and negated > 0
    assert all(-1 <= v <= 1 for v in (pos, neg, neutral, negated))


# --------------------------------------------------------------------------- #
# Pipeline guarantees
# --------------------------------------------------------------------------- #
def test_second_identical_run_fetches_nothing_and_duplicates_nothing(svc):
    b = CountingBroker()
    p = RunParams(["AAPL", "MSFT"], dt(2026, 6, 1), dt(2026, 8, 1), "1h")
    _, r1 = svc.run_now("demo", b, p)
    first = counts(svc)
    assert r1["new_articles"] > 50 and r1["requests"] > 0 and first["news_series"] > 0
    # Tickers with the same gaps share one multi-symbol request per chunk.
    assert all(c[0] == ("AAPL", "MSFT") for c in b.calls)
    calls_before = len(b.calls)
    _, r2 = svc.run_now("demo", b, p)
    assert len(b.calls) == calls_before and r2["requests"] == 0 and r2["new_articles"] == 0 and r2["scored"] == 0
    assert counts(svc) == first  # nothing duplicated, buckets replaced not appended
    assert r2["buckets"] == r1["buckets"]


def test_overlapping_run_fetches_only_the_gap(svc):
    b = CountingBroker()
    svc.run_now("demo", b, RunParams(["AAPL"], dt(2026, 6, 1), dt(2026, 7, 1), "1D"))
    b.calls.clear()
    svc.run_now("demo", b, RunParams(["AAPL"], dt(2026, 5, 15), dt(2026, 7, 15), "1D"))
    fetched = [(datetime.fromtimestamp(s, UTC), datetime.fromtimestamp(e, UTC)) for _, s, e in b.calls]
    # Only before 1 Jun and after 1 Jul (NY-midnight aligned) - never inside the stored month.
    june_start, july_start = int(dt(2026, 6, 1, 4).timestamp()), int(dt(2026, 7, 1, 4).timestamp())
    for _, s, e in b.calls:
        assert e <= june_start or s >= july_start
    assert fetched


def test_interrupted_run_resumes_without_refetching(svc):
    b = CountingBroker(fail_after=2)  # dies on the 3rd chunk of a ~4-month range
    p = RunParams(["NVDA"], dt(2026, 2, 1), dt(2026, 6, 1), "1D")
    with pytest.raises(RuntimeError):
        svc.run_now("demo", b, p)
    done_chunks = list(b.calls)
    b2 = CountingBroker()
    _, r = svc.run_now("demo", b2, p)
    for _, s, e in b2.calls:  # nothing completed before is requested again
        assert all(e <= ds or s >= de for _, ds, de in done_chunks)
    assert r["requests"] > 0
    st = svc.pipeline("demo").store
    with st.sessions() as s:
        assert st.gaps(s, "NVDA", *align_range(int(p.start.timestamp()), int(p.end.timestamp()), "1D")) == []


def test_new_scorer_or_granularity_reuses_stored_articles(svc):
    b = CountingBroker()
    p = RunParams(["MSFT"], dt(2026, 6, 1), dt(2026, 7, 1), "1h")
    _, r = svc.run_now("demo", b, p)
    calls = len(b.calls)

    class Constant(NewsScorer):
        key, version, name = "const", "1", "Constant"

        def score_batch(self, texts):
            return [0.5] * len(texts)

    svc.registry.scorers["const"] = {"cls": Constant, "source": "test"}
    _, r2 = svc.run_now("demo", b, RunParams(["MSFT"], dt(2026, 6, 1), dt(2026, 7, 1), "15min", "const"))
    assert len(b.calls) == calls and r2["requests"] == 0  # no refetch
    assert r2["scored"] == r["scored"]  # every article scored once by the new scorer
    data = svc.pipeline("demo").series(["MSFT"], "const-v1", "15min", 0, 2**31)
    assert data["series"]["MSFT"] and all(pt["mean"] == 0.5 for pt in data["series"]["MSFT"])


def test_updated_article_is_rescored_not_duplicated(svc):
    pipe = svc.pipeline("demo")
    st = pipe.store
    art = {"id": 7, "created_ts": int(dt(2026, 6, 2, 15).timestamp()), "updated_ts": 100,
           "headline": "Acme beats estimates", "summary": "", "symbols": ["ACME"]}
    with st.sessions() as s:
        assert st.upsert_articles(s, [art]) == 1
        s.add(Score(article_id=7, scorer="lexicon-v1", score=0.9))
        s.commit()
        assert st.upsert_articles(s, [dict(art, updated_ts=200, headline="Acme misses estimates")]) == 0
        s.commit()
        assert s.scalar(select(func.count()).select_from(Article)) == 1
        assert s.get(Article, 7).headline == "Acme misses estimates"
        assert s.scalar(select(func.count()).select_from(Score)) == 0  # stale score dropped


# --------------------------------------------------------------------------- #
# API + background runs
# --------------------------------------------------------------------------- #
def test_news_api_run_series_and_articles(client, demo, app):
    acct_id, _ = demo
    r = client.post("/api/news/runs", json={"account_id": acct_id, "tickers": ["aapl", "nvda"],
                                            "start": "2026-05-01", "end": "2026-07-01", "granularity": "4h"})
    assert r.status_code == 202, r.text
    run_id = r.json()["id"]
    app.state.news.wait_idle()
    run = client.get(f"/api/news/runs/{run_id}?account_id={acct_id}").json()
    assert run["status"] == "done" and run["new_articles"] > 0 and run["provider"] == "demo"
    q = f"account_id={acct_id}&tickers=AAPL,NVDA&granularity=4h&start=2026-05-01&end=2026-07-01"
    d = client.get(f"/api/news/series?{q}&combine=true").json()
    assert d["complete"] and d["series"]["AAPL"] and d["series"]["NVDA"]
    total = sum(p["count"] for pts in d["series"].values() for p in pts)
    assert sum(p["count"] for p in d["combined"]) == total
    arts = client.get(f"/api/news/articles?account_id={acct_id}&tickers=AAPL&start=2026-05-01&end=2026-07-01").json()
    assert arts and all(-1 <= a["score"] <= 1 for a in arts) and len({a["id"] for a in arts}) == len(arts)
    cov = client.get(f"/api/news/coverage?account_id={acct_id}").json()
    assert set(cov["coverage"]) == {"AAPL", "NVDA"} and cov["db"].endswith("news_demo.db")
    # Same request again: queued, completes, downloads nothing.
    run2 = client.post("/api/news/runs", json={"account_id": acct_id, "tickers": ["AAPL", "NVDA"],
                                               "start": "2026-05-01", "end": "2026-07-01", "granularity": "4h"}).json()
    app.state.news.wait_idle()
    again = client.get(f"/api/news/runs/{run2['id']}?account_id={acct_id}").json()
    assert again["status"] == "done" and again["requests"] == 0 and again["new_articles"] == 0
    bad = client.post("/api/news/runs", json={"account_id": acct_id, "tickers": ["AAPL"], "start": "2026-05-01",
                                              "granularity": "2D"})
    assert bad.status_code == 422


def test_scorer_plugin_is_discovered(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "my_scorer.py").write_text(
        "from alpaca_manager.news import NewsScorer\n"
        "class Bull(NewsScorer):\n    key = 'bull'\n    name = 'Always bullish'\n"
        "    def score_batch(self, texts):\n        return [1.0] * len(texts)\n")
    svc = NewsService(tmp_path, plugins)
    assert any(s["key"] == "bull" and s["source"] == "my_scorer.py" for s in svc.registry.describe())
    from alpaca_manager.strategies.registry import Registry
    assert Registry(plugins).errors == []  # a scorer-only plugin isn't a broken strategy


def test_alpaca_news_paging_and_end_bound():
    broker = AlpacaBroker("PKFAKE", "secret", paper=True)
    pages = [
        {"news": [{"id": 1, "created_at": "2026-01-02T15:00:00Z", "headline": "A", "symbols": ["AAPL"]}],
         "next_page_token": "tok"},
        {"news": [{"id": 2, "created_at": "2026-01-03T00:00:00Z", "headline": "B", "symbols": ["AAPL"]}],
         "next_page_token": None},
    ]
    seen = []

    def fake_get(path, data):
        seen.append(dict(data))
        return pages[len(seen) - 1]

    broker._news = SimpleNamespace(get=fake_get)
    out = list(broker.iter_news(["AAPL", "MSFT"], dt(2026, 1, 2), dt(2026, 1, 3)))
    assert [a["id"] for page in out for a in page] == [1]  # id 2 is exactly at `end`: excluded
    assert seen[0]["symbols"] == "AAPL,MSFT" and seen[0]["sort"] == "asc" and seen[1]["page_token"] == "tok"
