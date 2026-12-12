"""Sparse Multi-Hop Personalized PageRank & Posterior Coverage Gate (MIT Clean-Room).

Operates directly on MemoryCompanion's existing scoped relational tables
(``knowledge_nodes``, ``knowledge_edges``, ``memory_person_links``,
``cross_window_threads``) with zero schema migration and strict ``ScopeEnvelope``
isolation enforced upstream at SQL read time.

Core components (100% original clean-room implementation):
  1. ``edge_grounding_reliability``: downweights weakly grounded or unverified
     edges (both endpoints grounded > single endpoint grounded > weak edge).
  2. ``SparseGraphPPR``: 2–3 hop damped Personalized PageRank via sparse power
     iteration (``d=0.85``, ``<=15`` iterations, ``<5ms`` typical runtime) with
     multi-hop path explanation tracing.
  3. ``posterior_coverage_fill``: evaluates how well primary retrieval Top-K
     already covers the query's seed concepts/entities; inserts 0 graph slots
     when already covered, and fills up to ``max_graph_slots=2`` high-novelty
     multi-hop memories strictly when a coverage gap exists.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
import time
from typing import Any

from .models import clean_text

DEFAULT_PPR_DAMPING = 0.85
DEFAULT_PPR_MAX_ITERS = 15
DEFAULT_PPR_MAX_HOPS = 3
DEFAULT_PPR_TOLERANCE = 1e-5
DEFAULT_MAX_GRAPH_SLOTS = 2
DEFAULT_COVERAGE_SUFFICIENT_THRESHOLD = 0.85

RELIABILITY_BOTH_GROUNDED = 1.0
RELIABILITY_SINGLE_GROUNDED = 0.72
RELIABILITY_UNGROUNDED = 0.40


@dataclass(frozen=True, slots=True)
class GraphNode:
    id: str
    label: str
    node_type: str = ""
    node_key: str = ""
    confidence: float = 0.5


@dataclass(frozen=True, slots=True)
class GraphEdge:
    source_node_id: str
    target_node_id: str
    relation_type: str = ""
    source_memory_id: str = ""
    confidence: float = 0.5
    evidence: str = ""


@dataclass(slots=True)
class PPRMemoryHit:
    memory_id: str
    score: float
    hop_distance: int
    matched_entities: list[str] = field(default_factory=list)
    path_summary: str = ""
    reliability: float = 1.0


@dataclass(slots=True)
class PPRDiffusionResult:
    node_scores: dict[str, float] = field(default_factory=dict)
    memory_scores: dict[str, float] = field(default_factory=dict)
    memory_hits: list[PPRMemoryHit] = field(default_factory=list)
    seed_node_ids: list[str] = field(default_factory=list)
    expanded_labels: list[str] = field(default_factory=list)
    iterations: int = 0
    elapsed_ms: float = 0.0
    node_count: int = 0
    edge_count: int = 0


@dataclass(slots=True)
class PosteriorFillResult:
    selected_memory_ids: list[str] = field(default_factory=list)
    selected_hits: list[PPRMemoryHit] = field(default_factory=list)
    primary_coverage_ratio: float = 1.0
    covered_seed_labels: list[str] = field(default_factory=list)
    missing_seed_labels: list[str] = field(default_factory=list)
    skipped_reason: str = ""


def edge_grounding_reliability(
    edge: GraphEdge,
    grounded_node_ids: frozenset[str] | set[str],
) -> float:
    """Score edge reliability by endpoint entity grounding and memory provenance."""
    src_grounded = edge.source_node_id in grounded_node_ids
    dst_grounded = edge.target_node_id in grounded_node_ids
    has_memory = bool(clean_text(edge.source_memory_id, 120))
    if src_grounded and dst_grounded and has_memory:
        base = RELIABILITY_BOTH_GROUNDED
    elif (src_grounded or dst_grounded) and has_memory:
        base = RELIABILITY_SINGLE_GROUNDED
    elif src_grounded and dst_grounded:
        base = RELIABILITY_SINGLE_GROUNDED
    else:
        base = RELIABILITY_UNGROUNDED
    conf = max(0.15, min(1.0, float(edge.confidence or 0.5)))
    return round(base * conf, 6)


def match_seed_nodes(
    nodes: Sequence[GraphNode],
    query_terms: Sequence[str],
    *,
    raw_query: str = "",
) -> dict[str, float]:
    """Identify seed nodes matching query terms or raw query text with seed weights."""
    norm_terms = [clean_text(t, 80).casefold() for t in (query_terms or ()) if clean_text(t, 80)]
    norm_query = clean_text(raw_query, 320).casefold()
    if not norm_terms and not norm_query:
        return {}

    seeds: dict[str, float] = {}
    for node in nodes:
        label_norm = clean_text(node.label, 120).casefold()
        key_norm = clean_text(node.node_key, 120).casefold()
        if not label_norm and not key_norm:
            continue
        weight = 0.0
        for term in norm_terms:
            if not term:
                continue
            if label_norm == term or key_norm == term:
                weight = max(weight, 1.0)
            elif len(term) >= 2 and (term in label_norm or (label_norm and len(label_norm) >= 2 and label_norm in term)):
                weight = max(weight, 0.78)
        if norm_query and label_norm and len(label_norm) >= 2 and label_norm in norm_query:
            weight = max(weight, 0.92)
        if weight > 0.0:
            seeds[node.id] = weight * max(0.35, min(1.0, float(node.confidence or 0.5) + 0.35))
    return seeds


class SparseGraphPPR:
    """Fast sparse Personalized PageRank over a scoped MemoryCompanion subgraph."""

    def __init__(
        self,
        nodes: Sequence[GraphNode],
        edges: Sequence[GraphEdge],
        *,
        person_memory_links: Sequence[Mapping[str, Any]] = (),
        cross_window_threads: Sequence[Mapping[str, Any]] = (),
        damping: float = DEFAULT_PPR_DAMPING,
        max_iters: int = DEFAULT_PPR_MAX_ITERS,
        max_hops: int = DEFAULT_PPR_MAX_HOPS,
        tolerance: float = DEFAULT_PPR_TOLERANCE,
    ) -> None:
        self.damping = max(0.05, min(0.98, float(damping)))
        self.max_iters = max(1, min(30, int(max_iters)))
        self.max_hops = max(1, min(5, int(max_hops)))
        self.tolerance = max(1e-8, float(tolerance))

        self.nodes_by_id: dict[str, GraphNode] = {n.id: n for n in nodes if n.id}
        self._grounded_ids: frozenset[str] = frozenset(
            n.id
            for n in self.nodes_by_id.values()
            if n.label and (n.node_type in {"person", "user", "entity", "place", "topic", "project"} or n.confidence >= 0.4)
        )
        # Adjacency: node_id -> list of (neighbor_id, weight, relation_type, source_memory_id, reliability)
        self._adj: dict[str, list[tuple[str, float, str, str, float]]] = defaultdict(list)
        # Memory provenance links: node_id -> list of (memory_id, weight, relation_type)
        self._node_memories: dict[str, list[tuple[str, float, str]]] = defaultdict(list)
        self._edge_count = 0

        for edge in edges:
            if not edge.source_node_id or not edge.target_node_id:
                continue
            if edge.source_node_id == edge.target_node_id:
                continue
            if edge.source_node_id not in self.nodes_by_id or edge.target_node_id not in self.nodes_by_id:
                continue
            rel_weight = edge_grounding_reliability(edge, self._grounded_ids)
            mem_id = clean_text(edge.source_memory_id, 120)
            rel_type = clean_text(edge.relation_type, 64)
            # Bidirectional diffusion (undirected traversal with slight forward preference)
            self._adj[edge.source_node_id].append((edge.target_node_id, rel_weight, rel_type, mem_id, rel_weight))
            self._adj[edge.target_node_id].append((edge.source_node_id, rel_weight * 0.85, rel_type, mem_id, rel_weight))
            self._edge_count += 1
            if mem_id:
                self._node_memories[edge.source_node_id].append((mem_id, rel_weight, rel_type))
                self._node_memories[edge.target_node_id].append((mem_id, rel_weight, rel_type))

        # Bridge existing memory_person_links onto matching person/user nodes
        if person_memory_links:
            key_to_node_ids: dict[str, list[str]] = defaultdict(list)
            for node in self.nodes_by_id.values():
                if node.node_key:
                    key_to_node_ids[node.node_key.casefold()].append(node.id)
                if node.label:
                    key_to_node_ids[node.label.casefold()].append(node.id)
            for link in person_memory_links:
                uid = clean_text(link.get("user_id"), 120).casefold()
                mid = clean_text(link.get("memory_id"), 120)
                role = clean_text(link.get("link_role"), 32) or "participant"
                if not uid or not mid:
                    continue
                role_w = 0.95 if role in {"subject", "fact_subject"} else 0.65
                for nid in key_to_node_ids.get(uid, ()):
                    self._node_memories[nid].append((mid, role_w, f"person_link:{role}"))

        # Bridge open cross_window_threads onto topic nodes so cross-window continuity participates
        if cross_window_threads:
            label_to_nodes: dict[str, list[str]] = defaultdict(list)
            for node in self.nodes_by_id.values():
                if node.label:
                    label_to_nodes[node.label.casefold()].append(node.id)
            for thread in cross_window_threads:
                topic = clean_text(thread.get("topic"), 120).casefold()
                if not topic:
                    continue
                matched = [nid for lbl, nids in label_to_nodes.items() if lbl in topic or topic in lbl for nid in nids]
                unique_matched = list(dict.fromkeys(matched))[:6]
                for i in range(len(unique_matched)):
                    for j in range(i + 1, len(unique_matched)):
                        u, v = unique_matched[i], unique_matched[j]
                        self._adj[u].append((v, 0.55, "cross_window_thread", "", 0.55))
                        self._adj[v].append((u, 0.55, "cross_window_thread", "", 0.55))
                        self._edge_count += 1

    def diffuse(
        self,
        seed_weights: Mapping[str, float],
        *,
        top_memories: int = 16,
        top_labels: int = 12,
    ) -> PPRDiffusionResult:
        """Run hop-bounded sparse Personalized PageRank from ``seed_weights``."""
        t0 = time.perf_counter()
        valid_seeds = {
            nid: float(w)
            for nid, w in (seed_weights or {}).items()
            if nid in self.nodes_by_id and float(w) > 0.0
        }
        if not valid_seeds or not self._adj:
            return PPRDiffusionResult(
                seed_node_ids=list(valid_seeds.keys()),
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                node_count=len(self.nodes_by_id),
                edge_count=self._edge_count,
            )

        # Restrict active frontier to <= max_hops from seed nodes via BFS (keeps runtime <5ms)
        hop_dist: dict[str, int] = {nid: 0 for nid in valid_seeds}
        parent_trace: dict[str, tuple[str, str]] = {}
        frontier = list(valid_seeds.keys())
        for hop in range(1, self.max_hops + 1):
            next_frontier: list[str] = []
            for curr in frontier:
                for nbr, _w, rel_type, _mid, _rel in self._adj.get(curr, ()):
                    if nbr not in hop_dist:
                        hop_dist[nbr] = hop
                        parent_trace[nbr] = (curr, rel_type)
                        next_frontier.append(nbr)
            if not next_frontier:
                break
            frontier = next_frontier

        active_nodes = list(hop_dist.keys())
        active_set = set(active_nodes)

        # Normalize restart distribution s over seed nodes
        seed_sum = math.fsum(valid_seeds.values())
        restart: dict[str, float] = {nid: w / seed_sum for nid, w in valid_seeds.items()}

        # Precompute outgoing transition sums within active subgraph
        out_transitions: dict[str, list[tuple[str, float]]] = {}
        for u in active_nodes:
            nbrs = [(v, w) for (v, w, _r, _m, _rel) in self._adj.get(u, ()) if v in active_set and w > 0.0]
            if not nbrs:
                continue
            total_w = math.fsum(w for _, w in nbrs)
            if total_w > 0.0:
                out_transitions[u] = [(v, w / total_w) for v, w in nbrs]

        # Power iteration: p_{t+1} = (1 - d) * s + d * (P^T p_t + dangling * s)
        p: dict[str, float] = {u: restart.get(u, 0.0) for u in active_nodes}
        iterations = 0
        for it in range(1, self.max_iters + 1):
            iterations = it
            p_next: dict[str, float] = {u: (1.0 - self.damping) * restart.get(u, 0.0) for u in active_nodes}
            dangling_mass = 0.0
            for u, mass in p.items():
                if mass <= 1e-12:
                    continue
                trans = out_transitions.get(u)
                if not trans:
                    dangling_mass += mass
                    continue
                scaled = self.damping * mass
                for v, prob in trans:
                    p_next[v] = p_next.get(v, 0.0) + scaled * prob
            if dangling_mass > 0.0:
                d_scaled = self.damping * dangling_mass
                for sid, r_prob in restart.items():
                    p_next[sid] = p_next.get(sid, 0.0) + d_scaled * r_prob

            l1_diff = math.fsum(abs(p_next[u] - p.get(u, 0.0)) for u in active_nodes)
            p = p_next
            if l1_diff <= self.tolerance:
                break

        def _format_path(node_id: str) -> str:
            parts: list[str] = []
            cur = node_id
            guard = 0
            while cur in parent_trace and guard <= self.max_hops:
                prev, rel = parent_trace[cur]
                cur_label = self.nodes_by_id[cur].label or cur
                parts.append(f"-({rel or 'related'})->{cur_label}")
                cur = prev
                guard += 1
            root_label = self.nodes_by_id[cur].label if cur in self.nodes_by_id else cur
            parts.reverse()
            return root_label + "".join(parts)

        # Aggregate diffused node scores onto memories (preferring multi-hop reachable memories)
        mem_score: dict[str, float] = {}
        mem_hops: dict[str, int] = {}
        mem_entities: dict[str, list[str]] = defaultdict(list)
        mem_best_path: dict[str, tuple[int, float, str, float]] = {}

        for nid, node_mass in p.items():
            if node_mass <= 1e-9:
                continue
            hop = hop_dist.get(nid, 0)
            node_obj = self.nodes_by_id.get(nid)
            node_label = node_obj.label if node_obj is not None else nid
            # Edge provenance directly attached to this node
            for mem_id, weight, _rel in self._node_memories.get(nid, ()):
                contrib = node_mass * weight
                mem_score[mem_id] = mem_score.get(mem_id, 0.0) + contrib
                prev_hop = mem_hops.get(mem_id)
                if prev_hop is None or hop > prev_hop:
                    mem_hops[mem_id] = hop
                if node_label and node_label not in mem_entities[mem_id]:
                    mem_entities[mem_id].append(node_label)
                best_prev = mem_best_path.get(mem_id)
                if best_prev is None or (hop, contrib) > (best_prev[0], best_prev[1]):
                    mem_best_path[mem_id] = (hop, contrib, _format_path(nid), weight)

        ranked_mems = sorted(mem_score.items(), key=lambda item: (-item[1], item[0]))[: max(1, int(top_memories))]
        hits = [
            PPRMemoryHit(
                memory_id=mid,
                score=round(sc, 6),
                hop_distance=mem_hops.get(mid, 0),
                matched_entities=mem_entities.get(mid, [])[:6],
                path_summary=(mem_best_path.get(mid, (0, 0.0, "", 1.0))[2]),
                reliability=round(mem_best_path.get(mid, (0, 0.0, "", 1.0))[3], 4),
            )
            for mid, sc in ranked_mems
        ]

        # Collect top diffused non-seed labels for optional query expansion
        ranked_nodes = sorted(
            ((nid, sc) for nid, sc in p.items() if nid not in valid_seeds and sc > 1e-6),
            key=lambda item: (-item[1], item[0]),
        )
        expanded_labels: list[str] = []
        seen_labels: set[str] = {
            self.nodes_by_id[sid].label.casefold()
            for sid in valid_seeds
            if sid in self.nodes_by_id and self.nodes_by_id[sid].label
        }
        for nid, _sc in ranked_nodes:
            lbl = clean_text(self.nodes_by_id[nid].label, 80) if nid in self.nodes_by_id else ""
            if lbl and lbl.casefold() not in seen_labels:
                seen_labels.add(lbl.casefold())
                expanded_labels.append(lbl)
                if len(expanded_labels) >= max(1, int(top_labels)):
                    break

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return PPRDiffusionResult(
            node_scores={nid: round(sc, 6) for nid, sc in p.items()},
            memory_scores={mid: round(sc, 6) for mid, sc in ranked_mems},
            memory_hits=hits,
            seed_node_ids=list(valid_seeds.keys()),
            expanded_labels=expanded_labels,
            iterations=iterations,
            elapsed_ms=elapsed_ms,
            node_count=len(self.nodes_by_id),
            edge_count=self._edge_count,
        )


def posterior_coverage_fill(
    *,
    ppr_result: PPRDiffusionResult,
    primary_memory_ids: Sequence[str],
    primary_memory_texts: Mapping[str, str],
    candidate_memory_texts: Mapping[str, str],
    seed_labels: Sequence[str],
    max_graph_slots: int = DEFAULT_MAX_GRAPH_SLOTS,
    coverage_threshold: float = DEFAULT_COVERAGE_SUFFICIENT_THRESHOLD,
) -> PosteriorFillResult:
    """Posterior Graph coverage-gap fill gate (restraint-first, max 2 slots).

    Evaluates whether primary retrieval Top-K already covers the query's seed
    entities/concepts AND top diffused multi-hop target concepts. When primary
    Top-K already provides complete coverage (``>= coverage_threshold``), inserts
    ZERO extra graph candidates so noisy graph edges never crowd out precision
    hits. When a genuine coverage gap exists, selects up to ``max_graph_slots``
    novel multi-hop candidates ranked by ``query_relevance * novelty * gap_fill``.
    """
    primary_set = {clean_text(mid, 120) for mid in (primary_memory_ids or ()) if clean_text(mid, 120)}
    primary_corpus = " ".join(
        clean_text(primary_memory_texts.get(mid, ""), 400).casefold()
        for mid in primary_set
    )

    # Target concept set: seed labels + top 3 multi-hop expanded labels
    target_labels: list[str] = []
    seen_t: set[str] = set()
    for raw in (*list(seed_labels or ()), *list(ppr_result.expanded_labels[:3])):
        lbl = clean_text(raw, 80)
        if lbl and lbl.casefold() not in seen_t:
            seen_t.add(lbl.casefold())
            target_labels.append(lbl)

    if not target_labels or not ppr_result.memory_hits or max_graph_slots <= 0:
        return PosteriorFillResult(
            primary_coverage_ratio=1.0,
            skipped_reason="no_graph_candidates_or_targets",
        )

    covered = [lbl for lbl in target_labels if lbl.casefold() in primary_corpus]
    missing = [lbl for lbl in target_labels if lbl.casefold() not in primary_corpus]
    coverage_ratio = len(covered) / float(len(target_labels))

    if not missing or coverage_ratio >= float(coverage_threshold):
        return PosteriorFillResult(
            primary_coverage_ratio=round(coverage_ratio, 4),
            covered_seed_labels=covered,
            missing_seed_labels=missing,
            skipped_reason="primary_coverage_sufficient",
        )

    # Score unseen graph memories by relevance * novelty * gap_fill
    max_ppr = max((h.score for h in ppr_result.memory_hits), default=1.0) or 1.0
    primary_tokens = set(primary_corpus.split())
    scored: list[tuple[float, PPRMemoryHit]] = []
    for hit in ppr_result.memory_hits:
        if hit.memory_id in primary_set:
            continue
        text = clean_text(candidate_memory_texts.get(hit.memory_id, ""), 600).casefold()
        entity_bag = " ".join(e.casefold() for e in hit.matched_entities)
        combined = f"{text} {entity_bag}".strip()
        if not combined:
            continue
        filled_missing = sum(1 for lbl in missing if lbl.casefold() in combined)
        if filled_missing <= 0:
            continue
        query_relevance = max(0.05, hit.score / max_ppr) * max(0.3, hit.reliability)
        gap_fill = filled_missing / float(len(missing))
        # Novelty: penalize heavy lexical overlap with primary Top-K
        cand_tokens = set(combined.split())
        overlap = (len(cand_tokens & primary_tokens) / float(len(cand_tokens))) if cand_tokens else 0.0
        novelty = max(0.2, 1.0 - 0.7 * overlap)
        final_priority = query_relevance * novelty * (0.5 + 0.5 * gap_fill)
        scored.append((final_priority, hit))

    scored.sort(key=lambda item: (-item[0], item[1].memory_id))
    chosen_hits = [hit for _prio, hit in scored[: max(1, int(max_graph_slots))]]
    return PosteriorFillResult(
        selected_memory_ids=[h.memory_id for h in chosen_hits],
        selected_hits=chosen_hits,
        primary_coverage_ratio=round(coverage_ratio, 4),
        covered_seed_labels=covered,
        missing_seed_labels=missing,
        skipped_reason="" if chosen_hits else "no_gap_filling_candidate",
    )
