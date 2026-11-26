"""News sentiment scorers. A scorer turns article text into a score in [-1, 1].

Built in:
- ``lexicon``: fast, dependency-free financial word-list scorer with negation handling.
  A transparent baseline, not a language model.
- ``finbert``: the ProsusAI/finbert transformer (needs ``pip install transformers torch``;
  uses the GPU when available). Downloads the model on first use.

Add your own by putting a ``NewsScorer`` subclass in a file in the plugins folder::

    from alpaca_manager.news import NewsScorer

    class MyScorer(NewsScorer):
        key = "my_scorer"
        version = "1"          # bump to rescore everything with the new logic
        name = "My scorer"

        def score_batch(self, texts):
            return [0.0 for t in texts]   # one float in [-1, 1] per text

Scores are stored per (article, ``key-vversion``), so changing scorer never refetches news.
"""

from __future__ import annotations

import importlib.util
import inspect
import math
import re
import sys
import traceback
from pathlib import Path


class NewsScorer:
    key: str = ""
    version: str = "1"
    name: str = "Unnamed scorer"
    description: str = ""
    batch_size: int = 64

    @classmethod
    def storage_key(cls) -> str:
        return f"{cls.key}-v{cls.version}"

    def score_batch(self, texts: list[dict]) -> list[float]:
        """``texts`` are dicts with ``headline`` and ``summary``. Return one score per item."""
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# Lexicon scorer
# --------------------------------------------------------------------------- #
POSITIVE = set("""
beat beats beating exceeded exceeds exceed surpass surpassed surpasses record records
surge surges surged soar soars soared jump jumps jumped rally rallies rallied climb climbs climbed
gain gains gained rise rises rising rose advance advances advanced rebound rebounds rebounded
upgrade upgrades upgraded outperform outperforms outperformed overweight bullish buy
growth grow grows grew expand expands expanded expansion strong stronger strongest robust solid
profit profits profitable profitability boost boosts boosted raise raises raised higher
win wins won award awarded approval approved approves launch launches launched breakthrough
partnership partners deal acquire acquires acquisition buyback dividend dividends hike hikes
positive optimistic optimism upbeat momentum accelerate accelerates accelerating
recover recovery recovers improved improve improves improvement tops topped success successful
""".split())

NEGATIVE = set("""
miss misses missed missing fall falls fell falling drop drops dropped plunge plunges plunged
slump slumps slumped tumble tumbles tumbled sink sinks sank decline declines declined slide slides
downgrade downgrades downgraded underperform underperforms underweight bearish sell selloff
loss losses lose loses losing weak weaker weakest weakness slow slows slowing slowdown
cut cuts cutting slash slashes slashed lower lowered lowers warn warns warned warning
lawsuit lawsuits sue sues sued probe probes investigation investigated fraud scandal fine fined
penalty recall recalls recalled layoff layoffs bankruptcy bankrupt default defaults halt halted
delay delays delayed suspend suspended crash crashes crashed concern concerns risk risks
negative pessimistic downturn recession inflation shortage disappointing disappoint disappoints
volatile volatility uncertainty uncertain fears fear worry worries worried pressure pressured
""".split())

PHRASES = {  # multi-word cues, checked before single words
    "beat estimates": 2.0, "beats estimates": 2.0, "tops estimates": 2.0, "raises guidance": 2.0,
    "raised guidance": 2.0, "price target raised": 1.5, "all-time high": 1.5, "record high": 1.5,
    "misses estimates": -2.0, "missed estimates": -2.0, "cuts guidance": -2.0, "lowers guidance": -2.0,
    "lowered guidance": -2.0, "price target cut": -1.5, "price target lowered": -1.5,
    "52-week low": -1.5, "going concern": -2.0, "sell-off": -1.0, "short seller": -1.0,
}
NEGATORS = {"not", "no", "never", "without", "fails", "failed", "fail", "isn't", "wasn't", "didn't",
            "doesn't", "won't", "cannot", "can't", "despite"}
INTENSIFIERS = {"sharply": 1.5, "significantly": 1.4, "strongly": 1.4, "massive": 1.5, "huge": 1.4,
                "record": 1.3, "slightly": 0.6, "modestly": 0.7, "marginally": 0.6}
_TOKEN = re.compile(r"[a-z][a-z0-9'\-]*")


def lexicon_score(text: str) -> tuple[float, int]:
    """(raw signed score, number of sentiment hits) for one piece of text."""
    t = (text or "").lower()
    raw, hits = 0.0, 0
    for phrase, w in PHRASES.items():
        n = t.count(phrase)
        if n:
            raw += w * n
            hits += n
            t = t.replace(phrase, " ")
    tokens = _TOKEN.findall(t)
    for i, tok in enumerate(tokens):
        val = 1.0 if tok in POSITIVE else -1.0 if tok in NEGATIVE else 0.0
        if not val:
            continue
        window = tokens[max(0, i - 3):i]
        if any(w in NEGATORS for w in window):
            val = -val * 0.8
        for w in window:
            val *= INTENSIFIERS.get(w, 1.0)
        raw += val
        hits += 1
    return raw, hits


class LexiconScorer(NewsScorer):
    key = "lexicon"
    version = "1"
    name = "Financial word list (fast, built in)"
    description = ("Counts positive and negative finance words and phrases (beats estimates, downgrade, "
                   "lawsuit...) with negation handling. Headline counts double. Instant, no downloads.")

    def score_batch(self, texts):
        out = []
        for item in texts:
            h_raw, h_hits = lexicon_score(item.get("headline", ""))
            s_raw, s_hits = lexicon_score(item.get("summary", ""))
            raw = 2.0 * h_raw + s_raw
            hits = 2 * h_hits + s_hits
            out.append(0.0 if hits == 0 else math.tanh(raw / (1.0 + math.sqrt(hits))))
        return out


# --------------------------------------------------------------------------- #
# FinBERT scorer (optional)
# --------------------------------------------------------------------------- #
class FinBertScorer(NewsScorer):
    key = "finbert"
    version = "1"
    name = "FinBERT (transformer, GPU if available)"
    description = ("ProsusAI/finbert financial sentiment model: P(positive) - P(negative). Needs "
                   "'pip install transformers torch'; downloads ~440 MB on first use.")
    batch_size = 32

    def __init__(self):
        self._pipe = None

    def _load(self):
        try:
            import torch
            from transformers import AutoModelForSequenceClassification, AutoTokenizer
        except ImportError as exc:
            raise ValueError("FinBERT needs the 'transformers' and 'torch' packages: "
                             "pip install transformers torch") from exc
        name = "ProsusAI/finbert"
        self.torch = torch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.tok = AutoTokenizer.from_pretrained(name)
        self.model = AutoModelForSequenceClassification.from_pretrained(name).to(self.device).eval()
        labels = {v.lower(): k for k, v in self.model.config.id2label.items()}
        self.pos_i, self.neg_i = labels["positive"], labels["negative"]
        self._pipe = True

    def score_batch(self, texts):
        if self._pipe is None:
            self._load()
        joined = [f"{t.get('headline', '')}. {t.get('summary', '')}".strip() for t in texts]
        enc = self.tok(joined, padding=True, truncation=True, max_length=256, return_tensors="pt").to(self.device)
        with self.torch.no_grad():
            probs = self.torch.softmax(self.model(**enc).logits, dim=-1).cpu().numpy()
        return [float(p[self.pos_i] - p[self.neg_i]) for p in probs]


BUILTIN_SCORERS = [LexiconScorer, FinBertScorer]


class ScorerRegistry:
    """Built-in scorers plus NewsScorer subclasses found in the plugins folder."""

    def __init__(self, plugin_dir: Path | None = None):
        self.plugin_dir = plugin_dir
        self.reload()

    def reload(self) -> None:
        self.scorers = {c.key: {"cls": c, "source": "built-in"} for c in BUILTIN_SCORERS}
        self.errors = []
        if not self.plugin_dir or not self.plugin_dir.exists():
            return
        for path in sorted(self.plugin_dir.glob("*.py")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if "NewsScorer" not in text:
                continue  # strategy plugins are loaded by the strategy registry
            mod_name = f"alpaca_manager_scorer_{path.stem}"
            try:
                spec = importlib.util.spec_from_file_location(mod_name, path)
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)
                for _, obj in inspect.getmembers(module, inspect.isclass):
                    if issubclass(obj, NewsScorer) and obj is not NewsScorer and obj.__module__ == mod_name:
                        if not obj.key:
                            raise ValueError(f"{obj.__name__} needs a 'key'")
                        if obj.key in self.scorers:
                            self.errors.append({"source": path.name, "error": f"Duplicate scorer key '{obj.key}'"})
                            continue
                        self.scorers[obj.key] = {"cls": obj, "source": path.name}
            except Exception:
                self.errors.append({"source": path.name,
                                    "error": traceback.format_exc(limit=1).strip().splitlines()[-1]})

    def get(self, key: str) -> type[NewsScorer]:
        try:
            return self.scorers[key]["cls"]
        except KeyError:
            raise ValueError(f"Unknown news scorer '{key}'") from None

    def describe(self) -> list[dict]:
        return [{"key": k, "storage_key": v["cls"].storage_key(), "name": v["cls"].name,
                 "description": v["cls"].description, "source": v["source"]}
                for k, v in self.scorers.items()]
