"""MaiBot-aligned expression weighted sampling and vector MMR diversity selector."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

import math
import random

# Exact lambda from MaiBot/src/chat/replyer/expression_vector_index.py
VECTOR_DIVERSITY_LAMBDA = 0.85


def _compute_weights(population: Sequence[Dict[str, Any]]) -> List[float]:
    """1:1 port of MaiBot learners/weighted_sampling._compute_weights: linear map to [1.0, 5.0]."""
    if not population:
        return []
    counts: List[float] = []
    for item in population:
        raw = item.get("count", 1)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 1.0
        counts.append(max(value, 0.0))

    min_count = min(counts)
    max_count = max(counts)
    if max_count == min_count:
        return [1.0 for _ in counts]

    span = max_count - min_count
    return [1.0 + ((val - min_count) / span) * 4.0 for val in counts]


def weighted_sample(
    population: Sequence[Dict[str, Any]],
    k: int,
    *,
    rng: Optional[random.Random] = None,
) -> List[Dict[str, Any]]:
    """1:1 port of MaiBot learners/weighted_sampling.weighted_sample (without replacement)."""
    if not population or k <= 0:
        return []
    if len(population) <= k:
        return list(population)

    picker = rng if rng is not None else random
    selected: List[Dict[str, Any]] = []
    pool = list(population)

    for _ in range(min(k, len(pool))):
        weights = _compute_weights(pool)
        total = sum(weights)
        if total <= 0.0:
            idx = picker.randint(0, len(pool) - 1)
            selected.append(pool.pop(idx))
            continue
        threshold = picker.uniform(0.0, total)
        cumulative = 0.0
        for idx, weight in enumerate(weights):
            cumulative += weight
            if threshold <= cumulative:
                selected.append(pool.pop(idx))
                break
        else:
            selected.append(pool.pop())
    return selected


def sample_expression_candidates(
    all_candidates: Sequence[Dict[str, Any]],
    limit: int = 10,
    *,
    rng: Optional[random.Random] = None,
) -> List[Dict[str, Any]]:
    """1:1 port of MaiBot MaisakaExpressionSelector._sample_legacy_expression_candidates.

    When pool has >= 10 entries: draws up to 5 from count > 1 (when >= 10 high-count entries exist)
    plus up to 5 from the full pool via [1, 5] weighted sampling without replacement, deduplicated.
    """
    if not all_candidates or limit <= 0:
        return []
    if len(all_candidates) < 10:
        return weighted_sample(all_candidates, min(len(all_candidates), limit), rng=rng)

    high_count = [item for item in all_candidates if (float(item.get("count", 1) or 1)) > 1.0]
    half = max(1, min(5, limit // 2 if limit >= 2 else 1))
    selected_high = weighted_sample(high_count, min(len(high_count), half), rng=rng) if len(high_count) >= 10 else []
    selected_random = weighted_sample(all_candidates, min(len(all_candidates), max(5, limit - len(selected_high))), rng=rng)

    pool: List[Dict[str, Any]] = []
    seen_keys: set[Any] = set()
    for candidate in (*selected_high, *selected_random):
        key = candidate.get("id") if candidate.get("id") is not None else (candidate.get("situation"), candidate.get("style"))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        pool.append(candidate)
        if len(pool) >= limit:
            break
    return pool


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def select_mmr_diverse_expressions(
    query_vec: Sequence[float],
    candidates: Sequence[Tuple[Dict[str, Any], Sequence[float]]],
    limit: int,
    *,
    diversity_lambda: float = VECTOR_DIVERSITY_LAMBDA,
    min_similarity: float = 0.0,
    skip_ids: Optional[Sequence[int]] = None,
    exposure_counts: Optional[Dict[int, int]] = None,
    exposure_penalty_weight: float = 0.12,
    curated_bonus: float = 0.05,
) -> List[Dict[str, Any]]:
    """Select relevant yet diverse expressions via MMR with optional exposure decay and similarity floor."""
    if not candidates or limit <= 0:
        return []
    skip_set = set(skip_ids) if skip_ids else set()
    exp_map = exposure_counts or {}
    scored: List[Tuple[Dict[str, Any], Sequence[float], float]] = []
    for item, vec in candidates:
        if not vec:
            continue
        raw_id = item.get("id")
        eid = int(raw_id) if raw_id is not None else None
        if eid is not None and eid in skip_set:
            continue
        rel = _cosine(query_vec, vec)
        if min_similarity > 0.0 and rel < min_similarity:
            continue
        scored.append((item, vec, rel))
    if not scored:
        return []

    def _effective_rel(item: Dict[str, Any], rel: float) -> float:
        raw_id = item.get("id")
        eid = int(raw_id) if raw_id is not None else -1
        exp_cnt = exp_map.get(eid, 0)
        penalty = exposure_penalty_weight * math.log1p(exp_cnt) if exp_cnt > 0 else 0.0
        bonus = curated_bonus if item.get("is_curated") else 0.0
        return rel + bonus - penalty

    remaining = list(scored)
    chosen: List[Tuple[Dict[str, Any], Sequence[float], float]] = []
    while remaining and len(chosen) < limit:
        if not chosen:
            best_idx = max(range(len(remaining)), key=lambda i: _effective_rel(remaining[i][0], remaining[i][2]))
        else:
            best_idx = 0
            best_mmr = -1e9
            for i, (item, vec, rel) in enumerate(remaining):
                max_sim = max(_cosine(vec, sel_vec) for _, sel_vec, _ in chosen)
                mmr = diversity_lambda * _effective_rel(item, rel) - (1.0 - diversity_lambda) * max_sim
                if mmr > best_mmr:
                    best_mmr = mmr
                    best_idx = i
        chosen.append(remaining.pop(best_idx))

    return [{**item, "vector_score": round(rel, 4)} for item, _vec, rel in chosen]
