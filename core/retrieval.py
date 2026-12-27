from __future__ import annotations

import asyncio
from functools import lru_cache
import inspect
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence

from .acl_explain import audience_block
from .astrbot_compat import logger
from .graph_ppr import (
    DEFAULT_COVERAGE_SUFFICIENT_THRESHOLD,
    DEFAULT_MAX_GRAPH_SLOTS,
    DEFAULT_PPR_DAMPING,
    DEFAULT_PPR_MAX_HOPS,
    DEFAULT_PPR_MAX_ITERS,
    GraphEdge,
    GraphNode,
    PPRDiffusionResult,
    SparseGraphPPR,
    match_seed_nodes,
    posterior_coverage_fill,
)
from .identity import canonical_user_id, session_target_id
from .reply_chain import (
    is_diagnostic_quote,
    split_primary_and_reply_text,
    strip_reply_chain_labels,
)
from .latency import (
    MAX_MODEL_CALL_TIMEOUT_MS,
    await_with_timeout,
    bounded_model_call_timeout_ms,
    exclude_model_call_wait,
)
from .memory_lifecycle import (
    LifecycleScore,
    apply_lifecycle_score,
    evaluate_memory_lifecycle,
    is_memory_lifecycle_eligible,
)
from .memory_revision import memory_ref
from .models import (
    MemoryRecord,
    SearchResult,
    SessionContext,
    clean_text,
    is_memory_placeholder,
    memory_embedding_text,
    memory_embedding_text_hash,
    utc_now,
)
from .evt_probe_pool import EVT_MIN_CORPUS_SIZE, get_cached_evt_probe_pool
from .entity_vector_pool import (
    GRAPH_WEIGHT_DEFAULT,
    RelationalIntentAssessment,
    ensure_entity_vector_pool,
)
from .multi_turn_window import (
    MULTI_TURN_ASSOC_THRESHOLD,
    MultiTurnWindowPlan,
    build_multi_turn_window,
    extract_window_search_terms,
    score_candidates_across_turns,
)
from .sensitive_data import redact_sensitive_text
from .profile_quality import PROFILE_MEMORY_TYPES, profile_quality_decision
from .recall_trace import (
    QueryIntentProfile,
    apply_rerank_to_breakdown,
    build_score_breakdown,
    build_stage_timings,
    compute_channel_agreement_bonus,
    detect_query_intent,
    evaluate_evt_small_talk_gate,
)
from .source_surface import SURFACE_MIXED, SURFACE_UNKNOWN, row_source_surface, resolve_surface_weight
from .scope_envelope import extract_specific_bot_ids
from .score_fusion import DEFAULT_RRF_K, fuse_channel_scores

from .scope_envelope import ScopeEnvelope
from .store import MemoryStore
from .time_intent import TimeIntent
from .visibility import VisibilityPolicy


_MMR_WHITESPACE_RE = re.compile(r"\s+")
_MMR_LATIN_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_DEDUPE_WHITESPACE_RE = _MMR_WHITESPACE_RE
_DEDUPE_OFFLOAD_MIN_ITEMS = 32
_DEDUPE_MAX_FUZZY_CANDIDATES = 120
_DEDUPE_MAX_POSTING_LIST = 12
_DEDUPE_MAX_FUZZY_COMPARISONS_PER_ITEM = 8
_DEDUPE_MAX_TOTAL_FUZZY_COMPARISONS = 1024
_DEDUPE_MAX_SHINGLE_CHARS = 360
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

#: Undeclared-but-valid surfaces already reported, so the warning fires once per
#: process instead of once per recall.
_SOURCE_SURFACE_WARNED: set[str] = set()


@lru_cache(maxsize=512)
def _ascii_word_pattern(term: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])")


_TRANSIENT_PROVIDER_ERROR_RE = re.compile(
    r"(?i)(?:\b(?:502|503|504|429)\b|bad gateway|service unavailable|gateway timeout|timed?\s*out|timeout)"
)
_VEC_SCORE_RE = re.compile(r"(?:^|[;\s,])(?:vector|vec)=([0-9]+(?:\.[0-9]+)?)")
_BM25_SCORE_RE = re.compile(r"(?:^|[;\s,])(?:bm25|lex|fts)=([0-9]+(?:\.[0-9]+)?)")


@dataclass(slots=True)
class _InflightEmbeddingOutcome:
    vector: list[float] | None = None
    error: Exception | None = None
    leader_cancelled: bool = False


class _SharedInflightEmbeddingError(Exception):
    """Internal wrapper distinguishing Follower shared-flight errors from Leader errors."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


_QUERY_EMBEDDING_INFLIGHT_LOCK = threading.Lock()
_QUERY_EMBEDDING_INFLIGHT: dict[
    tuple[int, int, str, str], asyncio.Future[_InflightEmbeddingOutcome]
] = {}


def is_transient_provider_failure(error: BaseException) -> bool:
    """Return True for transient upstream 502/503/504/Timeout/connection failures."""
    if isinstance(error, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    for attr in ("status_code", "status", "http_status", "code"):
        val = getattr(error, attr, None)
        if isinstance(val, int) and val in {429, 502, 503, 504}:
            return True
    resp = getattr(error, "response", None)
    if resp is not None:
        resp_status = getattr(resp, "status_code", None) or getattr(resp, "status", None)
        if isinstance(resp_status, int) and resp_status in {429, 502, 503, 504}:
            return True
    text = f"{type(error).__name__}: {error}"
    return bool(_TRANSIENT_PROVIDER_ERROR_RE.search(text))


@dataclass(slots=True)
class _BreakerState:
    consecutive_failures: int = 0
    open_until: float = 0.0
    half_open_in_flight: bool = False
    trip_count: int = 0
    last_reason: str = ""
    last_error: str = ""
    opened_at_wall: str = ""
    provider_obj_id: int | None = None


class RerankCircuitBreaker:
    """Thread-safe per-provider circuit breaker for failing/timing-out rerank/embedding providers.

    Tracks consecutive transport/timeout/provider exceptions across per-turn
    ``RetrievalEngine`` instances. Once ``failure_threshold`` consecutive failures
    occur, subsequent requests skip the provider call for ``cooldown_seconds``
    (optionally backing off exponentially up to ``max_cooldown_seconds`` on
    consecutive trips/failed probes), then allow a single half-open probe.
    """

    @staticmethod
    def _normalize_threshold(value: Any) -> int:
        if isinstance(value, bool):
            return 0
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    @staticmethod
    def _normalize_cooldown(value: Any) -> float:
        if isinstance(value, bool):
            return 0.0
        try:
            cooldown = float(value or 0.0)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if not math.isfinite(cooldown) or cooldown <= 0.0:
            return 0.0
        return cooldown

    def __init__(
        self,
        *,
        failure_threshold: int = 2,
        cooldown_seconds: float = 60.0,
        max_cooldown_seconds: float | None = None,
        backoff_factor: float = 2.0,
    ) -> None:
        self._lock = threading.Lock()
        self.failure_threshold = self._normalize_threshold(failure_threshold)
        self.cooldown_seconds = self._normalize_cooldown(cooldown_seconds)
        norm_max = (
            self._normalize_cooldown(max_cooldown_seconds)
            if max_cooldown_seconds is not None
            else self.cooldown_seconds
        )
        self.max_cooldown_seconds = max(self.cooldown_seconds, norm_max) if self.cooldown_seconds > 0.0 else 0.0
        try:
            factor = float(backoff_factor)
        except (TypeError, ValueError, OverflowError):
            factor = 2.0
        self.backoff_factor = factor if math.isfinite(factor) and factor >= 1.0 else 2.0
        self._states: dict[str, _BreakerState] = {}

    def configure(
        self,
        *,
        failure_threshold: int,
        cooldown_seconds: float,
        max_cooldown_seconds: float | None = None,
    ) -> None:
        """Update breaker thresholds dynamically without dropping active state."""
        with self._lock:
            self.failure_threshold = self._normalize_threshold(failure_threshold)
            self.cooldown_seconds = self._normalize_cooldown(cooldown_seconds)
            norm_max = (
                self._normalize_cooldown(max_cooldown_seconds)
                if max_cooldown_seconds is not None
                else self.cooldown_seconds
            )
            self.max_cooldown_seconds = max(self.cooldown_seconds, norm_max) if self.cooldown_seconds > 0.0 else 0.0
            if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
                self._states.clear()

    def _reset_if_reloaded(self, key: str, provider_obj_id: int | None) -> tuple[int | None, bool]:
        obj_id = None if provider_obj_id is None or isinstance(provider_obj_id, bool) else int(provider_obj_id)
        if obj_id is not None:
            state = self._states.get(key)
            if state is not None and state.provider_obj_id not in (None, obj_id):
                self._states.pop(key, None)
                return obj_id, True
        return obj_id, False

    def is_open(self, provider_id: str, *, now: float | None = None, provider_obj_id: int | None = None) -> bool:
        """Return True when ``provider_id`` is currently inside an open cooldown window."""
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        obj_id = None if provider_obj_id is None or isinstance(provider_obj_id, bool) else int(provider_obj_id)
        with self._lock:
            if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
                return False
            state = self._states.get(key)
            if state is None or state.open_until <= 0.0 or (obj_id is not None and state.provider_obj_id not in (None, obj_id)):
                return False
            return current < state.open_until

    def allow_request(self, provider_id: str, *, now: float | None = None, provider_obj_id: int | None = None) -> tuple[bool, bool]:
        """Return ``(allowed, is_half_open_probe)`` for ``provider_id``."""
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
                return True, False
            state = self._states.get(key)
            if state is None or state.open_until <= 0.0:
                self._reset_if_reloaded(key, provider_obj_id)
                return True, False
            if current < state.open_until:
                if self._reset_if_reloaded(key, provider_obj_id)[1]:
                    return True, False
                return False, False
            if state.half_open_in_flight:
                return False, False
            state.half_open_in_flight = True
            return True, True

    def record_success(self, provider_id: str, *, provider_obj_id: int | None = None) -> None:
        """Reset failure count and close the circuit after a successful response."""
        key = clean_text(provider_id, 160) or "<auto>"
        with self._lock:
            self._states.pop(key, None)

    def record_failure(self, provider_id: str, *, is_probe: bool = False, now: float | None = None, provider_obj_id: int | None = None) -> None:
        """Record a transport/timeout/provider exception and trip cooldown when needed."""
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
                self._states.pop(key, None)
                return
            obj_id, reloaded = self._reset_if_reloaded(key, provider_obj_id)
            state = self._states.get(key)
            if state is None:
                state = _BreakerState()
                self._states[key] = state
            if obj_id is not None:
                state.provider_obj_id = obj_id
            state.half_open_in_flight = False
            state.consecutive_failures += 1
            if (is_probe and not reloaded) or state.consecutive_failures >= self.failure_threshold:
                state.trip_count += 1
                scaled = self.cooldown_seconds * (self.backoff_factor ** max(0, state.trip_count - 1))
                effective_cooldown = (
                    min(self.max_cooldown_seconds, scaled)
                    if self.max_cooldown_seconds > 0.0
                    else self.cooldown_seconds
                )
                state.open_until = current + effective_cooldown

    def release_probe(self, provider_id: str) -> None:
        """Release an aborted half-open probe without counting cancellation as a failure."""
        key = clean_text(provider_id, 160) or "<auto>"
        with self._lock:
            state = self._states.get(key)
            if state is not None:
                state.half_open_in_flight = False


ProviderCircuitBreaker = RerankCircuitBreaker


class SummaryProviderCircuitBreaker(RerankCircuitBreaker):
    """Per-provider cross-session circuit breaker for summary LLM calls.

    - Normal transient failures (5xx/429/timeout) trip at ``failure_threshold``
      (default 5) with exponential cooldown ``300s -> 900s -> 1800s`` and a
      single half-open probe once cooldown elapses.
    - Quota / billing exhaustion (HTTP 402 or structured quota error codes)
      trips an immediate dedicated cooldown (>= 3600s) even on the first hit.
    """

    DEFAULT_FAILURE_THRESHOLD = 5
    DEFAULT_COOLDOWN_SECONDS = 300.0
    DEFAULT_MAX_COOLDOWN_SECONDS = 1800.0
    DEFAULT_BACKOFF_FACTOR = 3.0
    DEFAULT_QUOTA_COOLDOWN_SECONDS = 3600.0

    def __init__(
        self,
        *,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_cooldown_seconds: float = DEFAULT_MAX_COOLDOWN_SECONDS,
        backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
    ) -> None:
        super().__init__(
            failure_threshold=failure_threshold,
            cooldown_seconds=cooldown_seconds,
            max_cooldown_seconds=max_cooldown_seconds,
            backoff_factor=backoff_factor,
        )

    def configure(
        self,
        *,
        failure_threshold: int,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_cooldown_seconds: float | None = DEFAULT_MAX_COOLDOWN_SECONDS,
    ) -> None:
        """Update transient breaker thresholds while preserving active billing trips."""
        with self._lock:
            self.failure_threshold = self._normalize_threshold(failure_threshold)
            self.cooldown_seconds = self._normalize_cooldown(cooldown_seconds)
            norm_max = (
                self._normalize_cooldown(max_cooldown_seconds)
                if max_cooldown_seconds is not None
                else self.cooldown_seconds
            )
            self.max_cooldown_seconds = (
                max(self.cooldown_seconds, norm_max) if self.cooldown_seconds > 0.0 else 0.0
            )
            if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
                for key in list(self._states):
                    if self._states[key].last_reason != "quota_billing":
                        self._states.pop(key, None)

    def is_open(self, provider_id: str, *, now: float | None = None) -> bool:
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            state = self._states.get(key)
            if state is None or state.open_until <= 0.0:
                return False
            if (
                state.last_reason != "quota_billing"
                and (self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0)
            ):
                return False
            return current < state.open_until

    def allow_request(self, provider_id: str, *, now: float | None = None) -> tuple[bool, bool]:
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            state = self._states.get(key)
            if state is None or state.open_until <= 0.0:
                return True, False
            if (
                state.last_reason != "quota_billing"
                and (self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0)
            ):
                return True, False
            if current < state.open_until:
                return False, False
            if state.half_open_in_flight:
                return False, False
            state.half_open_in_flight = True
            return True, True

    def remaining_seconds(self, provider_id: str, *, now: float | None = None) -> float:
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            state = self._states.get(key)
            if state is None or state.open_until <= current:
                return 0.0
            return max(0.0, state.open_until - current)

    def record_transient_failure(
        self,
        provider_id: str,
        *,
        is_probe: bool = False,
        error: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a transient failure and return the resulting breaker status."""
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        safe_error = clean_text(redact_sensitive_text(str(error or "")), 240)
        with self._lock:
            if self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0:
                existing = self._states.get(key)
                if existing is not None and existing.last_reason != "quota_billing":
                    self._states.pop(key, None)
                return {
                    "provider_id": key,
                    "opened": False,
                    "newly_opened": False,
                    "remaining_seconds": 0,
                    "consecutive_failures": 0,
                    "trip_count": 0,
                    "reason": "transient",
                }
            state = self._states.get(key)
            if state is None:
                state = _BreakerState()
                self._states[key] = state
            was_open = state.open_until > current
            state.half_open_in_flight = False
            state.consecutive_failures += 1
            state.last_reason = "transient"
            if safe_error:
                state.last_error = safe_error
            opened = False
            if is_probe or state.consecutive_failures >= self.failure_threshold:
                state.trip_count += 1
                scaled = self.cooldown_seconds * (self.backoff_factor ** max(0, state.trip_count - 1))
                effective_cooldown = (
                    min(self.max_cooldown_seconds, scaled)
                    if self.max_cooldown_seconds > 0.0
                    else self.cooldown_seconds
                )
                state.open_until = current + effective_cooldown
                state.opened_at_wall = utc_now()
                opened = True
            remaining = max(0, int(math.ceil(state.open_until - current))) if state.open_until > current else 0
            return {
                "provider_id": key,
                "opened": opened or state.open_until > current,
                "newly_opened": opened and not was_open,
                "remaining_seconds": remaining,
                "consecutive_failures": state.consecutive_failures,
                "trip_count": state.trip_count,
                "reason": state.last_reason,
            }

    def trip_immediate(
        self,
        provider_id: str,
        *,
        cooldown_seconds: float = DEFAULT_QUOTA_COOLDOWN_SECONDS,
        reason: str = "quota_billing",
        error: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Immediately open a provider circuit for a dedicated long cooldown."""
        key = clean_text(provider_id, 160) or "<auto>"
        current = time.monotonic() if now is None else float(now)
        effective_cooldown = max(
            self.DEFAULT_QUOTA_COOLDOWN_SECONDS,
            self._normalize_cooldown(cooldown_seconds),
        )
        safe_reason = clean_text(reason, 60) or "quota_billing"
        safe_error = clean_text(redact_sensitive_text(str(error or "")), 240)
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = _BreakerState()
                self._states[key] = state
            was_open = state.open_until > current
            state.half_open_in_flight = False
            state.consecutive_failures += 1
            state.trip_count += 1
            state.last_reason = safe_reason
            if safe_error:
                state.last_error = safe_error
            state.open_until = max(state.open_until, current + effective_cooldown)
            state.opened_at_wall = utc_now()
            remaining = max(0, int(math.ceil(state.open_until - current)))
            return {
                "provider_id": key,
                "opened": True,
                "newly_opened": not was_open,
                "remaining_seconds": remaining,
                "consecutive_failures": state.consecutive_failures,
                "trip_count": state.trip_count,
                "reason": state.last_reason,
            }

    def status_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        """Return a read-only diagnostic snapshot of all tracked summary providers."""
        current = time.monotonic() if now is None else float(now)
        providers: dict[str, dict[str, Any]] = {}
        open_count = 0
        half_open_count = 0
        max_remaining = 0
        reasons: set[str] = set()
        with self._lock:
            for key, state in self._states.items():
                if (
                    state.last_reason != "quota_billing"
                    and (self.failure_threshold <= 0 or self.cooldown_seconds <= 0.0)
                ):
                    continue
                if state.open_until > current:
                    prov_state = "circuit_open"
                    remaining = max(1, int(math.ceil(state.open_until - current)))
                    open_count += 1
                    max_remaining = max(max_remaining, remaining)
                    if state.last_reason:
                        reasons.add(state.last_reason)
                elif state.open_until > 0.0:
                    prov_state = "half_open"
                    remaining = 0
                    half_open_count += 1
                    if state.last_reason:
                        reasons.add(state.last_reason)
                else:
                    prov_state = "closed"
                    remaining = 0
                if prov_state != "closed" or state.consecutive_failures > 0:
                    providers[key] = {
                        "state": prov_state,
                        "reason": state.last_reason or "transient",
                        "remaining_seconds": remaining,
                        "consecutive_failures": int(state.consecutive_failures),
                        "trip_count": int(state.trip_count),
                        "half_open_in_flight": bool(state.half_open_in_flight),
                        "opened_at": state.opened_at_wall,
                        "last_error": state.last_error,
                    }
            threshold = self.failure_threshold
            cooldown = self.cooldown_seconds
            max_cooldown = self.max_cooldown_seconds
        overall_state = (
            "circuit_open"
            if open_count > 0
            else "half_open"
            if half_open_count > 0
            else "closed"
        )
        return {
            "state": overall_state,
            "open": open_count > 0,
            "open_count": open_count,
            "half_open_count": half_open_count,
            "max_remaining_seconds": max_remaining,
            "reasons": sorted(reasons),
            "failure_threshold": threshold,
            "cooldown_seconds": cooldown,
            "max_cooldown_seconds": max_cooldown,
            "providers": providers,
        }


class RetrievalEngine:
    DEFAULT_MATERIALIZE_LIMIT = 2000
    DEFAULT_FTS_CANDIDATE_LIMIT = 1200
    MAX_BLOCKED_INDEX_PER_RULE = 5000
    # Recall sources that were selected because of the query itself. The
    # importance-priority and current-window scans are session state, not query
    # evidence, so they stay out of IDF statistics and route agreement.
    _QUERY_AWARE_ROUTE_SOURCES = frozenset({"fts", "keyword", "vector", "time_window"})
    _QUERY_AWARE_ROUTE_FAMILIES = frozenset({"lexical", "vector", "time"})
    def __init__(
        self,
        store: MemoryStore,
        policy: VisibilityPolicy,
        *,
        retrieval_mode: str = "auto",
        rerank_provider: Any = None,
        rerank_provider_id: str = "",
        rerank_candidate_multiplier: int = 5,
        rerank_candidate_limit: int = 32,
        rerank_prefusion_window: int | None = None,
        rerank_timeout_ms: int = MAX_MODEL_CALL_TIMEOUT_MS,
        rerank_circuit_breaker: RerankCircuitBreaker | None = None,
        embedding_circuit_breaker: RerankCircuitBreaker | None = None,
        latency_budget_ms: int = 0,
        query_vector_cache_ttl_seconds: float = 0.0,
        query_vector_cache: dict[Any, tuple[float, list[float]]] | None = None,
        embedding_provider: Any = None,
        embedding_provider_id: str = "",
        embedding_enabled: bool = False,
        embedding_candidate_limit: int = 1200,
        embedding_top_k: int = 32,
        embedding_score_threshold: float = 0.30,
        embedding_weight: float = 0.55,
        embedding_timeout_ms: int = MAX_MODEL_CALL_TIMEOUT_MS,
        embedding_max_text_chars: int = 1200,
        current_window_candidate_limit: int = 600,
        keyword_fallback_min_fts_candidates: int = 80,
        materialize_candidate_limit: int | None = None,
        fts_candidate_limit: int | None = None,
        knowledge_graph_enabled: bool = True,
        knowledge_graph_expansion_limit: int = 12,
        group_person_expansion_enabled: bool = False,
        private_topology_enabled: bool = True,
        group_topology_enabled: bool = True,
        usage_recorder: Any | None = None,
        auth_status_observer: Any | None = None,
        relax_keyword_min_hits: bool = False,
        proactive_message_score_penalty: float = 1.0,
        dedupe_content_ratio: float = 0.0,
        non_conversation_budget: int = 2,
        anchor_floor_enabled: bool = False,
        scope_bonus_scale: float = 0.2,
        mmr_redundancy_weight: float = 0.35,
        source_surface_priority: str = "equal",
        source_surface_weight: float = 1.0,
        source_surface_weights: Mapping[str, float] | None = None,
        source_surface_names: Iterable[str] | None = None,
        bm25_k1: float = 1.2,
        bm25_b: float = 0.75,
        graph_ppr_enabled: bool = True,
        graph_ppr_damping: float = DEFAULT_PPR_DAMPING,
        graph_ppr_max_iters: int = DEFAULT_PPR_MAX_ITERS,
        graph_ppr_max_hops: int = DEFAULT_PPR_MAX_HOPS,
        graph_ppr_max_slots: int = DEFAULT_MAX_GRAPH_SLOTS,
        graph_ppr_coverage_threshold: float = DEFAULT_COVERAGE_SUFFICIENT_THRESHOLD,
        mad_rrf_fusion_enabled: bool = True,
        mad_rrf_blend: float = 0.35,
        mad_rrf_k: int = DEFAULT_RRF_K,
        multi_turn_window_enabled: bool = True,
        csls_hubness_enabled: bool = True,
    ):
        self.store = store
        self.policy = policy
        self.retrieval_mode = clean_text(retrieval_mode or "auto", 40).lower()
        if self.retrieval_mode not in {"auto", "basic", "rerank"}:
            self.retrieval_mode = "auto"
        self.rerank_provider = rerank_provider
        self.rerank_provider_id = clean_text(rerank_provider_id, 160)
        self.rerank_candidate_multiplier = max(1, int(rerank_candidate_multiplier or 5))
        self.rerank_candidate_limit = max(1, int(rerank_candidate_limit or 32))
        self._explicit_rerank_prefusion_window = rerank_prefusion_window is not None
        self.rerank_prefusion_window = (
            max(4, int(rerank_prefusion_window))
            if rerank_prefusion_window is not None
            else self.rerank_candidate_limit
        )
        self.rerank_timeout_ms = bounded_model_call_timeout_ms(rerank_timeout_ms)
        self.rerank_circuit_breaker = rerank_circuit_breaker
        self.embedding_circuit_breaker = embedding_circuit_breaker
        # A latency budget is spent on optional model calls, never on results.
        # Lowering top_k to go faster removes exactly the context this plugin
        # exists to supply, so the speed has to come from somewhere else.
        self.latency_budget_ms = max(0, int(latency_budget_ms or 0))
        self._latency_started_at: float | None = None
        self.query_vector_cache_ttl_seconds = max(
            0.0, float(query_vector_cache_ttl_seconds or 0.0)
        )
        self._query_vector_cache: dict[Any, tuple[float, list[float]]] = (
            query_vector_cache if query_vector_cache is not None else {}
        )
        self.embedding_provider = embedding_provider
        self.embedding_provider_id = clean_text(embedding_provider_id, 160)
        self.embedding_enabled = bool(embedding_enabled)
        self.embedding_candidate_limit = max(1, int(embedding_candidate_limit or 1200))
        self.embedding_top_k = max(1, int(embedding_top_k or 32))
        self.embedding_score_threshold = max(0.0, min(1.0, float(embedding_score_threshold or 0.0)))
        self.embedding_weight = max(0.0, min(2.0, float(embedding_weight or 0.0)))
        self.embedding_timeout_ms = bounded_model_call_timeout_ms(embedding_timeout_ms)
        self.embedding_max_text_chars = max(200, int(embedding_max_text_chars or 1200))
        self._materialize_candidate_limit_override = (
            max(200, min(5000, int(materialize_candidate_limit)))
            if materialize_candidate_limit is not None
            else None
        )
        self.fts_candidate_limit = (
            max(100, min(5000, int(fts_candidate_limit)))
            if fts_candidate_limit is not None
            else self.DEFAULT_FTS_CANDIDATE_LIMIT
        )
        self.current_window_candidate_limit = max(1, int(current_window_candidate_limit or 600))
        self.keyword_fallback_min_fts_candidates = max(
            0,
            int(keyword_fallback_min_fts_candidates or 0),
        )
        self.knowledge_graph_enabled = bool(knowledge_graph_enabled)
        self.knowledge_graph_expansion_limit = max(0, int(knowledge_graph_expansion_limit or 0))
        self.group_person_expansion_enabled = bool(group_person_expansion_enabled)
        self.private_topology_enabled = bool(private_topology_enabled)
        self.group_topology_enabled = bool(group_topology_enabled)
        self.usage_recorder = usage_recorder if callable(usage_recorder) else None
        self.auth_status_observer = auth_status_observer if callable(auth_status_observer) else None
        # relax_keyword_min_hits=False 时词法复核 min_hits 与历史版本完全一致；
        # 开启后把 temporal_aggregate/exact_phrases/长词 分支的 min_hits 降到 1，
        # 让语义相关但关键词不重叠的候选更容易通过词法复核。
        self.relax_keyword_min_hits = bool(relax_keyword_min_hits)
        # proactive_message_score_penalty：proactive_message（主动消息原文）类记忆的评分乘数。
        # 1.0=不降权（历史行为）；<1.0 降权；0=完全排除。
        raw_proactive_penalty = (
            1.0
            if proactive_message_score_penalty is None
            else float(proactive_message_score_penalty)
        )
        self.proactive_message_score_penalty = max(0.0, min(1.0, raw_proactive_penalty))
        # dedupe_content_ratio：检索结果内容级去重阈值（规范化文本 difflib ratio）。
        # 0.0=关闭（历史行为）；>0 时同主题高相似候选只保留评分最高的一条。
        self.dedupe_content_ratio = max(0.0, min(1.0, float(dedupe_content_ratio or 0.0)))
        # Bot self-timeline records are useful context, but should not crowd
        # out user/query evidence in ordinary questions. Explicit self-timeline
        # queries remove this cap via capped_slots.
        self.non_conversation_budget = max(0, min(12, int(non_conversation_budget or 0)))
        # R5：人工词法锚定默认关闭。开启后 _apply_anchor_floor 才允许把被
        # rerank 模型挤出窗口的强词法命中换回窗口；默认关闭表示完全信任
        # rerank 排序，不再用启发式「人工锚定」改写模型结果。
        self.anchor_floor_enabled = bool(anchor_floor_enabled)
        # R6：scope 同源加分（同 session/同 user/同群/bot_self）整体缩放系数。
        # 历史值分别是 +0.25/+0.15/+0.15/+0.08，硬偏置会把「同窗口但无关」
        # 的记忆顶到「跨窗口但强相关」之前。默认 0.2 把最强项压到 +0.05，
        # 让 scope 只做轻微平手裁决；设为 1.0 可恢复历史行为。
        self.scope_bonus_scale = max(0.0, min(1.0, float(scope_bonus_scale if scope_bonus_scale is not None else 0.2)))
        # R7：MMR 去冗余权重。0.16 太轻，高冗余的两条会一起进 top_k；
        # 默认 0.35 让「重复内容」在价值上明显低于「新信息」。
        self.mmr_redundancy_weight = max(0.0, min(1.0, float(mmr_redundancy_weight if mmr_redundancy_weight is not None else 0.35)))
        # source_surface_*：按来源面（游戏内 / QQ / 第三方）区分主次。
        # priority="equal"（默认）或 weight>=1.0 且没有显式权重表时完全不分主次，
        # 评分与诊断串与旧版逐字节一致。names 是已注册来源名，未声明来源按 1.0
        # 计权并记一条 warning，而不是被规则顺手降权。
        self.source_surface_names = frozenset(
            clean_text(name, 40).lower()
            for name in (source_surface_names or ())
            if clean_text(name, 40)
        )
        chosen = clean_text(source_surface_priority, 40).lower() or "equal"
        if chosen != "equal" and chosen not in self.source_surface_names:
            chosen = "equal"
        self.source_surface_priority = chosen
        try:
            raw_surface_weight = float(source_surface_weight)
        except (TypeError, ValueError):
            raw_surface_weight = 1.0
        if raw_surface_weight != raw_surface_weight:  # NaN
            raw_surface_weight = 1.0
        self.source_surface_weight = max(0.0, min(1.0, raw_surface_weight))
        surface_weights: dict[str, float] = {}
        for weight_name, weight_value in (source_surface_weights or {}).items():
            key = clean_text(weight_name, 40).lower()
            if not key:
                continue
            try:
                surface_weights[key] = max(0.0, min(1.0, float(weight_value)))
            except (TypeError, ValueError):
                continue
        self.source_surface_weights = surface_weights

        # R1：BM25 参数（k1 饱和、b 长度归一化）。b=0 会退化成纯词频，
        # 长文档会靠「什么词都有」占便宜，所以默认 b=0.75。
        self.bm25_k1 = max(0.0, min(8.0, float(bm25_k1 if bm25_k1 is not None else 1.2)))
        self.bm25_b = max(0.0, min(1.0, float(bm25_b if bm25_b is not None else 0.75)))
        self.graph_ppr_enabled = bool(graph_ppr_enabled)
        self.graph_ppr_damping = max(0.05, min(0.98, float(graph_ppr_damping or DEFAULT_PPR_DAMPING)))
        self.graph_ppr_max_iters = max(1, min(30, int(graph_ppr_max_iters or DEFAULT_PPR_MAX_ITERS)))
        self.graph_ppr_max_hops = max(1, min(5, int(graph_ppr_max_hops or DEFAULT_PPR_MAX_HOPS)))
        self.graph_ppr_max_slots = max(0, min(4, int(graph_ppr_max_slots if graph_ppr_max_slots is not None else DEFAULT_MAX_GRAPH_SLOTS)))
        self.graph_ppr_coverage_threshold = max(
            0.1,
            min(1.0, float(graph_ppr_coverage_threshold if graph_ppr_coverage_threshold is not None else DEFAULT_COVERAGE_SUFFICIENT_THRESHOLD)),
        )
        self.mad_rrf_fusion_enabled = bool(mad_rrf_fusion_enabled)
        self.mad_rrf_blend = max(0.0, min(1.0, float(mad_rrf_blend if mad_rrf_blend is not None else 0.35)))
        self.mad_rrf_k = max(1, int(mad_rrf_k or DEFAULT_RRF_K))
        self.multi_turn_window_enabled = bool(multi_turn_window_enabled)
        self.csls_hubness_enabled = bool(csls_hubness_enabled)
        self.last_ppr_trace: dict[str, Any] = {}
        self._last_ppr_result: PPRDiffusionResult | None = None
        self._last_ppr_seed_labels: list[str] = []
        self._rank_path_info: dict[str, Any] = {}
        self.last_blocked_index: dict[str, list[dict[str, str]]] = {}
        self._stage_timings_raw: dict[str, float] = {}
        self.last_stage_timings_ms: dict[str, float] = {}
        self.last_intent_profile: dict[str, Any] = {}
        self.last_evt_gate: dict[str, Any] | None = None
        # haystack 缓存：同一 (memory.id, updated_at) 在一次召回内会被
        # _term_document_stats/_score/MMR features 多次重建，按键复用可省去
        # 重复的字段拼接与 lower()。以锁保护以便在线程池中安全访问。
        # 引擎每次召回都会重建，实例内缓存只活一次调用；store 提供共享缓存
        # 时优先使用它，条目由同一条失效广播随其它投影一起清除。
        self._haystack_cache: dict[tuple[str, str], str] = {}
        self._haystack_cache_lock = threading.Lock()
        self._shared_haystack_cache = getattr(store, "haystack_cache", None)
        self.last_path_info: dict[str, Any] = {
            "mode": self.retrieval_mode,
            "path": "basic",
            "provider_id": self.rerank_provider_id,
            "reason": "not_started",
            "rerank_applied": False,
            "embedding_enabled": self.embedding_enabled,
            "embedding_provider_id": self.embedding_provider_id,
            "embedding_reason": "not_started",
            "private_topology_enabled": self.private_topology_enabled,
            "group_topology_enabled": self.group_topology_enabled,
        }

    @property
    def materialize_candidate_limit(self) -> int:
        if self._materialize_candidate_limit_override is None:
            return max(1, int(self.DEFAULT_MATERIALIZE_LIMIT))
        # Keep test monkeypatching of RetrievalEngine.DEFAULT_MATERIALIZE_LIMIT working.
        if (
            int(type(self).DEFAULT_MATERIALIZE_LIMIT) != 2000
            and self._materialize_candidate_limit_override == 2000
        ):
            return max(1, int(type(self).DEFAULT_MATERIALIZE_LIMIT))
        return self._materialize_candidate_limit_override

    async def search(
        self,
        query: str,
        ctx: SessionContext,
        top_k: int = 6,
        *,
        time_intent: TimeIntent | None = None,
        recent_turns: Sequence[str] | None = None,
        reply_context: str = "",
    ) -> list[SearchResult]:
        diag_kwargs: dict[str, Any] = {"time_intent": time_intent}
        if recent_turns:
            diag_kwargs["recent_turns"] = recent_turns
        if reply_context:
            diag_kwargs["reply_context"] = reply_context
        results, _blocked = await self.search_with_diagnostics(
            query, ctx, top_k, **diag_kwargs
        )
        return results

    async def revalidate_cached_results(
        self,
        results: list[SearchResult],
        ctx: SessionContext,
        *,
        private_slots: bool = False,
        association_policy: dict[str, Any] | None = None,
    ) -> list[SearchResult]:
        """Refresh cached rows and re-run current visibility and ACL checks."""
        memory_ids = [
            clean_text(getattr(getattr(item, "memory", None), "id", ""), 120)
            for item in results or []
        ]
        current = await self.store.get_memories_by_ids([memory_id for memory_id in memory_ids if memory_id])
        acl_state = await self._acl_state() if self.policy.enable_acl_rules else self._empty_acl_state()
        ctx_env = ScopeEnvelope.from_context(ctx)
        validated: list[SearchResult] = []
        for item, memory_id in zip(results or [], memory_ids):
            memory = current.get(memory_id)
            if memory is None:
                continue
            visible_reason, blocked_reason = self._search_visibility_reason(
                memory, ctx, acl_state, ctx_env=ctx_env
            )
            if not visible_reason or blocked_reason:
                continue
            association = item.reason.startswith("slot=memory_association;")
            if private_slots:
                if association != self.is_other_group_memory(memory, ctx):
                    continue
                if association and memory_ref(item.memory) != memory_ref(memory):
                    continue
            item.memory = memory
            if private_slots and association:
                if await self._select_private_association([item], ctx, association_policy) is None:
                    continue
            validated.append(item)
        return validated

    async def revalidate_cached_diagnostics(
        self,
        blocked: list[dict[str, Any]],
        ctx: SessionContext,
    ) -> list[dict[str, Any]]:
        """Drop cached diagnostic snippets that are no longer readable."""
        memory_ids = [clean_text(item.get("id"), 120) for item in blocked if isinstance(item, dict)]
        current = await self.store.get_memories_by_ids([memory_id for memory_id in memory_ids if memory_id])
        acl_state = await self._acl_state() if self.policy.enable_acl_rules else self._empty_acl_state()
        ctx_env = ScopeEnvelope.from_context(ctx)
        validated: list[dict[str, Any]] = []
        for item in blocked or []:
            if not isinstance(item, dict):
                continue
            memory_id = clean_text(item.get("id"), 120)
            if not memory_id:
                validated.append({**item, "content": ""})
                continue
            memory = current.get(memory_id)
            if memory is None:
                continue
            visible_reason, blocked_reason = self._search_visibility_reason(
                memory, ctx, acl_state, ctx_env=ctx_env
            )
            if not visible_reason or blocked_reason:
                continue
            validated.append({**item, "content": clean_text(memory.content, 240)})
        return validated

    @staticmethod
    def _blocked_rule_code(reason: str) -> str:
        text = clean_text(reason, 240)
        if not text:
            return "unknown"
        head = text.split(";", 1)[0].split(" ", 1)[0]
        if ":" in head:
            head = head.split(":", 1)[0]
        return head or "unknown"

    @staticmethod
    def _prefilter_rule_stage(code: str) -> str:
        normalized = clean_text(code, 180)
        if normalized.startswith(("validity=", "sensitivity=", "owner_bot_", "persona_", "lifecycle_")):
            return "lifecycle"
        if normalized.startswith(("acl_", "unknown_visibility")) or normalized in {
            "archived",
            "pending_review",
            "raw_event_disabled",
            "internal",
            "strict_session_missing",
            "strict_session_mismatch",
            "other_platform",
            "other_legacy_together_session",
            "bot_self",
            "other_person",
            "private_pair_not_current_private",
            "other_private_pair",
            "other_group_public",
            "other_group_audience",
            "cross_window_sensitive",
            "group_private_memory_actor_not_current_sender",
            "other_bot_owner",
            "ambiguous_bot_owner",
            "not_visible",
            "placeholder_memory",
        }:
            return "visibility"
        return "prefilter"

    @staticmethod
    def _parse_keyword_hit_counts(reason: str) -> tuple[int | None, int | None]:
        match = re.search(r"\bhits=(\d+)/(\d+)\b", clean_text(reason, 240))
        if not match:
            return None, None
        return int(match.group(1)), int(match.group(2))

    async def filter_visible_candidates(
        self,
        candidates: list[MemoryRecord],
        ctx: SessionContext,
        *,
        reason: str = "navigation_candidate",
        include_core_memory: bool = False,
    ) -> tuple[list[SearchResult], list[dict[str, Any]]]:
        """Apply the current visibility and ACL state to externally selected rows.

        Graph navigation and direct-ID lookups must pass through the same policy
        as ordinary retrieval. This helper intentionally returns no blocked
        content so callers cannot turn visibility diagnostics into a side
        channel.
        """
        acl_state = await self._acl_state() if self.policy.enable_acl_rules else self._empty_acl_state()
        ctx_env = ScopeEnvelope.from_context(ctx)
        admin_read_all = bool(getattr(self.policy, "admin_read_all", False))
        visible: list[SearchResult] = []
        blocked: list[dict[str, Any]] = []
        seen: set[str] = set()
        route_reason = clean_text(reason, 240) or "navigation_candidate"
        for memory in candidates or []:
            memory_id = clean_text(getattr(memory, "id", ""), 120)
            if not memory_id or memory_id in seen:
                continue
            seen.add(memory_id)
            if is_memory_placeholder(memory):
                blocked.append(
                    {
                        "id": memory_id,
                        "reason": "placeholder_memory",
                        "content": "",
                        "stage": "visibility",
                        "rule_code": "placeholder_memory",
                    }
                )
                continue
            record_env, specific_bot_ids = ScopeEnvelope.from_record_with_bot_ids(memory)
            explicit_person_link = self.policy.explicit_person_link_matches(
                memory,
                ctx,
                record_env=record_env,
                ctx_env=ctx_env,
            )
            # One question, one answer: cross-platform candidates survive only
            # when the platform difference is backed by explicit identity
            # evidence (see VisibilityPolicy.platform_identity_allows). Admin
            # full-library diagnostics bypass platform and bot-owner gates here
            # just as VisibilityPolicy.is_visible() does.
            if not admin_read_all:
                if not self.policy.platform_identity_allows(
                    memory,
                    ctx,
                    record_env=record_env,
                    ctx_env=ctx_env,
                ):
                    blocked.append(
                        {
                            "id": memory_id,
                            "reason": "other_platform",
                            "content": "",
                            "stage": "visibility",
                            "rule_code": "other_platform",
                        }
                    )
                    continue
                owner_visible, owner_reason = self.policy._bot_owner_visible(
                    memory,
                    ctx,
                    record_env=record_env,
                    ctx_env=ctx_env,
                    specific_bot_ids=specific_bot_ids,
                )
                if not owner_visible and not explicit_person_link:
                    reason_text = clean_text(owner_reason or "other_bot_owner", 180)
                    blocked.append(
                        {
                            "id": memory_id,
                            "reason": reason_text,
                            "content": "",
                            "stage": "visibility",
                            "rule_code": self._blocked_rule_code(reason_text),
                        }
                    )
                    continue
            visibility_reason, blocked_reason = self._search_visibility_reason(
                memory,
                ctx,
                acl_state,
                include_core_memory=include_core_memory,
                ctx_env=ctx_env,
                record_env=record_env,
                specific_bot_ids=specific_bot_ids,
            )
            if not visibility_reason:
                reason_text = clean_text(blocked_reason or "not_visible", 180)
                blocked.append(
                    {
                        "id": memory_id,
                        "reason": reason_text,
                        "content": "",
                        "stage": "visibility",
                        "rule_code": self._blocked_rule_code(reason_text),
                    }
                )
                continue
            score = max(
                0.01,
                min(
                    1.0,
                    (float(getattr(memory, "confidence", 0.0) or 0.0) * 0.6)
                    + (float(getattr(memory, "importance", 0.0) or 0.0) * 0.4),
                ),
            )
            visible.append(
                SearchResult(
                    memory=memory,
                    score=score,
                    reason=f"{visibility_reason};candidate_route={route_reason}",
                )
            )
        return visible, blocked

    async def search_with_diagnostics(
        self,
        query: str,
        ctx: SessionContext,
        top_k: int = 6,
        *,
        time_intent: TimeIntent | None = None,
        target_filter: Any = None,
        recent_turns: Sequence[str] | None = None,
        reply_context: str = "",
    ) -> tuple[list[SearchResult], list[dict[str, str]]]:
        total_started = time.perf_counter()
        self.start_latency_budget()
        prev_target = getattr(self, "_active_has_target_filter", False)
        self._active_has_target_filter = target_filter is not None
        try:
            rank_kwargs: dict[str, Any] = {"time_intent": time_intent}
            if target_filter is not None:
                rank_kwargs["target_filter"] = target_filter
            if recent_turns:
                rank_kwargs["recent_turns"] = recent_turns
            if reply_context:
                rank_kwargs["reply_context"] = reply_context
            results, blocked = await self._rank_candidates(query, ctx, **rank_kwargs)
        finally:
            self._active_has_target_filter = prev_target
        rerank_started = time.perf_counter()
        results = await self._maybe_rerank_results(
            query,
            results,
            max(1, int(top_k or 1)),
            reply_context=reply_context,
        )
        rerank_ms = (time.perf_counter() - rerank_started) * 1000.0
        budget_started = time.perf_counter()
        # relax：内容级去重（规范化文本 difflib ratio >= 阈值时只留评分最高者）。
        # 默认 0.0 关闭，行为与历史版本完全一致；MMR 多样化仍然保留。
        if self.dedupe_content_ratio > 0:
            results = await self._dedupe_by_content_async(results, self.dedupe_content_ratio)
        results = await self._mmr_diversify_async(results, max(1, int(top_k or 1)))
        selected = results[: max(1, int(top_k or 1))]
        selected, mutable_blocked = self._collapse_mutable_fact_results(
            query, ctx, selected, time_intent=time_intent
        )
        blocked.extend(mutable_blocked)
        self._append_blocked_index_items(mutable_blocked, default_stage="scoring")
        selected, source_blocked = self._collapse_redundant_source_results(selected)
        blocked.extend(source_blocked)
        self._append_blocked_index_items(source_blocked, default_stage="scoring")
        selected = await self._apply_posterior_graph_fill(
            query,
            ctx,
            selected,
            top_k=max(1, int(top_k or 1)),
            time_intent=time_intent,
        )
        budget_ms = (time.perf_counter() - budget_started) * 1000.0
        self._finalize_stage_timings(
            rerank_ms=rerank_ms,
            budget_ms=budget_ms,
            total_ms=(time.perf_counter() - total_started) * 1000.0,
        )
        return selected, blocked

    @staticmethod
    def is_other_group_memory(memory: MemoryRecord, ctx: SessionContext) -> bool:
        return (
            memory.scope == "group"
            and memory.visibility == "group_public"
            and not VisibilityPolicy.speaker_participated_in_group_memory(memory, ctx)
        )

    async def _select_private_association(
        self,
        candidates: Iterable[SearchResult],
        ctx: SessionContext,
        policy: dict[str, Any] | None,
    ) -> SearchResult | None:
        if not policy or not policy["enabled"] or ctx.strict_session_only:
            return None
        checked: set[tuple[str, str]] = set()
        for item in candidates:
            memory = item.memory
            window = (memory.group_id, memory.session_id)
            if (
                not memory.group_id
                or not memory.session_id
                or window in checked
                or memory.group_id in policy["denied_groups"]
                or not VisibilityPolicy.public_group_participants(memory)
                or VisibilityPolicy.is_cross_window_sensitive(memory, strict_group_private=True)
                or not evaluate_memory_lifecycle(memory, ctx).eligible
            ):
                continue
            if memory.group_id in policy["allowed_groups"]:
                return item
            checked.add(window)
            if await self.store.has_group_participation(ctx, memory):
                return item
        return None

    def _association_matches_topic(self, item: SearchResult, terms: list[str]) -> bool:
        # Use the normal scorer's thresholded semantic channel. A single common
        # bigram from a contextual or time-window query is weak evidence.
        if not terms:
            return False
        if "vector" in (item.score_breakdown or {}).get("channels", ()):
            return True
        haystack = self._haystack(item.memory)
        matched = [term for term in terms if not term.isdigit() and term in haystack]
        return len(matched) >= 2 or any(len(term) >= 3 for term in matched)

    async def search_by_slots(
        self,
        query: str,
        ctx: SessionContext,
        *,
        slot_limits: dict[str, int],
        total_limit: int = 6,
        time_intent: TimeIntent | None = None,
        capped_slots: set[str] | None = None,
        association_policy: dict[str, Any] | None = None,
        target_filter: Any = None,
        recent_turns: Sequence[str] | None = None,
        reply_context: str = "",
    ) -> tuple[list[SearchResult], list[dict[str, Any]], dict[str, list[SearchResult]]]:
        total_started = time.perf_counter()
        self.start_latency_budget()
        prev_target = getattr(self, "_active_has_target_filter", False)
        self._active_has_target_filter = target_filter is not None
        try:
            rank_kwargs: dict[str, Any] = {"time_intent": time_intent}
            if target_filter is not None:
                rank_kwargs["target_filter"] = target_filter
            if recent_turns:
                rank_kwargs["recent_turns"] = recent_turns
            if reply_context:
                rank_kwargs["reply_context"] = reply_context
            ranked, blocked = await self._rank_candidates(query, ctx, **rank_kwargs)
        finally:
            self._active_has_target_filter = prev_target
        private_slots = (
            ctx.scope == "private"
            and target_filter is None
            and not self.policy.admin_read_all
            and self.policy.allow_group_public_in_private
        )
        associations: list[SearchResult] = []
        if private_slots:
            # Keep third-party rows out of reranking, MMR and every normal slot.
            primary: list[SearchResult] = []
            for item in ranked:
                if self.is_other_group_memory(item.memory, ctx):
                    associations.append(item)
                else:
                    primary.append(item)
            ranked = primary
        total = max(1, int(total_limit or 1))
        rerank_started = time.perf_counter()
        ranked = await self._maybe_rerank_results(query, ranked, total, reply_context=reply_context)
        rerank_ms = (time.perf_counter() - rerank_started) * 1000.0
        budget_started = time.perf_counter()
        ranked = await self._mmr_diversify_async(ranked, min(len(ranked), max(total * 6, 24)))
        allow_profile_fallback = self._query_allows_profile_fallback(query)
        block_profile_retrieval = self._query_blocks_profile_retrieval(query)
        target_person_profile_fallback = bool(
            target_filter is not None
            and clean_text(getattr(target_filter, "user_id", ""), 160)
        )

        def selectable_for_slot(item: SearchResult, slot: str) -> bool:
            if slot != "user_profile":
                return True
            memory_type = clean_text(
                getattr(item.memory, "memory_type", ""), 80
            ).lower()
            result_reason = clean_text(getattr(item, "reason", ""), 1600).lower()
            if (
                "group_current_speaker_profile_fallback" in result_reason
                or "group_shareable_stable_fallback" in result_reason
            ):
                return True
            if memory_type in PROFILE_MEMORY_TYPES and block_profile_retrieval:
                return False
            if allow_profile_fallback:
                return True
            if (
                target_person_profile_fallback
                and "target_person_subpool_fallback" in result_reason
            ):
                return True
            return (
                memory_type not in PROFILE_MEMORY_TYPES
                or self._profile_result_has_relevance(item)
            )
        enforced_caps = {clean_text(slot, 60) for slot in (capped_slots or set()) if clean_text(slot, 60)}
        slot_order = [
            "open_loop",
            "self_timeline",
            "user_profile",
            "current_window",
            "conversation_summary",
            "stable_memory",
        ]
        selected: list[SearchResult] = []
        selected_ids: set[str] = set()
        slot_map: dict[str, list[SearchResult]] = {slot: [] for slot in slot_order}
        # ``open_loop`` is usually derived from the conversation itself and
        # remains part of query evidence.  Only Bot-owned/non-dialogue records
        # in ``self_timeline`` consume this separate budget.
        secondary_slots = {"self_timeline"}

        def secondary_allowed(slot: str) -> bool:
            if slot not in secondary_slots or slot not in enforced_caps:
                return True
            used = sum(len(slot_map.get(name, [])) for name in secondary_slots)
            return used < self.non_conversation_budget

        # Give every available slot one chance before any slot spends the rest
        # of its normal budget. This keeps later summary and stable-memory
        # slots visible when several earlier slots also have candidates.
        for slot in slot_order:
            limit = max(0, int(slot_limits.get(slot, 0) or 0))
            if len(selected) >= total:
                break
            if limit <= 0:
                continue
            item = next(
                (
                    candidate
                    for candidate in ranked
                    if candidate.memory.id not in selected_ids
                    and self._slot_for_memory(candidate.memory, ctx) == slot
                    and selectable_for_slot(candidate, slot)
                    and secondary_allowed(slot)
                ),
                None,
            )
            if item is None:
                continue
            item.reason = self._with_slot_reason(item.reason, slot)
            slot_map[slot].append(item)
            selected.append(item)
            selected_ids.add(item.memory.id)

        for slot in slot_order:
            limit = max(0, int(slot_limits.get(slot, 0) or 0))
            if limit <= 0:
                continue
            for item in ranked:
                if len(selected) >= total or len(slot_map[slot]) >= limit:
                    break
                if item.memory.id in selected_ids:
                    continue
                if self._slot_for_memory(item.memory, ctx) != slot:
                    continue
                if not selectable_for_slot(item, slot):
                    continue
                if not secondary_allowed(slot):
                    continue
                item.reason = self._with_slot_reason(item.reason, slot)
                slot_map[slot].append(item)
                selected.append(item)
                selected_ids.add(item.memory.id)

        # After giving every eligible slot room, fill any remaining places by
        # relevance. Keep explicitly bounded slots inside their configured budget.
        if len(selected) < total:
            for item in ranked:
                if len(selected) >= total:
                    break
                if item.memory.id in selected_ids:
                    continue
                slot = self._slot_for_memory(item.memory, ctx)
                if not selectable_for_slot(item, slot):
                    continue
                slot_limit = max(0, int(slot_limits.get(slot, 0) or 0))
                if slot_limit <= 0:
                    continue
                if slot in enforced_caps and len(slot_map.get(slot, [])) >= slot_limit:
                    continue
                if not secondary_allowed(slot):
                    continue
                item.reason = self._with_slot_reason(item.reason, slot)
                slot_map.setdefault(slot, []).append(item)
                selected.append(item)
                selected_ids.add(item.memory.id)

        selected, mutable_blocked, slot_map = self._collapse_mutable_fact_slots(
            query, ctx, selected, slot_map, time_intent=time_intent
        )
        blocked.extend(mutable_blocked)
        self._append_blocked_index_items(mutable_blocked, default_stage="scoring")
        selected, source_blocked, slot_map = self._collapse_redundant_source_slots(selected, slot_map)
        blocked.extend(source_blocked)
        self._append_blocked_index_items(source_blocked, default_stage="scoring")
        before_fill_ids = {item.memory.id for item in selected}
        selected = await self._apply_posterior_graph_fill(
            query,
            ctx,
            selected,
            top_k=total,
            time_intent=time_intent,
        )
        if private_slots:
            selected = [item for item in selected if not self.is_other_group_memory(item.memory, ctx)]
        for item in selected:
            if item.memory.id not in before_fill_ids:
                fill_slot = self._slot_for_memory(item.memory, ctx)
                item.reason = self._with_slot_reason(item.reason, fill_slot)
                slot_map.setdefault(fill_slot, []).append(item)
        # Only an unused place after graph fill can become an anonymous hint.
        if associations and len(selected) < total and slot_limits.get("memory_association", 0) > 0:
            terms = self._terms(query)
            matches = (item for item in associations if self._association_matches_topic(item, terms))
            association = await self._select_private_association(matches, ctx, association_policy)
            if association is not None:
                association.reason = self._with_slot_reason(association.reason, "memory_association")
                slot_map["memory_association"] = [association]
                selected.append(association)
        selected_ids = {item.memory.id for item in selected}
        slot_capped: list[dict[str, Any]] = []
        for slot in sorted(slot_limits):
            limit = max(0, int(slot_limits.get(slot, 0) or 0))
            if limit <= 0 or len(slot_map.get(slot, [])) < limit:
                continue
            omitted = 0
            for candidate in ranked:
                if candidate.memory.id in selected_ids:
                    continue
                if self._slot_for_memory(candidate.memory, ctx) != slot:
                    continue
                if not selectable_for_slot(candidate, slot):
                    continue
                cap_code = f"slot_capped:{slot}"
                self._record_blocked_index_entry(
                    self.last_blocked_index,
                    cap_code,
                    candidate.memory.id,
                    reason=f"slot_capped:{slot};score={round(float(candidate.score), 4)}",
                    stage="budget",
                )
                if omitted < 3:
                    slot_capped.append({
                        "id": candidate.memory.id,
                        "reason": cap_code,
                        "rule_code": cap_code,
                        "stage": "budget",
                        "slot": slot,
                        "score": round(float(candidate.score), 4),
                        "content": clean_text(candidate.memory.content, 200),
                        "scope": clean_text(candidate.memory.scope, 40),
                        "memory_type": clean_text(candidate.memory.memory_type, 80),
                        "occurred_at": clean_text(candidate.memory.occurred_at or candidate.memory.created_at, 80),
                    })
                omitted += 1
        blocked = slot_capped + blocked
        reasons = [str(item.get("reason", "")) for item in blocked if isinstance(item, dict)]
        path_info = getattr(self, "last_path_info", None)
        if not isinstance(path_info, dict):
            path_info = {}
            self.last_path_info = path_info
        path_info["filtered_candidate_count"] = sum(
            1 for reason in reasons if not reason.startswith("slot_capped:")
        )
        path_info["keyword_hit_too_weak_count"] = sum(
            1 for reason in reasons if "keyword_hit_too_weak" in reason
        )
        budget_ms = (time.perf_counter() - budget_started) * 1000.0
        self._finalize_stage_timings(
            rerank_ms=rerank_ms,
            budget_ms=budget_ms,
            total_ms=(time.perf_counter() - total_started) * 1000.0,
        )
        return selected, blocked, {slot: items for slot, items in slot_map.items() if items}

    def _finalize_stage_timings(
        self,
        *,
        rerank_ms: float,
        budget_ms: float,
        total_ms: float,
    ) -> None:
        raw = self._stage_timings_raw if isinstance(self._stage_timings_raw, dict) else {}
        timings = build_stage_timings(
            prefilter_ms=raw.get("prefilter_ms", 0.0),
            fts_ms=raw.get("fts_ms", 0.0),
            vector_ms=raw.get("vector_ms", 0.0),
            graph_ms=raw.get("graph_ms", 0.0),
            rerank_ms=rerank_ms,
            budget_ms=budget_ms,
            total_ms=total_ms,
        )
        self.last_stage_timings_ms = timings
        if isinstance(self.last_path_info, dict):
            self.last_path_info["stage_timings_ms"] = dict(timings)
            if self.last_intent_profile:
                self.last_path_info["intent_profile"] = dict(self.last_intent_profile)

    def _record_blocked_index_entry(
        self,
        index: dict[str, list[dict[str, str]]],
        code: str,
        memory_id: str,
        *,
        reason: str = "",
        stage: str = "prefilter",
    ) -> None:
        rule = clean_text(code, 180)
        mid = clean_text(memory_id, 120)
        if not rule or not mid:
            return
        bucket = index.setdefault(rule, [])
        if len(bucket) >= self.MAX_BLOCKED_INDEX_PER_RULE:
            return
        bucket.append(
            {
                "id": mid,
                "reason": clean_text(reason or rule, 280),
                "stage": clean_text(stage, 40) or "prefilter",
            }
        )

    def _append_blocked_index_items(
        self,
        items: list[dict[str, Any]],
        *,
        default_stage: str = "scoring",
    ) -> None:
        for item in items or ():
            if not isinstance(item, dict):
                continue
            mid = clean_text(item.get("id"), 120)
            if not mid:
                continue
            reason = clean_text(item.get("reason"), 280)
            code = clean_text(item.get("rule_code"), 180) or self._blocked_rule_code(reason)
            stage = clean_text(item.get("stage"), 40) or default_stage
            self._record_blocked_index_entry(
                self.last_blocked_index,
                code,
                mid,
                reason=reason or code,
                stage=stage,
            )

    def start_latency_budget(self) -> None:
        """Begin one recall so optional model calls can be dropped once it is spent."""
        self._latency_started_at = (
            time.perf_counter() if self.latency_budget_ms > 0 else None
        )

    def latency_budget_spent(self) -> bool:
        if self._latency_started_at is None or self.latency_budget_ms <= 0:
            return False
        elapsed_ms = (time.perf_counter() - self._latency_started_at) * 1000.0
        return elapsed_ms >= float(self.latency_budget_ms)

    async def _maybe_rerank_results(
        self,
        query: str,
        ranked: list[SearchResult],
        final_limit: int,
        *,
        reply_context: str = "",
    ) -> list[SearchResult]:
        if not ranked:
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": "basic",
                "provider_id": self.rerank_provider_id,
                "reason": "no_candidates",
                "rerank_applied": False,
                "candidate_count": 0,
                **self._rank_path_info,
            }
            return ranked
        if self.retrieval_mode == "basic":
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": "basic",
                "provider_id": self.rerank_provider_id,
                "reason": "mode_basic",
                "rerank_applied": False,
                "candidate_count": len(ranked),
                **self._rank_path_info,
            }
            return ranked
        if self.latency_budget_spent():
            # Dropping the rerank call costs ordering quality, not coverage: the
            # same candidates still reach the model.
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": "fallback_basic",
                "provider_id": self.rerank_provider_id,
                "reason": "latency_budget_spent",
                "rerank_applied": False,
                "candidate_count": len(ranked),
                **self._rank_path_info,
            }
            return ranked
        if self.rerank_provider is None or not hasattr(self.rerank_provider, "rerank"):
            path = "fallback_basic" if self.retrieval_mode == "rerank" else "basic"
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": path,
                "provider_id": self.rerank_provider_id,
                "reason": "no_rerank_provider",
                "rerank_applied": False,
                "candidate_count": len(ranked),
                **self._rank_path_info,
            }
            return ranked

        primary_rerank, clean_reply_rerank, quote_diag = self._split_primary_and_reply_query(
            query, reply_context
        )
        if primary_rerank and clean_reply_rerank and not quote_diag:
            query_text = clean_text(
                f"{primary_rerank}\n[回复上下文] {clean_reply_rerank[:240]}",
                1000,
            )
        else:
            query_text = clean_text(primary_rerank or (clean_reply_rerank if not quote_diag else ""), 1000)
        if not query_text:
            path = "fallback_basic" if self.retrieval_mode == "rerank" else "basic"
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": path,
                "provider_id": self.rerank_provider_id,
                "reason": "rerank_skipped_empty_query",
                "rerank_applied": False,
                "candidate_count": len(ranked),
                **self._rank_path_info,
            }
            return ranked

        pool, rest, prefused_trimmed = self._select_prefused_rerank_pool(ranked, final_limit)
        pool_size = len(pool)
        rerank_pool: list[SearchResult] = []
        documents: list[str] = []
        for item in pool:
            document = clean_text(self._rerank_document_text(item), 1200)
            if not document:
                continue
            rerank_pool.append(item)
            documents.append(document)
        filtered_count = pool_size - len(rerank_pool)
        request_shape = self._rerank_request_shape(query_text, documents)
        if prefused_trimmed > 0:
            request_shape["rerank_prefused_trimmed"] = prefused_trimmed
        if not documents:
            path = "fallback_basic" if self.retrieval_mode == "rerank" else "basic"
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": path,
                "provider_id": self.rerank_provider_id,
                "reason": "rerank_skipped_no_valid_documents",
                "rerank_applied": False,
                "candidate_count": len(ranked),
                "rerank_pool": 0,
                "rerank_filtered": filtered_count,
                **request_shape,
                **self._rank_path_info,
            }
            return ranked
        breaker = getattr(self, "rerank_circuit_breaker", None)
        provider_key = self.rerank_provider_id or "<auto>"
        rerank_obj_id = id(self.rerank_provider) if self.rerank_provider is not None else None
        self._notify_auth("rerank", provider_key, self.rerank_provider, reload_check_only=True)
        is_probe = False
        if breaker is not None:
            allowed, is_probe = breaker.allow_request(provider_key, provider_obj_id=rerank_obj_id)
            if not allowed:
                self.last_path_info = {
                    "mode": self.retrieval_mode,
                    "path": "fallback_basic",
                    "provider_id": self.rerank_provider_id,
                    "reason": "rerank_circuit_open",
                    "rerank_applied": False,
                    "candidate_count": len(ranked),
                    "rerank_pool": len(rerank_pool),
                    "rerank_filtered": filtered_count,
                    **request_shape,
                    **self._rank_path_info,
                }
                return ranked
        probe_settled = False
        try:
            rerank_resp = await self._call_rerank_provider(query_text, documents)
            reranked = self._apply_rerank_response(rerank_resp, rerank_pool)
            self._notify_auth("rerank", provider_key, self.rerank_provider)
            if breaker is not None:
                breaker.record_success(provider_key, provider_obj_id=rerank_obj_id)
                probe_settled = True
        except Exception as error:
            self._notify_auth("rerank", provider_key, self.rerank_provider, error=error)
            if breaker is not None:
                breaker.record_failure(provider_key, is_probe=is_probe, provider_obj_id=rerank_obj_id)
                probe_settled = True
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": "fallback_basic",
                "provider_id": self.rerank_provider_id,
                "reason": f"rerank_error:{type(error).__name__}:{clean_text(error, 160)}",
                "rerank_applied": False,
                "rerank_error_type": type(error).__name__,
                "rerank_timeout_ms": self.rerank_timeout_ms,
                "candidate_count": len(ranked),
                "rerank_pool": len(rerank_pool),
                "rerank_filtered": filtered_count,
                **request_shape,
                **self._rank_path_info,
            }
            return ranked
        finally:
            if breaker is not None and is_probe and not probe_settled:
                breaker.release_probe(provider_key)

        if not reranked:
            self.last_path_info = {
                "mode": self.retrieval_mode,
                "path": "fallback_basic",
                "provider_id": self.rerank_provider_id,
                "reason": "rerank_empty_response",
                "rerank_applied": False,
                "candidate_count": len(ranked),
                "rerank_pool": len(rerank_pool),
                "rerank_filtered": filtered_count,
                **request_shape,
                **self._rank_path_info,
            }
            return ranked

        # Align reranked and un-reranked candidates onto a single monotonic [0, 1]
        # scale so un-reranked tail items (which retain raw local fusion scores
        # such as 1.2–3.5+) can never outrank cross-encoder winners in downstream
        # MMR diversification or InjectionComposer (score + importance * 0.25).
        reranked_ids = {item.memory.id for item in reranked if item.memory.id}
        reranked_obj_ids = {id(item) for item in reranked}
        unreranked_pool: list[SearchResult] = []
        seen_pool_ids: set[str] = set(reranked_ids)
        for item in pool:
            memory_id = item.memory.id
            if memory_id:
                if memory_id in seen_pool_ids:
                    continue
                seen_pool_ids.add(memory_id)
            elif id(item) in reranked_obj_ids:
                continue
            unreranked_pool.append(item)
        unreranked_all = [*unreranked_pool, *rest]
        if unreranked_all:
            scaled_reranked = self._rescale_reranked_band(reranked, floor=0.35)
            scaled_tail = self._rescale_unreranked_tail(unreranked_all, low=0.01, high=0.09)
            scaled_unreranked_pool = scaled_tail[: len(unreranked_pool)]
            scaled_rest = scaled_tail[len(unreranked_pool) :]
        else:
            scaled_reranked = reranked
            scaled_unreranked_pool = []
            scaled_rest = []

        # R5：锚定关闭时连锚点计算都省掉（_rerank_anchor_results 是 O(pool) 的
        # 全量词法复核，不该为默认关闭的功能付成本）。
        anchors = (
            self._rerank_anchor_results(query_text, pool, final_limit)
            if self.anchor_floor_enabled
            else []
        )
        merged: list[SearchResult] = []
        seen: set[str] = set()
        for item in [*scaled_reranked, *scaled_unreranked_pool]:
            memory_id = item.memory.id
            if memory_id and memory_id in seen:
                continue
            if memory_id:
                seen.add(memory_id)
            merged.append(item)
        if anchors:
            merged_by_id = {item.memory.id: item for item in merged if item.memory.id}
            anchors = [merged_by_id.get(item.memory.id, item) for item in anchors]
        anchor_floor_applied = self._apply_anchor_floor(
            merged, anchors, scaled_reranked, max(1, int(final_limit or 1))
        )
        self.last_path_info = {
            "mode": self.retrieval_mode,
            "path": "rerank",
            "provider_id": self.rerank_provider_id or "<auto>",
            "reason": "rerank_applied",
            "rerank_applied": True,
            "candidate_count": len(ranked),
            "rerank_pool": len(rerank_pool),
            "rerank_filtered": filtered_count,
            "reranked_count": len(scaled_reranked),
            "lexical_anchors": len(anchors),
            "anchor_floor_applied": anchor_floor_applied,
            **request_shape,
            **self._rank_path_info,
        }
        return merged + scaled_rest

    @staticmethod
    def _with_scaled_score(item: SearchResult, new_score: float) -> SearchResult:
        breakdown = getattr(item, "score_breakdown", None)
        if isinstance(breakdown, dict):
            updated_breakdown = dict(breakdown)
            updated_breakdown["final_score"] = round(max(0.0, float(new_score)), 4)
        else:
            updated_breakdown = breakdown
        return SearchResult(
            memory=item.memory,
            score=float(new_score),
            reason=item.reason,
            score_breakdown=updated_breakdown,
        )

    @classmethod
    def _rescale_reranked_band(
        cls,
        reranked: list[SearchResult],
        *,
        floor: float = 0.35,
    ) -> list[SearchResult]:
        """Affine-lift reranked [0, 1] scores into [floor, 1.0] when an un-reranked tail exists."""
        span = max(0.0, 1.0 - floor)
        return [
            cls._with_scaled_score(
                item,
                floor + span * max(0.0, min(1.0, float(item.score or 0.0))),
            )
            for item in reranked
        ]

    @classmethod
    def _rescale_unreranked_tail(
        cls,
        tail: list[SearchResult],
        *,
        low: float = 0.01,
        high: float = 0.09,
    ) -> list[SearchResult]:
        """Monotonically compress un-reranked tail scores strictly below the reranked band."""
        if not tail:
            return []
        raw_scores = [float(item.score or 0.0) for item in tail]
        raw_min = min(raw_scores)
        raw_max = max(raw_scores)
        span = raw_max - raw_min
        band = max(0.0, high - low)
        if span > 0.0:
            return [
                cls._with_scaled_score(
                    item,
                    low + band * ((raw - raw_min) / span),
                )
                for item, raw in zip(tail, raw_scores)
            ]
        mid = low + band * 0.5
        return [cls._with_scaled_score(item, mid) for item in tail]

    @staticmethod
    def _is_reranked_result(item: SearchResult) -> bool:
        breakdown = getattr(item, "score_breakdown", None)
        if isinstance(breakdown, dict):
            channels = breakdown.get("channels")
            if isinstance(channels, (list, tuple, set)) and "rerank" in channels:
                return True
        reason = str(getattr(item, "reason", "") or "")
        return "retrieval_path=rerank" in reason

    def _select_prefused_rerank_pool(
        self,
        ranked: list[SearchResult],
        final_limit: int,
    ) -> tuple[list[SearchResult], list[SearchResult], int]:
        """Select a compact BM25+vector pre-fused rerank pool without dropping specialists.

        When the configured candidate window exceeds the optimal cross-encoder
        budget, preserve the highest-scoring fused candidates plus dedicated
        reserve slots for top vector-only and BM25/lexical specialists from the
        remaining configured pool so top-K recall stays lossless while cutting
        rerank token cost.
        """
        safe_limit = max(1, int(final_limit or 1))
        configured_cap = min(
            len(ranked),
            max(safe_limit * self.rerank_candidate_multiplier, safe_limit),
            self.rerank_candidate_limit,
        )
        if getattr(self, "_explicit_rerank_prefusion_window", False):
            optimal_window = min(
                configured_cap,
                max(safe_limit * 2 + 4, 12),
                self.rerank_prefusion_window,
            )
        else:
            optimal_window = min(configured_cap, self.rerank_prefusion_window)
        if configured_cap <= optimal_window:
            return list(ranked[:configured_cap]), list(ranked[configured_cap:]), 0

        primary_slots = min(optimal_window, max(safe_limit, optimal_window - 4))
        selected_indices: list[int] = list(range(primary_slots))
        selected_set: set[int] = set(selected_indices)
        reserve_budget = optimal_window - len(selected_indices)

        if reserve_budget > 0 and configured_cap > primary_slots:
            vec_candidates: list[tuple[float, int]] = []
            lex_candidates: list[tuple[float, int]] = []
            for idx in range(primary_slots, configured_cap):
                item = ranked[idx]
                reason = str(getattr(item, "reason", "") or "")
                breakdown = getattr(item, "score_breakdown", None)
                has_sb_vec = (
                    isinstance(breakdown, dict)
                    and "vector" in breakdown
                    and isinstance(breakdown.get("vector"), (int, float))
                    and not isinstance(breakdown.get("vector"), bool)
                )
                has_sb_bm25 = (
                    isinstance(breakdown, dict)
                    and "bm25" in breakdown
                    and isinstance(breakdown.get("bm25"), (int, float))
                    and not isinstance(breakdown.get("bm25"), bool)
                )
                if has_sb_vec:
                    vec_val = float(breakdown["vector"])
                    if vec_val > 0.0:
                        vec_candidates.append((vec_val, idx))
                else:
                    vec_m = _VEC_SCORE_RE.search(reason)
                    if vec_m:
                        vec_val = float(vec_m.group(1))
                        if vec_val > 0.0:
                            vec_candidates.append((vec_val, idx))
                    elif "embedding" in reason:
                        vec_candidates.append((float(item.score or 0.0), idx))

                if has_sb_bm25:
                    bm25_val = float(breakdown["bm25"])
                    if bm25_val > 0.0:
                        lex_candidates.append((bm25_val, idx))
                else:
                    bm25_m = _BM25_SCORE_RE.search(reason)
                    if bm25_m:
                        bm25_val = float(bm25_m.group(1))
                        if bm25_val > 0.0:
                            lex_candidates.append((bm25_val, idx))
                    elif "fts" in reason or "keyword" in reason or "lexical" in reason:
                        lex_candidates.append((float(item.score or 0.0), idx))
            vec_candidates.sort(key=lambda pair: (-pair[0], pair[1]))
            lex_candidates.sort(key=lambda pair: (-pair[0], pair[1]))
            vec_quota = reserve_budget // 2
            lex_quota = reserve_budget - vec_quota
            for _score, idx in vec_candidates:
                if vec_quota <= 0:
                    break
                if idx not in selected_set:
                    selected_set.add(idx)
                    selected_indices.append(idx)
                    vec_quota -= 1
            for _score, idx in lex_candidates:
                if lex_quota <= 0:
                    break
                if idx not in selected_set:
                    selected_set.add(idx)
                    selected_indices.append(idx)
                    lex_quota -= 1
            for idx in range(primary_slots, configured_cap):
                if len(selected_indices) >= optimal_window:
                    break
                if idx not in selected_set:
                    selected_set.add(idx)
                    selected_indices.append(idx)

        selected_indices.sort()
        pool = [ranked[idx] for idx in selected_indices]
        rest = [ranked[idx] for idx in range(len(ranked)) if idx not in selected_set]
        trimmed = max(0, configured_cap - len(pool))
        return pool, rest, trimmed

    def _apply_anchor_floor(
        self,
        merged: list[SearchResult],
        anchors: list[SearchResult],
        reranked: list[SearchResult],
        final_limit: int,
    ) -> int:
        """Keep strong lexical matches inside the top-k window without letting
        them outrank the rerank model.

        Anchors used to be prepended, which locked the final order to lexical
        matching whenever an anchor existed. Now they only act as a floor: an
        anchor that the model pushed out of the window is swapped back into the
        weakest slot, evicting the least supported non-anchor row.
        """

        # R5：人工锚定默认关闭，只有显式开启（anchor_floor_enabled=True）才
        # 允许用词法锚点改写 rerank 模型的 top-k 窗口。
        if not self.anchor_floor_enabled:
            return 0
        if not anchors or len(merged) <= final_limit:
            return 0
        anchor_ids = {item.memory.id for item in anchors if item.memory.id}
        top = merged[:final_limit]
        tail = merged[final_limit:]
        top_ids = {item.memory.id for item in top if item.memory.id}
        missing = [item for item in anchors if item.memory.id and item.memory.id not in top_ids]
        if not missing:
            return 0
        reranked_ids = {item.memory.id for item in reranked if item.memory.id}
        evictable = [
            item
            for item in top
            if not item.memory.id or item.memory.id not in anchor_ids
        ]
        # Evict rows the model did not return first (no rerank support at all),
        # then the lowest combined score.
        evictable.sort(
            key=lambda item: (
                1 if (item.memory.id and item.memory.id in reranked_ids) else 0,
                item.score,
            )
        )
        evicted: list[SearchResult] = []
        applied = 0
        for anchor, victim in zip(missing, evictable):
            index = next(position for position, item in enumerate(top) if item is victim)
            top[index] = anchor
            evicted.append(victim)
            applied += 1
        # The swapped-in anchor may still sit later in the tail; rebuild once
        # so the window, the evicted rows, and the tail stay duplicate free.
        deduped: list[SearchResult] = []
        seen_ids: set[str] = set()
        for item in [*top, *evicted, *tail]:
            memory_id = item.memory.id
            if memory_id and memory_id in seen_ids:
                continue
            if memory_id:
                seen_ids.add(memory_id)
            deduped.append(item)
        merged[:] = deduped
        return applied

    def _rerank_anchor_results(
        self,
        query: str,
        pool: list[SearchResult],
        final_limit: int,
    ) -> list[SearchResult]:
        if not pool:
            return []
        anchors = [
            item
            for item in pool
            if self._strong_lexical_match(query, item.memory)
        ]
        if not anchors:
            return []
        anchors.sort(key=lambda item: item.score, reverse=True)
        return anchors[: max(1, min(len(anchors), int(final_limit or 1)))]

    async def _mmr_diversify_async(
        self,
        ranked: list[SearchResult],
        selection_limit: int,
    ) -> list[SearchResult]:
        """Run deterministic MMR off the event loop without changing its output."""
        if len(ranked) < 2 or selection_limit <= 1:
            self._rank_path_info["mmr_wall_ms"] = 0
            self._rank_path_info["mmr_offloaded"] = False
            self.last_path_info.update(self._rank_path_info)
            return ranked
        started = time.perf_counter()
        # The worker receives a private list; MMR only reorders that list and
        # mutates no store, request, or shared service state.
        result = await asyncio.to_thread(
            self._mmr_diversify,
            list(ranked),
            selection_limit,
        )
        self._rank_path_info["mmr_wall_ms"] = int((time.perf_counter() - started) * 1000)
        self._rank_path_info["mmr_offloaded"] = True
        self.last_path_info.update(self._rank_path_info)
        return result

    def _mmr_diversify(self, ranked: list[SearchResult], selection_limit: int) -> list[SearchResult]:
        """Reorder the head with MMR while preserving every candidate.

        When cross-encoder reranking was applied to a subset of candidates,
        diversify the reranked tier first so un-reranked tail items can never
        leapfrog reranked winners under MMR redundancy penalties.
        """
        if len(ranked) < 2 or selection_limit <= 1:
            return ranked
        reranked_tier = [item for item in ranked if self._is_reranked_result(item)]
        if 0 < len(reranked_tier) < len(ranked):
            unreranked_tier = [item for item in ranked if not self._is_reranked_result(item)]
            div_head = self._mmr_diversify_single(
                reranked_tier, min(len(reranked_tier), max(1, int(selection_limit or 1)))
            )
            div_tail = self._mmr_diversify_single(
                unreranked_tier, min(len(unreranked_tier), max(1, int(selection_limit or 1)))
            )
            return [*div_head, *div_tail]
        return self._mmr_diversify_single(ranked, selection_limit)

    def _mmr_diversify_single(
        self, ranked: list[SearchResult], selection_limit: int
    ) -> list[SearchResult]:
        """Run deterministic MMR diversification on a single homogeneous tier."""
        if len(ranked) < 2 or selection_limit <= 1:
            return ranked
        head_size = min(len(ranked), max(int(selection_limit or 1) * 4, 16))
        pool = list(ranked[:head_size])
        scores = [float(item.score) for item in pool]
        minimum = min(scores)
        maximum = max(scores)
        if maximum <= minimum:
            upper_bounds = {id(item): 0.84 for item in pool}
        else:
            span = maximum - minimum
            upper_bounds = {
                id(item): 0.84 * ((float(item.score) - minimum) / span)
                for item in pool
            }

        def features(item: SearchResult) -> set[str]:
            memory = item.memory
            text = _MMR_WHITESPACE_RE.sub("", self._haystack(memory))
            text_len = len(text)
            cjk = {text[index : index + 2] for index in range(text_len - 1)} if text_len > 1 else set()
            # Avoid sorting the common case while preserving the historical
            # deterministic 180-feature cap for unusually long memories.
            if len(cjk) > 180:
                cjk = set(sorted(cjk)[:180])
            cjk.update(_MMR_LATIN_TOKEN_RE.findall(text))
            for tag in memory.tags or ():
                cleaned_tag = clean_text(tag, 40)
                if cleaned_tag:
                    cjk.add(f"tag:{cleaned_tag.lower()}")
            source = clean_text(memory.source_plugin, 60).lower()
            if source:
                cjk.add(f"source:{source}")
            return cjk

        feature_map: dict[int, set[str]] = {}

        def feature_for(item: SearchResult) -> set[str]:
            item_id = id(item)
            cached = feature_map.get(item_id)
            if cached is None:
                cached = features(item)
                feature_map[item_id] = cached
            return cached

        redundancy_weight = self.mmr_redundancy_weight
        selected: list[SearchResult] = [pool.pop(0)]
        max_redundancy: dict[int, float] = {}
        evaluated_count: dict[int, int] = {}
        target = min(len(ranked), max(1, int(selection_limit or 1)))
        while pool and len(selected) < target:
            selected_len = len(selected)
            best_index = 0
            best_value = -math.inf
            for index, item in enumerate(pool):
                item_id = id(item)
                # Redundancy is non-negative, so this is an exact upper bound
                # for the candidate's MMR value. Candidates that cannot beat
                # the current winner need no expensive feature/intersection work.
                upper_bound = upper_bounds[item_id]
                if upper_bound <= best_value:
                    continue
                done_count = evaluated_count.get(item_id, 0)
                redundancy = max_redundancy.get(item_id, 0.0)
                if done_count < selected_len:
                    item_features = feature_for(item)
                    item_feature_len = len(item_features)
                    for chosen in selected[done_count:]:
                        chosen_features = feature_for(chosen)
                        inter = len(item_features & chosen_features)
                        union_len = item_feature_len + len(chosen_features) - inter
                        sim = (inter / union_len) if union_len else 0.0
                        if sim > redundancy:
                            redundancy = sim
                    max_redundancy[item_id] = redundancy
                    evaluated_count[item_id] = selected_len
                # R7：去冗余权重可配（默认 0.35，历史值 0.16 太轻，高冗余两条
                # 会一起进 top_k）。upper_bound 仍是价值的严格上界，剪枝安全。
                value = upper_bound - (redundancy_weight * redundancy)
                if value > best_value:
                    best_value = value
                    best_index = index
            selected.append(pool.pop(best_index))
        selected_ids = {id(item) for item in selected}
        tail = [item for item in ranked if id(item) not in selected_ids]
        return [*selected, *tail]

    @staticmethod
    def _content_dedupe_shingles(text: str) -> set[str]:
        """Build character trigrams for fast candidate pre-filtering."""
        sample = text if len(text) <= _DEDUPE_MAX_SHINGLE_CHARS else text[:_DEDUPE_MAX_SHINGLE_CHARS]
        length = len(sample)
        if length < 4:
            return set()
        return {sample[i : i + 3] for i in range(length - 2)}

    async def _dedupe_by_content_async(
        self,
        ranked: list[SearchResult],
        ratio_threshold: float,
    ) -> list[SearchResult]:
        """Run content deduplication off the event loop for non-trivial candidate pools."""
        if len(ranked) < 2 or ratio_threshold <= 0:
            return ranked
        if len(ranked) < _DEDUPE_OFFLOAD_MIN_ITEMS:
            return self._dedupe_by_content(ranked, ratio_threshold)
        return await asyncio.to_thread(
            self._dedupe_by_content,
            list(ranked),
            ratio_threshold,
        )

    def _dedupe_by_content(
        self,
        ranked: list[SearchResult],
        ratio_threshold: float,
        *,
        max_fuzzy_candidates: int = _DEDUPE_MAX_FUZZY_CANDIDATES,
    ) -> list[SearchResult]:
        """Collapse near-identical memory contents, keeping the highest-scoring one.

        Precomputes whitespace-stripped text once, short-circuits exact duplicates
        across the entire pool in O(1), and restricts fuzzy ``SequenceMatcher``
        comparisons to the top ``max_fuzzy_candidates`` (default 120) entries
        using exact length-ratio pruning, a stop-shingle-bounded character-trigram
        inverted index, and ``quick_ratio`` while preserving original slot order
        for higher-scoring replacements.
        """
        if len(ranked) < 2 or ratio_threshold <= 0:
            return ranked
        import difflib

        threshold = min(1.0, float(ratio_threshold))
        exact_only = threshold >= 1.0
        use_shingle_index = not exact_only and threshold > 0.45
        fuzzy_limit = max(0, int(max_fuzzy_candidates or 0))
        min_jaccard = max(0.15, (2.5 * threshold) - 1.65) if use_shingle_index else 0.0

        kept: list[SearchResult] = []
        kept_texts: list[str] = []
        kept_lens: list[int] = []
        kept_shingles: list[set[str]] = []
        exact_index: dict[str, int] = {}
        # ``None`` marks a saturated boilerplate shingle skipped in O(1).
        shingle_postings: dict[str, list[int] | None] = {}
        short_indices: list[int] = []
        total_fuzzy_checks = 0
        ws_sub = _DEDUPE_WHITESPACE_RE.sub
        _MISSING: Any = object()

        def _index_kept(idx: int, content: str, length: int, shingles: set[str]) -> None:
            exact_index[content] = idx
            if not use_shingle_index or idx >= fuzzy_limit:
                return
            if length < 4:
                short_indices.append(idx)
                return
            for shingle in shingles:
                posting = shingle_postings.get(shingle, _MISSING)
                if posting is _MISSING:
                    shingle_postings[shingle] = [idx]
                elif posting is not None:
                    if len(posting) >= _DEDUPE_MAX_POSTING_LIST:
                        shingle_postings[shingle] = None
                    else:
                        posting.append(idx)

        for rank_pos, item in enumerate(ranked):
            raw_content = getattr(item.memory, "content", "") or ""
            content = ws_sub("", raw_content)
            if not content:
                if rank_pos < fuzzy_limit:
                    kept_texts.append("")
                    kept_lens.append(0)
                    kept_shingles.append(set())
                kept.append(item)
                continue

            dup_idx = exact_index.get(content)
            if dup_idx is not None:
                if (item.score or 0.0) > (kept[dup_idx].score or 0.0):
                    kept[dup_idx] = item
                continue

            # Tail items beyond the fuzzy head only participate in O(1) exact dedup.
            if exact_only or rank_pos >= fuzzy_limit:
                exact_index[content] = len(kept)
                kept.append(item)
                continue

            if not kept:
                length = len(content)
                shingles = self._content_dedupe_shingles(content) if use_shingle_index else set()
                kept.append(item)
                kept_texts.append(content)
                kept_lens.append(length)
                kept_shingles.append(shingles)
                _index_kept(0, content, length, shingles)
                continue

            length = len(content)
            shingles = self._content_dedupe_shingles(content) if use_shingle_index else set()
            matched_idx: int | None = None

            if total_fuzzy_checks < _DEDUPE_MAX_TOTAL_FUZZY_COMPARISONS:
                candidates: list[int]
                if use_shingle_index:
                    if length < 4:
                        candidates = short_indices
                    else:
                        hit_counts: dict[int, int] = {}
                        for shingle in shingles:
                            posting = shingle_postings.get(shingle)
                            if not posting:
                                continue
                            for kept_idx in posting:
                                hit_counts[kept_idx] = hit_counts.get(kept_idx, 0) + 1
                        if hit_counts:
                            min_hits = 2 if len(shingles) >= 10 else 1
                            filtered_hits = (
                                [pair for pair in hit_counts.items() if pair[1] >= min_hits]
                                if min_hits > 1
                                else list(hit_counts.items())
                            )
                            if len(filtered_hits) > _DEDUPE_MAX_FUZZY_COMPARISONS_PER_ITEM:
                                filtered_hits.sort(key=lambda pair: (-pair[1], pair[0]))
                                filtered_hits = filtered_hits[:_DEDUPE_MAX_FUZZY_COMPARISONS_PER_ITEM]
                            else:
                                filtered_hits.sort(key=lambda pair: pair[0])
                            candidates = [kept_idx for kept_idx, _hits in filtered_hits]
                        else:
                            candidates = []
                else:
                    candidates = list(range(min(len(kept), fuzzy_limit)))

                matcher: difflib.SequenceMatcher[str] | None = None
                shingle_len = len(shingles)
                for kept_idx in candidates:
                    if total_fuzzy_checks >= _DEDUPE_MAX_TOTAL_FUZZY_COMPARISONS:
                        break
                    other_len = kept_lens[kept_idx]
                    if other_len <= 0:
                        continue
                    min_len = length if length < other_len else other_len
                    # Exact upper bound for difflib.SequenceMatcher.ratio().
                    if (2.0 * min_len) < threshold * (length + other_len):
                        continue
                    if use_shingle_index and length >= 4 and other_len >= 4:
                        other_shingles = kept_shingles[kept_idx]
                        if shingle_len and other_shingles:
                            overlap = len(shingles & other_shingles)
                            union = shingle_len + len(other_shingles) - overlap
                            if union > 0 and (overlap / union) < min_jaccard:
                                continue
                    other_content = kept_texts[kept_idx]
                    try:
                        if matcher is None:
                            matcher = difflib.SequenceMatcher(None, other_content, content)
                        else:
                            matcher.set_seq1(other_content)
                        if matcher.quick_ratio() < threshold:
                            continue
                        total_fuzzy_checks += 1
                        ratio = matcher.ratio()
                    except Exception:
                        ratio = 0.0
                    if ratio >= threshold:
                        matched_idx = kept_idx
                        break

            if matched_idx is None:
                new_idx = len(kept)
                kept.append(item)
                kept_texts.append(content)
                kept_lens.append(length)
                kept_shingles.append(shingles)
                _index_kept(new_idx, content, length, shingles)
            elif (item.score or 0.0) > (kept[matched_idx].score or 0.0):
                # 原地替换，别把这条更好的挪到队尾（R4）：去重之后再按顺序截
                # top_k 时，被挪到末尾的高分项会被直接截掉。
                old_content = kept_texts[matched_idx]
                if exact_index.get(old_content) == matched_idx:
                    exact_index.pop(old_content, None)
                kept[matched_idx] = item
                kept_texts[matched_idx] = content
                kept_lens[matched_idx] = length
                kept_shingles[matched_idx] = shingles
                _index_kept(matched_idx, content, length, shingles)
        return kept

    def _strong_lexical_match(self, query: str, memory: MemoryRecord) -> bool:
        terms = self._terms(query)
        if not terms:
            return False
        haystack = self._haystack(memory)
        compact_haystack = re.sub(r"\s+", "", haystack)
        profile = self._query_profile(query, terms)
        exact_phrases = [str(item) for item in profile.get("exact_phrases", []) if str(item)]
        if any(phrase in compact_haystack for phrase in exact_phrases):
            return True
        hits = sum(1 for term in terms if term and self._term_frequency(haystack, term) > 0)
        contextual_recall = self._looks_like_contextual_recall_query(query)
        if contextual_recall and hits >= 1:
            return True
        return hits >= max(2, int(profile.get("min_hits", 1) or 1))

    def _notify_auth(self, role: str, provider_id: str, provider: Any, *, error: BaseException | None = None, reload_check_only: bool = False) -> None:
        if callable(self.auth_status_observer):
            try:
                self.auth_status_observer(role, provider_id=provider_id, provider=provider, error=error, reload_check_only=reload_check_only)
            except Exception:
                pass

    async def _call_rerank_provider(self, query: str, documents: list[str]) -> Any:
        method = self.rerank_provider.rerank
        query_text = clean_text(query, 1000)
        document_texts = [clean_text(document, 1200) for document in documents]
        if not query_text:
            raise ValueError("rerank query must not be empty")
        if not document_texts or any(not document for document in document_texts):
            raise ValueError("rerank documents must not contain empty text")
        kwargs: dict[str, Any] = {"query": query_text, "documents": document_texts}
        try:
            signature = inspect.signature(method)
            params = signature.parameters
            accepts_top_n = "top_n" in params or any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
            )
        except Exception:
            accepts_top_n = True
        if accepts_top_n:
            kwargs["top_n"] = len(documents)
        prompt = self._usage_prompt_for_rerank(query_text, document_texts)
        started = datetime.now(timezone.utc)
        resp: Any = None
        success = False
        error = ""

        async def invoke_provider() -> Any:
            if inspect.iscoroutinefunction(method):
                result = method(**kwargs)
            else:
                result = await asyncio.to_thread(method, **kwargs)
            if inspect.isawaitable(result):
                return await result
            return result

        try:
            async with exclude_model_call_wait():
                if self.rerank_timeout_ms > 0:
                    resp = await await_with_timeout(
                        invoke_provider(),
                        self.rerank_timeout_ms / 1000.0,
                    )
                else:
                    resp = await invoke_provider()
            success = True
            return resp
        except Exception as exc:
            error = clean_text(str(exc), 200) or type(exc).__name__
            raise
        finally:
            elapsed_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
            self._record_usage(
                task="memory_rerank",
                provider_id=self.rerank_provider_id or "<auto>",
                prompt=prompt,
                completion="",
                resp=resp,
                success=success,
                elapsed_ms=elapsed_ms,
                error=error,
            )

    def _rerank_request_shape(self, query: str, documents: list[str]) -> dict[str, Any]:
        lengths = [len(clean_text(document, 1200)) for document in documents]
        model = clean_text(getattr(self.rerank_provider, "model", ""), 240)
        if not model:
            provider_config = getattr(self.rerank_provider, "provider_config", None)
            if isinstance(provider_config, dict):
                model = clean_text(provider_config.get("rerank_model") or provider_config.get("model"), 240)
        return {
            "rerank_query_chars": len(clean_text(query, 1000)),
            "rerank_document_count": len(lengths),
            "rerank_document_min_chars": min(lengths) if lengths else 0,
            "rerank_document_max_chars": max(lengths) if lengths else 0,
            "rerank_model_chars": len(model),
        }

    def _apply_rerank_response(
        self,
        rerank_resp: Any,
        pool: list[SearchResult],
    ) -> list[SearchResult]:
        items = self._extract_rerank_items(rerank_resp)
        if not items:
            return []
        by_id = {item.memory.id: item for item in pool if item.memory.id}
        by_text = {self._rerank_document_text(item): item for item in pool}
        scored: list[tuple[int, SearchResult, float]] = []
        used_ids: set[str] = set()
        for index, item in enumerate(items):
            result = self._rerank_item_to_result(item, index, pool, by_id, by_text)
            if result is None:
                continue
            result_item, score = result
            memory_id = result_item.memory.id
            if memory_id and memory_id in used_ids:
                continue
            if memory_id:
                used_ids.add(memory_id)
            scored.append((index, result_item, score))
        if not scored:
            return []
        max_score = max(score for _index, _item, score in scored)
        min_score = min(score for _index, _item, score in scored)
        local_min = min((item.score for item in pool), default=0.0)
        local_max = max((item.score for item in pool), default=0.0)
        # Convex combination instead of additive stacking: the local score
        # already contains vector similarity and importance, so adding the
        # rerank score on top counted semantic relevance twice. Equal weights
        # let the model reorder weak lexical leaders while anchored matches are
        # still protected by the anchor floor.
        combined_rows: list[tuple[float, int, SearchResult, float, float]] = []
        for rank_index, item, score in scored:
            if max_score > min_score:
                rerank_norm = (score - min_score) / (max_score - min_score)
            else:
                rerank_norm = 1.0 - (rank_index / max(1, len(scored) - 1)) if len(scored) > 1 else 1.0
            if local_max > local_min:
                local_norm = (item.score - local_min) / (local_max - local_min)
            else:
                local_norm = 0.5
            rerank_part = 0.5 * max(0.0, min(1.0, rerank_norm))
            combined = (0.5 * local_norm) + rerank_part
            combined_rows.append((combined, rank_index, item, score, rerank_part))
        combined_rows.sort(key=lambda row: (-row[0], row[1]))
        return [
            SearchResult(
                memory=item.memory,
                score=combined,
                reason=f"{item.reason};retrieval_path=rerank;rerank_score={raw_score:.4g};combined={combined:.4g}",
                score_breakdown=apply_rerank_to_breakdown(
                    item.score_breakdown,
                    rerank_contribution=rerank_part,
                    rerank_raw=raw_score,
                    final_score=combined,
                ),
            )
            for combined, _rank_index, item, raw_score, rerank_part in combined_rows
        ]

    def _extract_rerank_items(self, rerank_resp: Any) -> list[Any]:
        if rerank_resp is None:
            return []
        if isinstance(rerank_resp, dict):
            if rerank_resp.get("code") not in (None, 0, 200, "0", "200"):
                return []
            items = rerank_resp.get("results")
            if items is None:
                data = rerank_resp.get("data")
                if isinstance(data, list):
                    items = data
                elif isinstance(data, dict):
                    items = data.get("results") or data.get("items")
            if isinstance(items, list):
                return items
            return []
        if isinstance(rerank_resp, list):
            return rerank_resp
        results = getattr(rerank_resp, "results", None)
        return results if isinstance(results, list) else []

    def _rerank_item_to_result(
        self,
        item: Any,
        fallback_index: int,
        pool: list[SearchResult],
        by_id: dict[str, SearchResult],
        by_text: dict[str, SearchResult],
    ) -> tuple[SearchResult, float] | None:
        if isinstance(item, (int, float)):
            if 0 <= fallback_index < len(pool):
                return pool[fallback_index], float(item)
            return None
        if not isinstance(item, dict):
            item = {
                "id": getattr(item, "id", None),
                "index": getattr(item, "index", None),
                "score": getattr(item, "score", None),
                "relevance_score": getattr(item, "relevance_score", None),
                "rerank_score": getattr(item, "rerank_score", None),
                "text": getattr(item, "text", None),
                "document": getattr(item, "document", None),
            }
        result_item: SearchResult | None = None
        raw_index = item.get("index")
        if isinstance(raw_index, int) and 0 <= raw_index < len(pool):
            result_item = pool[raw_index]
        if result_item is None:
            item_id = clean_text(
                item.get("id") or item.get("document_id") or item.get("memory_id") or item.get("item_id"),
                200,
            )
            if item_id:
                result_item = by_id.get(item_id)
        if result_item is None:
            text = clean_text(item.get("text") or item.get("document") or item.get("content"), 4000)
            if text:
                result_item = by_text.get(text)
        if result_item is None and 0 <= fallback_index < len(pool):
            result_item = pool[fallback_index]
        if result_item is None:
            return None
        raw_score = item.get("score")
        if raw_score is None:
            raw_score = item.get("relevance_score")
        if raw_score is None:
            raw_score = item.get("rerank_score")
        try:
            score = float(raw_score)
        except Exception:
            score = float(len(pool) - fallback_index)
        return result_item, score

    def _rerank_document_text(self, item: SearchResult) -> str:
        from .topic_segmentation import (
            extract_association_search_parts,
            memory_embedding_text_v2,
        )

        memory = item.memory
        content = clean_text(memory.content, 1000)
        evidence = clean_text(memory.evidence, 600)
        tags = [clean_text(tag, 80) for tag in (memory.tags or []) if clean_text(tag, 80)]
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        if not content and not evidence and not tags and not metadata.get("canonical_summary"):
            return ""
        if memory.memory_type == "conversation_summary":
            denoised = memory_embedding_text_v2(memory, max_chars=1200)
            if denoised:
                return denoised
        parts: list[str] = []
        if tags:
            parts.append(f"标签: {' '.join(tags)}")
        if content:
            parts.append(f"内容: {content}")
        canonical = clean_text(metadata.get("canonical_summary"), 400)
        if canonical and canonical != content:
            parts.append(f"要点: {canonical}")
        key_facts = metadata.get("key_facts")
        if isinstance(key_facts, list):
            facts_text = " ".join(clean_text(fact, 160) for fact in key_facts if clean_text(fact, 160))
            if facts_text:
                parts.append(f"事实: {facts_text[:400]}")
        assoc_parts = extract_association_search_parts(metadata.get("associations"), max_items=6)
        if assoc_parts:
            parts.append(f"联想: {' '.join(assoc_parts)[:300]}")
        if evidence and evidence != content:
            parts.append(f"证据: {evidence}")
        return clean_text("\n".join(parts), 1200)

    def _with_slot_reason(self, reason: str, slot: str) -> str:
        if reason.startswith("slot="):
            return reason
        return f"slot={slot};{reason}"

    def _collapse_mutable_fact_slots(
        self,
        query: str,
        ctx: SessionContext,
        selected: list[SearchResult],
        slot_map: dict[str, list[SearchResult]],
        *,
        time_intent: TimeIntent | None = None,
    ) -> tuple[list[SearchResult], list[dict[str, str]], dict[str, list[SearchResult]]]:
        collapsed, blocked = self._collapse_mutable_fact_results(
            query, ctx, selected, time_intent=time_intent
        )
        if not blocked:
            return selected, blocked, slot_map
        kept_ids = {item.memory.id for item in collapsed if item.memory.id}
        cleaned: dict[str, list[SearchResult]] = {}
        for slot, items in slot_map.items():
            kept = [item for item in items if not item.memory.id or item.memory.id in kept_ids]
            if kept:
                cleaned[slot] = kept
            else:
                cleaned[slot] = []
        return collapsed, blocked, cleaned

    def _collapse_redundant_source_slots(
        self,
        selected: list[SearchResult],
        slot_map: dict[str, list[SearchResult]],
    ) -> tuple[list[SearchResult], list[dict[str, str]], dict[str, list[SearchResult]]]:
        collapsed, blocked = self._collapse_redundant_source_results(selected)
        if not blocked:
            return selected, blocked, slot_map
        kept_ids = {item.memory.id for item in collapsed if item.memory.id}
        cleaned: dict[str, list[SearchResult]] = {}
        for slot, items in slot_map.items():
            cleaned[slot] = [item for item in items if not item.memory.id or item.memory.id in kept_ids]
        return collapsed, blocked, cleaned

    def _collapse_redundant_source_results(
        self,
        results: list[SearchResult],
    ) -> tuple[list[SearchResult], list[dict[str, str]]]:
        if len(results) < 2:
            return results, []
        groups: dict[tuple[str, str, str], list[tuple[int, SearchResult]]] = {}
        for index, item in enumerate(results):
            key = self._redundant_source_key(item.memory)
            if key:
                groups.setdefault(key, []).append((index, item))
        drop_reasons: dict[str, str] = {}
        for key, entries in groups.items():
            if len(entries) < 2:
                continue
            keep_index, keep_item = max(entries, key=lambda entry: (entry[1].score, self._memory_time_rank(entry[1].memory), -entry[0]))
            keep_id = keep_item.memory.id
            for _index, item in entries:
                memory_id = item.memory.id
                if not memory_id or memory_id == keep_id:
                    continue
                drop_reasons.setdefault(
                    memory_id,
                    f"source_summary_duplicate:key={key[0]}:{key[1]};kept={keep_id}",
                )
        if not drop_reasons:
            return results, []
        collapsed = [item for item in results if item.memory.id not in drop_reasons]
        blocked = [
            {
                "id": item.memory.id,
                "reason": drop_reasons[item.memory.id],
                "content": clean_text(item.memory.content, 120),
            }
            for item in results
            if item.memory.id in drop_reasons
        ]
        return collapsed, blocked

    def _redundant_source_key(self, memory: MemoryRecord) -> tuple[str, str, str] | None:
        source_plugin = clean_text(memory.source_plugin, 80).lower()
        memory_type = clean_text(memory.memory_type, 120).lower()
        if source_plugin != "livingmemory" or not memory_type.startswith("livingmemory_graph:"):
            return None
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        source_memory_id = clean_text(metadata.get("source_memory_id"), 120)
        nested = metadata.get("livingmemory_metadata")
        if not source_memory_id and isinstance(nested, dict):
            source_memory_id = clean_text(nested.get("source_memory_id"), 120)
        if not source_memory_id:
            return None
        persona_id = clean_text(metadata.get("persona_id"), 120)
        if not persona_id and isinstance(nested, dict):
            persona_id = clean_text(nested.get("persona_id"), 120)
        session_id = clean_text(memory.session_id, 200)
        if not session_id and isinstance(nested, dict):
            session_id = clean_text(nested.get("session_id"), 200)
        scope_key = f"{memory.scope}:{session_id or memory.group_id}:{persona_id}"
        return ("livingmemory_graph_source", source_memory_id, scope_key)

    def _collapse_mutable_fact_results(
        self,
        query: str,
        ctx: SessionContext,
        results: list[SearchResult],
        *,
        time_intent: TimeIntent | None = None,
    ) -> tuple[list[SearchResult], list[dict[str, str]]]:
        compact_query = re.sub(r"\s+", "", clean_text(query, 1000)).lower()
        historical_anchor = any(
            marker in compact_query
            for marker in ("之前", "以前", "当时", "那时", "那时候", "那会儿", "去年", "前年", "当年", "曾经")
        ) or bool(re.search(r"(?<!\d)(?:19|20)\d{2}(?:年|[-/.])", compact_query))
        if (
            (time_intent and time_intent.active)
            or historical_anchor
            or self._looks_like_contextual_recall_query(query)
        ):
            return results, []
        query_keys = self._mutable_fact_keys(query)
        if len(results) < 2 or not query_keys:
            return results, []

        groups: dict[tuple[str, str, str], list[tuple[int, SearchResult]]] = {}
        for index, item in enumerate(results):
            memory_keys = self._mutable_fact_keys_for_memory(item.memory)
            matched = query_keys & memory_keys
            if not matched:
                continue
            owner_key = self._mutable_fact_owner_key(item.memory, ctx)
            subject_key = self._mutable_fact_subject_key(item.memory)
            for key in matched:
                # Keep explicitly qualified properties (for example home and
                # office addresses) in separate assertion slots. A broad
                # family keyword alone is not evidence that one fact replaces
                # another.
                qualifier = self._mutable_fact_qualifier(item.memory, key)
                groups.setdefault((owner_key, subject_key, key, qualifier), []).append((index, item))

        drop_reasons: dict[str, str] = {}
        for (_owner_key, _subject_key, key, _qualifier), entries in groups.items():
            if len(entries) < 2:
                continue
            keep_index, keep_item = max(
                entries,
                key=lambda entry: (
                    self._memory_time_rank(entry[1].memory),
                    entry[1].score,
                    -entry[0],
                ),
            )
            keep_id = keep_item.memory.id
            for _index, item in entries:
                memory_id = item.memory.id
                if not memory_id or memory_id == keep_id:
                    continue
                drop_reasons.setdefault(
                    memory_id,
                    f"mutable_fact_latest_only:key={key};kept={keep_id}",
                )

        if not drop_reasons:
            return results, []
        collapsed = [item for item in results if item.memory.id not in drop_reasons]
        blocked = [
            {
                "id": item.memory.id,
                "reason": drop_reasons[item.memory.id],
                "content": clean_text(item.memory.content, 120),
            }
            for item in results
            if item.memory.id in drop_reasons
        ]
        return collapsed, blocked

    def _mutable_fact_qualifier(self, memory: MemoryRecord, key: str) -> str:
        if key != "address":
            return ""
        text = clean_text(
            " ".join([memory.content, memory.evidence, " ".join(memory.tags or [])]),
            1200,
        ).lower()
        for qualifier, aliases in {
            "home": ("家庭地址", "家里地址", "住家地址", "住宅地址"),
            "office": ("公司地址", "办公地址", "工作地址", "单位地址"),
        }.items():
            if any(alias in text for alias in aliases):
                return qualifier
        return ""

    def _mutable_fact_keys_for_memory(self, memory: MemoryRecord) -> set[str]:
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        metadata_text = " ".join(
            clean_text(metadata.get(key), 120)
            for key in ("key", "fact_key", "slot", "topic", "title")
            if clean_text(metadata.get(key), 120)
        )
        text = " ".join(
            [
                memory.content,
                memory.evidence,
                " ".join(memory.tags or []),
                memory.memory_type,
                metadata_text,
            ]
        )
        return self._mutable_fact_keys(text)

    def _mutable_fact_keys(self, text: str) -> set[str]:
        compact = re.sub(r"\s+", "", clean_text(text, 1200)).lower()
        if not compact:
            return set()
        families = {
            "password": (
                "密码",
                "口令",
                "暗号",
                "验证码",
                "pin",
                "passcode",
                "password",
                "token",
                "apikey",
                "api_key",
                "密钥",
                "秘钥",
            ),
            "account": ("账号", "账户", "帐号", "用户名", "登录名", "user_id", "userid"),
            "phone": ("手机号", "手机号码", "电话", "联系电话", "号码"),
            "email": ("邮箱", "电子邮件", "email", "e-mail"),
            "address": ("地址", "住址", "位置", "收件地址"),
            "name": ("昵称", "称呼", "名字", "姓名", "网名"),
        }
        keys: set[str] = set()
        for key, aliases in families.items():
            if any(alias in compact for alias in aliases):
                keys.add(key)
        return keys

    def _mutable_fact_owner_key(self, memory: MemoryRecord, ctx: SessionContext) -> str:
        if memory.visibility == "bot_self":
            return "bot:self"
        if memory.scope == "group" or memory.visibility == "group_public":
            owner = memory.group_id or memory.session_id or ctx.group_id or ctx.session_id
            return f"group:{clean_text(owner, 160)}"
        if memory.scope == "private" or memory.visibility == "private_pair":
            owner = ""
            for entity in (memory.subject, memory.object):
                if entity.kind == "user" and entity.id and entity.id != "self":
                    owner = entity.id
                    break
            owner = owner or memory.session_id or ctx.user_id or ctx.session_id
            return f"private:{clean_text(owner, 160)}"
        owner = memory.session_id or ctx.session_id or memory.group_id
        return f"{clean_text(memory.scope or ctx.scope, 40)}:{clean_text(owner, 160)}"

    def _mutable_fact_subject_key(self, memory: MemoryRecord) -> str:
        ids: list[str] = []
        for entity in (memory.subject, memory.object):
            if entity.kind == "user" and entity.id and entity.id != "self":
                ids.append(clean_text(entity.id, 160))
        if ids:
            return "user:" + ",".join(dict.fromkeys(ids))
        return "window"

    def _memory_time_rank(self, memory: MemoryRecord) -> float:
        for value in (memory.occurred_at, memory.updated_at, memory.created_at):
            text = clean_text(value, 80)
            if not text:
                continue
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                continue
        return 0.0

    def _memory_overlaps_time_window(self, memory: MemoryRecord, time_intent: TimeIntent) -> bool:
        if not time_intent.active:
            return True
        window_start = self._parse_time(time_intent.start_at)
        window_end = self._parse_time(time_intent.end_at)
        if window_start is None or window_end is None:
            return True
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        candidate_ranges: list[tuple[datetime, datetime]] = []
        for start_key, end_key in (("start_at", "end_at"), ("source_start_at", "source_end_at")):
            start_at = self._parse_time(clean_text(metadata.get(start_key), 80))
            end_at = self._parse_time(clean_text(metadata.get(end_key), 80))
            if start_at is not None or end_at is not None:
                start = start_at or end_at
                end = end_at or start_at
                if start is not None and end is not None:
                    if end <= start:
                        end = start + timedelta(seconds=1)
                    candidate_ranges.append((start, end))
        valid_from_dt = self._parse_time(clean_text(getattr(memory, "valid_from", ""), 80))
        valid_to_dt = self._parse_time(clean_text(getattr(memory, "valid_to", ""), 80))
        if valid_from_dt is not None and valid_to_dt is not None:
            if valid_to_dt <= valid_from_dt:
                valid_to_dt = valid_from_dt + timedelta(seconds=1)
            candidate_ranges.append((valid_from_dt, valid_to_dt))
        # Match actual event occurrence time (falling back to created_at only
        # when occurred_at is absent). Never include updated_at: background
        # decay/maintenance touches updated_at on old memories and must not
        # pull last month's records into "today".
        occurred_dt = self._parse_time(memory.occurred_at) or self._parse_time(memory.created_at)
        if occurred_dt is not None:
            candidate_ranges.append((occurred_dt, occurred_dt + timedelta(seconds=1)))
        if not candidate_ranges:
            return False
        return any(start < window_end and end > window_start for start, end in candidate_ranges)

    @staticmethod
    def _parse_time(value: str) -> datetime | None:
        text = clean_text(value, 80)
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _split_primary_and_reply_query(
        query: str,
        reply_context: str = "",
    ) -> tuple[str, str, bool]:
        """Separate primary user utterance from reply-chain quotes and strip protocol labels."""
        primary, inline_reply = split_primary_and_reply_text(
            query,
            primary_max_chars=1000,
            reply_max_chars=520,
        )
        parts: list[str] = []
        for raw in (reply_context, inline_reply):
            cleaned = strip_reply_chain_labels(raw, max_chars=520)
            if cleaned and cleaned not in parts:
                parts.append(cleaned)
        clean_reply = clean_text("；".join(parts), 520)
        quote_diag = is_diagnostic_quote(clean_reply) if clean_reply else False
        return primary, clean_reply, quote_diag

    @staticmethod
    def _memory_involves_user(
        memory: MemoryRecord,
        user_id: str,
        *,
        linked_memory_ids: frozenset[str] = frozenset(),
    ) -> bool:
        """Return True when ``memory`` involves ``user_id`` via subject/object, metadata participants, or person links."""
        target_uid = clean_text(user_id, 160)
        if not target_uid or target_uid in {"self", "unknown"}:
            return False
        mem_id = clean_text(getattr(memory, "id", ""), 120)
        if mem_id and linked_memory_ids and mem_id in linked_memory_ids:
            return True
        target_canon = canonical_user_id(target_uid)

        def _matches(raw_id: Any) -> bool:
            cand = clean_text(raw_id, 160)
            if not cand or cand in {"self", "unknown"}:
                return False
            return cand == target_uid or (bool(target_canon) and canonical_user_id(cand) == target_canon)

        subject = getattr(memory, "subject", None)
        obj = getattr(memory, "object", None)
        if _matches(getattr(subject, "id", "")) or _matches(getattr(obj, "id", "")):
            return True
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        for key in ("participant_user_id", "speaker_id", "user_id"):
            if _matches(metadata.get(key)):
                return True
        for key in ("participant_user_ids", "participants", "speaker_ids", "user_ids"):
            items = metadata.get(key)
            if isinstance(items, (list, tuple, set)) and any(_matches(item) for item in items):
                return True
        return False

    @staticmethod
    def _cohort_normalized_importance(
        searchable: list[tuple[MemoryRecord, str, LifecycleScore]],
    ) -> dict[str, float]:
        """Compute cohort-fair mid-rank importance in [0.25, 0.75] across calibration eras.

        Eliminates historical importance scale drift (e.g. legacy 0.80 mean vs
        calibrated 0.47 mean) while preserving strict monotonicity within every cohort.
        """
        if len(searchable) < 4:
            return {}
        buckets: dict[tuple[str, str], list[tuple[str, float]]] = {}
        for memory, _reason, _lc in searchable:
            mid = clean_text(getattr(memory, "id", ""), 120)
            if not mid:
                continue
            meta = memory.metadata if isinstance(memory.metadata, dict) else {}
            authority = (
                "llm_authoritative"
                if clean_text(meta.get("importance_authority"), 40) == "llm_authoritative"
                else "legacy"
            )
            ts = clean_text(memory.occurred_at or memory.created_at, 16)
            ym = ts[:7] if (len(ts) >= 7 and ts[4:5] == "-" and ts[:4].isdigit()) else ""
            imp = max(0.0, min(1.0, float(getattr(memory, "importance", 0.5) or 0.0)))
            buckets.setdefault((authority, ym), []).append((mid, imp))

        # Roll up tiny (<4) month buckets into their authority cohort so every era calibrates fairly.
        merged_buckets: dict[tuple[str, str], list[tuple[str, float]]] = {}
        for (authority, ym), items in buckets.items():
            key = (authority, ym) if len(items) >= 4 else (authority, "")
            merged_buckets.setdefault(key, []).extend(items)

        multi_cohort = len(merged_buckets) > 1
        normalized: dict[str, float] = {}
        for items in merged_buckets.values():
            n = len(items)
            if n == 1:
                mid, raw_imp = items[0]
                normalized[mid] = 0.50 if multi_cohort else raw_imp
                continue
            ordered = sorted(items, key=lambda pair: pair[1])
            idx = 0
            while idx < n:
                end = idx
                val = ordered[idx][1]
                while end + 1 < n and ordered[end + 1][1] == val:
                    end += 1
                mid_rank = 0.5 * (idx + end)
                pct = mid_rank / float(n - 1) if n > 1 else 0.5
                norm_val = 0.25 + 0.50 * pct
                for pos in range(idx, end + 1):
                    normalized[ordered[pos][0]] = norm_val
                idx = end + 1
        return normalized

    async def _rank_candidates(
        self,
        query: str,
        ctx: SessionContext,
        *,
        time_intent: TimeIntent | None = None,
        target_filter: Any = None,
        recent_turns: Sequence[str] | None = None,
        reply_context: str = "",
    ) -> tuple[list[SearchResult], list[dict[str, str]]]:
        prev_target_flag = getattr(self, "_active_has_target_filter", False)
        self._active_has_target_filter = target_filter is not None
        try:
            return await self._rank_candidates_inner(
                query,
                ctx,
                time_intent=time_intent,
                target_filter=target_filter,
                recent_turns=recent_turns,
                reply_context=reply_context,
            )
        finally:
            self._active_has_target_filter = prev_target_flag

    async def _rank_candidates_inner(
        self,
        query: str,
        ctx: SessionContext,
        *,
        time_intent: TimeIntent | None = None,
        target_filter: Any = None,
        recent_turns: Sequence[str] | None = None,
        reply_context: str = "",
    ) -> tuple[list[SearchResult], list[dict[str, str]]]:
        primary_query, clean_reply_context, quote_is_diagnostic = self._split_primary_and_reply_query(
            query, reply_context
        )
        query = primary_query
        primary_terms = self._terms(primary_query)
        borrowed_quote_terms: list[str] = []
        if len(primary_terms) < 2 and clean_reply_context and not quote_is_diagnostic:
            quote_terms = self._terms(clean_reply_context, allow_current_state_anchors=False)
            borrowed_quote_terms = [
                term for term in quote_terms if term not in primary_terms
            ][:4]
        terms = [*primary_terms, *borrowed_quote_terms][:24]
        if len(primary_terms) < 2 and clean_reply_context and not quote_is_diagnostic:
            embedding_query = (
                clean_text(f"{primary_query} {clean_reply_context}", 600)
                if primary_query
                else clean_text(clean_reply_context, 600)
            )
            if not query:
                query = clean_text(clean_reply_context, 400)
        else:
            embedding_query = primary_query or (
                clean_text(clean_reply_context, 600) if not quote_is_diagnostic else ""
            )
        effective_recent_turns: list[str] = list(recent_turns or ())
        if (
            len(primary_terms) < 2
            and clean_reply_context
            and not quote_is_diagnostic
            and clean_reply_context not in effective_recent_turns
        ):
            effective_recent_turns.append(clean_reply_context)
        window_plan: MultiTurnWindowPlan | None = None
        window_search_terms: list[str] = []
        if self.multi_turn_window_enabled and effective_recent_turns:
            cached_turn_vecs: dict[str, list[float]] = {}
            for raw_turn in effective_recent_turns:
                t_clean = clean_text(raw_turn, 400)
                if not t_clean:
                    continue
                cached_vec = self._cached_query_vector(t_clean)
                if cached_vec:
                    cached_turn_vecs[t_clean] = cached_vec
            window_plan = build_multi_turn_window(
                query,
                effective_recent_turns,
                tokenize=self._terms,
                turn_dense_vectors=cached_turn_vecs or None,
            )
            if window_plan.has_earlier_turns:
                window_search_terms = extract_window_search_terms(
                    window_plan,
                    exclude_terms=terms,
                )
        include_pending = not self.policy.hide_pending_review
        time_window_spec: tuple[str, str, int] | None = None
        if time_intent is not None and time_intent.active:
            time_window_spec = (time_intent.start_at, time_intent.end_at, 1600)
        target_spec = (
            target_filter.store_query_spec(limit=max(600, self.current_window_candidate_limit))
            if target_filter is not None and hasattr(target_filter, "store_query_spec")
            else None
        )

        # Capture ACL state & revision before launching the remote embedding HTTP
        # call so mid-flight ACL revocations are detected and never poison caches.
        acl_revision_before: str | None = None
        if self.policy.enable_acl_rules:
            if self.embedding_enabled:
                acl_rev_fn = getattr(self.store, "acl_revision", None)
                mem_rev_fn = getattr(self.store, "memory_revision", None)
                rev_coro = (
                    acl_rev_fn()
                    if callable(acl_rev_fn)
                    else (mem_rev_fn() if callable(mem_rev_fn) else None)
                )
                if rev_coro is not None:
                    acl_revision_before, acl_state = await asyncio.gather(
                        rev_coro,
                        self._acl_state(),
                    )
                else:
                    acl_state = await self._acl_state()
            else:
                acl_state = await self._acl_state()
        else:
            acl_state = self._empty_acl_state()

        load_started = time.perf_counter()
        graph_terms: list[str] = []
        graph_entity_labels: list[str] = []
        expanded_terms: list[str] = list(terms)
        graph_ms = 0.0
        ppr_result: PPRDiffusionResult | None = None
        ppr_seed_labels: list[str] = []
        relational_assessment: RelationalIntentAssessment | None = None
        self._last_ppr_result = None
        self._last_ppr_seed_labels = []
        self.last_ppr_trace = {}
        bundle_error_type = ""
        fts_ms = 0.0
        vector_ms = 0.0

        async def load_graph_and_bundle() -> tuple[
            dict[str, Any] | None,
            list[MemoryRecord],
            list[MemoryRecord],
            list[MemoryRecord],
            list[MemoryRecord],
            list[MemoryRecord],
            list[MemoryRecord],
            list[MemoryRecord],
            bool,
            dict[str, Any] | None,
        ]:
            nonlocal graph_terms, graph_entity_labels, expanded_terms, graph_ms, ppr_result, ppr_seed_labels, relational_assessment, bundle_error_type, fts_ms
            graph_seed_terms = self._merge_terms(terms, window_search_terms) if window_search_terms else terms
            group_person_expansion = bool(
                not self.knowledge_graph_enabled
                and self.group_person_expansion_enabled
                and ctx.scope == "group"
                and clean_text(getattr(ctx, "group_id", ""), 120)
                and self.knowledge_graph_expansion_limit > 0
            )
            if (
                (self.knowledge_graph_enabled and self.knowledge_graph_expansion_limit > 0)
                or group_person_expansion
            ):
                from .scope_envelope import ScopeEnvelope

                graph_started = time.perf_counter()
                graph_env = ScopeEnvelope.from_context(ctx)
                graph_labels = await self.store.related_knowledge_terms(
                    graph_seed_terms,
                    scope=ctx.scope,
                    session_id=ctx.session_id,
                    group_id=ctx.group_id,
                    owner_bot_id=graph_env.owner_bot_id,
                    persona_id=graph_env.persona_id,
                    user_id=graph_env.user_id,
                    strict_session_only=graph_env.strict_session_only,
                    allow_group_public_in_private=self.policy.allow_group_public_in_private,
                    envelope=graph_env,
                    limit=self.knowledge_graph_expansion_limit,
                    node_types=(
                        ("person",)
                        if not self.knowledge_graph_enabled and group_person_expansion
                        else None
                    ),
                )
                graph_terms = self._knowledge_graph_anchor_terms(
                    graph_labels,
                    seed_terms=graph_seed_terms,
                    limit=self.knowledge_graph_expansion_limit,
                )
                if graph_labels:
                    graph_entity_labels.extend(
                        clean_text(lbl, 80) for lbl in graph_labels if clean_text(lbl, 80)
                    )
                if self.knowledge_graph_enabled and self.graph_ppr_enabled and callable(
                    getattr(self.store, "fetch_scoped_knowledge_subgraph", None)
                ):
                    try:
                        subgraph = await self.store.fetch_scoped_knowledge_subgraph(
                            scope=ctx.scope,
                            session_id=ctx.session_id,
                            group_id=ctx.group_id,
                            owner_bot_id=graph_env.owner_bot_id,
                            persona_id=graph_env.persona_id,
                            user_id=graph_env.user_id,
                            strict_session_only=graph_env.strict_session_only,
                            allow_group_public_in_private=self.policy.allow_group_public_in_private,
                            envelope=graph_env,
                        )
                        raw_nodes = subgraph.get("nodes") if isinstance(subgraph, dict) else None
                        raw_edges = subgraph.get("edges") if isinstance(subgraph, dict) else None
                        if raw_nodes and raw_edges:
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
                            g_edges = [
                                GraphEdge(
                                    source_node_id=str(e["source_node_id"]),
                                    target_node_id=str(e["target_node_id"]),
                                    relation_type=str(e.get("relation_type") or ""),
                                    source_memory_id=str(e.get("source_memory_id") or ""),
                                    confidence=float(e.get("confidence") or 0.5),
                                    evidence=str(e.get("evidence") or ""),
                                )
                                for e in raw_edges
                            ]
                            if g_nodes:
                                graph_entity_labels.extend(
                                    clean_text(n.label, 80) for n in g_nodes if clean_text(n.label, 80)
                                )
                            ppr_raw_query = (
                                " ".join([query, *(t.text for t in window_plan.turns if not t.is_current)])
                                if window_plan is not None and window_plan.has_earlier_turns
                                else query
                            )
                            seed_weights = match_seed_nodes(g_nodes, graph_seed_terms, raw_query=ppr_raw_query)
                            entity_pool = ensure_entity_vector_pool(
                                self.store,
                                scope_key=(
                                    ctx.scope,
                                    ctx.session_id,
                                    ctx.group_id,
                                    graph_env.owner_bot_id,
                                    graph_env.persona_id,
                                    graph_env.user_id,
                                    bool(graph_env.strict_session_only),
                                    bool(self.policy.allow_group_public_in_private),
                                ),
                                nodes=g_nodes,
                                edges=g_edges,
                            )
                            if entity_pool is not None:
                                pool_seeds = entity_pool.match_entity_seeds(
                                    ppr_raw_query,
                                    query_terms=graph_seed_terms,
                                )
                                for sid, weight in pool_seeds.items():
                                    if weight > seed_weights.get(sid, 0.0):
                                        seed_weights[sid] = weight
                            if seed_weights:
                                ppr_engine = SparseGraphPPR(
                                    g_nodes,
                                    g_edges,
                                    person_memory_links=subgraph.get("person_links") or (),
                                    cross_window_threads=subgraph.get("cross_window_threads") or (),
                                    damping=self.graph_ppr_damping,
                                    max_iters=self.graph_ppr_max_iters,
                                    max_hops=self.graph_ppr_max_hops,
                                )
                                ppr_result = ppr_engine.diffuse(
                                    seed_weights,
                                    top_memories=24,
                                    top_labels=max(4, self.knowledge_graph_expansion_limit),
                                )
                                ppr_seed_labels = [
                                    ppr_engine.nodes_by_id[sid].label
                                    for sid in ppr_result.seed_node_ids
                                    if sid in ppr_engine.nodes_by_id and ppr_engine.nodes_by_id[sid].label
                                ]
                            if entity_pool is not None:
                                relational_assessment = entity_pool.assess_relational_intent(
                                    query,
                                    query_terms=terms,
                                    matched_seed_ids=list(seed_weights.keys()),
                                    ppr_result=ppr_result,
                                    target_person_active=bool(target_filter is not None),
                                    memory_query_focus=clean_text(
                                        getattr(ctx, "laya_memory_query_focus", ""), 40
                                    ),
                                )
                    except Exception:
                        ppr_result = None
                        ppr_seed_labels = []
                graph_ms = (time.perf_counter() - graph_started) * 1000.0
            self._last_ppr_result = ppr_result
            self._last_ppr_seed_labels = list(ppr_seed_labels)
            expanded_terms = self._merge_terms(terms, graph_terms)
            keyword_terms = self._keyword_candidate_terms(query, expanded_terms)
            fetch_terms = (
                self._merge_terms(keyword_terms, window_search_terms)
                if window_search_terms
                else keyword_terms
            )

            fts_started = time.perf_counter()
            bundle: dict[str, Any] | None = None
            try:
                acl_policies = acl_state.get("policies") if isinstance(acl_state, dict) else {}
                disabled_scopes = acl_state.get("disabled_scopes") if isinstance(acl_state, dict) else set()
                has_acl_allow = bool(
                    (acl_state.get("allow") if isinstance(acl_state, dict) else None)
                    or any(
                        isinstance(pol, dict)
                        and (pol.get("read_mode") == "blacklist" or pol.get("share_mode") == "blacklist")
                        for pol in (acl_policies.values() if isinstance(acl_policies, dict) else ())
                    )
                )
                group_speaker_cross_recall = bool(
                    ctx.scope == "group"
                    and clean_text(ctx.user_id, 120)
                    and not ctx.strict_session_only
                    and "group" not in (disabled_scopes or set())
                )
                allow_cross_window = bool(
                    has_acl_allow
                    or group_speaker_cross_recall
                    or self.policy.allow_group_public_in_private
                    or self.policy.admin_read_all
                )
                bundle_kwargs: dict[str, Any] = {
                    "materialize_limit": self.materialize_candidate_limit,
                    "current_window": {
                        "scope": ctx.scope,
                        "session_id": ctx.session_id,
                        "user_id": ctx.user_id,
                        "group_id": ctx.group_id,
                        "bot_id": ctx.bot_id,
                        "subject_person_id": ctx.subject_person_id,
                        "identity_assurance": ctx.identity_assurance,
                        "strict_session_only": bool(ctx.strict_session_only),
                        "admin_read_all": bool(self.policy.admin_read_all),
                        "allow_cross_window": allow_cross_window,
                        "limit": self.current_window_candidate_limit,
                    },
                    "fts_terms": fetch_terms,
                    "fts_limit": self.fts_candidate_limit,
                    "keyword_terms": fetch_terms,
                    "keyword_limit": self.fts_candidate_limit,
                    "keyword_fallback_min_fts": self.keyword_fallback_min_fts_candidates,
                    "time_window": time_window_spec,
                    "include_pending": include_pending,
                }
                if target_spec is not None:
                    bundle_kwargs["target_filter"] = target_spec
                bundle = await self.store.list_retrieval_candidate_bundle(**bundle_kwargs)
            except Exception as error:
                bundle_error_type = type(error).__name__
                bundle = None
            finally:
                fts_ms = (time.perf_counter() - fts_started) * 1000.0

            if bundle is not None:
                bundle_timing_local = bundle.pop("_timing", None) or {}
                return (
                    bundle,
                    bundle["ranked_candidates"],
                    bundle["current_window_candidates"],
                    bundle["fts_candidates"],
                    bundle["keyword_candidates"],
                    bundle["time_window_candidates"],
                    bundle.get("target_person_candidates") or [],
                    bundle.get("speaker_candidates") or [],
                    bool(bundle["keyword_fallback_used"]),
                    bundle_timing_local,
                )

            fallback_fts_started = time.perf_counter()
            time_window_task = None
            if time_window_spec is not None:
                time_window_task = self.store.list_time_window_candidate_memories(
                    time_window_spec[0],
                    time_window_spec[1],
                    limit=time_window_spec[2],
                    include_pending=include_pending,
                )
            target_person_task = None
            if target_spec is not None and callable(
                getattr(self.store, "list_target_person_candidate_memories", None)
            ):
                target_person_task = self.store.list_target_person_candidate_memories(
                    target_spec,
                    include_pending=include_pending,
                )
            async def _load_fts_fallback() -> list[MemoryRecord]:
                acl_policies = acl_state.get("policies") if isinstance(acl_state, dict) else {}
                disabled_scopes = acl_state.get("disabled_scopes") if isinstance(acl_state, dict) else set()
                has_acl_allow = bool(
                    (acl_state.get("allow") if isinstance(acl_state, dict) else None)
                    or any(
                        isinstance(pol, dict)
                        and (pol.get("read_mode") == "blacklist" or pol.get("share_mode") == "blacklist")
                        for pol in (acl_policies.values() if isinstance(acl_policies, dict) else ())
                    )
                )
                group_speaker_cross_recall = bool(
                    ctx.scope == "group"
                    and clean_text(ctx.user_id, 120)
                    and not ctx.strict_session_only
                    and "group" not in (disabled_scopes or set())
                )
                allow_cross = bool(
                    has_acl_allow
                    or group_speaker_cross_recall
                    or self.policy.allow_group_public_in_private
                    or self.policy.admin_read_all
                )
                try:
                    return await self.store.list_fts_candidate_memories(
                        fetch_terms,
                        limit=self.fts_candidate_limit,
                        include_pending=include_pending,
                        owner_bot_id="" if self.policy.admin_read_all else ctx.bot_id,
                        scope="" if self.policy.admin_read_all else ctx.scope,
                        group_id="" if self.policy.admin_read_all else ctx.group_id,
                        session_id="" if self.policy.admin_read_all else ctx.session_id,
                        user_id="" if self.policy.admin_read_all else ctx.user_id,
                        subject_person_id="" if self.policy.admin_read_all else ctx.subject_person_id,
                        strict_session_only=bool(ctx.strict_session_only),
                        allow_cross_window=allow_cross,
                    )
                except TypeError:
                    return await self.store.list_fts_candidate_memories(
                        fetch_terms,
                        limit=self.fts_candidate_limit,
                        include_pending=include_pending,
                    )

            (
                fb_ranked,
                fb_current,
                fb_fts,
                fb_time,
                fb_target,
            ) = await asyncio.gather(
                self.store.list_candidate_memories(
                    limit=self.materialize_candidate_limit,
                    include_pending=include_pending,
                ),
                self.store.list_current_window_candidate_memories(
                    scope=ctx.scope,
                    session_id=ctx.session_id,
                    user_id=ctx.user_id,
                    group_id=ctx.group_id,
                    limit=self.current_window_candidate_limit,
                    include_pending=include_pending,
                    subject_person_id=ctx.subject_person_id,
                    identity_assurance=ctx.identity_assurance,
                ),
                _load_fts_fallback(),
                time_window_task if time_window_task is not None else asyncio.sleep(0, result=[]),
                target_person_task if target_person_task is not None else asyncio.sleep(0, result=[]),
            )
            fb_use_keyword = len(fb_fts) < self.keyword_fallback_min_fts_candidates
            fb_keyword = (
                await self.store.list_keyword_candidate_memories(
                    fetch_terms,
                    limit=self.fts_candidate_limit,
                    include_pending=include_pending,
                )
                if fb_use_keyword
                else []
            )
            fts_ms += (time.perf_counter() - fallback_fts_started) * 1000.0
            return (
                None,
                fb_ranked,
                fb_current,
                fb_fts,
                fb_keyword,
                fb_time,
                fb_target,
                [],
                fb_use_keyword,
                None,
            )

        evt_probe_context: dict[str, Any] = {}

        async def load_vector_candidates():
            nonlocal vector_ms
            vec_started = time.perf_counter()
            try:
                return await self._embedding_candidate_memories(
                    embedding_query,
                    ctx,
                    include_pending=include_pending,
                    time_intent=time_intent,
                    target_filter=target_filter,
                    acl_state=acl_state,
                    acl_revision=acl_revision_before,
                    evt_context_out=evt_probe_context,
                    apply_csls=self.csls_hubness_enabled,
                )
            finally:
                vector_ms = (time.perf_counter() - vec_started) * 1000.0

        async def load_person_weights_eager() -> dict[str, float] | None:
            # Overlap person-weight read with remote embedding & bundle I/O on real stores;
            # fall back to filtered person_weight_map when mocked or unavailable.
            store_dict = getattr(self.store, "__dict__", {})
            all_fn = getattr(self.store, "all_person_weights_map", None)
            if "person_weight_map" in store_dict or not callable(all_fn):
                return None
            try:
                return await all_fn(
                    platform=clean_text(getattr(ctx, "platform", ""), 40),
                    bot_id=clean_text(getattr(ctx, "bot_id", ""), 120),
                )
            except Exception:
                return None

        # Launch remote embedding HTTP concurrently with graph + FTS/bundle +
        # person weights + emotion mood in one parallel wave.
        (
            graph_bundle_result,
            vector_result,
            eager_person_weights,
            emotion_mood,
        ) = await asyncio.gather(
            load_graph_and_bundle(),
            load_vector_candidates(),
            load_person_weights_eager(),
            self._emotion_retrieval_mood(ctx),
        )
        (
            bundle,
            ranked_candidates,
            current_window_candidates,
            fts_candidates,
            keyword_candidates,
            time_window_candidates,
            target_person_candidates,
            speaker_candidates,
            use_keyword_fallback,
            bundle_timing,
        ) = graph_bundle_result
        vector_candidates, vector_scores, embedding_info = vector_result
        if not self.embedding_enabled:
            vector_ms = 0.0
        self._rank_path_info = embedding_info
        self._rank_path_info["candidate_load_ms"] = int((time.perf_counter() - load_started) * 1000)
        self._rank_path_info["candidate_bundle"] = bundle is not None
        if bundle_error_type:
            self._rank_path_info["candidate_bundle_error_type"] = bundle_error_type
        if bundle_timing:
            self._rank_path_info["bundle_lock_wait_ms"] = bundle_timing.get("lock_wait_ms", 0)
            self._rank_path_info["bundle_queries_ms"] = bundle_timing.get("queries_ms", 0)
            self._rank_path_info["bundle_parse_ms"] = bundle_timing.get("parse_ms", 0)
            self._rank_path_info["bundle_inner_ms"] = bundle_timing.get("inner_total_ms", 0)
        self._rank_path_info.update(
            {
                "current_window_candidates": len(current_window_candidates),
                "fts_candidates": len(fts_candidates),
                "keyword_fallback_used": use_keyword_fallback,
                "keyword_candidates": len(keyword_candidates),
                "target_person_candidates": len(target_person_candidates),
                "speaker_candidates": len(speaker_candidates),
            }
        )
        block_profile_retrieval = self._query_blocks_profile_retrieval(query)
        # 召回不再只看「像不像」：谁在她心里重，谁的旧事就更容易被想起。
        person_strengths: dict[str, float] = {}
        try:
            subject_ids: list[str] = []
            seen_subjects: set[str] = set()
            for group in (
                ranked_candidates,
                current_window_candidates,
                target_person_candidates,
                speaker_candidates,
                fts_candidates,
                keyword_candidates,
                vector_candidates,
                time_window_candidates,
            ):
                for memory in group:
                    subject = getattr(memory, "subject", None)
                    if clean_text(getattr(subject, "kind", ""), 20) != "user":
                        continue
                    subject_id = clean_text(getattr(subject, "id", ""), 120)
                    if subject_id and subject_id not in seen_subjects:
                        seen_subjects.add(subject_id)
                        subject_ids.append(subject_id)
            if subject_ids:
                if eager_person_weights is not None:
                    person_strengths = {
                        sid: eager_person_weights[sid]
                        for sid in subject_ids[:200]
                        if sid in eager_person_weights
                    }
                else:
                    person_strengths = await self.store.person_weight_map(
                        user_ids=subject_ids[:200],
                        platform=clean_text(getattr(ctx, "platform", ""), 40),
                        bot_id=clean_text(getattr(ctx, "bot_id", ""), 120),
                    )
        except Exception:
            person_strengths = {}
        ranking_started = time.perf_counter()
        results, blocked, ranking_info = await asyncio.to_thread(
            self._rank_candidates_sync,
            query,
            ctx,
            expanded_terms,
            graph_terms,
            ranked_candidates,
            current_window_candidates,
            fts_candidates,
            keyword_candidates,
            vector_candidates,
            time_window_candidates,
            vector_scores,
            acl_state,
            time_intent,
            block_profile_retrieval,
            person_strengths,
            emotion_mood,
            target_person_candidates,
            target_filter,
            ppr_result.memory_scores if ppr_result is not None else None,
            evt_probe_context,
            window_plan,
            tuple(dict.fromkeys(graph_entity_labels)),
            relational_assessment,
            effective_recent_turns or None,
            speaker_candidates,
        )
        self._rank_path_info.update(ranking_info)
        self._rank_path_info["ranking_cpu_ms"] = int((time.perf_counter() - ranking_started) * 1000)
        self._rank_path_info["ranking_offloaded"] = True
        self._stage_timings_raw = {
            "prefilter_ms": float(ranking_info.get("prefilter_ms", 0.0) or 0.0),
            "fts_ms": float(fts_ms),
            "vector_ms": float(vector_ms),
            "graph_ms": float(graph_ms),
        }
        return results, blocked

    async def _emotion_retrieval_mood(self, ctx: SessionContext) -> dict[str, object] | None:
        """H10：把当前会话的情绪状态压成检索用的两个数（倍率、债务跟进加成）。

        只读 store.list_emotion_events，不建表、不写库；没有事件或读失败时返回
        None，排序与历史版本完全一致。
        """
        try:
            from .affect_modulation import modulate
            from .emotion_state import state_for_session
        except Exception:
            return None
        try:
            state = await state_for_session(
                self.store,
                bot_id=clean_text(getattr(ctx, "bot_id", ""), 120),
                session_id=clean_text(getattr(ctx, "session_id", ""), 120),
            )
            mood = modulate(state)
        except Exception:
            return None
        retrieval = mood.get("retrieval") if isinstance(mood, dict) else None
        if not isinstance(retrieval, dict):
            return None
        try:
            multiplier = float(retrieval.get("emotional_weight_multiplier") or 1.0)
            boost = float(retrieval.get("debt_followup_boost") or 0.0)
        except (TypeError, ValueError):
            return None
        if abs(multiplier - 1.0) < 1e-6 and boost <= 0.0:
            # 基线状态：不注入任何额外权重，走原路径。
            return None
        return {"emotional_weight_multiplier": multiplier, "debt_followup_boost": boost}

    def _rank_candidates_sync(
        self,
        query: str,
        ctx: SessionContext,
        expanded_terms: list[str],
        graph_terms: list[str],
        ranked_candidates: list[MemoryRecord],
        current_window_candidates: list[MemoryRecord],
        fts_candidates: list[MemoryRecord],
        keyword_candidates: list[MemoryRecord],
        vector_candidates: list[MemoryRecord],
        time_window_candidates: list[MemoryRecord],
        vector_scores: dict[str, float],
        acl_state: dict[str, object],
        time_intent: TimeIntent | None,
        block_profile_retrieval: bool,
        person_strengths: dict[str, float] | None = None,
        emotion_mood: dict[str, object] | None = None,
        target_person_candidates: list[MemoryRecord] | None = None,
        target_filter: Any = None,
        ppr_memory_scores: Mapping[str, float] | None = None,
        evt_probe_context: Mapping[str, Any] | None = None,
        window_plan: MultiTurnWindowPlan | None = None,
        window_entity_labels: Sequence[str] = (),
        relational_assessment: RelationalIntentAssessment | None = None,
        recent_turns: Sequence[str] | None = None,
        speaker_candidates: list[MemoryRecord] | None = None,
    ) -> tuple[list[SearchResult], list[dict[str, str]], dict[str, int]]:
        """Score a private candidate snapshot without touching the event loop."""
        person_strengths = person_strengths or {}
        target_candidates = list(target_person_candidates or ())
        speaker_slice = list(speaker_candidates or ())
        speaker_linked_ids = frozenset(
            clean_text(m.id, 120) for m in speaker_slice if clean_text(getattr(m, "id", ""), 120)
        )
        prefilter_started = time.perf_counter()
        candidates, candidate_sources = self._merge_candidate_memories(
            ranked_candidates,
            current_window_candidates,
            fts_candidates,
            keyword_candidates,
            vector_candidates,
            time_window_candidates,
            target_candidates,
            speaker_slice,
        )
        searchable: list[tuple[MemoryRecord, str, LifecycleScore]] = []
        prefiltered: dict[str, int] = {}
        blocked_index: dict[str, list[dict[str, str]]] = {}
        time_filtered = 0
        now_utc = datetime.now(timezone.utc)
        historical_window: tuple[datetime, datetime] | None = None
        if time_intent is not None and time_intent.active:
            w_start = self._parse_time(time_intent.start_at)
            w_end = self._parse_time(time_intent.end_at)
            if w_start is not None and w_end is not None and w_end <= now_utc:
                historical_window = (w_start, w_end)
        ctx_env = ScopeEnvelope.from_context(ctx)
        for memory in candidates:
            memory_id = clean_text(memory.id, 120)
            memory_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
            visibility_reason, prefilter_reason = self._search_visibility_reason(
                memory,
                ctx,
                acl_state,
                allow_historical_superseded=historical_window is not None,
                ctx_env=ctx_env,
            )
            if visibility_reason:
                if (
                    target_filter is not None
                    and hasattr(target_filter, "matches_memory")
                    and not target_filter.matches_memory(memory)
                ):
                    prefiltered["target_person_filtered"] = (
                        prefiltered.get("target_person_filtered", 0) + 1
                    )
                    continue
                lifecycle = evaluate_memory_lifecycle(
                    memory,
                    ctx,
                    now=now_utc,
                    admin_read_all=bool(getattr(self.policy, "admin_read_all", False)),
                    historical_window=historical_window,
                )
                if not lifecycle.eligible:
                    key = clean_text(lifecycle.reason or "lifecycle_ineligible", 180)
                    prefiltered[key] = prefiltered.get(key, 0) + 1
                    self._record_blocked_index_entry(
                        blocked_index,
                        key,
                        memory_id,
                        reason=key,
                        stage=self._prefilter_rule_stage(key),
                    )
                    continue
                if memory_type in PROFILE_MEMORY_TYPES and block_profile_retrieval:
                    # A group turn still needs the current speaker's own stable
                    # profile as a continuity anchor even when the query has no
                    # explicit "tell me about me" intent.  Keep the gate for
                    # every other profile; only the current speaker is exempt.
                    profile_subject = getattr(memory, "subject", None)
                    profile_subject_kind = clean_text(
                        getattr(profile_subject, "kind", ""), 40
                    ).lower()
                    profile_subject_id = clean_text(
                        getattr(profile_subject, "id", ""), 120
                    )
                    current_group_user = clean_text(getattr(ctx, "user_id", ""), 120)
                    group_speaker_profile = bool(
                        clean_text(getattr(ctx, "scope", ""), 40).lower() == "group"
                        and current_group_user
                        and profile_subject_kind == "user"
                        and profile_subject_id == current_group_user
                    )
                    if not group_speaker_profile:
                        reason = "profile_intent_not_requested"
                        prefiltered[reason] = prefiltered.get(reason, 0) + 1
                        self._record_blocked_index_entry(
                            blocked_index,
                            reason,
                            memory_id,
                            reason=reason,
                            stage=self._prefilter_rule_stage(reason),
                        )
                        continue
                if (
                    memory_type == "proactive_message"
                    and self.proactive_message_score_penalty <= 0.0
                ):
                    reason = "proactive_message_excluded"
                    prefiltered[reason] = prefiltered.get(reason, 0) + 1
                    self._record_blocked_index_entry(
                        blocked_index,
                        reason,
                        memory_id,
                        reason=reason,
                        stage=self._prefilter_rule_stage(reason),
                    )
                    continue
                if (
                    time_intent is not None
                    and time_intent.active
                    and not self._memory_overlaps_time_window(memory, time_intent)
                ):
                    time_filtered += 1
                    self._record_blocked_index_entry(
                        blocked_index,
                        "time_window_filtered",
                        memory_id,
                        reason=f"time_window_filtered;range={time_intent.display_range if time_intent else ''}",
                        stage="prefilter",
                    )
                    continue
                searchable.append((memory, visibility_reason, lifecycle))
            else:
                key = clean_text(prefilter_reason or "not_visible", 180)
                prefiltered[key] = prefiltered.get(key, 0) + 1
                self._record_blocked_index_entry(
                    blocked_index,
                    key,
                    memory_id,
                    reason=key,
                    stage=self._prefilter_rule_stage(key),
                )
        prefilter_ms = (time.perf_counter() - prefilter_started) * 1000.0
        # Post-filter RRF: filter each query-aware route to visible/eligible rows first,
        # re-index ranks 1..N per route so cross-session noise cannot dilute local rank-1,
        # and exclude query-agnostic static scans (priority / current_window / target_person /
        # speaker_participation) from RRF voting so unrelated old or brand-new rows never
        # harvest free query-evidence votes.
        visible_ids = frozenset(
            clean_text(memory.id, 120)
            for memory, _reason, _lc in searchable
            if clean_text(memory.id, 120)
        )
        route_lists: list[tuple[str, list[MemoryRecord]]] = [
            ("fts", fts_candidates),
            ("keyword", keyword_candidates),
            ("time_window", time_window_candidates),
            ("vector", vector_candidates),
        ]
        reciprocal_rank_scores = self._reciprocal_rank_scores(
            tuple(route_lists),
            visible_ids=visible_ids,
        )
        profile = self._query_profile(query, expanded_terms)
        max_vec_score = max((float(v or 0.0) for v in vector_scores.values()), default=0.0) if vector_scores else 0.0
        graph_evidence = min(1.0, len(graph_terms or ()) * 0.25 + (0.45 if target_candidates else 0.0))
        time_evidence = 0.65 if (time_window_candidates and time_intent is not None and time_intent.active) else 0.0
        bm25_evidence = min(1.0, len(fts_candidates) * 0.15) if fts_candidates else 0.0
        channel_evidence = {
            "graph": graph_evidence,
            "time": time_evidence,
            "vector": max(0.0, min(1.0, max_vec_score)),
            "bm25": bm25_evidence,
        }
        intent_profile = detect_query_intent(
            query,
            time_intent_active=bool(time_intent is not None and time_intent.active),
            temporal_aggregate=bool(profile.get("temporal_aggregate")),
            contextual_recall=bool(profile.get("contextual_recall")),
            target_person_active=bool(target_candidates or target_filter is not None),
            memory_query_focus=clean_text(
                getattr(ctx, "laya_memory_query_focus", "") or profile.get("memory_query_focus", ""),
                40,
            ),
            channel_evidence=channel_evidence,
        )
        profile = dict(profile)
        profile["intent_profile"] = intent_profile
        time_window_active = bool(time_intent is not None and time_intent.active)
        profile["time_window_active"] = time_window_active
        profile["time_window_widened_stage"] = clean_text(
            getattr(time_intent, "widened_stage", "") if time_intent is not None else "",
            24,
        )
        target_is_topical = bool(
            target_filter is not None
            and hasattr(target_filter, "is_open_ended_query")
            and not target_filter.is_open_ended_query(query)
        )
        time_decision_source = clean_text(
            getattr(time_intent, "decision_source", "") if time_intent is not None else "",
            32,
        )
        time_granularity = clean_text(
            getattr(time_intent, "granularity", "") if time_intent is not None else "",
            32,
        )
        time_summary_like = (
            bool(getattr(time_intent, "summary_like", False))
            if time_intent is not None
            else False
        )
        profile["time_window_relax_keyword_gate"] = bool(
            time_window_active
            and not target_is_topical
            and (
                time_summary_like
                or time_decision_source in {"laya_bundle", "laya_standalone", "aux_llm", "calendar_syntax"}
                or time_granularity in {"subday", "relative_recent"}
            )
        )
        self.last_intent_profile = intent_profile.as_dict()
        graph_term_set = frozenset(
            clean_text(term, 80).lower() for term in (graph_terms or ()) if clean_text(term, 80)
        )
        if emotion_mood:
            # 情绪只影响排序权重，不改变候选集与可见性判定。
            profile["emotion_mood"] = emotion_mood
        # IDF must describe query-aware routes, not the unrelated priority scan.
        query_aware_ids = {
            memory_id
            for memory_id, sources in candidate_sources.items()
            if sources & self._QUERY_AWARE_ROUTE_SOURCES
        }
        term_pool = [
            memory
            for memory, _reason, _lc in searchable
            if clean_text(memory.id, 120) in query_aware_ids
        ]
        if not term_pool:
            term_pool = [memory for memory, _reason, _lc in searchable]
        precomputed_haystacks: dict[int, str] = {
            id(memory): self._haystack(memory) for memory, _reason, _lc in searchable
        }
        term_stats, average_doc_len = self._term_document_stats(
            term_pool, expanded_terms, _precomputed_haystacks=precomputed_haystacks
        )
        route_families_by_id = {
            memory_id: self._route_families(sources)
            for memory_id, sources in candidate_sources.items()
        }
        results: list[SearchResult] = []
        blocked: list[dict[str, Any]] = []
        if prefiltered:
            sorted_prefiltered = sorted(
                (
                    (clean_text(code, 180), max(0, int(count or 0)))
                    for code, count in prefiltered.items()
                    if clean_text(code, 180) and int(count or 0) > 0
                ),
                key=lambda item: (-item[1], item[0]),
            )
            blocked.append(
                {
                    "id": "",
                    "reason": self._prefilter_summary_reason(prefiltered),
                    "content": "",
                    "stage": "prefilter",
                    "rule_code": "prefiltered_out_of_search_range",
                    "breakdown": [
                        {
                            "code": code,
                            "count": count,
                            "stage": self._prefilter_rule_stage(code),
                        }
                        for code, count in sorted_prefiltered
                    ],
                }
            )
        if time_filtered:
            blocked.append(
                {
                    "id": "",
                    "reason": f"time_window_filtered:{time_filtered};range={time_intent.display_range if time_intent else ''}",
                    "content": "",
                    "stage": "prefilter",
                    "rule_code": "time_window_filtered",
                    "breakdown": [
                        {
                            "code": "time_window_filtered",
                            "count": int(time_filtered),
                            "stage": "prefilter",
                        }
                    ],
                }
            )
        window_associations = (
            score_candidates_across_turns(
                window_plan,
                [memory for memory, _reason, _lc in searchable],
                haystack_fn=self._haystack,
                entity_labels=window_entity_labels,
            )
            if window_plan is not None and window_plan.has_earlier_turns and searchable
            else {}
        )
        cohort_importance_map = self._cohort_normalized_importance(searchable)
        target_filter_active = target_filter is not None
        multi_turn_promoted = 0
        multi_turn_lexical_anchor = False
        group_fallback_promoted = 0
        for memory, visibility_reason, lifecycle in searchable:
            memory_id = clean_text(memory.id, 120)
            subject = getattr(memory, "subject", None)
            subject_strength = 0.0
            if clean_text(getattr(subject, "kind", ""), 20) == "user":
                subject_strength = float(
                    person_strengths.get(clean_text(getattr(subject, "id", ""), 120), 0.0)
                )
            breakdown: dict[str, Any] = {}
            score, reason = self._score(
                memory,
                expanded_terms,
                ctx,
                profile,
                term_stats,
                vector_score=vector_scores.get(memory_id, 0.0),
                reciprocal_rank_score=reciprocal_rank_scores.get(memory_id, 0.0),
                route_families=route_families_by_id.get(memory_id, frozenset()),
                person_strength=subject_strength,
                average_doc_len=average_doc_len,
                lifecycle=lifecycle,
                graph_terms=graph_term_set,
                out_breakdown=breakdown,
                effective_importance=cohort_importance_map.get(memory_id),
                speaker_linked_ids=speaker_linked_ids,
                target_filter_active=target_filter_active,
                _precomputed_haystack=precomputed_haystacks.get(id(memory)),
            )
            win_assoc = window_associations.get(memory_id)
            if (
                score <= 0
                and win_assoc is not None
                and win_assoc.score >= MULTI_TURN_ASSOC_THRESHOLD
                and (reason == "no_query_terms" or reason.startswith("keyword_hit_too_weak"))
            ):
                importance = float(getattr(memory, "importance", 0.5) or 0.5)
                raw_assoc = max(0.05, min(1.0, 0.24 + 0.56 * win_assoc.score + 0.10 * importance))
                score = round(apply_lifecycle_score(raw_assoc, lifecycle), 6)
                reason = (
                    f"multi_turn_window_assoc;turn=-{win_assoc.best_turn_index};"
                    f"assoc={win_assoc.score:.3f}"
                )
                breakdown["multi_turn_window"] = win_assoc.as_dict()
                breakdown["final_score"] = score
                multi_turn_promoted += 1
                if win_assoc.entity_hits or win_assoc.matched_terms:
                    multi_turn_lexical_anchor = True
            elif score > 0 and win_assoc is not None:
                if win_assoc.best_turn_index > 0:
                    score = round(score + 0.16 * win_assoc.score, 6)
                breakdown["multi_turn_window"] = win_assoc.as_dict()
                breakdown["final_score"] = score
            group_fallback = ""
            if (
                score <= 0
                and not (recent_turns and not self.multi_turn_window_enabled)
                and not (self.knowledge_graph_enabled and self.graph_ppr_enabled)
                and (
                    reason == "no_query_terms"
                    or (
                        reason.startswith("keyword_hit_too_weak")
                        and len(re.sub(r"\s+", "", clean_text(query, 1000))) <= 6
                    )
                )
            ):
                group_fallback = self._group_recall_fallback_reason(memory, ctx)
            if group_fallback:
                importance = float(getattr(memory, "importance", 0.5) or 0.5)
                if group_fallback == "group_summary_fallback":
                    base = 0.34 + 0.12 * importance
                elif group_fallback == "group_current_speaker_profile_fallback":
                    base = 0.36 + 0.12 * importance
                else:
                    base = 0.33 + 0.12 * importance
                score = round(apply_lifecycle_score(max(0.05, min(1.0, base)), lifecycle), 6)
                reason = f"{group_fallback};importance={importance:.2f}"
                breakdown["group_fallback"] = {
                    "reason": group_fallback,
                    "base_score": round(base, 6),
                }
                breakdown["final_score"] = score
                group_fallback_promoted += 1
            if score <= 0:
                rule_code = self._blocked_rule_code(reason)
                item_stage = (
                    "lifecycle"
                    if rule_code.startswith(("validity=", "sensitivity=", "owner_bot_", "persona_", "lifecycle_"))
                    else "scoring"
                )
                self._record_blocked_index_entry(
                    blocked_index,
                    rule_code,
                    memory_id,
                    reason=reason,
                    stage=item_stage,
                )
                if len(blocked) < 40:
                    kw_hits, kw_total = self._parse_keyword_hit_counts(reason)
                    entry: dict[str, Any] = {
                        "id": memory.id,
                        "reason": reason,
                        "content": clean_text(memory.content, 240),
                        "stage": item_stage,
                        "rule_code": rule_code,
                        "scope": clean_text(memory.scope, 40),
                        "memory_type": clean_text(memory.memory_type, 80),
                        "occurred_at": clean_text(memory.occurred_at or memory.created_at, 80),
                        "vector_score": round(float(vector_scores.get(memory_id, 0.0) or 0.0), 4),
                    }
                    if kw_hits is not None and kw_total is not None:
                        entry["keyword_hits"] = kw_hits
                        entry["keyword_total"] = kw_total
                    blocked.append(entry)
                continue
            graph_reason = f";graph_terms={','.join(graph_terms[:6])}" if graph_terms else ""
            source_reason = self._candidate_source_reason(memory.id, candidate_sources)
            results.append(
                SearchResult(
                    memory=memory,
                    score=score,
                    reason=f"{visibility_reason};{source_reason};{reason}{graph_reason}",
                    score_breakdown=breakdown or None,
                )
            )
        if target_filter is not None and searchable:
            is_open_ended = (
                target_filter.is_open_ended_query(query)
                if hasattr(target_filter, "is_open_ended_query")
                else not expanded_terms
            )
            if is_open_ended:
                existing_ids = {clean_text(item.memory.id, 120) for item in results}
                for memory, visibility_reason, _lifecycle in searchable:
                    if clean_text(memory.id, 120) in existing_ids:
                        continue
                    importance = float(getattr(memory, "importance", 0.5) or 0.5)
                    occurred_dt = self._parse_time(memory.occurred_at) or self._parse_time(memory.created_at)
                    recency_bonus = 0.0
                    if occurred_dt is not None:
                        age_days = max(0.0, (now_utc - occurred_dt).total_seconds() / 86400.0)
                        recency_bonus = 0.35 / (1.0 + age_days / 7.0)
                    fallback_score = round(max(0.05, min(1.0, 0.30 + importance * 0.35 + recency_bonus)), 4)
                    source_reason = self._candidate_source_reason(memory.id, candidate_sources)
                    results.append(
                        SearchResult(
                            memory=memory,
                            score=fallback_score,
                            reason=f"{visibility_reason};{source_reason};target_person_subpool_fallback",
                        )
                    )
        if self.mad_rrf_fusion_enabled and results:
            bm25_chan: dict[str, float] = {}
            vec_chan: dict[str, float] = {}
            graph_chan: dict[str, float] = {}
            ppr_map = ppr_memory_scores or {}
            rel_mem_map = (
                relational_assessment.relation_memory_scores
                if relational_assessment is not None
                else {}
            )
            graph_channel_weight = (
                relational_assessment.graph_channel_weight
                if relational_assessment is not None
                else GRAPH_WEIGHT_DEFAULT
            )
            is_relational_query = bool(
                relational_assessment is not None and relational_assessment.is_relational
            )
            for item in results:
                mid = clean_text(item.memory.id, 120)
                if not mid:
                    continue
                bd = item.score_breakdown or {}
                b_val = float(bd.get("bm25", 0.0) or 0.0)
                if b_val > 0.0:
                    bm25_chan[mid] = b_val
                v_val = float(vector_scores.get(mid, 0.0) or 0.0)
                if v_val > 0.0:
                    vec_chan[mid] = v_val
                g_val = (
                    float(ppr_map.get(mid, 0.0) or 0.0)
                    + float(bd.get("graph", 0.0) or 0.0)
                    + float(rel_mem_map.get(mid, 0.0) or 0.0)
                )
                if g_val > 0.0:
                    graph_chan[mid] = g_val
            fused_scores, fusion_diag = fuse_channel_scores(
                {"bm25": bm25_chan, "vector": vec_chan, "graph": graph_chan},
                weights={
                    "bm25": 1.0,
                    "vector": max(0.4, float(self.embedding_weight or 0.55)),
                    "graph": graph_channel_weight,
                },
                k=self.mad_rrf_k,
                blend_robust_sigmoid=self.mad_rrf_blend,
            )
            for item in results:
                mid = clean_text(item.memory.id, 120)
                if mid not in fused_scores:
                    continue
                diag = fusion_diag.get(mid) or {}
                if item.score_breakdown is not None:
                    item.score_breakdown["mad_rrf_fusion"] = diag
                active_channels = diag.get("channels") or {}
                has_graph_hit = "graph" in active_channels
                if len(active_channels) >= 2:
                    boost_scale = 0.14 if (is_relational_query and has_graph_hit) else 0.10
                    item.score = round(item.score + boost_scale * fused_scores[mid], 6)
                elif float(ppr_map.get(mid, 0.0) or 0.0) > 0.0 or float(rel_mem_map.get(mid, 0.0) or 0.0) > 0.0:
                    boost_scale = 0.12 if is_relational_query else 0.08
                    item.score = round(item.score + boost_scale * fused_scores[mid], 6)
                if item.score_breakdown is not None:
                    item.score_breakdown["final_score"] = round(float(item.score), 6)
        results.sort(key=lambda item: item.score, reverse=True)
        evt_gate_info: dict[str, Any] | None = None
        self.last_evt_gate = None
        evt_ctx = evt_probe_context if isinstance(evt_probe_context, Mapping) else {}
        evt_query_embedding = evt_ctx.get("query_embedding")
        evt_probe_pool = evt_ctx.get("probe_pool")
        evt_corpus_size_raw = evt_ctx.get("corpus_size")
        evt_corpus_size = (
            int(evt_corpus_size_raw)
            if isinstance(evt_corpus_size_raw, (int, float)) and not isinstance(evt_corpus_size_raw, bool)
            else max(len(vector_scores), len(searchable))
        )
        if (
            results
            and self.embedding_enabled
            and vector_scores
            and (evt_probe_pool is not None or len(vector_scores) >= 4)
            and not (time_intent is not None and time_intent.active)
            and target_filter is None
            and not target_candidates
        ):
            has_lexical_anchor = (
                multi_turn_lexical_anchor
                or bool(fts_candidates)
                or any(
                    isinstance(item.score_breakdown, dict)
                    and float(item.score_breakdown.get("bm25", 0.0) or 0.0) > 0.0
                    for item in results[:3]
                )
            )
            probe_vectors: Any = None
            excluded_from_pool = 0
            if evt_probe_pool is not None and evt_query_embedding is not None:
                # Exclude current Top candidates from the background probe sample so a
                # familiar multi-memory topic never contaminates its own null baseline,
                # while bounding exclusion at <=25% of the pool so small-talk noise keeps
                # an unbiased tail estimate.
                pool_len = len(evt_probe_pool)
                exclude_limit = min(10, max(5, len(results)), max(0, pool_len // 4))
                top_exclude: list[str] = []
                seen_exclude: set[str] = set()
                for item in results:
                    mid = item.memory.id
                    if mid and mid not in seen_exclude:
                        seen_exclude.add(mid)
                        top_exclude.append(mid)
                        if len(top_exclude) >= exclude_limit:
                            break
                if len(top_exclude) < exclude_limit:
                    for mid, _ in sorted(vector_scores.items(), key=lambda kv: kv[1], reverse=True):
                        if mid and mid not in seen_exclude:
                            seen_exclude.add(mid)
                            top_exclude.append(mid)
                            if len(top_exclude) >= exclude_limit:
                                break
                probe_vectors = evt_probe_pool.select_excluding(seen_exclude)
                excluded_from_pool = max(0, pool_len - len(probe_vectors))
            evt_raw_scores = evt_ctx.get("raw_vector_scores")
            evt_score_values = (
                list(evt_raw_scores.values())
                if isinstance(evt_raw_scores, Mapping) and evt_raw_scores
                else list(vector_scores.values())
            )
            evt_decision = evaluate_evt_small_talk_gate(
                evt_score_values,
                effective_n=max(len(vector_scores), evt_corpus_size, len(searchable)),
                query_embedding=evt_query_embedding,
                probe_vectors=probe_vectors,
                min_confidence=max(0.30, float(self.embedding_score_threshold or 0.34)),
                strong_lexical_evidence=has_lexical_anchor,
                corpus_size=evt_corpus_size,
                min_corpus_size=EVT_MIN_CORPUS_SIZE,
                require_probes=True,
                excluded_top_count=excluded_from_pool,
            )
            evt_gate_info = evt_decision.as_dict()
            self.last_evt_gate = evt_gate_info
            if not evt_decision.allow:
                blocked.append(
                    {
                        "id": "",
                        "reason": f"evt_small_talk_gate:{evt_decision.reason}",
                        "content": clean_text(query, 180),
                        "stage": "evt_gate",
                        "rule_code": evt_decision.reason,
                    }
                )
                results = []
        self.last_blocked_index = blocked_index
        stats: dict[str, Any] = {
            "candidate_count": len(candidates),
            "searchable_count": len(searchable),
            "prefiltered_count": sum(prefiltered.values()),
            "time_filtered_count": time_filtered,
            "prefilter_ms": round(prefilter_ms, 2),
        }
        if evt_gate_info is not None:
            stats["evt_gate"] = evt_gate_info
        if window_plan is not None and window_plan.has_earlier_turns:
            stats["multi_turn_window"] = {
                **window_plan.as_diagnostics(),
                "enabled": True,
                "matched_count": len(window_associations),
                "promoted_count": multi_turn_promoted,
            }
        if group_fallback_promoted:
            stats["group_fallback"] = {"promoted_count": group_fallback_promoted}
        if relational_assessment is not None:
            stats["relational_intent"] = relational_assessment.as_dict()
        return results, blocked, stats

    async def _apply_posterior_graph_fill(
        self,
        query: str,
        ctx: SessionContext,
        selected: list[SearchResult],
        *,
        top_k: int,
        time_intent: TimeIntent | None = None,
    ) -> list[SearchResult]:
        """Run restraint-first Posterior Graph coverage-gap fill after primary Top-K."""
        ppr_result = self._last_ppr_result
        seed_labels = list(self._last_ppr_seed_labels)
        trace: dict[str, Any] = {
            "enabled": bool(self.knowledge_graph_enabled and self.graph_ppr_enabled),
            "seed_node_count": len(ppr_result.seed_node_ids) if ppr_result else 0,
            "expanded_labels": list(ppr_result.expanded_labels[:6]) if ppr_result else [],
            "ppr_iterations": int(ppr_result.iterations) if ppr_result else 0,
            "ppr_ms": float(ppr_result.elapsed_ms) if ppr_result else 0.0,
            "primary_coverage_ratio": 1.0,
            "filled_memory_ids": [],
            "skipped_reason": "",
        }
        if (
            not self.knowledge_graph_enabled
            or not self.graph_ppr_enabled
            or self.graph_ppr_max_slots <= 0
            or ppr_result is None
            or not ppr_result.memory_hits
        ):
            trace["skipped_reason"] = "disabled_or_no_ppr_hits"
            self.last_ppr_trace = trace
            if isinstance(self.last_path_info, dict):
                self.last_path_info["graph_ppr"] = dict(trace)
            return selected

        primary_ids = [clean_text(item.memory.id, 120) for item in selected if clean_text(item.memory.id, 120)]
        primary_set = set(primary_ids)
        primary_texts = {
            clean_text(item.memory.id, 120): (
                f"{clean_text(getattr(item.memory, 'content', ''), 400)} "
                f"{clean_text(getattr(item.memory, 'evidence', ''), 200)}"
            ).strip()
            for item in selected
            if clean_text(item.memory.id, 120)
        }
        unseen_hit_ids = [
            hit.memory_id for hit in ppr_result.memory_hits if hit.memory_id and hit.memory_id not in primary_set
        ]
        if not unseen_hit_ids:
            trace["skipped_reason"] = "all_ppr_hits_in_primary"
            self.last_ppr_trace = trace
            if isinstance(self.last_path_info, dict):
                self.last_path_info["graph_ppr"] = dict(trace)
            return selected

        fetched_map = await self.store.get_memories_by_ids(unseen_hit_ids[:24])
        fetched_records = [fetched_map[mid] for mid in unseen_hit_ids if mid in fetched_map]
        if time_intent is not None and time_intent.active:
            fetched_records = [
                rec for rec in fetched_records if self._memory_overlaps_time_window(rec, time_intent)
            ]
        if self.proactive_message_score_penalty <= 0.0:
            fetched_records = [
                rec
                for rec in fetched_records
                if clean_text(getattr(rec, "memory_type", ""), 80).lower() != "proactive_message"
            ]
        visible_candidates, _vis_blocked = await self.filter_visible_candidates(
            fetched_records,
            ctx,
            reason="ppr_posterior_fill",
        )
        visible_by_id = {clean_text(item.memory.id, 120): item for item in visible_candidates}
        if not visible_by_id:
            trace["skipped_reason"] = "no_visible_ppr_candidates"
            self.last_ppr_trace = trace
            if isinstance(self.last_path_info, dict):
                self.last_path_info["graph_ppr"] = dict(trace)
            return selected

        candidate_texts = {
            mid: (
                f"{clean_text(getattr(item.memory, 'content', ''), 400)} "
                f"{clean_text(getattr(item.memory, 'evidence', ''), 200)}"
            ).strip()
            for mid, item in visible_by_id.items()
        }
        fill_res = posterior_coverage_fill(
            ppr_result=ppr_result,
            primary_memory_ids=primary_ids,
            primary_memory_texts=primary_texts,
            candidate_memory_texts=candidate_texts,
            seed_labels=seed_labels,
            max_graph_slots=self.graph_ppr_max_slots,
            coverage_threshold=self.graph_ppr_coverage_threshold,
        )
        trace["primary_coverage_ratio"] = fill_res.primary_coverage_ratio
        trace["covered_seed_labels"] = list(fill_res.covered_seed_labels)
        trace["missing_seed_labels"] = list(fill_res.missing_seed_labels)
        trace["skipped_reason"] = fill_res.skipped_reason

        if not fill_res.selected_hits:
            self.last_ppr_trace = trace
            if isinstance(self.last_path_info, dict):
                self.last_path_info["graph_ppr"] = dict(trace)
            return selected

        base_floor = min((float(item.score) for item in selected), default=0.55)
        added_results: list[SearchResult] = []
        for idx, hit in enumerate(fill_res.selected_hits):
            vis_item = visible_by_id.get(hit.memory_id)
            if vis_item is None:
                continue
            fill_score = round(max(0.15, min(0.95, base_floor * 0.92 + hit.score * 0.25 - idx * 0.01)), 6)
            vis_item.score = fill_score
            vis_item.reason = (
                f"{vis_item.reason};ppr_posterior_fill;hops={hit.hop_distance};"
                f"path={clean_text(hit.path_summary, 160)}"
            )
            vis_item.score_breakdown = {
                "graph": round(hit.score, 6),
                "final_score": fill_score,
                "ppr_fill": True,
                "ppr_hop_distance": hit.hop_distance,
                "ppr_path_summary": hit.path_summary,
                "ppr_reliability": hit.reliability,
                "channels": ["graph_ppr"],
            }
            added_results.append(vis_item)

        if not added_results:
            self.last_ppr_trace = trace
            if isinstance(self.last_path_info, dict):
                self.last_path_info["graph_ppr"] = dict(trace)
            return selected

        safe_top_k = max(1, int(top_k or 1))
        merged = list(selected)
        if len(merged) < safe_top_k:
            room = safe_top_k - len(merged)
            merged.extend(added_results[:room])
            chosen_added = added_results[:room]
        elif safe_top_k >= 2:
            # Replace only lowest-ranked primary tail slots (never evicting #1)
            replace_n = min(len(added_results), self.graph_ppr_max_slots, safe_top_k - 1)
            merged = merged[: safe_top_k - replace_n] + added_results[:replace_n]
            chosen_added = added_results[:replace_n]
        else:
            chosen_added = []

        trace["filled_memory_ids"] = [clean_text(item.memory.id, 120) for item in chosen_added]
        self.last_ppr_trace = trace
        if isinstance(self.last_path_info, dict):
            self.last_path_info["graph_ppr"] = dict(trace)
        return merged

    async def _embedding_candidate_memories(
        self,
        query: str,
        ctx: SessionContext,
        *,
        include_pending: bool,
        time_intent: TimeIntent | None = None,
        target_filter: Any = None,
        acl_state: dict[str, object] | None = None,
        acl_revision: str | None = None,
        evt_context_out: dict[str, Any] | None = None,
        apply_csls: bool = False,
    ) -> tuple[list[MemoryRecord], dict[str, float], dict[str, Any]]:
        info: dict[str, Any] = {
            "embedding_enabled": bool(self.embedding_enabled),
            "embedding_provider_id": self.embedding_provider_id,
            "embedding_reason": "disabled",
            "embedding_candidates": 0,
            "embedding_hits": 0,
        }
        if not self.embedding_enabled:
            return [], {}, info
        if self.embedding_provider is None or not self._is_embedding_provider(self.embedding_provider):
            info["embedding_reason"] = "no_embedding_provider"
            return [], {}, info
        if not self.embedding_provider_id:
            info["embedding_reason"] = "no_embedding_provider_id"
            return [], {}, info
        query = clean_text(query, 2000)
        if not query:
            info["embedding_reason"] = "empty_query"
            return [], {}, info

        cached_vec = self._cached_query_vector(query)
        if cached_vec:
            query_vector = self._normalize_vector(cached_vec)
            info["embedding_query_cache_hit"] = True
        else:
            emb_breaker = getattr(self, "embedding_circuit_breaker", None)
            emb_provider_key = self.embedding_provider_id or "<auto>"
            emb_obj_id = id(self.embedding_provider) if self.embedding_provider is not None else None
            self._notify_auth("embedding", emb_provider_key, self.embedding_provider, reload_check_only=True)
            emb_is_probe = False
            emb_probe_settled = False
            if emb_breaker is not None:
                allowed, emb_is_probe = emb_breaker.allow_request(emb_provider_key, provider_obj_id=emb_obj_id)
                if not allowed:
                    info["embedding_reason"] = "embedding_circuit_open"
                    info["embedding_fallback"] = "local_fts_keyword"
                    return [], {}, info
            try:
                query_vector, was_leader = await self._call_embedding_provider_with_role(query)
                query_vector = self._normalize_vector(query_vector)
                if query_vector:
                    self._notify_auth("embedding", emb_provider_key, self.embedding_provider)
                if emb_breaker is not None and query_vector and (was_leader or emb_is_probe):
                    emb_breaker.record_success(emb_provider_key, provider_obj_id=emb_obj_id)
                    emb_probe_settled = True
            except _SharedInflightEmbeddingError as shared_err:
                error = shared_err.cause
                self._notify_auth("embedding", emb_provider_key, self.embedding_provider, error=error)
                info["embedding_reason"] = f"embedding_query_error:{clean_text(self._describe_exception(error), 120)}"
                info["embedding_fallback"] = "local_fts_keyword"
                info["embedding_timeout_ms"] = self.embedding_timeout_ms
                return [], {}, info
            except Exception as error:
                self._notify_auth("embedding", emb_provider_key, self.embedding_provider, error=error)
                if emb_breaker is not None and is_transient_provider_failure(error):
                    emb_breaker.record_failure(emb_provider_key, is_probe=emb_is_probe, provider_obj_id=emb_obj_id)
                    emb_probe_settled = True
                info["embedding_reason"] = f"embedding_query_error:{clean_text(self._describe_exception(error), 120)}"
                info["embedding_fallback"] = "local_fts_keyword"
                info["embedding_timeout_ms"] = self.embedding_timeout_ms
                return [], {}, info
            finally:
                if emb_breaker is not None and emb_is_probe and not emb_probe_settled:
                    emb_breaker.release_probe(emb_provider_key)
        if not query_vector:
            info["embedding_reason"] = "empty_query_vector"
            return [], {}, info

        from .vector_search import VectorSnapshotChanged

        block_profile = self._query_blocks_profile_retrieval(query)
        authorization_key = (
            ctx.scope, ctx.session_id, ctx.platform, ctx.user_id, ctx.group_id,
            ctx.bot_id, ctx.persona_id, ctx.subject_person_id,
            ctx.identity_assurance, ctx.strict_session_only,
            self.policy.allow_self_timeline_everywhere, self.policy.allow_group_public_in_private,
            self.policy.hide_pending_review, self.policy.include_raw_events,
            self.policy.enable_acl_rules, bool(getattr(self.policy, "admin_read_all", False)),
            self.private_topology_enabled, self.group_topology_enabled,
        )
        time_ref_filter = None
        time_post_filter = None
        if time_intent is not None and time_intent.active:
            w_start_dt = self._parse_time(time_intent.start_at)
            w_end_dt = self._parse_time(time_intent.end_at)
            if w_start_dt is not None and w_end_dt is not None:
                w_start_ts = (w_start_dt - _EPOCH).total_seconds()
                w_end_ts = (w_end_dt - _EPOCH).total_seconds()

                def time_ref_filter(ref: Any) -> bool:
                    return any(
                        start < w_end_ts and end > w_start_ts
                        for start, end in ref.time_ranges
                    )

                def time_post_filter(memory: MemoryRecord) -> bool:
                    return self._memory_overlaps_time_window(memory, time_intent)

        target_ref_filter = None
        target_post_filter = None
        if target_filter is not None and hasattr(target_filter, "matches_memory"):
            target_allowed_ids: frozenset[str] | None = None
            target_loader = getattr(self.store, "list_target_person_candidate_memories", None)
            if callable(target_loader) and hasattr(target_filter, "store_query_spec"):
                try:
                    target_spec = target_filter.store_query_spec(limit=10000)
                    target_mems = await target_loader(target_spec, include_pending=include_pending)
                    target_allowed_ids = frozenset(
                        clean_text(m.id, 120)
                        for m in target_mems
                        if clean_text(getattr(m, "id", ""), 120) and target_filter.matches_memory(m)
                    )
                except Exception:
                    target_allowed_ids = None
            if target_allowed_ids is None:
                def target_post_filter(memory: MemoryRecord) -> bool:
                    return bool(target_filter.matches_memory(memory))
            else:
                if not target_allowed_ids:
                    info["embedding_reason"] = "target_filter_empty"
                    return [], {}, info
                allowed_id_set = target_allowed_ids

                def target_ref_filter(ref: Any) -> bool:
                    return ref.memory_id in allowed_id_set

                def target_post_filter(memory: MemoryRecord) -> bool:
                    return bool(target_filter.matches_memory(memory))

        ref_filter = None
        if time_ref_filter is not None and target_ref_filter is not None:
            def ref_filter(ref: Any) -> bool:
                return time_ref_filter(ref) and target_ref_filter(ref)
        elif time_ref_filter is not None:
            ref_filter = time_ref_filter
        elif target_ref_filter is not None:
            ref_filter = target_ref_filter

        post_filter = None
        if time_post_filter is not None and target_post_filter is not None:
            def post_filter(memory: MemoryRecord) -> bool:
                return time_post_filter(memory) and target_post_filter(memory)
        elif time_post_filter is not None:
            post_filter = time_post_filter
        elif target_post_filter is not None:
            post_filter = target_post_filter

        # A data/ACL race retries once with current authorization and the same
        # query vector. No second provider request, no importance-based fallback.
        acl_rev_fn = getattr(self.store, "acl_revision", None)
        for attempt in range(2):
            try:
                revision = await self.store.memory_revision()
                reuse_acl = False
                if attempt == 0 and acl_state is not None:
                    if not self.policy.enable_acl_rules:
                        reuse_acl = True
                    elif acl_revision is not None:
                        current_acl_rev = (
                            await acl_rev_fn() if callable(acl_rev_fn) else revision
                        )
                        reuse_acl = current_acl_rev == acl_revision
                if reuse_acl:
                    current_acl_state = acl_state
                else:
                    current_acl_state = (
                        await self._acl_state()
                        if self.policy.enable_acl_rules
                        else self._empty_acl_state()
                    )
                    if acl_state is not None:
                        acl_state.clear()
                        acl_state.update(current_acl_state)
                selection_time = datetime.now(timezone.utc)
                ctx_env = ScopeEnvelope.from_context(ctx)
                ctx_bot_clean = clean_text(getattr(ctx, "bot_id", ""), 160)
                ctx_persona_clean = clean_text(getattr(ctx, "persona_id", ""), 96)
                admin_read_flag = bool(getattr(self.policy, "admin_read_all", False))

                def eligible(
                    memory: MemoryRecord,
                    *,
                    record_env: ScopeEnvelope | None = None,
                    specific_bot_ids: frozenset[str] | None = None,
                ) -> bool:
                    visible, blocked = self._search_visibility_reason(
                        memory,
                        ctx,
                        current_acl_state,
                        ctx_env=ctx_env,
                        record_env=record_env,
                        specific_bot_ids=specific_bot_ids,
                    )
                    return bool(
                        visible
                        and not blocked
                        and is_memory_lifecycle_eligible(
                            memory,
                            ctx,
                            now=selection_time,
                            admin_read_all=admin_read_flag,
                            context_bot_id=ctx_bot_clean,
                            context_persona_id=ctx_persona_clean,
                        )
                    )

                eligible._accepts_precomputed_envelope = True  # type: ignore[attr-defined]

                try:
                    search_kwargs: dict[str, Any] = {
                        "provider_id": self.embedding_provider_id,
                        "query": query_vector,
                        "expected_revision": revision,
                        "authorization_key": authorization_key,
                        "eligible": eligible,
                        "include_pending": include_pending,
                        "top_k": self.embedding_top_k,
                        "threshold": self.embedding_score_threshold,
                        "batch_size": self.embedding_candidate_limit,
                        "max_text_chars": self.embedding_max_text_chars,
                        "selection_time": selection_time.timestamp(),
                        "excluded_memory_types": PROFILE_MEMORY_TYPES if block_profile else frozenset(),
                    }
                    if ref_filter is not None:
                        search_kwargs["ref_filter"] = ref_filter
                        search_kwargs["post_filter"] = post_filter
                    if apply_csls and self.csls_hubness_enabled:
                        search_kwargs["csls_hubness_enabled"] = True
                    memories, scores, diagnostics = await self.store.search_memory_embeddings(
                        **search_kwargs
                    )
                except asyncio.CancelledError:
                    if not getattr(self.store, "_closing", False) and not getattr(self.store, "_closed", False):
                        warmup_key = (
                            self.embedding_provider_id,
                            len(query_vector),
                            bool(include_pending),
                            self.embedding_max_text_chars,
                            authorization_key,
                        )
                        schedule_warmup = getattr(self.store, "schedule_vector_snapshot_warmup", None)
                        if callable(schedule_warmup):
                            schedule_warmup(
                                warmup_key=warmup_key,
                                provider_id=self.embedding_provider_id,
                                query=query_vector,
                                expected_revision=revision,
                                authorization_key=authorization_key,
                                eligible=eligible,
                                include_pending=include_pending,
                                top_k=self.embedding_top_k,
                                threshold=self.embedding_score_threshold,
                                batch_size=self.embedding_candidate_limit,
                                max_text_chars=self.embedding_max_text_chars,
                                selection_time=selection_time.timestamp(),
                            )
                    raise
                info.update(diagnostics)
                info["embedding_query_vector_ready"] = True
                if evt_context_out is not None:
                    scope_key = (
                        self.embedding_provider_id,
                        len(query_vector),
                        bool(include_pending),
                        self.embedding_max_text_chars,
                        authorization_key,
                    )
                    vec_rev = str(diagnostics.get("embedding_revision") or revision or "")
                    evt_corpus_size = int(
                        diagnostics.get("evt_probe_corpus_size")
                        or diagnostics.get("embedding_candidates")
                        or 0
                    )
                    evt_context_out["query_embedding"] = query_vector
                    evt_context_out["scope_key"] = scope_key
                    evt_context_out["vector_revision"] = vec_rev
                    evt_context_out["corpus_size"] = evt_corpus_size
                    evt_context_out["probe_pool"] = get_cached_evt_probe_pool(
                        self.store,
                        scope_key=scope_key,
                        vector_revision=vec_rev,
                    )
                    csls_raw_vec_scores = diagnostics.get("csls_raw_vector_scores")
                    if isinstance(csls_raw_vec_scores, Mapping) and csls_raw_vec_scores:
                        evt_context_out["raw_vector_scores"] = dict(csls_raw_vec_scores)
                return memories, scores, info
            except VectorSnapshotChanged:
                if attempt == 0:
                    continue
                info["embedding_reason"] = "embedding_snapshot_changed"
            except Exception as error:
                info["embedding_reason"] = f"embedding_store_error:{clean_text(error, 120)}"
                break
        return [], {}, info

    @staticmethod
    def _is_embedding_provider(provider: Any) -> bool:
        return any(
            callable(getattr(provider, name, None))
            for name in ("get_embedding", "get_embeddings", "get_embeddings_batch")
        )

    def _cached_query_vector(self, text: str) -> list[float]:
        """A repeated question should not pay for a second embedding call."""
        if self.query_vector_cache_ttl_seconds <= 0 or not text:
            return []
        from .vector_search import get_shared_query_embedding, normalize_query_embedding_text

        norm_text = normalize_query_embedding_text(text)
        if not norm_text:
            return []
        cache_key = (self.embedding_provider_id, norm_text)
        entry = self._query_vector_cache.get(cache_key)
        if entry is not None:
            stored_at, vector = entry
            if time.monotonic() - stored_at <= self.query_vector_cache_ttl_seconds:
                return list(vector)
            self._query_vector_cache.pop(cache_key, None)

        shared = get_shared_query_embedding(
            self.embedding_provider,
            self.embedding_provider_id,
            norm_text,
            self.query_vector_cache_ttl_seconds,
        )
        if shared:
            self._query_vector_cache[cache_key] = (time.monotonic(), list(shared))
            return shared
        return []

    def _store_query_vector(self, text: str, vector: list[float]) -> None:
        if self.query_vector_cache_ttl_seconds <= 0 or not text or not vector:
            return
        from .vector_search import normalize_query_embedding_text, put_shared_query_embedding

        norm_text = normalize_query_embedding_text(text)
        if not norm_text:
            return
        cache_key = (self.embedding_provider_id, norm_text)
        self._query_vector_cache[cache_key] = (time.monotonic(), list(vector))
        if len(self._query_vector_cache) > 64:
            oldest = min(self._query_vector_cache.items(), key=lambda item: item[1][0])[0]
            self._query_vector_cache.pop(oldest, None)

        put_shared_query_embedding(
            self.embedding_provider,
            self.embedding_provider_id,
            norm_text,
            vector,
        )

    async def _call_embedding_provider(self, text: str) -> list[float]:
        try:
            vector, _was_leader = await self._call_embedding_provider_with_role(text)
            return vector
        except _SharedInflightEmbeddingError as shared_err:
            raise shared_err.cause from None

    async def _call_embedding_provider_with_role(self, text: str) -> tuple[list[float], bool]:
        provider = self.embedding_provider
        text = clean_text(text, 2000)
        if provider is None:
            return [], True
        cached = self._cached_query_vector(text)
        if cached:
            return cached, False
        deadline = time.monotonic() + self.embedding_timeout_ms / 1000.0

        from .vector_search import normalize_query_embedding_text

        norm_text = normalize_query_embedding_text(text)
        inflight_key: tuple[int, int, str, str] | None = None
        leader_future: asyncio.Future[_InflightEmbeddingOutcome] | None = None
        if self.query_vector_cache_ttl_seconds > 0 and norm_text:
            try:
                loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                inflight_key = (id(loop), id(provider), self.embedding_provider_id, norm_text)
                join_retries = 0
                while True:
                    with _QUERY_EMBEDDING_INFLIGHT_LOCK:
                        existing_future = _QUERY_EMBEDDING_INFLIGHT.get(inflight_key)
                        if existing_future is None or existing_future.done():
                            leader_future = loop.create_future()
                            _QUERY_EMBEDDING_INFLIGHT[inflight_key] = leader_future
                            existing_future = None
                    if existing_future is None:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _SharedInflightEmbeddingError(asyncio.TimeoutError())
                    try:
                        async with exclude_model_call_wait():
                            outcome = await await_with_timeout(
                                asyncio.shield(existing_future), remaining
                            )
                    except asyncio.TimeoutError as timeout_exc:
                        raise _SharedInflightEmbeddingError(timeout_exc) from None
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        cancelling_fn = getattr(current, "cancelling", None) if current is not None else None
                        if callable(cancelling_fn) and cancelling_fn() > 0:
                            raise
                        outcome = _InflightEmbeddingOutcome(leader_cancelled=True)
                    if outcome.leader_cancelled:
                        if join_retries < 1 and (deadline - time.monotonic()) > 0:
                            join_retries += 1
                            continue
                        raise _SharedInflightEmbeddingError(
                            RuntimeError("embedding_leader_cancelled")
                        )
                    if outcome.error is not None:
                        raise _SharedInflightEmbeddingError(outcome.error)
                    return list(outcome.vector or ()), False

        async def maybe_wait(method: Any, *args: Any, **kwargs: Any) -> Any:
            async def invoke() -> Any:
                is_async = inspect.iscoroutinefunction(method) or inspect.iscoroutinefunction(
                    getattr(method, "__call__", None)
                )
                if is_async:
                    result = method(*args, **kwargs)
                else:
                    result = await asyncio.to_thread(method, *args, **kwargs)
                if inspect.isawaitable(result):
                    return await result
                return result

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            async with exclude_model_call_wait():
                return await await_with_timeout(invoke(), remaining)

        get_embedding = getattr(provider, "get_embedding", None)
        get_embeddings = getattr(provider, "get_embeddings", None)
        get_embeddings_batch = getattr(provider, "get_embeddings_batch", None)
        started = datetime.now(timezone.utc)
        payload: Any = None
        success = False
        error = ""
        called_provider = False
        result_vector: list[float] = []
        caught_exc: BaseException | None = None
        try:
            if callable(get_embedding):
                called_provider = True
                payload = await maybe_wait(get_embedding, text)
                success = True
                result_vector = self._coerce_vector(payload)
                self._store_query_vector(text, result_vector)
                return result_vector, True

            if callable(get_embeddings):
                called_provider = True
                payload = await maybe_wait(get_embeddings, [text])
                success = True
                result_vector = self._first_vector(payload)
                self._store_query_vector(text, result_vector)
                return result_vector, True

            if callable(get_embeddings_batch):
                called_provider = True
                try:
                    payload = await maybe_wait(
                        get_embeddings_batch,
                        [text],
                        batch_size=1,
                        tasks_limit=1,
                        max_retries=1,
                    )
                except TypeError:
                    payload = await maybe_wait(get_embeddings_batch, [text])
                success = True
                result_vector = self._first_vector(payload)
                self._store_query_vector(text, result_vector)
                return result_vector, True
            return [], True
        except BaseException as exc:
            caught_exc = exc
            if isinstance(exc, Exception):
                error = self._describe_exception(exc)
            raise
        finally:
            if inflight_key is not None and leader_future is not None:
                with _QUERY_EMBEDDING_INFLIGHT_LOCK:
                    if _QUERY_EMBEDDING_INFLIGHT.get(inflight_key) is leader_future:
                        _QUERY_EMBEDDING_INFLIGHT.pop(inflight_key, None)
                if not leader_future.done():
                    if caught_exc is not None:
                        if isinstance(caught_exc, Exception):
                            leader_future.set_result(_InflightEmbeddingOutcome(error=caught_exc))
                        else:
                            # Isolate leader cancellation/BaseException so concurrent followers
                            # never receive CancelledError and can retry or fall back to FTS.
                            leader_future.set_result(_InflightEmbeddingOutcome(leader_cancelled=True))
                    else:
                        leader_future.set_result(_InflightEmbeddingOutcome(vector=list(result_vector)))
            if called_provider:
                elapsed_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
                self._record_usage(
                    task="memory_embedding_query",
                    provider_id=self.embedding_provider_id or "<auto>",
                    prompt=text,
                    completion="",
                    resp=payload,
                    success=success,
                    elapsed_ms=elapsed_ms,
                    error=error,
                )

    @staticmethod
    def _describe_exception(error: BaseException) -> str:
        message = str(error).strip()
        name = type(error).__name__
        return f"{name}: {message}" if message else name

    @staticmethod
    def _usage_prompt_for_rerank(query: str, documents: list[str]) -> str:
        doc_lines = [
            f"{index + 1}. {clean_text(document, 700)}"
            for index, document in enumerate(documents[:80])
            if clean_text(document, 700)
        ]
        return clean_text(
            f"query: {clean_text(query, 1000)}\n\ndocuments:\n" + "\n".join(doc_lines),
            12000,
        )

    def _record_usage(
        self,
        *,
        task: str,
        provider_id: str,
        prompt: str,
        completion: str,
        resp: Any,
        success: bool,
        elapsed_ms: int,
        error: str = "",
    ) -> None:
        recorder = self.usage_recorder
        if not callable(recorder):
            return
        try:
            recorder(
                task=task,
                provider_id=provider_id,
                prompt=prompt,
                completion=completion,
                resp=resp,
                success=success,
                elapsed_ms=elapsed_ms,
                error=error,
            )
        except Exception:
            pass

    @staticmethod
    def _coerce_vector(value: Any) -> list[float]:
        if value is None:
            return []
        if isinstance(value, dict):
            for key in ("embedding", "vector"):
                if key in value:
                    vector = RetrievalEngine._coerce_vector(value.get(key))
                    if vector:
                        return vector
            for key in ("data", "embeddings", "vectors"):
                if key in value:
                    vector = RetrievalEngine._coerce_vector(value.get(key))
                    if vector:
                        return vector
            return []
        for attr in ("embedding", "vector", "data", "embeddings", "vectors"):
            if hasattr(value, attr):
                vector = RetrievalEngine._coerce_vector(getattr(value, attr, None))
                if vector:
                    return vector
        if not isinstance(value, (list, tuple)):
            return []
        vector: list[float] = []
        for item in value:
            if isinstance(item, bool):
                return []
            try:
                numeric = float(item)
            except Exception:
                return RetrievalEngine._coerce_vector(value[0]) if value and not vector else []
            if not math.isfinite(numeric):
                return []
            vector.append(numeric)
        return vector

    def _first_vector(self, payload: Any) -> list[float]:
        return self._coerce_vector(payload)

    @staticmethod
    def _normalize_vector(vector: Any) -> list[float]:
        values = RetrievalEngine._coerce_vector(vector)
        if not values or not all(math.isfinite(value) for value in values):
            return []
        norm = math.hypot(*values)
        if not math.isfinite(norm) or norm <= 0:
            return []
        return [value / norm for value in values]

    @staticmethod
    def _cosine_similarity(query_vector: list[float], memory_vector: list[float]) -> float:
        """余弦相似度。

        查询向量在调用前已由 ``_normalize_vector`` 归一化；库内向量在
        ``list_embedding_candidate_rows`` 缓存填充时已统一 L2 归一化，
        因此这里直接做点积即可，避免对每个候选重复归一化遍历。
        """
        if not query_vector or not memory_vector or len(query_vector) != len(memory_vector):
            return 0.0
        score = sum(a * b for a, b in zip(query_vector, memory_vector))
        return max(-1.0, min(1.0, float(score)))

    def _embedding_document_text(self, memory: MemoryRecord) -> str:
        return memory_embedding_text(memory, max_chars=self.embedding_max_text_chars)

    def _embedding_text_hash(self, memory: MemoryRecord) -> str:
        return memory_embedding_text_hash(memory, max_chars=self.embedding_max_text_chars)

    def _keyword_candidate_terms(self, query: str, terms: list[str]) -> list[str]:
        keyword_terms = list(terms)
        compact = re.sub(r"\s+", "", clean_text(query, 1000)).lower()
        for phrase in self._concrete_exact_phrases(compact):
            if phrase not in keyword_terms:
                keyword_terms.append(phrase)
        return keyword_terms[:24]

    def _concrete_exact_phrases(self, compact_query: str) -> list[str]:
        phrases: list[str] = []
        for phrase in re.findall(r"[\u4e00-\u9fff]{3,}", compact_query):
            trimmed = self._trim_query_scaffold_phrase(phrase)
            if len(trimmed) >= 3 and trimmed not in phrases:
                phrases.append(trimmed)
            if len(phrases) >= 8:
                break
        return phrases

    def _knowledge_graph_anchor_terms(
        self,
        labels: list[str],
        *,
        seed_terms: list[str],
        limit: int,
    ) -> list[str]:
        seed = {clean_text(term, 80).lower() for term in seed_terms if clean_text(term, 80)}
        candidates: dict[str, float] = {}
        first_seen: dict[str, int] = {}
        order = 0

        def add(raw: str, bonus: float = 0.0) -> None:
            nonlocal order
            term = self._trim_graph_anchor(raw)
            if self._is_graph_anchor_noise(term):
                return
            score = self._graph_anchor_quality(term) + bonus
            if term in seed:
                score += 0.8
            if score <= 0.65:
                return
            if term not in first_seen:
                first_seen[term] = order
                order += 1
            candidates[term] = max(candidates.get(term, 0.0), score)

        for label in labels or []:
            text = clean_text(label, 240).lower()
            if not text:
                continue
            for quoted in re.findall(r"[\"'“”‘’「」『』]([^\"'“”‘’「」『』]{2,16})[\"'“”‘’「」『』]", text):
                add(quoted, 0.8)
            for token in re.findall(r"[a-z0-9_]{3,}", text):
                add(token, 0.2)
            compact = re.sub(r"[\s,，。.!！~～…、:：;；\"'“”‘’()（）\[\]【】<>《》]+", "", text)
            for block in re.findall(r"[\u4e00-\u9fff]+", compact):
                for segment in self._graph_anchor_segments(block):
                    if 2 <= len(segment) <= 8:
                        add(segment, 0.45 if len(segment) >= 3 else 0.0)
                    for size in range(min(6, len(segment)), 1, -1):
                        for index in range(0, len(segment) - size + 1):
                            add(segment[index : index + size], 0.15 if size >= 3 else 0.0)

        if not candidates:
            return []
        ordered = sorted(
            candidates.items(),
            key=lambda item: (-item[1], first_seen.get(item[0], 9999), -len(item[0]), item[0]),
        )
        selected: list[str] = []
        for term, _score in ordered:
            if self._graph_anchor_redundant(term, selected):
                continue
            selected.append(term)
            if len(selected) >= max(1, int(limit or 1)):
                break
        return selected

    @staticmethod
    def _graph_anchor_segments(block: str) -> list[str]:
        pieces = re.split(
            r"(?:为什么|怎么|什么|哪个|哪次|是否|是不是|有没有|称呼|叫做|起因|原因|因为|所以|"
            r"不爱吃|爱吃|不吃|好吃|难吃|吃|喝|提到|提起|念叨|关于|相关|属于|"
            r"当前|记忆|总结|阶段|会话|用户|消息|回复|来源|可见性|现实层|置信|绰号|"
            r"[我你他她它咱咱们我们你们他们她们它们的是了嘛吗呢吧呀哦啊嗯哈和与或在有把被给让对向从到地为])",
            block,
        )
        return [piece for piece in pieces if piece]

    @staticmethod
    def _trim_graph_anchor(term: str) -> str:
        """Normalize a graph anchor structurally without hardcoded Chinese wordlists."""
        text = clean_text(term, 80).lower()
        if not text:
            return ""
        return text.strip(" \t\r\n,，。.!！?？~～…、:：;；\"'“”‘’()（）[]【】<>《》-_")

    @staticmethod
    def _graph_anchor_quality(term: str) -> float:
        """Score graph anchor specificity purely by length and character diversity."""
        if not term:
            return 0.0
        score = 1.0 + min(2.0, len(term) * 0.18)
        if re.fullmatch(r"[a-z_]+", term) and len(term) <= 2:
            score -= 1.0
        if len(term) >= 4:
            score += 0.65
        if len(term) >= 7:
            score -= 0.55
        unique_ratio = len(set(term)) / max(1, len(term))
        if len(set(term)) <= 1:
            score -= 1.0
        elif len(term) >= 3 and unique_ratio >= 0.75:
            score += 0.35
        return score

    @staticmethod
    def _is_graph_anchor_noise(term: str) -> bool:
        if not term or len(term) < 2:
            return True
        if len(set(term)) <= 1:
            return True
        if term in {"id", "bot"}:
            return True
        return False

    def _graph_anchor_redundant(self, term: str, selected: list[str]) -> bool:
        quality = self._graph_anchor_quality(term)
        for kept in selected:
            if term == kept:
                return True
            kept_quality = self._graph_anchor_quality(kept)
            if term in kept:
                if len(term) == 2 and quality >= kept_quality - 0.25:
                    continue
                return True
            if kept in term and quality <= kept_quality + 0.35:
                return True
        return False

    @staticmethod
    def _trim_query_scaffold_phrase(phrase: str) -> str:
        """Return structurally normalized query phrase (semantic matching delegated to Embedding+Rerank)."""
        return clean_text(phrase, 120).strip(" \t\r\n,，。.!！?？~～…、:：;；\"'“”‘’()（）[]【】<>《》")

    @staticmethod
    def _reciprocal_rank_scores(
        route_lists: tuple[tuple[str, list[MemoryRecord]], ...],
        *,
        rank_constant: int = 60,
        visible_ids: frozenset[str] | set[str] | None = None,
    ) -> dict[str, float]:
        scores: dict[str, float] = {}
        for _route, memories in route_lists:
            seen: set[str] = set()
            rank = 0
            for memory in memories or []:
                memory_id = clean_text(getattr(memory, "id", ""), 120)
                if not memory_id or memory_id in seen:
                    continue
                if visible_ids is not None and memory_id not in visible_ids:
                    continue
                seen.add(memory_id)
                rank += 1
                scores[memory_id] = scores.get(memory_id, 0.0) + (1.0 / (rank_constant + rank))
        return scores

    @staticmethod
    def _merge_candidate_memories(
        ranked_candidates: list[MemoryRecord],
        current_window_candidates: list[MemoryRecord],
        fts_candidates: list[MemoryRecord],
        keyword_candidates: list[MemoryRecord],
        vector_candidates: list[MemoryRecord] | None = None,
        time_window_candidates: list[MemoryRecord] | None = None,
        target_person_candidates: list[MemoryRecord] | None = None,
        speaker_candidates: list[MemoryRecord] | None = None,
    ) -> tuple[list[MemoryRecord], dict[str, set[str]]]:
        merged: list[MemoryRecord] = []
        sources: dict[str, set[str]] = {}
        seen_ids: set[str] = set()

        def add(memory: MemoryRecord, source: str) -> None:
            memory_id = clean_text(memory.id, 120)
            if memory_id:
                sources.setdefault(memory_id, set()).add(source)
            if not memory_id or memory_id not in seen_ids:
                merged.append(memory)
                if memory_id:
                    seen_ids.add(memory_id)

        for memory in target_person_candidates or []:
            add(memory, "target_person")
        for memory in fts_candidates:
            add(memory, "fts")
        for memory in speaker_candidates or []:
            add(memory, "speaker_participation")
        for memory in current_window_candidates:
            add(memory, "current_window")
        for memory in keyword_candidates:
            add(memory, "keyword")
        for memory in time_window_candidates or []:
            add(memory, "time_window")
        for memory in vector_candidates or []:
            add(memory, "vector")
        for memory in ranked_candidates:
            add(memory, "priority")
        return merged, sources

    @staticmethod
    def _candidate_source_reason(memory_id: str, sources: dict[str, set[str]]) -> str:
        item_sources = sorted(sources.get(clean_text(memory_id, 120), set()))
        if not item_sources:
            item_sources = ["unknown"]
        return "candidate_route=" + "+".join(item_sources)

    @staticmethod
    def _merge_terms(primary: list[str], extra: list[str], *, limit: int = 40) -> list[str]:
        merged: list[str] = []
        for term in [*primary, *extra]:
            text = clean_text(term, 80).lower()
            if text and text not in merged:
                merged.append(text)
            if len(merged) >= limit:
                break
        return merged

    def _search_visibility_reason(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        acl_state: dict[str, object],
        *,
        include_core_memory: bool = False,
        allow_historical_superseded: bool = False,
        ctx_env: ScopeEnvelope | None = None,
        record_env: ScopeEnvelope | None = None,
        specific_bot_ids: frozenset[str] | set[str] | None = None,
    ) -> tuple[str, str]:
        if is_memory_placeholder(memory):
            return "", "placeholder_memory"
        is_core = memory.memory_type == "core_memory" or (memory.metadata or {}).get("core_memory") is True
        historical_superseded_candidate = (
            allow_historical_superseded
            and clean_text(getattr(memory, "validity_status", ""), 40).lower() == "superseded"
            and clean_text(getattr(memory, "lifecycle", ""), 40).lower() == "archived"
        )
        quality_allowed, quality_reason = (
            (True, "static_core_memory") if include_core_memory and is_core
            else self._profile_retrieval_decision(
                memory,
                allow_historical_superseded=historical_superseded_candidate,
            )
        )
        if not quality_allowed:
            return "", quality_reason
        visibility_target = (
            replace(memory, lifecycle="stable_memory")
            if historical_superseded_candidate
            else memory
        )
        if ctx_env is not None or record_env is not None or specific_bot_ids is not None:
            same_record = visibility_target is memory
            visible, visibility_reason = self.policy.is_visible(
                visibility_target,
                ctx,
                ctx_env=ctx_env,
                record_env=record_env if same_record else None,
                specific_bot_ids=specific_bot_ids if same_record else None,
            )
        else:
            visible, visibility_reason = self.policy.is_visible(visibility_target, ctx)
        acl_deny_reason = self._acl_deny_reason(visibility_target, ctx, acl_state)
        if visible:
            if acl_deny_reason:
                return "", acl_deny_reason
            if not self.policy.admin_read_all:
                audience_reason = self._audience_block_reason(visibility_target, ctx, acl_state)
                if audience_reason:
                    return "", audience_reason
            return visibility_reason, ""
        if acl_deny_reason:
            return "", acl_deny_reason
        if visibility_reason == "cross_window_sensitive":
            return "", visibility_reason
        acl_reason = self._acl_visibility_reason(visibility_target, ctx, visibility_reason, acl_state)
        if acl_reason:
            if not self.policy.admin_read_all:
                audience_reason = self._audience_block_reason(visibility_target, ctx, acl_state)
                if audience_reason:
                    return "", audience_reason
            return acl_reason, ""
        privacy_reason = self._acl_privacy_guard_reason(visibility_target, ctx, visibility_reason, acl_state)
        return "", privacy_reason or visibility_reason

    def _audience_block_reason(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        acl_state: dict[str, object],
    ) -> str:
        if memory.visibility not in {"group_public", "private_pair"}:
            return ""
        owner = self._memory_owner(memory)
        reader = self._reader_window(ctx)
        if not owner or not reader or owner == reader:
            return ""
        if VisibilityPolicy.is_cross_window_sensitive(memory):
            return "cross_window_sensitive"
        if reader[0] != "group":
            return ""
        allow_pairs = acl_state.get("allow", set())
        explicit_allowed = (
            bool(self.policy.enable_acl_rules)
            and isinstance(allow_pairs, set)
            and (*owner, *reader) in allow_pairs
        )
        bot_ids = set(extract_specific_bot_ids(memory))
        ctx_bot = clean_text(getattr(ctx, "bot_id", ""), 120)
        if ctx_bot:
            bot_ids.add(ctx_bot)
        is_summary = clean_text(getattr(memory, "memory_type", ""), 64).lower() == "conversation_summary"
        participants = VisibilityPolicy.public_speakers(memory)
        speaker = clean_text(getattr(ctx, "user_id", ""), 160)
        return audience_block(
            owner,
            reader,
            speaker,
            participants,
            allowed=explicit_allowed,
            sensitive=False,
            bot_ids=bot_ids,
            is_multi_speaker_summary=is_summary,
        )

    @staticmethod
    def _profile_retrieval_decision(
        memory: MemoryRecord,
        *,
        allow_historical_superseded: bool = False,
    ) -> tuple[bool, str]:
        """Keep inactive and low-quality profile candidates out of every route."""
        memory_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        if memory_type == "core_memory" or metadata.get("core_memory") is True:
            return False, "static_core_memory"
        profile_state = clean_text(metadata.get("profile_state"), 40).lower()
        review_status = clean_text(getattr(memory, "review_status", ""), 40).lower()
        lifecycle = clean_text(getattr(memory, "lifecycle", ""), 40).lower()
        is_profile = memory_type in PROFILE_MEMORY_TYPES or bool(profile_state)
        if is_profile and review_status in {"pending", "rejected"}:
            return False, f"profile_review_{review_status}"
        if allow_historical_superseded and clean_text(getattr(memory, "validity_status", ""), 40).lower() == "superseded":
            if profile_state in {"candidate", "pending", "rejected"}:
                return False, f"profile_state_{profile_state}"
            return True, "historical_superseded_compatible"
        if is_profile and lifecycle == "archived":
            return False, "profile_state_archived"
        if profile_state in {
            "candidate",
            "pending",
            "rejected",
            "superseded",
            "archived",
        }:
            return False, f"profile_state_{profile_state}"
        allowed, reason = profile_quality_decision(memory, require_active=True)
        if not allowed:
            return False, reason
        return True, "profile_quality_compatible"

    def _query_allows_profile_fallback(self, query: str) -> bool:
        """Reserve a profile slot without lexical evidence only for profile intent."""
        text = clean_text(query, 1000)
        compact = re.sub(r"[\s，。！？!?,.、~～…]+", "", text).lower()
        return bool(
            compact
            and not self._looks_like_current_task_query(compact)
            and self._looks_like_explicit_profile_query(text)
        )

    def _query_blocks_profile_retrieval(self, query: str) -> bool:
        """Block portrait retrieval for greetings, current state, and empty queries."""
        text = clean_text(query, 1000)
        compact = re.sub(r"[\s，。！？!?,.、~～…]+", "", text).lower()
        if not compact:
            return True
        if self._looks_like_current_state_query(compact):
            return True
        if self._query_allows_profile_fallback(text):
            return False
        greetings = {
            "你好",
            "您好",
            "嗨",
            "哈喽",
            "hello",
            "hi",
            "早",
            "早安",
            "早上好",
            "午安",
            "晚上好",
            "晚安",
            "在吗",
            "在不在",
            "最近好吗",
            "你好吗",
        }
        greeting_base = re.sub(r"(?:呀|啊|哈|哦|喔|哟|啦|呢|诶|欸)+$", "", compact)
        if compact in greetings or greeting_base in greetings:
            return True
        return not bool(self._terms(text))

    def _profile_result_has_relevance(self, item: SearchResult) -> bool:
        reason = clean_text(getattr(item, "reason", ""), 1600).lower()
        if re.search(r"(?:^|;)(?:exact|profile)=1(?:;|$)", reason):
            return True
        hits = re.search(r"(?:^|;)hits=(\d+)", reason)
        if hits and int(hits.group(1)) > 0:
            return True
        vector = re.search(r"(?:^|;)vector=([0-9.]+)", reason)
        if vector:
            try:
                return float(vector.group(1)) >= self.embedding_score_threshold
            except ValueError:
                return False
        return False

    @staticmethod
    def _looks_like_explicit_profile_query(text: str) -> bool:
        source = clean_text(text, 1000).lower()
        compact = re.sub(r"\s+", "", source)
        if not compact:
            return False
        chinese_markers = (
            "我的称呼",
            "称呼我",
            "怎么叫我",
            "如何叫我",
            "该叫我",
            "喊我什么",
            "我叫什么",
            "我的名字",
            "我的姓名",
            "我的昵称",
            "我的职业",
            "我做什么工作",
            "我从事什么工作",
            "我是做什么的",
            "我的生日",
            "我的出生",
            "我的偏好",
            "我喜欢什么",
            "我讨厌什么",
            "我的爱好",
            "我的习惯",
            "我的专业",
            "我的学业",
            "我的星座",
            "我的血型",
            "我的禁忌",
            "我的忌口",
            "我对什么过敏",
            "我不能吃什么",
            "我的沟通习惯",
            "我的边界",
            "我的雷区",
            "我不想聊什么",
            "我的资料",
            "我的画像",
        )
        english_patterns = (
            r"\bmy\s+(?:name|nickname|birthday|occupation|job|profession|"
            r"preferences?|favorites?|favourites?|habits?|profile|major|"
            r"education|zodiac|blood\s+type|allerg(?:y|ies)|boundary)\b",
            r"\bcall\s+me\b",
            r"\babout\s+me\b",
            r"\b(?:myname|mynickname|mybirthday|myoccupation|myjob|"
            r"myprofession|mypreference|myfavorite|myfavourite|myhabit|"
            r"myprofile|mymajor|myeducation|myzodiac|mybloodtype|"
            r"myallergy|myboundary|callme|aboutme)\b",
        )
        if any(marker in compact for marker in chinese_markers) or any(
            re.search(pattern, source) for pattern in english_patterns
        ):
            return True
        occupation_patterns = (
            r"(?:你(?:还)?记得)?我的(?:工作岗位|职位|职务)(?:是)?(?:什么|啥|哪(?:一)?个)?",
            r"(?:你(?:还)?记得)?我(?:现在|目前)?是做什么工作的?",
        )
        general_profile_patterns = (
            r"关于我的(?:资料|画像|个人信息|基本信息)",
            r"(?:关于我|你(?:还)?记得我)(?:你)?(?:记得|知道|了解)(?:什么|哪些)",
        )
        return any(
            re.search(pattern, compact)
            for pattern in (*occupation_patterns, *general_profile_patterns)
        )

    @staticmethod
    def _looks_like_current_task_query(text: str) -> bool:
        """Identify task/project context that must not be treated as a profile query."""
        compact = re.sub(r"\s+", "", clean_text(text, 1000)).lower()
        if not compact:
            return False
        explicit_task_markers = (
            "工作安排",
            "工作进度",
            "工作计划",
            "工作任务",
            "项目安排",
            "项目进度",
            "项目计划",
            "项目任务",
            "学业进度",
            "学习进度",
            "课程进度",
            "作业进度",
            "我们的项目",
            "我们的工作",
            "待办",
            "日程",
            "排班",
            "工单",
        )
        if any(marker in compact for marker in explicit_task_markers):
            return True
        english_context_markers = (
            "job",
            "work",
            "project",
            "task",
            "meeting",
            "schedule",
            "agenda",
        )
        english_state_markers = (
            "progress",
            "plan",
            "status",
            "assignment",
            "deadline",
        )
        if any(marker in compact for marker in english_context_markers) and any(
            marker in compact for marker in english_state_markers
        ):
            return True
        temporal_markers = (
            "今天",
            "今日",
            "现在",
            "当前",
            "这次",
            "本周",
            "这周",
            "最近",
        )
        task_markers = ("工作", "任务", "项目", "计划", "安排", "进度", "日程")
        return any(marker in compact for marker in temporal_markers) and any(
            marker in compact for marker in task_markers
        )

    @staticmethod
    def _profile_query_matches_memory(query: str, memory: MemoryRecord) -> bool:
        memory_type = clean_text(getattr(memory, "memory_type", ""), 80).lower()
        if memory_type not in PROFILE_MEMORY_TYPES:
            return False
        source = clean_text(query, 1000).lower()
        if not RetrievalEngine._looks_like_explicit_profile_query(source):
            return False
        compact = re.sub(
            r"[\s，。！？!?,.、~～…]+", "", source
        )
        if not compact:
            return False
        if any(
            marker in compact
            for marker in ("我的画像", "我的资料", "myprofile", "aboutme")
        ) or re.search(r"关于我的(?:资料|画像|个人信息|基本信息)", compact):
            return True
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        dimension = clean_text(metadata.get("profile_dimension"), 80).lower()
        aliases = {
            "preferred_address": (
                "我的称呼",
                "称呼我",
                "怎么叫我",
                "如何叫我",
                "该叫我",
                "喊我什么",
                "我叫什么",
                "我的昵称",
                "callme",
                "myname",
                "mynickname",
            ),
            "birthday": ("我的生日", "我的出生", "mybirthday"),
            "occupation": (
                "我的职业",
                "我做什么工作",
                "我从事什么工作",
                "我是做什么的",
                "我的工作岗位",
                "我的职位",
                "我的职务",
                "myoccupation",
                "myjob",
                "myprofession",
            ),
            "education": ("我的专业", "我的学业", "mymajor", "myeducation"),
            "zodiac": ("我的星座", "myzodiac"),
            "blood_type": ("我的血型", "mybloodtype"),
            "preference": (
                "我的偏好",
                "我喜欢什么",
                "我讨厌什么",
                "我的爱好",
                "mypreference",
                "myfavorite",
                "myfavourite",
            ),
            "dietary_restriction": (
                "我的禁忌",
                "我的忌口",
                "我对什么过敏",
                "我不能吃什么",
                "myallergy",
            ),
            "communication_preference": ("我的习惯", "我的沟通习惯", "myhabit"),
            "habit": ("我的习惯", "myhabit"),
            "boundary": ("我的边界", "我的雷区", "我不想聊什么", "myboundary"),
        }
        return any(marker in compact for marker in aliases.get(dimension, ()))

    def _prefilter_summary_reason(self, prefiltered: dict[str, int]) -> str:
        total = sum(max(0, int(count or 0)) for count in prefiltered.values())
        top = sorted(prefiltered.items(), key=lambda item: (-item[1], item[0]))[:6]
        detail = ",".join(f"{reason}:{count}" for reason, count in top)
        return f"prefiltered_out_of_search_range:{total};{detail}"

    def _group_recall_fallback_reason(self, memory: MemoryRecord, ctx: SessionContext) -> str:
        """Allow a group turn to retain its own long-term context without query terms.

        Only the current speaker's stable facts and this group's summaries are
        eligible.  The normal lexical ranking still wins when it has evidence;
        this is a floor for short, pronoun-heavy group messages.
        """
        if clean_text(getattr(ctx, "scope", ""), 40).lower() != "group":
            return ""
        slot = self._slot_for_memory(memory, ctx)
        visibility = clean_text(getattr(memory, "visibility", ""), 60).lower()
        scope = clean_text(getattr(memory, "scope", ""), 40).lower()
        current_user = clean_text(getattr(ctx, "user_id", ""), 120)
        current_group = clean_text(getattr(ctx, "group_id", ""), 120)
        if slot == "conversation_summary":
            memory_group = clean_text(getattr(memory, "group_id", ""), 120)
            if scope == "group" and current_group and memory_group == current_group:
                return "group_summary_fallback"
            return ""
        if slot not in {"user_profile", "stable_memory"}:
            return ""
        subject = getattr(memory, "subject", None)
        subject_kind = clean_text(getattr(subject, "kind", ""), 40).lower()
        subject_id = clean_text(getattr(subject, "id", ""), 120)
        if subject_kind != "user" or not current_user or subject_id != current_user:
            return ""
        if slot == "stable_memory":
            if visibility != "shareable":
                return ""
            return "group_shareable_stable_fallback"
        return "group_current_speaker_profile_fallback"

    def _slot_for_memory(self, memory: MemoryRecord, ctx: SessionContext) -> str:
        tags = {str(tag).lower() for tag in (memory.tags or [])}
        memory_type = (memory.memory_type or "").lower()
        reality = (memory.reality_level or "").lower()
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        subject = getattr(memory, "subject", None)
        subject_id = clean_text(getattr(subject, "id", ""), 120).lower()
        context_bot_id = clean_text(getattr(ctx, "bot_id", ""), 120).lower()
        bot_subject = (
            clean_text(getattr(subject, "kind", ""), 40).lower() == "bot"
            and (not subject_id or subject_id in {"self", context_bot_id} or not context_bot_id)
        )
        # conversation_summary 优先归 summary 槽：避免被 bot_subject/open_loop
        # 吸进 self_timeline/open_loop，导致群聊与私聊 summary 槽空置。
        if memory_type == "conversation_summary" or "summary" in tags:
            return "conversation_summary"
        # Bot-owned records carry a stronger slot signal than generic promise
        # weights.  Calibrating a schedule often raises ``open_loop_weight``
        # because its text contains "tomorrow" or "remind"; that must not move
        # a Bot schedule into the overflowable open-loop bucket.
        if (
            memory.visibility == "bot_self"
            or reality in {"bot_action", "persona_life", "fictional_content"}
            or bot_subject
            or memory_type == "schedule_fragment"
            or memory_type
            in {
                "self_action",
                "persona_life",
                "proactive_message",
                "search_action",
                "creative_work",
                "image_action",
                "qzone_action",
                "reading_memory",
                "companion_note",
            }
        ):
            return "self_timeline"
        # conversation_summary 已在最前面优先归 summary 槽。
        if self._memory_is_open_loop(memory, metadata):
            return "open_loop"
        if (
            memory_type
            in {
                "user_profile",
                "user_preference",
                "user_habit",
                "relationship_claim",
                "explicit_memory",
                "manual_memory",
            }
            or (memory_type == "assertion" and metadata.get("profile_dimension"))
            or "stable_fact" in tags
            or "relationship_claim" in tags
        ):
            return "user_profile"
        # Cross-window shareable stable facts belong to the long-term bucket,
        # even though their source scope is private.  They are already filtered
        # by subject/privacy checks before this point.
        if memory.visibility == "shareable":
            return "stable_memory"
        if (
            (ctx.scope == "private" and (memory.visibility == "private_pair" or memory.scope == "private"))
            or (ctx.scope == "group" and (memory.visibility == "group_public" or memory.scope == "group"))
        ):
            from .temporal_freshness import is_current_window_fresh

            if is_current_window_fresh(memory, ctx):
                return "current_window"
            return "stable_memory"
        return "stable_memory"

    @staticmethod
    def _memory_is_open_loop(memory: MemoryRecord, metadata: dict[str, Any]) -> bool:
        def weight(key: str) -> float:
            try:
                return max(0.0, min(1.0, float(metadata.get(key) or 0.0)))
            except Exception:
                return 0.0

        from .temporal_freshness import is_forbidden_open_loop_type

        tags = {clean_text(tag, 80).lower() for tag in (memory.tags or [])}
        memory_type = clean_text(memory.memory_type, 80).lower()
        if is_forbidden_open_loop_type(memory_type):
            return False
        if (
            memory_type == "conversation_summary"
            and (memory.scope == "group" or memory.visibility == "group_public")
        ):
            return False
        phase = clean_text(metadata.get("relationship_phase"), 80).lower()
        if max(weight("open_loop_weight"), weight("promise_weight"), weight("emotional_debt_weight")) >= 0.35:
            return True
        if max(weight("scar_weight"), weight("emotional_weight")) >= 0.58 and phase in {"conflict", "repair", "comfort", "sensitive"}:
            return True
        if memory_type in {"open_loop", "promise", "todo_memory"}:
            return True
        return bool(tags & {"open_loop", "promise", "todo", "unfinished", "emotional_debt"})

    async def _acl_state(self) -> dict[str, object]:
        rules = await self.store.list_acl_rules(enabled_only=True)
        policies = await self.store.list_acl_policies()
        allow_pairs: set[tuple[str, str, str, str]] = set()
        deny_pairs: set[tuple[str, str, str, str]] = set()
        disabled_scopes = {
            scope
            for scope, enabled in (
                ("private", self.private_topology_enabled),
                ("group", self.group_topology_enabled),
            )
            if not enabled
        }
        for rule in rules:
            owner_scope = clean_text(rule.get("owner_scope"), 40)
            owner_id = clean_text(rule.get("owner_id"), 160)
            reader_scope = clean_text(rule.get("reader_scope"), 40)
            reader_id = clean_text(rule.get("reader_id"), 160)
            effect = "deny" if clean_text(rule.get("effect"), 20).lower() == "deny" else "allow"
            if not (owner_scope and owner_id and reader_scope and reader_id):
                continue
            if owner_scope in disabled_scopes or reader_scope in disabled_scopes:
                continue
            pair = (owner_scope, owner_id, reader_scope, reader_id)
            if effect == "deny":
                deny_pairs.add(pair)
            else:
                allow_pairs.add(pair)
        policy_map: dict[tuple[str, str], dict[str, str]] = {}
        for policy in policies:
            scope = clean_text(policy.get("window_scope"), 40)
            window_id = clean_text(policy.get("window_id"), 160)
            if not scope or not window_id:
                continue
            if scope in disabled_scopes:
                continue
            policy_map[(scope, window_id)] = {
                "read_mode": self._normalize_acl_mode(policy.get("read_mode")),
                "share_mode": self._normalize_acl_mode(policy.get("share_mode")),
            }
        return {
            "allow": allow_pairs,
            "deny": deny_pairs,
            "policies": policy_map,
            "disabled_scopes": disabled_scopes,
        }

    def _empty_acl_state(self) -> dict[str, object]:
        return {"allow": set(), "deny": set(), "policies": {}, "disabled_scopes": set()}

    def _acl_deny_reason(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        acl_state: dict[str, object],
    ) -> str:
        owner = self._memory_owner(memory)
        reader = self._reader_window(ctx)
        if not owner or not reader or owner == reader:
            return ""
        disabled_scopes = acl_state.get("disabled_scopes", set())
        if owner[0] in disabled_scopes or reader[0] in disabled_scopes:
            return f"topology_disabled:{owner[0]}:{owner[1]}->{reader[0]}:{reader[1]}"
        deny_pairs = acl_state.get("deny", set())
        pair = (owner[0], owner[1], reader[0], reader[1])
        if pair in deny_pairs:
            return f"acl_denied:{owner[0]}:{owner[1]}->{reader[0]}:{reader[1]}"
        return ""

    @staticmethod
    def _is_acl_overridable_visibility_reason(memory: MemoryRecord, default_reason: str) -> bool:
        if default_reason in {"other_group_public", "other_private_pair", "private_pair_not_current_private"}:
            return True
        # When both private users carry explicit_linked person bindings pointing
        # to different people, VisibilityPolicy.is_visible() short-circuits with
        # "other_person" before reaching "other_private_pair". Explicit ACL
        # rules between their windows must still apply to private_pair rows.
        return default_reason == "other_person" and memory.visibility == "private_pair"

    def _acl_visibility_reason(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        default_reason: str,
        acl_state: dict[str, object],
    ) -> str:
        if not self._is_acl_overridable_visibility_reason(memory, default_reason):
            return ""
        owner = self._memory_owner(memory)
        reader = self._reader_window(ctx)
        if not owner or not reader or owner == reader:
            return ""
        disabled_scopes = acl_state.get("disabled_scopes", set())
        if owner[0] in disabled_scopes or reader[0] in disabled_scopes:
            return ""
        pair = (owner[0], owner[1], reader[0], reader[1])
        deny_pairs = acl_state.get("deny", set())
        if pair in deny_pairs:
            return ""
        allow_pairs = acl_state.get("allow", set())
        if pair in allow_pairs:
            return f"acl_allowed:{owner[0]}:{owner[1]}->{reader[0]}:{reader[1]}"
        if default_reason == "other_person":
            return ""
        policies = acl_state.get("policies", {})
        owner_policy = self._acl_policy_for(policies, owner)
        reader_policy = self._acl_policy_for(policies, reader)
        if owner_policy.get("share_mode") == "blacklist" and reader_policy.get("read_mode") == "blacklist":
            if self._requires_explicit_allow(owner, reader):
                return ""
            return f"acl_blacklist_default:{owner[0]}:{owner[1]}->{reader[0]}:{reader[1]}"
        return ""

    def _acl_privacy_guard_reason(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        default_reason: str,
        acl_state: dict[str, object],
    ) -> str:
        if not self._is_acl_overridable_visibility_reason(memory, default_reason):
            return ""
        owner = self._memory_owner(memory)
        reader = self._reader_window(ctx)
        if not owner or not reader or owner == reader or not self._requires_explicit_allow(owner, reader):
            return ""
        pair = (owner[0], owner[1], reader[0], reader[1])
        if pair in acl_state.get("allow", set()) or pair in acl_state.get("deny", set()):
            return ""
        policies = acl_state.get("policies", {})
        owner_policy = self._acl_policy_for(policies, owner)
        reader_policy = self._acl_policy_for(policies, reader)
        if owner_policy.get("share_mode") == "blacklist" and reader_policy.get("read_mode") == "blacklist":
            return f"acl_privacy_guard_requires_allow:{owner[0]}:{owner[1]}->{reader[0]}:{reader[1]}"
        return ""

    def _requires_explicit_allow(self, owner: tuple[str, str], reader: tuple[str, str]) -> bool:
        return owner[0] == "private" and reader[0] == "group"

    def _acl_policy_for(self, policies: object, window: tuple[str, str]) -> dict[str, str]:
        if isinstance(policies, dict):
            policy = policies.get(window)
            if isinstance(policy, dict):
                return {
                    "read_mode": self._normalize_acl_mode(policy.get("read_mode")),
                    "share_mode": self._normalize_acl_mode(policy.get("share_mode")),
                }
        default_mode = "blacklist" if window[0] == "group" else "whitelist"
        return {"read_mode": default_mode, "share_mode": default_mode}

    def _normalize_acl_mode(self, mode: object) -> str:
        return "blacklist" if clean_text(mode, 20).lower() == "blacklist" else "whitelist"

    def _memory_owner(self, memory: MemoryRecord) -> tuple[str, str] | None:
        if memory.scope == "group" or memory.visibility == "group_public":
            owner_id = memory.group_id
            if not owner_id and memory.object.kind == "group":
                owner_id = memory.object.id
            if not owner_id and memory.subject.kind == "group":
                owner_id = memory.subject.id
            if not owner_id:
                owner_id = session_target_id(memory.session_id, "group") or memory.session_id
            return ("group", clean_text(owner_id, 160)) if owner_id else None
        if memory.scope == "private" or memory.visibility == "private_pair":
            owner_id = ""
            for entity in (memory.subject, memory.object):
                if entity.kind == "user" and entity.id and entity.id != "self":
                    owner_id = entity.id
                    break
            if not owner_id:
                owner_id = session_target_id(memory.session_id, "private") or memory.session_id
            return ("private", clean_text(owner_id, 160)) if owner_id else None
        return None

    def _reader_window(self, ctx: SessionContext) -> tuple[str, str] | None:
        if ctx.scope == "group":
            reader_id = ctx.group_id or ctx.session_id
            return ("group", clean_text(reader_id, 160)) if reader_id else None
        if ctx.scope == "private":
            reader_id = ctx.user_id or ctx.session_id
            return ("private", clean_text(reader_id, 160)) if reader_id else None
        return None

    def _terms(
        self,
        query: str,
        *,
        allow_current_state_anchors: bool | None = None,
    ) -> list[str]:
        cleaned_query = strip_reply_chain_labels(query, max_chars=1000)
        if allow_current_state_anchors is None:
            expand_current_state = (
                self._looks_like_current_state_query(cleaned_query)
                and not bool(getattr(self, "_active_relevance_only", False))
                and not bool(getattr(self, "_active_has_target_filter", False))
            )
        else:
            expand_current_state = bool(allow_current_state_anchors)
        words = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}", cleaned_query)
        terms: list[str] = []
        for word in words:
            contextual_word = self._looks_like_contextual_recall_query(word)
            trimmed_word = self._trim_query_scaffold_phrase(word)
            term_word = trimmed_word if (contextual_word or trimmed_word != clean_text(word, 120)) else word
            if not term_word:
                continue
            term_word = term_word or word
            if re.fullmatch(r"[\u4e00-\u9fff]{4,}", term_word):
                terms.extend(term_word[i : i + 2] for i in range(0, len(term_word) - 1))
                if not contextual_word or len(term_word) <= 4:
                    terms.append(term_word)
                continue
            terms.append(term_word)
            if expand_current_state:
                terms.extend(self._current_state_anchor_terms(term_word, assume_current_state=True))
        normalized_terms = [
            term
            for term in dict.fromkeys(term.lower() for term in terms if len(term.strip()) >= 2)
            if not self._is_query_scaffold_term(term)
        ]
        normalized_terms.extend(
            term for term in self._preference_equivalent_terms(cleaned_query) if term not in normalized_terms
        )
        # Preserve explicitly space-delimited single-Han tokens in multi-token
        # queries (bounded to 4) so keyword lists keep single-char action/object
        # cues alongside multi-char terms.
        raw_parts = cleaned_query.split()
        if len(raw_parts) >= 2:
            single_han_added = 0
            for part in raw_parts:
                tok = re.sub(r"^[\W_]+|[\W_]+$", "", part, flags=re.UNICODE)
                if len(tok) != 1 or not (0x4E00 <= ord(tok[0]) <= 0x9FFF):
                    continue
                if tok in normalized_terms:
                    continue
                normalized_terms.append(tok)
                single_han_added += 1
                if single_han_added >= 4:
                    break
        if not normalized_terms:
            single_han = clean_text(cleaned_query, 8).strip()
            if len(single_han) == 1 and 0x4E00 <= ord(single_han[0]) <= 0x9FFF:
                normalized_terms.append(single_han)
        return normalized_terms[:24]

    @staticmethod
    def _preference_equivalent_terms(text: str) -> list[str]:
        compact = re.sub(r"\s+", "", clean_text(text, 1000)).lower()
        if not compact:
            return []
        families = (
            ("无糖", "不加糖", "不要加糖", "不放糖"),
            ("少糖", "低糖", "微糖"),
            ("无冰", "去冰", "不加冰", "不要冰"),
            ("不要香菜", "不吃香菜", "去香菜"),
        )
        expanded: list[str] = []
        for family in families:
            if any(term in compact for term in family):
                expanded.extend(term for term in family if term not in expanded)
        return expanded

    def _query_profile(self, query: str, terms: list[str]) -> dict[str, object]:
        compact = re.sub(r"\s+", "", query).lower()
        contextual_recall = self._looks_like_contextual_recall_query(compact)
        temporal_aggregate = self._looks_like_temporal_aggregate_query(compact)
        current_state = self._looks_like_current_state_query(compact)
        cjk_phrases = re.findall(r"[\u4e00-\u9fff]{4,}", compact)
        exact_phrases = [] if (contextual_recall or temporal_aggregate or current_state) else [phrase for phrase in cjk_phrases if len(phrase) >= 4]
        # Long concrete Chinese phrases should not match by relation/recency alone.
        # Require at least two overlapping fragments unless the whole phrase appears.
        multi_char_term_count = sum(1 for t in terms if len(t) >= 2)
        min_hits = 1
        if current_state:
            min_hits = 1
        elif temporal_aggregate:
            min_hits = min(2, max(1, multi_char_term_count or len(terms)))
        elif contextual_recall:
            # Contextual follow-ups often contain mostly scaffolding words
            # ("之前", "那个", "为什么"). One concrete overlap is enough to
            # keep a candidate alive; ranking and ACL/lifecycle checks still
            # decide whether it is actually returned.
            min_hits = 1
        elif exact_phrases:
            min_hits = min(3, max(2, len(exact_phrases[0]) // 3))
        elif multi_char_term_count >= 4:
            min_hits = 2
        # relax：把剩余分支的 min_hits 统一降到 1（默认关闭时行为与历史版本一致）。
        if self.relax_keyword_min_hits:
            min_hits = min(min_hits, 1)
        return {
            "query_text": compact,
            "exact_phrases": exact_phrases,
            "min_hits": min_hits,
            "contextual_recall": contextual_recall,
            "temporal_aggregate": temporal_aggregate,
            "open_loop_followup": self._looks_like_open_loop_followup(compact),
        }

    @staticmethod
    def _looks_like_current_state_query(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 1000)).lower()
        if not compact:
            return False
        if any(marker in compact for marker in ("记得", "记忆", "之前", "以前", "上次", "那次")):
            return False
        markers = (
            "吃饭",
            "吃了",
            "吃晚饭",
            "晚饭",
            "午饭",
            "早餐",
            "夜宵",
            "喝了",
            "在干嘛",
            "在做什么",
            "忙什么",
            "累不累",
            "困不困",
            "饿不饿",
            "心情",
            "状态",
            "穿什么",
            "穿了什么",
            "衣服颜色",
            "什么颜色",
            "什么色",
        )
        question_markers = ("吗", "呢", "了没", "了吗", "没有", "什么", "啥", "怎么样", "如何")
        return any(marker in compact for marker in markers) and any(marker in compact for marker in question_markers)

    @classmethod
    def _current_state_anchor_terms(cls, text: str, *, assume_current_state: bool = False) -> list[str]:
        compact = re.sub(r"\s+", "", clean_text(text, 1000)).lower()
        if not compact:
            return []
        if not assume_current_state and not cls._looks_like_current_state_query(compact):
            return []
        terms: list[str] = []
        for meal in ("早餐", "早饭", "午饭", "午餐", "晚饭", "晚餐", "夜宵"):
            if meal in compact:
                terms.append(meal)
        if not terms and any(marker in compact for marker in ("吃", "饭", "喝")):
            terms.extend(["吃饭", "吃过", "吃了", "用餐", "喝了"])
        if any(marker in compact for marker in ("干嘛", "做什么", "忙什么")):
            terms.extend(["做", "忙", "上课", "学习", "工作", "玩"])
        if any(marker in compact for marker in ("累", "困", "饿", "心情", "状态")):
            terms.extend(["累", "困", "饿", "心情", "状态", "感觉"])
        if any(marker in compact for marker in ("穿", "衣服", "穿搭", "裙", "外套", "裤", "颜色", "什么色")):
            terms.extend(["穿", "衣服", "穿搭", "今日穿搭", "每日穿搭", "衣服颜色", "颜色", "裙", "外套", "裤"])
        return list(dict.fromkeys(term for term in terms if len(term) >= 2))

    @staticmethod
    def _looks_like_temporal_aggregate_query(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 1000)).lower()
        if not compact:
            return False
        temporal_markers = (
            "最近一周",
            "近一周",
            "这一周",
            "这周",
            "本周",
            "最近几天",
            "这几天",
            "近几天",
            "最近7天",
            "最近七天",
            "过去一周",
            "过去7天",
            "过去七天",
        )
        return any(marker in compact for marker in temporal_markers) or bool(re.search(r"(最近|过去|近)\d{1,2}天", compact))

    @staticmethod
    def _looks_like_contextual_recall_query(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 1000)).lower()
        if not compact:
            return False
        direct_recall_patterns = (
            "为什么说你是",
            "为什么说我是",
            "为什么叫你",
            "为什么叫我",
            "才说你是",
            "才说我是",
            "才叫你",
            "才叫我",
        )
        if any(pattern in compact for pattern in direct_recall_patterns):
            return True
        if any(marker in compact for marker in ("当时", "之前", "以前", "上次", "那次")) and any(
            marker in compact for marker in ("说你是", "说我是", "叫你", "叫我", "一直提什么")
        ):
            return True
        recall_markers = (
            "记得",
            "还记得",
            "想起来",
            "想起",
            "想想",
            "再想想",
            "想一下",
            "想一想",
            "之前",
            "以前",
            "上次",
            "当时",
            "那次",
        )
        question_markers = (
            "为什么",
            "原因",
            "怎么",
            "哪",
            "啥",
            "什么",
            "说你",
            "说我",
            "叫你",
            "叫我",
            "吗",
            "呢",
        )
        return any(marker in compact for marker in recall_markers) and any(
            marker in compact for marker in question_markers
        )

    @staticmethod
    def _looks_like_open_loop_followup(text: str) -> bool:
        compact = re.sub(r"\s+", "", clean_text(text, 1000)).lower()
        if not compact:
            return False
        markers = (
            "继续",
            "接着",
            "还有呢",
            "还有吗",
            "还有的吧",
            "还有什么",
            "后来呢",
            "然后呢",
            "刚才那个",
            "上次那个",
            "没说完",
            "还没说完",
            "那件事",
            "这件事",
            "怎么样了",
            "后来怎么样",
            "有结果了吗",
            "结果出来了",
            "处理好了",
            "已经解决",
            "搞定了",
            "办好了",
            "还没弄",
            "拿到了吗",
        )
        return any(marker in compact for marker in markers) and len(compact) <= 32

    @staticmethod
    def _is_query_scaffold_term(term: str) -> bool:
        # R3：这里只放「通用中文疑问/时间脚手架」。历史上这张表混进过评测
        # 句子被切成两字后的碎片（得糖/端吗/骨吗/的胖/次颜，以及 想为/想一/
        # 直提/提什/时你/是当/是异/近一/周的/这几 这类跨词切口），它们不是
        # 任何正常问句里的功能词，只会让评测集里的碎片被当成停用词丢掉、又
        # 让真实用户问句里的同样字面被误杀。删掉后这些字面重新按正常词参与
        # 召回；通用疑问词与时间指示词保留。
        scaffold_terms = {
            "你再",
            "想想",
            "一下",
            "你想",
            "你还",
            "就是",
            "一直",
            "记得",
            "还记",
            "什么",
            "说你",
            "说我",
            "叫你",
            "叫我",
            "你是",
            "我是",
            "的吗",
            "原因",
            "之前",
            "以前",
            "上次",
            "当时",
            "那次",
            "想起",
            "起来",
            "最近",
            "一周",
            "过去",
            "几天",
            "本周",
            "这周",
        }
        return clean_text(term, 80).lower() in scaffold_terms

    # R1：英文/数字词要求词边界，避免 cat 命中 concatenate 这类子串误判。
    _ASCII_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_+.#-]*")

    @classmethod
    def _term_frequency(cls, haystack: str, term: str) -> int:
        """词频统计（R1：带词边界，替代裸 str.count）。

        纯 ASCII 词（英文/数字）按词边界匹配，中文等无空格语言仍按非重叠
        子串计数（中文分词成本高，子串是行业常规），但统一走同一口径，避免
        同一个 term 在 df 统计与 BM25 打分里用两种数法。
        """

        if not haystack or not term or term not in haystack:
            return 0
        if cls._ASCII_WORD_RE.fullmatch(term):
            return len(_ascii_word_pattern(term).findall(haystack))
        count = 0
        start = 0
        term_len = len(term)
        while True:
            index = haystack.find(term, start)
            if index < 0:
                return count
            count += 1
            start = index + term_len

    def _term_document_stats(
        self,
        memories: list[MemoryRecord],
        terms: list[str],
        *,
        _precomputed_haystacks: dict[int, str] | None = None,
    ) -> tuple[dict[str, float], float]:
        """返回 (IDF 表, 平均文档长度)，供 BM25 做长度归一化（R1）。

        平均长度用去掉空白后的字符数近似（中文按字、英文按字母），这正是
        BM25 的 b 参数需要的那一维：长文档不该因为什么词都有而占便宜。
        """

        if not terms:
            return {}, 0.0
        document_count = max(1, len(memories))
        dfs = dict.fromkeys(terms, 0)
        total_length = 0
        for memory in memories:
            haystack = (
                _precomputed_haystacks.get(id(memory))
                if _precomputed_haystacks is not None
                else None
            )
            if haystack is None:
                haystack = self._haystack(memory)
            total_length += len("".join(haystack.split()))
            for term in terms:
                if self._term_frequency(haystack, term) > 0:
                    dfs[term] += 1
        idf = {
            term: math.log(1 + (document_count - df + 0.5) / (df + 0.5))
            for term, df in dfs.items()
            if df > 0
        }
        return idf, (total_length / document_count if document_count else 0.0)

    def _cached_haystack(self, cache_key: tuple[str, str]) -> str | None:
        shared = self._shared_haystack_cache
        if shared is not None:
            return shared.get(cache_key)
        with self._haystack_cache_lock:
            return self._haystack_cache.get(cache_key)

    def _cache_haystack(self, cache_key: tuple[str, str], haystack: str) -> None:
        shared = self._shared_haystack_cache
        if shared is not None:
            shared.put(cache_key, haystack)
            return
        with self._haystack_cache_lock:
            if len(self._haystack_cache) >= 16384:
                self._haystack_cache.clear()
            self._haystack_cache[cache_key] = haystack

    def _haystack(self, memory: MemoryRecord) -> str:
        from .topic_segmentation import extract_association_search_parts

        cache_key = (memory.id, memory.updated_at)
        cached = self._cached_haystack(cache_key)
        if cached is not None:
            return cached
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        persona_summary = clean_text(metadata.get("persona_summary", ""), 1000)
        distinct_persona = persona_summary if persona_summary and persona_summary != clean_text(memory.content, 1000) else ""
        assoc_parts = extract_association_search_parts(metadata.get("associations"), max_items=8)
        metadata_text_parts = [
            metadata.get("canonical_summary", ""),
            distinct_persona,
            metadata.get("profile_dimension", ""),
            metadata.get("profile_value", ""),
            metadata.get("normalized_value", ""),
            " ".join(str(item) for item in metadata.get("key_facts", []) if item)
            if isinstance(metadata.get("key_facts"), list)
            else "",
            " ".join(str(item) for item in metadata.get("topics", []) if item)
            if isinstance(metadata.get("topics"), list)
            else "",
            " ".join(str(item) for item in metadata.get("participants", []) if item)
            if isinstance(metadata.get("participants"), list)
            else "",
            " ".join(assoc_parts) if assoc_parts else "",
        ]
        haystack = " ".join(
            [
                memory.content,
                memory.evidence,
                " ".join(memory.tags),
                " ".join(clean_text(part, 1000) for part in metadata_text_parts if clean_text(part, 1000)),
                memory.subject.name,
                memory.subject.id,
                memory.object.name,
                memory.object.id,
                memory.group_id,
            ]
        ).lower()
        self._cache_haystack(cache_key, haystack)
        return haystack

    @staticmethod
    def _route_families(sources: set[str]) -> frozenset[str]:
        families: set[str] = set()
        if sources & {"fts", "keyword"}:
            families.add("lexical")
        if "vector" in sources:
            families.add("vector")
        if "time_window" in sources:
            families.add("time")
        return frozenset(families)

    @staticmethod
    def _route_agreement_bonus(route_families: frozenset[str]) -> float:
        # Agreement between independent recall channels (lexical + vector,
        # optionally time) is stronger evidence than any single channel.
        if len(route_families) < 2:
            return 0.0
        return min(0.12, 0.08 * (len(route_families) - 1))

    def _source_surface_weight(self, memory: MemoryRecord) -> tuple[float, str]:
        """Return (score_multiplier, surface) for this record's source surface.

        The multiplier is 1.0 -- and the surface is "" -- whenever weighting is
        off, so the caller stays byte-identical to the pre-weighting behaviour.
        Rows without a usable surface, ``mixed`` rows and undeclared-but-valid
        names are never discounted: the first two carry no single origin, and an
        undeclared surface never opted into the priority rule. The latter is
        reported once as a warning instead of being silently demoted.
        """
        if (
            not self.source_surface_weights
            and (self.source_surface_priority == "equal" or self.source_surface_weight >= 1.0)
        ):
            return 1.0, ""
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        surface = row_source_surface({"metadata": metadata})
        if not surface or surface in {SURFACE_MIXED, SURFACE_UNKNOWN}:
            return 1.0, ""
        if self.source_surface_names and surface not in self.source_surface_names:
            self._warn_undeclared_surface(surface)
            return 1.0, ""
        weight = resolve_surface_weight(
            surface,
            priority=self.source_surface_priority,
            weight=self.source_surface_weight,
            weights=self.source_surface_weights,
            registered=self.source_surface_names or None,
        )
        return weight, surface

    def _warn_undeclared_surface(self, surface: str) -> None:
        """Report an undeclared surface once per process (never per candidate)."""
        if surface in _SOURCE_SURFACE_WARNED:
            return
        _SOURCE_SURFACE_WARNED.add(surface)
        logger.warning(
            "[MemoryCompanion] 来源面 %s 未在 source_surfaces 中声明：按 1.0 计权（不降权）。"
            "已声明：%s",
            surface,
            ",".join(sorted(self.source_surface_names)) or "-",
        )

    def _score(
        self,
        memory: MemoryRecord,
        terms: list[str],
        ctx: SessionContext,
        profile: dict[str, object],
        term_stats: dict[str, float],
        *,
        vector_score: float = 0.0,
        reciprocal_rank_score: float = 0.0,
        route_families: frozenset[str] = frozenset(),
        person_strength: float = 0.0,
        average_doc_len: float = 0.0,
        lifecycle: LifecycleScore | None = None,
        graph_terms: frozenset[str] = frozenset(),
        out_breakdown: dict[str, Any] | None = None,
        effective_importance: float | None = None,
        speaker_linked_ids: frozenset[str] = frozenset(),
        target_filter_active: bool = False,
        _precomputed_haystack: str | None = None,
    ) -> tuple[float, str]:
        haystack = _precomputed_haystack if _precomputed_haystack is not None else self._haystack(memory)
        compact_haystack = "".join(haystack.split())
        # Keep pure user-query terms strictly separated from 1-hop graph expansion terms
        # so graph-only hits never double-count into BM25 or claim fake cross-channel agreement.
        normalized_graph_terms = frozenset(
            clean_text(g, 80).lower() for g in (graph_terms or ()) if clean_text(g, 80)
        )
        base_terms = [
            term
            for term in (terms or ())
            if clean_text(term, 80) and clean_text(term, 80).lower() not in normalized_graph_terms
        ]
        term_freqs = [
            self._term_frequency(haystack, term) if term else 0
            for term in base_terms
        ]
        term_hits = sum(1 for freq in term_freqs if freq > 0)
        graph_hits = 0
        if normalized_graph_terms:
            for g_term in normalized_graph_terms:
                if g_term and self._term_frequency(haystack, g_term) > 0:
                    graph_hits += 1
        exact_phrases = [str(item) for item in profile.get("exact_phrases", []) if str(item)]
        exact_hit = any(phrase in compact_haystack for phrase in exact_phrases)
        profile_hit = self._profile_query_matches_memory(
            str(profile.get("query_text") or " ".join(base_terms or terms)),
            memory,
        )
        min_hits = int(profile.get("min_hits", 1) or 1)
        vector_relevant = vector_score >= self.embedding_score_threshold if self.embedding_enabled else False
        total_evidence_hits = term_hits + graph_hits
        time_window_active = bool(profile.get("time_window_active"))
        time_window_relax_keyword_gate = bool(profile.get("time_window_relax_keyword_gate"))
        in_time_window = "time" in route_families
        if (
            not terms
            and not normalized_graph_terms
            and not vector_relevant
            and not (route_families & self._QUERY_AWARE_ROUTE_FAMILIES)
        ):
            # R2：没有查询词、也没有语义/多路召回证据时，不再用 importance 硬排
            # 兜底。返回 0 分，让 _rank_candidates_sync 的 score <= 0 分支把它
            # 归入 blocked，上层自然走「没有检索到相关记忆」的提示分支。
            return 0.0, "no_query_terms"
        if (
            (base_terms or normalized_graph_terms)
            and not exact_hit
            and not profile_hit
            and total_evidence_hits < min_hits
            and not vector_relevant
            and not (time_window_relax_keyword_gate and in_time_window)
        ):
            return 0.0, f"keyword_hit_too_weak hits={total_evidence_hits}/{min_hits}"
        graph_guard_reason = self._livingmemory_graph_relevance_guard(
            memory, total_evidence_hits, exact_hit, min_hits
        )
        if graph_guard_reason and vector_score < min(0.98, self.embedding_score_threshold + 0.12):
            return 0.0, graph_guard_reason
        bm25 = 0.0
        has_base_lexical_evidence = term_hits > 0 or exact_hit or profile_hit
        if base_terms and has_base_lexical_evidence:
            # R1：真 BM25 —— 词频饱和(k1) + 文档长度归一化(b)，仅计纯查询词，
            # 严禁把 1-hop 图谱扩展词混进 BM25 双计。
            document_length = float(len(compact_haystack) or 1)
            average_length = float(average_doc_len or 0.0) or document_length
            length_norm = 1.0 - self.bm25_b + self.bm25_b * (
                document_length / max(1.0, average_length)
            )
            for term, freq_int in zip(base_terms, term_freqs):
                if freq_int <= 0:
                    continue
                freq = float(freq_int)
                idf = term_stats.get(term, 0.0)
                bm25 += idf * ((freq * (self.bm25_k1 + 1.0)) / (freq + self.bm25_k1 * length_norm))
            lexical = (0.42 if exact_hit or profile_hit else 0.24) + min(
                0.72, bm25 * 0.18
            )
        else:
            lexical = 0.0

        # R6：scope 同源加分整体缩放（默认 0.2 → 最强项 +0.05）。历史值是
        # +0.25/+0.15/+0.15/+0.08 的硬偏置，同窗口的无关记忆会压过跨窗口
        # 的强相关记忆；缩放后 scope 只做轻微平手裁决。scope_bonus_scale=1.0
        # 可恢复历史行为。
        scope_scale = self.scope_bonus_scale
        scope_bonus = 0.0
        if memory.session_id and memory.session_id == ctx.session_id:
            scope_bonus += 0.25 * scope_scale
        speaker_involved = bool(
            ctx.user_id
            and self._memory_involves_user(
                memory,
                ctx.user_id,
                linked_memory_ids=speaker_linked_ids,
            )
        )
        if ctx.user_id and (
            ctx.user_id in {memory.subject.id, memory.object.id}
            or speaker_involved
        ):
            scope_bonus += 0.15 * scope_scale
        if ctx.group_id and ctx.group_id == memory.group_id:
            scope_bonus += 0.15 * scope_scale
        if memory.visibility == "bot_self":
            scope_bonus += 0.08 * scope_scale
        speaker_affinity_bonus = 0.0
        if (
            clean_text(getattr(ctx, "scope", ""), 20).lower() == "group"
            and ctx.user_id
            and not target_filter_active
            and speaker_involved
        ):
            speaker_affinity_bonus = 0.18

        age_bonus = (
            0.0
            if bool(getattr(self, "_active_relevance_only", False))
            else self._recency_bonus(memory.occurred_at or memory.created_at)
        )
        persona_bonus = self._persona_relevance_bonus(memory, profile)
        dynamics_bonus = self._persona_dynamics_bonus(memory, profile)
        effective_route_families = route_families
        if not has_base_lexical_evidence and "lexical" in effective_route_families:
            effective_route_families = frozenset(
                fam for fam in effective_route_families if fam != "lexical"
            )
        route_bonus = self._route_agreement_bonus(effective_route_families)
        vector_bonus = 0.0
        if vector_relevant:
            if self.embedding_score_threshold < 1.0:
                normalized_vector = (vector_score - self.embedding_score_threshold) / (1.0 - self.embedding_score_threshold)
            else:
                normalized_vector = vector_score
            vector_bonus = self.embedding_weight * max(0.0, min(1.0, normalized_vector))
        graph_bonus = min(0.28, graph_hits * 0.11) if graph_hits > 0 else 0.0
        matched_channels: set[str] = set()
        if has_base_lexical_evidence:
            matched_channels.add("bm25")
        if vector_relevant:
            matched_channels.add("vector")
        if graph_hits > 0:
            matched_channels.add("graph")
        if "time" in effective_route_families:
            matched_channels.add("time")
        agreement_bonus = max(route_bonus, compute_channel_agreement_bonus(matched_channels))
        raw_intent = profile.get("intent_profile")
        if isinstance(raw_intent, QueryIntentProfile):
            intent_profile = raw_intent
        else:
            intent_profile = detect_query_intent(
                str(profile.get("query_text") or ""),
                temporal_aggregate=bool(profile.get("temporal_aggregate")),
                contextual_recall=bool(profile.get("contextual_recall")),
            )
        weights = intent_profile.weights
        weighted_lexical = lexical * weights.bm25
        weighted_vector = vector_bonus * weights.vector
        weighted_graph = graph_bonus * weights.graph
        weighted_age = age_bonus * weights.time
        intent_boost = (
            (weighted_lexical - lexical)
            + (weighted_vector - vector_bonus)
            + (weighted_graph - graph_bonus)
            + (weighted_age - age_bonus)
        )
        rrf_bonus = min(0.55, max(0.0, float(reciprocal_rank_score)) * 12.0)
        # 人的分量进打分（H1）：同一个人的事，她记得更牢的人更容易被想起。
        # 权重压到 0.32，避免「重要的人」把所有无关旧事都顶上来。
        try:
            strength_ratio = max(0.0, min(1.0, float(person_strength or 0.0) / 100.0))
        except (TypeError, ValueError):
            strength_ratio = 0.0
        person_bonus = 0.32 * strength_ratio
        # Importance should not let unrelated high-priority rows crowd out
        # query-supported memories.  Strong lexical/profile evidence keeps
        # the historical weight; weak single-channel candidates are damped.
        strong_query_evidence = exact_hit or profile_hit or (vector_relevant and term_hits >= min_hits)
        time_window_fit_bonus = 0.0
        if time_window_active and in_time_window:
            widened_stage = str(profile.get("time_window_widened_stage") or "").strip().lower()
            if widened_stage == "same_day":
                time_window_fit_bonus = 0.15
            elif widened_stage == "buffer":
                time_window_fit_bonus = 0.25
            else:
                time_window_fit_bonus = 0.45
        if effective_importance is not None:
            scored_importance = effective_importance
            if strong_query_evidence:
                importance_weight = 0.30
            elif time_window_active and in_time_window:
                importance_weight = 0.25
            else:
                importance_weight = 0.22
        else:
            scored_importance = memory.importance
            if strong_query_evidence:
                importance_weight = 0.55
            elif time_window_active and in_time_window:
                importance_weight = 0.35
            else:
                importance_weight = 0.28
        base_prior = (
            scope_bonus
            + speaker_affinity_bonus
            + scored_importance * importance_weight
            + memory.confidence * 0.25
            + persona_bonus
            + dynamics_bonus
            + rrf_bonus
            + person_bonus
            + time_window_fit_bonus
        )
        pre_score = (
            weighted_lexical
            + weighted_vector
            + weighted_graph
            + weighted_age
            + agreement_bonus
            + base_prior
        )
        # R2：删掉 "if not terms: importance * 0.8" 的兜底分支。无词查询只剩
        # 向量/多路召回证据才可能走到这里，importance 只按弱证据权重 0.28 计。
        lifecycle = (
            lifecycle
            if lifecycle is not None
            else evaluate_memory_lifecycle(
                memory,
                ctx,
                admin_read_all=bool(getattr(self.policy, "admin_read_all", False)),
            )
        )
        score = apply_lifecycle_score(pre_score, lifecycle)
        source_weight, source_surface = self._source_surface_weight(memory)
        if source_weight < 1.0:
            score = score * source_weight
            source_reason = f";source={source_surface};w={source_weight:.2f}"
        else:
            source_reason = ""
        # relax：proactive_message（主动消息原文）类记忆评分降权（默认 1.0 不降权，行为与历史版本一致）。
        if self.proactive_message_score_penalty < 1.0 and clean_text(memory.memory_type, 120).lower() == "proactive_message":
            score = score * self.proactive_message_score_penalty
        if out_breakdown is not None:
            net_scale = (score / pre_score) if pre_score > 0.0 else 0.0
            out_breakdown.clear()
            out_breakdown.update(
                build_score_breakdown(
                    bm25=weighted_lexical * net_scale,
                    vector=weighted_vector * net_scale,
                    graph=weighted_graph * net_scale,
                    rerank=0.0,
                    time_decay=weighted_age * net_scale,
                    agreement_bonus=agreement_bonus * net_scale,
                    intent_boost=intent_boost * net_scale,
                    base_prior=base_prior * net_scale,
                    final_score=score,
                    channels=matched_channels,
                    intent=intent_profile.kind,
                    decay_factor=lifecycle.decay_factor,
                )
            )
        return score, (
            f"hits={term_hits};exact={int(exact_hit)};profile={int(profile_hit)};bm25={bm25:.2f};"
            f"vector={vector_score:.3f};graph={graph_bonus:.2f};importance={memory.importance:.2f};"
            f"rrf={reciprocal_rank_score:.4f};persona={persona_bonus:.2f};"
            f"dynamics={dynamics_bonus:.2f};recency={age_bonus:.2f};"
            f"decay={lifecycle.decay_factor:.3f};salience={lifecycle.salience:.2f};"
            f"reinforcement={lifecycle.reinforcement:.2f};{lifecycle.reason}"
            f"routes={'+'.join(sorted(route_families)) or '-'};route_bonus={agreement_bonus:.2f};"
            f"tw_fit={time_window_fit_bonus:.2f};intent={intent_profile.kind};person={person_bonus:.2f};"
            f"speaker_aff={speaker_affinity_bonus:.2f}"
            f"{source_reason}"
        )

    @staticmethod
    def _persona_relevance_bonus(memory: MemoryRecord, profile: dict[str, object]) -> float:
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}

        def weight(key: str) -> float:
            try:
                return max(0.0, min(1.0, float(metadata.get(key) or 0.0)))
            except Exception:
                return 0.0

        persona = weight("persona_importance")
        if persona <= 0:
            return 0.0
        bonus = min(0.10, persona * 0.08)
        contextual = bool(profile.get("contextual_recall"))
        temporal = bool(profile.get("temporal_aggregate"))
        if contextual:
            bonus += min(
                0.10,
                max(weight("open_loop_weight"), weight("promise_weight"), weight("emotional_debt_weight")) * 0.10,
            )
            bonus += min(0.06, weight("relationship_weight") * 0.06)
        if temporal:
            bonus += min(0.06, max(weight("emotional_weight"), weight("self_continuity_weight")) * 0.06)
        return min(0.22, bonus)

    @staticmethod
    def _persona_dynamics_bonus(memory: MemoryRecord, profile: dict[str, object]) -> float:
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}

        def weight(key: str) -> float:
            try:
                return max(0.0, min(1.0, float(metadata.get(key) or 0.0)))
            except Exception:
                return 0.0

        freshness = weight("freshness_weight")
        scar = weight("scar_weight")
        open_loop = weight("open_loop_weight")
        promise = weight("promise_weight")
        emotional_debt = weight("emotional_debt_weight")
        creative = weight("creative_weight")
        relationship = weight("relationship_weight")
        emotional = weight("emotional_weight")
        decay_mode = clean_text(metadata.get("decay_mode"), 60)
        phase = clean_text(metadata.get("relationship_phase"), 60)

        bonus = min(0.055, freshness * 0.055)
        durable = max(scar, promise, open_loop, emotional_debt, creative)
        if decay_mode in {"no_decay", "scar_slow_decay", "creative_milestone"}:
            bonus += min(0.075, durable * 0.075)
        elif decay_mode == "slow_decay":
            bonus += min(0.045, max(relationship, emotional) * 0.045)
        if phase in {"conflict", "repair", "comfort"}:
            bonus += min(0.045, max(scar, emotional, relationship) * 0.045)

        contextual = bool(profile.get("contextual_recall"))
        temporal = bool(profile.get("temporal_aggregate"))
        open_loop_followup = bool(profile.get("open_loop_followup"))
        if contextual:
            bonus += min(0.055, max(open_loop, promise, emotional_debt, scar) * 0.055)
        if open_loop_followup:
            bonus += min(0.11, max(open_loop, promise, emotional_debt, scar) * 0.11)
        if temporal:
            bonus += min(0.040, max(freshness, emotional) * 0.040)
        mood = profile.get("emotion_mood") if isinstance(profile, dict) else None
        if not isinstance(mood, dict):
            return min(0.18, bonus)
        # H10：情绪在排序里只做“同等相关度下的微调”——正/负情绪和欠了话没说完
        # 的债务会把对应记忆轻微抬起，倍率夹在 [0.7, 1.6]，最终仍受 0.24 上限约束。
        try:
            multiplier = max(0.7, min(1.6, float(mood.get("emotional_weight_multiplier") or 1.0)))
        except (TypeError, ValueError):
            multiplier = 1.0
        bonus *= multiplier
        if open_loop_followup:
            try:
                boost = max(0.0, min(0.35, float(mood.get("debt_followup_boost") or 0.0)))
            except (TypeError, ValueError):
                boost = 0.0
            bonus += boost * 0.30
        return min(0.24, bonus)

    def _livingmemory_graph_relevance_guard(
        self,
        memory: MemoryRecord,
        term_hits: int,
        exact_hit: bool,
        min_hits: int,
    ) -> str:
        if not self._is_livingmemory_graph_memory(memory) or exact_hit:
            return ""
        required_hits = max(3, min_hits + 1)
        age_days = self._age_days(memory.occurred_at or memory.created_at)
        if age_days is not None and age_days >= 30:
            required_hits = max(required_hits, 4)
        if term_hits < required_hits:
            return f"livingmemory_graph_hit_too_weak hits={term_hits}/{required_hits};age_days={age_days:.1f}" if age_days is not None else f"livingmemory_graph_hit_too_weak hits={term_hits}/{required_hits}"
        return ""

    def _is_livingmemory_graph_memory(self, memory: MemoryRecord) -> bool:
        return (
            clean_text(memory.source_plugin, 80).lower() == "livingmemory"
            and clean_text(memory.memory_type, 120).lower().startswith("livingmemory_graph:")
        )

    def _recency_bonus(self, iso_text: str) -> float:
        days = self._age_days(iso_text)
        if days is None:
            return 0.0
        return 0.2 * math.exp(-days / 14.0)

    def _age_days(self, iso_text: str) -> float | None:
        if not iso_text:
            return None
        try:
            dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400)
