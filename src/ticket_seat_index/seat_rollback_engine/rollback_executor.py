"""Rollback execution engine, cache DAG cycle detection, and fingerprint invalidation."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Mapping, Sequence

from ticket_seat_index.core.epoch_store_db import EpochStoreDB, canonical_sha256
from ticket_seat_index.seat_rollback_engine.contracts import (
    CacheGraphCycleError,
    CacheValidationResult,
    RollbackVoucher,
    SeatRollbackResult,
)

DEFAULT_STAGE_DAG: dict[str, tuple[str, ...]] = {
    "segment_postings": (),
    "attribute_stats": ("segment_postings",),
    "query_rank_cache": ("segment_postings", "attribute_stats"),
}


def detect_stage_graph_cycle(stage_dependencies: Mapping[str, Sequence[str]]) -> list[str] | None:
    """Run DFS cycle detection over cache stage dependencies; return cycle path if cyclic."""
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for dep in stage_dependencies.get(node, ()):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if dep_state == 0:
                found = dfs(dep)
                if found is not None:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for stage in sorted(stage_dependencies.keys()):
        if state.get(stage, 0) == 0:
            cycle = dfs(stage)
            if cycle is not None:
                return cycle
    return None


def topological_stage_order(stage_dependencies: Mapping[str, Sequence[str]]) -> list[str]:
    """Validate acyclicity and return upstream-first topological order of cache stages."""
    cycle = detect_stage_graph_cycle(stage_dependencies)
    if cycle is not None:
        raise CacheGraphCycleError(tuple(cycle))

    visited: set[str] = set()
    order: list[str] = []

    def visit(node: str) -> None:
        if node in visited:
            return
        visited.add(node)
        for dep in sorted(stage_dependencies.get(node, ())):
            visit(dep)
        order.append(node)

    for stage in sorted(stage_dependencies.keys()):
        visit(stage)
    return order


def downstream_stages_of(stage_name: str, stage_dependencies: Mapping[str, Sequence[str]]) -> list[str]:
    """Return all downstream cache stages transitively depending on `stage_name`."""
    reverse_adj: dict[str, set[str]] = {}
    for stage, deps in stage_dependencies.items():
        for dep in deps:
            reverse_adj.setdefault(dep, set()).add(stage)

    affected: set[str] = set()
    frontier = [stage_name]
    while frontier:
        cur = frontier.pop()
        for child in sorted(reverse_adj.get(cur, ())):
            if child not in affected:
                affected.add(child)
                frontier.append(child)
    return sorted(affected)


def compute_stage_fingerprint(
    *,
    stage_name: str,
    code_revision: str,
    policy_hash: str,
    upstream_digest: str,
    epoch_id: int,
    tombstone_seq: int,
) -> str:
    """Build deterministic cache invalidation key from code + policy + upstream + epoch + tombstones."""
    return canonical_sha256(
        {
            "stage": stage_name,
            "code_revision": code_revision,
            "policy_hash": policy_hash,
            "upstream_digest": upstream_digest,
            "epoch_id": epoch_id,
            "tombstone_seq": tombstone_seq,
        }
    )


class RollbackExecutor:
    """Persists cache fingerprints, invalidates stale stages, and records rollback vouchers."""

    def __init__(
        self,
        store: EpochStoreDB,
        stage_dag: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self.store = store
        self.stage_dag = dict(stage_dag or DEFAULT_STAGE_DAG)

    def register_stage_fingerprints(
        self,
        *,
        show_id: str,
        epoch_id: int,
        tombstone_seq: int,
        code_revision: str,
        policy_hash: str,
        segment_digest: str,
    ) -> dict[str, str]:
        """Compute and persist chained fingerprints for every stage in topological order."""
        ordered = topological_stage_order(self.stage_dag)
        now_ts = time.time()
        stage_fps: dict[str, str] = {}

        for stage in ordered:
            deps = self.stage_dag.get(stage, ())
            upstream_payload = {
                "segment_digest": segment_digest,
                "deps": {d: stage_fps[d] for d in sorted(deps) if d in stage_fps},
            }
            upstream_digest = canonical_sha256(upstream_payload)
            fp = compute_stage_fingerprint(
                stage_name=stage,
                code_revision=code_revision,
                policy_hash=policy_hash,
                upstream_digest=upstream_digest,
                epoch_id=epoch_id,
                tombstone_seq=tombstone_seq,
            )
            stage_fps[stage] = fp

        with self.store.transaction() as conn:
            for stage, fp in stage_fps.items():
                conn.execute(
                    """
                    INSERT INTO cache_fingerprints (stage_name, show_id, epoch_id, fingerprint, status, updated_ts)
                    VALUES (?, ?, ?, ?, 'VALID', ?)
                    ON CONFLICT(stage_name, show_id) DO UPDATE SET
                        epoch_id = excluded.epoch_id,
                        fingerprint = excluded.fingerprint,
                        status = 'VALID',
                        updated_ts = excluded.updated_ts
                    """,
                    (stage, show_id, epoch_id, fp, now_ts),
                )
        return stage_fps

    def check_stage_cache(
        self,
        *,
        stage_name: str,
        show_id: str,
        epoch_id: int,
        tombstone_seq: int,
        code_revision: str,
        policy_hash: str,
        segment_digest: str,
    ) -> CacheValidationResult:
        """Verify stored stage fingerprint; reject & cascade-invalidate stale cache on mismatch."""
        ordered = topological_stage_order(self.stage_dag)
        if stage_name not in ordered:
            raise ValueError(f"Unknown cache stage: {stage_name}")

        computed: dict[str, str] = {}
        for stage in ordered:
            deps = self.stage_dag.get(stage, ())
            upstream_digest = canonical_sha256(
                {
                    "segment_digest": segment_digest,
                    "deps": {d: computed[d] for d in sorted(deps) if d in computed},
                }
            )
            computed[stage] = compute_stage_fingerprint(
                stage_name=stage,
                code_revision=code_revision,
                policy_hash=policy_hash,
                upstream_digest=upstream_digest,
                epoch_id=epoch_id,
                tombstone_seq=tombstone_seq,
            )

        expected_fp = computed[stage_name]
        with self.store.read_connection() as conn:
            row = conn.execute(
                "SELECT fingerprint, status FROM cache_fingerprints WHERE stage_name = ? AND show_id = ?",
                (stage_name, show_id),
            ).fetchone()

        if row is not None and str(row["status"]) == "VALID" and str(row["fingerprint"]) == expected_fp:
            return CacheValidationResult(
                stage_name=stage_name,
                show_id=show_id,
                epoch_id=epoch_id,
                expected_fingerprint=expected_fp,
                stored_fingerprint=str(row["fingerprint"]),
                cache_hit=True,
                reason_code="CACHE_HIT",
            )

        downstream = downstream_stages_of(stage_name, self.stage_dag)
        to_invalidate = [stage_name] + downstream
        now_ts = time.time()
        with self.store.transaction() as conn:
            for st in to_invalidate:
                conn.execute(
                    """
                    UPDATE cache_fingerprints
                    SET status = 'INVALIDATED', updated_ts = ?
                    WHERE stage_name = ? AND show_id = ?
                    """,
                    (now_ts, st, show_id),
                )

        stored_fp = str(row["fingerprint"]) if row is not None else None
        reason = "CACHE_MISS" if stored_fp is None else "STALE_FINGERPRINT_INVALIDATED"
        return CacheValidationResult(
            stage_name=stage_name,
            show_id=show_id,
            epoch_id=epoch_id,
            expected_fingerprint=expected_fp,
            stored_fingerprint=stored_fp,
            cache_hit=False,
            reason_code=reason,
            invalidated_downstream=tuple(downstream),
        )

    def collect_invalidate_fingerprints_conn(
        self,
        conn: sqlite3.Connection,
        show_id: str,
        now_ts: float,
    ) -> dict[str, str]:
        """Collect stored fingerprints and mark every stage for `show_id` INVALIDATED on `conn`."""
        invalidated: dict[str, str] = {}
        rows = conn.execute(
            "SELECT stage_name, fingerprint FROM cache_fingerprints WHERE show_id = ?",
            (show_id,),
        ).fetchall()
        for r in rows:
            invalidated[str(r["stage_name"])] = str(r["fingerprint"])
        conn.execute(
            "UPDATE cache_fingerprints SET status = 'INVALIDATED', updated_ts = ? WHERE show_id = ?",
            (now_ts, show_id),
        )
        return invalidated

    def invalidate_all_stages(self, show_id: str) -> dict[str, str]:
        """Mark all persisted cache stage fingerprints for `show_id` as INVALIDATED."""
        now_ts = time.time()
        with self.store.transaction() as conn:
            return self.collect_invalidate_fingerprints_conn(conn, show_id, now_ts)

    @staticmethod
    def _voucher_insert_params(voucher: RollbackVoucher) -> tuple[Any, ...]:
        seat_blob = {
            "restored": list(voucher.restored_seat_ids),
            "removed": list(voucher.removed_seat_ids),
            "voided_tombstones": list(voucher.voided_tombstone_seat_ids),
        }
        return (
            voucher.voucher_id,
            voucher.rollback_no,
            voucher.show_id,
            voucher.from_epoch_id,
            voucher.to_epoch_id,
            voucher.new_version_no,
            voucher.reason,
            voucher.scope_mode,
            json.dumps(seat_blob, ensure_ascii=False),
            json.dumps([item.to_dict() for item in voucher.seat_results], ensure_ascii=False),
            json.dumps(voucher.scope_decision or {}, ensure_ascii=False),
            json.dumps(voucher.invalidated_fingerprints, ensure_ascii=False),
            voucher.voucher_digest,
            voucher.created_ts,
        )

    def insert_voucher_conn(self, conn: sqlite3.Connection, voucher: RollbackVoucher) -> None:
        """Insert a signed rollback voucher on an externally owned transaction connection."""
        conn.execute(
            """
            INSERT INTO rollback_vouchers (
                voucher_id, rollback_no, show_id, from_epoch_id, to_epoch_id, new_version_no,
                reason, scope_mode, restored_seats_json, seat_results_json, scope_decision_json,
                invalidated_fingerprints_json, voucher_digest, created_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self._voucher_insert_params(voucher),
        )

    def persist_voucher(self, voucher: RollbackVoucher) -> None:
        """Persist a signed RollbackVoucher into SQLite WAL in its own transaction."""
        with self.store.transaction() as conn:
            self.insert_voucher_conn(conn, voucher)

    def get_voucher_by_rollback_no(self, rollback_no: str) -> RollbackVoucher | None:
        """Return the voucher already issued for a rollback order number (idempotency lookup)."""
        with self.store.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM rollback_vouchers WHERE rollback_no = ?",
                (rollback_no,),
            ).fetchone()
            return _row_to_voucher(row) if row is not None else None

    def list_vouchers(self, show_id: str) -> list[RollbackVoucher]:
        """List all persisted emergency rollback vouchers for `show_id`."""
        with self.store.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rollback_vouchers WHERE show_id = ? ORDER BY created_ts ASC, voucher_id ASC",
                (show_id,),
            ).fetchall()
            return [_row_to_voucher(r) for r in rows]


def _row_to_voucher(row: sqlite3.Row) -> RollbackVoucher:
    seat_blob: dict[str, Any] = json.loads(str(row["restored_seats_json"]))
    fp_blob: dict[str, str] = json.loads(str(row["invalidated_fingerprints_json"]))
    row_keys = set(row.keys())

    seat_results: tuple[SeatRollbackResult, ...] = ()
    scope_decision: dict[str, Any] = {}
    scope_mode = "FULL_EPOCH_VOID"
    rollback_no: str | None = None
    if "rollback_no" in row_keys:
        rollback_no = row["rollback_no"]
    if "scope_mode" in row_keys and row["scope_mode"] is not None:
        scope_mode = str(row["scope_mode"])
    if "seat_results_json" in row_keys and row["seat_results_json"]:
        raw_results = json.loads(str(row["seat_results_json"]))
        seat_results = tuple(SeatRollbackResult.from_dict(item) for item in raw_results)
    if "scope_decision_json" in row_keys and row["scope_decision_json"]:
        scope_decision = json.loads(str(row["scope_decision_json"]))

    return RollbackVoucher(
        voucher_id=str(row["voucher_id"]),
        rollback_no=str(rollback_no) if rollback_no is not None else None,
        show_id=str(row["show_id"]),
        from_epoch_id=int(row["from_epoch_id"]),
        to_epoch_id=int(row["to_epoch_id"]),
        new_version_no=int(row["new_version_no"]),
        reason=str(row["reason"]),
        scope_mode=scope_mode,
        restored_seat_ids=tuple(seat_blob.get("restored", [])),
        removed_seat_ids=tuple(seat_blob.get("removed", [])),
        voided_tombstone_seat_ids=tuple(seat_blob.get("voided_tombstones", [])),
        seat_results=seat_results,
        scope_decision=scope_decision,
        invalidated_fingerprints=fp_blob,
        voucher_digest=str(row["voucher_digest"]),
        created_ts=float(row["created_ts"]),
    )
