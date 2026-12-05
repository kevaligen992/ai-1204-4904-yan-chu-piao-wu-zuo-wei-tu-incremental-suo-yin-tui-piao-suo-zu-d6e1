"""Command-line entry point for ticket_seat_index (demo, degraded, publish, search, rollback)."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

from ticket_seat_index.concert_index_reader.contracts import SeatSearchQuery
from ticket_seat_index.concert_index_reader.service import ConcertIndexReaderService
from ticket_seat_index.core.epoch_store_db import EpochStoreDB, load_policy, parse_utc_timestamp
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_delta_ingestor.service import SeatDeltaIngestorService
from ticket_seat_index.seat_rollback_engine.contracts import WrongPriceScope
from ticket_seat_index.seat_rollback_engine.service import SeatRollbackEngineService
from ticket_seat_index.ticketing_index_audit.service import TicketingIndexAuditService
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _build_services(db_path: Path, policy_path: Path | None = None) -> dict[str, Any]:
    policy = load_policy(policy_path or (_project_root() / "configs/seat_index_policy.json"))
    store = EpochStoreDB(db_path)
    ingestor = SeatDeltaIngestorService()
    builder = ZonePostingBuilderService(policy=policy)
    epochs = ManifestEpochSwitchService(store=store, policy=policy)
    tombstones = HoldTombstoneWriterService(store=store, policy=policy)
    rollback = SeatRollbackEngineService(
        store=store,
        epoch_service=epochs,
        tombstone_service=tombstones,
        policy=policy,
    )
    reader = ConcertIndexReaderService(
        epoch_service=epochs,
        tombstone_service=tombstones,
        policy=policy,
    )
    audit = TicketingIndexAuditService(
        store=store,
        epoch_service=epochs,
        tombstone_service=tombstones,
        rollback_service=rollback,
        reader_service=reader,
    )
    return {
        "policy": policy,
        "store": store,
        "ingestor": ingestor,
        "builder": builder,
        "epochs": epochs,
        "tombstones": tombstones,
        "rollback": rollback,
        "reader": reader,
        "audit": audit,
    }


def run_demo_scenario(db_path: Path | None = None) -> dict[str, Any]:
    """Run end-to-end publish -> tombstone -> search -> audit -> emergency rollback demo."""
    root = _project_root()
    sample_dir = root / "sample_data"
    with tempfile.TemporaryDirectory(prefix="seat_idx_demo_") as tmp_dir:
        target_db = db_path or (Path(tmp_dir) / "demo.sqlite3")
        svc = _build_services(target_db)

        init_batch = svc["ingestor"].ingest_file(sample_dir / "initial_seat_deltas.json")
        seg1 = svc["builder"].build_segment(
            show_id=init_batch.show_id,
            batch_id=init_batch.batch_id,
            deltas=init_batch.accepted,
        )
        pub1 = svc["epochs"].publish_segment(
            segment=seg1,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T12:00:00Z",
        )
        assert pub1.manifest is not None

        inc_batch = svc["ingestor"].ingest_file(sample_dir / "incremental_release_batch.json")
        seg2 = svc["builder"].build_segment(
            show_id=inc_batch.show_id,
            batch_id=inc_batch.batch_id,
            deltas=inc_batch.accepted,
            base_segment=seg1,
        )
        pub2 = svc["epochs"].publish_segment(
            segment=seg2,
            expected_version=pub1.manifest.version_no,
            valid_from="2026-06-01T12:00:00Z",
            valid_to="2026-06-01T16:00:00Z",
        )
        assert pub2.manifest is not None

        tomb_results = svc["tombstones"].apply_events_file(
            manifest=pub2.manifest,
            json_path=sample_dir / "hold_tombstone_events.json",
        )
        fingerprints = svc["rollback"].sync_cache_fingerprints(init_batch.show_id)

        queries_blob = json.loads((sample_dir / "concert_search_queries.json").read_text(encoding="utf-8"))
        q0 = queries_blob["queries"][0]
        search_resp, eval_rep = svc["reader"].evaluate_query(
            query=SeatSearchQuery(
                show_id=init_batch.show_id,
                query_text=q0["query_text"],
                target_price_yuan=q0["target_price_yuan"],
                max_price_yuan=q0["max_price_yuan"],
                require_accessibility=q0["require_accessibility"],
                top_k=q0["top_k"],
                as_of_ts=parse_utc_timestamp("2026-06-01T13:10:00Z"),
            ),
            relevant_seat_ids=q0["relevant_seat_ids"],
        )

        audit_pre = svc["audit"].reconcile_show(init_batch.show_id, as_of="2026-06-01T13:10:00Z")

        voucher = svc["rollback"].execute_emergency_rollback(
            show_id=init_batch.show_id,
            target_epoch_id=pub1.manifest.epoch_id,
            reason="payment_gateway_lock_batch_timeout",
        )
        audit_post = svc["audit"].reconcile_show(init_batch.show_id, as_of="2026-06-01T13:12:00Z")

        return {
            "mode": "demo",
            "journal_mode": svc["store"].journal_mode(),
            "show_id": init_batch.show_id,
            "epoch_1": pub1.manifest.to_dict(),
            "epoch_2": pub2.manifest.to_dict(),
            "tombstones_applied": len(tomb_results),
            "cache_stages_registered": sorted(fingerprints.keys()),
            "search_epoch_2": search_resp.to_dict(),
            "evaluation_epoch_2": eval_rep.to_dict(),
            "audit_pre_rollback": {
                "audit_id": audit_pre.audit_id,
                "conserved": audit_pre.conserved,
                "expected_searchable_seats": audit_pre.expected_searchable_seats,
                "actual_searchable_seats": audit_pre.actual_searchable_seats,
            },
            "rollback_voucher": voucher.to_dict(),
            "audit_post_rollback": {
                "audit_id": audit_post.audit_id,
                "active_epoch_id": audit_post.active_epoch_id,
                "conserved": audit_post.conserved,
                "expected_searchable_seats": audit_post.expected_searchable_seats,
                "actual_searchable_seats": audit_post.actual_searchable_seats,
            },
        }


def run_degraded_scenario() -> dict[str, Any]:
    """Exercise all degraded inputs and engineering trap boundaries with structured diagnostics."""
    root = _project_root()
    sample_dir = root / "sample_data"
    with tempfile.TemporaryDirectory(prefix="seat_idx_deg_") as tmp_dir:
        svc = _build_services(Path(tmp_dir) / "degraded.sqlite3")

        deg_batch = svc["ingestor"].ingest_file(sample_dir / "degraded_seat_deltas.json")
        seg = svc["builder"].build_segment(
            show_id=deg_batch.show_id,
            batch_id=deg_batch.batch_id,
            deltas=deg_batch.accepted,
        )
        probs, log_z = svc["builder"].normalize_priority_logits([500.0, -500.0, 0.0])

        pub = svc["epochs"].publish_segment(
            segment=seg,
            expected_version=0,
            valid_from="2026-06-01T09:00:00Z",
            valid_to="2026-06-01T14:00:00Z",
            raise_on_conflict=False,
        )
        assert pub.manifest is not None

        stale_decision = svc["epochs"].publish_segment(
            segment=seg,
            expected_version=0,
            valid_from="2026-06-01T14:00:00Z",
            valid_to="2026-06-01T18:00:00Z",
            raise_on_conflict=False,
        )
        overlap_decision = svc["epochs"].publish_segment(
            segment=seg,
            expected_version=pub.manifest.version_no,
            valid_from="2026-06-01T11:00:00Z",
            valid_to="2026-06-01T16:00:00Z",
            raise_on_conflict=False,
        )

        svc["rollback"].sync_cache_fingerprints(deg_batch.show_id)
        mutated_policy = json.loads(json.dumps(svc["policy"]))
        mutated_policy["bm25"]["k1"] = 2.1
        cache_check = svc["rollback"].validate_cache_stage(
            stage_name="segment_postings",
            show_id=deg_batch.show_id,
            policy_override=mutated_policy,
        )

        empty_resp, empty_eval = svc["reader"].evaluate_query(
            query=SeatSearchQuery(
                show_id=deg_batch.show_id,
                query_text="不存在的包厢标签",
                top_k=5,
                as_of_ts=parse_utc_timestamp("2026-06-01T12:00:00Z"),
            ),
            relevant_seat_ids=[],
        )

        return {
            "mode": "degraded",
            "quarantined_reason_codes": [q.reason_code for q in deg_batch.quarantined],
            "accepted_count": len(deg_batch.accepted),
            "stable_softmax_extreme": {"probs": [round(p, 8) for p in probs], "log_z": round(log_z, 6)},
            "stale_cas_decision": stale_decision.to_dict(),
            "window_overlap_decision": overlap_decision.to_dict(),
            "cache_invalidation_check": cache_check.to_dict(),
            "empty_hit_response_status": empty_resp.status_code,
            "empty_hit_eval": empty_eval.to_dict(),
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ticket_seat_index", description="Concert seat incremental index CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run full end-to-end publish/tombstone/search/rollback/audit demo")
    sub.add_parser("degraded", help="Run degraded boundary & trap diagnostic scenario")

    pub_p = sub.add_parser("publish", help="Ingest a delta JSON batch and publish a new generational epoch")
    pub_p.add_argument("--deltas", required=True, help="Path to delta batch JSON file")
    pub_p.add_argument("--as-of", default=None, help="Optional ISO-8601 causal cutoff timestamp")
    pub_p.add_argument("--valid-from", default="2026-06-01T09:00:00Z", help="Effective window start (UTC)")
    pub_p.add_argument("--valid-to", default="2026-06-01T12:00:00Z", help="Effective window end (UTC)")
    pub_p.add_argument("--db", default=os.environ.get("TICKET_INDEX_DB", "./data/ticket_seat_index.sqlite3"))

    search_p = sub.add_parser("search", help="Search available seats from the active epoch")
    search_p.add_argument("--show-id", default="SH-ARENA-20260718")
    search_p.add_argument("--query", required=True)
    search_p.add_argument("--target-price", type=float, default=None)
    search_p.add_argument("--max-price", type=float, default=None)
    search_p.add_argument("--top-k", type=int, default=5)
    search_p.add_argument("--db", default=os.environ.get("TICKET_INDEX_DB", "./data/ticket_seat_index.sqlite3"))

    rb_p = sub.add_parser("rollback", help="Trigger emergency rollback to an earlier epoch")
    rb_p.add_argument("--show-id", default="SH-ARENA-20260718")
    rb_p.add_argument("--target-epoch", type=int, required=True)
    rb_p.add_argument("--reason", default="emergency_operator_rollback")
    rb_p.add_argument("--rollback-no", default=None, help="Idempotent rollback order number (回滚单号)")
    rb_p.add_argument(
        "--scope-mode",
        default="auto",
        choices=["auto", "adjudicated", "full-epoch", "full", "wrong-zone", "selective"],
        help="Blast-radius ruling: auto=system adjudicates; full-epoch=void all version locks; "
        "wrong-zone=only wrong-price zones with cross-zone order split",
    )
    rb_p.add_argument("--wrong-zone", action="append", default=[], help="Erroneous-price zone code (repeatable)")
    rb_p.add_argument("--wrong-price-band", action="append", default=[], help="Erroneous price band code (repeatable)")
    rb_p.add_argument("--price-min", type=float, default=None, help="Wrong-price scope lower bound (inclusive)")
    rb_p.add_argument("--price-max", type=float, default=None, help="Wrong-price scope upper bound (exclusive)")
    rb_p.add_argument("--wrong-seat", action="append", default=[], help="Explicit affected seat id (repeatable)")
    rb_p.add_argument("--as-of", default=None, help="Causal adjudication timestamp (ISO-8601)")
    rb_p.add_argument("--dry-run", action="store_true", help="Adjudicate the rollback scope only; do not switch or issue")
    rb_p.add_argument("--db", default=os.environ.get("TICKET_INDEX_DB", "./data/ticket_seat_index.sqlite3"))

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        payload = run_demo_scenario()
    elif args.command == "degraded":
        payload = run_degraded_scenario()
    elif args.command == "publish":
        svc = _build_services(Path(args.db))
        batch = svc["ingestor"].ingest_file(args.deltas, as_of_override=args.as_of)
        active = svc["epochs"].load_active_segment(batch.show_id)
        base_seg = active[1] if active else None
        expected_ver = active[0].version_no if active else 0
        seg = svc["builder"].build_segment(
            show_id=batch.show_id,
            batch_id=batch.batch_id,
            deltas=batch.accepted,
            base_segment=base_seg,
        )
        decision = svc["epochs"].publish_segment(
            segment=seg,
            expected_version=expected_ver,
            valid_from=args.valid_from,
            valid_to=args.valid_to,
            raise_on_conflict=False,
        )
        if decision.accepted:
            svc["rollback"].sync_cache_fingerprints(batch.show_id)
        payload = {"batch": batch.to_dict(), "publish_decision": decision.to_dict()}
    elif args.command == "search":
        svc = _build_services(Path(args.db))
        resp = svc["reader"].search(
            SeatSearchQuery(
                show_id=args.show_id,
                query_text=args.query,
                target_price_yuan=args.target_price,
                max_price_yuan=args.max_price,
                top_k=args.top_k,
            )
        )
        payload = resp.to_dict()
    elif args.command == "rollback":
        svc = _build_services(Path(args.db))
        scope = None
        if (
            args.wrong_zone
            or args.wrong_price_band
            or args.price_min is not None
            or args.price_max is not None
            or args.wrong_seat
        ):
            scope = WrongPriceScope(
                zone_codes=tuple(args.wrong_zone),
                price_band_codes=tuple(args.wrong_price_band),
                price_min_yuan=args.price_min,
                price_max_yuan=args.price_max,
                seat_ids=tuple(args.wrong_seat),
            )
        if args.dry_run:
            decision = svc["rollback"].adjudicate_rollback_scope(
                show_id=args.show_id,
                target_epoch_id=args.target_epoch,
                scope=scope,
                scope_mode=args.scope_mode,
                as_of_ts=args.as_of,
            )
            payload = {"dry_run": True, "scope_decision": decision.to_dict()}
        else:
            voucher = svc["rollback"].execute_emergency_rollback(
                show_id=args.show_id,
                target_epoch_id=args.target_epoch,
                reason=args.reason,
                rollback_no=args.rollback_no,
                scope=scope,
                scope_mode=args.scope_mode,
                as_of_ts=args.as_of,
            )
            payload = voucher.to_dict()
    else:
        raise ValueError(f"Unsupported command: {args.command}")

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
