"""Bounded, turn-local query receipts. No semantic inference or model calls."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from copy import copy, deepcopy
from functools import lru_cache, wraps
import hashlib
import inspect
import json
from pathlib import Path
import secrets
import time
from typing import Any

from .models import json_dumps
from . import query_notes
from .recall_guard import add_turn_engine_elapsed_ms
from .tool_schema import compact_tool_schema


PROFILE = "memory.local-query-session.v1"
PROFILE_V3 = "memory.local-query-session.v3"
TOOL_NAME = "memory_companion_query"
DISCOVER_TOOL_NAME = "memory_companion_discover_sources"
OPERATIONS = ("recall", "sources", "navigate", "events")
OPERATIONS_V3 = (*OPERATIONS, "discover")
SOURCE_DISCOVERY_PROFILE = "memory.local-source-discovery.v1"
CONTRACT_ROOT = Path(__file__).resolve().parents[1] / "docs/contracts/query-session/v1"
CONTRACT_ROOT_V3 = Path(__file__).resolve().parents[1] / "docs/contracts/query-session/v3"
MAX_OPERATIONS = 24
MAX_LOG_BYTES = 16384
_CALL: ContextVar[Any] = ContextVar("memory_query_call", default=None)
_CONTEXT: ContextVar[Any] = ContextVar("memory_query_context", default=None)


def enabled(service: Any) -> bool:
    return service.config.bool("memory_tools.enable_query_progress", True)


async def query_context(service: Any, event: Any) -> Any:
    call = _CALL.get()
    if call and call["service"] is service and call["event"] is event:
        return call["context"]
    context = _CONTEXT.get()
    if context and context[0] is service and context[1] is event:
        return context[2]
    return await service.identity.resolve_event_context(event)


def is_query_tracked(service: Any, event: Any) -> bool:
    call = _CALL.get()
    return bool(call and call["service"] is service and call["event"] is event)


def note_budget(service: Any, receipt: dict[str, Any]) -> None:
    call = _CALL.get()
    if call and call["service"] is service and receipt.get("accepted"):
        call["record"]["reserved_steps"] += 1


def turn_state(service: Any, key: str, now: float, *, create: bool) -> dict[str, Any] | None:
    """Called under the existing reconstruction lock; reads do not extend TTL."""
    state = service._reconstruction_states.get(key)
    if state and now - state.get("last_seen", 0) > service._RECONSTRUCTION_STATE_TTL:
        if create:
            service._reconstruction_states.pop(key, None)
        state = None
    if not create:
        return state
    if state is None:
        state = {"steps": 0, "signatures": set(), "last_seen": now}
        service._reconstruction_states[key] = state
    state["last_seen"] = now
    if len(service._reconstruction_states) > service._RECONSTRUCTION_STATE_MAX:
        oldest = sorted(service._reconstruction_states, key=lambda k: service._reconstruction_states[k].get("last_seen", 0))
        for old in oldest:
            if old != key:
                service._reconstruction_states.pop(old, None)
            if len(service._reconstruction_states) <= service._RECONSTRUCTION_STATE_MAX:
                break
    return state


def _parameters(value: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Keep bounded query facts; do not retain event quotes or arbitrary objects."""
    value = {k: v for k, v in value.items() if k not in {"self", "event", "p5_attestation", "p5_attestation_consumer"}}
    if "parameters" in value:
        value = value["parameters"]
    if "plan" in value:
        plan = value["plan"]
        if isinstance(plan, dict):
            try:
                raw = json_dumps(plan)
            except (ValueError, TypeError, RecursionError):
                return {}, True
            return {"operation": plan.get("operation"), "goal": str(plan.get("goal", ""))[:240],
                    "rows": len(plan.get("rows", [])) if isinstance(plan.get("rows"), list) else None,
                    "plan_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest()}, True
        return {}, True
    try:
        raw = json_dumps(value)
        if len(raw.encode("utf-8")) <= 2048:
            return json.loads(raw), False
    except (ValueError, TypeError, RecursionError):
        pass
    return {}, True


def _refs(result: dict[str, Any]) -> tuple[list[str], list[str]]:
    sources = [s.get("source_ref") for s in result.get("sources", []) if isinstance(s, dict)]
    memories = [m.get("id") for m in result.get("memories", []) if isinstance(m, dict)]
    for item in result.get("evidence", []):
        if isinstance(item, dict):
            memories.append(item.get("memory_id") or item.get("id"))
            sources.extend(s.get("source_ref") for s in item.get("sources", []) if isinstance(s, dict))
    for item in result.get("events", []):
        if isinstance(item, dict):
            sources.extend(s.get("source_ref") for s in item.get("evidence", []) if isinstance(s, dict))
    return list(dict.fromkeys(s for s in sources if isinstance(s, str)))[:96], list(dict.fromkeys(m for m in memories if isinstance(m, str)))[:96]


def unread_offset(receipt: dict[str, Any]) -> int | None:
    offset = 0
    for start, end in sorted(receipt["spans"]):
        if start > offset:
            return offset
        offset = max(offset, end)
    return None if receipt.get("text_length") == offset else offset


def track_query(operation: str):
    """Track the common owner boundary, including calls through legacy tools."""
    def decorate(method):
        signature = inspect.signature(method)

        @wraps(method)
        async def tracked(service, event, *args, **kwargs):
            if not enabled(service):
                return await method(service, event, *args, **kwargs)
            if service._closing or service._closed:
                return {"ok": False, "error": "query_service_closed"}
            raw_ctx = await query_context(service, event)
            ctx = service._normalized_session_context(raw_ctx)
            if not service._scope_feature_enabled(ctx, "recall"):
                return await method(service, event, *args, **kwargs)
            started = time.monotonic()
            key = service._reconstruction_budget_key(event, ctx)
            params, omitted = _parameters(dict(signature.bind(service, event, *args, **kwargs).arguments))
            try:
                versions = await service.store.query_progress_revisions()
            except Exception:
                versions = None
            async with service._reconstruction_lock:
                state = turn_state(service, key, started, create=True)
                ledger = state.setdefault("query_progress", {
                    "id": "mq_" + secrets.token_hex(8), "revision": 0, "completed": 0,
                    "recall_calls": 0, "operations": [], "active": {}, "omitted_operations": 0,
                })
                ledger["revision"] += 1
                record = {"id": ledger["revision"], "operation": operation, "parameters": params,
                          "parameters_omitted": omitted, "state": "running", "reserved_steps": 0,
                          "versions": versions, "source_refs": [], "memory_refs": []}
                # Ongoing calls retain their own receipt if the displayed log is full.
                ledger["active"][record["id"]] = record
            outer = _CONTEXT.get()
            if outer and outer[0] is service and outer[1] is event:
                outer[3]["operation_id"] = record["id"]
            token = _CALL.set({"service": service, "event": event, "context": raw_ctx, "record": record})
            result = None
            try:
                result = await method(service, event, *args, **kwargs)
                record["state"] = "succeeded" if result.get("ok") else "rejected"
                record["error"] = str(result.get("error", ""))[:160]
                record["source_refs"], record["memory_refs"] = _refs(result)
                record["result_count"] = len(result.get("sources", result.get("memories", result.get("evidence", result.get("events", [])))))
                usage = result.get("usage")
                record["usage"] = {k: usage[k] for k in ("model_calls", "returned_chars", "source_reads") if k in usage} if isinstance(usage, dict) else {}
                record["usage_known"] = bool(record["usage"])
                return result
            except asyncio.CancelledError:
                record["state"], record["error"] = "cancelled", "cancelled"
                raise
            except Exception:
                record["state"], record["error"] = "failed", "query_failed"
                raise
            finally:
                _CALL.reset(token)
                record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
                async with service._reconstruction_lock:
                    # A clear, replacement or shutdown must not recreate old state.
                    if service._reconstruction_states.get(key) is state and not service._closing:
                        ledger["active"].pop(record["id"], None)
                        ledger["completed"] += 1
                        ledger["recall_calls"] += int(operation == "recall")
                        ledger["revision"] += 1
                        ledger["operations"].append(record)
                        if not (isinstance(result, dict) and result.get("short_circuited")):
                            add_turn_engine_elapsed_ms(state, record["elapsed_ms"])
                        consumed = record["parameters"].get("cursor")
                        if record["state"] == "succeeded" and consumed in state.get("source_cursors", {}):
                            state.setdefault("consumed_source_cursors", set()).add(consumed)
                        query_notes.trim_history(state)
        return tracked
    return decorate


async def progress(service: Any, event: Any, ctx: Any, *, detail: bool = False,
                   notes: dict[str, Any] | None = None, note_ids: list[str] | None = None,
                   note_receipt: dict[str, Any] | None = None) -> dict[str, Any]:
    now = time.monotonic()
    key = service._reconstruction_budget_key(event, ctx)
    async with service._reconstruction_lock:
        state = turn_state(service, key, now, create=False)
        if not state or not state.get("query_progress"):
            if notes is not None:
                notes.update(state="empty")
            return {"state": "empty"}
        # Copy only receipts; no raw messages, event plans or full tool results.
        ledger = deepcopy(state["query_progress"])
        issued = deepcopy(state.get("issued_sources", {}))
        cursors = deepcopy(state.get("source_cursors", {}))
        cursors.update(deepcopy(state.get("source_batch_cursors", {})))
        consumed = set(state.get("consumed_source_cursors", set()))
        steps = state.get("steps", 0)
    try:
        versions = await service.store.query_progress_revisions()
    except Exception:
        return {"state": "unavailable"}
    if service._closing or not service._scope_feature_enabled(ctx, "recall"):
        return {"state": "unavailable"}
    async with service._reconstruction_lock:
        if service._reconstruction_states.get(key) is not state:
            return {"state": "unavailable"}
        if notes is not None and query_notes.enabled(service):
            notes.update(query_notes.view(state, versions, detail=detail,
                                           note_ids=note_ids, receipt=note_receipt))
    now = time.monotonic()
    def valid(item):
        return (item.get("source_revision"), item.get("policy_revision")) == versions and item.get("expires_at", 0) >= now
    available = {ref: item for ref, item in issued.items() if valid(item)}
    available_cursors = {ref: item for ref, item in cursors.items() if valid(item) and ref not in consumed}
    max_steps = service._reconstruction_max_steps()
    output = {"state": "ready", "session": ledger["id"], "revision": ledger["revision"],
              "completed": ledger["completed"], "in_flight": len(ledger["active"]),
              "steps": {"used": steps, "limit": max_steps, "remaining": max(0, max_steps - steps)},
              "recall_calls": ledger["recall_calls"], "recall_item_limit": 10,
              "read_sources": len(issued), "valid_sources": len(available),
              "partial_sources": sum(unread_offset(item) is not None for item in available.values()),
              "continuations": len(available_cursors), "current_context": "unknown"}
    records = sorted([*ledger["operations"], *ledger["active"].values()], key=lambda item: item["id"])
    visible_records = [item for item in records if item.get("versions") == versions]
    recent = []
    for item in visible_records[-(MAX_OPERATIONS if detail else 2):]:
        row = {k: item[k] for k in ("id", "operation", "state", "reserved_steps")}
        if item.get("error"):
            row["error"] = item["error"]
        if detail:
            row.update({k: item[k] for k in ("elapsed_ms", "usage", "usage_known") if k in item})
            # Stored memory IDs need individual expiry/ACL revalidation. A only
            # reports their count; the original tool response retains the refs.
            if item["operation"] != "recall":
                row.update(parameters=deepcopy(item["parameters"]), parameters_omitted=item["parameters_omitted"],
                           source_refs=[ref for ref in item["source_refs"] if ref in available])
                if item["operation"] == "navigate":
                    row["parameters"].pop("memory_ids", None)
                    row["parameters_omitted"] = True
            else:
                row["result_count"] = item.get("result_count", 0)
        else:
            # Never repeat citations or plans in the normal, compact return.
            params = item["parameters"]
            if item["operation"] != "recall":
                label = params.get("terms") or params.get("action") or params.get("operation")
                if label:
                    row["query"] = str(label)[:80]
        recent.append(row)
    output["recent"] = recent
    if detail:
        output["sources"] = [{"ref": ref, "version": item["source_version"], "spans": [list(span) for span in item["spans"]],
                              "next_excerpt_offset": unread_offset(item),
                              "expires_in_seconds": max(0, round(item["expires_at"] - now, 1))} for ref, item in available.items()]
        output["cursors"] = [{"cursor": ref, "query": item["query"], "expires_in_seconds": max(0, round(item["expires_at"] - now, 1))} for ref, item in available_cursors.items()]
    output["omitted_operations"] = ledger["omitted_operations"] + len(records) - len(recent)
    # Limits apply only to the progress display, never to the original result.
    char_limit = 12000 if detail else 900
    omitted = 0
    for field in ("sources", "cursors", "recent"):
        while output.get(field) and len(json_dumps(output)) > char_limit:
            output[field].pop(0)
            omitted += 1
    if omitted:
        output["display_omitted"] = omitted
        while output.get("recent") and len(json_dumps(output)) > char_limit:
            output["recent"].pop(0)
            output["display_omitted"] += 1
    return output


@lru_cache(maxsize=2)
def request_schema() -> dict[str, Any]:
    return json.loads((CONTRACT_ROOT / "schemas/request.schema.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def request_validator():
    from jsonschema import Draft202012Validator
    return Draft202012Validator(request_schema())


@lru_cache(maxsize=1)
def request_schema_v3() -> dict[str, Any]:
    return json.loads((CONTRACT_ROOT_V3 / "schemas/request.schema.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def request_validator_v3():
    from jsonschema import Draft202012Validator
    return Draft202012Validator(request_schema_v3())


def _source_discovery_result_valid(value: Any) -> bool:
    """Validate the owner boundary before exposing a v3 envelope.

    The discovery owner has its own contract and is deliberately kept
    independent from query-session.  This small structural check prevents a
    stale/incorrect handler from being presented as a v3 discovery result and
    avoids retrying the owner merely to repair its shape.
    """
    if not isinstance(value, dict) or value.get("profile") != SOURCE_DISCOVERY_PROFILE:
        return False
    if not isinstance(value.get("ok"), bool) or not isinstance(value.get("status"), str):
        return False
    if not isinstance(value.get("error"), str):
        return False
    for key in ("matches", "sources"):
        if not isinstance(value.get(key), list):
            return False
    if not isinstance(value.get("coverage"), dict) or not isinstance(value.get("usage"), dict):
        return False
    return True


def _v3_binding_matches(service: Any, event: Any, ctx: Any) -> bool:
    if getattr(event, "_memory_query_v3", False) is not True:
        return False
    expected = getattr(event, "_memory_query_v3_key", None)
    try:
        return expected == service._reconstruction_budget_key(event, ctx)
    except Exception:
        return False


def source_range_batch_offered(service: Any, ctx: Any = None, event: Any = None) -> bool:
    """Return True only when source_query_v2 (`range_batch`) is actively offered."""
    config = getattr(service, "config", None)
    if config is None or not config.bool("memory_tools.enable_source_query_v2", False):
        return False
    if ctx is not None:
        checker = getattr(service, "_memory_reconstruction_enabled", None)
        if callable(checker) and not checker(ctx):
            return False
    if event is not None and hasattr(event, "_memory_source_query_v2"):
        return bool(getattr(event, "_memory_source_query_v2", False))
    return True


def _invalid_arguments_feedback(
    operation: Any,
    params: Any,
    *,
    status_with_notes: bool = False,
    range_batch_enabled: bool = False,
) -> dict[str, str]:
    """Produce concise self-correcting detail/hint for invalid_query_arguments."""
    if operation == "sources":
        from .source_query import diagnose_source_query_parameters
        detail, hint = diagnose_source_query_parameters(
            params,
            range_batch_enabled=range_batch_enabled,
        )
        return {"detail": detail[:240], "hint": hint[:240]}
    hint_map = {
        "recall": "recall 需要非空字符串 query 与可选 1-10 的整数 top_k。",
        "navigate": "navigate 需要合法的 action 及对应参数（query/cue/tag/memory_ids）。",
        "events": "events 需要包含完整必填字段的 plan 对象。",
        "discover": "discover 需要非空字符串 query，时间上下界须为带时区 ISO 8601。",
        "status": (
            "status 可省略参数，或提供最多 24 个不同的有效 note_ids。"
            if status_with_notes else "status 无需参数（省略或传空对象 {}）。"
        ),
    }
    hint = hint_map.get(operation) if isinstance(operation, str) else None
    if hint:
        return {"detail": "parameters 格式不符合该操作的要求。", "hint": hint}
    return {
        "detail": "operation 必须是受支持的操作名称。",
        "hint": "请核对 operation（status/recall/sources/navigate/events）及对应 parameters 对象格式。",
    }


async def execute(service: Any, event: Any, operation: str = "status", parameters: Any = None,
                  *, _notes: bool = False, query_note: Any = None) -> dict[str, Any]:
    result = {"profile": PROFILE, "ok": False, "operation": operation if operation in (*OPERATIONS, "status") else "status", "operation_id": None,
              "error": "", "result": None, "progress": {"state": "unavailable"}}
    if _notes:
        result.update(profile=query_notes.PROFILE, note_receipt={"status": "not_submitted"},
                      notes=query_notes.unavailable_view())
        if not query_notes.enabled(service):
            return {**result, "error": "query_notes_disabled"}
    if not enabled(service) or service._closing or service._closed:
        return {**result, "error": "query_progress_unavailable"}
    params = {} if parameters is None else parameters
    note_ids = None
    if _notes and operation == "status":
        from jsonschema import Draft202012Validator
        status_validator = Draft202012Validator(query_notes.status_parameters())
        if not status_validator.is_valid(params):
            return {
                **result,
                "error": "invalid_query_arguments",
                **_invalid_arguments_feedback("status", params, status_with_notes=True),
            }
        note_ids, params = params.get("note_ids"), {}
    if _notes and query_note is not None and operation != "sources":
        return {**result, "error": "query_note_requires_sources"}
    if operation == "sources" and isinstance(params, dict):
        from .source_query import normalize_source_query_parameters
        params = normalize_source_query_parameters(params)
    elif operation == "recall" and isinstance(params, dict) and params.get("target_scope") == "":
        params = {**params, "target_scope": "auto"}
    payload = {"operation": operation, "parameters": params}
    validator = request_validator()
    if not validator.is_valid(payload):
        return {
            **result,
            "error": "invalid_query_arguments",
            **_invalid_arguments_feedback(
                operation,
                params,
                range_batch_enabled=source_range_batch_offered(service, event=event),
            ),
        }
    raw_ctx = await service.identity.resolve_event_context(event)
    ctx = service._normalized_session_context(raw_ctx)
    if not service._scope_feature_enabled(ctx, "recall"):
        return {**result, "error": "scope_recall_disabled"}
    offered = getattr(event, "_memory_query_operations", None)
    if offered is not None and (offered[0] != service._reconstruction_budget_key(event, ctx) or operation not in offered[1]):
        return {**result, "error": "operation_not_offered"}
    if operation == "recall" and not service.config.bool("memory_tools.enable_recall_tool", True):
        return {**result, "error": "recall_tool_disabled"}
    if operation != "recall" and not service._memory_reconstruction_enabled(ctx):
        return {**result, "error": "query_progress_unavailable"}
    if _notes and query_note is not None:
        try:
            result["note_receipt"] = await query_notes.accept(service, event, ctx, query_note)
        except asyncio.CancelledError:
            raise
        except Exception:
            result["note_receipt"] = {"status": "unavailable", "error": "query_note_unavailable"}
    if operation != "status":
        context_token = _CONTEXT.set((service, event, raw_ctx, result))
        try:
            result["result"] = await getattr(service, "tool_" + operation)(event, **payload["parameters"])
            result["ok"] = bool(result["result"].get("ok"))
        except asyncio.CancelledError:
            raise
        except Exception:
            result["error"] = "query_failed"
        finally:
            _CONTEXT.reset(context_token)
    else:
        result["ok"] = True
    try:
        if _notes:
            result["progress"] = await progress(service, event, ctx, detail=operation == "status",
                notes=result["notes"], note_ids=note_ids, note_receipt=result["note_receipt"])
            query_notes.bound_display(result, detail=operation == "status")
        else:
            result["progress"] = await progress(service, event, ctx, detail=operation == "status")
    except asyncio.CancelledError:
        raise
    except Exception:
        # Preserve a valid tool result even when optional progress is unavailable.
        result["progress"] = {"state": "unavailable"}
        if _notes:
            result["notes"] = query_notes.unavailable_view()
    return result


async def execute_v3(service: Any, event: Any, operation: str = "status", parameters: Any = None,
                     *, _notes: bool = False, query_note: Any = None) -> dict[str, Any]:
    """Execute the request-local v3 envelope.

    v3 is an additive boundary for the semantic source-discovery owner.  It
    uses the same reconstruction state as v1/v2; the owner remains the only
    place that reserves a step, so wrapping it here cannot double-charge the
    turn.  Existing operations keep their existing owner implementations and
    result bodies.
    """
    allowed_operations = (*OPERATIONS_V3, "status")
    normalized_operation = operation if operation in allowed_operations else "status"
    result: dict[str, Any] = {
        "profile": PROFILE_V3,
        "ok": False,
        "operation": normalized_operation,
        "operation_id": None,
        "error": "",
        "result": None,
        "progress": {"state": "unavailable"},
    }
    if _notes:
        result.update(
            note_receipt={"status": "not_submitted"},
            notes=query_notes.unavailable_view(),
        )
        if not query_notes.enabled(service):
            return {**result, "error": "query_notes_disabled"}
    if not enabled(service) or service._closing or service._closed:
        return {**result, "error": "query_progress_unavailable"}

    params = {} if parameters is None else parameters
    note_ids = None
    if _notes and normalized_operation == "status":
        from jsonschema import Draft202012Validator
        status_validator = Draft202012Validator(query_notes.status_parameters())
        if not status_validator.is_valid(params):
            return {
                **result,
                "error": "invalid_query_arguments",
                **_invalid_arguments_feedback("status", params, status_with_notes=True),
            }
        note_ids, params = params.get("note_ids"), {}
    if _notes and query_note is not None and normalized_operation != "sources":
        return {**result, "error": "query_note_requires_sources"}
    if normalized_operation == "sources" and isinstance(params, dict):
        from .source_query import normalize_source_query_parameters
        params = normalize_source_query_parameters(params)
    elif normalized_operation == "recall" and isinstance(params, dict) and params.get("target_scope") == "":
        params = {**params, "target_scope": "auto"}
    payload = {"operation": operation, "parameters": params}
    validator_v3 = request_validator_v3()
    if not validator_v3.is_valid(payload):
        return {
            **result,
            "error": "invalid_query_arguments",
            **_invalid_arguments_feedback(
                operation,
                params,
                range_batch_enabled=source_range_batch_offered(service, event=event),
            ),
        }

    raw_ctx = await service.identity.resolve_event_context(event)
    ctx = service._normalized_session_context(raw_ctx)
    if not service._scope_feature_enabled(ctx, "recall"):
        return {**result, "error": "scope_recall_disabled"}
    if normalized_operation == "discover" and not _v3_binding_matches(service, event, ctx):
        return {**result, "error": "query_v3_unavailable"}
    offered = getattr(event, "_memory_query_operations", None)
    if offered is not None and (
        offered[0] != service._reconstruction_budget_key(event, ctx)
        or normalized_operation not in offered[1]
    ):
        return {**result, "error": "operation_not_offered"}
    if normalized_operation == "recall" and not service.config.bool("memory_tools.enable_recall_tool", True):
        return {**result, "error": "recall_tool_disabled"}
    if normalized_operation != "recall" and not service._memory_reconstruction_enabled(ctx):
        return {**result, "error": "query_progress_unavailable"}
    if _notes and query_note is not None:
        try:
            result["note_receipt"] = await query_notes.accept(service, event, ctx, query_note)
        except asyncio.CancelledError:
            raise
        except Exception:
            result["note_receipt"] = {"status": "unavailable", "error": "query_note_unavailable"}

    if normalized_operation != "status":
        context_token = _CONTEXT.set((service, event, raw_ctx, result))
        try:
            owner_name = (
                "tool_discover_sources"
                if normalized_operation == "discover"
                else "tool_" + normalized_operation
            )
            owner = getattr(service, owner_name, None)
            if owner is None:
                result["error"] = "query_v3_unavailable"
            else:
                owner_result = await owner(event, **payload["parameters"])
                from .source_query_v2 import SOURCE_QUERY_PROFILE_V2, is_batch_request
                batch_requested = normalized_operation == "sources" and is_batch_request(payload["parameters"])
                batch_valid = (isinstance(owner_result, dict)
                               and owner_result.get("profile") == SOURCE_QUERY_PROFILE_V2
                               and isinstance(owner_result.get("sources"), list)
                               and all(isinstance(owner_result.get(key), dict) for key in ("batch", "coverage", "usage"))
                               and isinstance(owner_result.get("ok"), bool)
                               and isinstance(owner_result.get("error"), str)
                               and owner_result.get("status") in {"batch", "partial", "empty", "rejected"})
                if ((normalized_operation == "discover" and not _source_discovery_result_valid(owner_result))
                        or (batch_requested and not batch_valid)):
                    # Do not invoke the owner again to repair a mismatched
                    # profile. The single invocation is already accounted for
                    # by track_query and its progress ledger.
                    result["error"] = "owner_profile_mismatch"
                else:
                    result["result"] = owner_result
                    result["ok"] = bool(owner_result.get("ok")) if isinstance(owner_result, dict) else False
                    if not isinstance(owner_result, dict):
                        result["error"] = "owner_result_invalid"
        except asyncio.CancelledError:
            raise
        except Exception:
            result["error"] = "query_failed"
        finally:
            _CONTEXT.reset(context_token)
    else:
        result["ok"] = True

    try:
        if _notes:
            result["progress"] = await progress(
                service, event, ctx, detail=normalized_operation == "status",
                notes=result["notes"], note_ids=note_ids, note_receipt=result["note_receipt"],
            )
            query_notes.bound_display(result, detail=normalized_operation == "status")
        else:
            result["progress"] = await progress(service, event, ctx, detail=normalized_operation == "status")
    except asyncio.CancelledError:
        raise
    except Exception:
        result["progress"] = {"state": "unavailable"}
        if _notes:
            result["notes"] = query_notes.unavailable_view()
    return result


def bind_query_tool_schema(manager: Any, module_path: str) -> bool:
    tool = manager.get_func(TOOL_NAME)
    if tool is None or tool.handler_module_path != module_path:
        return False
    tool.parameters = compact_tool_schema(request_schema(), strip_descriptions=True)
    source = manager.get_func("memory_companion_sources")
    if source is not None and source.handler_module_path == module_path:
        source.parameters = compact_tool_schema(source.parameters, strip_descriptions=True)
        source.parameters.get("properties", {}).pop("query_note", None)
        if "required" in source.parameters:
            source.parameters["required"] = [k for k in source.parameters["required"] if k != "query_note"]
    return True


def _handler_signature(tool: Any) -> inspect.Signature | None:
    handler = getattr(tool, "handler", None)
    if handler is None:
        return None
    try:
        return inspect.signature(inspect.unwrap(handler))
    except (TypeError, ValueError):
        return None


def bind_source_query_v2_schema(manager: Any, module_path: str) -> bool:
    from .source_query_v2 import SOURCE_QUERY_PROFILE_V2, request_schema as batch_schema
    source = manager.get_func("memory_companion_sources")
    signature = _handler_signature(source)
    if (source is None or getattr(source, "handler_module_path", None) != module_path
            or signature is None or not {"event", "action", "terms", "start_at", "end_at", "source_ref",
                                         "direction", "cursor", "limit", "excerpt_offset"}.issubset(signature.parameters)):
        return False
    try:
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(batch_schema())
        schema = _legacy_source_schema()
    except (OSError, ValueError, KeyError, ImportError):
        return False
    source.parameters = compact_tool_schema(schema, strip_descriptions=True)
    function = inspect.unwrap(source.handler)
    setattr(function, "_memory_source_query_profile", SOURCE_QUERY_PROFILE_V2)
    setattr(function, "_memory_source_query_module", module_path)
    return True


@lru_cache(maxsize=1)
def _legacy_source_schema() -> dict[str, Any]:
    root = Path(__file__).resolve().parents[1] / "docs/contracts/source-query/v1"
    schema = json.loads((root / "schemas/request.schema.json").read_text(encoding="utf-8"))
    return compact_tool_schema(schema, strip_descriptions=True)


def _marked_source_v2_handler(tool: Any) -> bool:
    from .source_query_v2 import SOURCE_QUERY_PROFILE_V2
    if tool is None or not getattr(tool, "active", True) or not getattr(tool, "handler_module_path", None):
        return False
    try:
        function = inspect.unwrap(tool.handler)
        signature = inspect.signature(function)
    except (AttributeError, TypeError, ValueError):
        return False
    return (getattr(function, "_memory_source_query_profile", None) == SOURCE_QUERY_PROFILE_V2
            and getattr(function, "_memory_source_query_module", None) == tool.handler_module_path
            and {"event", "action", "cursor", "start_at", "end_at"}.issubset(signature.parameters))


def bind_query_tool_v3_schema(manager: Any, module_path: str) -> bool:
    """Bind the request-local v3 schema and mark its native handlers.

    Registration is intentionally conservative.  A host tool without the
    expected handler signature is left untouched, which keeps v1/v2 projection
    and direct owner tools compatible with older AstrBot versions.
    """
    wrapper = manager.get_func(TOOL_NAME)
    discover = manager.get_func("memory_companion_discover_sources")
    if (
        wrapper is None
        or discover is None
        or getattr(wrapper, "handler_module_path", None) != module_path
        or getattr(discover, "handler_module_path", None) != module_path
    ):
        return False
    wrapper_signature = _handler_signature(wrapper)
    discover_signature = _handler_signature(discover)
    required_wrapper = {"event", "operation", "parameters"}
    required_discover = {"event", "query", "terms", "start_at", "end_at", "limit"}
    if (
        wrapper_signature is None
        or discover_signature is None
        or not required_wrapper.issubset(wrapper_signature.parameters)
        or not required_discover.issubset(discover_signature.parameters)
    ):
        return False
    try:
        schema = request_schema_v3()
        request_validator_v3()
    except (OSError, ValueError, KeyError, ImportError):
        return False
    wrapper.parameters = compact_tool_schema(schema, strip_descriptions=True)
    # Mark the unwrapped callables so request-local projection can prove that
    # the tool was registered by this plugin, rather than trusting a same-name
    # tool supplied by another extension.
    unwrap_wrapper = inspect.unwrap(getattr(wrapper, "handler"))
    unwrap_discover = inspect.unwrap(getattr(discover, "handler"))
    setattr(unwrap_wrapper, "_memory_query_session_profile", PROFILE_V3)
    setattr(unwrap_discover, "_memory_query_result_profile", SOURCE_DISCOVERY_PROFILE)
    setattr(unwrap_discover, "_memory_query_session_profile", PROFILE_V3)
    return True


def _marked_discovery_handler(tool: Any, module_path: str) -> bool:
    if (
        tool is None
        or not getattr(tool, "active", True)
        or getattr(tool, "handler_module_path", None) != module_path
    ):
        return False
    handler = getattr(tool, "handler", None)
    if handler is None:
        return False
    try:
        function = inspect.unwrap(handler)
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return False
    return (
        getattr(function, "_memory_query_result_profile", None) == SOURCE_DISCOVERY_PROFILE
        and {"event", "query", "terms", "start_at", "end_at", "limit"}.issubset(signature.parameters)
    )


def _source_discovery_config_enabled(service: Any) -> bool:
    """Pin tool discovery exposure to static config (never transient runtime/ctx state)."""
    explicit = service.config.get("memory_tools.enable_source_discovery", None)
    if isinstance(explicit, bool):
        return explicit
    return bool(service.config.bool("source_semantic.enabled", False))


def _discovery_available(service: Any, ctx: Any, tools: list[Any], wrapper: Any) -> bool:
    if not callable(getattr(service, "tool_discover_sources", None)):
        return False
    if not _source_discovery_config_enabled(service):
        return False
    if not service._memory_reconstruction_enabled(ctx):
        return False
    try:
        request_validator_v3()
    except (AttributeError, OSError, ValueError, KeyError, ImportError):
        return False
    module_path = getattr(wrapper, "handler_module_path", None)
    wrapper_handler = getattr(wrapper, "handler", None)
    if wrapper_handler is None:
        return False
    try:
        wrapper_function = inspect.unwrap(wrapper_handler)
    except (TypeError, ValueError):
        return False
    if getattr(wrapper_function, "_memory_query_session_profile", None) != PROFILE_V3:
        return False
    return _marked_discovery_handler(
        next((item for item in tools if getattr(item, "name", "") == "memory_companion_discover_sources"), None),
        module_path,
    )


_RANGE_BATCH_DESC = (
    " range_batch 按消息观察时间正序连续读 [start_at,end_at)，next_batch_cursor 仅传 cursor 续读；coverage 区分遍历与未证明范围。"
)
_QUERY_BASE_DESC = "查看本轮查询进度与有效续页（status 不检索、不总结，进度无需写入回复）。"
_QUERY_DISCOVER_DESC = (
    " discover 按语义索引找候选来源（非查全，时间按消息观察时间）；读原文用 memory_companion_sources。"
)
_QUERY_NOTES_DESC = " sources 可附 query_note 记简短理解，status 可用 note_ids 回看（细节以原文为准）。"


def _compile_sources_parameters(*, v2_enabled: bool, include_query_note: bool) -> dict[str, Any]:
    """Compile static ``memory_companion_sources`` JSON schema once per config state."""
    base = compact_tool_schema(_legacy_source_schema(), strip_descriptions=True)
    if v2_enabled:
        from .source_query_v2 import request_schema as batch_schema

        legacy = deepcopy(base)
        batch = {k: deepcopy(v) for k, v in batch_schema().items() if k not in {"$schema", "$id", "title"}}
        schema = compact_tool_schema(
            {
                "type": "object",
                "additionalProperties": False,
                "properties": deepcopy(legacy["properties"]),
                "anyOf": [legacy, batch],
            },
            strip_descriptions=True,
        )
        action_enum = schema.get("properties", {}).get("action", {}).get("enum")
        if isinstance(action_enum, list) and "range_batch" not in action_enum:
            action_enum.append("range_batch")
    else:
        schema = base
    props = schema.setdefault("properties", {})
    if include_query_note:
        note_schema = deepcopy(query_notes.schema("request")["properties"]["query_note"])
        query_notes.schema("result")
        props["query_note"] = note_schema
        for branch in schema.get("anyOf", []):
            branch.setdefault("properties", {})["query_note"] = deepcopy(note_schema)
        schema = compact_tool_schema(schema, strip_descriptions=True)
    else:
        props.pop("query_note", None)
        if "required" in schema:
            schema["required"] = [k for k in schema["required"] if k != "query_note"]
    return schema


def _compile_query_parameters(*, discover_available: bool, include_query_note: bool) -> dict[str, Any]:
    """Compile static ``memory_companion_query`` JSON schema once per config state."""
    params_prop = (
        compact_tool_schema(query_notes.status_parameters(), strip_descriptions=True)
        if include_query_note
        else {"type": "object", "additionalProperties": False, "properties": {}}
    )
    return compact_tool_schema(
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["status", "discover"] if discover_available else ["status"],
                    "default": "status",
                },
                "parameters": params_prop,
            },
        },
        strip_descriptions=True,
    )


def _compile_query_description(*, discover_available: bool, include_query_note: bool) -> str:
    desc = _QUERY_BASE_DESC
    if discover_available:
        desc += _QUERY_DISCOVER_DESC
    if include_query_note:
        desc += _QUERY_NOTES_DESC
    return desc


def _tool_schema_config_signature(service: Any) -> tuple[bool, bool, bool, bool, bool]:
    """Compute a deterministic config signature that drives static tool schema compilation."""
    config = getattr(service, "config", None)
    if config is None:
        return (False, False, False, False, False)
    return (
        bool(config.bool("memory_tools.enable_source_query_v2", False)),
        bool(query_notes.enabled(service)),
        bool(_source_discovery_config_enabled(service)),
        bool(enabled(service)),
        bool(
            config.bool("memory_reconstruction.enabled", True)
            and config.bool("memory_tools.enable_reconstruction_tool", True)
        ),
    )


def precompile_query_tool_schemas(service: Any) -> dict[str, Any]:
    """Precompile static ``memory_companion_sources`` & ``memory_companion_query`` schemas.

    Called on service init and lazily refreshed only when the relevant config
    signature changes, eliminating per-turn schema mutation/deep-copying and
    guaranteeing deterministic tool schema hashes for KV prefix caching.
    """
    sig = _tool_schema_config_signature(service)
    cached = getattr(service, "_compiled_query_tool_schemas", None)
    if isinstance(cached, dict) and cached.get("signature") == sig:
        return cached
    v2_cfg, notes_cfg, disc_cfg, _prog_cfg, _recon_cfg = sig
    notes_ready = False
    if notes_cfg:
        try:
            query_notes.schema("request")
            query_notes.schema("result")
            notes_ready = True
        except (OSError, ValueError, KeyError):
            notes_ready = False
    sources_schemas: dict[tuple[bool, bool], dict[str, Any]] = {}
    for v2_flag in ((False, True) if v2_cfg else (False,)):
        sources_schemas[(v2_flag, False)] = _compile_sources_parameters(
            v2_enabled=v2_flag, include_query_note=False
        )
        if notes_ready:
            sources_schemas[(v2_flag, True)] = _compile_sources_parameters(
                v2_enabled=v2_flag, include_query_note=True
            )
    query_schemas: dict[tuple[bool, bool], tuple[dict[str, Any], str]] = {}
    for disc_flag in (False, True):
        for note_flag in ((False, True) if notes_ready else (False,)):
            query_schemas[(disc_flag, note_flag)] = (
                _compile_query_parameters(
                    discover_available=disc_flag, include_query_note=note_flag
                ),
                _compile_query_description(
                    discover_available=disc_flag, include_query_note=note_flag
                ),
            )
    # Frozen static wire schemas keyed strictly by static plugin config so
    # memory_companion_query and memory_companion_sources NEVER mutate mid-session
    # due to per-turn runtime flags (eliminating foreground KV-cache busts).
    frozen_query_params, frozen_query_desc = query_schemas[(bool(disc_cfg), notes_ready)]
    frozen_sources_params = sources_schemas[(bool(v2_cfg), notes_ready)]
    frozen_sources_v1_params = sources_schemas[(False, notes_ready)]
    bundle = {
        "signature": sig,
        "notes_ready": notes_ready,
        "v2_cfg": bool(v2_cfg),
        "disc_cfg": bool(disc_cfg),
        "sources": sources_schemas,
        "query": query_schemas,
        "frozen_query": (frozen_query_params, frozen_query_desc),
        "frozen_sources_v2": frozen_sources_params,
        "frozen_sources_v1": frozen_sources_v1_params,
    }
    try:
        setattr(service, "_compiled_query_tool_schemas", bundle)
    except Exception:
        pass
    return bundle


def invalidate_query_tool_schemas(service: Any) -> None:
    """Force recompilation of precompiled query/source tool schemas on next use."""
    if hasattr(service, "_compiled_query_tool_schemas"):
        try:
            delattr(service, "_compiled_query_tool_schemas")
        except Exception:
            setattr(service, "_compiled_query_tool_schemas", None)


def offer_query_tool(service: Any, req: Any, ctx: Any, event: Any) -> None:
    """Keep familiar query tools; apply config-frozen static schemas without mid-session mutation."""
    toolset = getattr(req, "func_tool", None)
    tools = getattr(toolset, "tools", None)
    if not isinstance(tools, list):
        return
    ctx = service._normalized_session_context(ctx)
    if event is not None:
        event._memory_query_notes = None
        event._memory_query_v3 = False
        event._memory_query_v3_key = None
        event._memory_source_query_v2 = False
        event._memory_source_query_v2_key = None
    compiled = precompile_query_tool_schemas(service)
    recon_enabled = service._memory_reconstruction_enabled(ctx)
    v2_cfg = bool(compiled.get("v2_cfg", False))
    disc_cfg = bool(compiled.get("disc_cfg", False))
    v2_offered = bool(v2_cfg and recon_enabled)

    wrapper = next((t for t in tools if t.name == TOOL_NAME and getattr(t, "active", True)), None)
    wrapper_bound = (
        wrapper.parameters.get("properties", {}).get("operation", {}).get("enum", [])
        if wrapper is not None and isinstance(getattr(wrapper, "parameters", None), dict)
        else []
    )
    wrapper_active = (
        wrapper is not None
        and enabled(service)
        and recon_enabled
        and "status" in wrapper_bound
    )
    allowed: list[str] = []
    discover_available = False
    if wrapper_active:
        allowed = [
            op
            for op in OPERATIONS
            if any(
                t.name == "memory_companion_" + op
                and getattr(t, "active", True)
                and t.handler_module_path
                and t.handler_module_path == wrapper.handler_module_path
                for t in tools
            )
        ]
        if not service.config.bool("memory_tools.enable_recall_tool", True) and "recall" in allowed:
            allowed.remove("recall")
        discover_available = _discovery_available(service, ctx, tools, wrapper)
        if discover_available:
            allowed.append("discover")
        if not allowed:
            wrapper_active = False

    source_item = (
        next(
            (
                t
                for t in tools
                if t.name == "memory_companion_sources"
                and getattr(t, "active", True)
                and t.handler_module_path == wrapper.handler_module_path
            ),
            None,
        )
        if wrapper_active and wrapper is not None
        else None
    )
    notes_active = False
    if wrapper_active and compiled["notes_ready"] and source_item is not None:
        handler = getattr(source_item, "handler", None)
        if handler is not None and "query_note" in inspect.signature(inspect.unwrap(handler)).parameters:
            notes_active = True

    frozen_query_params, frozen_query_desc = compiled["frozen_query"]
    wrapper_v3_bound = False
    if wrapper is not None and disc_cfg:
        wh = getattr(wrapper, "handler", None)
        if wh is not None:
            try:
                wrapper_v3_bound = getattr(inspect.unwrap(wh), "_memory_query_session_profile", None) == PROFILE_V3
            except (TypeError, ValueError):
                wrapper_v3_bound = False
    if wrapper_active and not wrapper_v3_bound:
        frozen_query_params, frozen_query_desc = compiled["query"][(False, bool(compiled["notes_ready"] and notes_active))]
    elif wrapper_active:
        frozen_query_params, frozen_query_desc = compiled["query"][(True, bool(compiled["notes_ready"] and notes_active))]
    cleaned: list[Any] = []
    for item in tools:
        name = getattr(item, "name", "")
        if not wrapper_active and name in {TOOL_NAME, DISCOVER_TOOL_NAME}:
            continue
        if wrapper_active and not (disc_cfg and wrapper_v3_bound) and name == DISCOVER_TOOL_NAME:
            continue
        if name == "memory_companion_sources":
            is_v2_marked = _marked_source_v2_handler(item)
            if is_v2_marked:
                item = copy(item)
                # Static schema driven purely by static plugin config + active wrapper binding
                item.parameters = compiled["sources"][(v2_cfg, notes_active)]
                if v2_cfg:
                    if _RANGE_BATCH_DESC not in item.description:
                        item.description += _RANGE_BATCH_DESC
                elif isinstance(getattr(item, "description", None), str) and _RANGE_BATCH_DESC in item.description:
                    item.description = item.description.replace(_RANGE_BATCH_DESC, "")
                if v2_offered and event is not None:
                    event._memory_source_query_v2 = True
                    event._memory_source_query_v2_key = service._reconstruction_budget_key(event, ctx)
            elif notes_active:
                item = copy(item)
                item.parameters = compiled["sources"][(False, True)]
            elif isinstance(getattr(item, "parameters", None), dict) and "query_note" in (
                item.parameters.get("properties") or {}
            ):
                item = copy(item)
                item.parameters = compiled["sources"][(False, False)]
        elif wrapper_active and item is wrapper:
            item = copy(wrapper)
            # Frozen static superset schema & description (zero mid-session mutation)
            item.parameters = frozen_query_params
            item.description = frozen_query_desc
        cleaned.append(item)

    if len(cleaned) != len(tools) or any(old is not new for old, new in zip(tools, cleaned)):
        clone = copy(toolset)
        clone.tools = cleaned
        req.func_tool = clone

    if wrapper_active and event is not None:
        turn_key = service._reconstruction_budget_key(event, ctx)
        if notes_active:
            event._memory_query_notes = turn_key
        event._memory_query_operations = (turn_key, {"status", *allowed})
        if discover_available:
            event._memory_query_v3 = True
            event._memory_query_v3_key = turn_key
