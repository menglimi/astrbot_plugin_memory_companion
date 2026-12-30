from __future__ import annotations

import asyncio
import contextvars
import inspect
import math
from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
import time
from typing import Any


MIN_MEMORY_HOOK_BUDGET_SECONDS = 0.1
MAX_MEMORY_HOOK_BUDGET_SECONDS = 8.0
# Single source of truth for per-tier latency budgets (shared with
# performance_tuning.py and _conf_schema.json so unmanaged fallback and
# performance tiers never drift).
TIER_MEMORY_HOOK_BUDGET_SECONDS: dict[str, float] = {
    "eco": 2.0,
    "balanced": 3.0,
    "turbo": 5.0,
    "compat": 5.0,
}
DEFAULT_MEMORY_HOOK_BUDGET_SECONDS = TIER_MEMORY_HOOK_BUDGET_SECONDS["balanced"]
MIN_RECALL_LATENCY_BUDGET_MS = 500
MAX_RECALL_LATENCY_BUDGET_MS = 8000
TIER_RECALL_LATENCY_BUDGET_MS: dict[str, int] = {
    "eco": 1200,
    "balanced": 1800,
    "turbo": 2200,
    "compat": 3000,
}
DEFAULT_RECALL_LATENCY_BUDGET_MS = TIER_RECALL_LATENCY_BUDGET_MS["balanced"]
MAX_MODEL_CALL_TIMEOUT_MS = 2000


class _ActiveTimeBudget:
    def __init__(
        self,
        timeout_seconds: float,
        *,
        model_call_budget_fraction: float | None = None,
        max_model_call_wait_seconds: float | None = None,
    ):
        self._loop = asyncio.get_running_loop()
        parsed_timeout = float(timeout_seconds)
        self._timeout = 0.0 if math.isnan(parsed_timeout) else max(0.0, parsed_timeout)
        self._started_at = self._loop.time()
        self._excluded_seconds = 0.0
        self._paused_at: float | None = None
        self._pause_depth = 0
        self._closed = False
        self._changed = asyncio.Event()
        if model_call_budget_fraction is None:
            self._model_call_budget_fraction: float | None = None
        else:
            parsed_fraction = float(model_call_budget_fraction)
            if math.isfinite(parsed_fraction):
                self._model_call_budget_fraction = min(1.0, max(0.0, parsed_fraction))
            else:
                self._model_call_budget_fraction = None
        if max_model_call_wait_seconds is None:
            self._max_model_call_wait_seconds: float | None = None
        else:
            parsed_max_wait = float(max_model_call_wait_seconds)
            if math.isfinite(parsed_max_wait):
                self._max_model_call_wait_seconds = max(0.0, parsed_max_wait)
            else:
                self._max_model_call_wait_seconds = None

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._changed.set()

    @property
    def remaining(self) -> float:
        active_now = self._paused_at if self._paused_at is not None else self._loop.time()
        elapsed = active_now - self._started_at - self._excluded_seconds
        return max(0.0, self._timeout - elapsed)

    @property
    def excluded_elapsed(self) -> float:
        paused = (
            max(0.0, self._loop.time() - self._paused_at)
            if self._paused_at is not None
            else 0.0
        )
        return max(0.0, self._excluded_seconds + paused)

    @property
    def model_call_budget_fraction(self) -> float | None:
        return self._model_call_budget_fraction

    @property
    def max_model_call_wait_seconds(self) -> float | None:
        return self._max_model_call_wait_seconds

    @property
    def model_call_wait_remaining(self) -> float | None:
        if self._max_model_call_wait_seconds is None:
            return None
        return max(0.0, self._max_model_call_wait_seconds - self.excluded_elapsed)

    def pause(self) -> None:
        self._pause_depth += 1
        if self._pause_depth == 1:
            self._paused_at = self._loop.time()
            self._changed.set()

    def resume(self) -> None:
        if self._pause_depth <= 0:
            return
        self._pause_depth -= 1
        if self._pause_depth == 0:
            now = self._loop.time()
            if self._paused_at is not None:
                self._excluded_seconds += max(0.0, now - self._paused_at)
            self._paused_at = None
            self._changed.set()

    async def wait_until_spent(self) -> None:
        while not self._closed and self.remaining > 0:
            self._changed.clear()
            if self._pause_depth:
                await self._changed.wait()
                continue
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=self.remaining)
            except asyncio.TimeoutError:
                return


_ACTIVE_MEMORY_HOOK_BUDGET: contextvars.ContextVar[_ActiveTimeBudget | None] = (
    contextvars.ContextVar("memory_hook_active_time_budget", default=None)
)


def _consume_task_result(task: asyncio.Future[Any]) -> None:
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


def _discard_awaitable(awaitable: Any) -> None:
    if not inspect.isawaitable(awaitable):
        raise TypeError("An asyncio.Future, a coroutine or an awaitable is required")
    if isinstance(awaitable, asyncio.Future):
        if not awaitable.done():
            awaitable.cancel()
        awaitable.add_done_callback(_consume_task_result)
        return
    close = getattr(awaitable, "close", None)
    if callable(close):
        close()


MAX_HOOK_MODEL_CALL_WAIT_SECONDS = 12.0


def effective_model_call_timeout_seconds(
    timeout_seconds: float,
    *,
    honor_explicit_child_timeout: bool = False,
) -> float:
    """Bound a remote model call timeout against the active memory-hook budget.

    Outside an active ``on_llm_request`` hook (or when neither
    ``max_model_call_wait_seconds`` nor ``model_call_budget_fraction`` is set),
    returns ``max(0.0, float(timeout_seconds))`` unchanged.

    When ``honor_explicit_child_timeout=True`` (explicit child timeout priority:
    outer ceilings take ``max(parent, child)`` and never silently clamp explicit
    child timeouts), the configured child timeout is returned intact without being
    clipped by the outer ``MAX_HOOK_MODEL_CALL_WAIT_SECONDS`` cap.
    """
    parsed = float(timeout_seconds)
    configured = 0.0 if math.isnan(parsed) else max(0.0, parsed)
    if honor_explicit_child_timeout:
        return configured
    budget = _ACTIVE_MEMORY_HOOK_BUDGET.get()
    if budget is None or budget.closed:
        return configured
    max_wait_remaining = budget.model_call_wait_remaining
    fraction = budget.model_call_budget_fraction
    if max_wait_remaining is None and fraction is None:
        return configured
    active_remaining = budget.remaining
    if active_remaining <= 0.0:
        return 0.0
    effective = configured
    if max_wait_remaining is not None:
        effective = min(effective, max_wait_remaining)
    if fraction is not None:
        effective = min(effective, active_remaining * fraction)
    return max(0.0, effective)


async def await_with_timeout(awaitable: Any, timeout_seconds: float) -> Any:
    """Return at the deadline without waiting for provider cancellation cleanup."""
    effective_timeout = effective_model_call_timeout_seconds(timeout_seconds)
    if effective_timeout <= 0.0:
        _discard_awaitable(awaitable)
        raise asyncio.TimeoutError
    task = asyncio.ensure_future(awaitable)
    try:
        done, _pending = await asyncio.wait(
            {task}, timeout=effective_timeout
        )
    except asyncio.CancelledError:
        task.cancel()
        task.add_done_callback(_consume_task_result)
        raise
    if task not in done:
        task.cancel()
        task.add_done_callback(_consume_task_result)
        raise asyncio.TimeoutError
    return task.result()


@contextmanager
def detach_memory_hook_budget() -> Any:
    """Temporarily clear the active hook budget when spawning detached work."""
    token = _ACTIVE_MEMORY_HOOK_BUDGET.set(None)
    try:
        yield
    finally:
        _ACTIVE_MEMORY_HOOK_BUDGET.reset(token)


@asynccontextmanager
async def exclude_model_call_wait() -> Any:
    """Exclude an awaited provider call from the active memory-hook budget."""
    budget = _ACTIVE_MEMORY_HOOK_BUDGET.get()
    if budget is None or budget.closed:
        yield
        return
    budget.pause()
    try:
        yield
    finally:
        budget.resume()


async def await_with_memory_hook_budget(
    awaitable: Any,
    timeout_seconds: float,
    *,
    model_call_budget_fraction: float | None = None,
    max_model_call_wait_seconds: float | None = None,
) -> Any:
    """Bound plugin work while allowing explicitly marked model calls to wait."""
    budget = _ActiveTimeBudget(
        timeout_seconds,
        model_call_budget_fraction=model_call_budget_fraction,
        max_model_call_wait_seconds=max_model_call_wait_seconds,
    )
    if budget._timeout <= 0.0:
        budget.close()
        _discard_awaitable(awaitable)
        raise asyncio.TimeoutError
    token = _ACTIVE_MEMORY_HOOK_BUDGET.set(budget)
    task: asyncio.Future[Any] | None = None
    deadline_task: asyncio.Task[Any] | None = None
    try:
        task = asyncio.ensure_future(awaitable)
        deadline_task = asyncio.create_task(budget.wait_until_spent())
        done, _pending = await asyncio.wait(
            {task, deadline_task}, return_when=asyncio.FIRST_COMPLETED
        )
    except BaseException:
        if task is not None:
            if not task.done():
                task.cancel()
            task.add_done_callback(_consume_task_result)
        raise
    finally:
        budget.close()
        _ACTIVE_MEMORY_HOOK_BUDGET.reset(token)
        if deadline_task is not None:
            if not deadline_task.done():
                deadline_task.cancel()
            deadline_task.add_done_callback(_consume_task_result)

    if task in done:
        return task.result()
    task.cancel()
    task.add_done_callback(_consume_task_result)
    raise asyncio.TimeoutError


def bounded_memory_hook_budget_seconds(value: Any) -> float:
    """Clamp a configured hook budget into the supported range.

    Booleans and values that are missing, non-finite or not positive fall back
    to the default, while positive values are clamped to ``[0.1, 8.0]``. The
    upper cap stops a local failure from holding a reply indefinitely while
    giving slow-disk or ``compat`` deployments enough headroom; the unmanaged
    fallback default matches the ``balanced`` performance tier.
    """
    if isinstance(value, bool):
        return DEFAULT_MEMORY_HOOK_BUDGET_SECONDS
    try:
        configured = float(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_MEMORY_HOOK_BUDGET_SECONDS
    if not math.isfinite(configured) or configured <= 0:
        return DEFAULT_MEMORY_HOOK_BUDGET_SECONDS
    return max(
        MIN_MEMORY_HOOK_BUDGET_SECONDS,
        min(configured, MAX_MEMORY_HOOK_BUDGET_SECONDS),
    )


DEFAULT_MODEL_CALL_TIMEOUT_MS = MAX_MODEL_CALL_TIMEOUT_MS
MAX_CONFIGURED_MODEL_CALL_TIMEOUT_MS = 10000


def bounded_model_call_timeout_ms(
    value: Any,
    *,
    max_timeout_ms: int | None = None,
) -> int:
    """Clamp a configured remote model-call timeout into ``[1, cap]``.

    Booleans and values that are missing, invalid, or not positive fall back to
    ``DEFAULT_MODEL_CALL_TIMEOUT_MS`` (2000 ms). Explicit positive values are
    honored up to ``MAX_CONFIGURED_MODEL_CALL_TIMEOUT_MS`` (10000 ms) so
    multi-document rerank or embedding batches are not silently clamped down to
    2000 ms while still preventing unbounded remote waits.
    """
    cap = MAX_CONFIGURED_MODEL_CALL_TIMEOUT_MS
    if max_timeout_ms is not None and not isinstance(max_timeout_ms, bool):
        try:
            custom_cap = int(max_timeout_ms)
        except (TypeError, ValueError, OverflowError):
            custom_cap = cap
        if custom_cap > 0:
            cap = min(custom_cap, MAX_CONFIGURED_MODEL_CALL_TIMEOUT_MS)
    default_timeout = min(DEFAULT_MODEL_CALL_TIMEOUT_MS, cap)
    if isinstance(value, bool):
        return default_timeout
    try:
        configured = int(value)
    except (TypeError, ValueError, OverflowError):
        return default_timeout
    if configured <= 0:
        return default_timeout
    return min(configured, cap)


LINKAGE_LEGACY_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS = 3.0
TIER_LINKAGE_QUERY_SEARCH_TIMEOUT_SECONDS: dict[str, float] = {
    "eco": 3.5,
    "balanced": 4.5,
    "turbo": 6.0,
    "compat": 6.0,
}
LINKAGE_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS = TIER_LINKAGE_QUERY_SEARCH_TIMEOUT_SECONDS["balanced"]
LINKAGE_PROVIDER_MIN_TIMEOUT_SECONDS = 5.0
LINKAGE_PROVIDER_TIMEOUT_HEADROOM_SECONDS = 1.5
LINKAGE_PROVIDER_MAX_TIMEOUT_SECONDS = 10.0
LINKAGE_RERANK_SUB_TIMEOUT_SECONDS = 1.5
LINKAGE_POST_RERANK_RESERVE_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class _RerankSubBudget:
    max_timeout_seconds: float | None = None
    outer_deadline_mono: float | None = None
    reserve_seconds: float = LINKAGE_POST_RERANK_RESERVE_SECONDS


_ACTIVE_RERANK_SUB_BUDGET: contextvars.ContextVar[_RerankSubBudget | None] = (
    contextvars.ContextVar("memory_rerank_sub_budget", default=None)
)


@contextmanager
def scoped_rerank_sub_budget(
    *,
    max_timeout_seconds: float | None = None,
    outer_deadline_mono: float | None = None,
    reserve_seconds: float = LINKAGE_POST_RERANK_RESERVE_SECONDS,
) -> Any:
    """Bound downstream rerank wait so fused FTS+vector results survive slow rerank calls."""
    parsed_max = parse_positive_finite_float(max_timeout_seconds)
    parsed_deadline: float | None = None
    if outer_deadline_mono is not None and not isinstance(outer_deadline_mono, bool):
        try:
            cand = float(outer_deadline_mono)
            if math.isfinite(cand):
                parsed_deadline = cand
        except (TypeError, ValueError, OverflowError):
            parsed_deadline = None
    parsed_reserve = 0.0
    if reserve_seconds is not None and not isinstance(reserve_seconds, bool):
        try:
            cand_res = float(reserve_seconds)
            if math.isfinite(cand_res) and cand_res >= 0.0:
                parsed_reserve = cand_res
        except (TypeError, ValueError, OverflowError):
            parsed_reserve = 0.0
    prev = _ACTIVE_RERANK_SUB_BUDGET.get()
    if prev is not None:
        if prev.max_timeout_seconds is not None:
            parsed_max = (
                min(parsed_max, prev.max_timeout_seconds)
                if parsed_max is not None
                else prev.max_timeout_seconds
            )
        if prev.outer_deadline_mono is not None:
            parsed_deadline = (
                min(parsed_deadline, prev.outer_deadline_mono)
                if parsed_deadline is not None
                else prev.outer_deadline_mono
            )
        parsed_reserve = max(parsed_reserve, prev.reserve_seconds)
    token = _ACTIVE_RERANK_SUB_BUDGET.set(
        _RerankSubBudget(
            max_timeout_seconds=parsed_max,
            outer_deadline_mono=parsed_deadline,
            reserve_seconds=parsed_reserve,
        )
    )
    try:
        yield
    finally:
        _ACTIVE_RERANK_SUB_BUDGET.reset(token)


def linkage_rerank_sub_budget(outer_deadline_mono: float, total_timeout_seconds: float) -> Any:
    """Build a rerank sub-budget context aligned to a linkage outer deadline."""
    safe_total = parse_positive_finite_float(total_timeout_seconds) or LINKAGE_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS
    reserve = min(LINKAGE_POST_RERANK_RESERVE_SECONDS, max(0.05, safe_total * 0.12))
    return scoped_rerank_sub_budget(
        max_timeout_seconds=min(LINKAGE_RERANK_SUB_TIMEOUT_SECONDS, max(0.1, safe_total - reserve)),
        outer_deadline_mono=outer_deadline_mono,
        reserve_seconds=reserve,
    )


def effective_rerank_sub_timeout_seconds(configured_remaining_seconds: float) -> tuple[float, bool]:
    """Clamp rerank wait against active sub-budget and outer deadline reserve."""
    parsed = float(configured_remaining_seconds)
    base = 0.0 if math.isnan(parsed) else max(0.0, parsed)
    sub = _ACTIVE_RERANK_SUB_BUDGET.get()
    if sub is None:
        return base, False
    cap = math.inf
    if sub.max_timeout_seconds is not None:
        cap = min(cap, sub.max_timeout_seconds)
    if sub.outer_deadline_mono is not None:
        wall_remaining = max(0.0, sub.outer_deadline_mono - time.monotonic() - sub.reserve_seconds)
        cap = min(cap, wall_remaining)
    if cap < base:
        return max(0.0, cap), True
    return base, False


def config_raw_dotted(config: Any, key: str, default: Any = "") -> Any:
    """Read a dotted config key from ConfigView or nested Mapping safely."""
    if config is None:
        return default
    sentinel = object()
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter(key, sentinel)
        except Exception:
            value = sentinel
        if value is not sentinel:
            return default if value is None else value
    if isinstance(config, Mapping) and "." in key:
        cur: Any = config
        for part in key.split("."):
            if not isinstance(cur, Mapping) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur
    return default


def parse_positive_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


def _resolve_linkage_profile_tier(config: Any) -> str | None:
    """Resolve concrete performance tier when ``performance.profile`` is configured."""
    if config is None:
        return None
    raw_profile = config_raw_dotted(config, "performance.profile", None)
    if not isinstance(raw_profile, str):
        return None
    profile = raw_profile.strip().lower()
    if profile in TIER_LINKAGE_QUERY_SEARCH_TIMEOUT_SECONDS:
        return profile
    if profile == "auto":
        try:
            from .performance_tuning import detect_host_hardware

            recommended = str(detect_host_hardware().recommended_tier or "").strip().lower()
            if recommended in TIER_LINKAGE_QUERY_SEARCH_TIMEOUT_SECONDS:
                return recommended
        except Exception:
            pass
        return "balanced"
    return None


def resolve_linkage_hook_budget_ceiling(config: Any) -> float:
    """Return the upper bound for linkage semantic/keyword search timeout.

    Honors an explicitly configured positive ``memory_injection.hook_request_budget_seconds``
    (or legacy top-level ``hook_request_budget_seconds``) clamped to ``[0.1, 8.0]``;
    when unset or ``<= 0`` (auto), falls back to ``MAX_MEMORY_HOOK_BUDGET_SECONDS``.
    """
    if config is None:
        return MAX_MEMORY_HOOK_BUDGET_SECONDS
    for key in (
        "memory_injection.hook_request_budget_seconds",
        "hook_request_budget_seconds",
    ):
        parsed = parse_positive_finite_float(config_raw_dotted(config, key, None))
        if parsed is not None:
            return bounded_memory_hook_budget_seconds(parsed)
    return MAX_MEMORY_HOOK_BUDGET_SECONDS


def resolve_linkage_query_search_timeout_seconds(
    config: Any,
    *,
    module_timeout: Any = LINKAGE_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS,
) -> float:
    """Resolve bounded timeout for external linkage semantic/keyword recall."""
    parsed_module = parse_positive_finite_float(module_timeout)
    module_overridden = (
        parsed_module is not None
        and abs(parsed_module - LINKAGE_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS) >= 1e-9
        and abs(parsed_module - LINKAGE_LEGACY_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS) >= 1e-9
    )
    profile_tier = _resolve_linkage_profile_tier(config)
    tier_default = (
        TIER_LINKAGE_QUERY_SEARCH_TIMEOUT_SECONDS.get(
            profile_tier, LINKAGE_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS
        )
        if profile_tier is not None
        else LINKAGE_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS
    )
    fallback = parsed_module if (module_overridden and parsed_module is not None) else tier_default
    configured = (
        parse_positive_finite_float(
            config_raw_dotted(config, "private_companion_bridge.linkage_search_timeout_seconds", None)
        )
        if config is not None
        else None
    )
    is_legacy_materialized = (
        configured is not None
        and abs(configured - LINKAGE_LEGACY_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS) < 1e-9
        and (profile_tier is not None or module_overridden)
    )
    if configured is None or is_legacy_materialized:
        target = fallback
    else:
        target = configured
    ceiling = resolve_linkage_hook_budget_ceiling(config)
    return max(MIN_MEMORY_HOOK_BUDGET_SECONDS, min(target, ceiling))


def resolve_linkage_provider_timeout_seconds(
    config: Any,
    *,
    module_timeout: Any = LINKAGE_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS,
) -> float:
    """Keep outer provider registration timeout above linkage search timeout with fallback headroom."""
    search_timeout = resolve_linkage_query_search_timeout_seconds(
        config, module_timeout=module_timeout
    )
    return min(
        LINKAGE_PROVIDER_MAX_TIMEOUT_SECONDS,
        max(
            LINKAGE_PROVIDER_MIN_TIMEOUT_SECONDS,
            round(search_timeout + LINKAGE_PROVIDER_TIMEOUT_HEADROOM_SECONDS, 2),
        ),
    )
