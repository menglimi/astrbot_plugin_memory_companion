"""MIT clean-room independent graph entity & relation vector pool + zero-wordlist
relational query intent detector.

Maintains a lightweight per-scope in-memory embedding pool exclusively for
authorized knowledge-graph entities and relation triples (never touching SQLite
schema or breaking ScopeEnvelope isolation). When a query exhibits relational
intent — identified purely from structured query features, multi-entity graph
connectivity, and geometric projection onto the relation-triple vector space
(zero hardcoded Chinese keyword lists!) — dynamically boosts the MAD-RRF graph
channel weight from ``0.75`` to ``1.15``.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import math
import threading
from typing import Any

from .graph_ppr import GraphEdge, GraphNode, PPRDiffusionResult
from .models import clean_text
from .multi_turn_window import (
    cosine_similarity_vectors,
    default_turn_tokenize,
    lightweight_anchor_vector,
)

GRAPH_WEIGHT_DEFAULT = 0.75
GRAPH_WEIGHT_RELATIONAL = 1.15
ENTITY_POOL_VECTOR_DIM = 256
ENTITY_POOL_CACHE_MAX_SCOPES = 16
RELATIONAL_INTENT_THRESHOLD = 0.42
ENTITY_MATCH_MIN_SIM = 0.28
RELATION_MATCH_MIN_SIM = 0.22

_RELATIONAL_STRUCTURED_FOCUSES = frozenset({
    "relationship",
    "person_relation",
    "target_person",
    "social_graph",
    "entity_relation",
})
_FALLBACK_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class EntityPoolEntry:
    node_id: str
    label: str
    node_type: str
    node_key: str
    confidence: float
    vector: tuple[float, ...]
    dense_vector: tuple[float, ...] = ()


@dataclass(frozen=True, slots=True)
class RelationPoolEntry:
    source_node_id: str
    target_node_id: str
    source_label: str
    target_label: str
    relation_type: str
    source_memory_id: str
    confidence: float
    vector: tuple[float, ...]
    dense_vector: tuple[float, ...] = ()


@dataclass(frozen=True, slots=True)
class RelationPoolHit:
    source_node_id: str
    target_node_id: str
    source_label: str
    target_label: str
    relation_type: str
    source_memory_id: str
    score: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_label": self.source_label,
            "target_label": self.target_label,
            "relation_type": self.relation_type,
            "source_memory_id": self.source_memory_id,
            "score": round(self.score, 4),
        }


@dataclass(frozen=True, slots=True)
class RelationalIntentAssessment:
    is_relational: bool
    relational_score: float
    graph_channel_weight: float
    matched_entity_ids: tuple[str, ...] = ()
    matched_entity_labels: tuple[str, ...] = ()
    connected_entity_pair: bool = False
    relation_projection_score: float = 0.0
    relation_hits: tuple[RelationPoolHit, ...] = ()
    relation_memory_scores: Mapping[str, float] = field(default_factory=dict)
    signals: Mapping[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "is_relational": self.is_relational,
            "relational_score": round(self.relational_score, 4),
            "graph_channel_weight": round(self.graph_channel_weight, 4),
            "matched_entity_count": len(self.matched_entity_ids),
            "matched_entity_labels": list(self.matched_entity_labels[:6]),
            "connected_entity_pair": self.connected_entity_pair,
            "relation_projection_score": round(self.relation_projection_score, 4),
            "relation_hit_count": len(self.relation_hits),
            "signals": {k: round(float(v), 4) for k, v in self.signals.items()},
        }


def _normalize_dense(vec: Sequence[float] | None) -> tuple[float, ...]:
    if not vec:
        return ()
    vals = [float(v) for v in vec]
    if any(not math.isfinite(v) for v in vals):
        return ()
    norm_sq = math.fsum(v * v for v in vals)
    if not math.isfinite(norm_sq) or norm_sq <= 1e-12:
        return ()
    inv = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv for v in vals)


def _subgraph_fingerprint(nodes: Sequence[GraphNode], edges: Sequence[GraphEdge]) -> str:
    hasher = hashlib.blake2b(digest_size=12)
    hasher.update(f"n={len(nodes)};e={len(edges)};".encode("utf-8"))
    for node in sorted(nodes, key=lambda n: n.id):
        conf = round(float(getattr(node, "confidence", 0.0) or 0.0), 3)
        hasher.update(f"{node.id}|{node.label}|{node.node_type}|{conf}|".encode("utf-8", errors="ignore"))
    for edge in sorted(edges, key=lambda e: (e.source_node_id, e.target_node_id, e.relation_type, e.source_memory_id)):
        conf = round(float(getattr(edge, "confidence", 0.0) or 0.0), 3)
        ev = clean_text(getattr(edge, "evidence", ""), 80)
        hasher.update(
            f"{edge.source_node_id}->{edge.target_node_id}:{edge.relation_type}:{edge.source_memory_id}:{conf}:{ev}|".encode(
                "utf-8", errors="ignore"
            )
        )
    return hasher.hexdigest()


class EntityVectorPool:
    """Lightweight independent embedding pool for scoped graph entities & relations."""

    def __init__(
        self,
        nodes: Sequence[GraphNode],
        edges: Sequence[GraphEdge],
        *,
        scope_key: tuple[Any, ...] = (),
        fingerprint: str = "",
        entity_dense_embeddings: Mapping[str, Sequence[float]] | None = None,
        relation_dense_embeddings: Mapping[tuple[str, str, str], Sequence[float]] | None = None,
        dim: int = ENTITY_POOL_VECTOR_DIM,
    ) -> None:
        self.scope_key = scope_key
        self.fingerprint = fingerprint or _subgraph_fingerprint(nodes, edges)
        self.dim = max(32, int(dim or ENTITY_POOL_VECTOR_DIM))
        dense_ent = entity_dense_embeddings or {}
        dense_rel = relation_dense_embeddings or {}

        self.entities_by_id: dict[str, EntityPoolEntry] = {}
        for node in nodes:
            nid = clean_text(node.id, 120)
            label = clean_text(node.label, 120)
            if not nid or not label:
                continue
            node_key = clean_text(node.node_key, 120)
            node_type = clean_text(node.node_type, 48)
            surface = f"{label} {node_key}" if (node_key and node_key.casefold() != label.casefold()) else label
            vec = lightweight_anchor_vector(surface, dim=self.dim)
            self.entities_by_id[nid] = EntityPoolEntry(
                node_id=nid,
                label=label,
                node_type=node_type,
                node_key=node_key,
                confidence=max(0.1, min(1.0, float(node.confidence or 0.5))),
                vector=vec,
                dense_vector=_normalize_dense(dense_ent.get(nid)),
            )

        self.relations: list[RelationPoolEntry] = []
        self._neighbors: dict[str, set[str]] = defaultdict(set)
        self._node_relations: dict[str, list[RelationPoolEntry]] = defaultdict(list)

        for edge in edges:
            src_id = clean_text(edge.source_node_id, 120)
            dst_id = clean_text(edge.target_node_id, 120)
            if not src_id or not dst_id or src_id == dst_id:
                continue
            src_ent = self.entities_by_id.get(src_id)
            dst_ent = self.entities_by_id.get(dst_id)
            if src_ent is None or dst_ent is None:
                continue
            rel_type = clean_text(edge.relation_type, 64)
            evidence = clean_text(edge.evidence, 240)
            mem_id = clean_text(edge.source_memory_id, 120)
            triple_text = " ".join(part for part in (src_ent.label, rel_type, dst_ent.label, evidence) if part)
            rel_vec = lightweight_anchor_vector(triple_text, dim=self.dim)
            rel_dense = _normalize_dense(dense_rel.get((src_id, rel_type, dst_id)))
            entry = RelationPoolEntry(
                source_node_id=src_id,
                target_node_id=dst_id,
                source_label=src_ent.label,
                target_label=dst_ent.label,
                relation_type=rel_type,
                source_memory_id=mem_id,
                confidence=max(0.1, min(1.0, float(edge.confidence or 0.5))),
                vector=rel_vec,
                dense_vector=rel_dense,
            )
            self.relations.append(entry)
            self._neighbors[src_id].add(dst_id)
            self._neighbors[dst_id].add(src_id)
            self._node_relations[src_id].append(entry)
            self._node_relations[dst_id].append(entry)

    @property
    def entity_count(self) -> int:
        return len(self.entities_by_id)

    @property
    def relation_count(self) -> int:
        return len(self.relations)

    def are_connected(self, node_ids: Sequence[str], *, max_hops: int = 2) -> bool:
        """Return True when at least two distinct matched entities connect within ``max_hops``."""
        unique = [nid for nid in dict.fromkeys(node_ids) if nid in self._neighbors]
        if len(unique) < 2:
            return False
        target_set = set(unique)
        for nid in unique:
            nbrs = self._neighbors.get(nid, set())
            if nbrs & (target_set - {nid}):
                return True
            if max_hops >= 2:
                for mid in nbrs:
                    if self._neighbors.get(mid, set()) & (target_set - {nid}):
                        return True
        return False

    def match_entity_seeds(
        self,
        query: str,
        *,
        query_terms: Sequence[str] = (),
        query_dense_vector: Sequence[float] | None = None,
        top_k: int = 8,
        min_sim: float = ENTITY_MATCH_MIN_SIM,
    ) -> dict[str, float]:
        """Match query against the independent entity vector pool to supply PPR seeds."""
        q_clean = clean_text(query, 400)
        if not q_clean or not self.entities_by_id:
            return {}
        q_norm = q_clean.casefold()
        q_terms = tuple(
            dict.fromkeys(
                clean_text(t, 80).casefold()
                for t in (*(query_terms or ()), *default_turn_tokenize(q_clean))
                if len(clean_text(t, 80)) >= 2
            )
        )
        q_local_vec = lightweight_anchor_vector(q_clean, tokens=q_terms, dim=self.dim)
        q_dense = _normalize_dense(query_dense_vector)

        scored: list[tuple[float, str]] = []
        for nid, ent in self.entities_by_id.items():
            lbl_norm = ent.label.casefold()
            sim = 0.0
            if len(lbl_norm) >= 2 and lbl_norm in q_norm:
                sim = max(sim, 0.92)
            elif q_local_vec and ent.vector:
                sim = max(sim, cosine_similarity_vectors(q_local_vec, ent.vector))
            if q_dense and ent.dense_vector:
                sim = max(sim, cosine_similarity_vectors(q_dense, ent.dense_vector))
            if sim >= min_sim:
                weighted = sim * max(0.45, min(1.0, ent.confidence + 0.35))
                scored.append((round(weighted, 6), nid))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return {nid: score for score, nid in scored[: max(1, int(top_k or 8))]}

    def match_relation_edges(
        self,
        query: str,
        *,
        query_terms: Sequence[str] = (),
        matched_entity_ids: Sequence[str] = (),
        query_dense_vector: Sequence[float] | None = None,
        top_k: int = 12,
        min_sim: float = RELATION_MATCH_MIN_SIM,
    ) -> list[RelationPoolHit]:
        """Project query onto the independent relation-triple vector pool."""
        q_clean = clean_text(query, 400)
        if not q_clean or not self.relations:
            return []
        q_norm = q_clean.casefold()
        q_terms = tuple(
            dict.fromkeys(
                clean_text(t, 80).casefold()
                for t in (*(query_terms or ()), *default_turn_tokenize(q_clean))
                if len(clean_text(t, 80)) >= 2
            )
        )
        q_local_vec = lightweight_anchor_vector(q_clean, tokens=q_terms, dim=self.dim)
        q_dense = _normalize_dense(query_dense_vector)
        matched_set = set(matched_entity_ids)

        hits: list[RelationPoolHit] = []
        for rel in self.relations:
            local_cos = (
                cosine_similarity_vectors(q_local_vec, rel.vector)
                if (q_local_vec and rel.vector)
                else 0.0
            )
            dense_cos = (
                cosine_similarity_vectors(q_dense, rel.dense_vector)
                if (q_dense and rel.dense_vector)
                else 0.0
            )
            proj_sim = max(0.0, local_cos, dense_cos)

            src_hit = rel.source_node_id in matched_set or (
                len(rel.source_label) >= 2 and rel.source_label.casefold() in q_norm
            )
            dst_hit = rel.target_node_id in matched_set or (
                len(rel.target_label) >= 2 and rel.target_label.casefold() in q_norm
            )
            rel_label_hit = bool(
                rel.relation_type
                and len(rel.relation_type) >= 2
                and rel.relation_type.casefold() in q_norm
            )

            # Structural boost when both endpoints or endpoint+relation project onto the query
            endpoint_bonus = 0.0
            if src_hit and dst_hit:
                endpoint_bonus = 0.45
            elif (src_hit or dst_hit) and rel_label_hit:
                endpoint_bonus = 0.35
            elif (src_hit or dst_hit) and proj_sim >= min_sim:
                endpoint_bonus = 0.14

            score = min(1.0, (proj_sim * 0.85 + endpoint_bonus) * max(0.5, min(1.0, rel.confidence + 0.30)))
            if score >= min_sim and (proj_sim >= min_sim or endpoint_bonus >= 0.35):
                hits.append(
                    RelationPoolHit(
                        source_node_id=rel.source_node_id,
                        target_node_id=rel.target_node_id,
                        source_label=rel.source_label,
                        target_label=rel.target_label,
                        relation_type=rel.relation_type,
                        source_memory_id=rel.source_memory_id,
                        score=round(score, 6),
                    )
                )

        hits.sort(key=lambda h: (-h.score, h.source_node_id, h.target_node_id))
        return hits[: max(1, int(top_k or 12))]

    def assess_relational_intent(
        self,
        query: str,
        *,
        query_terms: Sequence[str] = (),
        matched_seed_ids: Sequence[str] = (),
        ppr_result: PPRDiffusionResult | None = None,
        target_person_active: bool = False,
        memory_query_focus: str = "",
        query_dense_vector: Sequence[float] | None = None,
    ) -> RelationalIntentAssessment:
        """Detect relational query intent with zero CJK wordlists and compute graph weight.

        Combines:
          1. Multi-entity co-occurrence in the entity vector pool / seed matches
          2. 1-hop / 2-hop graph connectivity between matched entities
          3. Geometric projection onto the relation-triple vector pool
          4. Structured query focus / target-person metadata & PPR multi-hop signal

        Returns ``graph_channel_weight = 1.15`` when relational intent holds,
        otherwise the standard ``0.75``.
        """
        pool_seeds = self.match_entity_seeds(
            query,
            query_terms=query_terms,
            query_dense_vector=query_dense_vector,
        )
        merged_entity_ids = tuple(
            dict.fromkeys([*(matched_seed_ids or ()), *pool_seeds.keys()])
        )
        valid_entity_ids = tuple(nid for nid in merged_entity_ids if nid in self.entities_by_id)
        entity_labels = tuple(self.entities_by_id[nid].label for nid in valid_entity_ids)

        rel_hits = self.match_relation_edges(
            query,
            query_terms=query_terms,
            matched_entity_ids=valid_entity_ids,
            query_dense_vector=query_dense_vector,
        )
        max_rel_proj = rel_hits[0].score if rel_hits else 0.0
        connected_pair = self.are_connected(valid_entity_ids, max_hops=2)

        # Pure structural & geometric feature aggregation (zero CJK wordlists)
        multi_entity_sig = 0.0
        if len(valid_entity_ids) >= 3:
            multi_entity_sig = 0.55
        elif len(valid_entity_ids) == 2:
            multi_entity_sig = 0.45

        connected_sig = 0.32 if connected_pair else 0.0
        relation_proj_sig = min(0.45, max_rel_proj * 0.68) if max_rel_proj >= RELATION_MATCH_MIN_SIM else 0.0

        ppr_sig = 0.0
        if ppr_result is not None and ppr_result.memory_hits:
            has_multi_hop = any(h.hop_distance >= 1 for h in ppr_result.memory_hits)
            if len(ppr_result.seed_node_ids) >= 2 and has_multi_hop:
                ppr_sig = 0.22
            elif has_multi_hop and len(valid_entity_ids) >= 1 and max_rel_proj >= RELATION_MATCH_MIN_SIM:
                ppr_sig = 0.16

        focus_norm = clean_text(memory_query_focus, 40).lower()
        structured_sig = 0.0
        if focus_norm in _RELATIONAL_STRUCTURED_FOCUSES:
            structured_sig = 0.45
        elif target_person_active and (len(valid_entity_ids) >= 1 or max_rel_proj >= RELATION_MATCH_MIN_SIM):
            structured_sig = 0.30

        relational_score = min(
            1.0,
            multi_entity_sig + connected_sig + relation_proj_sig + ppr_sig + structured_sig,
        )
        is_relational = relational_score >= RELATIONAL_INTENT_THRESHOLD
        graph_weight = GRAPH_WEIGHT_RELATIONAL if is_relational else GRAPH_WEIGHT_DEFAULT

        relation_memory_scores: dict[str, float] = {}
        for hit in rel_hits:
            if hit.source_memory_id:
                prev = relation_memory_scores.get(hit.source_memory_id, 0.0)
                if hit.score > prev:
                    relation_memory_scores[hit.source_memory_id] = hit.score

        return RelationalIntentAssessment(
            is_relational=is_relational,
            relational_score=round(relational_score, 6),
            graph_channel_weight=graph_weight,
            matched_entity_ids=valid_entity_ids,
            matched_entity_labels=entity_labels,
            connected_entity_pair=connected_pair,
            relation_projection_score=round(max_rel_proj, 6),
            relation_hits=tuple(rel_hits[:8]),
            relation_memory_scores=relation_memory_scores,
            signals={
                "multi_entity": multi_entity_sig,
                "connected_pair": connected_sig,
                "relation_projection": relation_proj_sig,
                "ppr_bridge": ppr_sig,
                "structured_focus": structured_sig,
            },
        )


def _get_store_entity_pool_cache(store: Any) -> OrderedDict[tuple[Any, ...], EntityVectorPool]:
    cache = getattr(store, "_entity_vector_pool_cache", None)
    if not isinstance(cache, OrderedDict):
        cache = OrderedDict()
        store._entity_vector_pool_cache = cache
    return cache


def clear_entity_vector_pool_cache(store: Any) -> None:
    """Clear cached scoped entity/relation vector pools attached to ``store``."""
    cache = getattr(store, "_entity_vector_pool_cache", None)
    if isinstance(cache, OrderedDict):
        cache.clear()


def ensure_entity_vector_pool(
    store: Any,
    *,
    scope_key: tuple[Any, ...],
    nodes: Sequence[GraphNode],
    edges: Sequence[GraphEdge],
    entity_dense_embeddings: Mapping[str, Sequence[float]] | None = None,
    relation_dense_embeddings: Mapping[tuple[str, str, str], Sequence[float]] | None = None,
) -> EntityVectorPool | None:
    """Lazily build or reuse the scoped entity & relation vector pool."""
    if not nodes:
        return None
    fp = _subgraph_fingerprint(nodes, edges)
    if store is None:
        return EntityVectorPool(
            nodes,
            edges,
            scope_key=scope_key,
            fingerprint=fp,
            entity_dense_embeddings=entity_dense_embeddings,
            relation_dense_embeddings=relation_dense_embeddings,
        )

    lock = getattr(store, "_vector_search_lock", None) or _FALLBACK_LOCK
    with lock:
        cache = _get_store_entity_pool_cache(store)
        cached = cache.get(scope_key)
        if (
            cached is not None
            and cached.fingerprint == fp
            and entity_dense_embeddings is None
            and relation_dense_embeddings is None
        ):
            cache.move_to_end(scope_key)
            return cached

    pool = EntityVectorPool(
        nodes,
        edges,
        scope_key=scope_key,
        fingerprint=fp,
        entity_dense_embeddings=entity_dense_embeddings,
        relation_dense_embeddings=relation_dense_embeddings,
    )
    with lock:
        cache = _get_store_entity_pool_cache(store)
        cache.pop(scope_key, None)
        cache[scope_key] = pool
        while len(cache) > ENTITY_POOL_CACHE_MAX_SCOPES:
            cache.popitem(last=False)
    return pool


__all__ = [
    "ENTITY_MATCH_MIN_SIM",
    "ENTITY_POOL_CACHE_MAX_SCOPES",
    "ENTITY_POOL_VECTOR_DIM",
    "GRAPH_WEIGHT_DEFAULT",
    "GRAPH_WEIGHT_RELATIONAL",
    "RELATIONAL_INTENT_THRESHOLD",
    "RELATION_MATCH_MIN_SIM",
    "EntityPoolEntry",
    "EntityVectorPool",
    "RelationPoolEntry",
    "RelationPoolHit",
    "RelationalIntentAssessment",
    "clear_entity_vector_pool_cache",
    "ensure_entity_vector_pool",
]
