"""Service facade coordinating contract lookup and cross-version feature adaptation.

Cross-window routing adjudication (binding):
- A message's declared ``schema_version`` identifies its wire format and is
  authoritative once that contract is published (ACTIVE or RETIRED). A late
  old-contract message crossing a version window is therefore still adapted
  through the old contract and cannot have its legacy fields silently mapped to
  null by the new contract.
- A never-published DRAFT / future-dated contract cannot serve any request,
  including a late old message, even if it is the newest contract in the store.
- When no version is declared, routing falls back to the unique published
  contract whose half-open window ``[start, end)`` covers the event's
  ``request_ts`` (request creation time), never the wall-clock arrival time.
"""

from __future__ import annotations

from typing import Any

from pay_risk_features.contract_version_store.contracts import ContractRecord
from pay_risk_features.contract_version_store.service import ContractVersionStoreService

from .contracts import (
    ROUTE_MATCH_DECLARED,
    ROUTE_MATCH_WINDOW,
    AdaptedFeatureRecord,
    AdapterCacheStats,
    ContractRoutingError,
    RawCheckoutEvent,
)
from .operator_mapper import FeatureOperatorMapper


class FeatureSchemaAdapterService:
    """Adapts heterogeneous schema version checkout events to the active target schema."""

    def __init__(
        self,
        contract_service: ContractVersionStoreService,
        policy: dict[str, Any],
    ) -> None:
        self._contract_service = contract_service
        self._policy = dict(policy)
        self._mapper = FeatureOperatorMapper(self._policy)

    def refresh_policy(self, new_policy: dict[str, Any]) -> None:
        """Apply updated policy parameters and trigger digest-driven cache invalidation."""
        self._policy = dict(new_policy)
        self._mapper.update_policy(self._policy)

    def target_schema_version(self) -> str:
        return str(self._policy.get("target_schema_version", "v2.0"))

    def resolve_source_contract(
        self,
        event: RawCheckoutEvent,
    ) -> tuple[ContractRecord, str]:
        """Bind the event to the contract lawfully governing its wire format.

        Routing adjudication (anchored on ``request_ts``, never wall-clock arrival):

        1. **Declared schema version is authoritative.** The message's own
           ``schema_version`` identifies its wire format, so a published contract
           (ACTIVE or RETIRED) with that version is always used — including when a
           late old-contract message crosses a version window. This is what prevents
           the legacy fields of a just-crossed-window late message from being mapped
           to null through the new contract's field set.
        2. **Never-published contracts are forbidden.** A DRAFT (including a
           future-dated not-yet-effective) contract cannot serve any request,
           especially a late old message; it is rejected rather than applied.
        3. **Window-anchored fallback.** When the declared version is unknown to the
           store, the unique ACTIVE/RETIRED contract whose half-open window
           ``[start, end)`` covers ``request_ts`` is selected. DRAFT/future contracts
           never participate, so an arrival-time contract cannot leak backward.

        Raises :class:`ContractRoutingError` when no lawful contract can be bound.
        """
        declared = event.schema_version
        # 1) Explicitly declared version: authoritative once the contract is published.
        try:
            declared_contract = self._contract_service.get_contract_by_version(declared)
        except KeyError:
            declared_contract = None

        if declared_contract is not None:
            if declared_contract.status == "DRAFT":
                raise ContractRoutingError(
                    f"Event {event.event_id} declares {declared} but that contract is DRAFT "
                    f"and is not effective at request_ts {event.request_ts}; a not-yet-effective "
                    "contract must never adapt a request (late old-message guard)",
                    event_id=event.event_id,
                    request_ts=event.request_ts,
                    declared_version=declared,
                    reason="declared_contract_not_effective_draft",
                )
            # ACTIVE or RETIRED: published and therefore lawfully governs this wire
            # format even when request_ts is outside its window (cross-window late msg).
            return declared_contract, ROUTE_MATCH_DECLARED

        # 2) Unknown/undeclared version: half-open window match on request_ts.
        #    DRAFT (incl. not-yet-effective future) contracts never participate.
        try:
            window_contract = self._contract_service.resolve_effective_contract(event.request_ts)
        except LookupError as exc:
            raise ContractRoutingError(
                f"No effective schema contract covers request_ts {event.request_ts} for event "
                f"{event.event_id}",
                event_id=event.event_id,
                request_ts=event.request_ts,
                declared_version=declared,
                reason="no_effective_contract_for_request_ts",
            ) from exc
        return window_contract, ROUTE_MATCH_WINDOW

    def adapt_event(
        self,
        raw_event: dict[str, Any] | RawCheckoutEvent,
        target_version: str | None = None,
    ) -> AdaptedFeatureRecord:
        event = (
            raw_event
            if isinstance(raw_event, RawCheckoutEvent)
            else RawCheckoutEvent.from_dict(raw_event)
        )
        source_contract, route_basis = self.resolve_source_contract(event)
        resolved_target = target_version or self.target_schema_version()
        plan, cache_access = self._mapper.get_or_compile_plan(source_contract, resolved_target)
        return self._mapper.apply_plan(
            event,
            source_contract,
            plan,
            route_match_basis=route_basis,
            cache_access=cache_access,
        )

    def adapt_batch(
        self,
        raw_events: list[dict[str, Any] | RawCheckoutEvent],
        target_version: str | None = None,
    ) -> list[AdaptedFeatureRecord]:
        return [self.adapt_event(item, target_version=target_version) for item in raw_events]

    def invalidate_contract_cache(self, schema_version: str) -> int:
        """Evict cached plans for a source contract after a rule update/revision bump."""
        return self._mapper.invalidate_contract(schema_version)

    def invalidate_all_caches(self) -> int:
        """Evict every cached operator plan (e.g. after a full policy replacement)."""
        return self._mapper.invalidate_all()

    def cache_stats(self) -> AdapterCacheStats:
        return self._mapper.cache_stats()
