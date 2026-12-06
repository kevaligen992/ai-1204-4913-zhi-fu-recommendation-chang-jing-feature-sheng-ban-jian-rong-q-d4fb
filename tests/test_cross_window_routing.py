"""Cross-window contract routing & adapter entry adjudication tests.

Covers the system ruling for mixed old/new messages straddling a version window:
- request_ts-anchored routing; late old-contract messages keep the old contract;
- not-yet-effective (DRAFT/future) contracts can never adapt a request;
- receipts stamp the exact contract version/revision and the adaptation result;
- compound (source, target) cache keys isolate concurrent different-target plans;
- rule updates and explicit invalidation evict stale plans immediately.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
import tempfile
import unittest

from pay_risk_features.contract_version_store import ContractVersionStoreService
from pay_risk_features.core import SchemaWalDatabase, default_sample_dir, load_policy_config
from pay_risk_features.feature_schema_adapter import (
    ADAPT_RESULT_OK,
    ADAPT_RESULT_PARTIAL,
    CACHE_ACCESS_HIT,
    CACHE_ACCESS_INVALIDATED,
    CACHE_ACCESS_MISS,
    ROUTE_MATCH_DECLARED,
    ROUTE_MATCH_WINDOW,
    ContractRoutingError,
    FeatureSchemaAdapterService,
)


def _v1_payload() -> dict:
    return {
        "ord_amt_fen": 3800,
        "cpn_disc_fen": 500,
        "u_pay_30d_fen": 42000,
        "m_refund_bps_7d": 120,
        "u_redeem_pct": 34.5,
        "dev_risk_100": 14.0,
    }


def _v2_payload() -> dict:
    return {
        "order_amount_yuan": 128.5,
        "coupon_discount_yuan": 15.0,
        "user_30d_pay_amount_yuan": 960.0,
        "merchant_refund_rate_7d": 0.024,
        "user_coupon_redeem_ratio": 0.42,
        "device_risk_score": 0.09,
    }


def _event(
    event_id: str,
    request_ts: str,
    schema_version: str,
    payload: dict,
) -> dict:
    return {
        "event_id": event_id,
        "request_ts": request_ts,
        "feature_as_of_ts": request_ts,
        "schema_version": schema_version,
        "merchant_id": "MCH_UT",
        "category_id": "CAT_UT",
        "payload": payload,
    }


class TestCrossWindowRoutingAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = SchemaWalDatabase(Path(self._tmp.name) / "crosswindow.sqlite3")
        self.contracts = ContractVersionStoreService(self.db)
        self.policy = load_policy_config()
        with (default_sample_dir() / "schema_contracts_v1_v2.json").open("r", encoding="utf-8") as handle:
            bundle = json.load(handle)
        self.contracts.bootstrap_contracts(bundle["contracts"])
        self.adapter = FeatureSchemaAdapterService(self.contracts, self.policy)
        # v1 window: [2026-01-01, 2026-06-01); v2 window: [2026-06-01, 2027-01-01).
        self.inside_v1 = "2026-05-30T12:00:00Z"
        self.boundary = "2026-06-01T00:00:00Z"
        self.after_window = "2026-12-04T09:10:00Z"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------ receipt
    def test_receipt_stamps_contract_version_revision_window_and_adapt_result(self) -> None:
        event = _event("e_decl", self.inside_v1, "v1.0", _v1_payload())
        receipt = self.adapter.adapt_event(event, target_version="v2.0")

        self.assertEqual(receipt.source_schema_version, "v1.0")
        self.assertEqual(receipt.target_schema_version, "v2.0")
        self.assertEqual(receipt.contract_revision, 1)
        self.assertEqual(receipt.effective_start_ts, "2026-01-01T00:00:00Z")
        self.assertEqual(receipt.effective_end_ts, "2026-06-01T00:00:00Z")
        self.assertEqual(receipt.route_match_basis, ROUTE_MATCH_DECLARED)
        self.assertEqual(receipt.cache_access, CACHE_ACCESS_MISS)
        self.assertEqual(receipt.adapt_result, ADAPT_RESULT_OK)
        self.assertEqual(receipt.null_field_count, 0)
        self.assertEqual(receipt.mapped_field_count, 8)
        # every stamped field is serialized on the wire receipt
        receipt_dict = receipt.to_dict()
        for key in (
            "source_schema_version",
            "target_schema_version",
            "contract_revision",
            "effective_start_ts",
            "effective_end_ts",
            "route_match_basis",
            "cache_access",
            "adapt_result",
            "null_fields",
            "contract_digest",
            "cache_fingerprint",
        ):
            self.assertIn(key, receipt_dict)

    def test_partial_null_adaptation_result_is_reported_not_silent(self) -> None:
        # v1.0 raw payload forced through the v2.0 contract: v2 identity rules find no
        # matching canonical fields -> every mapped target is null, diagnosed explicitly.
        broken = _event("e_null", self.after_window, "v2.0", _v1_payload())
        receipt = self.adapter.adapt_event(broken, target_version="v2.0")
        self.assertEqual(receipt.adapt_result, ADAPT_RESULT_PARTIAL)
        self.assertGreater(receipt.null_field_count, 0)
        self.assertIn("order_amount_yuan", receipt.null_fields)
        # sanity: correct v1 contract would NOT produce those nulls
        good = self.adapter.adapt_event(
            _event("e_good", self.after_window, "v1.0", _v1_payload()),
            target_version="v2.0",
        )
        self.assertEqual(good.adapt_result, ADAPT_RESULT_OK)
        self.assertEqual(good.null_field_count, 0)

    # ------------------------------------------------- request_ts window semantics
    def test_half_open_boundary_resolves_v1_before_and_v2_at_start(self) -> None:
        before = self.adapter.adapt_event(
            _event("e_b", "2026-05-31T23:59:59Z", "unknown.ver", _v1_payload()),
            target_version="v2.0",
        )
        at = self.adapter.adapt_event(
            _event("e_a", self.boundary, "unknown.ver", _v2_payload()),
            target_version="v2.0",
        )
        self.assertEqual(before.source_schema_version, "v1.0")
        self.assertEqual(before.route_match_basis, ROUTE_MATCH_WINDOW)
        self.assertEqual(at.source_schema_version, "v2.0")
        self.assertEqual(at.route_match_basis, ROUTE_MATCH_WINDOW)

    def test_late_old_contract_message_keeps_old_contract_after_window_closed(self) -> None:
        # A v1.0 message that arrives well after the v2 window opened must still be
        # adapted with the v1.0 contract (no silent new-field -> null remap).
        late = _event("e_late", self.after_window, "v1.0", _v1_payload())
        receipt = self.adapter.adapt_event(late, target_version="v2.0")
        self.assertEqual(receipt.source_schema_version, "v1.0")
        self.assertEqual(receipt.route_match_basis, ROUTE_MATCH_DECLARED)
        self.assertAlmostEqual(receipt.mapped_features["order_amount_yuan"], 38.0, places=6)
        self.assertEqual(receipt.adapt_result, ADAPT_RESULT_OK)

    def test_retired_old_contract_still_serves_late_message(self) -> None:
        v1 = self.contracts.get_contract_by_version("v1.0")
        self.contracts.retire_contract(v1.contract_id, expected_revision=v1.revision)
        receipt = self.adapter.adapt_event(
            _event("e_retired", self.after_window, "v1.0", _v1_payload()),
            target_version="v2.0",
        )
        self.assertEqual(receipt.source_schema_version, "v1.0")
        self.assertEqual(receipt.contract_revision, 2)
        self.assertAlmostEqual(receipt.mapped_features["order_amount_yuan"], 38.0, places=6)

    # ------------------------------------------------- not-yet-effective contracts
    def test_draft_future_contract_cannot_adapt_any_request(self) -> None:
        future_contract = {
            "contract_id": "checkout_coupon_v3_draft",
            "schema_version": "v3.0",
            "effective_start_ts": "2027-06-01T00:00:00Z",
            "effective_end_ts": "2028-01-01T00:00:00Z",
            "status": "DRAFT",
            "feature_specs": [
                {"name": "order_amount_yuan", "dtype": "float", "unit": "yuan", "required": True}
            ],
            "mapping_rules": [
                {"op": "identity", "source": "order_amount_yuan", "target": "order_amount_yuan"}
            ],
        }
        self.contracts.register_contract(future_contract)

        # explicit declaration of the not-yet-effective contract is refused
        with self.assertRaises(ContractRoutingError) as ctx:
            self.adapter.adapt_event(
                _event("e_future", self.inside_v1, "v3.0", _v2_payload()),
                target_version="v2.0",
            )
        self.assertEqual(ctx.exception.reason, "declared_contract_not_effective_draft")

        # and it must never win window fallback either (not in effective resolution)
        resolved = self.contracts.resolve_effective_contract(self.inside_v1)
        self.assertEqual(resolved.schema_version, "v1.0")

    def test_undeclared_version_without_covering_window_is_rejected(self) -> None:
        with self.assertRaises(ContractRoutingError) as ctx:
            self.adapter.adapt_event(
                _event("e_gap", "2025-01-01T00:00:00Z", "ghost.version", _v1_payload()),
                target_version="v2.0",
            )
        self.assertEqual(ctx.exception.reason, "no_effective_contract_for_request_ts")

    # -------------------------------------------------------- cache compound key
    def test_compound_cache_key_isolates_different_target_versions(self) -> None:
        event = _event("e_iso", self.inside_v1, "v1.0", _v1_payload())
        # two distinct target versions compile two independent plans under one source
        r_a = self.adapter.adapt_event(event, target_version="v2.0")
        r_b = self.adapter.adapt_event(event, target_version="v1.0")
        self.assertEqual(r_a.cache_access, CACHE_ACCESS_MISS)
        self.assertEqual(r_b.cache_access, CACHE_ACCESS_MISS)
        self.assertNotEqual(r_a.cache_fingerprint, r_b.cache_fingerprint)

        # re-requesting each target hits its own entry; neither overwrote the other
        r_a2 = self.adapter.adapt_event(event, target_version="v2.0")
        r_b2 = self.adapter.adapt_event(event, target_version="v1.0")
        self.assertEqual(r_a2.cache_access, CACHE_ACCESS_HIT)
        self.assertEqual(r_b2.cache_access, CACHE_ACCESS_HIT)
        stats = self.adapter.cache_stats()
        self.assertEqual(stats.active_entries, 2)
        self.assertEqual(stats.misses, 2)
        self.assertEqual(stats.hits, 2)

    def test_same_batch_same_contract_compiles_once_then_hits(self) -> None:
        events = [
            _event(f"e_batch_{i}", self.inside_v1, "v1.0", _v1_payload())
            for i in range(5)
        ]
        receipts = self.adapter.adapt_batch(events, target_version="v2.0")
        self.assertEqual([r.cache_access for r in receipts], [CACHE_ACCESS_MISS] + [CACHE_ACCESS_HIT] * 4)
        stats = self.adapter.cache_stats()
        self.assertEqual(stats.misses, 1)
        self.assertEqual(stats.hits, 4)
        self.assertTrue(all(r.contract_digest == receipts[0].contract_digest for r in receipts))

    def test_rule_update_invalidates_stale_plan_and_recompiles(self) -> None:
        event = _event("e_upd", self.inside_v1, "v1.0", _v1_payload())
        first = self.adapter.adapt_event(event, target_version="v2.0")
        v1 = self.contracts.get_contract_by_version("v1.0")
        new_rules = [dict(r) for r in v1.mapping_rules]
        for rule in new_rules:
            if rule.get("target") == "order_amount_yuan":
                rule["offset"] = 1.5
        self.contracts.update_contract(
            contract_id=v1.contract_id,
            expected_revision=v1.revision,
            mapping_rules=new_rules,
        )
        second = self.adapter.adapt_event(event, target_version="v2.0")
        self.assertEqual(second.cache_access, CACHE_ACCESS_INVALIDATED)
        self.assertNotEqual(first.cache_fingerprint, second.cache_fingerprint)
        self.assertEqual(second.contract_revision, 2)
        self.assertAlmostEqual(second.mapped_features["order_amount_yuan"], 39.5, places=6)

    def test_explicit_invalidate_evicts_all_plans_for_contract(self) -> None:
        self.adapter.adapt_event(
            _event("e_x1", self.inside_v1, "v1.0", _v1_payload()),
            target_version="v2.0",
        )
        self.adapter.adapt_event(
            _event("e_x2", self.inside_v1, "v1.0", _v1_payload()),
            target_version="v1.0",
        )
        self.assertEqual(self.adapter.cache_stats().active_entries, 2)
        evicted = self.adapter.invalidate_contract_cache("v1.0")
        self.assertEqual(evicted, 2)
        self.assertEqual(self.adapter.cache_stats().active_entries, 0)
        again = self.adapter.adapt_event(
            _event("e_x3", self.inside_v1, "v1.0", _v1_payload()),
            target_version="v2.0",
        )
        self.assertEqual(again.cache_access, CACHE_ACCESS_MISS)

    def test_concurrent_different_target_versions_do_not_overwrite_cache(self) -> None:
        event = _event("e_conc", self.inside_v1, "v1.0", _v1_payload())
        barrier = threading.Barrier(8)
        errors: list[BaseException] = []
        receipts: list = []
        lock = threading.Lock()

        def worker(target_version: str) -> None:
            try:
                barrier.wait()
                for _ in range(50):
                    receipt = self.adapter.adapt_event(event, target_version=target_version)
                    with lock:
                        receipts.append((target_version, receipt.target_schema_version,
                                         receipt.cache_fingerprint))
            except BaseException as exc:  # pragma: no cover - failure capture
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=("v2.0",)) for _ in range(4)
        ] + [
            threading.Thread(target=worker, args=("v1.0",)) for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        # every response stays bound to its own requested target (no cross-overwrite)
        for requested, actual, _fingerprint in receipts:
            self.assertEqual(actual, requested)
        # exactly two independent compound-key entries survive
        self.assertEqual(self.adapter.cache_stats().active_entries, 2)
        fingerprints = {fp for _, _, fp in receipts}
        self.assertEqual(len(fingerprints), 2)


if __name__ == "__main__":
    unittest.main()
