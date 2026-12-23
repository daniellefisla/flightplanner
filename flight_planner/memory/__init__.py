"""Context management, conversational compaction, context caching, and background memory consolidation."""

from .compaction import (
    FlightBriefingEventSummarizer,
    build_compaction_config,
    build_context_cache_config,
)
from .consolidation import MemoryConsolidationPlugin

__all__ = [
    "FlightBriefingEventSummarizer",
    "MemoryConsolidationPlugin",
    "build_compaction_config",
    "build_context_cache_config",
]
