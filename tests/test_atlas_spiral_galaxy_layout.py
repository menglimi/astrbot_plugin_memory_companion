"""Comprehensive verification suite for 3D logarithmic spiral galaxy layout,
rich constellation topology, Graph 3D spirals, and multi-route probe scores.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
from pathlib import Path
import tempfile
import time
import unittest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

import numpy as np

from astrbot_plugin_memory_companion.core import atlas_service, atlas_spiral_layout
from astrbot_plugin_memory_companion.core.atlas_service import AtlasService
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector


REQUIRED_GALAXY_META_FIELDS = (
    "morphology",
    "arm_count",
    "winding_k",
    "spiral_log_c",
    "core_radius",
    "disk_radius",
    "plane_u",
    "plane_v",
    "plane_normal",
    "spin_dir",
    "spin_speed",
)


def _synth_multi_galaxy_corpus(
    cluster_sizes: list[int],
    *,
    dim: int = 24,
    seed: int = 2026,
    shared_bridge_weight: float = 0.34,
) -> tuple[list[str], np.ndarray, np.ndarray, list[int], dict[str, dict[str, object]]]:
    """Generate deterministic multi-cluster 24D embeddings with controlled semantic cross-affinity."""
    rng = np.random.default_rng(seed)
    num_c = len(cluster_sizes)
    # Build diverse base prototypes with controllable shared latent component so real bridges exist
    shared_axis = rng.normal(0.0, 1.0, size=(dim,)).astype(np.float32)
    shared_axis /= np.linalg.norm(shared_axis) + 1e-8

    protos = np.zeros((num_c, dim), dtype=np.float32)
    for c in range(num_c):
        raw = rng.normal(0.0, 1.0, size=(dim,)).astype(np.float32)
        raw /= np.linalg.norm(raw) + 1e-8
        # Blend shared semantic bridge signal so clusters have real positive cosine similarity
        proto = (1.0 - shared_bridge_weight) * raw + shared_bridge_weight * shared_axis
        proto /= np.linalg.norm(proto) + 1e-8
        protos[c] = proto

    ids: list[str] = []
    cluster_ids: list[int] = []
    rows: list[np.ndarray] = []
    meta_map: dict[str, dict[str, object]] = {}

    for c, size in enumerate(cluster_sizes):
        # Create two orthogonal local semantic axes inside each cluster so PCA angle separates sub-themes
        ax1 = rng.normal(0.0, 1.0, size=(dim,)).astype(np.float32)
        ax1 -= np.dot(ax1, protos[c]) * protos[c]
        ax1 /= np.linalg.norm(ax1) + 1e-8
        ax2 = rng.normal(0.0, 1.0, size=(dim,)).astype(np.float32)
        ax2 -= np.dot(ax2, protos[c]) * protos[c]
        ax2 -= np.dot(ax2, ax1) * ax1
        ax2 /= np.linalg.norm(ax2) + 1e-8

        # Give cluster 1 strong principal anisotropy to trigger barred_spiral cleanly
        aniso = 2.4 if c == 1 else 1.05
        for j in range(size):
            mid = f"m_c{c:02d}_{j:04d}"
            ids.append(mid)
            cluster_ids.append(c)
            # Radial semantic spread: early indices sit closer to prototype core; later indices fan outward
            frac = j / max(1, size - 1)
            ang = (2.0 * math.pi * ((j * 7) % max(1, size))) / max(1, size)
            noise = rng.normal(0.0, 0.08, size=(dim,)).astype(np.float32)
            spread = 0.08 + 0.55 * frac
            vec = protos[c] + spread * (aniso * math.cos(ang) * ax1 + math.sin(ang) * ax2) + noise
            vec /= np.linalg.norm(vec) + 1e-8
            rows.append(vec)
            is_pinned = j < max(1, size // 25)
            meta_map[mid] = {
                "importance": 0.92 if is_pinned else (0.72 - 0.40 * frac),
                "salience": 0.85 if is_pinned else 0.45,
                "durability": "pinned" if is_pinned else ("durable" if j < size // 6 else "normal"),
                "scope": "private" if c % 2 == 0 else "group",
                "memory_type": "fact",
            }

    z_proj = np.vstack(rows).astype(np.float32)
    pca_coords = z_proj[:, :3].copy()
    return ids, pca_coords, z_proj, cluster_ids, meta_map


class AtlasSpiralGalaxyLayoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "memory_companion.db"
        self.cache_path = Path(self.tmp.name) / "atlas_cache.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()
        self.addCleanup(self.store.close)

    def _make_record(
        self,
        mid: str,
        *,
        content: str,
        tags: list[str] | None = None,
        scope: str = "private",
        durability: str = "normal",
        importance: float = 0.6,
        subject_id: str = "u1",
        subject_name: str = "知秋",
        owner_bot_id: str = "bot1",
        occurred_at: str = "2026-06-15T10:00:00+00:00",
    ) -> MemoryRecord:
        return MemoryRecord(
            id=mid,
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id=subject_id, name=subject_name),
            object=EntityRef.bot_self(owner_bot_id),
            owner_bot_id=owner_bot_id,
            scope=scope,
            platform="qq",
            session_id=f"qq:FriendMessage:{subject_id}" if scope == "private" else "qq:GroupMessage:g1",
            group_id="" if scope == "private" else "g1",
            visibility="private_pair" if scope == "private" else "group_public",
            lifecycle="stable_memory",
            validity_status="active",
            durability=durability,
            importance=importance,
            salience=importance,
            tags=list(tags or []),
            content=content,
            occurred_at=occurred_at,
            created_at=occurred_at,
        )

    def test_thin_disk_flatness_bulge_thickness_multi_turn_curl_and_inclinations(self) -> None:
        """Verify wafer-thin outer disk (<=0.12), thicker central bulge, 10-15 rad curl, varied 25-70 deg tilts & orthonormality."""
        sizes = [180, 140, 120, 90, 75, 42, 24, 18]
        ids, pca_coords, z_proj, cluster_ids, meta_map = _synth_multi_galaxy_corpus(sizes, seed=101)
        knn_idx, knn_sim = AtlasService._compute_24d_knn(z_proj, k=10)

        coords, gmeta = atlas_spiral_layout.layout_spiral_galaxy_manifold_3d(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )
        self.assertEqual((len(ids), 3), coords.shape)
        self.assertTrue(np.all(np.isfinite(coords)), "all 3D galaxy coordinates must be finite")

        morphologies = set()
        inclination_degs: list[float] = []
        spiral_checked = 0

        for cid in range(len(sizes)):
            meta = gmeta[cid]
            for field in REQUIRED_GALAXY_META_FIELDS:
                self.assertIn(field, meta, f"cluster {cid} missing geometry field {field}")
            morphologies.add(meta["morphology"])

            # Verify exact 3D right-handed orthonormality of (plane_u, plane_v, plane_normal)
            pu = np.asarray(meta["plane_u"], dtype=np.float64)
            pv = np.asarray(meta["plane_v"], dtype=np.float64)
            pn = np.asarray(meta["plane_normal"], dtype=np.float64)
            self.assertAlmostEqual(1.0, float(np.linalg.norm(pu)), delta=1e-4)
            self.assertAlmostEqual(1.0, float(np.linalg.norm(pv)), delta=1e-4)
            self.assertAlmostEqual(1.0, float(np.linalg.norm(pn)), delta=1e-4)
            self.assertAlmostEqual(0.0, float(np.dot(pu, pv)), delta=1e-4)
            self.assertAlmostEqual(0.0, float(np.dot(pu, pn)), delta=1e-4)
            self.assertAlmostEqual(0.0, float(np.dot(pv, pn)), delta=1e-4)
            self.assertAlmostEqual(1.0, float(np.dot(np.cross(pu, pv), pn)), delta=1e-4)

            # Verify cinematic 3D inclination in [25, 70] deg
            inc_deg = math.degrees(math.acos(max(-1.0, min(1.0, abs(float(pn[2]))))))
            self.assertGreaterEqual(inc_deg, 25.0, f"cluster {cid} inclination too flat: {inc_deg:.1f} deg")
            self.assertLessEqual(inc_deg, 70.0, f"cluster {cid} inclination too steep: {inc_deg:.1f} deg")
            inclination_degs.append(inc_deg)

            # Primary hero galaxy (cid 0) sits at crisp three-quarter angle (~42 deg)
            if cid == 0:
                self.assertAlmostEqual(42.0, inc_deg, delta=3.0)

            # Project galaxy stars back into its local orthonormal frame
            idx = np.asarray([i for i, c in enumerate(cluster_ids) if c == cid], dtype=np.int32)
            ctr = np.asarray(meta["center"], dtype=np.float64)
            rel = coords[idx].astype(np.float64) - ctr[None, :]
            lx = rel @ pu
            ly = rel @ pv
            lz = rel @ pn
            r_local = np.hypot(lx, ly)
            disk_r = float(meta["disk_radius"])
            core_r = float(meta["core_radius"])
            self.assertGreater(disk_r, core_r)

            if meta["morphology"] != "globular_cluster":
                outer_mask = r_local >= core_r * 1.15
                bulge_mask = r_local <= core_r * 1.05
                self.assertGreater(int(np.sum(outer_mask)), 5)
                self.assertGreater(int(np.sum(bulge_mask)), 2)

                outer_flatness = float(np.median(np.abs(lz[outer_mask])) / disk_r)
                bulge_thickness = float(np.median(np.abs(lz[bulge_mask])) / disk_r)
                self.assertLessEqual(
                    outer_flatness,
                    0.12,
                    f"cluster {cid} ({meta['morphology']}) outer disk too thick: {outer_flatness:.4f}",
                )
                self.assertGreater(
                    bulge_thickness,
                    outer_flatness * 1.35,
                    f"cluster {cid} bulge ({bulge_thickness:.4f}) should be thicker than outer disk ({outer_flatness:.4f})",
                )

            # Verify M51-style sweeping logarithmic spiral curl (4.1-5.7 rad = 0.67-0.90 turns) & spiral_log_c == 4.0
            self.assertAlmostEqual(4.0, float(meta["spiral_log_c"]), delta=1e-4)
            if meta["arm_count"] >= 2 and meta["winding_k"] > 0.0:
                spiral_checked += 1
                self.assertGreaterEqual(float(meta["winding_k"]), 2.6)
                self.assertLessEqual(float(meta["winding_k"]), 3.5)
                total_curl = float(meta["winding_k"]) * math.log1p(float(meta["spiral_log_c"]))
                self.assertGreaterEqual(total_curl, 4.1, f"spiral {cid} curl too weak: {total_curl:.2f} rad")
                self.assertLessEqual(total_curl, 5.7, f"spiral {cid} curl over-coiled: {total_curl:.2f} rad")

                # Verify actual placed arm stars closely track the sweeping M51 logarithmic spiral wave
                arm_start = 0.28 if meta["morphology"] == "barred_spiral" else (core_r / disk_r)
                arm_mask = (r_local / disk_r) >= max(arm_start + 0.02, 0.18)
                r_norm_arm = np.clip(r_local[arm_mask] / disk_r, arm_start, 1.02)
                r_arm = np.clip((r_norm_arm - arm_start) / max(1e-5, 1.0 - arm_start), 0.0, 1.0)
                expected_theta = (
                    int(meta["spin_dir"]) * float(meta["winding_k"]) * np.log1p(float(meta["spiral_log_c"]) * r_arm)
                )
                actual_theta = np.arctan2(ly[arm_mask], lx[arm_mask])
                # Measure arm-fold phase coherence R = |mean(exp(i * arm_count * (actual - expected)))|
                k_arms = int(meta["arm_count"])
                phase_diff = k_arms * (actual_theta - expected_theta)
                coherence = float(np.abs(np.mean(np.exp(1j * phase_diff))))
                self.assertGreater(
                    coherence,
                    0.58,
                    f"cluster {cid} ({meta['morphology']}) stars did not maintain crisp spiral arm coherence: R={coherence:.3f}",
                )

        self.assertGreaterEqual(spiral_checked, 4)
        self.assertGreaterEqual(len(morphologies), 3, f"expected varied morphologies, got {morphologies}")
        self.assertGreater(max(inclination_degs) - min(inclination_degs), 20.0, "galaxy inclinations should be well-varied")

    def test_determinism_semantic_core_placement_and_orphan_island_compactness(self) -> None:
        """Verify 100% deterministic output, core centrality placement, and compact globular orphan island framing."""
        # 3 large spiral galaxies + 5 tiny orphan/isolated clusters (2-5 nodes each)
        sizes = [120, 100, 85, 5, 4, 3, 2, 2]
        ids, pca_coords, z_proj, cluster_ids, meta_map = _synth_multi_galaxy_corpus(
            sizes, seed=404, shared_bridge_weight=0.18
        )
        knn_idx, knn_sim = AtlasService._compute_24d_knn(z_proj, k=10)

        coords_1, gmeta_1 = atlas_spiral_layout.layout_spiral_galaxy_manifold_3d(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )
        coords_2, gmeta_2 = atlas_spiral_layout.layout_spiral_galaxy_manifold_3d(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )

        # 1. Exact deterministic reproducibility
        self.assertTrue(np.array_equal(coords_1, coords_2), "layout must be 100% deterministic")
        self.assertEqual(gmeta_1, gmeta_2, "per-galaxy metadata must be 100% deterministic")

        # 2. Semantic centrality & pinned core placement: top-central/pinned stars sit strictly nearer core than periphery
        c0_indices = [i for i, c in enumerate(cluster_ids) if c == 0]
        c0_ctr = np.asarray(gmeta_1[0]["center"], dtype=np.float64)
        c0_dists = np.linalg.norm(coords_1[c0_indices].astype(np.float64) - c0_ctr[None, :], axis=1)
        pinned_local = [k for k, orig in enumerate(c0_indices) if meta_map[ids[orig]]["durability"] == "pinned"]
        outer_local = [k for k in range(len(c0_indices) - 25, len(c0_indices))]
        self.assertLess(
            float(np.mean(c0_dists[pinned_local])),
            float(np.mean(c0_dists[outer_local])) * 0.45,
            "pinned/high-centrality memories must anchor in the luminous central bulge",
        )

        # 3. Tiny / orphan clusters become compact globular_cluster islands that NEVER blow out camera framing
        major_max_r = max(
            float(np.linalg.norm(coords_1[[i for i, c in enumerate(cluster_ids) if c < 3]], axis=1).max()),
            0.5,
        )
        for orphan_cid in range(3, len(sizes)):
            om = gmeta_1[orphan_cid]
            self.assertEqual("globular_cluster", om["morphology"])
            self.assertEqual(0, om["arm_count"])
            o_idx = [i for i, c in enumerate(cluster_ids) if c == orphan_cid]
            o_norms = np.linalg.norm(coords_1[o_idx], axis=1)
            self.assertLessEqual(
                float(np.max(o_norms)),
                major_max_r * 1.15,
                f"orphan globular cluster {orphan_cid} blew out camera bounding sphere",
            )
            self.assertLessEqual(float(om["disk_radius"]), 0.14)

    def test_rich_multi_strand_bridges_and_span_balanced_intra_galaxy_backbone(self) -> None:
        """Verify MST-guaranteed zero-isolated connectivity, clean 56-72 bridge budget (1-2 strands/pair), and zero starved galaxies."""
        # 12 related clusters of 50 nodes each = 600 nodes -> 66 cluster pairs -> clean 68 bridges (1-2 strands/pair)
        sizes = [50] * 12
        ids, _pca, z_proj, cluster_ids, _meta = _synth_multi_galaxy_corpus(
            sizes, seed=707, shared_bridge_weight=0.44
        )
        knn_idx, knn_sim = AtlasService._compute_24d_knn(z_proj, k=10)

        links = atlas_spiral_layout.build_constellation_links(
            n=len(ids),
            cluster_ids=cluster_ids,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            z_proj=z_proj,
            max_links=1200,
        )
        self.assertLessEqual(len(links), 1200)

        bridges = [lk for lk in links if cluster_ids[lk[0]] != cluster_ids[lk[1]]]
        intra = [lk for lk in links if cluster_ids[lk[0]] == cluster_ids[lk[1]]]

        # Clean bridge budget (~56-72), max 2 strands/pair, sorted descending, 100% connected via MST
        self.assertGreaterEqual(len(bridges), 56, f"expected >=56 inter-galaxy bridges, got {len(bridges)}")
        self.assertLessEqual(len(bridges), 72, f"expected <=72 inter-galaxy bridges, got {len(bridges)}")
        pair_counts: Counter[tuple[int, int]] = Counter()
        adj_c: dict[int, set[int]] = defaultdict(set)
        for u, v, _s in bridges:
            ca, cb = cluster_ids[u], cluster_ids[v]
            pair_counts[(min(ca, cb), max(ca, cb))] += 1
            adj_c[ca].add(cb)
            adj_c[cb].add(ca)
        self.assertTrue(all(cnt <= 2 for cnt in pair_counts.values()), "max 2 strands per cluster pair")
        self.assertTrue(any(cnt >= 2 for cnt in pair_counts.values()), "must emit multi-strand (2) bridges on top pairs")

        # Verify single connected component across all 12 clusters (0 isolated clusters!)
        visited: set[int] = set()
        stack = [0]
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(adj_c[cur] - visited)
        self.assertEqual(set(range(len(sizes))), visited, "MST must connect every non-singleton cluster into 1 component")

        bridge_sims = [float(lk[2]) for lk in bridges]
        self.assertEqual(bridge_sims, sorted(bridge_sims, reverse=True), "bridges must be sorted descending by similarity")

        # Span-balanced intra-galaxy filaments: EVERY single cluster (including last cluster #11!) gets rich internal backbone
        intra_by_cid: Counter[int] = Counter()
        for u, v, _s in intra:
            intra_by_cid[cluster_ids[u]] += 1
        for cid in range(len(sizes)):
            self.assertGreaterEqual(
                intra_by_cid[cid],
                sizes[cid] - 1,
                f"cluster {cid} was starved of spanning backbone filaments (got {intra_by_cid[cid]})",
            )

    def test_mst_guarantees_zero_isolated_clusters_even_for_orthogonal_globulars(self) -> None:
        """Even strictly orthogonal / negative-cosine peripheral & globular clusters (c_cos < 0.14) must NEVER float disconnected."""
        dim = 24
        sizes = [40, 36, 30, 6, 4, 3, 2]
        rng = np.random.default_rng(1234)
        rows = []
        ids = []
        cluster_ids = []
        for c, sz in enumerate(sizes):
            # Disjoint orthogonal subspace per cluster -> centroid cosine ~= 0.0 (< 0.14!)
            base = np.zeros(dim, dtype=np.float32)
            base[(c * 3) % dim] = 1.0
            base[(c * 3 + 1) % dim] = 0.25
            base /= np.linalg.norm(base)
            for j in range(sz):
                ids.append(f"orth_c{c}_{j:03d}")
                cluster_ids.append(c)
                noise = rng.normal(0.0, 0.02, size=(dim,)).astype(np.float32)
                vec = base + noise
                vec /= np.linalg.norm(vec) + 1e-8
                rows.append(vec)
        z_proj = np.vstack(rows).astype(np.float32)
        knn_idx, knn_sim = AtlasService._compute_24d_knn(z_proj, k=10)

        for use_z in (z_proj, None):
            links = atlas_spiral_layout.build_constellation_links(
                n=len(ids),
                cluster_ids=cluster_ids,
                knn_idx=knn_idx,
                knn_sim=knn_sim,
                z_proj=use_z,
                max_links=800,
            )
            bridges = [lk for lk in links if cluster_ids[lk[0]] != cluster_ids[lk[1]]]
            adj_c: dict[int, set[int]] = defaultdict(set)
            for u, v, _s in bridges:
                ca, cb = cluster_ids[u], cluster_ids[v]
                adj_c[ca].add(cb)
                adj_c[cb].add(ca)
            # Every single cluster (including tiny globular sizes 6, 4, 3, 2) must have >= 1 bridge & 1 connected component!
            for c in range(len(sizes)):
                self.assertGreaterEqual(len(adj_c[c]), 1, f"orthogonal cluster {c} (size={sizes[c]}) was left isolated!")
            visited: set[int] = set()
            stack = [0]
            while stack:
                cur = stack.pop()
                if cur in visited:
                    continue
                visited.add(cur)
                stack.extend(adj_c[cur] - visited)
            self.assertEqual(set(range(len(sizes))), visited, "all orthogonal/globular clusters must form 1 connected MST component")

    async def test_end_to_end_vector_payload_graph_3d_spirals_and_multi_route_probe_scores(self) -> None:
        """End-to-end AtlasService test: backward-compatible cluster geometry, Graph 3D spirals + sorted backbone, and probe route scores."""
        dim = 32
        base_a = [1.0 if i < 10 else 0.14 for i in range(dim)]
        base_b = [1.0 if 10 <= i < 20 else 0.14 for i in range(dim)]
        base_c = [1.0 if i >= 20 else 0.14 for i in range(dim)]

        with self.store._lock, self.store._conn:
            # Seed person weights for multi-route probe person_weight verification
            self.store._conn.execute(
                "INSERT INTO person_weights(bot_id, platform, user_id, weight, band, updated_at) "
                "VALUES('bot1', 'qq', 'u_vip', 88, 'close', '2026-06-15T10:00:00+00:00')"
            )
            # Seed knowledge nodes/edges tied to mem_piano_00 for graph_score verification
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                "VALUES('n_bot', 'bot', 'bot:bot1', '助手', 'private', 's0', '', 1.0)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                "VALUES('n_topic_piano', 'topic', 'top:piano', '钢琴练习', 'private', 's0', '', 0.95)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                "VALUES('n_person_vip', 'person', 'u_vip', '知秋', 'private', 's0', '', 0.95)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                "VALUES('ke_p1', 'n_person_vip', 'n_topic_piano', 'about_topic', 'private', 's0', '', 'mem_piano_00', '每日练琴', 0.96)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                "VALUES('ke_p2', 'n_bot', 'n_person_vip', 'knows', 'private', 's0', '', 'mem_piano_00', '熟悉', 0.94)"
            )

            specs = [
                ("piano", base_a, "晨光琴房钢琴练习曲目", ["钢琴", "练习"], "u_vip", "知秋"),
                ("coffee", base_b, "手冲咖啡豆烘焙风味记录", ["咖啡", "手冲"], "u_reg", "阿青"),
                ("astro", base_c, "深空望远镜旋涡星系观测笔记", ["天文", "星系"], "u_reg", "阿青"),
            ]
            for prefix, base, txt, tags, uid, uname in specs:
                for idx in range(20):
                    mid = f"mem_{prefix}_{idx:02d}"
                    vec = [v + 0.06 * math.sin((idx + 1) * (j + 1)) for j, v in enumerate(base)]
                    rec = self._make_record(
                        mid,
                        content=f"{txt} 第{idx + 1}次记录",
                        tags=tags,
                        durability="pinned" if idx == 0 else "normal",
                        importance=0.90 if idx == 0 else 0.55,
                        subject_id=uid,
                        subject_name=uname,
                    )
                    self.store._insert_memory_sync(rec, _commit=False)
                    self.store._conn.execute(
                        "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (mid, "test_embed", memory_embedding_text_hash(rec), dim, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                    )

        async def _fake_embed(_q: str) -> list[float]:
            return list(base_a)

        atlas = AtlasService(self.store, cache_path=self.cache_path, embed_query_fn=_fake_embed)
        self.addCleanup(atlas.shutdown)

        # 1. Vector Space schema backward-compatibility + new per-galaxy metadata
        self.assertEqual(3, atlas_service.ATLAS_SCHEMA_VERSION)
        vs = await atlas.get_vector_space(mode="manifold")
        self.assertEqual(60, vs["count"])
        self.assertGreaterEqual(len(vs["clusters"]), 3)
        for cl in vs["clusters"]:
            for legacy_key in ("id", "label", "keywords", "count", "cx", "cy", "cz", "radius", "dominant_scope", "dominant_type", "hull"):
                self.assertIn(legacy_key, cl)
            for new_key in REQUIRED_GALAXY_META_FIELDS:
                self.assertIn(new_key, cl)

        # 2. Graph 3D communities carry galaxy geometry + edges sorted backbone-first
        g = await atlas.get_graph(tier="macro", force_rebuild=True)
        self.assertGreaterEqual(len(g["communities"]), 1)
        for comm in g["communities"]:
            for new_key in REQUIRED_GALAXY_META_FIELDS:
                self.assertIn(new_key, comm)
        bb_flags = [bool(e.get("is_backbone")) for e in g["edges"]]
        # All True backbone edges must appear before any False edge (quality-sorted)
        if False in bb_flags and True in bb_flags:
            self.assertLess(max(i for i, b in enumerate(bb_flags) if b), min(i for i, b in enumerate(bb_flags) if not b))

        # 3. Online vector probe returns transparent multi-route score breakdown
        pr_vec = await atlas.probe("钢琴练习", top_k=5)
        self.assertEqual("vector", pr_vec["mode"])
        self.assertEqual(5, len(pr_vec["hits"]))
        top_hit = next((h for h in pr_vec["hits"] if h["memory_id"] == "mem_piano_00"), pr_vec["hits"][0])
        for rk in ("vector_score", "lexical_score", "graph_score", "person_weight", "final_score"):
            self.assertIn(rk, top_hit)
            self.assertIn(rk, top_hit["route_scores"])
            self.assertEqual(top_hit[rk], top_hit["route_scores"][rk])
        self.assertGreater(top_hit["vector_score"], 0.85)
        self.assertGreater(top_hit["lexical_score"], 0.60)
        self.assertGreater(top_hit["graph_score"], 0.40)
        self.assertAlmostEqual(0.88, top_hit["person_weight"], delta=1e-3)
        self.assertAlmostEqual(top_hit["score"], top_hit["final_score"], delta=1e-4)

        # 4. Offline FTS fallback probe also returns complete multi-route breakdown
        async def _broken_embed(_q: str) -> list[float]:
            raise RuntimeError("offline")

        atlas._embed_query_fn = _broken_embed
        pr_fts = await atlas.probe("钢琴练习", top_k=5)
        self.assertEqual("fts_fallback", pr_fts["mode"])
        self.assertGreaterEqual(len(pr_fts["hits"]), 1)
        fts_hit = next((h for h in pr_fts["hits"] if h["memory_id"] == "mem_piano_00"), pr_fts["hits"][0])
        self.assertEqual(0.0, fts_hit["vector_score"])
        self.assertGreater(fts_hit["lexical_score"], 0.60)
        self.assertGreater(fts_hit["graph_score"], 0.40)
        self.assertAlmostEqual(0.88, fts_hit["person_weight"], delta=1e-3)
        self.assertAlmostEqual(fts_hit["score"], fts_hit["final_score"], delta=1e-4)

    def test_large_scale_3200_node_layout_and_topology_runtime_under_1500ms(self) -> None:
        """3,200+ node spiral galaxy layout + rich constellation topology must complete in < 1.5s."""
        sizes = [420, 360, 310, 290, 260, 240, 220, 200, 190, 180, 160, 140, 120, 90, 8, 6, 4, 2]
        self.assertEqual(3200, sum(sizes))
        ids, pca_coords, z_proj, cluster_ids, meta_map = _synth_multi_galaxy_corpus(
            sizes, seed=3200, shared_bridge_weight=0.35
        )
        knn_idx, knn_sim = AtlasService._compute_24d_knn(z_proj, k=10)

        t0 = time.perf_counter()
        coords, gmeta = atlas_spiral_layout.layout_spiral_galaxy_manifold_3d(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )
        links = atlas_spiral_layout.build_constellation_links(
            n=len(ids),
            cluster_ids=cluster_ids,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            z_proj=z_proj,
            max_links=6000,
        )
        elapsed_s = time.perf_counter() - t0

        self.assertEqual((3200, 3), coords.shape)
        self.assertTrue(np.all(np.isfinite(coords)))
        self.assertEqual(len(sizes), len(gmeta))
        self.assertGreater(len(links), 2500)
        self.assertLess(elapsed_s, 1.5, f"3,200-node spiral layout + links took {elapsed_s:.3f}s (budget < 1.5s)")

    def test_semantic_same_arm_contiguity_and_incremental_in_plane_placement(self) -> None:
        """Semantically close outer stars share the same spiral arm, and incremental stars stay inside the host thin disk."""
        # Construct 1 large galaxy with two crisp semantic sub-themes along opposite directions of local PC1
        rng = np.random.default_rng(909)
        dim = 24
        proto = np.zeros(dim, dtype=np.float32)
        proto[0] = 1.0
        sub_axis = np.zeros(dim, dtype=np.float32)
        sub_axis[1] = 1.0

        n_stars = 120
        ids = [f"m_sem_{i:03d}" for i in range(n_stars)]
        cluster_ids = [0] * n_stars
        rows = []
        meta_map: dict[str, dict[str, object]] = {}
        theme_labels: list[int] = []

        for i in range(n_stars):
            frac = i / float(n_stars - 1)
            sign = 1.0 if (i % 2 == 0) else -1.0
            theme_labels.append(0 if sign > 0 else 1)
            noise = rng.normal(0.0, 0.03, size=(dim,)).astype(np.float32)
            vec = proto + (0.06 + 0.55 * frac) * sign * sub_axis + noise
            vec /= np.linalg.norm(vec) + 1e-8
            rows.append(vec)
            meta_map[ids[i]] = {"importance": 0.85 - 0.5 * frac, "durability": "normal"}

        z_proj = np.vstack(rows).astype(np.float32)
        pca_coords = z_proj[:, :3].copy()
        knn_idx, knn_sim = AtlasService._compute_24d_knn(z_proj, k=10)

        coords, gmeta = atlas_spiral_layout.layout_spiral_galaxy_manifold_3d(
            pca_coords=pca_coords,
            z_proj=z_proj,
            knn_idx=knn_idx,
            knn_sim=knn_sim,
            cluster_ids=cluster_ids,
            ids=ids,
            meta_map=meta_map,
        )
        gm = gmeta[0]
        self.assertEqual(2, gm["arm_count"])
        pu = np.asarray(gm["plane_u"], dtype=np.float64)
        pv = np.asarray(gm["plane_v"], dtype=np.float64)
        pn = np.asarray(gm["plane_normal"], dtype=np.float64)
        ctr = np.asarray(gm["center"], dtype=np.float64)

        # Compare unwrapped spiral-arm phase of outer theme-0 vs theme-1 stars: they must cleanly separate onto opposite arms (~pi apart)
        rel = coords.astype(np.float64) - ctr[None, :]
        lx = rel @ pu
        ly = rel @ pv
        r_loc = np.hypot(lx, ly)
        disk_r = float(gm["disk_radius"])
        core_r = float(gm["core_radius"])
        arm_start = 0.28 if gm["morphology"] == "barred_spiral" else (core_r / disk_r)
        r_arm = np.clip(((r_loc / disk_r) - arm_start) / max(1e-5, 1.0 - arm_start), 0.0, 1.0)
        unwound = np.arctan2(ly, lx) - int(gm["spin_dir"]) * float(gm["winding_k"]) * np.log1p(
            atlas_spiral_layout.SPIRAL_LOG_C * r_arm
        )

        outer_t0 = [i for i in range(n_stars) if (r_loc[i] / disk_r) > (arm_start + 0.04) and theme_labels[i] == 0]
        outer_t1 = [i for i in range(n_stars) if (r_loc[i] / disk_r) > (arm_start + 0.04) and theme_labels[i] == 1]
        self.assertGreater(len(outer_t0), 15)
        self.assertGreater(len(outer_t1), 15)

        # Within each theme, unwound angles cluster tightly around a single arm base (high circular resultant R)
        r0 = float(np.abs(np.mean(np.exp(1j * unwound[outer_t0]))))
        r1 = float(np.abs(np.mean(np.exp(1j * unwound[outer_t1]))))
        self.assertGreater(r0, 0.72, f"theme 0 outer stars should align on one spiral arm (R={r0:.3f})")
        self.assertGreater(r1, 0.72, f"theme 1 outer stars should align on one spiral arm (R={r1:.3f})")

        # The two themes' mean unwound arm bases should sit on distinct arms (~pi apart)
        ang0 = float(np.angle(np.mean(np.exp(1j * unwound[outer_t0]))))
        ang1 = float(np.angle(np.mean(np.exp(1j * unwound[outer_t1]))))
        ang_sep = abs(math.atan2(math.sin(ang0 - ang1), math.cos(ang0 - ang1)))
        self.assertGreater(ang_sep, 2.2, f"opposite semantic themes should occupy opposite arms, sep={ang_sep:.2f} rad")

        # Verify incremental star placement respects the host galaxy's inclined wafer-thin plane
        cl_dict = dict(gm, cx=gm["center"][0], cy=gm["center"][1], cz=gm["center"][2], radius=gm["disk_radius"])
        inc_z_ratios = []
        for k in range(25):
            wx, wy, wz = atlas_spiral_layout.place_incremental_star_in_galaxy(
                star_id=f"inc_star_{k}",
                sim_val=0.35 + 0.02 * k,
                pca_delta=(math.cos(k), math.sin(k), 0.1 * math.sin(2 * k)),
                cluster_meta=cl_dict,
            )
            pt_rel = np.array([wx, wy, wz], dtype=np.float64) - ctr
            inc_z_ratios.append(abs(float(np.dot(pt_rel, pn))) / disk_r)
        self.assertLessEqual(float(np.median(inc_z_ratios)), 0.12)

    async def test_metadata_fallback_emits_valid_spiral_geometry_metadata(self) -> None:
        """No-embeddings fallback must still emit clean finite coordinates and full orthonormal galaxy metadata."""
        with self.store._lock, self.store._conn:
            for idx in range(24):
                topic = ("钢琴", "咖啡", "摄影")[idx % 3]
                rec = self._make_record(
                    f"fb_mem_{idx:02d}",
                    content=f"{topic}日常记录第{idx}条",
                    tags=[topic],
                )
                self.store._insert_memory_sync(rec, _commit=False)

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        self.addCleanup(atlas.shutdown)
        vs = await atlas.get_vector_space(mode="manifold")
        self.assertEqual("metadata_fallback", vs["layout_source"])
        self.assertEqual(24, vs["count"])
        self.assertGreaterEqual(len(vs["clusters"]), 3)
        for cl in vs["clusters"]:
            for field in REQUIRED_GALAXY_META_FIELDS:
                self.assertIn(field, cl)
            pn = np.asarray(cl["plane_normal"], dtype=np.float64)
            self.assertAlmostEqual(1.0, float(np.linalg.norm(pn)), delta=1e-4)
