"""Per-turn duplicate/no-progress recall loop breaker and engine-only time budget.

Standalone implementation (zero wordlists, zero AstrBot imports):
- NEVER blocks legitimate multi-angle deep memory digging: distinct queries,
  different scopes/targets/time windows/exclude_ids, or calls that keep
  surfacing new memory IDs run completely unhindered.
- Short-circuits exact/near-identical repeated queries and sustained
  consecutive 0-new-memory loops on related queries with a concise Chinese
  hint while returning existing findings.
- Enforces an optional, generous engine-only cumulative tool time budget
  (``memory_tools.turn_engine_budget_ms``; default 60000 ms, 0 = unlimited)
  that counts ONLY DB/embedding/tool engine time — NEVER LLM thinking time.
"""
from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
import re
import time
from typing import Any

from .latency import DEFAULT_TURN_ENGINE_BUDGET_MS, bounded_turn_engine_budget_ms
from .models import clean_text

DUPLICATE_RECALL_HINT = "该角度已查尽，请换关键词或直接整合已有证据回答"
ENGINE_BUDGET_EXHAUSTED_HINT = (
    "本轮记忆检索引擎累计耗时已达上限（已返回全部已收集证据），请直接整合已有证据回答。"
)
NO_PROGRESS_SOFT_HINT_STREAK = 2
NO_PROGRESS_SHORT_CIRCUIT_STREAK = 3
NEAR_DUPLICATE_JACCARD_THRESHOLD = 0.80
MAX_GATHERED_MEMORIES_PER_TURN = 24
MAX_CACHED_QUERY_ENTRIES_PER_BUCKET = 32

_QUERY_PUNCT_RE = re.compile(
    r"[\s\u3000,，。！？!?、;；:：\"'“”‘’()（）\[\]【】….~～·\-—_]+"
)


def normalize_recall_query(query: Any) -> str:
    """Normalize a query string purely structurally (punctuation/case/whitespace)."""
    cleaned = clean_text(query, 1000)
    if not cleaned:
        return ""
    return _QUERY_PUNCT_RE.sub(" ", cleaned).strip().casefold()


def query_bigram_jaccard(left: str, right: str) -> float:
    """Language-agnostic character-bigram Jaccard similarity (zero wordlists)."""
    a = left.replace(" ", "")
    b = right.replace(" ", "")
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) < 2 or len(b) < 2:
        return 0.0
    set_a = {a[i : i + 2] for i in range(len(a) - 1)}
    set_b = {b[i : i + 2] for i in range(len(b) - 1)}
    union = set_a | set_b
    return len(set_a & set_b) / len(union) if union else 0.0


def is_near_identical_query(norm_query: str, prev_norm_query: str) -> bool:
    """Return True only when two normalized queries are exact or near-identical."""
    if not norm_query or not prev_norm_query:
        return False
    if norm_query == prev_norm_query:
        return True
    compact_a = norm_query.replace(" ", "")
    compact_b = prev_norm_query.replace(" ", "")
    if min(len(compact_a), len(compact_b)) < 4:
        return False
    return query_bigram_jaccard(compact_a, compact_b) >= NEAR_DUPLICATE_JACCARD_THRESHOLD


def resolve_turn_engine_budget_ms(service: Any) -> int:
    """Resolve effective per-turn engine-only budget in ms (0 = unlimited)."""
    perf_plan_fn = getattr(service, "performance_plan", None)
    if callable(perf_plan_fn):
        try:
            plan = perf_plan_fn()
            val = getattr(plan, "turn_engine_budget_ms", None)
            if val is not None:
                return bounded_turn_engine_budget_ms(val)
        except Exception:
            pass
    cfg = getattr(service, "config", None)
    if cfg is not None:
        raw = cfg.get("memory_tools.turn_engine_budget_ms", DEFAULT_TURN_ENGINE_BUDGET_MS)
        return bounded_turn_engine_budget_ms(raw)
    return DEFAULT_TURN_ENGINE_BUDGET_MS


def add_turn_engine_elapsed_ms(state: dict[str, Any], elapsed_ms: float) -> float:
    """Accumulate engine-only duration inside tool calls (never LLM thinking time)."""
    delta = max(0.0, float(elapsed_ms or 0.0))
    total = round(float(state.get("engine_elapsed_ms", 0.0) or 0.0) + delta, 3)
    state["engine_elapsed_ms"] = total
    ledger = state.get("query_progress")
    if isinstance(ledger, dict):
        ledger["engine_elapsed_ms"] = total
    return total


def get_turn_engine_elapsed_ms(state: dict[str, Any] | None) -> float:
    if not isinstance(state, dict):
        return 0.0
    ledger = state.get("query_progress")
    ledger_ms = float(ledger.get("engine_elapsed_ms", 0.0) or 0.0) if isinstance(ledger, dict) else 0.0
    state_ms = float(state.get("engine_elapsed_ms", 0.0) or 0.0)
    return max(state_ms, ledger_ms)


def _query_relates_to_recent(norm_query: str, recent_queries: Sequence[str]) -> bool:
    """Return True when ``norm_query`` lexically overlaps any recent no-progress query."""
    if not norm_query or not recent_queries:
        return False
    compact = norm_query.replace(" ", "")
    tokens = {tok for tok in norm_query.split() if len(tok) >= 2}
    bigrams = (
        {compact[i : i + 2] for i in range(len(compact) - 1)}
        if len(compact) >= 2
        else set()
    )
    for prev in recent_queries:
        if not prev:
            continue
        if norm_query == prev:
            return True
        if tokens and any(tok in tokens for tok in prev.split() if len(tok) >= 2):
            return True
        prev_compact = prev.replace(" ", "")
        if bigrams and len(prev_compact) >= 2:
            prev_bigrams = {
                prev_compact[i : i + 2] for i in range(len(prev_compact) - 1)
            }
            if bigrams & prev_bigrams:
                return True
    return False


def _fresh_guard_state(versions: Any) -> dict[str, Any]:
    return {
        "versions": versions,
        "seen_ids": set(),
        "gathered": {},  # memory_id -> compact serialized dict (insertion order)
        "bucket_gathered": {},  # progress_bucket -> list[memory_id]
        "buckets": {},  # exact_bucket -> list[dict]
        "no_progress": {},  # progress_bucket -> int consecutive 0-new-memory calls
        "no_progress_queries": {},  # progress_bucket -> list[str] recent 0-new-memory norm queries
    }


def _ensure_guard_state(state: dict[str, Any], versions: Any) -> dict[str, Any]:
    guard = state.get("recall_guard")
    if not isinstance(guard, dict) or (
        versions is not None and guard.get("versions") is not None and guard.get("versions") != versions
    ):
        guard = _fresh_guard_state(versions)
        state["recall_guard"] = guard
    elif guard.get("versions") is None and versions is not None:
        guard["versions"] = versions
    return guard


def _normalize_exclude_tuple(exclude_ids: Any) -> tuple[str, ...]:
    if not exclude_ids:
        return ()
    if isinstance(exclude_ids, str):
        cleaned = clean_text(exclude_ids, 120)
        return (cleaned,) if cleaned else ()
    items: list[str] = []
    if isinstance(exclude_ids, (list, tuple, set, frozenset)):
        for raw in exclude_ids:
            cleaned = clean_text(raw, 120)
            if cleaned:
                items.append(cleaned)
    return tuple(sorted(set(items))[:64])


def _gather_existing_memories(
    guard: dict[str, Any],
    *,
    progress_bucket: tuple[str, ...] | None = None,
    limit: int = MAX_GATHERED_MEMORIES_PER_TURN,
) -> list[dict[str, Any]]:
    gathered_map: dict[str, dict[str, Any]] = guard.get("gathered") or {}
    if not gathered_map:
        return []
    ordered_ids: list[str] = []
    if progress_bucket is not None:
        ordered_ids.extend(guard.get("bucket_gathered", {}).get(progress_bucket, ()))
    for mid in gathered_map:
        if mid not in ordered_ids:
            ordered_ids.append(mid)
    out: list[dict[str, Any]] = []
    for mid in ordered_ids[: max(1, limit)]:
        entry = gathered_map.get(mid)
        if isinstance(entry, dict):
            out.append(deepcopy(entry))
    return out


async def _read_store_versions(service: Any) -> Any:
    store = getattr(service, "store", None)
    fn = getattr(store, "query_progress_revisions", None)
    if not callable(fn):
        return None
    try:
        return await fn()
    except Exception:
        return None


async def precheck_recall_guard(
    service: Any,
    event: Any,
    ctx: Any,
    *,
    query: str,
    limit: int,
    target_scope: str,
    target_person: str,
    target_group: str,
    start_time: str,
    end_time: str,
    exclude_ids: Any,
    relevance_only: bool,
    p5_state: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Inspect per-turn recall guard & engine budget before running DB/embedding work.

    Returns ``(short_circuit_payload, token)``. When ``short_circuit_payload`` is
    not ``None``, ``tool_recall`` returns it directly with ``ok=True`` and existing
    findings without invoking ``search_context_slots``.
    """
    from .query_session import is_query_tracked, turn_state

    started = time.monotonic()
    norm_q = normalize_recall_query(query)
    norm_scope = clean_text(target_scope, 32).casefold() or "auto"
    norm_person = clean_text(target_person, 120).casefold()
    norm_group = clean_text(target_group, 120).casefold()
    norm_start = clean_text(start_time, 64)
    norm_end = clean_text(end_time, 64)
    norm_exclude = _normalize_exclude_tuple(exclude_ids)

    exact_bucket = (
        "recall",
        norm_scope,
        norm_person,
        norm_group,
        norm_start,
        norm_end,
        norm_exclude,
        bool(relevance_only),
    )
    progress_bucket = (
        norm_scope,
        norm_person,
        norm_group,
        norm_start,
        norm_end,
    )
    versions = await _read_store_versions(service)
    key = service._reconstruction_budget_key(event, ctx)
    budget_ms = resolve_turn_engine_budget_ms(service)
    token = {
        "key": key,
        "started": started,
        "versions": versions,
        "norm_q": norm_q,
        "limit": max(1, int(limit or 5)),
        "exact_bucket": exact_bucket,
        "progress_bucket": progress_bucket,
        "tracked": is_query_tracked(service, event),
    }

    async with service._reconstruction_lock:
        state = turn_state(service, key, started, create=True)
        guard = _ensure_guard_state(state, versions)
        engine_elapsed_ms = get_turn_engine_elapsed_ms(state)

        # 1) Configurable engine-only time budget (0 = unlimited; never counts LLM time)
        if budget_ms > 0 and engine_elapsed_ms >= budget_ms:
            existing = _gather_existing_memories(guard, progress_bucket=progress_bucket)
            return (
                {
                    "ok": True,
                    "state": p5_state,
                    "usage": "",
                    "memories": existing,
                    "short_circuited": True,
                    "short_circuit_reason": "turn_engine_budget_exhausted",
                    "engine_elapsed_ms": round(engine_elapsed_ms, 1),
                    "turn_engine_budget_ms": budget_ms,
                    "hint": ENGINE_BUDGET_EXHAUSTED_HINT,
                },
                token,
            )

        # 2) Exact or near-identical query repeat within the same scope/target/time/exclude bucket
        prior_entries: list[dict[str, Any]] = guard["buckets"].get(exact_bucket, [])
        for entry in reversed(prior_entries):
            if not is_near_identical_query(norm_q, entry["norm_q"]):
                continue
            prev_limit = int(entry.get("limit", 5))
            prev_count = int(entry.get("returned_count", 0))
            if token["limit"] > prev_limit and prev_count >= prev_limit:
                # Caller explicitly requested a larger top_k on a saturated prior result.
                continue
            cached_memories = deepcopy(entry.get("memories") or [])
            if not cached_memories:
                cached_memories = _gather_existing_memories(
                    guard,
                    progress_bucket=progress_bucket,
                    limit=token["limit"],
                )
            return (
                {
                    "ok": True,
                    "state": p5_state,
                    "usage": "",
                    "memories": cached_memories,
                    "short_circuited": True,
                    "short_circuit_reason": "duplicate_query",
                    "hint": DUPLICATE_RECALL_HINT,
                },
                token,
            )

        # 3) Sustained consecutive 0-new-memory no-progress streak on related queries
        #    within the same scope bucket (never blocks unrelated distinct topics)
        streak = int(guard["no_progress"].get(progress_bucket, 0))
        recent_no_progress = guard.setdefault("no_progress_queries", {}).get(progress_bucket, ())
        if streak >= NO_PROGRESS_SHORT_CIRCUIT_STREAK and _query_relates_to_recent(
            norm_q, recent_no_progress
        ):
            existing = _gather_existing_memories(guard, progress_bucket=progress_bucket)
            return (
                {
                    "ok": True,
                    "state": p5_state,
                    "usage": "",
                    "memories": existing,
                    "short_circuited": True,
                    "short_circuit_reason": "no_progress",
                    "consecutive_no_progress": streak,
                    "hint": DUPLICATE_RECALL_HINT,
                },
                token,
            )

    return None, token


async def record_recall_guard_result(
    service: Any,
    event: Any,
    ctx: Any,
    token: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Record newly surfaced memory IDs, update no-progress streak, and add soft hints."""
    from .query_session import turn_state

    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    now = time.monotonic()
    elapsed_ms = round(max(0.0, (now - float(token.get("started", now))) * 1000.0), 3)
    key = token["key"]
    memories = payload.get("memories") if isinstance(payload.get("memories"), list) else []
    returned_ids = [
        clean_text(item.get("id"), 120)
        for item in memories
        if isinstance(item, dict) and clean_text(item.get("id"), 120)
    ]

    async with service._reconstruction_lock:
        state = turn_state(service, key, now, create=True)
        if not token.get("tracked"):
            add_turn_engine_elapsed_ms(state, elapsed_ms)
        guard = _ensure_guard_state(state, token.get("versions"))

        seen_ids: set[str] = guard["seen_ids"]
        new_ids = [mid for mid in returned_ids if mid not in seen_ids]
        progress_bucket = token["progress_bucket"]
        exact_bucket = token["exact_bucket"]

        if new_ids:
            seen_ids.update(new_ids)
            guard["no_progress"][progress_bucket] = 0
            guard.setdefault("no_progress_queries", {}).pop(progress_bucket, None)
            gathered: dict[str, dict[str, Any]] = guard["gathered"]
            bucket_ids: list[str] = guard["bucket_gathered"].setdefault(progress_bucket, [])
            for item in memories:
                if not isinstance(item, dict):
                    continue
                mid = clean_text(item.get("id"), 120)
                if not mid:
                    continue
                if mid not in gathered and len(gathered) < MAX_GATHERED_MEMORIES_PER_TURN:
                    gathered[mid] = deepcopy(item)
                if mid not in bucket_ids and len(bucket_ids) < MAX_GATHERED_MEMORIES_PER_TURN:
                    bucket_ids.append(mid)
        else:
            guard["no_progress"][progress_bucket] = int(guard["no_progress"].get(progress_bucket, 0)) + 1
            np_queries = guard.setdefault("no_progress_queries", {}).setdefault(progress_bucket, [])
            if token["norm_q"]:
                np_queries.append(token["norm_q"])
                if len(np_queries) > MAX_CACHED_QUERY_ENTRIES_PER_BUCKET:
                    del np_queries[:-MAX_CACHED_QUERY_ENTRIES_PER_BUCKET]

        bucket_entries: list[dict[str, Any]] = guard["buckets"].setdefault(exact_bucket, [])
        bucket_entries.append(
            {
                "norm_q": token["norm_q"],
                "limit": token["limit"],
                "returned_count": len(memories),
                "memories": deepcopy(memories[:10]),
            }
        )
        if len(bucket_entries) > MAX_CACHED_QUERY_ENTRIES_PER_BUCKET:
            del bucket_entries[:-MAX_CACHED_QUERY_ENTRIES_PER_BUCKET]

        streak = int(guard["no_progress"].get(progress_bucket, 0))
        if streak >= NO_PROGRESS_SOFT_HINT_STREAK and "unsummarized_notice" not in payload:
            payload["hint"] = DUPLICATE_RECALL_HINT
            payload["consecutive_no_progress"] = streak

    return payload


async def precheck_navigate_engine_budget(
    service: Any,
    event: Any,
    ctx: Any,
    *,
    action: str,
) -> dict[str, Any] | None:
    """Softly short-circuit ``tool_navigate`` if cumulative engine-only budget is spent."""
    from .query_session import turn_state

    budget_ms = resolve_turn_engine_budget_ms(service)
    if budget_ms <= 0:
        return None
    now = time.monotonic()
    key = service._reconstruction_budget_key(event, ctx)
    max_steps = service._reconstruction_max_steps()
    async with service._reconstruction_lock:
        state = turn_state(service, key, now, create=False)
        if state is None:
            return None
        elapsed_ms = get_turn_engine_elapsed_ms(state)
        if elapsed_ms < budget_ms:
            return None
        guard = state.get("recall_guard") if isinstance(state.get("recall_guard"), dict) else {}
        gathered = _gather_existing_memories(guard)
        steps = int(state.get("steps", 0) or 0)
        return {
            "ok": True,
            "action": action,
            "step": steps,
            "max_steps": max_steps,
            "remaining_steps": max(0, max_steps - steps),
            "status": "engine_budget_exhausted",
            "short_circuited": True,
            "short_circuit_reason": "turn_engine_budget_exhausted",
            "engine_elapsed_ms": round(elapsed_ms, 1),
            "turn_engine_budget_ms": budget_ms,
            "usage": ENGINE_BUDGET_EXHAUSTED_HINT,
            "evidence": [],
            "gathered_memories": gathered,
            "navigation_hints": [],
            "hint": ENGINE_BUDGET_EXHAUSTED_HINT,
        }
