"""Hybrid BM25 + attribute rank fusion with RRF/Z-Score calibration, IPS debiasing, and safe IR eval."""

from __future__ import annotations

import math
import re
from typing import Any, Mapping, Sequence

from ticket_seat_index.concert_index_reader.contracts import EvaluationReport, RankedSeatHit
from ticket_seat_index.core.epoch_store_db import DEFAULT_POLICY
from ticket_seat_index.zone_posting_builder.contracts import SeatDocument, ZonePostingSegment

QUERY_SPLIT_RE = re.compile(r"[\s,;/|_\-]+")
QUERY_CJK_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+", re.IGNORECASE)


def extract_query_tokens(query_text: str) -> list[str]:
    """Extract normalized search tokens matching the inverted posting vocabulary."""
    tokens: list[str] = []
    for piece in QUERY_SPLIT_RE.split(query_text.strip().lower()):
        if not piece:
            continue
        tokens.append(piece)
        for chunk in QUERY_CJK_RE.findall(piece):
            if chunk != piece:
                tokens.append(chunk)
    return list(dict.fromkeys(tokens))


def zscore_calibrate(score_map: Mapping[str, float]) -> dict[str, float]:
    """Scale-invariant Z-Score normalization so multiplying a channel by alpha > 0 leaves scores invariant."""
    if not score_map:
        return {}
    values = list(score_map.values())
    mean_val = sum(values) / len(values)
    variance = sum((v - mean_val) ** 2 for v in values) / len(values)
    std_val = math.sqrt(variance)
    if std_val <= 1e-12:
        return {k: 0.0 for k in score_map}
    return {k: (v - mean_val) / std_val for k, v in score_map.items()}


def compute_ips_propensity_weight(
    historical_slot: int,
    *,
    gamma: float = 0.65,
    min_propensity: float = 0.12,
    enable_ips: bool = True,
) -> float:
    """Compute bounded Inverse Propensity Scoring (IPS) factor for exposure-position debiasing."""
    if not enable_ips:
        return 1.0
    slot = max(1, int(historical_slot))
    propensity = max(min_propensity, 1.0 / (float(slot) ** gamma))
    # Bounded logarithmic dampening prevents extreme tail variance explosion while uplifting buried quality items.
    raw_inv = 1.0 / propensity
    return 1.0 + 0.18 * math.log1p(raw_inv - 1.0)


def compute_attribute_affinity(
    doc: SeatDocument,
    *,
    target_price_yuan: float | None,
    require_accessibility: bool,
) -> float:
    """Compute structured seat quality affinity in [0, 1] from sightline, price proximity, and accessibility."""
    if target_price_yuan is not None and target_price_yuan > 0.0:
        rel_diff = abs(doc.price_yuan - target_price_yuan) / max(target_price_yuan, 100.0)
        price_sim = math.exp(-1.2 * rel_diff)
    else:
        price_sim = 0.75

    access_bonus = 1.0 if (require_accessibility and doc.accessibility) else (0.5 if doc.accessibility else 0.35)
    prior_component = min(1.0, max(0.0, doc.priority_prob * 3.0))
    affinity = 0.52 * doc.sightline_score + 0.30 * price_sim + 0.10 * access_bonus + 0.08 * prior_component
    return round(min(1.0, max(0.0, affinity)), 8)


def rank_visible_candidates(
    *,
    segment: ZonePostingSegment,
    visible_seat_ids: Sequence[str],
    query_text: str,
    target_price_yuan: float | None = None,
    max_price_yuan: float | None = None,
    require_accessibility: bool = False,
    top_k: int = 10,
    bm25_scale_factor: float = 1.0,
    enable_ips_debias: bool = True,
    policy: dict[str, Any] | None = None,
) -> list[RankedSeatHit]:
    """Execute multi-channel posting + attribute retrieval with RRF + Z-Score calibration & IPS."""
    if bm25_scale_factor <= 0.0 or not math.isfinite(bm25_scale_factor):
        raise ValueError(f"bm25_scale_factor must be positive and finite, got {bm25_scale_factor}")

    cfg = (policy or DEFAULT_POLICY).get("fusion", DEFAULT_POLICY["fusion"])
    rrf_k = int(cfg.get("rrf_k", 40))
    w_bm25 = float(cfg.get("bm25_weight", 0.55))
    w_attr = float(cfg.get("attribute_weight", 0.45))
    ips_gamma = float(cfg.get("ips_decay_gamma", 0.65))
    min_prop = float(cfg.get("min_propensity", 0.12))

    visible_set = set(visible_seat_ids)
    eligible_docs: dict[str, SeatDocument] = {}
    for sid in sorted(visible_set):
        doc = segment.seat_docs.get(sid)
        if doc is None:
            continue
        if max_price_yuan is not None and doc.price_yuan > max_price_yuan:
            continue
        if require_accessibility and not doc.accessibility:
            continue
        eligible_docs[sid] = doc

    if not eligible_docs:
        return []

    query_tokens = extract_query_tokens(query_text)
    raw_bm25: dict[str, float] = {sid: 0.0 for sid in eligible_docs}
    matched_any_token = False

    for token in query_tokens:
        entries = segment.postings.get(token, ())
        for entry in entries:
            if entry.seat_id in raw_bm25:
                raw_bm25[entry.seat_id] += entry.bm25_term_weight * bm25_scale_factor
                matched_any_token = True

    if query_tokens and not matched_any_token:
        return []

    candidate_ids = [sid for sid in sorted(eligible_docs) if (not query_tokens or raw_bm25[sid] > 0.0)]
    if not candidate_ids:
        return []

    bm25_subset = {sid: raw_bm25[sid] for sid in candidate_ids}
    attr_subset = {
        sid: compute_attribute_affinity(
            eligible_docs[sid],
            target_price_yuan=target_price_yuan,
            require_accessibility=require_accessibility,
        )
        for sid in candidate_ids
    }

    # Calibrate heterogeneous scales via Z-Score + Reciprocal Rank Fusion (scale-invariant!)
    bm25_z = zscore_calibrate(bm25_subset)
    attr_z = zscore_calibrate(attr_subset)

    bm25_order = sorted(candidate_ids, key=lambda sid: (-bm25_subset[sid], sid))
    attr_order = sorted(candidate_ids, key=lambda sid: (-attr_subset[sid], sid))
    bm25_rank = {sid: idx for idx, sid in enumerate(bm25_order, start=1)}
    attr_rank = {sid: idx for idx, sid in enumerate(attr_order, start=1)}

    scored_rows: list[tuple[float, str, float, float]] = []
    for sid in candidate_ids:
        doc = eligible_docs[sid]
        rrf_score = (w_bm25 / (rrf_k + bm25_rank[sid])) + (w_attr / (rrf_k + attr_rank[sid]))
        z_blend = 0.5 + 0.5 * math.tanh(0.45 * (w_bm25 * bm25_z[sid] + w_attr * attr_z[sid]))
        ips_w = compute_ips_propensity_weight(
            doc.historical_slot,
            gamma=ips_gamma,
            min_propensity=min_prop,
            enable_ips=enable_ips_debias,
        )
        # Apply IPS debiasing selectively to high-quality candidates so low-relevance noise is not boosted.
        quality_gate = 1.0 if attr_subset[sid] >= 0.72 else 0.0
        effective_ips = 1.0 + quality_gate * (ips_w - 1.0)
        fused = (0.72 * rrf_score + 0.28 * (z_blend / (rrf_k + 1.0))) * effective_ips
        scored_rows.append((fused, sid, ips_w, effective_ips))

    scored_rows.sort(key=lambda item: (-item[0], item[1]))
    hits: list[RankedSeatHit] = []
    for rank_idx, (fused, sid, _raw_ips, eff_ips) in enumerate(scored_rows[: max(1, top_k)], start=1):
        doc = eligible_docs[sid]
        hits.append(
            RankedSeatHit(
                rank=rank_idx,
                seat_id=sid,
                zone_code=doc.zone_code,
                zone_label=doc.zone_label,
                price_yuan=doc.price_yuan,
                price_band=doc.price_band,
                sightline_score=doc.sightline_score,
                accessibility=doc.accessibility,
                historical_slot=doc.historical_slot,
                raw_bm25_score=round(bm25_subset[sid], 6),
                raw_attribute_score=round(attr_subset[sid], 6),
                calibrated_bm25_z=round(bm25_z[sid], 6),
                calibrated_attr_z=round(attr_z[sid], 6),
                ips_weight=round(eff_ips, 6),
                fused_score=round(fused, 8),
            )
        )
    return hits


def evaluate_retrieval_safe(
    ranked_seat_ids: Sequence[str],
    relevant_seat_ids: Sequence[str],
    k: int = 5,
) -> EvaluationReport:
    """Compute NDCG@k, mAP, F1@k, and PR-AUC with explicit  empty-set status codes."""
    cutoff = max(1, int(k))
    top_ids = list(ranked_seat_ids[:cutoff])
    rel_set = set(relevant_seat_ids)
    empty_rel = len(rel_set) == 0
    empty_hits = len(top_ids) == 0

    if empty_rel and empty_hits:
        return EvaluationReport(
            eval_status="EMPTY_RELEVANT_AND_EMPTY_HITS",
            k=cutoff,
            hit_count=0,
            relevant_count=0,
            matched_relevant_count=0,
            ndcg_at_k=None,
            map_score=None,
            precision_at_k=None,
            recall_at_k=None,
            f1_at_k=None,
            pr_auc=None,
            empty_relevant_flag=True,
            empty_hits_flag=True,
        )

    if empty_rel:
        return EvaluationReport(
            eval_status="NO_RELEVANT_GROUND_TRUTH",
            k=cutoff,
            hit_count=len(top_ids),
            relevant_count=0,
            matched_relevant_count=0,
            ndcg_at_k=None,
            map_score=None,
            precision_at_k=0.0,
            recall_at_k=None,
            f1_at_k=None,
            pr_auc=None,
            empty_relevant_flag=True,
            empty_hits_flag=False,
        )

    if empty_hits:
        return EvaluationReport(
            eval_status="EMPTY_RETRIEVAL_HITS",
            k=cutoff,
            hit_count=0,
            relevant_count=len(rel_set),
            matched_relevant_count=0,
            ndcg_at_k=0.0,
            map_score=0.0,
            precision_at_k=0.0,
            recall_at_k=0.0,
            f1_at_k=0.0,
            pr_auc=0.0,
            empty_relevant_flag=False,
            empty_hits_flag=True,
        )

    dcg = 0.0
    ap_sum = 0.0
    matched = 0
    pr_points: list[tuple[float, float]] = [(0.0, 1.0)]

    for pos, sid in enumerate(top_ids, start=1):
        if sid in rel_set:
            matched += 1
            dcg += 1.0 / math.log2(pos + 1.0)
            prec_at_pos = matched / pos
            ap_sum += prec_at_pos
            rec_at_pos = matched / len(rel_set)
            pr_points.append((rec_at_pos, prec_at_pos))

    ideal_hits = min(cutoff, len(rel_set))
    idcg = sum(1.0 / math.log2(pos + 1.0) for pos in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    map_val = ap_sum / len(rel_set)
    precision = matched / len(top_ids)
    recall = matched / len(rel_set)
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0

    pr_auc = 0.0
    for idx in range(1, len(pr_points)):
        delta_r = pr_points[idx][0] - pr_points[idx - 1][0]
        pr_auc += delta_r * pr_points[idx][1]

    return EvaluationReport(
        eval_status="SCORED_OK",
        k=cutoff,
        hit_count=len(top_ids),
        relevant_count=len(rel_set),
        matched_relevant_count=matched,
        ndcg_at_k=round(ndcg, 6),
        map_score=round(map_val, 6),
        precision_at_k=round(precision, 6),
        recall_at_k=round(recall, 6),
        f1_at_k=round(f1, 6),
        pr_auc=round(pr_auc, 6),
        empty_relevant_flag=False,
        empty_hits_flag=False,
    )
