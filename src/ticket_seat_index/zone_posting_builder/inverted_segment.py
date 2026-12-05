"""Inverted posting construction with max-shifted LogSumExp / Softmax numerical stability."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Sequence

from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY, canonical_sha256
from ticket_seat_index.seat_delta_ingestor.contracts import DeltaOp, SeatDeltaEvent
from ticket_seat_index.zone_posting_builder.contracts import (
    PostingEntry,
    SeatDocument,
    ZonePostingSegment,
)

TOKEN_SPLIT_RE = re.compile(r"[\s,;/|_\-]+")
CJK_CHUNK_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+", re.IGNORECASE)


def stable_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute log(sum(exp(x_i / T))) using max-shift to prevent  overflow/underflow."""
    if not logits:
        return 0.0
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"temperature must be finite and positive, got {temperature}")
    scaled = [float(x) / temperature for x in logits]
    max_val = max(scaled)
    if not math.isfinite(max_val):
        raise ValueError("logits must all be finite floats")
    sum_exp = sum(math.exp(x - max_val) for x in scaled)
    return max_val + math.log(sum_exp)


def stable_softmax_weights(logits: Sequence[float], temperature: float = 1.0) -> tuple[list[float], float]:
    """Compute numerically stable softmax probabilities and log-partition Z."""
    if not logits:
        return [], 0.0
    log_z = stable_logsumexp(logits, temperature=temperature)
    probs = [math.exp((float(x) / temperature) - log_z) for x in logits]
    total = sum(probs)
    if total > 0.0:
        probs = [p / total for p in probs]
    return probs, log_z


def resolve_price_band(price_yuan: float, price_bands: Sequence[dict[str, Any]]) -> str:
    """Map ticket price into configured half-open price band [min_yuan, max_yuan)."""
    for band in price_bands:
        low = float(band["min_yuan"])
        high = float(band["max_yuan"])
        if low <= price_yuan < high:
            return str(band["code"])
    return "PB_OTHER"


def tokenize_seat_text(
    zone_code: str,
    zone_label: str,
    price_band: str,
    sightline_tags: Sequence[str],
    accessibility: bool,
) -> list[str]:
    """Tokenize Chinese/ASCII seat metadata into searchable inverted index terms."""
    tokens: list[str] = []
    if zone_code:
        tokens.append(zone_code.lower())
    if price_band:
        tokens.append(price_band.lower())
    if accessibility:
        tokens.extend(["无障碍", "无障碍通道", "accessible"])

    for tag in sightline_tags:
        clean = tag.strip().lower()
        if clean:
            tokens.append(clean)
            for sub in CJK_CHUNK_RE.findall(clean):
                if sub != clean:
                    tokens.append(sub)

    for raw_piece in TOKEN_SPLIT_RE.split(zone_label.strip().lower()):
        if not raw_piece:
            continue
        tokens.append(raw_piece)
        for chunk in CJK_CHUNK_RE.findall(raw_piece):
            if chunk != raw_piece:
                tokens.append(chunk)
            if len(chunk) >= 4 and all("\u4e00" <= ch <= "\u9fff" for ch in chunk):
                for idx in range(0, len(chunk) - 1):
                    tokens.append(chunk[idx : idx + 2])
    return tokens


def compute_bm25_idf(doc_count: int, doc_freq: int, idf_floor: float = 0.05) -> float:
    """Compute Robertson-Sparck Jones BM25 IDF with non-negative floor stabilization."""
    if doc_count <= 0 or doc_freq <= 0:
        return idf_floor
    raw = math.log(((doc_count - doc_freq + 0.5) / (doc_freq + 0.5)) + 1.0)
    return max(idf_floor, raw)


def build_generational_segment(
    *,
    show_id: str,
    batch_id: str,
    deltas: Sequence[SeatDeltaEvent],
    base_segment: ZonePostingSegment | None = None,
    policy: dict[str, Any] | None = None,
) -> ZonePostingSegment:
    """Apply causal delta events onto an optional parent segment and compile BM25 postings."""
    cfg = policy or DEFAULT_POLICY
    bm25_cfg = cfg.get("bm25", DEFAULT_POLICY["bm25"])
    k1 = float(bm25_cfg.get("k1", 1.35))
    b = float(bm25_cfg.get("b", 0.72))
    idf_floor = float(bm25_cfg.get("idf_floor", 0.05))
    temperature = float(bm25_cfg.get("logit_temperature", 1.0))
    price_bands = cfg.get("price_bands", DEFAULT_POLICY["price_bands"])

    working_state: dict[str, dict[str, Any]] = {}
    if base_segment is not None:
        for sid, doc in base_segment.seat_docs.items():
            working_state[sid] = {
                "seat_id": doc.seat_id,
                "show_id": doc.show_id,
                "zone_code": doc.zone_code,
                "zone_label": doc.zone_label,
                "row_no": doc.row_no,
                "col_no": doc.col_no,
                "price_yuan": doc.price_yuan,
                "sightline_tags": list(doc.sightline_tags),
                "sightline_score": doc.sightline_score,
                "accessibility": doc.accessibility,
                "historical_slot": doc.historical_slot,
                "priority_logit": doc.priority_logit,
            }

    initial_ids = set(working_state.keys())
    touched_ids: set[str] = set()
    deleted_ids: set[str] = set()

    for ev in deltas:
        if ev.show_id != show_id:
            continue
        if ev.op == DeltaOp.DELETE:
            if ev.seat_id in working_state:
                del working_state[ev.seat_id]
                deleted_ids.add(ev.seat_id)
            continue

        existing = working_state.get(ev.seat_id)
        if existing is not None and ev.op == DeltaOp.PRICE_ADJUST:
            existing["price_yuan"] = ev.price_yuan
            if ev.sightline_tags:
                existing["sightline_tags"] = list(ev.sightline_tags)
            existing["sightline_score"] = ev.sightline_score
            existing["priority_logit"] = ev.priority_logit
            touched_ids.add(ev.seat_id)
        elif existing is not None and ev.op == DeltaOp.SIGHTLINE_UPDATE:
            existing["sightline_tags"] = list(ev.sightline_tags)
            existing["sightline_score"] = ev.sightline_score
            existing["priority_logit"] = ev.priority_logit
            touched_ids.add(ev.seat_id)
        else:
            working_state[ev.seat_id] = {
                "seat_id": ev.seat_id,
                "show_id": ev.show_id,
                "zone_code": ev.zone_code,
                "zone_label": ev.zone_label,
                "row_no": ev.row_no,
                "col_no": ev.col_no,
                "price_yuan": ev.price_yuan,
                "sightline_tags": list(ev.sightline_tags),
                "sightline_score": ev.sightline_score,
                "accessibility": ev.accessibility,
                "historical_slot": ev.historical_slot,
                "priority_logit": ev.priority_logit,
            }
            touched_ids.add(ev.seat_id)
            deleted_ids.discard(ev.seat_id)

    ordered_sids = sorted(working_state.keys())
    logits = [float(working_state[sid]["priority_logit"]) for sid in ordered_sids]
    prior_probs, log_z = stable_softmax_weights(logits, temperature=temperature)

    seat_docs: dict[str, SeatDocument] = {}
    term_doc_freqs: Counter[str] = Counter()
    doc_term_counters: dict[str, Counter[str]] = {}

    for sid, prob in zip(ordered_sids, prior_probs):
        rec = working_state[sid]
        band = resolve_price_band(float(rec["price_yuan"]), price_bands)
        tokens = tokenize_seat_text(
            zone_code=str(rec["zone_code"]),
            zone_label=str(rec["zone_label"]),
            price_band=band,
            sightline_tags=rec["sightline_tags"],
            accessibility=bool(rec["accessibility"]),
        )
        tf_counter = Counter(tokens)
        doc_term_counters[sid] = tf_counter
        for term in tf_counter:
            term_doc_freqs[term] += 1

        seat_docs[sid] = SeatDocument(
            seat_id=sid,
            show_id=show_id,
            zone_code=str(rec["zone_code"]),
            zone_label=str(rec["zone_label"]),
            row_no=int(rec["row_no"]),
            col_no=int(rec["col_no"]),
            price_yuan=float(rec["price_yuan"]),
            price_band=band,
            sightline_tags=tuple(rec["sightline_tags"]),
            sightline_score=float(rec["sightline_score"]),
            accessibility=bool(rec["accessibility"]),
            historical_slot=int(rec["historical_slot"]),
            priority_logit=float(rec["priority_logit"]),
            priority_prob=round(prob, 10),
            tokens=tuple(tokens),
            doc_length=len(tokens),
        )

    doc_count = len(seat_docs)
    avgdl = (sum(d.doc_length for d in seat_docs.values()) / doc_count) if doc_count > 0 else 1.0
    avgdl = max(1.0, avgdl)

    idf_table: dict[str, float] = {}
    postings_lists: dict[str, list[PostingEntry]] = {}
    for term, df in sorted(term_doc_freqs.items()):
        idf = compute_bm25_idf(doc_count, df, idf_floor=idf_floor)
        idf_table[term] = round(idf, 8)
        postings_lists[term] = []

    for sid in ordered_sids:
        doc = seat_docs[sid]
        dl_norm = 1.0 - b + b * (doc.doc_length / avgdl)
        for term, tf in sorted(doc_term_counters[sid].items()):
            idf = idf_table[term]
            weight = idf * ((tf * (k1 + 1.0)) / (tf + k1 * dl_norm))
            postings_lists[term].append(
                PostingEntry(seat_id=sid, term_freq=tf, bm25_term_weight=round(weight, 8))
            )

    postings = {
        term: tuple(sorted(entries, key=lambda e: (-e.bm25_term_weight, e.seat_id)))
        for term, entries in sorted(postings_lists.items())
    }

    final_ids = set(seat_docs.keys())
    added = tuple(sorted(final_ids - initial_ids))
    removed = tuple(sorted(initial_ids - final_ids))
    updated = tuple(sorted((touched_ids & initial_ids) & final_ids))

    digest_payload = {
        "show_id": show_id,
        "batch_id": batch_id,
        "seats": [seat_docs[sid].to_dict() for sid in ordered_sids],
        "idf": idf_table,
    }
    segment_digest = canonical_sha256(digest_payload)

    return ZonePostingSegment(
        show_id=show_id,
        batch_id=batch_id,
        seat_docs=seat_docs,
        postings=postings,
        idf_table=idf_table,
        avg_doc_length=round(avgdl, 6),
        log_partition_z=round(log_z, 8),
        added_seat_ids=added,
        deleted_seat_ids=removed,
        updated_seat_ids=updated,
        segment_digest=segment_digest,
        bm25_params={"k1": k1, "b": b, "idf_floor": idf_floor, "logit_temperature": temperature},
    )
