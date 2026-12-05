"""End-to-end integration tests covering full pipeline, CLI commands, and HTTP API dispatch."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ticket_seat_index.api import SeatIndexAPIService
from ticket_seat_index.cli import main as cli_main

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestEndToEndSeatIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.sqlite3"
        self.api = SeatIndexAPIService(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_emits_structured_conserved_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        self.assertEqual(payload["journal_mode"], "wal")
        self.assertTrue(payload["audit_pre_rollback"]["conserved"])
        self.assertTrue(payload["audit_post_rollback"]["conserved"])
        self.assertEqual(payload["rollback_voucher"]["to_epoch_id"], payload["epoch_1"]["epoch_id"])

    def test_cli_degraded_exercises_all_trap_guards(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        self.assertIn("FUTURE_TIME_LEAKAGE", payload["quarantined_reason_codes"])
        self.assertIn("AT_OR_AFTER_SALE_WINDOW_CLOSE", payload["quarantined_reason_codes"])
        self.assertEqual(payload["stale_cas_decision"]["reason_code"], "STALE_VERSION_CONFLICT")
        self.assertEqual(payload["window_overlap_decision"]["reason_code"], "EFFECTIVE_WINDOW_OVERLAP")
        self.assertFalse(payload["cache_invalidation_check"]["cache_hit"])
        self.assertEqual(payload["empty_hit_eval"]["eval_status"], "EMPTY_RELEVANT_AND_EMPTY_HITS")

    def test_api_healthz_and_routes_dispatch(self) -> None:
        status_h, body_h = self.api.dispatch("GET", "/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["journal_mode"], "wal")

        status_r, body_r = self.api.dispatch("GET", "/routes")
        self.assertEqual(status_r, 200)
        paths = {r["path"] for r in body_r["routes"]}
        self.assertIn("/api/epochs/publish", paths)
        self.assertIn("/api/rollback/execute", paths)
        self.assertIn("/api/search/query", paths)
        self.assertIn("/api/audit/export", paths)

    def test_full_api_publish_tombstone_search_rollback_audit_pipeline(self) -> None:
        init_blob = json.loads((SAMPLE_DIR / "initial_seat_deltas.json").read_text(encoding="utf-8"))
        inc_blob = json.loads((SAMPLE_DIR / "incremental_release_batch.json").read_text(encoding="utf-8"))

        st1, b1 = self.api.dispatch(
            "POST",
            "/api/epochs/publish",
            {
                **init_blob,
                "expected_version": 0,
                "valid_from_ts": "2026-06-01T09:00:00Z",
                "valid_to_ts": "2026-06-01T12:00:00Z",
            },
        )
        self.assertEqual(st1, 201)
        ep1_id = b1["publish_decision"]["manifest"]["epoch_id"]

        st2, b2 = self.api.dispatch(
            "POST",
            "/api/epochs/publish",
            {
                **inc_blob,
                "expected_version": 1,
                "valid_from_ts": "2026-06-01T12:00:00Z",
                "valid_to_ts": "2026-06-01T16:00:00Z",
            },
        )
        self.assertEqual(st2, 201)
        ep2_id = b2["publish_decision"]["manifest"]["epoch_id"]
        self.assertGreater(ep2_id, ep1_id)

        st_hold, _ = self.api.dispatch(
            "POST",
            "/api/tombstones/hold",
            {
                "show_id": "SH-ARENA-20260718",
                "tombstone_id": "api-tb-1",
                "seat_id": "A1-R01-S01",
                "order_ref": "ORD-API-1",
                "created_ts": "2026-06-01T13:05:00Z",
                "ttl_seconds": 900,
            },
        )
        self.assertEqual(st_hold, 200)

        st_q, body_q = self.api.dispatch(
            "POST",
            "/api/search/query",
            {
                "show_id": "SH-ARENA-20260718",
                "query_text": "内场 前排 无遮挡",
                "target_price_yuan": 1300,
                "top_k": 5,
                "as_of_ts": "2026-06-01T13:06:00Z",
                "relevant_seat_ids": ["A1-R01-S02", "A1-R02-S05"],
            },
        )
        self.assertEqual(st_q, 200)
        hit_ids = [h["seat_id"] for h in body_q["search"]["hits"]]
        self.assertNotIn("A1-R01-S01", hit_ids)
        self.assertEqual(body_q["evaluation"]["eval_status"], "SCORED_OK")

        st_rb, body_rb = self.api.dispatch(
            "POST",
            "/api/rollback/execute",
            {
                "show_id": "SH-ARENA-20260718",
                "target_epoch_id": ep1_id,
                "reason": "e2e_lock_failure_recovery",
            },
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(body_rb["to_epoch_id"], ep1_id)

        export_file = self.tmp_dir / "api_audit.json"
        st_exp, body_exp = self.api.dispatch(
            "POST",
            "/api/audit/export",
            {
                "show_id": "SH-ARENA-20260718",
                "output_path": str(export_file),
                "as_of_ts": "2026-06-01T13:10:00Z",
            },
        )
        self.assertEqual(st_exp, 200)
        self.assertTrue(body_exp["conserved"])
        self.assertTrue(export_file.is_file())

    def test_cli_publish_search_rollback_persistence_roundtrip(self) -> None:
        cli_db = self.tmp_dir / "cli_roundtrip.sqlite3"
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            self.assertEqual(
                cli_main(
                    [
                        "publish",
                        "--deltas",
                        str(SAMPLE_DIR / "initial_seat_deltas.json"),
                        "--valid-from",
                        "2026-06-01T09:00:00Z",
                        "--valid-to",
                        "2026-06-01T12:00:00Z",
                        "--db",
                        str(cli_db),
                    ]
                ),
                0,
            )
        ep1 = json.loads(buf1.getvalue())["publish_decision"]["manifest"]["epoch_id"]

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            self.assertEqual(
                cli_main(
                    [
                        "publish",
                        "--deltas",
                        str(SAMPLE_DIR / "incremental_release_batch.json"),
                        "--valid-from",
                        "2026-06-01T12:00:00Z",
                        "--valid-to",
                        "2026-06-01T16:00:00Z",
                        "--db",
                        str(cli_db),
                    ]
                ),
                0,
            )
        self.assertTrue(json.loads(buf2.getvalue())["publish_decision"]["accepted"])

        buf_s = io.StringIO()
        with redirect_stdout(buf_s):
            self.assertEqual(
                cli_main(["search", "--query", "内场 前排 无遮挡", "--max-price", "1700", "--db", str(cli_db)]),
                0,
            )
        search_out = json.loads(buf_s.getvalue())
        self.assertGreaterEqual(search_out["hit_count"], 1)

        buf_rb = io.StringIO()
        with redirect_stdout(buf_rb):
            self.assertEqual(
                cli_main(["rollback", "--target-epoch", str(ep1), "--reason", "cli_test", "--db", str(cli_db)]),
                0,
            )
        rb_out = json.loads(buf_rb.getvalue())
        self.assertEqual(rb_out["to_epoch_id"], ep1)


if __name__ == "__main__":
    unittest.main()
