"""Clean-room MIT 3D astrophysical spiral galaxy layout & constellation topology engine.

Implements pure-NumPy + stdlib mathematical layout primitives for Memory Atlas:
- True 3D logarithmic spiral, barred spiral, flocculent spiral, lenticular/ring,
  and compact globular star-cluster morphologies chosen deterministically from
  cluster size, PCA anisotropy, and cosine cohesion;
- Semantic core-to-arm ordering (cosine centrality + pinned/importance boosts
  forming a compact Gaussian luminous central bulge, with outer stars partitioned
  by local semantic PCA azimuth into balanced logarithmic spiral arms sweeping
  4.2-5.6 radians = 0.67-0.90 turns with unmistakable dark inter-arm lanes);
- Deterministic, well-varied 3D orthonormal inclination frames
  (plane_u, plane_v, plane_normal) with cinematic 25-70 deg tilts;
- Strict <= 2-pass in-plane tangent-preserving kNN refinement;
- Quality-sorted, span-balanced intra-galaxy spanning backbone + MST-guaranteed
  zero-isolated-cluster inter-galaxy semantic bridge builder (1-2 strands/pair,
  clean budget 56-72 bridges);
- Graph 3D tilted spiral constellation layout and quality-sorted backbone helper.

100% clean-room original MIT implementation using standard astrophysics math.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import math
import struct
from typing import Any

# Logarithmic spiral scale constant: ln(1 + 4.0) = ln(5) ~= 1.60944 rad/unit winding_k.
# With winding_k in [2.6, 3.5], outer arms sweep 4.18 - 5.63 radians (0.67 - 0.90 * 2*pi),
# yielding crisp M51-style sweeping spiral arms with unmistakable dark inter-arm lanes.
SPIRAL_LOG_C: float = 4.0
MAX_INTER_GALAXY_BRIDGES: int = 68
MAX_STRANDS_PER_CLUSTER_PAIR: int = 2


def _numpy() -> Any:
    try:
        import numpy as np  # type: ignore[import-not-found]
        return np
    except Exception:
        return None


def deterministic_unit_vec(seed_key: str) -> tuple[float, float, float]:
    """Deterministic unit 3D vector derived from blake2b hash of seed_key."""
    digest = hashlib.blake2b(seed_key.encode("utf-8", errors="ignore"), digest_size=12).digest()
    a, b, c = struct.unpack("<III", digest)
    u = (a / 0xFFFFFFFF) * 2.0 - 1.0
    v = (b / 0xFFFFFFFF) * 2.0 - 1.0
    w = (c / 0xFFFFFFFF) * 2.0 - 1.0
    norm = math.sqrt(u * u + v * v + w * w) or 1.0
    return (u / norm, v / norm, w / norm)


def _deterministic_quad(seed_key: str) -> tuple[float, float, float, float]:
    """Four deterministic uniform floats in [0.0, 1.0) from a single blake2b digest."""
    digest = hashlib.blake2b(seed_key.encode("utf-8", errors="ignore"), digest_size=16).digest()
    a, b, c, d = struct.unpack("<IIII", digest)
    inv = 1.0 / 4294967296.0
    return (a * inv, b * inv, c * inv, d * inv)


def _norm3(v: tuple[float, float, float]) -> tuple[float, float, float]:
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if n <= 1e-12:
        return (1.0, 0.0, 0.0)
    return (v[0] / n, v[1] / n, v[2] / n)


def _cross3(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def build_galaxy_frame(
    *,
    rank_pos: int,
    cid: int,
    morphology: str,
) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]:
    """Build a deterministic right-handed 3D orthonormal inclination frame (u, v, normal).

    - Primary galaxy (rank_pos == 0): crisp cinematic three-quarter viewing tilt (~42 deg).
    - Secondary galaxies: low-discrepancy golden-ratio sweep across 26-68 deg inclination
      and varied azimuth/roll so orbiting in 3D reveals rich sculptural depth.
    """
    golden_ratio = 0.6180339887498949
    golden_angle = math.pi * (3.0 - math.sqrt(5.0))

    if rank_pos == 0:
        inc_deg = 42.0
        az = math.radians(-28.0)
        roll = math.radians(18.0)
    elif morphology == "globular_cluster":
        u_inc = ((rank_pos * golden_ratio + 0.31) % 1.0)
        inc_deg = 28.0 + u_inc * 38.0
        az = (rank_pos * golden_angle + 1.1) % (2.0 * math.pi)
        roll = ((rank_pos * 1.17 + cid * 0.43) % 1.0) * (2.0 * math.pi)
    else:
        # Spread inclinations evenly across [26, 68] degrees (strictly within 25-70 deg)
        u_inc = ((rank_pos * golden_ratio + 0.23) % 1.0)
        inc_deg = 26.0 + u_inc * 42.0
        az = (rank_pos * golden_angle + 0.62) % (2.0 * math.pi)
        roll = ((rank_pos * 1.41421356 + cid * 0.29) % 1.0) * (2.0 * math.pi)

    inc = math.radians(inc_deg)
    sin_i = math.sin(inc)
    cos_i = math.cos(inc)
    normal = _norm3((sin_i * math.cos(az), sin_i * math.sin(az), cos_i))

    ref = (0.0, 0.0, 1.0) if abs(normal[2]) < 0.92 else (1.0, 0.0, 0.0)
    u0 = _norm3(_cross3(ref, normal))
    v0 = _norm3(_cross3(normal, u0))

    cr, sr = math.cos(roll), math.sin(roll)
    plane_u = _norm3((cr * u0[0] + sr * v0[0], cr * u0[1] + sr * v0[1], cr * u0[2] + sr * v0[2]))
    plane_v = _norm3(_cross3(normal, plane_u))
    # Re-orthogonalize normal = plane_u x plane_v for exact right-handed orthonormality
    plane_normal = _norm3(_cross3(plane_u, plane_v))
    return plane_u, plane_v, plane_normal


def select_galaxy_morphology(
    *,
    rank_pos: int,
    cid: int,
    member_count: int,
    max_cluster_size: int,
    num_clusters: int,
    anisotropy: float,
    cohesion: float,
    bridge_degree: int,
) -> tuple[str, int, float, int]:
    """Deterministically choose astrophysical morphology, arm_count, winding_k, spin_dir."""
    spin_dir = 1 if ((rank_pos + cid) % 2 == 0) else -1
    frac = ((rank_pos * 0.6180339887498949 + (cid % 7) * 0.13) % 1.0)

    # Tiny / orphan / isolated clusters -> compact globular star cluster island
    is_tiny = member_count <= 3
    is_relative_orphan = (
        num_clusters >= 3
        and member_count <= 8
        and member_count < max(5, int(math.ceil(0.16 * max_cluster_size)))
    )
    is_isolated_small = (
        num_clusters >= 4
        and member_count <= 12
        and member_count < max(6, int(math.ceil(0.18 * max_cluster_size)))
        and bridge_degree == 0
    )
    if is_tiny or is_relative_orphan or is_isolated_small:
        return ("globular_cluster", 0, 0.0, spin_dir)

    # Large rich clusters -> grand-design 2-arm, 3-arm, barred spiral, or 4-arm flocculent
    is_large = (
        member_count >= 48
        or (member_count >= 24 and member_count >= 0.45 * max_cluster_size)
        or (num_clusters == 1 and member_count >= 12)
    )
    if is_large:
        if rank_pos == 0:
            if anisotropy >= 1.85 and member_count >= 40:
                return ("barred_spiral", 2, round(2.90 + 0.30 * frac, 4), 1)
            if member_count >= 140 and cohesion < 0.70:
                return ("spiral_3arm", 3, round(2.75 + 0.30 * frac, 4), 1)
            return ("spiral_2arm", 2, round(3.05 + 0.35 * frac, 4), 1)

        if anisotropy >= 1.65 and (rank_pos % 3 != 0):
            return ("barred_spiral", 2, round(2.85 + 0.35 * frac, 4), spin_dir)

        palette = ("barred_spiral", "spiral_3arm", "spiral_2arm", "spiral_4arm")
        choice = palette[(rank_pos - 1) % len(palette)]
        if choice == "spiral_4arm" and member_count < 56:
            choice = "spiral_3arm"
        if choice == "spiral_2arm":
            return ("spiral_2arm", 2, round(2.95 + 0.45 * frac, 4), spin_dir)
        if choice == "spiral_3arm":
            return ("spiral_3arm", 3, round(2.75 + 0.35 * frac, 4), spin_dir)
        if choice == "barred_spiral":
            return ("barred_spiral", 2, round(2.85 + 0.35 * frac, 4), spin_dir)
        return ("spiral_4arm", 4, round(2.60 + 0.30 * frac, 4), spin_dir)

    # Medium clusters -> tight 2-arm spiral, lenticular, or resonant ring galaxy
    if member_count >= 14 and (rank_pos % 3) != 2:
        return ("spiral_2arm_tight", 2, round(3.10 + 0.40 * frac, 4), spin_dir)
    if cohesion >= 0.74:
        return ("lenticular", 0, 0.0, spin_dir)
    return ("ring", 0, 0.0, spin_dir)


def _compute_spin_speed(disk_radius: float, morphology: str) -> float:
    """Keplerian-inspired serene differential angular velocity (rad/s)."""
    base = 0.030 / math.sqrt(max(0.08, float(disk_radius)))
    if morphology == "globular_cluster":
        base *= 0.65
    elif morphology in ("lenticular", "ring"):
        base *= 0.85
    return round(max(0.022, min(0.078, base)), 4)


def _local_semantic_basis(np: Any, z_sub: Any, seeds: Any) -> tuple[Any, Any, Any, float]:
    """Compute canonicalized local top-3 PCA coordinates (u, v, w) and principal anisotropy."""
    m = int(z_sub.shape[0])
    d = int(z_sub.shape[1]) if getattr(z_sub, "ndim", 0) == 2 else 0
    if m <= 2 or d < 2:
        return (seeds[:, 0], seeds[:, 1], seeds[:, 2], 1.0)

    centered = z_sub - z_sub.mean(axis=0, keepdims=True)
    # Covariance matrix is at most 24x24 -> eigh takes <0.05ms
    cov = (centered.T @ centered).astype(np.float64, copy=False)
    eigvals, eigvecs = np.linalg.eigh(cov)
    # Sort descending by eigenvalue
    order = np.argsort(eigvals)[::-1]
    top_k = min(3, d)
    vals = np.maximum(eigvals[order[:top_k]], 0.0)
    vecs = eigvecs[:, order[:top_k]].copy()

    # Canonicalize eigenvector signs deterministically so layout never flips across BLAS runs
    for j in range(top_k):
        col = vecs[:, j]
        pivot = int(np.argmax(np.abs(col)))
        if col[pivot] < 0.0:
            vecs[:, j] = -col

    proj = centered.astype(np.float64, copy=False) @ vecs
    u_sem = proj[:, 0].astype(np.float32)
    v_sem = proj[:, 1].astype(np.float32) if top_k >= 2 else seeds[:, 1]
    w_sem = proj[:, 2].astype(np.float32) if top_k >= 3 else seeds[:, 2]

    s1 = math.sqrt(float(vals[0])) if top_k >= 1 else 0.0
    s2 = math.sqrt(float(vals[1])) if top_k >= 2 else 0.0
    anisotropy = (s1 / max(s2, 1e-5)) if s1 > 1e-5 else 1.0
    anisotropy = min(4.0, max(1.0, anisotropy))
    return u_sem, v_sem, w_sem, anisotropy


def _smoothstep(edge0: float, edge1: float, x: Any) -> Any:
    t = (x - edge0) / max(1e-6, edge1 - edge0)
    if hasattr(t, "clip"):
        t = t.clip(0.0, 1.0)
    else:
        t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def _pick_globular_island_anchors(
    np: Any,
    major_centers: Any,
    major_radii: Any,
    n_islands: int,
) -> list[Any]:
    """Choose 1-2 open scenic pockets inside the mid-field (r in [0.46, 0.68]) for globular islands."""
    if n_islands <= 0:
        return []
    candidates: list[Any] = []
    golden_angle = math.pi * (3.0 - math.sqrt(5.0))
    for k in range(36):
        y = 1.0 - (2.0 * (k + 0.5) / 36.0)
        r_xy = math.sqrt(max(0.0, 1.0 - y * y))
        th = golden_angle * k + 0.41
        radius = 0.54 + 0.12 * ((k % 3) / 2.0)
        candidates.append(
            np.array(
                [r_xy * math.cos(th) * radius, r_xy * math.sin(th) * radius, y * 0.44 * radius],
                dtype=np.float32,
            )
        )

    chosen: list[Any] = []
    for _ in range(n_islands):
        best_pt = candidates[0]
        best_clearance = -1e9
        for pt in candidates:
            clearance = 10.0
            if major_centers is not None and len(major_centers) > 0:
                dists = np.linalg.norm(major_centers - pt[None, :], axis=1) - major_radii
                clearance = min(clearance, float(np.min(dists)))
            for prev in chosen:
                clearance = min(clearance, float(np.linalg.norm(pt - prev)) - 0.36)
            if clearance > best_clearance:
                best_clearance = clearance
                best_pt = pt
        chosen.append(best_pt)
    return chosen


def layout_spiral_galaxy_manifold_3d(
    *,
    pca_coords: Any,
    z_proj: Any,
    knn_idx: Any,
    knn_sim: Any,
    cluster_ids: list[int],
    ids: list[str],
    meta_map: dict[str, dict[str, Any]],
) -> tuple[Any, dict[int, dict[str, Any]]]:
    """Compute true 3D logarithmic spiral galaxy manifold & per-galaxy geometry metadata.

    Returns ``(coords_float32_nx3, galaxy_meta_by_cid)`` where ``galaxy_meta_by_cid[cid]``
    contains exact world-space ``center``, ``morphology``, ``arm_count``, ``winding_k``,
    ``core_radius``, ``disk_radius``, ``plane_u``, ``plane_v``, ``plane_normal``,
    ``spin_dir``, and ``spin_speed`` synchronized 1:1 with the normalized star coordinates.
    """
    np = _numpy()
    assert np is not None
    n = int(pca_coords.shape[0])
    if n == 0:
        return np.zeros((0, 3), dtype=np.float32), {}

    # Normalize 24D SVD subspace rows for cosine centrality & cross-galaxy affinity
    z_norms = np.linalg.norm(z_proj, axis=1, keepdims=True)
    z_norms = np.where(z_norms > 1e-6, z_norms, 1.0)
    z_norm = np.ascontiguousarray(z_proj / z_norms, dtype=np.float32)

    members_by_cid: dict[int, list[int]] = defaultdict(list)
    for idx, cid in enumerate(cluster_ids):
        members_by_cid[int(cid)].append(idx)

    # Order clusters by descending size then cid so rank_pos == 0 is always the largest hero galaxy
    cids = sorted(members_by_cid.keys(), key=lambda c: (-len(members_by_cid[c]), c))
    num_c = len(cids)
    cid_to_pos = {cid: pos for pos, cid in enumerate(cids)}
    max_cluster_size = max(len(members_by_cid[c]) for c in cids)

    # Small degenerate corpora (n <= 4): still emit clean deterministic frame metadata
    if n <= 4:
        coords = pca_coords.astype(np.float32, copy=True)
        meta_small: dict[int, dict[str, Any]] = {}
        for pos, cid in enumerate(cids):
            arr = np.asarray(members_by_cid[cid], dtype=np.int32)
            ctr = coords[arr].mean(axis=0)
            pu, pv, pn = build_galaxy_frame(rank_pos=pos, cid=cid, morphology="globular_cluster")
            rad = max(0.08, float(np.max(np.linalg.norm(coords[arr] - ctr, axis=1))) if len(arr) > 1 else 0.10)
            meta_small[cid] = {
                "center": [round(float(ctr[0]), 4), round(float(ctr[1]), 4), round(float(ctr[2]), 4)],
                "morphology": "globular_cluster",
                "arm_count": 0,
                "winding_k": 0.0,
                "spiral_log_c": round(float(SPIRAL_LOG_C), 4),
                "core_radius": round(rad * 0.42, 4),
                "disk_radius": round(rad, 4),
                "plane_u": [round(pu[0], 5), round(pu[1], 5), round(pu[2], 5)],
                "plane_v": [round(pv[0], 5), round(pv[1], 5), round(pv[2], 5)],
                "plane_normal": [round(pn[0], 5), round(pn[1], 5), round(pn[2], 5)],
                "spin_dir": 1,
                "spin_speed": _compute_spin_speed(rad, "globular_cluster"),
            }
        return coords, meta_small

    # Pre-count cross-cluster kNN degree per cluster to identify truly isolated micro-clusters
    bridge_deg_by_cid: Counter[int] = Counter()
    if knn_idx is not None and getattr(knn_idx, "ndim", 0) == 2 and int(knn_idx.shape[1]) > 0:
        cid_arr_pre = np.asarray(cluster_ids, dtype=np.int32)
        k_check = min(6, int(knn_idx.shape[1]))
        nbr_cids = cid_arr_pre[knn_idx[:, :k_check]]
        cross_mask = (nbr_cids != cid_arr_pre[:, None]) & (knn_sim[:, :k_check] >= 0.24)
        cross_rows = np.nonzero(cross_mask.any(axis=1))[0]
        for r_i in cross_rows.tolist():
            bridge_deg_by_cid[int(cluster_ids[r_i])] += 1

    # Stage 1: Per-cluster centroid, cohesion, local PCA basis, morphology & radius
    c_z = np.zeros((num_c, z_norm.shape[1]), dtype=np.float32)
    c_pca = np.zeros((num_c, 3), dtype=np.float32)
    c_rad = np.zeros(num_c, dtype=np.float32)
    c_morph: list[str] = []
    c_arms: list[int] = []
    c_winding: list[float] = []
    c_spin_dir: list[int] = []
    c_frames: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] = []
    c_local_cache: dict[int, tuple[Any, Any, Any, Any, Any, Any]] = {}

    for pos, cid in enumerate(cids):
        idx_list = members_by_cid[cid]
        arr_idx = np.asarray(idx_list, dtype=np.int32)
        m = len(idx_list)
        z_sub = z_norm[arr_idx]
        mean_z = z_sub.mean(axis=0)
        mz_norm = float(np.linalg.norm(mean_z))
        cz_vec = (mean_z / mz_norm) if mz_norm > 1e-6 else mean_z
        c_z[pos] = cz_vec
        c_pca[pos] = pca_coords[arr_idx].mean(axis=0)

        sim_c = z_sub @ cz_vec
        cohesion = float(np.mean(sim_c)) if m > 0 else 0.5

        # Deterministic per-star hash vectors & metadata boosts
        seeds = np.empty((m, 3), dtype=np.float32)
        quads = np.empty((m, 4), dtype=np.float32)
        boosts = np.empty(m, dtype=np.float32)
        for k_i, orig_i in enumerate(idx_list):
            mid = ids[orig_i]
            info = meta_map.get(mid) or {}
            imp = float(info.get("importance") or 0.3)
            dur = info.get("durability") or "normal"
            dur_b = 0.18 if dur == "pinned" else (0.07 if dur == "durable" else 0.0)
            boosts[k_i] = 0.14 * imp + dur_b
            q0, q1, q2, q3 = _deterministic_quad(mid)
            quads[k_i, 0] = q0
            quads[k_i, 1] = q1
            quads[k_i, 2] = q2
            quads[k_i, 3] = q3
            ux = q0 * 2.0 - 1.0
            uy = q1 * 2.0 - 1.0
            uz = q2 * 2.0 - 1.0
            un = math.sqrt(ux * ux + uy * uy + uz * uz) or 1.0
            seeds[k_i, 0] = ux / un
            seeds[k_i, 1] = uy / un
            seeds[k_i, 2] = uz / un

        u_sem, v_sem, w_sem, anisotropy = _local_semantic_basis(np, z_sub, seeds)
        morph, arm_count, winding_k, spin_dir = select_galaxy_morphology(
            rank_pos=pos,
            cid=cid,
            member_count=m,
            max_cluster_size=max_cluster_size,
            num_clusters=num_c,
            anisotropy=anisotropy,
            cohesion=cohesion,
            bridge_degree=int(bridge_deg_by_cid.get(cid, 0)),
        )
        c_morph.append(morph)
        c_arms.append(arm_count)
        c_winding.append(winding_k)
        c_spin_dir.append(spin_dir)
        c_frames.append(build_galaxy_frame(rank_pos=pos, cid=cid, morphology=morph))

        size_ratio = math.sqrt(m / max(1.0, float(max_cluster_size)))
        if num_c == 1:
            c_rad[pos] = 0.92
        elif morph == "globular_cluster":
            c_rad[pos] = float(0.055 + 0.045 * min(1.0, math.sqrt(m / 8.0)))
        else:
            c_rad[pos] = float(0.20 + 0.28 * size_ratio)

        c_local_cache[pos] = (sim_c, boosts, quads, u_sem, v_sem, w_sem)

    # Stage 2: Macro 3D galaxy placement (spirals well-spaced; globular orphans grounded in compact island(s))
    c_centers = np.zeros((num_c, 3), dtype=np.float32)
    major_pos = [pos for pos in range(num_c) if c_morph[pos] != "globular_cluster"]
    glob_pos = [pos for pos in range(num_c) if c_morph[pos] == "globular_cluster"]
    if not major_pos:
        major_pos = list(range(num_c))
        glob_pos = []

    num_major = len(major_pos)
    if num_major == 1:
        c_centers[major_pos[0]] = np.array([0.0, 0.0, 0.0], dtype=np.float32)
    else:
        m_pca = c_pca[major_pos]
        pca_centered = m_pca - m_pca.mean(axis=0, keepdims=True)
        golden_angle = math.pi * (3.0 - math.sqrt(5.0))
        m_centers = np.zeros((num_major, 3), dtype=np.float32)
        m_rad = c_rad[major_pos]
        m_z = c_z[major_pos]

        for li, pos in enumerate(major_pos):
            y_fib = 1.0 - (2.0 * (li + 0.5) / num_major)
            r_fib = math.sqrt(max(0.0, 1.0 - y_fib * y_fib))
            th_fib = golden_angle * li + 0.28
            fib_vec = np.array(
                [r_fib * math.cos(th_fib), r_fib * math.sin(th_fib), y_fib * 0.68],
                dtype=np.float32,
            )
            p_vec = pca_centered[li]
            p_norm = float(np.linalg.norm(p_vec))
            p_dir = (p_vec / p_norm) if p_norm > 1e-5 else fib_vec
            blended = p_dir * 0.65 + fib_vec * 0.35
            b_norm = float(np.linalg.norm(blended))
            if b_norm > 1e-5:
                blended /= b_norm
            ring_r = 0.20 if (li == 0 and num_major >= 4) else (0.56 + 0.25 * (li / max(1, num_major - 1)))
            m_centers[li] = blended * ring_r

        c_cos = np.clip(m_z @ m_z.T, -1.0, 1.0)
        for step in range(44):
            lr = 0.22 * (1.0 - 0.65 * (step / 44.0))
            forces = np.zeros_like(m_centers)
            for a in range(num_major):
                for b in range(a + 1, num_major):
                    diff = m_centers[a] - m_centers[b]
                    dist = float(np.linalg.norm(diff)) + 1e-5
                    direction = diff / dist
                    min_sep = float((m_rad[a] + m_rad[b]) * 1.35 + 0.09)
                    if dist < min_sep:
                        push = (min_sep - dist) * 1.18
                        forces[a] += direction * push
                        forces[b] -= direction * push
                    else:
                        sim_ab = float(c_cos[a, b])
                        if sim_ab > 0.22:
                            pull = (dist - min_sep) * (sim_ab - 0.18) * 0.15
                            forces[a] -= direction * pull
                            forces[b] += direction * pull
                        rep = 0.010 / (dist * dist + 0.09)
                        forces[a] += direction * rep
                        forces[b] -= direction * rep
            radii = np.linalg.norm(m_centers, axis=1, keepdims=True)
            overflow = np.maximum(0.0, radii - 0.88)
            forces -= np.where(radii > 1e-5, (m_centers / np.maximum(radii, 1e-5)) * overflow * 0.90, 0.0)
            m_centers += np.clip(forces * lr, -0.14, 0.14)
            m_centers -= m_centers.mean(axis=0, keepdims=True)

        for li, pos in enumerate(major_pos):
            c_centers[pos] = m_centers[li]

    # Ground tiny / orphan / isolated globular clusters in 1-2 compact scenic islands (never camera outliers!)
    if glob_pos:
        major_ctrs = c_centers[major_pos]
        major_rads = c_rad[major_pos]
        n_islands = 1 if len(glob_pos) <= 4 else 2
        island_anchors = _pick_globular_island_anchors(np, major_ctrs, major_rads, n_islands)
        golden_angle = math.pi * (3.0 - math.sqrt(5.0))
        for gi, pos in enumerate(glob_pos):
            anchor = island_anchors[gi % len(island_anchors)]
            local_slot = gi // len(island_anchors)
            if local_slot == 0:
                offset = np.zeros(3, dtype=np.float32)
            else:
                ang = golden_angle * local_slot + 0.5
                r_off = 0.12 + 0.055 * math.sqrt(float(local_slot))
                z_off = 0.06 * math.sin(ang * 1.7)
                offset = np.array([r_off * math.cos(ang), r_off * math.sin(ang), z_off], dtype=np.float32)
            c_centers[pos] = anchor + offset

        # Gentle non-overlap relaxation for globular clusters while anchoring tightly to their island
        g_idx_arr = np.asarray(glob_pos, dtype=np.int32)
        for _ in range(16):
            for gi, pos in enumerate(glob_pos):
                anchor = island_anchors[gi % len(island_anchors)]
                pt = c_centers[pos].copy()
                force = (anchor - pt) * 0.35  # tether to compact island
                # Keep clear of major spiral disks
                for mp in major_pos:
                    diff = pt - c_centers[mp]
                    dist = float(np.linalg.norm(diff)) + 1e-5
                    min_sep = float(c_rad[pos] + c_rad[mp]) * 1.18 + 0.06
                    if dist < min_sep:
                        force += (diff / dist) * (min_sep - dist) * 0.95
                # Keep clear of sibling globular clusters
                for gj, other in enumerate(glob_pos):
                    if gi == gj:
                        continue
                    diff = pt - c_centers[other]
                    dist = float(np.linalg.norm(diff)) + 1e-5
                    min_sep = float(c_rad[pos] + c_rad[other]) * 1.25 + 0.04
                    if dist < min_sep:
                        force += (diff / dist) * (min_sep - dist) * 0.75
                pt += np.clip(force * 0.25, -0.06, 0.06)
                # Strict compact containment inside mid-field radius <= 0.80
                rn = float(np.linalg.norm(pt))
                if rn > 0.80:
                    pt *= 0.80 / rn
                c_centers[pos] = pt
        _ = g_idx_arr

    # Stage 3: Place individual stars in true 3D logarithmic spiral / barred / ring / globular geometry
    coords = np.zeros((n, 3), dtype=np.float32)
    core_radii_local = np.zeros(num_c, dtype=np.float32)
    disk_radii_local = np.zeros(num_c, dtype=np.float32)

    for pos, cid in enumerate(cids):
        idx_list = members_by_cid[cid]
        arr_idx = np.asarray(idx_list, dtype=np.int32)
        m = len(idx_list)
        center = c_centers[pos]
        g_rad = float(c_rad[pos])
        morph = c_morph[pos]
        arm_count = c_arms[pos]
        winding_k = c_winding[pos]
        spin_dir = c_spin_dir[pos]
        plane_u, plane_v, plane_normal = c_frames[pos]

        sim_c, boosts, quads, u_sem, v_sem, w_sem = c_local_cache[pos]

        if m == 1:
            coords[arr_idx[0]] = center
            core_radii_local[pos] = g_rad * 0.42
            disk_radii_local[pos] = g_rad
            continue

        # Centrality ordering: cosine similarity + pinned/importance boost, tie-broken deterministically
        centrality = sim_c + boosts
        tie_key = np.asarray([ids[i] for i in idx_list])
        # lexsort sorts ascending by last key first -> negate centrality
        order = np.lexsort((tie_key, -centrality))
        ranks = np.empty(m, dtype=np.float32)
        ranks[order] = np.linspace(0.0, 1.0, m, dtype=np.float32)

        # Deterministic signed bounded Gaussian-like values via Box-Muller on hash quads
        u1 = np.clip(quads[:, 0], 1e-4, 0.9999)
        u2 = quads[:, 1]
        u3 = np.clip(quads[:, 2], 1e-4, 0.9999)
        u4 = quads[:, 3]
        g_gauss_a = np.clip(np.sqrt(-2.0 * np.log(u1)) * np.cos(2.0 * math.pi * u2), -2.2, 2.2).astype(np.float32)
        g_gauss_b = np.clip(np.sqrt(-2.0 * np.log(u3)) * np.cos(2.0 * math.pi * u4), -2.2, 2.2).astype(np.float32)

        # Semantic PCA azimuth & normalized 3rd residual axis
        phi_sem = np.arctan2(v_sem, u_sem).astype(np.float32)
        w_std = float(np.std(w_sem))
        w_norm = np.clip(w_sem / max(w_std, 1e-4), -1.8, 1.8).astype(np.float32) if w_std > 1e-5 else g_gauss_b

        local_x = np.zeros(m, dtype=np.float32)
        local_y = np.zeros(m, dtype=np.float32)
        local_z = np.zeros(m, dtype=np.float32)

        if morph == "globular_cluster":
            # Compact 3D Plummer/King-like star cluster sphere
            core_r_norm = 0.42
            r_norm = (ranks ** 1.45).astype(np.float32)
            # Blend semantic 3D direction with golden-sphere Fibonacci distribution so small clusters look balanced
            golden_angle = math.pi * (3.0 - math.sqrt(5.0))
            fib_y = 1.0 - (2.0 * (np.arange(m, dtype=np.float32) + 0.5) / float(m))
            fib_r = np.sqrt(np.maximum(0.0, 1.0 - fib_y * fib_y))
            fib_th = golden_angle * np.arange(m, dtype=np.float32) + cid * 0.7
            sx = fib_r * np.cos(fib_th)
            sy = fib_r * np.sin(fib_th)
            sz = fib_y
            local_x = g_rad * r_norm * sx
            local_y = g_rad * r_norm * sy
            local_z = g_rad * r_norm * sz * 0.85
            core_radii_local[pos] = g_rad * core_r_norm
            disk_radii_local[pos] = g_rad

        elif morph in ("lenticular", "ring"):
            bulge_frac = max(0.14, 3.2 / float(m)) if m >= 10 else 0.22
            core_r_norm = 0.16
            bulge_mask = ranks < bulge_frac
            outer_mask = ~bulge_mask

            # Compact luminous 3D Gaussian central bulge (r ~ u^1.7)
            if np.any(bulge_mask):
                u_b = ranks[bulge_mask] / bulge_frac
                r_b = core_r_norm * (u_b ** 1.7)
                th_b = phi_sem[bulge_mask] + g_gauss_a[bulge_mask] * 0.28
                z_scale_b = g_rad * (0.032 + 0.09 * np.exp(-4.0 * r_b * r_b))
                z_u_b = np.clip(0.50 * w_norm[bulge_mask] + 0.50 * g_gauss_b[bulge_mask], -1.6, 1.6)
                local_x[bulge_mask] = g_rad * r_b * np.cos(th_b)
                local_y[bulge_mask] = g_rad * r_b * np.sin(th_b)
                local_z[bulge_mask] = z_scale_b * (1.28 * z_u_b)

            if np.any(outer_mask):
                u_o = (ranks[outer_mask] - bulge_frac) / max(1e-5, 1.0 - bulge_frac)
                if morph == "ring":
                    # Luminous resonant outer stellar ring with delicate inner gap
                    r_o = np.clip(0.58 + 0.39 * (u_o ** 0.90) + g_gauss_a[outer_mask] * 0.025, 0.50, 1.02)
                    th_o = phi_sem[outer_mask] + spin_dir * 0.45 * u_o + g_gauss_b[outer_mask] * 0.08
                else:
                    # Smooth wafer-thin exponential lenticular disk
                    r_o = np.clip(core_r_norm + (1.0 - core_r_norm) * (u_o ** 0.86), core_r_norm, 1.0)
                    th_o = phi_sem[outer_mask] + spin_dir * 1.45 * (u_o ** 0.9) + g_gauss_a[outer_mask] * 0.14
                z_scale_o = g_rad * (0.032 + 0.09 * np.exp(-4.0 * r_o * r_o))
                z_u_o = np.clip(0.40 * w_norm[outer_mask] + 0.60 * g_gauss_b[outer_mask], -1.4, 1.4)
                local_x[outer_mask] = g_rad * r_o * np.cos(th_o)
                local_y[outer_mask] = g_rad * r_o * np.sin(th_o)
                local_z[outer_mask] = z_scale_o * (0.68 * z_u_o)

            core_radii_local[pos] = g_rad * core_r_norm
            disk_radii_local[pos] = g_rad

        else:
            # Grand-design M51 logarithmic spiral (2-arm, 3-arm, 4-arm, tight 2-arm) or barred spiral
            is_barred = morph == "barred_spiral"
            bulge_frac = 0.11 if is_barred else 0.12
            bar_frac = 0.12 if is_barred else 0.0
            core_r_norm = 0.15 if is_barred else 0.16
            arm_start_r = 0.28 if is_barred else core_r_norm

            min_bulge = 3 if m >= 10 else 1
            bulge_indices = order[: max(min_bulge, int(round(m * bulge_frac)))]
            if is_barred:
                bar_end = min(m, len(bulge_indices) + max(2, int(round(m * bar_frac))))
                bar_indices = order[len(bulge_indices) : bar_end]
                arm_indices = order[bar_end:]
            else:
                bar_indices = np.empty(0, dtype=np.int64)
                arm_indices = order[len(bulge_indices) :]

            # 3A. Compact 3D Gaussian luminous central bulge (r ~ u^1.7, thicker central spheroid)
            nb = len(bulge_indices)
            if nb > 0:
                u_b = np.linspace(0.0, 1.0, nb, dtype=np.float32) if nb > 1 else np.zeros(1, dtype=np.float32)
                r_b = core_r_norm * (u_b ** 1.7)
                # Blend semantic azimuth with smooth spiral root twist
                th_b = phi_sem[bulge_indices] + spin_dir * 0.65 * u_b + g_gauss_a[bulge_indices] * 0.22
                z_scale_b = g_rad * (0.032 + 0.09 * np.exp(-4.0 * r_b * r_b))
                z_u_b = np.clip(0.50 * w_norm[bulge_indices] + 0.50 * g_gauss_b[bulge_indices], -1.65, 1.65)
                local_x[bulge_indices] = g_rad * r_b * np.cos(th_b)
                local_y[bulge_indices] = g_rad * r_b * np.sin(th_b)
                local_z[bulge_indices] = z_scale_b * (1.30 * z_u_b)

            # 3B. Straight luminous inner bar transitioning smoothly into trailing spiral arms (barred_spiral)
            n_bar = len(bar_indices)
            if n_bar > 0:
                # Shift cyclic phase by +pi/2 so +PC1 (phi~0) and -PC1 (phi~+-pi) never split across the +-pi branch cut
                bar_phi_shifted = (phi_sem[bar_indices] + (math.pi * 0.5)) % (2.0 * math.pi)
                bar_sort = np.argsort(bar_phi_shifted, kind="mergesort")
                half = n_bar // 2
                bar_wings = (bar_indices[bar_sort[:half]], bar_indices[bar_sort[half:]])
                for wing_i, w_idx in enumerate(bar_wings):
                    nw = len(w_idx)
                    if nw == 0:
                        continue
                    # Order radially outward along bar wing by descending centrality
                    w_ord = w_idx[np.argsort(-centrality[w_idx], kind="mergesort")]
                    u_w = np.linspace(0.0, 1.0, nw, dtype=np.float32) if nw > 1 else np.array([0.5], dtype=np.float32)
                    r_w = core_r_norm + (arm_start_r - core_r_norm) * u_w
                    base_ang = 0.0 if wing_i == 0 else math.pi
                    # Smooth Hermite bend at bar tip into trailing spiral tangent
                    bend = _smoothstep(0.62, 1.0, u_w) * (spin_dir * 0.24)
                    # Narrow transverse bar thickness
                    x_bar = r_w * np.cos(base_ang + bend)
                    y_bar = r_w * np.sin(base_ang + bend)
                    # Perpendicular jitter along bar cross-section
                    perp_j = np.clip(g_gauss_a[w_ord], -1.5, 1.5) * (0.036 * (1.0 - 0.35 * u_w))
                    px_dir = -np.sin(base_ang + bend)
                    py_dir = np.cos(base_ang + bend)
                    z_scale_w = g_rad * (0.032 + 0.09 * np.exp(-4.0 * r_w * r_w))
                    z_u_w = np.clip(0.45 * w_norm[w_ord] + 0.55 * g_gauss_b[w_ord], -1.4, 1.4)
                    local_x[w_ord] = g_rad * (x_bar + px_dir * perp_j)
                    local_y[w_ord] = g_rad * (y_bar + py_dir * perp_j)
                    local_z[w_ord] = z_scale_w * (0.85 * z_u_w)

            # 3C. True Logarithmic Spiral Arms ordered by semantic PCA angle & radial centrality
            n_arm_total = len(arm_indices)
            if n_arm_total > 0 and arm_count >= 1:
                # Partition outer stars into balanced contiguous angular sectors of semantic PCA azimuth.
                # Shifting cyclic angle by +pi/arm_count places the principal axis (+PC1 at phi=0, -PC1 at phi=+-pi)
                # dead-center inside sectors instead of splitting opposite themes across the +-pi branch cut!
                phi_shifted = (phi_sem[arm_indices] + (math.pi / float(arm_count))) % (2.0 * math.pi)
                arm_phi_order = arm_indices[np.argsort(phi_shifted, kind="mergesort")]
                sector_splits = np.array_split(arm_phi_order, arm_count)

                # Arm angular dispersion scales inversely with arm_count so inter-arm lanes stay unmistakably crisp
                jitter_base = 0.085 if arm_count == 2 else (0.068 if arm_count == 3 else 0.054)
                bar_tip_phase = (spin_dir * 0.24) if is_barred else 0.0

                for a_i, sec in enumerate(sector_splits):
                    ns = len(sec)
                    if ns == 0:
                        continue
                    # Within-sector semantic offset in [-1, 1] preserves cross-arm sub-theme ordering
                    s_pos = np.linspace(-1.0, 1.0, ns, dtype=np.float32) if ns > 1 else np.zeros(1, dtype=np.float32)
                    sem_offset_by_slot = np.empty(ns, dtype=np.float32)
                    sem_offset_by_slot[:] = s_pos

                    # Order along the arm from inner root to outer tip by descending centrality
                    rad_ord_local = np.argsort(-centrality[sec], kind="mergesort")
                    arm_nodes = sec[rad_ord_local]
                    arm_sem_trans = sem_offset_by_slot[rad_ord_local]

                    s_r = np.linspace(0.0, 1.0, ns, dtype=np.float32) if ns > 1 else np.array([0.5], dtype=np.float32)
                    # Exponential-like radial density: richer inner spiral body, feathered outer tip
                    r_arm = (s_r ** 0.88).astype(np.float32)
                    r_norm = arm_start_r + (1.0 - arm_start_r) * r_arm

                    # Bell-shaped angular jitter: tight at root, organic filament mid-arm, feathered tip
                    sin_env = np.maximum(0.0, np.sin(math.pi * np.clip(r_arm, 0.0, 1.0)))
                    bell_env = jitter_base * (0.52 + 0.72 * (sin_env ** 0.85))
                    # Flocculent 4-arm gets subtle organic spur ripples
                    spur = (0.045 * np.sin(r_arm * 11.0 + a_i * 1.7)) if morph == "spiral_4arm" else 0.0
                    bell_jitter = bell_env * (0.58 * arm_sem_trans + 0.42 * np.clip(g_gauss_a[arm_nodes], -1.6, 1.6)) + spur

                    # True logarithmic spiral equation: total sweep = winding_k * ln(1 + 4.0) ~= 4.2-5.6 rad (0.67-0.90 turns)
                    arm_base = (2.0 * math.pi * a_i / float(arm_count)) + bar_tip_phase
                    theta = arm_base + (spin_dir * winding_k) * np.log1p(SPIRAL_LOG_C * r_arm) + bell_jitter

                    # Slight radial filament organic spread (keeps arms crisp without harsh circles)
                    r_eff = np.clip(
                        r_norm + np.clip(g_gauss_b[arm_nodes], -1.4, 1.4) * (0.014 * (0.4 + 0.6 * r_arm)),
                        arm_start_r * 0.92,
                        1.03,
                    )

                    # Wafer-thin exponential galactic disk thickness: z_thick = g_rad * (0.032 + 0.09 * exp(-4*r^2))
                    z_scale = g_rad * (0.032 + 0.09 * np.exp(-4.0 * r_eff * r_eff))
                    z_u = np.clip(0.35 * w_norm[arm_nodes] + 0.65 * g_gauss_b[arm_nodes], -1.45, 1.45)

                    local_x[arm_nodes] = g_rad * r_eff * np.cos(theta)
                    local_y[arm_nodes] = g_rad * r_eff * np.sin(theta)
                    local_z[arm_nodes] = z_scale * (0.64 * z_u)

            core_radii_local[pos] = g_rad * core_r_norm
            disk_radii_local[pos] = g_rad

        # Project local galaxy frame (lx, ly, lz) into 3D world space via exact orthonormal triad
        u_vec = np.asarray(plane_u, dtype=np.float32)
        v_vec = np.asarray(plane_v, dtype=np.float32)
        n_vec = np.asarray(plane_normal, dtype=np.float32)
        world_pts = (
            center[None, :]
            + local_x[:, None] * u_vec[None, :]
            + local_y[:, None] * v_vec[None, :]
            + local_z[:, None] * n_vec[None, :]
        )
        coords[arr_idx] = world_pts

    # Stage 4: Strict <= 2-pass gentle IN-PLANE tangent-preserving kNN refinement (<= 12% step)
    if knn_idx is not None and getattr(knn_idx, "ndim", 0) == 2 and int(knn_idx.shape[1]) > 0:
        cid_arr = np.asarray(cluster_ids, dtype=np.int32)
        k_use = min(6, int(knn_idx.shape[1]))
        sub_idx = knn_idx[:, :k_use]
        same_mask = (cid_arr[sub_idx] == cid_arr[:, None]).astype(np.float32)
        w = (np.clip(knn_sim[:, :k_use], 0.0, 1.0) ** 2) * same_mask
        w_sum = w.sum(axis=1, keepdims=True)
        has_nbr = w_sum > 1e-6
        w_norm = np.where(has_nbr, w / np.maximum(w_sum, 1e-6), 0.0)

        # Pre-gather per-node galaxy plane normal, center, disk/core radii, and globular mask
        pos_of_node = np.asarray([cid_to_pos[int(c)] for c in cluster_ids], dtype=np.int32)
        normals_mat = np.asarray([c_frames[p][2] for p in range(num_c)], dtype=np.float32)
        is_glob_c = np.asarray([1.0 if c_morph[p] == "globular_cluster" else 0.0 for p in range(num_c)], dtype=np.float32)
        node_normals = normals_mat[pos_of_node]
        node_centers = c_centers[pos_of_node]
        node_core_r = core_radii_local[pos_of_node]
        node_disk_r = disk_radii_local[pos_of_node]
        node_is_glob = is_glob_c[pos_of_node]

        step_alpha = 0.10  # strictly <= 12%
        for _ in range(2):
            nbr_pos = coords[sub_idx]
            target = (nbr_pos * w_norm[:, :, None]).sum(axis=1)
            delta = target - coords

            # Remove normal component for planar galaxies -> ZERO z-thickness bloat!
            dn = (delta * node_normals).sum(axis=1, keepdims=True)
            delta_inplane = np.where(node_is_glob[:, None] > 0.5, delta * 0.5, delta - dn * node_normals)

            # For outer spiral stars, preserve tangent nudge & heavily damp cross-arm radial collapse
            rel = coords - node_centers
            rel_n = (rel * node_normals).sum(axis=1, keepdims=True)
            rel_plane = rel - rel_n * node_normals
            r_len = np.linalg.norm(rel_plane, axis=1, keepdims=True)
            outer_arm = (r_len[:, 0] > node_core_r) & (node_is_glob < 0.5)

            e_r = rel_plane / np.maximum(r_len, 1e-5)
            radial_comp = (delta_inplane * e_r).sum(axis=1, keepdims=True) * e_r
            tangent_comp = delta_inplane - radial_comp
            delta_shaped = np.where(outer_arm[:, None], tangent_comp + radial_comp * 0.22, delta_inplane)

            # Clamp single-pass step cleanly so spiral geometry never distorts
            step_vec = delta_shaped * step_alpha
            step_norm = np.linalg.norm(step_vec, axis=1, keepdims=True)
            max_step = (node_disk_r * 0.065)[:, None]
            step_vec = np.where(step_norm > max_step, step_vec * (max_step / np.maximum(step_norm, 1e-6)), step_vec)
            coords = np.where(has_nbr, coords + step_vec, coords)

    # Stage 5: Global isotropic centering & normalization (preserves exact planes & aspect ratios!)
    global_mean = coords.mean(axis=0, keepdims=True)
    coords = coords - global_mean
    c_centers = c_centers - global_mean

    norms = np.linalg.norm(coords, axis=1)
    p99 = float(np.percentile(norms, 99.0)) if n >= 20 else float(np.max(norms))
    max_norm = float(np.max(norms)) if n > 0 else 1.0
    # Guarantee points stay smoothly inside [-1.14, 1.14] with zero hard box-clipping of outer spiral tips
    scale_r = max(p99 / 0.98, max_norm / 1.12)
    if not math.isfinite(scale_r) or scale_r < 1e-6:
        scale_r = 1.0
    inv_scale = 1.0 / scale_r
    coords = np.clip(coords * inv_scale, -1.16, 1.16).astype(np.float32, copy=False)
    c_centers = (c_centers * inv_scale).astype(np.float32, copy=False)

    # Build exact synchronized per-galaxy geometry metadata
    galaxy_meta: dict[int, dict[str, Any]] = {}
    for pos, cid in enumerate(cids):
        pu, pv, pn = c_frames[pos]
        d_rad = max(0.04, float(disk_radii_local[pos]) * inv_scale)
        c_rad_w = max(0.015, min(d_rad * 0.72, float(core_radii_local[pos]) * inv_scale))
        morph = c_morph[pos]
        galaxy_meta[cid] = {
            "center": [
                round(float(c_centers[pos, 0]), 4),
                round(float(c_centers[pos, 1]), 4),
                round(float(c_centers[pos, 2]), 4),
            ],
            "morphology": morph,
            "arm_count": int(c_arms[pos]),
            "winding_k": round(float(c_winding[pos]), 4),
            "spiral_log_c": round(float(SPIRAL_LOG_C), 4),
            "core_radius": round(c_rad_w, 4),
            "disk_radius": round(d_rad, 4),
            "plane_u": [round(float(pu[0]), 5), round(float(pu[1]), 5), round(float(pu[2]), 5)],
            "plane_v": [round(float(pv[0]), 5), round(float(pv[1]), 5), round(float(pv[2]), 5)],
            "plane_normal": [round(float(pn[0]), 5), round(float(pn[1]), 5), round(float(pn[2]), 5)],
            "spin_dir": int(c_spin_dir[pos]),
            "spin_speed": _compute_spin_speed(d_rad, morph),
        }

    return coords, galaxy_meta


def layout_metadata_fallback_spirals_3d(
    *,
    ids: list[str],
    cluster_ids: list[int],
    meta_map: dict[str, dict[str, Any]],
) -> tuple[list[list[float]], dict[int, dict[str, Any]]]:
    """Pure-Python spiral galaxy layout fallback when embeddings or NumPy are unavailable."""
    n = len(ids)
    if n == 0:
        return [], {}

    members_by_cid: dict[int, list[int]] = defaultdict(list)
    for idx, cid in enumerate(cluster_ids):
        members_by_cid[int(cid)].append(idx)

    cids = sorted(members_by_cid.keys(), key=lambda c: (-len(members_by_cid[c]), c))
    num_c = len(cids)
    max_cluster_size = max(len(members_by_cid[c]) for c in cids)
    golden_angle = math.pi * (3.0 - math.sqrt(5.0))

    coords: list[list[float]] = [[0.0, 0.0, 0.0] for _ in range(n)]
    galaxy_meta: dict[int, dict[str, Any]] = {}

    for pos, cid in enumerate(cids):
        idx_list = members_by_cid[cid]
        m = len(idx_list)
        morph, arm_count, winding_k, spin_dir = select_galaxy_morphology(
            rank_pos=pos,
            cid=cid,
            member_count=m,
            max_cluster_size=max_cluster_size,
            num_clusters=num_c,
            anisotropy=1.1,
            cohesion=0.65,
            bridge_degree=1,
        )
        pu, pv, pn = build_galaxy_frame(rank_pos=pos, cid=cid, morphology=morph)

        if num_c == 1:
            cx, cy, cz = 0.0, 0.0, 0.0
            g_rad = 0.85
        else:
            ang = (2.0 * math.pi * pos) / max(1, num_c)
            r_ring = 0.20 if (pos == 0 and num_c >= 4) else (0.58 if morph == "globular_cluster" else 0.66)
            cx = r_ring * math.cos(ang)
            cy = r_ring * math.sin(ang)
            cz = 0.20 * math.sin(ang * 1.7 + pos * 0.5)
            size_ratio = math.sqrt(m / max(1.0, float(max_cluster_size)))
            g_rad = (0.08 if morph == "globular_cluster" else (0.20 + 0.28 * size_ratio))

        core_r = g_rad * (0.42 if morph == "globular_cluster" else 0.16)

        # Rank by importance + durability deterministically
        ranked = sorted(
            idx_list,
            key=lambda i: (
                -float((meta_map.get(ids[i]) or {}).get("importance") or 0.3),
                0 if (meta_map.get(ids[i]) or {}).get("durability") == "pinned" else 1,
                ids[i],
            ),
        )
        for rank_i, orig_i in enumerate(ranked):
            mid = ids[orig_i]
            q0, q1, q2, q3 = _deterministic_quad(mid)
            rank_f = rank_i / max(1, m - 1) if m > 1 else 0.0
            if m == 1:
                lx = ly = lz = 0.0
            elif morph == "globular_cluster":
                r_n = rank_f ** 1.45
                fy = 1.0 - (2.0 * (rank_i + 0.5) / m)
                fr = math.sqrt(max(0.0, 1.0 - fy * fy))
                fth = golden_angle * rank_i + cid * 0.7
                lx, ly, lz = g_rad * r_n * fr * math.cos(fth), g_rad * r_n * fr * math.sin(fth), g_rad * r_n * fy * 0.85
            else:
                if rank_f < 0.12:
                    r_n = 0.16 * ((rank_f / 0.12) ** 1.7)
                    th = golden_angle * rank_i + q0 * 0.5
                    z_sc = g_rad * (0.032 + 0.09 * math.exp(-4.0 * r_n * r_n)) * 1.2
                else:
                    r_arm = ((rank_f - 0.12) / 0.88) ** 0.88
                    r_n = 0.16 + 0.84 * r_arm
                    eff_arms = max(1, arm_count)
                    arm_idx = rank_i % eff_arms
                    th = (2.0 * math.pi * arm_idx / eff_arms) + spin_dir * max(2.6, winding_k) * math.log1p(SPIRAL_LOG_C * r_arm) + (q1 - 0.5) * 0.14
                    z_sc = g_rad * (0.032 + 0.09 * math.exp(-4.0 * r_n * r_n)) * 0.65
                lx = g_rad * r_n * math.cos(th)
                ly = g_rad * r_n * math.sin(th)
                lz = z_sc * (q2 * 2.0 - 1.0)

            wx = cx + lx * pu[0] + ly * pv[0] + lz * pn[0]
            wy = cy + lx * pu[1] + ly * pv[1] + lz * pn[1]
            wz = cz + lx * pu[2] + ly * pv[2] + lz * pn[2]
            coords[orig_i] = [round(wx, 4), round(wy, 4), round(wz, 4)]

        galaxy_meta[cid] = {
            "center": [round(cx, 4), round(cy, 4), round(cz, 4)],
            "morphology": morph,
            "arm_count": int(arm_count),
            "winding_k": round(float(winding_k), 4),
            "spiral_log_c": round(float(SPIRAL_LOG_C), 4),
            "core_radius": round(core_r, 4),
            "disk_radius": round(g_rad, 4),
            "plane_u": [round(pu[0], 5), round(pu[1], 5), round(pu[2], 5)],
            "plane_v": [round(pv[0], 5), round(pv[1], 5), round(pv[2], 5)],
            "plane_normal": [round(pn[0], 5), round(pn[1], 5), round(pn[2], 5)],
            "spin_dir": int(spin_dir),
            "spin_speed": _compute_spin_speed(g_rad, morph),
        }

    return coords, galaxy_meta


def place_incremental_star_in_galaxy(
    *,
    star_id: str,
    sim_val: float,
    pca_delta: tuple[float, float, float],
    cluster_meta: dict[str, Any],
) -> tuple[float, float, float]:
    """Place an incrementally added star cleanly onto its host galaxy's inclined thin spiral disk."""
    cx = float(cluster_meta.get("cx", 0.0))
    cy = float(cluster_meta.get("cy", 0.0))
    cz = float(cluster_meta.get("cz", 0.0))
    disk_r = max(0.06, float(cluster_meta.get("disk_radius") or cluster_meta.get("radius") or 0.18))
    core_r = max(0.015, float(cluster_meta.get("core_radius") or disk_r * 0.16))
    morph = str(cluster_meta.get("morphology") or "spiral_2arm")
    arm_count = int(cluster_meta.get("arm_count") or 0)
    winding_k = float(cluster_meta.get("winding_k") or 0.0)
    spiral_log_c = max(0.5, float(cluster_meta.get("spiral_log_c") or SPIRAL_LOG_C))
    spin_dir = int(cluster_meta.get("spin_dir") or 1)
    pu_raw = cluster_meta.get("plane_u")
    pv_raw = cluster_meta.get("plane_v")
    pn_raw = cluster_meta.get("plane_normal")

    q0, q1, q2, q3 = _deterministic_quad(star_id)
    if (
        isinstance(pu_raw, (list, tuple)) and len(pu_raw) == 3
        and isinstance(pv_raw, (list, tuple)) and len(pv_raw) == 3
        and isinstance(pn_raw, (list, tuple)) and len(pn_raw) == 3
    ):
        pu = (float(pu_raw[0]), float(pu_raw[1]), float(pu_raw[2]))
        pv = (float(pv_raw[0]), float(pv_raw[1]), float(pv_raw[2]))
        pn = (float(pn_raw[0]), float(pn_raw[1]), float(pn_raw[2]))
    else:
        ux, uy, uz = deterministic_unit_vec(star_id)
        radial = disk_r * (0.16 + 0.72 * (1.0 - sim_val * 0.85))
        return (
            round(max(-1.16, min(1.16, cx + ux * radial)), 3),
            round(max(-1.16, min(1.16, cy + uy * radial)), 3),
            round(max(-1.16, min(1.16, cz + uz * radial * 0.65)), 3),
        )

    # Higher cosine similarity -> closer to luminous bulge; lower -> out along spiral arm
    r_frac = max(0.08, min(0.98, 1.0 - sim_val * 0.86))
    if morph == "globular_cluster":
        ux, uy, uz = deterministic_unit_vec(star_id)
        rad = disk_r * (r_frac ** 1.2)
        wx = cx + ux * rad
        wy = cy + uy * rad
        wz = cz + uz * rad * 0.85
    else:
        # Project PCA delta onto galaxy plane for semantic azimuth
        du = _dot3(pca_delta, pu)
        dv = _dot3(pca_delta, pv)
        phi = math.atan2(dv, du) if (du * du + dv * dv) > 1e-8 else (q0 * 2.0 * math.pi)
        core_norm = min(0.6, core_r / max(disk_r, 1e-5))
        if r_frac <= core_norm:
            theta = phi + (q1 - 0.5) * 0.35
            z_sc = disk_r * (0.032 + 0.09 * math.exp(-4.0 * r_frac * r_frac)) * 1.15
        elif arm_count >= 1 and winding_k > 0.1:
            r_arm = max(0.0, min(1.0, (r_frac - core_norm) / max(1e-5, 1.0 - core_norm)))
            sector = int(((phi + math.pi) / (2.0 * math.pi)) * arm_count) % arm_count
            arm_base = (2.0 * math.pi * sector) / arm_count
            theta = arm_base + spin_dir * winding_k * math.log1p(spiral_log_c * r_arm) + (q1 - 0.5) * 0.14
            z_sc = disk_r * (0.032 + 0.09 * math.exp(-4.0 * r_frac * r_frac)) * 0.62
        else:
            theta = phi + (q1 - 0.5) * 0.25
            z_sc = disk_r * (0.032 + 0.09 * math.exp(-4.0 * r_frac * r_frac)) * 0.65

        lx = disk_r * r_frac * math.cos(theta)
        ly = disk_r * r_frac * math.sin(theta)
        lz = z_sc * ((q2 + q3 - 1.0) * 0.9)
        wx = cx + lx * pu[0] + ly * pv[0] + lz * pn[0]
        wy = cy + lx * pu[1] + ly * pv[1] + lz * pn[1]
        wz = cz + lx * pu[2] + ly * pv[2] + lz * pn[2]

    return (
        round(max(-1.16, min(1.16, wx)), 3),
        round(max(-1.16, min(1.16, wy)), 3),
        round(max(-1.16, min(1.16, wz)), 3),
    )


def build_constellation_links(
    *,
    n: int,
    cluster_ids: list[int],
    knn_idx: Any,
    knn_sim: Any,
    z_proj: Any = None,
    max_links: int = 7500,
    max_bridges: int = MAX_INTER_GALAXY_BRIDGES,
    max_strands_per_pair: int = MAX_STRANDS_PER_CLUSTER_PAIR,
) -> list[list[Any]]:
    """Build quality-sorted, span-balanced intra-galaxy spanning backbone + multi-strand bridges.

    Guarantees:
    1. Inter-galaxy semantic bridges emit up to ``max_strands_per_pair`` (default 3)
       high-similarity strands per cluster pair, up to ``max_bridges`` (default 120),
       strictly sorted descending by real cosine similarity.
    2. Intra-galaxy filaments allocate proportional budget per cluster so NO galaxy
       is ever starved by arbitrary index truncation, prioritizing a Kruskal
       maximum-similarity spanning backbone first and degree-balanced top-similarity
       filaments second.
    """
    if n <= 1 or knn_idx is None or not hasattr(knn_idx, "shape") or int(knn_idx.shape[1]) == 0:
        return []

    link_cap = min(max(1, int(max_links)), n * 3)
    k_total = int(knn_idx.shape[1])
    seen_pairs: set[tuple[int, int]] = set()

    members_by_cid: dict[int, list[int]] = defaultdict(list)
    for idx, cid in enumerate(cluster_ids):
        members_by_cid[int(cid)].append(idx)
    cids = sorted(members_by_cid.keys())

    # ------------------------------------------------------------------
    # Phase 1: Guaranteed Zero-Isolated-Cluster Inter-Galaxy Bridges (MST + Secondary)
    # ------------------------------------------------------------------
    non_singleton_cids = [c for c in cids if len(members_by_cid[c]) >= 2]
    non_singleton_set = set(non_singleton_cids)
    min_mst_edges = max(0, len(non_singleton_cids) - 1)
    bridge_budget = max(min_mst_edges, min(int(max_bridges), max(24, link_cap // 3)))
    pair_candidates: dict[tuple[int, int], dict[tuple[int, int], float]] = defaultdict(dict)
    fallback_knn_best: dict[tuple[int, int], tuple[float, int, int]] = {}

    # 1A. Collect real cross-cluster edges from full kNN neighborhood
    k_bridge_scan = min(k_total, 10)
    idx_all = knn_idx[:, :k_bridge_scan].tolist()
    sim_all = knn_sim[:, :k_bridge_scan].tolist()
    for i in range(n):
        ca = int(cluster_ids[i])
        for j, s in zip(idx_all[i], sim_all[i]):
            if i == j:
                continue
            cb = int(cluster_ids[j])
            if ca == cb:
                continue
            cp = (ca, cb) if ca < cb else (cb, ca)
            edge_key = (i, j) if i < j else (j, i)
            sf = float(s)
            prev_fb = fallback_knn_best.get(cp)
            if prev_fb is None or sf > prev_fb[0]:
                fallback_knn_best[cp] = (sf, edge_key[0], edge_key[1])
            if sf < 0.22:
                continue
            prev_s = pair_candidates[cp].get(edge_key)
            if prev_s is None or sf > prev_s:
                pair_candidates[cp][edge_key] = sf

    # 1B. Direct 24D cross-cluster boundary cosine check + guaranteed nearest-neighbor fallback
    #     (even if c_cos < 0.14) so ZERO peripheral/globular clusters ever float disconnected!
    np = _numpy()
    if np is not None and z_proj is not None and len(cids) >= 2:
        z_norms = np.linalg.norm(z_proj, axis=1, keepdims=True)
        z_norms = np.where(z_norms > 1e-6, z_norms, 1.0)
        z_norm = np.ascontiguousarray(z_proj / z_norms, dtype=np.float32)

        num_c = len(cids)
        cid_to_pos = {cid: pos for pos, cid in enumerate(cids)}
        c_z = np.zeros((num_c, z_norm.shape[1]), dtype=np.float32)
        c_arrs: list[Any] = []
        for pos, cid in enumerate(cids):
            arr = np.asarray(members_by_cid[cid], dtype=np.int32)
            c_arrs.append(arr)
            mu = z_norm[arr].mean(axis=0)
            mn = float(np.linalg.norm(mu))
            c_z[pos] = (mu / mn) if mn > 1e-6 else mu

        # Single fast matmul (N, D) @ (D, C) -> boundary alignment of every star to every galaxy
        star_to_cluster = z_norm @ c_z.T
        c_cos = c_z @ c_z.T

        def _collect_boundary_pair(a: int, b: int, *, min_sim: float, max_found: int) -> None:
            arr_a = c_arrs[a]
            arr_b = c_arrs[b]
            k_a = min(18, len(arr_a))
            k_b = min(18, len(arr_b))
            scores_a = star_to_cluster[arr_a, b]
            scores_b = star_to_cluster[arr_b, a]
            top_a_local = np.argpartition(-scores_a, k_a - 1)[:k_a] if len(arr_a) > k_a else np.arange(len(arr_a))
            top_b_local = np.argpartition(-scores_b, k_b - 1)[:k_b] if len(arr_b) > k_b else np.arange(len(arr_b))
            nodes_a = arr_a[top_a_local]
            nodes_b = arr_b[top_b_local]

            sub_sim = z_norm[nodes_a] @ z_norm[nodes_b].T
            flat_order = np.argsort(-sub_sim.ravel())
            ca, cb = cids[a], cids[b]
            cp = (ca, cb) if ca < cb else (cb, ca)
            bucket = pair_candidates[cp]
            found = 0
            for flat_i in flat_order.tolist():
                ra = flat_i // k_b
                rb = flat_i % k_b
                sf = float(sub_sim[ra, rb])
                if sf < min_sim:
                    if found == 0 and min_sim <= -1.0:
                        sf = max(0.05, sf)
                    else:
                        break
                u_node = int(nodes_a[ra])
                v_node = int(nodes_b[rb])
                edge_key = (u_node, v_node) if u_node < v_node else (v_node, u_node)
                eff_sf = max(0.05, sf) if min_sim <= -1.0 else sf
                prev_s = bucket.get(edge_key)
                if prev_s is None or eff_sf > prev_s:
                    bucket[edge_key] = eff_sf
                found += 1
                if found >= max_found:
                    break

        # Rank cluster pairs by centroid similarity and inspect up to top 90 related pairs
        rel_pairs: list[tuple[float, int, int]] = []
        for a in range(num_c):
            for b in range(a + 1, num_c):
                cp = (cids[a], cids[b])
                if len(pair_candidates.get(cp, ())) >= max_strands_per_pair:
                    continue
                sim_ab = float(c_cos[a, b])
                if sim_ab >= 0.14:
                    rel_pairs.append((sim_ab, a, b))
        rel_pairs.sort(key=lambda item: -item[0])

        for _sim_ab, a, b in rel_pairs[:90]:
            _collect_boundary_pair(a, b, min_sim=0.22, max_found=max_strands_per_pair * 3)

        # Nearest-neighbor fallback for every non-singleton cluster & any disconnected component
        if len(non_singleton_cids) >= 2:
            comp_parent: dict[int, int] = {c: c for c in non_singleton_cids}

            def _cfind_pre(x: int) -> int:
                while comp_parent[x] != x:
                    comp_parent[x] = comp_parent[comp_parent[x]]
                    x = comp_parent[x]
                return x

            for ca, cb in list(pair_candidates.keys()):
                if ca in non_singleton_set and cb in non_singleton_set and pair_candidates[(ca, cb)]:
                    ra, rb = _cfind_pre(ca), _cfind_pre(cb)
                    if ra != rb:
                        comp_parent[ra] = rb

            # Repeatedly connect the two closest disconnected components by centroid cosine
            while len({_cfind_pre(c) for c in non_singleton_cids}) > 1:
                best_cross: tuple[float, int, int] | None = None
                for i_a in range(len(non_singleton_cids)):
                    ca = non_singleton_cids[i_a]
                    ra = _cfind_pre(ca)
                    pa = cid_to_pos[ca]
                    for i_b in range(i_a + 1, len(non_singleton_cids)):
                        cb = non_singleton_cids[i_b]
                        if ra == _cfind_pre(cb):
                            continue
                        sim_ab = float(c_cos[pa, cid_to_pos[cb]])
                        if best_cross is None or sim_ab > best_cross[0]:
                            best_cross = (sim_ab, ca, cb)
                if best_cross is None:
                    break
                _s_ab, ca, cb = best_cross
                _collect_boundary_pair(cid_to_pos[ca], cid_to_pos[cb], min_sim=-2.0, max_found=1)
                comp_parent[_cfind_pre(ca)] = _cfind_pre(cb)

    # Pure-kNN fallback when z_proj is omitted: still guarantee 100% non-singleton cluster connectivity
    if len(non_singleton_cids) >= 2:
        fb_parent: dict[int, int] = {c: c for c in non_singleton_cids}

        def _cfind_fb(x: int) -> int:
            while fb_parent[x] != x:
                fb_parent[x] = fb_parent[fb_parent[x]]
                x = fb_parent[x]
            return x

        for ca, cb in list(pair_candidates.keys()):
            if ca in non_singleton_set and cb in non_singleton_set and pair_candidates[(ca, cb)]:
                ra, rb = _cfind_fb(ca), _cfind_fb(cb)
                if ra != rb:
                    fb_parent[ra] = rb

        if len({_cfind_fb(c) for c in non_singleton_cids}) > 1:
            fb_ranked = sorted(
                (
                    (val[0], cp[0], cp[1], val[1], val[2])
                    for cp, val in fallback_knn_best.items()
                    if cp[0] in non_singleton_set and cp[1] in non_singleton_set
                ),
                key=lambda item: (-item[0], item[3], item[4]),
            )
            for sf, ca, cb, u_node, v_node in fb_ranked:
                ra, rb = _cfind_fb(ca), _cfind_fb(cb)
                if ra != rb:
                    cp = (ca, cb) if ca < cb else (cb, ca)
                    pair_candidates[cp][(u_node, v_node)] = max(0.05, sf)
                    fb_parent[ra] = rb
            # Ultimate deterministic guard if clusters had 0 cross-kNN entries at all
            anchor_c = non_singleton_cids[0]
            for c_other in non_singleton_cids[1:]:
                ra, rb = _cfind_fb(anchor_c), _cfind_fb(c_other)
                if ra != rb:
                    cp = (anchor_c, c_other) if anchor_c < c_other else (c_other, anchor_c)
                    u_node = members_by_cid[anchor_c][0]
                    v_node = members_by_cid[c_other][0]
                    edge_key = (u_node, v_node) if u_node < v_node else (v_node, u_node)
                    pair_candidates[cp][edge_key] = 0.10
                    fb_parent[ra] = rb

    # Pick up to max_strands_per_pair distinct-endpoint strands per cluster pair
    pair_picked: dict[tuple[int, int], list[tuple[float, int, int]]] = {}
    for cp, edge_map in pair_candidates.items():
        if not edge_map:
            continue
        ranked_edges = sorted(
            ((sf, uv[0], uv[1]) for uv, sf in edge_map.items()),
            key=lambda x: (-x[0], x[1], x[2]),
        )
        picked_for_pair: list[tuple[float, int, int]] = []
        used_endpoints: set[int] = set()
        deferred: list[tuple[float, int, int]] = []
        for item in ranked_edges:
            _sf, u, v = item
            if u not in used_endpoints and v not in used_endpoints:
                picked_for_pair.append(item)
                used_endpoints.add(u)
                used_endpoints.add(v)
                if len(picked_for_pair) >= max_strands_per_pair:
                    break
            else:
                deferred.append(item)
        if len(picked_for_pair) < max_strands_per_pair and deferred:
            picked_for_pair.extend(deferred[: max_strands_per_pair - len(picked_for_pair)])
        if picked_for_pair:
            pair_picked[cp] = picked_for_pair

    # Pass 1: Kruskal MST across all non-singleton clusters (guarantees >= 1 strongest bridge per cluster!)
    mst_parent: dict[int, int] = {c: c for c in non_singleton_cids}

    def _cfind_mst(x: int) -> int:
        while mst_parent[x] != x:
            mst_parent[x] = mst_parent[mst_parent[x]]
            x = mst_parent[x]
        return x

    mst_cands: list[tuple[float, int, int, int, int]] = []
    for (ca, cb), strands in pair_picked.items():
        if ca in non_singleton_set and cb in non_singleton_set:
            sf, u, v = strands[0]
            mst_cands.append((sf, u, v, ca, cb))
    mst_cands.sort(key=lambda x: (-x[0], x[1], x[2]))

    chosen_bridges: list[tuple[float, int, int]] = []
    used_bridge_edges: set[tuple[int, int]] = set()
    for sf, u, v, ca, cb in mst_cands:
        ra, rb = _cfind_mst(ca), _cfind_mst(cb)
        if ra != rb:
            mst_parent[ra] = rb
            ek = (u, v) if u < v else (v, u)
            used_bridge_edges.add(ek)
            chosen_bridges.append((sf, ek[0], ek[1]))

    # Pass 2: Fill remaining clean budget (~56-72) with top secondary bridges (1-2 strands/pair)
    secondary_cands: list[tuple[float, int, int]] = []
    for _cp, strands in pair_picked.items():
        for sf, u, v in strands:
            ek = (u, v) if u < v else (v, u)
            if ek in used_bridge_edges:
                continue
            secondary_cands.append((sf, ek[0], ek[1]))
    secondary_cands.sort(key=lambda x: (-x[0], x[1], x[2]))

    for sf, u, v in secondary_cands:
        if len(chosen_bridges) >= bridge_budget:
            break
        ek = (u, v) if u < v else (v, u)
        if ek in used_bridge_edges:
            continue
        used_bridge_edges.add(ek)
        chosen_bridges.append((sf, ek[0], ek[1]))

    chosen_bridges.sort(key=lambda x: (-x[0], x[1], x[2]))
    bridge_links: list[list[Any]] = []
    for sf, u, v in chosen_bridges:
        pair = (u, v) if u < v else (v, u)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        bridge_links.append([pair[0], pair[1], round(sf, 3)])

    # ------------------------------------------------------------------
    # Phase 2: Intra-galaxy spanning backbone + degree-balanced top-similarity filaments
    # ------------------------------------------------------------------
    intra_cap = max(0, link_cap - len(bridge_links))
    if intra_cap == 0:
        return bridge_links

    if not non_singleton_cids:
        return bridge_links

    total_non_singleton = sum(len(members_by_cid[c]) for c in non_singleton_cids)
    # Fair proportional per-cluster budget guarantees EVERY galaxy receives internal filaments
    quota_by_cid: dict[int, int] = {}
    allocated_sum = 0
    for cid in non_singleton_cids:
        m = len(members_by_cid[cid])
        q = max(min(m - 1, 2), int(round(intra_cap * (m / float(total_non_singleton)))))
        q = min(q, m * 3)
        quota_by_cid[cid] = q
        allocated_sum += q

    # Normalize quotas cleanly to stay strictly <= intra_cap
    if allocated_sum > intra_cap:
        scale_q = intra_cap / float(allocated_sum)
        for cid in non_singleton_cids:
            m = len(members_by_cid[cid])
            quota_by_cid[cid] = max(1, min(m * 3, int(math.floor(quota_by_cid[cid] * scale_q))))

    k_intra = min(k_total, 6)
    idx_intra = knn_idx[:, :k_intra].tolist()
    sim_intra = knn_sim[:, :k_intra].tolist()

    intra_by_cid: dict[int, dict[tuple[int, int], float]] = defaultdict(dict)
    for i in range(n):
        ca = int(cluster_ids[i])
        if len(members_by_cid[ca]) < 2:
            continue
        bucket = intra_by_cid[ca]
        added_any = False
        best_same: tuple[float, int] | None = None
        for slot, (j, s) in enumerate(zip(idx_intra[i], sim_intra[i])):
            if i == j or int(cluster_ids[j]) != ca:
                continue
            sf = float(s)
            if best_same is None or sf > best_same[0]:
                best_same = (sf, j)
            min_thr = 0.24 if slot < 2 else (0.34 if slot < 4 else 0.44)
            if sf >= min_thr:
                pair = (i, j) if i < j else (j, i)
                prev_s = bucket.get(pair)
                if prev_s is None or sf > prev_s:
                    bucket[pair] = sf
                added_any = True
        if not added_any and best_same is not None and best_same[0] >= 0.12:
            sf, j = best_same
            pair = (i, j) if i < j else (j, i)
            prev_s = bucket.get(pair)
            if prev_s is None or sf > prev_s:
                bucket[pair] = sf

    intra_backbone: list[tuple[float, int, int]] = []
    intra_extra: list[tuple[float, int, int]] = []

    for cid in non_singleton_cids:
        quota = quota_by_cid.get(cid, 0)
        if quota <= 0:
            continue
        edge_map = intra_by_cid.get(cid)
        if not edge_map:
            continue
        ranked = sorted(
            ((sf, uv[0], uv[1]) for uv, sf in edge_map.items()),
            key=lambda x: (-x[0], x[1], x[2]),
        )

        # Kruskal Maximum-Similarity Spanning Forest (connected constellation backbone!)
        parent: dict[int, int] = {node: node for node in members_by_cid[cid]}

        def _find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        deg: Counter[int] = Counter()
        picked_c: list[tuple[float, int, int]] = []
        remainder: list[tuple[float, int, int]] = []
        for item in ranked:
            sf, u, v = item
            ru, rv = _find(u), _find(v)
            if ru != rv and len(picked_c) < quota:
                parent[ru] = rv
                picked_c.append(item)
                deg[u] += 1
                deg[v] += 1
            else:
                remainder.append(item)

        intra_backbone.extend(picked_c)

        # Fill remaining cluster quota with degree-balanced top-similarity filaments
        rem_slots = quota - len(picked_c)
        if rem_slots > 0 and remainder:
            soft_deg_cap = 4
            spill: list[tuple[float, int, int]] = []
            added_extra = 0
            for item in remainder:
                if added_extra >= rem_slots:
                    break
                sf, u, v = item
                if deg[u] < soft_deg_cap and deg[v] < soft_deg_cap:
                    intra_extra.append(item)
                    deg[u] += 1
                    deg[v] += 1
                    added_extra += 1
                else:
                    spill.append(item)
            if added_extra < rem_slots and spill:
                for item in spill[: rem_slots - added_extra]:
                    intra_extra.append(item)

    # Sort each tier descending by real similarity and combine within link_cap:
    # bridges first (guarantees inter-galaxy bridges survive any downstream slice),
    # followed by intra-galaxy spanning backbone, followed by top-similarity filaments.
    intra_backbone.sort(key=lambda x: (-x[0], x[1], x[2]))
    intra_extra.sort(key=lambda x: (-x[0], x[1], x[2]))

    out_links: list[list[Any]] = list(bridge_links)
    for bucket_list in (intra_backbone, intra_extra):
        for sf, u, v in bucket_list:
            if len(out_links) >= link_cap:
                break
            pair = (u, v) if u < v else (v, u)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            out_links.append([pair[0], pair[1], round(sf, 3)])
        if len(out_links) >= link_cap:
            break

    return out_links


def layout_graph_spiral_constellations_3d(
    *,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    by_cid: dict[int, list[dict[str, Any]]],
) -> dict[int, dict[str, Any]]:
    """Arrange Knowledge Graph communities as tilted 3D logarithmic spiral galaxies inside 16:9 widescreen.

    Preserves:
    - 16:9 widescreen horizontal spread (|x| <= 1.36, |y| <= 0.84, |z| <= 0.54, span_x > 1.15 * span_y);
    - Hub-and-filament barycentric proximity (multi-hub memories anchor between their connected hubs);
    - True thin-disk tilted logarithmic spiral geometry per community + compact globular islands for
      tiny/orphan communities, returning synchronized per-community geometry metadata.
    """
    if not nodes:
        return {}

    cids = sorted(by_cid.keys(), key=lambda c: (-len(by_cid[c]), c))
    num_c = len(cids)
    cid_to_pos = {cid: pos for pos, cid in enumerate(cids)}
    max_members = max(len(by_cid[c]) for c in cids)

    # Cross-community edge affinity
    comm_edges: dict[tuple[int, int], float] = defaultdict(float)
    comm_bridge_deg: Counter[int] = Counter()
    node_comm = {n["id"]: int(n.get("community", 0)) for n in nodes}
    for e in edges:
        ca = node_comm.get(e["source"])
        cb = node_comm.get(e["target"])
        if ca is None or cb is None or ca == cb:
            continue
        pair = (ca, cb) if ca < cb else (cb, ca)
        comm_edges[pair] += min(5.0, float(e.get("weight") or 1.0))
        comm_bridge_deg[ca] += 1
        comm_bridge_deg[cb] += 1

    # Select morphology & orthonormal inclination frame for each graph community
    c_morph: dict[int, str] = {}
    c_arms: dict[int, int] = {}
    c_winding: dict[int, float] = {}
    c_spin_dir: dict[int, int] = {}
    c_frame: dict[int, tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] = {}
    c_rad: dict[int, float] = {}

    for pos, cid in enumerate(cids):
        m = len(by_cid[cid])
        morph, arm_count, winding_k, spin_dir = select_galaxy_morphology(
            rank_pos=pos,
            cid=cid,
            member_count=m,
            max_cluster_size=max_members,
            num_clusters=num_c,
            anisotropy=1.15,
            cohesion=0.66,
            bridge_degree=int(comm_bridge_deg.get(cid, 0)),
        )
        c_morph[cid] = morph
        c_arms[cid] = arm_count
        c_winding[cid] = winding_k
        c_spin_dir[cid] = spin_dir
        c_frame[cid] = build_galaxy_frame(rank_pos=pos, cid=cid, morphology=morph)

        size_ratio = math.sqrt(m / max(1.0, float(max_members)))
        if num_c == 1:
            c_rad[cid] = 0.68
        elif morph == "globular_cluster":
            c_rad[cid] = 0.065 + 0.035 * min(1.0, math.sqrt(m / 8.0))
        else:
            c_rad[cid] = 0.16 + 0.20 * size_ratio

    # Stage 1: Macro community placement inside 16:9 widescreen ellipse
    ellipse_rx = 1.12
    ellipse_ry = 0.62
    golden_angle = math.pi * (3.0 - math.sqrt(5.0))
    major_anchors = (
        (-0.46, 0.04, 0.05),
        (0.50, -0.05, -0.05),
        (0.02, 0.36, 0.10),
        (-0.84, -0.28, -0.08),
        (0.82, 0.28, 0.07),
    )

    c_pos: list[list[float]] = []
    major_indices: list[int] = []
    glob_indices: list[int] = []
    for pos, cid in enumerate(cids):
        if c_morph[cid] == "globular_cluster" and num_c >= 3:
            glob_indices.append(pos)
            c_pos.append([0.0, 0.0, 0.0])
        else:
            li = len(major_indices)
            major_indices.append(pos)
            if num_c == 1:
                c_pos.append([0.0, 0.0, 0.0])
            elif li < len(major_anchors) and num_c >= 3:
                ax, ay, az = major_anchors[li]
                c_pos.append([ax, ay, az])
            else:
                angle = golden_angle * (li + 1) + 0.35
                frac = math.sqrt((li + 0.5) / max(1.0, float(num_c)))
                rx = (0.44 + 0.60 * frac) * (ellipse_rx / 1.05)
                ry = (0.30 + 0.32 * frac) * (ellipse_ry / 0.62)
                z_wave = 0.18 * math.sin(angle * 1.7 + li * 0.6)
                c_pos.append([rx * math.cos(angle), ry * math.sin(angle), z_wave])

    # Relax major community centers cleanly inside 16:9 widescreen
    if len(major_indices) >= 2:
        for step in range(40):
            lr = 0.22 * (1.0 - 0.65 * (step / 40.0))
            forces = [[0.0, 0.0, 0.0] for _ in range(num_c)]
            for ia in range(len(major_indices)):
                a = major_indices[ia]
                ca = cids[a]
                for ib in range(ia + 1, len(major_indices)):
                    b = major_indices[ib]
                    cb = cids[b]
                    dx = c_pos[a][0] - c_pos[b][0]
                    dy = c_pos[a][1] - c_pos[b][1]
                    dz = c_pos[a][2] - c_pos[b][2]
                    dist = math.sqrt(dx * dx + dy * dy + dz * dz) + 1e-5
                    ux, uy, uz = dx / dist, dy / dist, dz / dist
                    min_sep = (c_rad[ca] + c_rad[cb]) * 1.38 + 0.12
                    if dist < min_sep:
                        push = (min_sep - dist) * 1.15
                        forces[a][0] += ux * push * 1.22
                        forces[a][1] += uy * push * 0.82
                        forces[a][2] += uz * push * 0.55
                        forces[b][0] -= ux * push * 1.22
                        forces[b][1] -= uy * push * 0.82
                        forces[b][2] -= uz * push * 0.55
                    else:
                        pair = (ca, cb) if ca < cb else (cb, ca)
                        aff = comm_edges.get(pair, 0.0)
                        if aff > 0.0:
                            pull = min(0.30, 0.045 * math.log1p(aff)) * (dist - min_sep)
                            forces[a][0] -= ux * pull
                            forces[a][1] -= uy * pull
                            forces[a][2] -= uz * pull * 0.55
                            forces[b][0] += ux * pull
                            forces[b][1] += uy * pull
                            forces[b][2] += uz * pull * 0.55
            for a in major_indices:
                ex = c_pos[a][0] / ellipse_rx
                ey = c_pos[a][1] / ellipse_ry
                er = math.sqrt(ex * ex + ey * ey)
                if er > 0.92:
                    excess = (er - 0.92) * 0.95
                    forces[a][0] -= (ex / er) * excess * ellipse_rx
                    forces[a][1] -= (ey / er) * excess * ellipse_ry
                c_pos[a][0] += max(-0.12, min(0.12, forces[a][0] * lr))
                c_pos[a][1] += max(-0.08, min(0.08, forces[a][1] * lr))
                c_pos[a][2] += max(-0.06, min(0.06, forces[a][2] * lr))
                c_pos[a][2] = max(-0.26, min(0.26, c_pos[a][2]))

    # Ground globular/orphan graph communities in a compact widescreen pocket
    if glob_indices:
        pocket = (0.0, -0.44, 0.08)
        for gi, pos in enumerate(glob_indices):
            ang = golden_angle * gi + 0.4
            r_off = 0.0 if gi == 0 else (0.10 + 0.045 * math.sqrt(float(gi)))
            c_pos[pos] = [
                max(-0.92, min(0.92, pocket[0] + r_off * math.cos(ang) * 1.25)),
                max(-0.56, min(0.56, pocket[1] + r_off * math.sin(ang) * 0.72)),
                max(-0.22, min(0.22, pocket[2] + 0.04 * math.sin(ang * 1.5))),
            ]

    # Partition structural hubs vs memory/cue dust
    dust_types = {"memory", "cue"}
    hub_nodes: list[dict[str, Any]] = []
    dust_nodes: list[dict[str, Any]] = []
    hub_ids: set[str] = set()
    for node in nodes:
        if node.get("node_type") in dust_types:
            dust_nodes.append(node)
        else:
            hub_nodes.append(node)
            hub_ids.add(node["id"])

    # Stage 2A: Place structural hubs in the central bulge & inner spiral arms of each tilted galaxy
    hubs_by_cid: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for node in hub_nodes:
        hubs_by_cid[int(node.get("community", 0))].append(node)

    type_rank = {"bot": 0, "person": 1, "group": 2, "window": 3, "topic": 4, "fact": 5}
    for cid in cids:
        members = hubs_by_cid.get(cid) or []
        if not members:
            continue
        members.sort(
            key=lambda x: (
                type_rank.get(str(x.get("node_type") or ""), 6),
                -float(x.get("person_weight") or 0),
                -int(x.get("degree") or 0),
                x["id"],
            )
        )
        cx, cy, cz = c_pos[cid_to_pos[cid]]
        rad = c_rad[cid]
        morph = c_morph[cid]
        arm_count = max(1, c_arms[cid])
        winding_k = c_winding[cid]
        spin_dir = c_spin_dir[cid]
        pu, pv, pn = c_frame[cid]
        m = len(members)
        for idx, node in enumerate(members):
            if m == 1:
                node["x"], node["y"], node["z"] = round(cx, 4), round(cy, 4), round(cz, 4)
                continue
            t = idx / max(1, m - 1)
            q0, q1, q2, _q3 = _deterministic_quad(node["id"])
            if idx == 0 and node.get("node_type") == "bot":
                lx = ly = lz = 0.0
            elif morph == "globular_cluster":
                fy = 1.0 - (2.0 * (idx + 0.5) / m)
                fr = math.sqrt(max(0.0, 1.0 - fy * fy))
                fth = golden_angle * idx + cid * 0.7
                rn = rad * (t ** 1.2)
                lx, ly, lz = rn * fr * math.cos(fth), rn * fr * math.sin(fth), rn * fy * 0.82
            else:
                r_norm = 0.14 + 0.64 * (t ** 0.85)
                if winding_k > 0.1:
                    arm_i = idx % arm_count
                    arm_base = (2.0 * math.pi * arm_i) / arm_count
                    th = arm_base + spin_dir * (winding_k * 0.65) * math.log1p(SPIRAL_LOG_C * t) + (q0 - 0.5) * 0.25
                else:
                    th = golden_angle * (idx + 1) + cid * 0.89 + (q0 - 0.5) * 0.22
                z_sc = rad * (0.032 + 0.09 * math.exp(-4.0 * r_norm * r_norm))
                lx = rad * r_norm * math.cos(th)
                ly = rad * r_norm * math.sin(th)
                lz = z_sc * (q1 * 2.0 - 1.0) * 0.85
            node["x"] = round(cx + lx * pu[0] + ly * pv[0] + lz * pn[0], 4)
            node["y"] = round(cy + lx * pu[1] + ly * pv[1] + lz * pn[1], 4)
            node["z"] = round(cz + lx * pu[2] + ly * pv[2] + lz * pn[2], 4)

    # Stage 2B: Gentle in-plane hub separation + spring attraction
    n_hubs = len(hub_nodes)
    if 2 <= n_hubs <= 1400:
        h_pos = [[float(n.get("x", 0.0)), float(n.get("y", 0.0)), float(n.get("z", 0.0))] for n in hub_nodes]
        h_id_to_i = {n["id"]: i for i, n in enumerate(hub_nodes)}
        h_adj: list[list[tuple[int, float]]] = [[] for _ in range(n_hubs)]
        for e in edges:
            u = h_id_to_i.get(e["source"])
            v = h_id_to_i.get(e["target"])
            if u is None or v is None or u == v:
                continue
            w = min(4.0, float(e.get("weight") or 1.0))
            h_adj[u].append((v, w))
            h_adj[v].append((u, w))

        k_sep = max(0.075, min(0.18, 1.35 / math.sqrt(max(4, n_hubs))))
        steps = 12 if n_hubs <= 450 else 8
        for step in range(steps):
            lr = 0.20 * (1.0 - 0.65 * (step / max(1, steps)))
            disp = [[0.0, 0.0, 0.0] for _ in range(n_hubs)]
            for i in range(n_hubs):
                nbrs = h_adj[i]
                if not nbrs:
                    continue
                px, py, pz = h_pos[i]
                for j, w in nbrs:
                    dx = h_pos[j][0] - px
                    dy = h_pos[j][1] - py
                    dz = h_pos[j][2] - pz
                    dist = math.sqrt(dx * dx + dy * dy + dz * dz) + 1e-5
                    same_c = hub_nodes[i].get("community") == hub_nodes[j].get("community")
                    target_len = k_sep * (1.40 if same_c else 2.8)
                    if dist > target_len:
                        pull = (dist - target_len) * (0.11 if same_c else 0.035) * (0.7 + 0.14 * w)
                        disp[i][0] += (dx / dist) * pull
                        disp[i][1] += (dy / dist) * pull
                        disp[i][2] += (dz / dist) * pull * 0.45

            rep_radius = k_sep * 2.4
            rep_rad_sq = rep_radius * rep_radius
            stride = 1 if n_hubs <= 420 else max(1, n_hubs // 300)
            for i in range(n_hubs):
                px, py, pz = h_pos[i]
                is_hero_i = hub_nodes[i].get("node_type") in ("bot", "person")
                for j in range(i + 1, n_hubs, stride):
                    dx = px - h_pos[j][0]
                    dy = py - h_pos[j][1]
                    dz = pz - h_pos[j][2]
                    d2 = dx * dx + dy * dy + dz * dz
                    if d2 >= rep_rad_sq:
                        continue
                    dist = math.sqrt(d2) + 1e-4
                    hero_boost = 1.35 if (is_hero_i and hub_nodes[j].get("node_type") in ("bot", "person")) else 1.0
                    push = ((rep_radius - dist) / rep_radius) * k_sep * 0.62 * hero_boost
                    ux, uy, uz = dx / dist, dy / dist, dz / dist
                    disp[i][0] += ux * push
                    disp[i][1] += uy * push
                    disp[i][2] += uz * push * 0.35
                    disp[j][0] -= ux * push
                    disp[j][1] -= uy * push
                    disp[j][2] -= uz * push * 0.35

            # Project hub nudges onto each hub's community disk plane so galaxies stay crisp!
            for i in range(n_hubs):
                cid = int(hub_nodes[i].get("community", 0))
                if c_morph.get(cid) != "globular_cluster":
                    pn = c_frame[cid][2]
                    dn = disp[i][0] * pn[0] + disp[i][1] * pn[1] + disp[i][2] * pn[2]
                    disp[i][0] -= dn * pn[0]
                    disp[i][1] -= dn * pn[1]
                    disp[i][2] -= dn * pn[2]
                h_pos[i][0] += max(-0.08, min(0.08, disp[i][0] * lr))
                h_pos[i][1] += max(-0.07, min(0.07, disp[i][1] * lr))
                h_pos[i][2] += max(-0.05, min(0.05, disp[i][2] * lr))

        for i, node in enumerate(hub_nodes):
            node["x"] = round(h_pos[i][0], 4)
            node["y"] = round(h_pos[i][1], 4)
            node["z"] = round(h_pos[i][2], 4)

    # Stage 3: Thin-disk spiral arm & hub-filament placement for memory/cue dust
    if dust_nodes:
        hub_coords: dict[str, tuple[float, float, float]] = {
            n["id"]: (float(n.get("x", 0.0)), float(n.get("y", 0.0)), float(n.get("z", 0.0)))
            for n in hub_nodes
        }
        dust_links: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for e in edges:
            src, dst = e["source"], e["target"]
            w = min(4.0, float(e.get("weight") or 1.0))
            if src in hub_ids and dst not in hub_ids:
                dust_links[dst].append((src, w))
            elif dst in hub_ids and src not in hub_ids:
                dust_links[src].append((dst, w))

        # Group dust by community for clean monotonic spiral-arm indexing
        dust_by_cid: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for node in dust_nodes:
            dust_by_cid[int(node.get("community", 0))].append(node)

        for cid, d_members in dust_by_cid.items():
            d_members.sort(key=lambda x: (-int(x.get("degree") or 0), x["id"]))
            cx, cy, cz = c_pos[cid_to_pos.get(cid, 0)]
            rad = c_rad.get(cid, 0.24)
            morph = c_morph.get(cid, "spiral_2arm")
            arm_count = max(1, c_arms.get(cid, 2))
            winding_k = c_winding.get(cid, 3.1)
            spin_dir = c_spin_dir.get(cid, 1)
            pu, pv, pn = c_frame.get(cid, build_galaxy_frame(rank_pos=0, cid=cid, morphology=morph))
            md = len(d_members)

            for idx, node in enumerate(d_members):
                nid = node["id"]
                q0, q1, q2, q3 = _deterministic_quad(nid)
                z_u = max(-1.4, min(1.4, (q2 + q3 - 1.0) * 1.25))
                linked = dust_links.get(nid)
                if linked and len(linked) >= 2:
                    # Multi-hub memory: graceful slender thin-plane filament between connected hubs
                    w_sum = 0.0
                    bx = by = bz = 0.0
                    h0 = hub_coords[linked[0][0]]
                    h1 = hub_coords[linked[1][0]]
                    for hid, w in linked[:5]:
                        hx, hy, hz = hub_coords[hid]
                        bx += hx * w
                        by += hy * w
                        bz += hz * w
                        w_sum += w
                    bx /= max(1e-5, w_sum)
                    by /= max(1e-5, w_sum)
                    bz /= max(1e-5, w_sum)
                    # Project subtle spiral bow onto galaxy plane so filament stays thin-disk crisp
                    seg = (h1[0] - h0[0], h1[1] - h0[1], h1[2] - h0[2])
                    seg_len = math.sqrt(seg[0] * seg[0] + seg[1] * seg[1] + seg[2] * seg[2]) + 1e-4
                    seg_u = (seg[0] / seg_len, seg[1] / seg_len, seg[2] / seg_len)
                    perp_v = _norm3(_cross3(pn, seg_u))
                    along = (q0 - 0.5) * min(0.24, seg_len * 0.42)
                    perp = (q1 - 0.5) * min(0.11, max(0.030, seg_len * 0.20))
                    z_sc = rad * 0.048 * z_u
                    node["x"] = round(bx + seg_u[0] * along + perp_v[0] * perp + pn[0] * z_sc, 4)
                    node["y"] = round(by + seg_u[1] * along + perp_v[1] * perp + pn[1] * z_sc, 4)
                    node["z"] = round(bz + seg_u[2] * along + perp_v[2] * perp + pn[2] * z_sc, 4)
                elif linked:
                    # Single-hub memory: airy astronomical constellation arm in the community's tilted disk plane
                    hx, hy, hz = hub_coords[linked[0][0]]
                    r_arm = ((idx + 0.5) / max(1.0, float(md))) ** 0.85
                    r_local = max(0.08, min(0.28, rad * 0.72)) * (0.28 + 0.72 * math.sqrt(r_arm))
                    arm_base = (2.0 * math.pi * (idx % arm_count)) / arm_count
                    th = arm_base + spin_dir * max(2.6, winding_k) * math.log1p(SPIRAL_LOG_C * r_arm) + (q0 + q1 - 1.0) * 0.42
                    lx = r_local * math.cos(th)
                    ly = r_local * math.sin(th)
                    lz = (rad * (0.032 + 0.07 * math.exp(-4.0 * r_arm * r_arm))) * z_u * 0.55
                    node["x"] = round(hx + lx * pu[0] + ly * pv[0] + lz * pn[0], 4)
                    node["y"] = round(hy + lx * pu[1] + ly * pv[1] + lz * pn[1], 4)
                    node["z"] = round(hz + lx * pu[2] + ly * pv[2] + lz * pn[2], 4)
                else:
                    # Unlinked memory: airy logarithmic spiral arm of its host community galaxy
                    r_arm = ((idx + 0.5) / max(1.0, float(md))) ** 0.88
                    r_norm = 0.16 + 0.84 * r_arm
                    arm_base = (2.0 * math.pi * (idx % arm_count)) / arm_count
                    th = arm_base + spin_dir * max(2.6, winding_k) * math.log1p(SPIRAL_LOG_C * r_arm) + (q0 + q1 - 1.0) * 0.36
                    lx = rad * r_norm * math.cos(th)
                    ly = rad * r_norm * math.sin(th)
                    lz = (rad * (0.032 + 0.09 * math.exp(-4.0 * r_norm * r_norm))) * z_u * 0.62
                    node["x"] = round(cx + lx * pu[0] + ly * pv[0] + lz * pn[0], 4)
                    node["y"] = round(cy + lx * pu[1] + ly * pv[1] + lz * pn[1], 4)
                    node["z"] = round(cz + lx * pu[2] + ly * pv[2] + lz * pn[2], 4)

    # Stage 4: Gentle normalization inside 16:9 widescreen [-1.36, 1.36] x [-0.84, 0.84] x [-0.54, 0.54]
    n_total = len(nodes)
    sx_eff = sy_eff = sz_eff = 1.0
    mx = my = mz = 0.0
    if n_total >= 2:
        mx = sum(float(n.get("x", 0.0)) for n in nodes) / n_total
        my = sum(float(n.get("y", 0.0)) for n in nodes) / n_total
        mz = sum(float(n.get("z", 0.0)) for n in nodes) / n_total
        max_x = max(abs(float(n.get("x", 0.0)) - mx) for n in nodes)
        max_y = max(abs(float(n.get("y", 0.0)) - my) for n in nodes)
        max_z = max(abs(float(n.get("z", 0.0)) - mz) for n in nodes)

        # Prefer uniform isotropic scaling so tilted circular spiral disks stay circular,
        # while gently enforcing 16:9 widescreen bounds (|x| <= 1.36, |y| <= 0.84, |z| <= 0.54)
        uni_scale = min(
            (1.34 / max_x) if max_x > 1e-5 else 1.0,
            (0.82 / max_y) if max_y > 1e-5 else 1.0,
            (0.52 / max_z) if max_z > 0.52 else 1.0,
        )
        sx_eff = sy_eff = sz_eff = uni_scale
        raw_span_x = max(float(n.get("x", 0.0)) for n in nodes) - min(float(n.get("x", 0.0)) for n in nodes)
        raw_span_y = max(float(n.get("y", 0.0)) for n in nodes) - min(float(n.get("y", 0.0)) for n in nodes)
        if n_total >= 12 and raw_span_x > 1e-5 and raw_span_y > 1e-5 and (raw_span_x * sx_eff) < (raw_span_y * sy_eff * 1.24):
            # Ensure graceful 16:9 widescreen horizontal spread without clipping bounds
            target_sx = sy_eff * (1.28 * raw_span_y / raw_span_x)
            sx_eff = min(1.34 / max(max_x, 1e-5), target_sx)
            if (raw_span_x * sx_eff) < (raw_span_y * sy_eff * 1.22):
                sy_eff = min(sy_eff, (raw_span_x * sx_eff) / (1.24 * raw_span_y))

        for node in nodes:
            node["x"] = round((float(node.get("x", 0.0)) - mx) * sx_eff, 4)
            node["y"] = round((float(node.get("y", 0.0)) - my) * sy_eff, 4)
            node["z"] = round((float(node.get("z", 0.0)) - mz) * sz_eff, 4)

    # Synchronize per-community geometry metadata
    avg_scale = (sx_eff + sy_eff) * 0.5
    comm_meta: dict[int, dict[str, Any]] = {}
    for cid in cids:
        pu, pv, pn = c_frame[cid]
        morph = c_morph[cid]
        d_rad = max(0.05, c_rad[cid] * avg_scale)
        core_r = d_rad * (0.42 if morph == "globular_cluster" else 0.16)
        pos_c = c_pos[cid_to_pos[cid]]
        comm_meta[cid] = {
            "center": [
                round((pos_c[0] - mx) * sx_eff, 4),
                round((pos_c[1] - my) * sy_eff, 4),
                round((pos_c[2] - mz) * sz_eff, 4),
            ],
            "morphology": morph,
            "arm_count": int(c_arms[cid]),
            "winding_k": round(float(c_winding[cid]), 4),
            "spiral_log_c": round(float(SPIRAL_LOG_C), 4),
            "core_radius": round(core_r, 4),
            "disk_radius": round(d_rad, 4),
            "plane_u": [round(pu[0], 5), round(pu[1], 5), round(pu[2], 5)],
            "plane_v": [round(pv[0], 5), round(pv[1], 5), round(pv[2], 5)],
            "plane_normal": [round(pn[0], 5), round(pn[1], 5), round(pn[2], 5)],
            "spin_dir": int(c_spin_dir[cid]),
            "spin_speed": _compute_spin_speed(d_rad, morph),
        }

    return comm_meta
