"""Guardrailed 1-click Retrieval Auto-Tuner with <=1% degradation veto & rollback.

Provides an async backend service backing ``GET/POST /performance/auto-tune``:
  - Samples real user memories read-only from ``service.store`` (with a clear,
    explicit synthetic fallback when the store has too few memories), exercising
    real FTS5 + vector/SQ8 retrieval paths without mutating live memory data or
    access counts;
  - Tunes and persists ONLY real configuration keys declared in
    ``_conf_schema.json`` and consumed by ``core/service.py`` (plus SQ8 keys
    when the runtime and schema expose them), with zero dead/phantom keys;
  - Enforces a HARD ``<= 1.0%`` quality degradation veto (Recall@5, MRR, or
    composite quality score dropping >1.0% automatically vetoes & blocks apply);
  - Serializes concurrent ``probe``/``apply``/``rollback`` calls, offloads
    SQLite sampling and config disk persistence via ``asyncio.to_thread``, and
    preserves exact pre-tuning raw values (including ``0`` sentinels) on rollback.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import math
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .models import EntityRef, MemoryRecord, SessionContext, clean_text, memory_embedding_text_hash, new_id, utc_now

try:
    from .sq8_quantizer import TIER_SQ8_COARSE_TOP_K, normalize_sq8_mode
except ImportError:  # pragma: no cover - standalone fallback when sq8_quantizer module is absent
    TIER_SQ8_COARSE_TOP_K = {
        "eco": 64,
        "compat": 96,
        "balanced": 128,
        "turbo": 256,
    }

    def normalize_sq8_mode(value: Any, *, default: str = "auto") -> str:
        text = str(value or "").strip().lower()
        return text if text in {"off", "auto", "sq8_rerank"} else default


class AutoTunerBusyError(RuntimeError):
    """Raised when an auto-tune action is requested while another run is active."""


class _FallbackRanking:
    """Minimal Recall@K + MRR accumulator when offline recall_metrics is absent."""

    def __init__(self, *, k: int = 5) -> None:
        self.k = max(1, int(k or 5))
        self.recall: list[float] = []
        self.ranks: list[float] = []

    def add(self, relevant: set[str], ids: list[str]) -> None:
        if not relevant:
            return
        selected = ids[: self.k]
        self.recall.append(len(relevant.intersection(selected)) / len(relevant))
        first = next((n for n, mid in enumerate(selected, 1) if mid in relevant), 0)
        self.ranks.append(1.0 / first if first else 0.0)

    def report(self) -> dict[str, float]:
        n = len(self.recall)
        return {
            "recall": round(sum(self.recall) / n, 4) if n else 0.0,
            "mrr": round(sum(self.ranks) / n, 4) if n else 0.0,
        }


MAX_DEGRADATION_PCT = 1.0
VALID_TUNER_MODES = ("quick", "standard", "deep")

# Real retrieval_advanced keys declared in _conf_schema.json and consumed in core/service.py.
CORE_TUNABLE_KEYS: tuple[str, ...] = (
    "mmr_redundancy_weight",
    "scope_bonus_scale",
    "fts_candidate_limit",
    "materialize_candidate_limit",
    "dedupe_content_ratio",
)
SQ8_TUNABLE_KEYS: tuple[str, ...] = (
    "sq8_quantization_mode",
    "sq8_coarse_top_k",
)

_MODE_CONFIG: dict[str, dict[str, int]] = {
    "quick": {"trials": 4, "sample_limit": 6},
    "standard": {"trials": 10, "sample_limit": 12},
    "deep": {"trials": 18, "sample_limit": 20},
}

_SCHEMA_KEYS_CACHE: frozenset[str] | None = None
_MIN_REAL_STORE_CASES = 4
_QUERY_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,8}|[A-Za-z0-9][A-Za-z0-9_-]{2,24}")


def _declared_retrieval_advanced_keys() -> frozenset[str]:
    """Read declared keys under ``retrieval_advanced.items`` from ``_conf_schema.json``."""
    global _SCHEMA_KEYS_CACHE
    if _SCHEMA_KEYS_CACHE is not None:
        return _SCHEMA_KEYS_CACHE
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    keys: set[str] = set()
    try:
        data = json.loads(schema_path.read_text(encoding="utf-8"))
        ra_items = (data.get("retrieval_advanced") or {}).get("items") or {}
        if isinstance(ra_items, dict):
            keys.update(str(k) for k in ra_items.keys())
    except Exception:
        keys.update(CORE_TUNABLE_KEYS)
    _SCHEMA_KEYS_CACHE = frozenset(keys)
    return _SCHEMA_KEYS_CACHE


def _sq8_runtime_supported() -> bool:
    """Return True only when both schema and RetrievalEngine support SQ8 parameters."""
    from .retrieval import RetrievalEngine

    schema_keys = _declared_retrieval_advanced_keys()
    init_params = inspect.signature(RetrievalEngine.__init__).parameters
    return (
        "sq8_quantization_mode" in schema_keys
        and "sq8_coarse_top_k" in schema_keys
        and "sq8_quantization_mode" in init_params
        and "sq8_coarse_top_k" in init_params
    )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(float(ordered[idx]), 2)


def _effective_sq8_coarse_k(raw_coarse: Any, tier: str) -> int:
    try:
        val = int(raw_coarse)
    except (TypeError, ValueError):
        val = 0
    if val >= 32:
        return val
    return int(TIER_SQ8_COARSE_TOP_K.get(tier, 128))


def _format_sq8_status(
    mode: str,
    raw_coarse_k: int,
    *,
    tier: str = "balanced",
    active: bool,
    supported: bool,
) -> dict[str, Any]:
    norm = normalize_sq8_mode(mode, default="off" if not supported else "auto")
    eff_k = _effective_sq8_coarse_k(raw_coarse_k, tier)
    if not supported:
        return {
            "mode": "off",
            "active": False,
            "coarse_top_k": 0,
            "label_zh": "当前为标准浮点直算（未启用 SQ8 量化模块）",
        }
    if norm == "off" or not active:
        label = "SQ8 已关闭（全量 float32 扫描）"
    elif norm == "sq8_rerank":
        label = f"SQ8 粗筛 → Top-{eff_k} 精确重排"
    else:
        label = f"自动 SQ8 → Top-{eff_k} 精确重排"
    return {
        "mode": norm,
        "active": bool(active and norm != "off"),
        "coarse_top_k": int(eff_k if norm != "off" else 0),
        "label_zh": label,
    }


def evaluate_guardrail_verdict(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    max_degradation_pct: float = MAX_DEGRADATION_PCT,
) -> dict[str, Any]:
    """Compute exact percentage deltas and enforce the hard ``<=1%`` degradation veto."""
    b_r5 = float(before.get("recall_at_5") or 0.0)
    a_r5 = float(after.get("recall_at_5") or 0.0)
    b_mrr = float(before.get("mrr") or 0.0)
    a_mrr = float(after.get("mrr") or 0.0)
    b_q = float(before.get("quality_score") or ((b_r5 + b_mrr) / 2.0))
    a_q = float(after.get("quality_score") or ((a_r5 + a_mrr) / 2.0))
    b_lat = float(before.get("p95_latency_ms") or 0.0)
    a_lat = float(after.get("p95_latency_ms") or 0.0)

    r5_delta_pct = round((a_r5 - b_r5) * 100.0, 2)
    mrr_delta_pct = round((a_mrr - b_mrr) * 100.0, 2)
    quality_delta_pct = round((a_q - b_q) * 100.0, 2)
    lat_delta_ms = round(a_lat - b_lat, 2)
    lat_delta_pct = round(((a_lat - b_lat) / b_lat) * 100.0, 1) if b_lat > 0.05 else 0.0

    limit = abs(float(max_degradation_pct or MAX_DEGRADATION_PCT))
    worst_drop = min(r5_delta_pct, mrr_delta_pct, quality_delta_pct)
    vetoed = worst_drop < -limit

    if vetoed:
        veto_reason = "quality_degradation_exceeded_1pct"
        reason_zh = (
            f"质量退化超过 {limit:g}% · 已自动拦截回滚"
            f"（召回质量变化 {quality_delta_pct:+.2f}%，Recall@5 {r5_delta_pct:+.2f}%，MRR {mrr_delta_pct:+.2f}%）"
        )
    else:
        veto_reason = ""
        lat_text = f"{lat_delta_ms:+.1f}ms"
        reason_zh = (
            f"召回质量 {quality_delta_pct:+.2f}%，P95 延迟 {lat_text}，"
            f"未触及 {limit:g}% 退化红线，可安全一键应用。"
        )

    return {
        "delta": {
            "recall_at_5_pct": r5_delta_pct,
            "mrr_pct": mrr_delta_pct,
            "quality_pct": quality_delta_pct,
            "latency_ms": lat_delta_ms,
            "latency_pct": lat_delta_pct,
        },
        "vetoed": vetoed,
        "rolled_back": vetoed,
        "can_apply": not vetoed,
        "veto_reason": veto_reason,
        "reason_zh": reason_zh,
    }


def _service_effective_tier(service: Any) -> str:
    plan_fn = getattr(service, "performance_plan", None)
    if callable(plan_fn):
        try:
            plan = plan_fn()
            tier = str(getattr(plan, "effective_tier", "balanced") or "balanced").strip().lower()
            if tier:
                return tier
        except Exception:
            pass
    return "balanced"


def _allowed_persist_keys(service: Any) -> set[str]:
    """Return ONLY real schema-declared keys (plus pre-existing SQ8 keys when present)."""
    schema_keys = _declared_retrieval_advanced_keys()
    allowed = {k for k in CORE_TUNABLE_KEYS if k in schema_keys}
    if _sq8_runtime_supported():
        allowed.update(k for k in SQ8_TUNABLE_KEYS if k in schema_keys)
    else:
        raw = getattr(getattr(service, "config", None), "raw", None)
        ra = raw.get("retrieval_advanced") if isinstance(raw, dict) else None
        if isinstance(ra, dict):
            for k in SQ8_TUNABLE_KEYS:
                if k in ra:
                    allowed.add(k)
    return allowed


def _extract_current_tuner_params(service: Any) -> dict[str, Any]:
    """Extract current wired retrieval parameters, preserving raw sentinel values (e.g. 0)."""
    cfg = getattr(service, "config", None)
    raw = getattr(cfg, "raw", None)
    ra_raw = raw.get("retrieval_advanced") if isinstance(raw, dict) else None
    if not isinstance(ra_raw, dict):
        ra_raw = {}

    def _f(key: str, default: float) -> float:
        if cfg is not None and callable(getattr(cfg, "float", None)):
            try:
                return float(cfg.float(key, default))
            except Exception:
                return default
        return default

    def _s(key: str, default: str) -> str:
        if cfg is not None and callable(getattr(cfg, "str", None)):
            try:
                return str(cfg.str(key, default) or default)
            except Exception:
                return default
        return default

    def _i(key: str, default: int) -> int:
        if cfg is not None and callable(getattr(cfg, "int", None)):
            try:
                return int(cfg.int(key, default))
            except Exception:
                return default
        return default

    params: dict[str, Any] = {
        "mmr_redundancy_weight": round(max(0.0, min(1.0, _f("retrieval_advanced.mmr_redundancy_weight", 0.35))), 3),
        "scope_bonus_scale": round(max(0.0, min(1.0, _f("retrieval_advanced.scope_bonus_scale", 0.20))), 3),
        "fts_candidate_limit": max(100, min(5000, _i("retrieval_advanced.fts_candidate_limit", 1200))),
        "materialize_candidate_limit": max(200, min(5000, _i("retrieval_advanced.materialize_candidate_limit", 2000))),
        "dedupe_content_ratio": round(max(0.0, min(1.0, _f("retrieval_advanced.dedupe_content_ratio", 0.85))), 3),
    }

    sq8_present = _sq8_runtime_supported() or any(k in ra_raw for k in SQ8_TUNABLE_KEYS)
    if sq8_present:
        # Preserve raw sq8_coarse_top_k (including 0 sentinel for "follow tier auto") verbatim!
        raw_coarse = _i("retrieval_advanced.sq8_coarse_top_k", 0)
        params["sq8_quantization_mode"] = normalize_sq8_mode(
            _s("retrieval_advanced.sq8_quantization_mode", "auto"),
            default="auto",
        )
        params["sq8_coarse_top_k"] = max(0, min(2048, raw_coarse))
    return params


def _build_candidate_grid(
    baseline: dict[str, Any],
    *,
    mode: str,
    sq8_supported: bool,
) -> list[dict[str, Any]]:
    """Build meaningfully differentiated candidate grids for quick / standard / deep modes."""
    budget = _MODE_CONFIG.get(mode, _MODE_CONFIG["standard"])["trials"]

    # Tiered grid ordered from highest expected leverage to finer exploration.
    # Every override targets real schema-declared keys wired into core/service.py.
    templates: list[dict[str, Any]] = [
        # Quick core 4: balanced diversity, scope balance, candidate pruning, dedupe tune
        {"mmr_redundancy_weight": 0.30, "scope_bonus_scale": 0.20, "fts_candidate_limit": 900, "materialize_candidate_limit": 1600},
        {"mmr_redundancy_weight": 0.40, "scope_bonus_scale": 0.15, "fts_candidate_limit": 1200, "materialize_candidate_limit": 2000},
        {"mmr_redundancy_weight": 0.25, "scope_bonus_scale": 0.25, "fts_candidate_limit": 800, "materialize_candidate_limit": 1400},
        {"mmr_redundancy_weight": 0.35, "scope_bonus_scale": 0.20, "fts_candidate_limit": 1500, "materialize_candidate_limit": 2200, "dedupe_content_ratio": 0.85},
        # Standard expansion (trials 5..10)
        {"mmr_redundancy_weight": 0.20, "scope_bonus_scale": 0.15, "fts_candidate_limit": 1000, "materialize_candidate_limit": 1800, "dedupe_content_ratio": 0.80},
        {"mmr_redundancy_weight": 0.45, "scope_bonus_scale": 0.25, "fts_candidate_limit": 1000, "materialize_candidate_limit": 1600, "dedupe_content_ratio": 0.88},
        {"mmr_redundancy_weight": 0.30, "scope_bonus_scale": 0.10, "fts_candidate_limit": 600, "materialize_candidate_limit": 1200, "dedupe_content_ratio": 0.85},
        {"mmr_redundancy_weight": 0.35, "scope_bonus_scale": 0.30, "fts_candidate_limit": 1200, "materialize_candidate_limit": 1500, "dedupe_content_ratio": 0.90},
        {"mmr_redundancy_weight": 0.50, "scope_bonus_scale": 0.20, "fts_candidate_limit": 900, "materialize_candidate_limit": 1800, "dedupe_content_ratio": 0.85},
        {"mmr_redundancy_weight": 0.28, "scope_bonus_scale": 0.22, "fts_candidate_limit": 1400, "materialize_candidate_limit": 2000, "dedupe_content_ratio": 0.0},
        # Deep expansion (trials 11..18)
        {"mmr_redundancy_weight": 0.15, "scope_bonus_scale": 0.20, "fts_candidate_limit": 700, "materialize_candidate_limit": 1200, "dedupe_content_ratio": 0.82},
        {"mmr_redundancy_weight": 0.32, "scope_bonus_scale": 0.05, "fts_candidate_limit": 1100, "materialize_candidate_limit": 1800, "dedupe_content_ratio": 0.86},
        {"mmr_redundancy_weight": 0.38, "scope_bonus_scale": 0.35, "fts_candidate_limit": 1600, "materialize_candidate_limit": 2400, "dedupe_content_ratio": 0.85},
        {"mmr_redundancy_weight": 0.42, "scope_bonus_scale": 0.18, "fts_candidate_limit": 600, "materialize_candidate_limit": 1000, "dedupe_content_ratio": 0.88},
        {"mmr_redundancy_weight": 0.22, "scope_bonus_scale": 0.28, "fts_candidate_limit": 1800, "materialize_candidate_limit": 2500, "dedupe_content_ratio": 0.92},
        {"mmr_redundancy_weight": 0.55, "scope_bonus_scale": 0.12, "fts_candidate_limit": 800, "materialize_candidate_limit": 1600, "dedupe_content_ratio": 0.80},
        {"mmr_redundancy_weight": 0.35, "scope_bonus_scale": 0.20, "fts_candidate_limit": 500, "materialize_candidate_limit": 1000, "dedupe_content_ratio": 0.85},
        {"mmr_redundancy_weight": 0.26, "scope_bonus_scale": 0.16, "fts_candidate_limit": 2000, "materialize_candidate_limit": 2800, "dedupe_content_ratio": 0.84},
    ]

    if sq8_supported:
        sq8_variants: list[dict[str, Any]] = [
            {"sq8_quantization_mode": "auto", "sq8_coarse_top_k": 0},
            {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 64},
            {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 128},
            {"sq8_quantization_mode": "off", "sq8_coarse_top_k": 0},
            {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 96},
            {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 256},
        ]
        enriched: list[dict[str, Any]] = []
        for idx, tmpl in enumerate(templates):
            item = dict(tmpl)
            item.update(sq8_variants[idx % len(sq8_variants)])
            enriched.append(item)
        templates = enriched

    out: list[dict[str, Any]] = []
    seen_keys: set[tuple[tuple[str, Any], ...]] = set()
    for tmpl in templates:
        cand = dict(baseline)
        for k, v in tmpl.items():
            if k in cand or (sq8_supported and k in SQ8_TUNABLE_KEYS):
                cand[k] = v
        sig = tuple(sorted(cand.items()))
        if sig in seen_keys:
            continue
        seen_keys.add(sig)
        out.append(cand)
        if len(out) >= budget:
            break
    return out


def _synthesize_query_from_content(content: str, doc_freq: dict[str, int] | None = None) -> str:
    """Derive a concise natural query string from a real memory using pure token IDF/length."""
    text = clean_text(content, 240)
    if not text:
        return ""
    raw_tokens = [tok for tok in _QUERY_TOKEN_RE.findall(text) if len(tok) >= 2]
    unique_tokens: list[tuple[int, str]] = []
    seen: set[str] = set()
    for pos, tok in enumerate(raw_tokens):
        low = tok.lower()
        if low in seen:
            continue
        seen.add(low)
        unique_tokens.append((pos, tok))
    if not unique_tokens:
        return text[:32]
    df = doc_freq or {}
    # Prefer rare (low doc-frequency) and longer content-bearing spans (zero hardcoded word lists).
    ranked = sorted(
        unique_tokens,
        key=lambda item: (df.get(item[1].lower(), 1), -min(len(item[1]), 8), item[0]),
    )
    chosen = sorted(ranked[:4], key=lambda item: item[0])
    return " ".join(tok for _pos, tok in chosen)[:64]


def _deterministic_perturbed_vector(vec: list[float], seed_key: str, *, noise_scale: float = 0.03) -> list[float]:
    """Return a unit-normalized copy of ``vec`` with tiny deterministic perturbation."""
    if not vec:
        return []
    dim = len(vec)
    digest = hashlib.sha256(seed_key.encode("utf-8", errors="ignore")).digest()
    out: list[float] = []
    norm_sq = 0.0
    for i, val in enumerate(vec):
        byte_val = digest[i % len(digest)]
        delta = ((byte_val / 255.0) - 0.5) * 2.0 * noise_scale
        nv = float(val) + delta
        out.append(nv)
        norm_sq += nv * nv
    norm = math.sqrt(norm_sq)
    if norm <= 1e-12:
        return list(vec)
    return [v / norm for v in out]


def _synthetic_text_vector(text: str, dim: int = 32) -> list[float]:
    """Deterministic character n-gram hash embedding for offline vector benchmark fallback."""
    acc = [0.0] * dim
    cleaned = clean_text(text, 300).lower()
    if not cleaned:
        return acc
    grams: list[str] = []
    for tok in _QUERY_TOKEN_RE.findall(cleaned):
        grams.append(tok)
        if len(tok) >= 2:
            for i in range(len(tok) - 1):
                grams.append(tok[i : i + 2])
    if not grams:
        grams = [cleaned[i : i + 2] for i in range(max(1, len(cleaned) - 1))]
    for g in grams:
        h = hashlib.blake2b(g.encode("utf-8", errors="ignore"), digest_size=8).digest()
        bucket = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if (h[4] & 1) else -1.0
        acc[bucket] += sign
    norm = math.sqrt(sum(v * v for v in acc))
    if norm <= 1e-12:
        acc[0] = 1.0
        return acc
    return [v / norm for v in acc]


class _LocalReadOnlyEmbeddingProvider:
    """Zero-network deterministic embedding provider for read-only auto-tuner benchmarking."""

    def __init__(self, vectors_by_query: dict[str, list[float]], *, fallback_dim: int = 0) -> None:
        self._vectors = dict(vectors_by_query)
        self._fallback_dim = max(0, int(fallback_dim))

    async def get_embedding(self, text: str) -> list[float]:
        key = clean_text(text, 400)
        vec = self._vectors.get(key)
        if vec:
            return list(vec)
        if self._fallback_dim > 0:
            return _synthetic_text_vector(key, dim=self._fallback_dim)
        return []


def _sample_real_store_benchmark_sync(store: Any, *, max_cases: int) -> dict[str, Any] | None:
    """Read-only sample of real user memories & stored vectors from ``service.store``."""
    from .store import _unpack_embedding_vector

    read_ctx_fn = getattr(store, "_read_conn_sync", None)
    conn_fallback = getattr(store, "_conn", None)
    lock_fallback = getattr(store, "_lock", None) or threading.RLock()
    if not callable(read_ctx_fn) and conn_fallback is None:
        return None

    def _run_queries(conn: Any) -> dict[str, Any] | None:
        if conn is None:
            return None
        has_mem = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone()
        if not has_mem:
            return None
        total_active = int(
            conn.execute(
                "SELECT COUNT(*) FROM memories "
                "WHERE COALESCE(lifecycle, '') NOT IN ('archived', 'deleted', 'tombstone') "
                "AND COALESCE(review_status, 'approved') != 'rejected' "
                "AND length(trim(content)) >= 10"
            ).fetchone()[0]
            or 0
        )
        if total_active < _MIN_REAL_STORE_CASES:
            return None

        rows = conn.execute(
            "SELECT id, scope, session_id, platform, owner_bot_id, subject_id, group_id, "
            "content, metadata FROM memories "
            "WHERE COALESCE(lifecycle, '') NOT IN ('archived', 'deleted', 'tombstone') "
            "AND COALESCE(review_status, 'approved') != 'rejected' "
            "AND length(trim(content)) >= 10 "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (max(max_cases * 3, 24),),
        ).fetchall()

        doc_freq: dict[str, int] = {}
        for row in rows:
            tok_set = {tok.lower() for tok in _QUERY_TOKEN_RE.findall(clean_text(row["content"], 240)) if len(tok) >= 2}
            for tok in tok_set:
                doc_freq[tok] = doc_freq.get(tok, 0) + 1

        # Check dominant stored embedding provider/dimension (strictly read-only)
        provider_id = ""
        vec_dim = 0
        has_emb_table = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_embeddings'"
            ).fetchone()
        )
        if has_emb_table:
            prow = conn.execute(
                "SELECT provider_id, dimension FROM memory_embeddings "
                "WHERE dimension > 0 GROUP BY provider_id, dimension ORDER BY COUNT(*) DESC LIMIT 1"
            ).fetchone()
            if prow is not None:
                provider_id = clean_text(prow[0], 160)
                vec_dim = int(prow[1] or 0)

        cases: list[dict[str, Any]] = []
        seen_queries: set[str] = set()
        sampled_ids: list[str] = []
        for row in rows:
            mid = clean_text(row["id"], 120)
            q = _synthesize_query_from_content(row["content"], doc_freq=doc_freq)
            if not mid or not q or q in seen_queries:
                continue
            seen_queries.add(q)
            sampled_ids.append(mid)
            scope = clean_text(row["scope"], 32) or "private"
            sess_id = clean_text(row["session_id"], 200)
            plat = clean_text(row["platform"], 40) or "qq"
            bot_id = clean_text(row["owner_bot_id"], 120)
            subj_id = clean_text(row["subject_id"], 120)
            grp_id = clean_text(row["group_id"], 120)
            persona_id = ""
            if row["metadata"]:
                try:
                    meta_obj = json.loads(row["metadata"])
                    if isinstance(meta_obj, dict):
                        persona_id = clean_text(meta_obj.get("persona_id"), 120)
                except Exception:
                    pass
            cases.append(
                {
                    "memory_id": mid,
                    "query": q,
                    "ctx": SessionContext(
                        session_id=sess_id,
                        platform=plat,
                        scope=scope,
                        user_id=subj_id,
                        group_id=grp_id if scope == "group" else "",
                        bot_id=bot_id,
                        persona_id=persona_id,
                    ),
                }
            )
            if len(cases) >= max_cases:
                break

        if len(cases) < _MIN_REAL_STORE_CASES:
            return None

        vectors_by_query: dict[str, list[float]] = {}
        if has_emb_table and provider_id and vec_dim > 0 and sampled_ids:
            placeholders = ",".join("?" for _ in sampled_ids)
            vrows = conn.execute(
                f"SELECT memory_id, vector FROM memory_embeddings "
                f"WHERE provider_id=? AND dimension=? AND memory_id IN ({placeholders})",
                [provider_id, vec_dim, *sampled_ids],
            ).fetchall()
            vec_by_id: dict[str, list[float]] = {}
            for vr in vrows:
                try:
                    unpacked = _unpack_embedding_vector(vr[1], dimension=vec_dim)
                    if unpacked and len(unpacked) == vec_dim:
                        vec_by_id[str(vr[0])] = list(unpacked)
                except Exception:
                    continue
            for case in cases:
                raw_vec = vec_by_id.get(case["memory_id"])
                if raw_vec:
                    vectors_by_query[case["query"]] = _deterministic_perturbed_vector(
                        raw_vec, seed_key=f"autotune:{case['memory_id']}"
                    )

        return {
            "corpus_source": "real_store",
            "total_active_memories": total_active,
            "cases": cases,
            "provider_id": provider_id,
            "vec_dim": vec_dim,
            "vectors_by_query": vectors_by_query,
        }

    if callable(read_ctx_fn):
        with read_ctx_fn() as conn:
            return _run_queries(conn)
    with lock_fallback:
        return _run_queries(conn_fallback)


def _build_synthetic_fixture_sync(db_path: Path, *, max_cases: int) -> dict[str, Any]:
    """Create a clean isolated SQLite fixture with realistic bilingual memories + embeddings."""
    from .store import MemoryStore

    store = MemoryStore(db_path)
    store.initialize()
    sess = "qq:FriendMessage:u_bench"
    provider_id = "autotune_local_vec"
    dim = 32
    seed_rows: list[tuple[str, str, str, float]] = [
        ("bench_m1", "平时喜欢喝无糖燕麦拿铁，练大提琴前一定会来一杯热饮。", "无糖燕麦拿铁 大提琴", 0.86),
        ("bench_m2", "约好了周三下午三点去滨江站附近的口腔诊所复查牙齿。", "滨江站 口腔诊所 复查牙齿", 0.88),
        ("bench_m3", "计划十月中旬去京都岚山杉木林拍清晨日出和红叶胶片。", "京都岚山 日出 红叶胶片", 0.82),
        ("bench_m4", "对甲壳类海鲜严重过敏，吃火锅时绝对不能放虾滑和蟹棒。", "海鲜过敏 虾滑 火锅", 0.94),
        ("bench_m5", "最近在用机械键盘写 Rust 音频合成器，偏好静音红轴手感。", "Rust 音频合成器 静音红轴", 0.84),
        ("bench_m6", "周末雨天最喜欢去旧书店淘古典钢琴黑胶唱片和手账贴纸。", "旧书店 古典钢琴 黑胶唱片", 0.80),
        ("bench_m7", "养了一只叫芝麻的英短银渐层猫咪，最爱追激光笔和小鱼干。", "芝麻 银渐层猫咪 小鱼干", 0.85),
        ("bench_m8", "习惯把重要纪念日和读书摘录记在加密离线笔记仓库里。", "纪念日 读书摘录 离线笔记", 0.79),
        ("bench_m9", "最喜欢的深夜夜宵是关东煮里的萝卜、魔芋丝和热汤乌冬面。", "深夜夜宵 关东煮 乌冬面", 0.83),
        ("bench_m10", "每周六晚上和固定搭子线上玩协作推理桌游，从不缺席。", "周六晚上 协作推理桌游", 0.81),
        ("bench_m11", "习惯手冲浅烘埃塞俄比亚耶加雪菲，不太喜欢苦味过重的深烘豆。", "浅烘 耶加雪菲 手冲", 0.87),
        ("bench_m12", "正在准备今年秋天的日语 N2 听力刷题和单词卡片背诵。", "日语 N2 听力刷题 单词卡片", 0.84),
    ]
    records: list[MemoryRecord] = []
    for mid, content, _q, imp in seed_rows:
        records.append(
            MemoryRecord(
                id=mid,
                scope="private",
                session_id=sess,
                platform="qq",
                owner_bot_id="b_bench",
                visibility="private_pair",
                sensitivity="internal",
                lifecycle="summary",
                memory_type="conversation_summary",
                content=content,
                subject=EntityRef(kind="user", id="u_bench", name="示例用户"),
                metadata={"persona_id": "default"},
                importance=imp,
                confidence=0.9,
            )
        )
    for idx in range(1, 21):
        records.append(
            MemoryRecord(
                id=f"bench_decoy_{idx}",
                scope="private",
                session_id=sess,
                platform="qq",
                owner_bot_id="b_bench",
                visibility="private_pair",
                sensitivity="internal",
                lifecycle="summary",
                memory_type="conversation_summary",
                content=f"日常闲聊记录第 {idx} 条：聊到了今天天气、通勤路况和随手拍的晚霞。",
                subject=EntityRef(kind="user", id="u_bench", name="示例用户"),
                metadata={"persona_id": "default"},
                importance=0.45,
                confidence=0.68,
            )
        )

    vectors_by_query: dict[str, list[float]] = {}
    for rec in records:
        store._insert_memory_sync(rec)
        emb = _synthetic_text_vector(rec.content, dim=dim)
        store._upsert_memory_embedding_sync(
            rec.id,
            provider_id,
            memory_embedding_text_hash(rec, max_chars=1200),
            emb,
        )

    ctx = SessionContext(
        session_id=sess,
        platform="qq",
        scope="private",
        user_id="u_bench",
        bot_id="b_bench",
        persona_id="default",
    )
    cases: list[dict[str, Any]] = []
    for mid, content, query, _imp in seed_rows[: max(4, min(len(seed_rows), max_cases))]:
        vectors_by_query[query] = _deterministic_perturbed_vector(
            _synthetic_text_vector(content, dim=dim),
            seed_key=f"synth:{mid}",
        )
        cases.append({"memory_id": mid, "query": query, "ctx": ctx})

    return {
        "store": store,
        "corpus_source": "synthetic_fallback",
        "total_active_memories": len(records),
        "cases": cases,
        "provider_id": provider_id,
        "vec_dim": dim,
        "vectors_by_query": vectors_by_query,
    }


async def _evaluate_params_on_fixture(
    store: Any,
    fixture: dict[str, Any],
    params: dict[str, Any],
    *,
    tier: str,
    sq8_supported: bool,
) -> dict[str, Any]:
    """Execute read-only retrieval benchmark for one candidate parameter set."""
    try:
        from .recall_metrics import Ranking
    except ImportError:
        Ranking = _FallbackRanking  # type: ignore[misc,assignment]
    from .retrieval import RetrievalEngine
    from .visibility import VisibilityPolicy

    vectors_by_query = fixture.get("vectors_by_query") or {}
    provider_id = clean_text(fixture.get("provider_id"), 160)
    vec_dim = int(fixture.get("vec_dim") or 0)
    use_vector = bool(provider_id and vec_dim > 0 and vectors_by_query)

    engine_kwargs: dict[str, Any] = {
        "retrieval_mode": "basic",
        "embedding_enabled": use_vector,
        "embedding_provider": (
            _LocalReadOnlyEmbeddingProvider(vectors_by_query, fallback_dim=vec_dim)
            if use_vector
            else None
        ),
        "embedding_provider_id": provider_id if use_vector else "",
        "query_vector_cache_ttl_seconds": 0.0,
        "mmr_redundancy_weight": float(params.get("mmr_redundancy_weight", 0.35)),
        "scope_bonus_scale": float(params.get("scope_bonus_scale", 0.20)),
        "fts_candidate_limit": int(params.get("fts_candidate_limit", 1200)),
        "materialize_candidate_limit": int(params.get("materialize_candidate_limit", 2000)),
        "dedupe_content_ratio": float(params.get("dedupe_content_ratio", 0.85)),
    }
    init_params = inspect.signature(RetrievalEngine.__init__).parameters
    sq8_mode = normalize_sq8_mode(params.get("sq8_quantization_mode", "auto")) if sq8_supported else "off"
    if sq8_supported and "sq8_quantization_mode" in init_params:
        engine_kwargs["sq8_quantization_mode"] = sq8_mode
    if sq8_supported and "sq8_coarse_top_k" in init_params:
        engine_kwargs["sq8_coarse_top_k"] = _effective_sq8_coarse_k(params.get("sq8_coarse_top_k", 0), tier)

    engine = RetrievalEngine(
        store,
        VisibilityPolicy(admin_read_all=True),
        **engine_kwargs,
    )

    ranking = Ranking(k=5)
    latencies: list[float] = []
    sq8_active_observed = False
    for case in fixture["cases"]:
        t0 = time.perf_counter()
        results = await engine.search(case["query"], case["ctx"], top_k=5)
        latencies.append((time.perf_counter() - t0) * 1000.0)
        ranked_ids = [r.memory.id for r in results]
        ranking.add({case["memory_id"]}, ranked_ids)
        sq8_stats = getattr(engine, "last_sq8_stats", None)
        if isinstance(sq8_stats, dict) and sq8_stats.get("active"):
            sq8_active_observed = True

    rep = ranking.report()
    r5 = round(float(rep.get("recall") or 0.0), 4)
    mrr = round(float(rep.get("mrr") or 0.0), 4)
    q_score = round((r5 + mrr) / 2.0, 4)
    return {
        "recall_at_5": r5,
        "mrr": mrr,
        "quality_score": q_score,
        "p95_latency_ms": _percentile(latencies, 95.0),
        "sq8_mode": sq8_mode,
        "sq8_exercised": bool(sq8_supported and use_vector and (sq8_active_observed or sq8_mode != "off")),
        "vector_exercised": use_vector,
        "params": dict(params),
    }


class RetrievalAutoTunerService:
    """Thread-safe, concurrency-guarded controller for 1-click retrieval auto-tuning."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._last_run: dict[str, Any] | None = None
        self._applied_snapshot: dict[str, Any] | None = None
        self._applied_absent_keys: list[str] = []
        self._active_preset = "standard"

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "available": True,
                "running": self._running,
                "can_rollback": self._applied_snapshot is not None,
                "active_preset": self._active_preset,
                "max_degradation_pct": MAX_DEGRADATION_PCT,
                "last_run": copy.deepcopy(self._last_run),
                "applied_snapshot": copy.deepcopy(self._applied_snapshot),
            }

    async def probe(
        self,
        service: Any,
        *,
        mode: str = "standard",
        evaluator: Any = None,
        candidate_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        norm_mode = clean_text(mode, 24).lower()
        if norm_mode not in VALID_TUNER_MODES:
            norm_mode = "standard"

        with self._lock:
            if self._running:
                raise AutoTunerBusyError("已有自动调优探测任务正在执行，请等待当前任务完成后再试。")
            self._running = True
            self._active_preset = norm_mode

        tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
        synth_store: Any = None
        try:
            tier = _service_effective_tier(service)
            sq8_supported = _sq8_runtime_supported()
            baseline_params = _extract_current_tuner_params(service)
            sample_limit = _MODE_CONFIG[norm_mode]["sample_limit"]

            corpus_source = "custom_evaluator" if evaluator is not None else "real_store"
            corpus_label_zh = "自定义评估器基准"
            sample_count = 0
            vector_exercised = False
            sq8_exercised = False

            if evaluator is not None:
                eval_fn = evaluator
            else:
                live_store = getattr(service, "store", None)
                fixture = (
                    await asyncio.to_thread(_sample_real_store_benchmark_sync, live_store, max_cases=sample_limit)
                    if live_store is not None
                    else None
                )
                if fixture is not None:
                    bench_store = live_store
                    corpus_source = "real_store"
                    sample_count = len(fixture["cases"])
                    vec_n = len(fixture.get("vectors_by_query") or {})
                    vector_exercised = vec_n > 0
                    corpus_label_zh = (
                        f"已采样本机真实记忆（{sample_count} 组只读查询"
                        + (f" · 含 {vec_n} 条向量通路" if vector_exercised else " · FTS5 全文通路")
                        + "）"
                    )
                else:
                    tmp_ctx = tempfile.TemporaryDirectory(prefix="mc_autotune_")
                    fixture = await asyncio.to_thread(
                        _build_synthetic_fixture_sync,
                        Path(tmp_ctx.name) / "probe.db",
                        max_cases=sample_limit,
                    )
                    synth_store = fixture["store"]
                    bench_store = synth_store
                    corpus_source = "synthetic_fallback"
                    sample_count = len(fixture["cases"])
                    vector_exercised = True
                    corpus_label_zh = f"本地记忆不足，已自动回退内置脱敏样本（{sample_count} 组查询 · 含实测向量）"

                async def eval_fn(p: dict[str, Any]) -> dict[str, Any]:
                    return await _evaluate_params_on_fixture(
                        bench_store,
                        fixture,
                        p,
                        tier=tier,
                        sq8_supported=sq8_supported,
                    )

            before = await eval_fn(dict(baseline_params))
            vector_exercised = bool(before.get("vector_exercised", vector_exercised))
            sq8_exercised = bool(before.get("sq8_exercised", False))

            if candidate_params is not None:
                cand_list = [dict(baseline_params, **candidate_params)]
            else:
                cand_list = _build_candidate_grid(
                    baseline_params,
                    mode=norm_mode,
                    sq8_supported=sq8_supported,
                )

            best_after = before
            best_score = (float(before.get("quality_score") or 0.0), -float(before.get("p95_latency_ms") or 0.0))
            if candidate_params is not None:
                best_after = await eval_fn(cand_list[0])
            else:
                for cand in cand_list:
                    res = await eval_fn(cand)
                    if res.get("sq8_exercised"):
                        sq8_exercised = True
                    rank_key = (float(res.get("quality_score") or 0.0), -float(res.get("p95_latency_ms") or 0.0))
                    if rank_key >= best_score:
                        best_score = rank_key
                        best_after = res
                    await asyncio.sleep(0)

            verdict = evaluate_guardrail_verdict(before, best_after, max_degradation_pct=MAX_DEGRADATION_PCT)
            after_params = best_after.get("params") if isinstance(best_after.get("params"), dict) else baseline_params
            sq8_mode = normalize_sq8_mode(after_params.get("sq8_quantization_mode", "off" if not sq8_supported else "auto"))
            raw_coarse = int(after_params.get("sq8_coarse_top_k", 0) or 0)
            sq8_status = _format_sq8_status(
                sq8_mode,
                raw_coarse,
                tier=tier,
                active=bool(sq8_supported and sq8_mode != "off"),
                supported=sq8_supported,
            )

            run_obj = {
                "available": True,
                "run_id": new_id("tune"),
                "mode": norm_mode,
                "created_at": utc_now(),
                "corpus_source": corpus_source,
                "corpus_label_zh": corpus_label_zh,
                "sample_count": sample_count,
                "trials_evaluated": len(cand_list),
                "vector_exercised": vector_exercised,
                "sq8_exercised": sq8_exercised,
                "before": before,
                "after": best_after,
                "delta": verdict["delta"],
                "sq8_status": sq8_status,
                "vetoed": verdict["vetoed"],
                "rolled_back": verdict["rolled_back"],
                "applied": False,
                "can_apply": verdict["can_apply"],
                "can_rollback": self._applied_snapshot is not None,
                "veto_reason": verdict["veto_reason"],
                "reason_zh": verdict["reason_zh"],
                "rollback_snapshot": dict(baseline_params),
            }
            with self._lock:
                self._last_run = copy.deepcopy(run_obj)
            return run_obj
        finally:
            if synth_store is not None:
                try:
                    await asyncio.to_thread(synth_store.close)
                except Exception:
                    pass
            if tmp_ctx is not None:
                try:
                    tmp_ctx.cleanup()
                except Exception:
                    pass
            with self._lock:
                self._running = False

    def _persist_params_sync(
        self,
        service: Any,
        params: dict[str, Any],
        *,
        remove_keys: list[str] | tuple[str, ...] = (),
    ) -> list[str]:
        """Synchronously persist ONLY real allowed keys to runtime config (called off-loop)."""
        from .operations import persist_runtime_config

        cfg = getattr(service, "config", None)
        raw = getattr(cfg, "raw", None)
        if not isinstance(raw, dict):
            return []
        allowed_keys = _allowed_persist_keys(service)
        updated = copy.deepcopy(raw)
        ra = updated.get("retrieval_advanced")
        if not isinstance(ra, dict):
            ra = {}
            updated["retrieval_advanced"] = ra

        previously_absent: list[str] = []
        for key in sorted(allowed_keys):
            if key in params:
                if key not in ra:
                    previously_absent.append(key)
                ra[key] = params[key]
        for key in remove_keys:
            if key in allowed_keys:
                ra.pop(key, None)

        try:
            persist_runtime_config(raw, updated)
        except Exception:
            # In-memory fallback for ephemeral test configs without a writable path.
            raw.clear()
            raw.update(updated)
        refresh = getattr(service, "refresh_performance_tuning", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:
                pass
        return previously_absent

    async def apply(self, service: Any, *, run_id: str = "") -> dict[str, Any]:
        with self._lock:
            if self._running:
                raise AutoTunerBusyError("自动调优正在运行中，请稍候再执行应用操作。")
            run = copy.deepcopy(self._last_run)
            if run is None:
                raise ValueError("尚无可用的调优探测结果，请先点击一键探测。")
            if run_id and run.get("run_id") != run_id:
                raise ValueError("调优结果已过期，请重新探测。")
            if run.get("vetoed"):
                run["applied"] = False
                run["rolled_back"] = True
                run["can_apply"] = False
                return run
            self._running = True

        try:
            snapshot = dict(run.get("rollback_snapshot") or _extract_current_tuner_params(service))
            after_params = (run.get("after") or {}).get("params") or {}
            absent_keys = await asyncio.to_thread(self._persist_params_sync, service, after_params)

            run["applied"] = True
            run["rolled_back"] = False
            run["can_apply"] = False
            run["can_rollback"] = True
            run["reason_zh"] = "已安全应用最优检索参数并热生效，随时支持一键回滚。"
            with self._lock:
                self._applied_snapshot = snapshot
                self._applied_absent_keys = absent_keys
                self._last_run = copy.deepcopy(run)
            return run
        finally:
            with self._lock:
                self._running = False

    async def rollback(self, service: Any) -> dict[str, Any]:
        with self._lock:
            if self._running:
                raise AutoTunerBusyError("自动调优正在运行中，请稍候再执行回滚操作。")
            snapshot = copy.deepcopy(self._applied_snapshot)
            absent_keys = list(self._applied_absent_keys)
            last = copy.deepcopy(self._last_run)
            if snapshot is None:
                raise ValueError("当前没有可回滚的调优快照。")
            self._running = True

        try:
            restore_values = {k: v for k, v in snapshot.items() if k not in absent_keys}
            await asyncio.to_thread(
                self._persist_params_sync,
                service,
                restore_values,
                remove_keys=absent_keys,
            )
            tier = _service_effective_tier(service)
            sq8_supported = _sq8_runtime_supported()
            sq8_mode = str(snapshot.get("sq8_quantization_mode", "off" if not sq8_supported else "auto"))
            raw_coarse = int(snapshot.get("sq8_coarse_top_k", 0) or 0)
            result = last or {
                "available": True,
                "run_id": new_id("tune"),
                "mode": self._active_preset,
                "created_at": utc_now(),
                "before": {"params": snapshot},
                "after": {"params": snapshot},
                "delta": {"recall_at_5_pct": 0.0, "mrr_pct": 0.0, "quality_pct": 0.0, "latency_ms": 0.0, "latency_pct": 0.0},
                "sq8_status": _format_sq8_status(
                    sq8_mode,
                    raw_coarse,
                    tier=tier,
                    active=bool(sq8_supported and sq8_mode != "off"),
                    supported=sq8_supported,
                ),
                "vetoed": False,
                "veto_reason": "",
                "rollback_snapshot": snapshot,
            }
            result["applied"] = False
            result["rolled_back"] = True
            result["can_apply"] = not bool(result.get("vetoed"))
            result["can_rollback"] = False
            result["reason_zh"] = "已一键回滚至调优前参数快照并热恢复。"
            with self._lock:
                self._applied_snapshot = None
                self._applied_absent_keys = []
                self._last_run = copy.deepcopy(result)
            return result
        finally:
            with self._lock:
                self._running = False


def get_service_auto_tuner(service: Any) -> RetrievalAutoTunerService:
    tuner = service.__dict__.get("_retrieval_auto_tuner")
    if not isinstance(tuner, RetrievalAutoTunerService):
        tuner = RetrievalAutoTunerService()
        service._retrieval_auto_tuner = tuner
    return tuner
