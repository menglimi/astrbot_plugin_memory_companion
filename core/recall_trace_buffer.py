"""In-memory ring buffer for auto-recall & agentic tool recall traces + /mcomp trace CLI.

Records compact, privacy-preserving trace entries (SHA-256 query hash + bounded
preview, route timings, EVT gate score, selected/blocked counts, and
interrupted-stage timeout/error diagnostics) with O(1) append overhead.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field
import hashlib
import threading
from typing import Any

from .models import clean_text, new_id, utc_now


@dataclass(slots=True)
class RecallTraceEntry:
    trace_id: str
    kind: str  # "auto_recall" | "tool_recall" | "tool_navigate" | "image_search"
    session_id: str
    scope: str
    query_sha256: str
    query_preview: str = ""
    created_at: str = ""
    selected_count: int = 0
    blocked_count: int = 0
    selected_ids: list[str] = field(default_factory=list)
    stage_timings_ms: dict[str, float] = field(default_factory=dict)
    evt_gate: dict[str, Any] = field(default_factory=dict)
    interrupted_stage: str = ""
    timeout_s: float = 0.0
    error_type: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        from .panel_diagnostics_api import enrich_trace_entry_payload

        return enrich_trace_entry_payload(
            {
                "trace_id": self.trace_id,
                "kind": self.kind,
                "session_id": self.session_id,
                "scope": self.scope,
                "query_sha256": self.query_sha256,
                "query_preview": self.query_preview,
                "created_at": self.created_at,
                "selected_count": self.selected_count,
                "blocked_count": self.blocked_count,
                "selected_ids": list(self.selected_ids),
                "stage_timings_ms": dict(self.stage_timings_ms),
                "evt_gate": dict(self.evt_gate),
                "interrupted_stage": self.interrupted_stage,
                "timeout_s": round(float(self.timeout_s), 3),
                "error_type": self.error_type,
                "extra": dict(self.extra),
            }
        )


class RecallTraceRingBuffer:
    """Thread-safe bounded ring buffer capturing recent recall & tool traces."""

    def __init__(self, *, maxlen: int = 128) -> None:
        self._maxlen = max(8, int(maxlen))
        self._lock = threading.Lock()
        self._entries: deque[RecallTraceEntry] = deque(maxlen=self._maxlen)
        self._by_id: dict[str, RecallTraceEntry] = {}

    def record(
        self,
        *,
        kind: str,
        session_id: str,
        scope: str,
        query: str,
        selected_ids: list[str] | tuple[str, ...] = (),
        blocked_count: int = 0,
        stage_timings_ms: dict[str, Any] | None = None,
        evt_gate: dict[str, Any] | None = None,
        interrupted_stage: str = "",
        timeout_s: float = 0.0,
        error_type: str = "",
        include_preview: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> RecallTraceEntry:
        q_clean = clean_text(query, 400)
        q_hash = hashlib.sha256(q_clean.encode("utf-8", errors="replace")).hexdigest()[:16]
        tid = new_id("trc")
        timings: dict[str, float] = {}
        for k, v in (stage_timings_ms or {}).items():
            try:
                timings[str(k)] = round(float(v), 2)
            except (TypeError, ValueError):
                continue
        ids = [clean_text(mid, 120) for mid in (selected_ids or ()) if clean_text(mid, 120)][:16]
        entry = RecallTraceEntry(
            trace_id=tid,
            kind=clean_text(kind, 32) or "auto_recall",
            session_id=clean_text(session_id, 200),
            scope=clean_text(scope, 32),
            query_sha256=q_hash,
            query_preview=clean_text(q_clean, 48) if include_preview else "",
            created_at=utc_now(),
            selected_count=len(ids),
            blocked_count=max(0, int(blocked_count or 0)),
            selected_ids=ids,
            stage_timings_ms=timings,
            evt_gate=dict(evt_gate or {}),
            interrupted_stage=clean_text(interrupted_stage, 64),
            timeout_s=max(0.0, float(timeout_s or 0.0)),
            error_type=clean_text(error_type, 80),
            extra=dict(extra or {}),
        )
        with self._lock:
            if len(self._entries) == self._maxlen:
                evicted = self._entries[0]
                self._by_id.pop(evicted.trace_id, None)
            self._entries.append(entry)
            self._by_id[tid] = entry
        return entry

    def get(self, trace_id: str) -> RecallTraceEntry | None:
        tid = clean_text(trace_id, 80)
        if not tid:
            return None
        with self._lock:
            return self._by_id.get(tid)

    def recent(self, *, session_id: str = "", limit: int = 10) -> list[RecallTraceEntry]:
        sid = clean_text(session_id, 200)
        cap = max(1, min(self._maxlen, int(limit or 10)))
        with self._lock:
            items = list(reversed(self._entries))
        if sid:
            items = [e for e in items if e.session_id == sid]
        return items[:cap]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._by_id.clear()


_SUPPRESS_AUTO_RECALL_TRACE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mc_suppress_auto_recall_trace",
    default=False,
)
_SLOT_SEARCH_OUTCOME_SINK: contextvars.ContextVar[list[Any] | None] = contextvars.ContextVar(
    "mc_slot_search_outcome_sink",
    default=None,
)


@contextmanager
def suppress_auto_recall_trace():
    """Coroutine-local guard preventing inner auto_recall trace during tool_recall."""
    token = _SUPPRESS_AUTO_RECALL_TRACE.set(True)
    try:
        yield
    finally:
        _SUPPRESS_AUTO_RECALL_TRACE.reset(token)


def is_auto_recall_trace_suppressed() -> bool:
    return bool(_SUPPRESS_AUTO_RECALL_TRACE.get())


@contextmanager
def capture_slot_search_outcome():
    """Coroutine-local sink capturing per-call SlotSearchOutcome without shared state."""
    sink: list[Any] = []
    token = _SLOT_SEARCH_OUTCOME_SINK.set(sink)
    try:
        yield sink
    finally:
        _SLOT_SEARCH_OUTCOME_SINK.reset(token)


def publish_slot_search_outcome(outcome: Any) -> None:
    sink = _SLOT_SEARCH_OUTCOME_SINK.get()
    if sink is not None:
        sink.append(outcome)


def get_service_trace_buffer(service: Any) -> RecallTraceRingBuffer:
    buf = service.__dict__.get("_recall_trace_buffer")
    if not isinstance(buf, RecallTraceRingBuffer):
        buf = RecallTraceRingBuffer()
        service._recall_trace_buffer = buf
    return buf


def format_trace_for_cli(
    buf: RecallTraceRingBuffer,
    *,
    trace_id: str = "",
    session_id: str = "",
    is_admin: bool = False,
) -> str:
    """Format latest recall traces or a specific trace ID for ``/mcomp trace [id]``.

    Security boundary:
      - Non-admin ``MEMBER`` callers may ONLY inspect traces whose ``session_id``
        strictly matches their own current ``session_id`` (fail-closed when
        ``session_id`` is empty; never falls back to global traces across other
        sessions and never exposes cross-session ``trace_id`` lookups).
      - Verified ``ADMIN`` callers may inspect any ``trace_id`` and fall back to
        recent global traces when the current session has none.
    """
    current_sid = clean_text(session_id, 200)
    tid = clean_text(trace_id, 80)
    if tid:
        entry = buf.get(tid)
        if entry is None:
            return f"未找到追踪记录：{tid}"
        if not is_admin and (not current_sid or entry.session_id != current_sid):
            return f"未找到追踪记录：{tid}"
        timings = ", ".join(f"{k}={v}ms" for k, v in entry.stage_timings_ms.items()) or "-"
        lines = [
            f"召回追踪详情：{entry.trace_id}",
            f"类型：{entry.kind}｜范围：{entry.scope}｜时间：{entry.created_at}",
            f"查询指纹：{entry.query_sha256}" + (f"（{entry.query_preview}）" if entry.query_preview else ""),
            f"结果：选中 {entry.selected_count} 条，过滤 {entry.blocked_count} 条",
            f"阶段耗时：{timings}",
        ]
        if entry.evt_gate:
            lines.append(
                f"EVT 门控：allow={entry.evt_gate.get('allow')} reason={entry.evt_gate.get('reason', '-')}"
            )
        if entry.interrupted_stage or entry.error_type:
            lines.append(
                f"中断诊断：stage={entry.interrupted_stage or '-'} timeout={entry.timeout_s}s error={entry.error_type or '-'}"
            )
        if entry.selected_ids:
            lines.append("命中 ID：" + ", ".join(entry.selected_ids[:8]))
        return "\n".join(lines)

    entries = buf.recent(session_id=current_sid, limit=6) if current_sid else []
    global_fallback = False
    if not entries and is_admin:
        entries = buf.recent(limit=6)
        global_fallback = bool(entries)
    if not entries:
        return "当前会话还没有召回追踪记录（触发对话回忆或工具检索后可用 /mcomp trace [id] 查看）。"
    scope_note = "全局 · 管理员视角，" if global_fallback else "当前会话，"
    lines = [f"最近召回追踪（{scope_note}{len(entries)} 条，查看详情用 /mcomp trace <id>）："]
    for item in entries:
        total_ms = item.stage_timings_ms.get("total_ms", "-")
        err_tag = f"｜中断:{item.interrupted_stage or item.error_type}" if (item.interrupted_stage or item.error_type) else ""
        lines.append(
            f"- {item.trace_id}｜{item.kind}｜hit={item.selected_count}/blk={item.blocked_count}｜{total_ms}ms{err_tag}"
        )
    return "\n".join(lines)
