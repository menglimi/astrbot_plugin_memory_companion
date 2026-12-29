"""Unsupervised soft spherical K-Means topic clustering + Topic-Gated PPR.

Pure-NumPy zero-LLM topic subspace clustering:
  1. Centers vectors in a mean-removed residual subspace and fits ``K`` unit-norm
     spherical centroids via deterministic cosine K-Means++ initialization + EM;
  2. Supports ``O(ΔN)`` online incremental projection for new memories without
     refitting the entire corpus;
  3. Precomputes topic-conditioned node importance ``NodeImp(u | t)`` over a
     strictly scope-filtered subgraph and gates Personalized PageRank (PPR)
     expansion to the query's Top-2 active topics so multi-topic chats stay
     laser-focused.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence

try:
    import numpy as np
except Exception:  # pragma: no cover - optional fallback
    np = None  # type: ignore[assignment]


@dataclass(frozen=True)
class TopicActivation:
    """Active topic ids and soft probabilities for a query vector."""

    topic_ids: tuple[int, ...]
    weights: tuple[float, ...]
    peak_similarity: float
    gated_out: bool = False


class SphericalTopicClusterer:
    """Mean-centered soft spherical K-Means with O(ΔN) incremental projection."""

    def __init__(
        self,
        *,
        n_topics: int = 8,
        temperature: float = 0.18,
        top_m_soft: int = 2,
        max_iter: int = 20,
    ) -> None:
        self.n_topics = max(1, int(n_topics or 8))
        self.temperature = max(0.02, float(temperature or 0.18))
        self.top_m_soft = max(1, int(top_m_soft or 2))
        self.max_iter = max(2, int(max_iter or 20))
        self._dim: int = 0
        self._mean: Any = None  # float32[D]
        self._centroids: Any = None  # float32[K, D] unit-normalized
        self._item_topics: dict[str, list[tuple[int, float]]] = {}

    @property
    def fitted(self) -> bool:
        return self._centroids is not None and len(self._centroids) > 0

    @property
    def num_topics(self) -> int:
        if self._centroids is None:
            return 0
        return int(self._centroids.shape[0])

    def _to_residual_unit(self, vectors: Any) -> Any:
        arr = np.asarray(vectors, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        centered = arr - self._mean
        norms = np.linalg.norm(centered, axis=1, keepdims=True)
        # Fallback to raw unit vector if centered vector degenerates near zero.
        raw_norms = np.linalg.norm(arr, axis=1, keepdims=True)
        use_centered = norms > 1e-8
        out = np.where(
            use_centered,
            centered / np.where(use_centered, norms, 1.0),
            arr / np.where(raw_norms > 1e-8, raw_norms, 1.0),
        )
        return out.astype(np.float32)

    def _soft_memberships(self, unit_vecs: Any) -> list[list[tuple[int, float]]]:
        sims = unit_vecs @ self._centroids.T  # [N, K]
        k_actual = sims.shape[1]
        m = min(self.top_m_soft, k_actual)
        out: list[list[tuple[int, float]]] = []
        inv_t = 1.0 / self.temperature
        for row in sims:
            if m < k_actual:
                top_idx = np.argpartition(row, -m)[-m:]
                top_idx = top_idx[np.argsort(row[top_idx])[::-1]]
            else:
                top_idx = np.argsort(row)[::-1]
            logits = (row[top_idx] - float(row[top_idx[0]])) * inv_t
            exps = np.exp(np.clip(logits, -40.0, 0.0))
            denom = float(exps.sum()) or 1.0
            out.append([(int(idx), float(w / denom)) for idx, w in zip(top_idx, exps)])
        return out

    def fit(self, item_ids: Sequence[str], matrix: Any) -> "SphericalTopicClusterer":
        if np is None:
            raise RuntimeError("numpy is required for SphericalTopicClusterer")
        arr = np.asarray(matrix, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] != len(item_ids):
            raise ValueError("matrix must have shape (len(item_ids), dim)")
        n, d = arr.shape
        self._dim = int(d)
        self._item_topics = {}
        if n == 0 or d == 0:
            self._mean = np.zeros((d,), dtype=np.float32)
            self._centroids = np.zeros((0, d), dtype=np.float32)
            return self

        self._mean = arr.mean(axis=0).astype(np.float32)
        unit = self._to_residual_unit(arr)

        k = min(self.n_topics, max(1, n))
        # Deterministic farthest-first spherical initialization (reproducible, zero RNG flake).
        chosen = [0]
        if k > 1:
            max_sim = np.full((n,), -2.0, dtype=np.float32)
            for _ in range(1, k):
                last_vec = unit[chosen[-1]]
                sims = unit @ last_vec
                # Higher similarity = closer; pick point with smallest max-similarity to chosen set.
                max_sim = sims if len(chosen) == 1 else np.maximum(max_sim, sims)
                # Mask already chosen indices
                masked = max_sim.copy()
                for c in chosen:
                    masked[c] = 2.0
                next_idx = int(np.argmin(masked))
                chosen.append(next_idx)
        centroids = unit[chosen].copy()

        for _ in range(self.max_iter):
            sims = unit @ centroids.T  # [N, K]
            assign = np.argmax(sims, axis=1)
            new_centroids = centroids.copy()
            max_shift = 0.0
            for t in range(k):
                members = unit[assign == t]
                if members.shape[0] == 0:
                    continue
                summed = members.sum(axis=0)
                norm = float(np.linalg.norm(summed))
                if norm > 1e-8:
                    cand = (summed / norm).astype(np.float32)
                    shift = float(1.0 - np.dot(cand, centroids[t]))
                    if shift > max_shift:
                        max_shift = shift
                    new_centroids[t] = cand
            centroids = new_centroids
            if max_shift < 1e-4:
                break

        self._centroids = centroids
        memberships = self._soft_memberships(unit)
        for mid, memb in zip(item_ids, memberships):
            self._item_topics[str(mid)] = memb
        return self

    def project_incremental(self, item_id: str, vector: Any) -> list[tuple[int, float]]:
        """O(1) incremental soft topic projection for one newly arrived memory."""
        if np is None or not self.fitted:
            return []
        vec = np.asarray(vector, dtype=np.float32).reshape(1, -1)
        if vec.shape[1] != self._dim:
            return []
        unit = self._to_residual_unit(vec)
        memb = self._soft_memberships(unit)[0]
        self._item_topics[str(item_id)] = memb
        return memb

    def item_topics(self, item_id: str) -> list[tuple[int, float]]:
        return list(self._item_topics.get(str(item_id), ()))

    def activate_topics(
        self,
        query_vector: Any,
        *,
        top_topics: int = 2,
        min_similarity: float = 0.05,
    ) -> TopicActivation:
        """Select Top-2 active topics for ``query_vector`` with similarity gating."""
        if np is None or not self.fitted:
            return TopicActivation((), (), 0.0, gated_out=True)
        q = np.asarray(query_vector, dtype=np.float32).reshape(1, -1)
        if q.shape[1] != self._dim or float(np.linalg.norm(q)) <= 1e-12:
            return TopicActivation((), (), 0.0, gated_out=True)
        q_unit = self._to_residual_unit(q)[0]
        sims = self._centroids @ q_unit
        peak = float(np.max(sims)) if sims.size else 0.0
        if peak < float(min_similarity):
            return TopicActivation((), (), peak, gated_out=True)

        k = min(max(1, int(top_topics or 2)), int(sims.shape[0]))
        top_idx = np.argsort(sims)[::-1][:k]
        logits = (sims[top_idx] - peak) / self.temperature
        exps = np.exp(np.clip(logits, -40.0, 0.0))
        denom = float(exps.sum()) or 1.0
        tids = tuple(int(i) for i in top_idx)
        weights = tuple(float(w / denom) for w in exps)
        return TopicActivation(tids, weights, peak, gated_out=False)


class TopicGatedPPR:
    """Topic-conditioned Personalized PageRank over a scope-authorized memory/KG subgraph."""

    def __init__(
        self,
        clusterer: SphericalTopicClusterer,
        *,
        damping: float = 0.85,
        iterations: int = 12,
    ) -> None:
        self.clusterer = clusterer
        self.damping = min(0.95, max(0.5, float(damping or 0.85)))
        self.iterations = max(3, min(30, int(iterations or 12)))
        self._adj: dict[str, list[tuple[str, float]]] = defaultdict(list)
        self._node_topic_importance: dict[int, dict[str, float]] = {}
        self._node_memory_ids: dict[str, set[str]] = defaultdict(set)

    def build_graph(
        self,
        edges: Sequence[Mapping[str, Any]],
        *,
        memory_to_nodes: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        """Build undirected weighted adjacency and precompute ``NodeImp(u | t)``."""
        self._adj = defaultdict(list)
        self._node_memory_ids = defaultdict(set)
        all_nodes: set[str] = set()

        for edge in edges or ():
            src = str(edge.get("source_node_id") or edge.get("source") or "").strip()
            dst = str(edge.get("target_node_id") or edge.get("target") or "").strip()
            if not src or not dst or src == dst:
                continue
            w = max(0.05, float(edge.get("confidence", edge.get("weight", 0.5)) or 0.5))
            self._adj[src].append((dst, w))
            self._adj[dst].append((src, w))
            all_nodes.add(src)
            all_nodes.add(dst)
            mid = str(edge.get("source_memory_id") or "").strip()
            if mid:
                self._node_memory_ids[src].add(mid)
                self._node_memory_ids[dst].add(mid)

        if memory_to_nodes:
            for mid, nodes in memory_to_nodes.items():
                for nid in nodes:
                    s = str(nid).strip()
                    if s:
                        all_nodes.add(s)
                        self._node_memory_ids[s].add(str(mid))

        # Precompute per-topic node importance NodeImp(u | t) normalized by global degree
        # so global hubs do not dominate every topic.
        topic_raw: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for nid, mids in self._node_memory_ids.items():
            deg_penalty = 1.0 / math.sqrt(max(1, len(self._adj.get(nid, ())) + 1))
            for mid in mids:
                for tid, prob in self.clusterer.item_topics(mid):
                    topic_raw[tid][nid] += prob * deg_penalty

        self._node_topic_importance = {}
        for tid, scores in topic_raw.items():
            total = sum(scores.values()) or 1.0
            self._node_topic_importance[tid] = {nid: val / total for nid, val in scores.items()}

    def run_gated_ppr(
        self,
        query_vector: Any,
        seed_nodes: Mapping[str, float],
        *,
        top_topics: int = 2,
        min_topic_similarity: float = 0.05,
        top_k: int = 12,
    ) -> tuple[list[tuple[str, float]], TopicActivation]:
        """Run PPR gated to the query's Top-2 active topics, returning ``[(memory_id, score)]``."""
        activation = self.clusterer.activate_topics(
            query_vector,
            top_topics=top_topics,
            min_similarity=min_topic_similarity,
        )
        if activation.gated_out or not self._adj:
            return [], activation

        # Compute topic gate weight per graph node: weighted blend across active Top-2 topics.
        node_gate: dict[str, float] = {}
        for tid, tw in zip(activation.topic_ids, activation.weights):
            for nid, imp in self._node_topic_importance.get(tid, {}).items():
                node_gate[nid] = node_gate.get(nid, 0.0) + tw * imp

        # Filter / weight personalization seeds by active topic relevance.
        seeds: dict[str, float] = {}
        for nid, sw in (seed_nodes or {}).items():
            if nid not in self._adj:
                continue
            gate = node_gate.get(nid, 0.0)
            # Keep strong explicit seeds damped if outside active topics, full strength inside.
            eff = float(sw) * (1.0 if gate > 0.0 else 0.15)
            if eff > 0.0:
                seeds[nid] = eff
        if not seeds and node_gate:
            # Pure topic-seeded fallback when no explicit lexical seed nodes matched.
            top_topic_nodes = sorted(node_gate.items(), key=lambda kv: kv[1], reverse=True)[:8]
            seeds = {nid: val for nid, val in top_topic_nodes if nid in self._adj}
        if not seeds:
            return [], activation

        seed_sum = sum(seeds.values()) or 1.0
        pers = {nid: val / seed_sum for nid, val in seeds.items()}
        rank = dict(pers)

        for _ in range(self.iterations):
            nxt: dict[str, float] = {nid: (1.0 - self.damping) * p for nid, p in pers.items()}
            for u, ru in rank.items():
                neighbors = self._adj.get(u)
                if not neighbors or ru <= 1e-9:
                    continue
                # Topic-gated transition weights: strongly favor staying within active topics.
                weighted_nbrs = []
                w_sum = 0.0
                for v, w in neighbors:
                    v_gate = node_gate.get(v, 0.0)
                    eff_w = w * (1.0 + 4.0 * v_gate) if v_gate > 0.0 else w * 0.08
                    weighted_nbrs.append((v, eff_w))
                    w_sum += eff_w
                if w_sum <= 1e-12:
                    continue
                spread = self.damping * ru / w_sum
                for v, eff_w in weighted_nbrs:
                    nxt[v] = nxt.get(v, 0.0) + spread * eff_w
            rank = nxt

        # Project ranked graph nodes back to memory IDs strictly gated by topic overlap.
        mem_scores: dict[str, float] = defaultdict(float)
        active_set = set(activation.topic_ids)
        for nid, nscore in rank.items():
            if nscore <= 1e-7:
                continue
            for mid in self._node_memory_ids.get(nid, ()):
                m_topics = self.clusterer.item_topics(mid)
                if m_topics:
                    overlap = sum(p for tid, p in m_topics if tid in active_set)
                    if overlap <= 0.0:
                        continue
                    mem_scores[mid] += nscore * (0.35 + 0.65 * overlap)
                else:
                    mem_scores[mid] += nscore * 0.5

        ranked_memories = sorted(mem_scores.items(), key=lambda kv: kv[1], reverse=True)
        return ranked_memories[: max(1, int(top_k or 12))], activation
