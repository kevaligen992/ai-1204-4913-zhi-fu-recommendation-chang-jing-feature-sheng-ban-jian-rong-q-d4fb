"""Data contracts for cross-version feature schema mapping and cache digests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Adjudication outcome labels carried on every adaptation receipt.
ADAPT_RESULT_OK = "ok"
ADAPT_RESULT_PARTIAL = "partial_nulls"
ADAPT_RESULT_EMPTY = "empty_payload"

VALID_ADAPT_RESULTS: frozenset[str] = frozenset(
    {ADAPT_RESULT_OK, ADAPT_RESULT_PARTIAL, ADAPT_RESULT_EMPTY}
)

# Contract routing resolution labels (how the source contract was selected).
ROUTE_MATCH_DECLARED = "declared_version"
ROUTE_MATCH_WINDOW = "request_ts_window_fallback"

VALID_ROUTE_MATCHES: frozenset[str] = frozenset(
    {ROUTE_MATCH_DECLARED, ROUTE_MATCH_WINDOW}
)


class ContractRoutingError(LookupError):
    """Raised when no contract can be lawfully bound to an event at its request_ts.

    Covers two cross-window cases:
    - no ACTIVE contract effective window covers the event's request timestamp;
    - the event explicitly declares a schema version whose active window does
      not cover the request timestamp (e.g. an old-version event arriving after
      the new contract window, or a not-yet-effective future contract).
    """

    def __init__(
        self,
        message: str,
        *,
        event_id: str = "",
        request_ts: str = "",
        declared_version: str = "",
        reason: str = "no_active_contract_for_request_ts",
    ) -> None:
        super().__init__(message)
        self.event_id = event_id
        self.request_ts = request_ts
        self.declared_version = declared_version
        self.reason = reason


@dataclass(frozen=True)
class RawCheckoutEvent:
    """Raw checkout coupon recommendation request event prior to schema adaptation."""

    event_id: str
    request_ts: str
    feature_as_of_ts: str
    schema_version: str
    merchant_id: str
    category_id: str
    payload: dict[str, Any]
    bill_settle_ts: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RawCheckoutEvent":
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            raise ValueError(f"Event {raw.get('event_id')} payload must be a JSON object")
        return cls(
            event_id=str(raw["event_id"]).strip(),
            request_ts=str(raw["request_ts"]).strip(),
            feature_as_of_ts=str(raw.get("feature_as_of_ts") or raw["request_ts"]).strip(),
            bill_settle_ts=str(raw["bill_settle_ts"]).strip() if raw.get("bill_settle_ts") else None,
            schema_version=str(raw["schema_version"]).strip(),
            merchant_id=str(raw.get("merchant_id", "UNKNOWN_MCH")).strip(),
            category_id=str(raw.get("category_id", "UNKNOWN_CAT")).strip(),
            payload=dict(payload),
        )


@dataclass(frozen=True)
class CompiledMappingPlan:
    """Compiled cross-version mapping operator plan bound to a config fingerprint."""

    source_version: str
    target_version: str
    contract_revision: int
    cache_fingerprint: str
    operators: tuple[dict[str, Any], ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class AdaptedFeatureRecord:
    """Checkout feature payload adapted to target canonical feature names and units.

    The receipt explicitly stamps the contract version and revision actually used
    (resolved against the event's request_ts, never wall-clock arrival time), the
    cache fingerprint/access outcome, and a per-field null diagnosis so that a late
    old-contract message mapped through the wrong contract cannot pass silently.
    """

    event_id: str
    request_ts: str
    feature_as_of_ts: str
    bill_settle_ts: str | None
    source_schema_version: str
    target_schema_version: str
    contract_digest: str
    cache_fingerprint: str
    merchant_id: str
    category_id: str
    mapped_features: dict[str, Any]
    applied_operators: tuple[str, ...] = field(default_factory=tuple)
    unmapped_fields: tuple[str, ...] = field(default_factory=tuple)
    # --- cross-window routing receipt (new) ---
    contract_revision: int = 0
    effective_start_ts: str = ""
    effective_end_ts: str = ""
    route_match_basis: str = ROUTE_MATCH_DECLARED
    cache_access: str = "miss"
    null_fields: tuple[str, ...] = field(default_factory=tuple)
    null_field_count: int = 0
    mapped_field_count: int = 0
    adapt_result: str = ADAPT_RESULT_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "request_ts": self.request_ts,
            "feature_as_of_ts": self.feature_as_of_ts,
            "bill_settle_ts": self.bill_settle_ts,
            "source_schema_version": self.source_schema_version,
            "target_schema_version": self.target_schema_version,
            "contract_revision": self.contract_revision,
            "effective_start_ts": self.effective_start_ts,
            "effective_end_ts": self.effective_end_ts,
            "route_match_basis": self.route_match_basis,
            "contract_digest": self.contract_digest,
            "cache_fingerprint": self.cache_fingerprint,
            "cache_access": self.cache_access,
            "merchant_id": self.merchant_id,
            "category_id": self.category_id,
            "mapped_features": dict(self.mapped_features),
            "applied_operators": list(self.applied_operators),
            "unmapped_fields": list(self.unmapped_fields),
            "null_fields": list(self.null_fields),
            "null_field_count": self.null_field_count,
            "mapped_field_count": self.mapped_field_count,
            "adapt_result": self.adapt_result,
        }


@dataclass(frozen=True)
class AdapterCacheStats:
    """Observability counters for digest-keyed operator plan caching."""

    hits: int
    misses: int
    invalidations: int
    active_entries: int

    def to_dict(self) -> dict[str, int]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "active_entries": self.active_entries,
        }
