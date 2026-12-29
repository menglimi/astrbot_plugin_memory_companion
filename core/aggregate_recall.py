"""3-Way Concurrent Aggregate Recall with Weighted Reciprocal Rank Fusion.

Executes three genuinely orthogonal retrieval paths concurrently via ``asyncio.gather``:
  1. ``vector`` (SQ8 coarse->exact rerank or dense vector retrieval, sharing one
     single query embedding call with ``episode_kg_ppr``);
  2. ``fts5_bm25`` (true lexical SQLite FTS5/BM25 retrieval with keyword fallback —
     zero duplicate embedding or vector scan);
  3. ``episode_kg_ppr`` (first-class Episode event segments with user/scope
     isolation + Topic-Gated KG PPR over the scoped subgraph).

Fuses all available results using weighted Reciprocal Rank Fusion (RRF),
materializes episode/KG-only memory hits under ``VisibilityPolicy``, and degrades
gracefully whenever any optional index is empty or errors.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time
from typing import Any, Awaitable, Callable, Sequence

DEFAULT_RRF_K = 60.0
DEFAULT_WAY_WEIGHTS: dict[str, float] = {
    "vector": 1.0,
    "fts5_bm25": 0.85,
    "episode_kg_ppr": 0.90,
}


@dataclass(slots=True)
class AggregateRecallItem:
    """Single fused item emitted by 3-way concurrent aggregate RRF."""

    item_id: str
    rrf_score: float
    sources: list[str] = field(default_factory=list)
    ranks: dict[str, int] = field(default_factory=dict)
    raw_scores: dict[str, float] = field(default_factory=dict)
    payload: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.item_id,
            "rrf_score": round(float(self.rrf_score), 6),
            "sources": list(self.sources),
            "ranks": dict(self.ranks),
            "raw_scores": {k: round(float(v), 6) for k, v in self.raw_scores.items()},
        }


@dataclass(slots=True)
class AggregateRecallReport:
    """Structured output & per-way telemetry of 3-way concurrent aggregate RRF."""

    items: list[AggregateRecallItem]
    way_timings_ms: dict[str, float]
    way_counts: dict[str, int]
    way_errors: dict[str, str]
    total_ms: float

    def to_diagnostics(self) -> dict[str, Any]:
        return {
            "total_ms": round(float(self.total_ms), 2),
            "way_timings_ms": {k: round(float(v), 2) for k, v in self.way_timings_ms.items()},
            "way_counts": dict(self.way_counts),
            "way_errors": dict(self.way_errors),
            "fused_count": len(self.items),
        }


def _extract_id_and_score(entry: Any) -> tuple[str, float, Any]:
    if isinstance(entry, tuple) and len(entry) >= 2:
        first, score = entry[0], float(entry[1] or 0.0)
        if isinstance(first, str):
            return first, score, entry[2] if len(entry) > 2 else None
        eid = str(getattr(first, "id", "") or "")
        return eid, score, first
    if isinstance(entry, dict):
        eid = str(entry.get("id") or entry.get("memory_id") or "")
        score = float(entry.get("score") or entry.get("rrf_score") or 0.0)
        return eid, score, entry
    memory = getattr(entry, "memory", None)
    if memory is not None:
        eid = str(getattr(memory, "id", "") or "")
        score = float(getattr(entry, "score", 0.0) or 0.0)
        return eid, score, entry
    eid = str(getattr(entry, "id", "") or "")
    score = float(getattr(entry, "score", 0.0) or 0.0)
    return eid, score, entry


def fuse_three_way_rrf(
    ranked_lists: dict[str, Sequence[Any]],
    *,
    weights: dict[str, float] | None = None,
    rrf_k: float = DEFAULT_RRF_K,
    top_k: int = 12,
) -> list[AggregateRecallItem]:
    """Weighted Reciprocal Rank Fusion over up to 3 retrieval result lists."""
    w_map = dict(DEFAULT_WAY_WEIGHTS)
    if weights:
        for k, v in weights.items():
            w_map[k] = max(0.0, float(v))
    k_const = max(1.0, float(rrf_k or DEFAULT_RRF_K))

    fused: dict[str, AggregateRecallItem] = {}
    for way_name, entries in ranked_lists.items():
        way_weight = w_map.get(way_name, 0.8)
        if way_weight <= 0.0 or not entries:
            continue
        seen_in_way: set[str] = set()
        rank_pos = 0
        for raw_entry in entries:
            eid, raw_score, payload = _extract_id_and_score(raw_entry)
            if not eid or eid in seen_in_way:
                continue
            seen_in_way.add(eid)
            rank_pos += 1
            contrib = way_weight / (k_const + rank_pos)
            existing = fused.get(eid)
            if existing is None:
                fused[eid] = AggregateRecallItem(
                    item_id=eid,
                    rrf_score=contrib,
                    sources=[way_name],
                    ranks={way_name: rank_pos},
                    raw_scores={way_name: raw_score},
                    payload=payload,
                )
            else:
                existing.rrf_score += contrib
                if way_name not in existing.sources:
                    existing.sources.append(way_name)
                existing.ranks[way_name] = rank_pos
                existing.raw_scores[way_name] = raw_score
                if payload is not None and (
                    existing.payload is None
                    or (hasattr(payload, "memory") and not hasattr(existing.payload, "memory"))
                ):
                    existing.payload = payload

    ordered = sorted(
        fused.values(),
        key=lambda item: (item.rrf_score, len(item.sources), max(item.raw_scores.values(), default=0.0)),
        reverse=True,
    )
    return ordered[: max(1, int(top_k or 12))]


async def _run_timed_way(
    way_name: str,
    fn: Callable[[], Awaitable[Sequence[Any]]] | None,
) -> tuple[str, list[Any], float, str]:
    if fn is None:
        return way_name, [], 0.0, ""
    started = time.perf_counter()
    try:
        res = await fn()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return way_name, list(res or ()), elapsed_ms, ""
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return way_name, [], elapsed_ms, f"{type(exc).__name__}: {exc}"


async def aggregate_recall_3way(
    *,
    vector_fn: Callable[[], Awaitable[Sequence[Any]]] | None = None,
    fts_fn: Callable[[], Awaitable[Sequence[Any]]] | None = None,
    episode_kg_fn: Callable[[], Awaitable[Sequence[Any]]] | None = None,
    weights: dict[str, float] | None = None,
    rrf_k: float = DEFAULT_RRF_K,
    top_k: int = 12,
) -> AggregateRecallReport:
    """Concurrently execute ``vector`` + ``fts5_bm25`` + ``episode_kg_ppr`` and fuse via RRF."""
    started = time.perf_counter()
    results = await asyncio.gather(
        _run_timed_way("vector", vector_fn),
        _run_timed_way("fts5_bm25", fts_fn),
        _run_timed_way("episode_kg_ppr", episode_kg_fn),
    )

    ranked_lists: dict[str, Sequence[Any]] = {}
    way_timings: dict[str, float] = {}
    way_counts: dict[str, int] = {}
    way_errors: dict[str, str] = {}

    for way_name, items, elapsed_ms, err in results:
        ranked_lists[way_name] = items
        way_timings[way_name] = elapsed_ms
        way_counts[way_name] = len(items)
        if err:
            way_errors[way_name] = err

    fused_items = fuse_three_way_rrf(
        ranked_lists,
        weights=weights,
        rrf_k=rrf_k,
        top_k=top_k,
    )
    total_ms = (time.perf_counter() - started) * 1000.0
    return AggregateRecallReport(
        items=fused_items,
        way_timings_ms=way_timings,
        way_counts=way_counts,
        way_errors=way_errors,
        total_ms=total_ms,
    )


async def _run_topic_gated_ppr_way(
    engine: Any,
    query: str,
    ctx: Any,
    qvec: Sequence[float],
    *,
    top_k: int,
) -> list[tuple[str, float, dict[str, Any]]]:
    """Run ``SphericalTopicClusterer`` + ``TopicGatedPPR`` over the scoped KG subgraph."""
    if not qvec or not getattr(engine, "knowledge_graph_enabled", True):
        return []
    fetch_subgraph = getattr(engine.store, "fetch_scoped_knowledge_subgraph", None)
    if not callable(fetch_subgraph):
        return []
    from .graph_ppr import GraphNode, match_seed_nodes
    from .models import clean_text
    from .scope_envelope import ScopeEnvelope
    from .topic_graph_gating import SphericalTopicClusterer, TopicGatedPPR

    try:
        import numpy as np
    except Exception:
        return []

    graph_env = ScopeEnvelope.from_context(ctx)
    subgraph = await fetch_subgraph(
        scope=clean_text(getattr(ctx, "scope", ""), 32),
        session_id=clean_text(getattr(ctx, "session_id", ""), 200),
        group_id=clean_text(getattr(ctx, "group_id", ""), 120),
        owner_bot_id=graph_env.owner_bot_id,
        persona_id=graph_env.persona_id,
        user_id=graph_env.user_id,
        strict_session_only=bool(graph_env.strict_session_only),
        allow_group_public_in_private=bool(getattr(engine.policy, "allow_group_public_in_private", False)),
        envelope=graph_env,
    )
    raw_nodes = subgraph.get("nodes") if isinstance(subgraph, dict) else None
    raw_edges = subgraph.get("edges") if isinstance(subgraph, dict) else None
    if not raw_nodes or not raw_edges:
        return []

    edge_mem_ids = list(
        dict.fromkeys(
            clean_text(e.get("source_memory_id"), 120)
            for e in raw_edges
            if clean_text(e.get("source_memory_id"), 120)
        )
    )
    if len(edge_mem_ids) < 2:
        return []

    load_vecs = getattr(engine.store, "load_memory_embedding_vectors_sync", None)
    if not callable(load_vecs):
        return []
    provider_id = clean_text(getattr(engine, "embedding_provider_id", ""), 160)
    vec_map = await engine.store._run_sync(
        load_vecs,
        provider_id,
        edge_mem_ids[:400],
        len(qvec),
    )
    if not isinstance(vec_map, dict) or len(vec_map) < 2:
        return []

    ordered_ids = [mid for mid in edge_mem_ids if mid in vec_map]
    if len(ordered_ids) < 2:
        return []
    mat = np.asarray([vec_map[mid] for mid in ordered_ids], dtype=np.float32)

    g_nodes = [
        GraphNode(
            id=str(n["id"]),
            label=str(n.get("label") or ""),
            node_type=str(n.get("node_type") or ""),
            node_key=str(n.get("node_key") or ""),
            confidence=float(n.get("confidence") or 0.5),
        )
        for n in raw_nodes
    ]
    terms = engine._terms(query) if callable(getattr(engine, "_terms", None)) else []
    seed_weights = match_seed_nodes(g_nodes, terms, raw_query=query)

    n_topics = min(8, max(2, len(ordered_ids) // 3))
    clusterer = SphericalTopicClusterer(n_topics=n_topics, temperature=0.18, top_m_soft=2)
    clusterer.fit(ordered_ids, mat)
    ppr = TopicGatedPPR(
        clusterer,
        damping=float(getattr(engine, "graph_ppr_damping", 0.85) or 0.85),
        iterations=int(getattr(engine, "graph_ppr_max_iters", 12) or 12),
    )
    ppr.build_graph(raw_edges)
    ranked, activation = ppr.run_gated_ppr(
        qvec,
        seed_weights,
        top_topics=2,
        top_k=max(1, int(top_k or 8)),
    )
    if activation.gated_out or not ranked:
        return []
    return [
        (
            mid,
            float(score),
            {
                "kind": "topic_gated_ppr",
                "memory_id": mid,
                "active_topics": list(activation.topic_ids),
                "peak_similarity": round(float(activation.peak_similarity), 4),
            },
        )
        for mid, score in ranked
    ]


async def run_aggregate_recall(
    engine: Any,
    query: str,
    ctx: Any,
    top_k: int = 8,
    *,
    time_intent: Any = None,
) -> dict[str, Any]:
    """3-way concurrent aggregate RRF: ``vector`` + ``fts5_bm25`` + ``episode_kg_ppr``.

    - Runs ``_way_fts`` strictly on SQLite FTS5/BM25 (zero embedding / vector work).
    - Computes query embedding at most ONCE and shares it between ``_way_vector``
      and ``_way_episode_kg``.
    - Enforces ``user_id`` + ``ScopeEnvelope`` + ``VisibilityPolicy`` on all episode
      and Topic-Gated PPR hits, materializing every memory hit into ``results``.
    """
    from .episode_store import search_episodes_sync
    from .models import SearchResult, clean_text

    k = max(1, int(top_k or 8))
    include_pending = not bool(getattr(engine.policy, "hide_pending_review", True))

    # Share a single query-embedding task across vector and episode/KG ways (zero 2x API calls).
    qvec_task: asyncio.Task[list[float]] | None = None
    if bool(getattr(engine, "embedding_enabled", False)) and getattr(engine, "embedding_provider", None) is not None:
        qvec_task = asyncio.create_task(engine._call_embedding_provider(query))

    async def _shared_qvec() -> list[float]:
        if qvec_task is None:
            return []
        try:
            vec = await qvec_task
            return list(vec) if vec else []
        except asyncio.CancelledError:
            raise
        except Exception:
            return []

    async def _way_fts() -> list[SearchResult]:
        terms = engine._terms(query) if callable(getattr(engine, "_terms", None)) else [clean_text(query, 120)]
        kw_terms = (
            engine._keyword_candidate_terms(query, terms)
            if callable(getattr(engine, "_keyword_candidate_terms", None))
            else terms
        )
        fetch_terms = kw_terms or terms
        if not fetch_terms:
            return []

        admin_read_all = bool(getattr(engine.policy, "admin_read_all", False))
        fts_limit = max(k * 4, min(200, int(getattr(engine, "fts_candidate_limit", 120) or 120)))
        try:
            raw_mems = await engine.store.list_fts_candidate_memories(
                fetch_terms,
                limit=fts_limit,
                include_pending=include_pending,
                owner_bot_id="" if admin_read_all else clean_text(getattr(ctx, "bot_id", ""), 120),
                scope="" if admin_read_all else clean_text(getattr(ctx, "scope", ""), 32),
                group_id="" if admin_read_all else clean_text(getattr(ctx, "group_id", ""), 120),
                session_id="" if admin_read_all else clean_text(getattr(ctx, "session_id", ""), 200),
                user_id="" if admin_read_all else clean_text(getattr(ctx, "user_id", ""), 120),
                subject_person_id="" if admin_read_all else clean_text(getattr(ctx, "subject_person_id", ""), 120),
                strict_session_only=bool(getattr(ctx, "strict_session_only", False)),
                allow_cross_window=bool(
                    admin_read_all
                    or getattr(engine.policy, "allow_group_public_in_private", False)
                    or getattr(engine.policy, "enable_acl_rules", False)
                ),
            )
        except TypeError:
            raw_mems = await engine.store.list_fts_candidate_memories(
                fetch_terms,
                limit=fts_limit,
                include_pending=include_pending,
            )

        if len(raw_mems) < k and callable(getattr(engine.store, "list_keyword_candidate_memories", None)):
            kw_mems = await engine.store.list_keyword_candidate_memories(
                fetch_terms,
                limit=fts_limit,
                include_pending=include_pending,
            )
            seen = {m.id for m in raw_mems}
            for m in kw_mems:
                if m.id not in seen:
                    seen.add(m.id)
                    raw_mems.append(m)

        if time_intent is not None and getattr(time_intent, "active", False):
            overlap_fn = getattr(engine, "_memory_overlaps_time_window", None)
            if callable(overlap_fn):
                raw_mems = [m for m in raw_mems if overlap_fn(m, time_intent)]

        if not raw_mems:
            return []

        visible, _blocked = await engine.filter_visible_candidates(
            raw_mems,
            ctx,
            reason="fts5_bm25",
        )
        # Preserve FTS BM25 rank order with gentle lexical overlap boost.
        q_low = clean_text(query, 200).lower()
        term_lows = [t.lower() for t in fetch_terms if t]
        ranked_out: list[SearchResult] = []
        total_vis = max(1, len(visible))
        for idx, item in enumerate(visible):
            rank_score = 1.0 - (idx / (total_vis + 1.0)) * 0.5
            text_low = clean_text(getattr(item.memory, "content", ""), 600).lower()
            hit_ratio = (
                sum(1 for t in term_lows if t in text_low) / len(term_lows)
                if term_lows
                else 0.0
            )
            exact_bonus = 0.15 if (q_low and q_low in text_low) else 0.0
            combined = min(1.0, 0.55 * rank_score + 0.35 * hit_ratio + exact_bonus)
            ranked_out.append(
                SearchResult(memory=item.memory, score=round(combined, 6), reason="fts5_bm25")
            )
        ranked_out.sort(key=lambda r: r.score, reverse=True)
        return ranked_out[: max(k * 2, k)]

    async def _way_vector() -> list[tuple[str, float, Any]]:
        qvec = await _shared_qvec()
        if not qvec:
            return []
        mems, scores, diag = await engine._embedding_candidate_memories(
            query,
            ctx,
            include_pending=include_pending,
            time_intent=time_intent,
            precomputed_vector=qvec,
        )
        if isinstance(diag, dict) and isinstance(diag.get("sq8"), dict):
            engine.last_sq8_stats = dict(diag["sq8"])
        return [
            (
                m.id,
                float(scores.get(m.id, 0.0)),
                SearchResult(memory=m, score=float(scores.get(m.id, 0.0)), reason="vector_sq8"),
            )
            for m in mems
        ]

    matched_episodes: dict[str, dict[str, Any]] = {}

    async def _way_episode_kg() -> list[tuple[str, float, Any]]:
        conn = getattr(engine.store, "_conn", None)
        lock = getattr(engine.store, "_lock", None)
        qvec = await _shared_qvec()
        out: list[tuple[str, float, Any]] = []
        seen_best: dict[str, tuple[float, Any]] = {}

        if conn is not None and lock is not None:
            eps = await engine.store._run_sync(
                search_episodes_sync,
                conn,
                lock,
                query=query,
                query_vector=qvec or None,
                scope=clean_text(getattr(ctx, "scope", ""), 32),
                session_id=clean_text(getattr(ctx, "session_id", ""), 200),
                owner_bot_id=clean_text(getattr(ctx, "bot_id", ""), 120),
                persona_id=clean_text(getattr(ctx, "persona_id", ""), 120),
                group_id=clean_text(getattr(ctx, "group_id", ""), 120),
                user_id=clean_text(getattr(ctx, "user_id", ""), 120),
                top_k=k,
            )
            for ep, sc in eps:
                ep_dict = ep.to_dict()
                matched_episodes[ep.id] = ep_dict
                if ep.memory_ids:
                    for pos, mid in enumerate(ep.memory_ids):
                        decayed = max(0.01, float(sc) * (1.0 - min(0.30, 0.03 * pos)))
                        prev = seen_best.get(mid)
                        if prev is None or decayed > prev[0]:
                            seen_best[mid] = (decayed, {"kind": "episode_memory", "episode": ep_dict})
                else:
                    prev = seen_best.get(ep.id)
                    if prev is None or float(sc) > prev[0]:
                        seen_best[ep.id] = (float(sc), ep_dict)

        # Wire Topic-Gated PPR when query embedding and scoped KG subgraph are available.
        if qvec:
            try:
                ppr_hits = await _run_topic_gated_ppr_way(engine, query, ctx, qvec, top_k=k)
                for mid, sc, meta in ppr_hits:
                    prev = seen_best.get(mid)
                    if prev is None or sc > prev[0]:
                        seen_best[mid] = (sc, meta)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        for target_id, (sc, payload) in sorted(seen_best.items(), key=lambda kv: kv[1][0], reverse=True):
            out.append((target_id, sc, payload))
        return out

    try:
        report = await aggregate_recall_3way(
            vector_fn=_way_vector,
            fts_fn=_way_fts,
            episode_kg_fn=_way_episode_kg,
            top_k=k,
        )
    finally:
        if qvec_task is not None:
            if not qvec_task.done():
                qvec_task.cancel()
                try:
                    await qvec_task
                except BaseException:
                    pass
            elif not qvec_task.cancelled():
                try:
                    _ = qvec_task.exception()
                except BaseException:
                    pass

    # Materialize any episode/KG-only memory IDs into real VisibilityPolicy-checked SearchResults.
    missing_mem_ids = [
        it.item_id
        for it in report.items
        if not isinstance(it.payload, SearchResult) and it.item_id not in matched_episodes
    ]
    materialized_by_id: dict[str, SearchResult] = {}
    if missing_mem_ids and callable(getattr(engine.store, "get_memories_by_ids", None)):
        fetched_map = await engine.store.get_memories_by_ids(missing_mem_ids)
        fetched_records = [fetched_map[mid] for mid in missing_mem_ids if mid in fetched_map]
        if time_intent is not None and getattr(time_intent, "active", False):
            overlap_fn = getattr(engine, "_memory_overlaps_time_window", None)
            if callable(overlap_fn):
                fetched_records = [m for m in fetched_records if overlap_fn(m, time_intent)]
        if fetched_records:
            visible_ep, _blocked_ep = await engine.filter_visible_candidates(
                fetched_records,
                ctx,
                reason="episode_kg_ppr",
            )
            for sr in visible_ep:
                materialized_by_id[sr.memory.id] = sr

    final_results: list[SearchResult] = []
    final_items: list[AggregateRecallItem] = []
    for it in report.items:
        if isinstance(it.payload, SearchResult):
            final_results.append(
                SearchResult(
                    memory=it.payload.memory,
                    score=round(float(it.rrf_score), 6),
                    reason=f"aggregate_rrf:{'+'.join(it.sources)}",
                )
            )
            final_items.append(it)
        elif it.item_id in materialized_by_id:
            sr = materialized_by_id[it.item_id]
            promoted = SearchResult(
                memory=sr.memory,
                score=round(float(it.rrf_score), 6),
                reason=f"aggregate_rrf:{'+'.join(it.sources)}",
            )
            it.payload = promoted
            final_results.append(promoted)
            final_items.append(it)
        elif it.item_id in matched_episodes:
            # Episode-only record with no backing memory IDs: preserve in items & episodes.
            final_items.append(it)

    return {
        "items": [it.to_dict() for it in final_items],
        "results": final_results,
        "episodes": list(matched_episodes.values()),
        "diagnostics": report.to_diagnostics(),
    }
