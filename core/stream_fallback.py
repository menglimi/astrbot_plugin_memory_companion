"""Transparent stream-only LLM proxy fallback with bounded negative capability cache.

Some OpenAI-compatible relays reject non-streaming chat completion calls with
explicit "stream must be set to true / streaming required" protocol errors.
This helper detects such errors, caches provider stream-only status for 30
minutes (bounded LRU for named providers + WeakKeyDictionary for anonymous
instances to prevent ``id()`` reuse aliasing), and transparently accumulates
both text deltas/cumulative snapshots AND tool-call / token-usage metadata from
``text_chat_stream``.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import inspect
import json
import threading
import time
from typing import Any
import weakref

STREAM_ONLY_CACHE_TTL_SECONDS = 1800.0
_MAX_STREAM_CACHE_ENTRIES = 256
_STREAM_ONLY_LOCK = threading.Lock()
_STREAM_ONLY_CACHE: OrderedDict[str, float] = OrderedDict()
_STREAM_ONLY_WEAK_CACHE: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()

_STREAM_REQUIRED_SIGNALS: tuple[str, ...] = (
    "stream must be set to true",
    "stream=true",
    "streaming is required",
    "streaming required",
    "only supports streaming",
    "only support stream",
    "must be streamed",
    "requires stream",
    "stream only",
)


@dataclass
class AccumulatedStreamResponse:
    """LLMResponse-compatible wrapper preserving text, tool calls, and token usage."""

    completion_text: str
    raw_completion: Any = None
    role: str = "assistant"
    stream_fallback_used: bool = True
    tools_call_name: list[str] = field(default_factory=list)
    tools_call_args: list[Any] = field(default_factory=list)
    tools_call_ids: list[str] = field(default_factory=list)
    usage: Any = None

    @property
    def text(self) -> str:
        return self.completion_text


def _provider_stable_id(provider: Any) -> str:
    meta_fn = getattr(provider, "meta", None)
    pid = ""
    if callable(meta_fn):
        try:
            meta = meta_fn()
            pid = str(getattr(meta, "id", "") or "")
        except Exception:
            pid = ""
    if not pid:
        pid = str(getattr(provider, "id", "") or getattr(provider, "provider_id", "") or "")
    return pid.strip()


def is_stream_required_error(exc: BaseException | str) -> bool:
    """Return True when an exception message indicates a stream-only relay requirement."""
    text = str(exc or "").lower()
    if not text:
        return False
    return any(sig in text for sig in _STREAM_REQUIRED_SIGNALS)


def is_provider_marked_stream_only(provider: Any, *, now: float | None = None) -> bool:
    key = _provider_stable_id(provider)
    ts = time.monotonic() if now is None else float(now)
    with _STREAM_ONLY_LOCK:
        if key:
            expires_at = _STREAM_ONLY_CACHE.get(key)
            if expires_at is None:
                return False
            if ts >= expires_at:
                _STREAM_ONLY_CACHE.pop(key, None)
                return False
            _STREAM_ONLY_CACHE.move_to_end(key)
            return True
        try:
            expires_at = _STREAM_ONLY_WEAK_CACHE.get(provider)
        except TypeError:
            return False
        if expires_at is None:
            return False
        if ts >= expires_at:
            _STREAM_ONLY_WEAK_CACHE.pop(provider, None)
            return False
        return True


def mark_provider_stream_only(
    provider: Any,
    *,
    ttl_seconds: float = STREAM_ONLY_CACHE_TTL_SECONDS,
    now: float | None = None,
) -> None:
    key = _provider_stable_id(provider)
    ts = time.monotonic() if now is None else float(now)
    deadline = ts + max(1.0, float(ttl_seconds))
    with _STREAM_ONLY_LOCK:
        if key:
            _STREAM_ONLY_CACHE[key] = deadline
            _STREAM_ONLY_CACHE.move_to_end(key)
            while len(_STREAM_ONLY_CACHE) > _MAX_STREAM_CACHE_ENTRIES:
                _STREAM_ONLY_CACHE.popitem(last=False)
            return
        try:
            _STREAM_ONLY_WEAK_CACHE[provider] = deadline
        except TypeError:
            # Non-weakrefable anonymous object: skip global cache rather than risking id() reuse.
            pass


def clear_stream_only_cache() -> None:
    with _STREAM_ONLY_LOCK:
        _STREAM_ONLY_CACHE.clear()
        _STREAM_ONLY_WEAK_CACHE.clear()


def _extract_chunk_text(chunk: Any) -> tuple[str, bool]:
    """Extract text from a streamed chunk and indicate whether it is an authoritative final snapshot."""
    if chunk is None:
        return "", False
    if isinstance(chunk, str):
        return chunk, False
    if isinstance(chunk, dict):
        if isinstance(chunk.get("delta"), str):
            return chunk["delta"], False
        choices = chunk.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                delta = first.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                    return delta["content"], False
                msg = first.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    return msg["content"], True
        is_chunk = chunk.get("is_chunk")
        for key in ("completion_text", "text", "content"):
            if isinstance(chunk.get(key), str):
                return chunk[key], (key == "completion_text" and is_chunk is False)
        return "", False

    is_chunk = getattr(chunk, "is_chunk", None)
    for attr in ("delta", "completion_text", "text", "content"):
        val = getattr(chunk, attr, None)
        if isinstance(val, str) and val:
            is_final_full = attr == "completion_text" and is_chunk is False
            return val, is_final_full
    return "", False


def _merge_stream_text(acc: str, incoming: str) -> str:
    """Safely merge either incremental delta chunks or cumulative prefix snapshots."""
    if not incoming:
        return acc
    if not acc:
        return incoming
    # Cumulative provider chunks repeat the accumulated prefix verbatim (e.g. "{" -> "{\"a\"" -> "{\"a\":1}").
    # Guard equality dedupe by length >= 4 so repeated 1-3 char delta tokens (e.g. "`"+"`" or "\n"+"\n") are preserved.
    if incoming.startswith(acc) and (len(incoming) > len(acc) or len(acc) >= 4):
        return incoming
    return acc + incoming


def _accumulate_chunk_tool_calls(
    chunk: Any,
    *,
    assembled_slots: dict[int, dict[str, Any]],
    direct_names: list[str],
    direct_args: list[Any],
    direct_ids: list[str],
) -> None:
    """Extract tool-call attributes or OpenAI delta.tool_calls fragments from one chunk."""
    if chunk is None:
        return
    # 1. AstrBot LLMResponse-style tool call lists (usually complete on final chunk or partial chunks).
    t_names = getattr(chunk, "tools_call_name", None)
    t_args = getattr(chunk, "tools_call_args", None)
    t_ids = getattr(chunk, "tools_call_ids", None)
    if isinstance(t_names, list) and t_names and isinstance(t_args, list) and t_args:
        direct_names[:] = [str(n or "") for n in t_names]
        direct_args[:] = list(t_args)
        direct_ids[:] = [str(i or "") for i in t_ids] if isinstance(t_ids, list) else []

    # 2. OpenAI-style raw chunk `choices[0].delta.tool_calls` (dict or object).
    choices = chunk.get("choices") if isinstance(chunk, dict) else getattr(chunk, "choices", None)
    if not isinstance(choices, list) or not choices:
        raw_comp = getattr(chunk, "raw_completion", None)
        if raw_comp is not None:
            choices = raw_comp.get("choices") if isinstance(raw_comp, dict) else getattr(raw_comp, "choices", None)
    if not isinstance(choices, list) or not choices:
        return
    first = choices[0]
    delta = first.get("delta") if isinstance(first, dict) else getattr(first, "delta", None)
    if delta is None:
        return
    tc_list = delta.get("tool_calls") if isinstance(delta, dict) else getattr(delta, "tool_calls", None)
    if not isinstance(tc_list, list):
        return
    for pos, tc in enumerate(tc_list):
        idx = tc.get("index", pos) if isinstance(tc, dict) else getattr(tc, "index", pos)
        try:
            slot_idx = int(idx)
        except (TypeError, ValueError):
            slot_idx = pos
        slot = assembled_slots.setdefault(slot_idx, {"id": "", "name": "", "args_parts": []})
        tid = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
        if tid:
            slot["id"] = str(tid)
        fn = tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)
        if fn is not None:
            fname = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", None)
            if fname:
                slot["name"] = _merge_stream_text(slot["name"], str(fname))
            fargs = fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", None)
            if isinstance(fargs, str) and fargs:
                slot["args_parts"].append(fargs)
            elif isinstance(fargs, dict):
                slot["args_obj"] = fargs


def _extract_chunk_usage(chunk: Any) -> Any:
    if chunk is None:
        return None
    if isinstance(chunk, dict):
        return chunk.get("usage")
    usage = getattr(chunk, "usage", None)
    if usage is not None:
        return usage
    raw_comp = getattr(chunk, "raw_completion", None)
    if raw_comp is not None:
        return raw_comp.get("usage") if isinstance(raw_comp, dict) else getattr(raw_comp, "usage", None)
    return None


def _finalize_tool_calls(
    assembled_slots: dict[int, dict[str, Any]],
    direct_names: list[str],
    direct_args: list[Any],
    direct_ids: list[str],
) -> tuple[list[str], list[Any], list[str]]:
    if direct_names and direct_args:
        return direct_names, direct_args, direct_ids
    if not assembled_slots:
        return [], [], []
    names: list[str] = []
    args_list: list[Any] = []
    ids: list[str] = []
    for idx in sorted(assembled_slots):
        slot = assembled_slots[idx]
        names.append(str(slot.get("name") or ""))
        ids.append(str(slot.get("id") or ""))
        if "args_obj" in slot:
            args_list.append(slot["args_obj"])
        else:
            raw_arg = "".join(slot.get("args_parts") or ())
            try:
                parsed = json.loads(raw_arg) if raw_arg.strip() else {}
                args_list.append(parsed if isinstance(parsed, dict) else raw_arg)
            except Exception:
                args_list.append(raw_arg)
    return names, args_list, ids


def _filter_stream_kwargs(stream_fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(stream_fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if has_var_kw:
        return dict(kwargs)
    allowed = set(sig.parameters)
    return {k: v for k, v in kwargs.items() if k in allowed}


async def invoke_text_chat_stream_accumulated(
    provider: Any,
    kwargs: dict[str, Any],
) -> AccumulatedStreamResponse:
    """Call ``provider.text_chat_stream(**filtered_kwargs)`` and accumulate text, tools, and usage."""
    stream_fn = getattr(provider, "text_chat_stream", None)
    if not callable(stream_fn):
        raise RuntimeError("provider does not expose text_chat_stream")

    filtered = _filter_stream_kwargs(stream_fn, kwargs)
    stream_obj = stream_fn(**filtered)
    if inspect.isawaitable(stream_obj) and not hasattr(stream_obj, "__aiter__"):
        stream_obj = await stream_obj

    acc_text = ""
    final_override: str | None = None
    last_chunk: Any = None
    last_usage: Any = None
    assembled_slots: dict[int, dict[str, Any]] = {}
    direct_names: list[str] = []
    direct_args: list[Any] = []
    direct_ids: list[str] = []

    def _consume(chunk: Any) -> None:
        nonlocal acc_text, final_override, last_chunk, last_usage
        last_chunk = chunk
        u = _extract_chunk_usage(chunk)
        if u is not None:
            last_usage = u
        _accumulate_chunk_tool_calls(
            chunk,
            assembled_slots=assembled_slots,
            direct_names=direct_names,
            direct_args=direct_args,
            direct_ids=direct_ids,
        )
        text, is_final_full = _extract_chunk_text(chunk)
        if not text:
            return
        if is_final_full:
            # Always trust an explicit `is_chunk is False` final completion over partial buffer.
            final_override = text
        else:
            acc_text = _merge_stream_text(acc_text, text)

    if hasattr(stream_obj, "__aiter__"):
        async for chunk in stream_obj:
            _consume(chunk)
    elif hasattr(stream_obj, "__iter__"):
        for chunk in stream_obj:
            _consume(chunk)
    else:
        _consume(stream_obj)

    combined = final_override if final_override is not None else acc_text
    t_names, t_args, t_ids = _finalize_tool_calls(assembled_slots, direct_names, direct_args, direct_ids)
    return AccumulatedStreamResponse(
        completion_text=combined,
        raw_completion=last_chunk,
        stream_fallback_used=True,
        tools_call_name=t_names,
        tools_call_args=t_args,
        tools_call_ids=t_ids,
        usage=last_usage,
    )


async def call_text_chat_with_stream_fallback(provider: Any, kwargs: dict[str, Any]) -> Any:
    """One-line drop-in wrapper for ``await provider.text_chat(**kwargs)``."""
    return await call_with_stream_fallback(provider, lambda: provider.text_chat(**kwargs), kwargs)


async def call_with_stream_fallback(
    provider: Any,
    non_stream_callable: Any,
    stream_kwargs: dict[str, Any],
) -> Any:
    """Execute ``non_stream_callable()`` with transparent fallback to ``text_chat_stream``."""
    has_stream = callable(getattr(provider, "text_chat_stream", None))
    if has_stream and is_provider_marked_stream_only(provider):
        return await invoke_text_chat_stream_accumulated(provider, stream_kwargs)
    try:
        return await non_stream_callable()
    except Exception as exc:
        if has_stream and is_stream_required_error(exc):
            mark_provider_stream_only(provider)
            return await invoke_text_chat_stream_accumulated(provider, stream_kwargs)
        raise
