"""News sentiment pipeline: fetch Alpaca news without duplicates, score it, store time series."""

from .pipeline import (GRANULARITY_PRESETS, NewsPipeline, NewsService, RunParams, align_range, bucket_bounds,
                       load_series, parse_granularity)
from .scorers import LexiconScorer, NewsScorer, ScorerRegistry
from .store import NewsStore, merge_intervals, subtract_intervals

__all__ = ["GRANULARITY_PRESETS", "LexiconScorer", "NewsPipeline", "NewsScorer", "NewsService", "NewsStore",
           "RunParams", "ScorerRegistry", "align_range", "bucket_bounds", "load_series", "merge_intervals",
           "parse_granularity", "subtract_intervals"]
