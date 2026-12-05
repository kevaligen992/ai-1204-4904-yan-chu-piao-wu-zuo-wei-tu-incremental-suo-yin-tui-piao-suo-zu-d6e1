"""Pure stdlib ThreadingHTTPServer API and testable dispatch router for ticket_seat_index."""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ticket_seat_index.concert_index_reader.contracts import SeatSearchQuery
from ticket_seat_index.concert_index_reader.service import ConcertIndexReaderService
from ticket_seat_index.core.epoch_store_db import EpochStoreDB, load_policy, parse_utc_timestamp
from ticket_seat_index.hold_tombstone_writer.service import HoldTombstoneWriterService
from ticket_seat_index.manifest_epoch_switch.contracts import EpochConflictError, StaleVersionError
from ticket_seat_index.manifest_epoch_switch.service import ManifestEpochSwitchService
from ticket_seat_index.seat_delta_ingestor.service import SeatDeltaIngestorService
from ticket_seat_index.seat_rollback_engine.contracts import (
    CacheGraphCycleError,
    RolledBackEpochReactivatedError,
    WrongPriceScope,
)
from ticket_seat_index.seat_rollback_engine.service import SeatRollbackEngineService
from ticket_seat_index.ticketing_index_audit.service import TicketingIndexAuditService
from ticket_seat_index.zone_posting_builder.service import ZonePostingBuilderService

ROUTE_TABLE: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL journal probe"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "POST", "path": "/api/deltas/ingest", "summary": "Validate concert seat delta batch (M1)"},
    {"method": "POST", "path": "/api/segments/build", "summary": "Build immutable BM25 posting segment (M2)"},
    {"method": "POST", "path": "/api/epochs/publish", "summary": "Atomically publish generational epoch (M3)"},
    {"method": "GET", "path": "/api/epochs", "summary": "List persisted epochs for a show (M3)"},
    {"method": "POST", "path": "/api/tombstones/hold", "summary": "Write epoch-bound hold lock tombstone (M4)"},
    {"method": "POST", "path": "/api/tombstones/release", "summary": "Release hold tombstone on refund (M4)"},
    {"method": "POST", "path": "/api/rollback/execute", "summary": "Execute idempotent scoped emergency rollback and issue per-seat voucher (M5)"},
    {"method": "POST", "path": "/api/rollback/issue", "summary": "Credential issuance alias for /api/rollback/execute (M5)"},
    {"method": "POST", "path": "/api/rollback/adjudicate", "summary": "Dry-run rollback blast-radius ruling and per-seat disposition (M5)"},
    {"method": "GET", "path": "/api/rollback/vouchers", "summary": "List rollback vouchers for a show (M5)"},
    {"method": "GET", "path": "/api/rollback/orders", "summary": "Fetch one rollback credential by rollback_no idempotency key (M5)"},
    {"method": "POST", "path": "/api/cache/validate", "summary": "Validate stage cache fingerprint (M5)"},
    {"method": "POST", "path": "/api/search/query", "summary": "Search active epoch excluding tombstones (M6)"},
    {"method": "POST", "path": "/api/audit/reconcile", "summary": "Run cross-module seat conservation audit (M7)"},
    {"method": "POST", "path": "/api/audit/export", "summary": "Export atomic conservation JSON report (M7)"},
]


def parse_rollback_scope_body(body: dict[str, Any]) -> tuple[str | None, WrongPriceScope | None]:
    """Extract ``(scope_mode, WrongPriceScope)`` from a rollback request body.

    Accepts a nested ``scope`` object plus flattened wrong-price criteria and the common
    ``rollback_no`` aliases are handled by the caller.
    """
    raw_scope = body.get("scope")
    scope_data: dict[str, Any] = dict(raw_scope) if isinstance(raw_scope, dict) else {}
    for key in (
        "zone_codes",
        "wrong_zone_codes",
        "zones",
        "wrong_zones",
        "price_band_codes",
        "price_bands",
        "wrong_price_bands",
        "wrong_price_band_codes",
        "price_min_yuan",
        "price_max_yuan",
        "wrong_price_min_yuan",
        "wrong_price_max_yuan",
        "seat_ids",
        "wrong_seat_ids",
    ):
        if key in body and key not in scope_data:
            scope_data[key] = body[key]
    mode = body.get("scope_mode") or (raw_scope.get("mode") if isinstance(raw_scope, dict) else None)
    scope = WrongPriceScope.from_dict(scope_data) if scope_data else None
    return (str(mode) if mode else None), scope


class SeatIndexAPIService:
    """In-process API controller exposing pure `dispatch(method, path, payload)`."""

    def __init__(self, db_path: str | Path, policy_path: str | Path | None = None) -> None:
        self.policy = load_policy(policy_path)
        self.store = EpochStoreDB(db_path)
        self.ingestor = SeatDeltaIngestorService()
        self.builder = ZonePostingBuilderService(policy=self.policy)
        self.epochs = ManifestEpochSwitchService(store=self.store, policy=self.policy)
        self.tombstones = HoldTombstoneWriterService(store=self.store, policy=self.policy)
        self.rollback = SeatRollbackEngineService(
            store=self.store,
            epoch_service=self.epochs,
            tombstone_service=self.tombstones,
            policy=self.policy,
        )
        self.reader = ConcertIndexReaderService(
            epoch_service=self.epochs,
            tombstone_service=self.tombstones,
            policy=self.policy,
        )
        self.audit = TicketingIndexAuditService(
            store=self.store,
            epoch_service=self.epochs,
            tombstone_service=self.tombstones,
            rollback_service=self.rollback,
            reader_service=self.reader,
        )

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Dispatch an HTTP request tuple directly and return `(status_code, json_body)`."""
        verb = method.upper()
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query_params = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
        body = payload if isinstance(payload, dict) else {}

        try:
            if verb == "GET" and path == "/healthz":
                return 200, {
                    "status": "ok",
                    "service": "ticket_seat_index",
                    "journal_mode": self.store.journal_mode(),
                }

            if verb == "GET" and path == "/routes":
                return 200, {"routes": ROUTE_TABLE}

            if verb == "POST" and path == "/api/deltas/ingest":
                batch = self.ingestor.ingest_batch(
                    body.get("events", []),
                    batch_id=str(body.get("batch_id", "api-batch")),
                    show_id=str(body["show_id"]),
                    as_of=body["as_of_ts"],
                )
                return 200, batch.to_dict()

            if verb == "POST" and path == "/api/segments/build":
                batch = self.ingestor.ingest_batch(
                    body.get("events", []),
                    batch_id=str(body.get("batch_id", "api-segment")),
                    show_id=str(body["show_id"]),
                    as_of=body["as_of_ts"],
                )
                active = self.epochs.load_active_segment(batch.show_id) if body.get("incremental", True) else None
                base_seg = active[1] if active else None
                seg = self.builder.build_segment(
                    show_id=batch.show_id,
                    batch_id=batch.batch_id,
                    deltas=batch.accepted,
                    base_segment=base_seg,
                )
                return 200, {"batch": batch.to_dict(), "segment": seg.to_dict()}

            if verb == "POST" and path == "/api/epochs/publish":
                batch = self.ingestor.ingest_batch(
                    body.get("events", []),
                    batch_id=str(body.get("batch_id", "api-publish")),
                    show_id=str(body["show_id"]),
                    as_of=body["as_of_ts"],
                )
                active = self.epochs.load_active_segment(batch.show_id)
                base_seg = active[1] if active else None
                seg = self.builder.build_segment(
                    show_id=batch.show_id,
                    batch_id=batch.batch_id,
                    deltas=batch.accepted,
                    base_segment=base_seg,
                )
                expected_ver = int(body.get("expected_version", self.epochs.get_current_version(batch.show_id)))
                decision = self.epochs.publish_segment(
                    segment=seg,
                    expected_version=expected_ver,
                    valid_from=body["valid_from_ts"],
                    valid_to=body["valid_to_ts"],
                    raise_on_conflict=False,
                )
                if not decision.accepted:
                    return 409, decision.to_dict()
                fps = self.rollback.sync_cache_fingerprints(batch.show_id)
                return 201, {
                    "publish_decision": decision.to_dict(),
                    "quarantined_count": len(batch.quarantined),
                    "cache_fingerprints": fps,
                }

            if verb == "GET" and path == "/api/epochs":
                show_id = query_params.get("show_id", "")
                if not show_id:
                    return 400, {"error": "show_id query parameter is required"}
                manifests = self.epochs.list_epochs(show_id)
                return 200, {
                    "show_id": show_id,
                    "current_version": self.epochs.get_current_version(show_id),
                    "epochs": [m.to_dict() for m in manifests],
                }

            if verb == "POST" and path == "/api/tombstones/hold":
                manifest = self.epochs.get_active_manifest(str(body["show_id"]))
                if manifest is None:
                    return 404, {"error": "No active epoch for show_id"}
                res = self.tombstones.apply_hold(
                    manifest=manifest,
                    tombstone_id=str(body["tombstone_id"]),
                    seat_id=str(body["seat_id"]),
                    order_ref=str(body["order_ref"]),
                    reason=str(body.get("reason", "hold_lock")),
                    created_at=body["created_ts"],
                    ttl_seconds=body.get("ttl_seconds"),
                )
                code = 200 if res.applied else 409
                return code, res.to_dict()

            if verb == "POST" and path == "/api/tombstones/release":
                manifest = self.epochs.get_active_manifest(str(body["show_id"]))
                if manifest is None:
                    return 404, {"error": "No active epoch for show_id"}
                res = self.tombstones.release_hold(
                    manifest=manifest,
                    tombstone_id=str(body["tombstone_id"]),
                    seat_id=str(body["seat_id"]),
                    order_ref=str(body["order_ref"]),
                    reason=str(body.get("reason", "refund_release")),
                    created_at=body["created_ts"],
                )
                return 200, res.to_dict()

            if verb == "POST" and path in ("/api/rollback/execute", "/api/rollback/issue"):
                scope_mode, scope = parse_rollback_scope_body(body)
                rollback_no = body.get("rollback_no") or body.get("rollback_order_no") or body.get("order_no")
                voucher = self.rollback.execute_emergency_rollback(
                    show_id=str(body["show_id"]),
                    target_epoch_id=int(body["target_epoch_id"]),
                    reason=str(body.get("reason", "emergency_rollback")),
                    expected_version=body.get("expected_version"),
                    rollback_no=str(rollback_no) if rollback_no else None,
                    scope=scope,
                    scope_mode=scope_mode,
                    as_of_ts=body.get("as_of_ts"),
                )
                return 200, voucher.to_dict()

            if verb == "POST" and path == "/api/rollback/adjudicate":
                scope_mode, scope = parse_rollback_scope_body(body)
                decision = self.rollback.adjudicate_rollback_scope(
                    show_id=str(body["show_id"]),
                    target_epoch_id=int(body["target_epoch_id"]),
                    scope=scope,
                    scope_mode=scope_mode,
                    as_of_ts=body.get("as_of_ts"),
                )
                return 200, decision.to_dict()

            if verb == "GET" and path == "/api/rollback/vouchers":
                show_id = query_params.get("show_id", "")
                if not show_id:
                    return 400, {"error": "show_id query parameter is required"}
                vouchers = self.rollback.list_vouchers(show_id)
                return 200, {"show_id": show_id, "vouchers": [v.to_dict() for v in vouchers]}

            if verb == "GET" and path == "/api/rollback/orders":
                rollback_no = query_params.get("rollback_no", "")
                if not rollback_no:
                    return 400, {"error": "rollback_no query parameter is required"}
                voucher = self.rollback.get_voucher_by_rollback_no(rollback_no)
                if voucher is None:
                    return 404, {"error": f"No rollback voucher for rollback_no={rollback_no}"}
                return 200, voucher.to_dict()

            if verb == "POST" and path == "/api/cache/validate":
                result = self.rollback.validate_cache_stage(
                    stage_name=str(body["stage_name"]),
                    show_id=str(body["show_id"]),
                    policy_override=body.get("policy_override"),
                    code_revision_override=body.get("code_revision_override"),
                )
                return 200, result.to_dict()

            if verb == "POST" and path == "/api/search/query":
                as_of = parse_utc_timestamp(body["as_of_ts"]) if body.get("as_of_ts") is not None else None
                query = SeatSearchQuery(
                    show_id=str(body["show_id"]),
                    query_text=str(body.get("query_text", "")),
                    target_price_yuan=body.get("target_price_yuan"),
                    max_price_yuan=body.get("max_price_yuan"),
                    require_accessibility=bool(body.get("require_accessibility", False)),
                    top_k=int(body.get("top_k", 10)),
                    as_of_ts=as_of,
                    bm25_scale_factor=float(body.get("bm25_scale_factor", 1.0)),
                    enable_ips_debias=bool(body.get("enable_ips_debias", True)),
                )
                if "relevant_seat_ids" in body:
                    resp, report = self.reader.evaluate_query(
                        query=query,
                        relevant_seat_ids=body["relevant_seat_ids"],
                    )
                    return 200, {"search": resp.to_dict(), "evaluation": report.to_dict()}
                return 200, self.reader.search(query).to_dict()

            if verb == "POST" and path == "/api/audit/reconcile":
                report = self.audit.reconcile_show(
                    str(body["show_id"]),
                    as_of=body.get("as_of_ts"),
                    persist=bool(body.get("persist", True)),
                )
                return 200, report.to_dict()

            if verb == "POST" and path == "/api/audit/export":
                out_path = str(body["output_path"])
                exported = self.audit.export_audit_json(
                    str(body["show_id"]),
                    output_path=out_path,
                    as_of=body.get("as_of_ts"),
                )
                return 200, exported

            return 404, {"error": f"Route not found: {verb} {path}"}
        except (EpochConflictError, StaleVersionError, RolledBackEpochReactivatedError) as exc:
            return 409, {"error": str(exc), "reason_code": exc.reason_code}
        except (CacheGraphCycleError, KeyError, ValueError, TypeError) as exc:
            payload: dict[str, Any] = {"error": str(exc)}
            reason_code = getattr(exc, "reason_code", None)
            if reason_code:
                payload["reason_code"] = reason_code
            return 400, payload


def create_http_server(
    host: str,
    port: int,
    db_path: str | Path,
    policy_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to `SeatIndexAPIService.dispatch`."""
    api_service = SeatIndexAPIService(db_path=db_path, policy_path=policy_path)

    class RequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status_code, body = api_service.dispatch("GET", self.path, None)
            self._send_json(status_code, body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": f"Invalid JSON payload: {exc}"})
                return
            status_code, body = api_service.dispatch("POST", self.path, payload)
            self._send_json(status_code, body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), RequestHandler)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ticket_seat_index HTTP API server")
    parser.add_argument("--host", default=os.environ.get("TICKET_INDEX_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TICKET_INDEX_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("TICKET_INDEX_DB", "./data/ticket_seat_index.sqlite3"))
    parser.add_argument("--policy", default=os.environ.get("TICKET_INDEX_POLICY"))
    args = parser.parse_args()

    server = create_http_server(args.host, args.port, args.db, args.policy)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
