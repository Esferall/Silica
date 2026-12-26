"""MaiBot Plugin Market integration and conservative static compatibility analyzer."""

from .compat_analyzer import (
    CompatDecisionSource,
    CompatStatus,
    analyze_manifest_l1,
    merge_compatibility,
    scan_python_sources_ast,
    scan_tarball_bytes,
)
from .service import MarketSort, PluginMarketService
from .sources import GitSource, MarketError, PluginSourceSettings, SourceId

__all__ = [
    "CompatDecisionSource",
    "CompatStatus",
    "GitSource",
    "MarketError",
    "MarketSort",
    "PluginMarketService",
    "PluginSourceSettings",
    "SourceId",
    "analyze_manifest_l1",
    "merge_compatibility",
    "scan_python_sources_ast",
    "scan_tarball_bytes",
]
