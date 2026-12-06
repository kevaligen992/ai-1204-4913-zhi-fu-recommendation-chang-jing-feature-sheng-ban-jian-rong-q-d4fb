"""Cross-version feature schema adapter public facade."""

from .contracts import (
    ADAPT_RESULT_EMPTY,
    ADAPT_RESULT_OK,
    ADAPT_RESULT_PARTIAL,
    ROUTE_MATCH_DECLARED,
    ROUTE_MATCH_WINDOW,
    AdaptedFeatureRecord,
    AdapterCacheStats,
    CompiledMappingPlan,
    ContractRoutingError,
    RawCheckoutEvent,
)
from .operator_mapper import (
    CACHE_ACCESS_HIT,
    CACHE_ACCESS_INVALIDATED,
    CACHE_ACCESS_MISS,
)
from .service import FeatureSchemaAdapterService

__all__ = [
    "ADAPT_RESULT_EMPTY",
    "ADAPT_RESULT_OK",
    "ADAPT_RESULT_PARTIAL",
    "CACHE_ACCESS_HIT",
    "CACHE_ACCESS_INVALIDATED",
    "CACHE_ACCESS_MISS",
    "ROUTE_MATCH_DECLARED",
    "ROUTE_MATCH_WINDOW",
    "AdaptedFeatureRecord",
    "AdapterCacheStats",
    "CompiledMappingPlan",
    "ContractRoutingError",
    "FeatureSchemaAdapterService",
    "RawCheckoutEvent",
]
