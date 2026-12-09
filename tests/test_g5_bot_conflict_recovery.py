from __future__ import annotations

import importlib
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

capture_mod = importlib.import_module("astrbot_plugin_memory_companion.core.capture_runtime")
config_mod = importlib.import_module("astrbot_plugin_memory_companion.core.config")
identity_mod = importlib.import_module("astrbot_plugin_memory_companion.core.identity")
models_mod = importlib.import_module("astrbot_plugin_memory_companion.core.models")
service_mod = importlib.import_module("astrbot_plugin_memory_companion.core.service")
store_mod = importlib.import_module("astrbot_plugin_memory_companion.core.store")

CaptureRuntime = capture_mod.CaptureRuntime
ConfigView = config_mod.ConfigView
MemoryCompanionService = service_mod.MemoryCompanionService
MemoryStore = store_mod.MemoryStore
SessionContext = models_mod.SessionContext
is_synthetic_wakeup_event = identity_mod.is_synthetic_wakeup_event
json_dumps = models_mod.json_dumps
utc_now = models_mod.utc_now


class AgentWakeupEvent:
    """Simulates AstrBot 4.30.3 AgentWakeupEvent with real platform_meta + self_id='astrbot'."""

    event_kind = "agent_wakeup"

    def __init__(
        self,
        *,
        source: str = "cron",
        platform_name: str = "aiocqhttp",
        self_id: str = "astrbot",
        text: str = "<system_reminder>\n# CRON JOB CONTEXT\ncheck weather",
    ) -> None:
        self.source = source
        self.platform_meta = SimpleNamespace(name=platform_name, id="default")
        self.message_str = text
        self.message_obj = SimpleNamespace(
            self_id=self_id,
            message_id="wakeup-1",
            message=[],
            sender=SimpleNamespace(nickname="System", user_id="u1"),
            timestamp=1733550000,
        )

    def get_self_id(self) -> str:
        return self.message_obj.self_id

    def get_platform_name(self) -> str:
        return self.platform_meta.name

    def get_sender_name(self) -> str:
        return self.message_obj.sender.nickname


def test_is_synthetic_wakeup_event_blocks_430_wakeup_and_allows_real_user_chat() -> None:
    cron_wakeup = AgentWakeupEvent(source="cron", platform_name="aiocqhttp", self_id="astrbot")
    assert is_synthetic_wakeup_event(cron_wakeup, platform_name="aiocqhttp") is True

    bg_wakeup = AgentWakeupEvent(source="background_task", platform_name="aiocqhttp", self_id="astrbot")
    assert is_synthetic_wakeup_event(bg_wakeup, platform_name="aiocqhttp") is True

    legacy_cron = SimpleNamespace(platform_meta=SimpleNamespace(name="cron"), message_str="hi")
    assert is_synthetic_wakeup_event(legacy_cron, platform_name="cron") is True

    real_msg = SimpleNamespace(
        platform_meta=SimpleNamespace(name="aiocqhttp"),
        message_str="早上好，今天去哪玩",
        message_obj=SimpleNamespace(
            self_id="10001",
            sender=SimpleNamespace(nickname="小明"),
        ),
        get_self_id=lambda: "10001",
        get_sender_name=lambda: "小明",
    )
    assert is_synthetic_wakeup_event(real_msg, platform_name="aiocqhttp") is False


@pytest.mark.asyncio
async def test_all_five_capture_entries_ignore_430_agent_wakeup_event() -> None:
    svc = MemoryCompanionService.__new__(MemoryCompanionService)
    svc.config = ConfigView({})
    svc._closing = False
    svc._closed = False
    svc._last_retrieval_path_info = {"stale": True}
    svc.identity = SimpleNamespace(resolve_event_context=AsyncMock(side_effect=AssertionError("must not resolve")))
    svc._ensure_lifecycle_maintenance_dispatcher = lambda: None
    svc._ensure_wal_checkpoint_loop = lambda: None
    svc._ensure_acl_projection_reconcile_loop = lambda: None
    svc._private_companion_internal_generation_event = lambda _ev: False
    svc._p5_gate_enabled = lambda _name: False
    svc._scope_feature_enabled = lambda _ctx, _feat: True
    svc._append_cached_person_card_on_fallback = lambda _ctx, _req: (_ for _ in ()).throw(
        AssertionError("must not append person card on wakeup")
    )
    svc._apply_remember_tool_contract = lambda _req: None
    svc._apply_core_memory_tool_contract = lambda _req: None
    svc._apply_memory_context_static_contract = lambda _req: None
    svc._apply_static_recall_contract = lambda _req, _ctx, event=None: None
    svc._mark_request_static_prefix_applied = lambda _req, _v: None

    ev = AgentWakeupEvent(source="cron", platform_name="aiocqhttp", self_id="astrbot")
    req = SimpleNamespace(system_prompt="", contexts=[], extra_user_content_parts=[])
    resp = SimpleNamespace(role="assistant", completion_text="Task complete", tools_call_name=None, tools_call_extra_content=None)

    # 1) handle_llm_request
    await svc.handle_llm_request(ev, req)
    assert svc._last_retrieval_path_info == {"stale": True}  # returned immediately before touching state

    # 2) handle_group_message (observed message entry)
    await svc.handle_group_message(ev)

    # 3) handle_llm_response
    await svc.handle_llm_response(ev, resp)

    # 4) ensure_request_prefix_contracts_on_fallback
    svc.ensure_request_prefix_contracts_on_fallback(ev, req)

    # 5) CaptureRuntime.incoming
    runtime = CaptureRuntime.__new__(CaptureRuntime)
    runtime.service = svc
    runtime.source_capture_enabled = lambda: True
    receipt = await runtime.incoming(ev)
    assert receipt is None


def test_without_cron_transport_recovers_430_astrbot_pollution_but_rejects_multi_real_bots() -> None:
    svc = MemoryCompanionService.__new__(MemoryCompanionService)
    session_id = "default:FriendMessage:u1"

    # Case A: 4.30.3 synthetic astrbot row on REAL platform 'aiocqhttp' + real bot 'bot_real_1'
    events_polluted = [
        {
            "id": "t1",
            "session_id": session_id,
            "scope": "private",
            "event_type": "user_message",
            "subject_id": "u1",
            "object_id": "u1",
            "bot_id": "bot_real_1",
            "metadata": {
                "platform": "aiocqhttp",
                "bot_id": "bot_real_1",
                "owner_bot_id": "bot_real_1",
                "persona_id": "p1",
                "user_id": "u1",
            },
        },
        {
            "id": "t2",
            "session_id": session_id,
            "scope": "private",
            "event_type": "bot_response",
            "subject_id": "astrbot",
            "object_id": "u1",
            "bot_id": "astrbot",
            "metadata": {
                "platform": "aiocqhttp",  # NOT 'cron' in 4.30.3!
                "bot_id": "astrbot",
                "owner_bot_id": "astrbot",
                "persona_id": "p1",
                "user_id": "u1",
            },
        },
    ]
    ctx, reason = svc._summary_context_from_sources(session_id, "private", {}, events_polluted)
    assert reason == ""
    assert ctx is not None
    assert ctx.bot_id == "bot_real_1"
    assert ctx.platform == "aiocqhttp"

    # Case B: Two distinct real bots -> MUST remain fail-closed bot_conflict!
    events_two_bots = [
        events_polluted[0],
        {
            "id": "t3",
            "session_id": session_id,
            "scope": "private",
            "event_type": "user_message",
            "subject_id": "u1",
            "object_id": "u1",
            "bot_id": "bot_real_2",
            "metadata": {
                "platform": "aiocqhttp",
                "bot_id": "bot_real_2",
                "owner_bot_id": "bot_real_2",
                "persona_id": "p1",
                "user_id": "u1",
            },
        },
    ]
    ctx2, reason2 = svc._summary_context_from_sources(session_id, "private", {}, events_two_bots)
    assert ctx2 is None
    assert reason2 == "bot_conflict"


@pytest.mark.asyncio
async def test_unsummarized_timeline_window_splits_multi_real_bot_runs_without_cross_bot_mixing(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path / "split.db")
    store.initialize()
    try:
        sid = "default:FriendMessage:u1"
        rows = [
            ("t1", "bot_old", "2026-12-07T08:00:00+00:00", "旧号消息 1"),
            ("t2", "bot_old", "2026-12-07T08:01:00+00:00", "旧号消息 2"),
            ("t3", "bot_new", "2026-12-07T09:00:00+00:00", "新号消息 1"),
            ("t4", "bot_new", "2026-12-07T09:01:00+00:00", "新号消息 2"),
        ]
        with store._lock:
            for tid, bid, ts, text in rows:
                store._conn.execute(
                    """
                    INSERT INTO timeline(
                        id, event_type, session_id, scope, subject_id, object_id, bot_id, content,
                        occurred_at, created_at, summarized_at, metadata
                    ) VALUES(?, 'user_message', ?, 'private', 'u1', 'u1', ?, ?, ?, ?, '', ?)
                    """,
                    (
                        tid,
                        sid,
                        bid,
                        text,
                        ts,
                        ts,
                        json_dumps({"platform": "aiocqhttp", "bot_id": bid, "owner_bot_id": bid, "persona_id": "p1", "user_id": "u1"}),
                    ),
                )
            store._conn.commit()

        win1 = await store.unsummarized_timeline_window(session_id=sid, scope="private", limit=40)
        assert [r["id"] for r in win1["rows"]] == ["t1", "t2"]
        assert {r["bot_id"] for r in win1["rows"]} == {"bot_old"}

        # Mark first run summarized -> second run cleanly yields bot_new!
        await store.mark_timeline_summarized(["t1", "t2"])
        win2 = await store.unsummarized_timeline_window(session_id=sid, scope="private", limit=40)
        assert [r["id"] for r in win2["rows"]] == ["t3", "t4"]
        assert {r["bot_id"] for r in win2["rows"]} == {"bot_new"}
    finally:
        store.close()


@pytest.mark.asyncio
async def test_unassigned_conflict_signature_persists_and_dedupes_warnings_across_restarts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = MemoryStore(tmp_path / "dedupe.db")
    store.initialize()
    try:
        sid = "default:FriendMessage:u9"
        rows = [{"id": "t1"}, {"id": "t2"}]
        caplog.set_level(logging.WARNING)

        # Simulate 3 fresh service restarts hitting the same unresolved conflict window
        for _restart in range(3):
            svc = MemoryCompanionService.__new__(MemoryCompanionService)
            svc.store = store
            for _poll in range(4):
                await svc._record_unassigned_identity_conflict(
                    session_id=sid,
                    scope="private",
                    reason="bot_conflict",
                    window_rows=rows,
                    retry_delay=3600,
                )

        warning_msgs = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING and "摘要恢复因身份校验失败而跳过" in rec.getMessage()
        ]
        assert len(warning_msgs) == 1, f"Expected <=1 WARNING across 12 polls / 3 restarts, got {len(warning_msgs)}"
        assert "健康诊所" in warning_msgs[0]

        persisted = await store.get_summary_failure(sid)
        assert persisted is not None
        assert persisted["last_error"] == "bot_conflict"
        assert persisted["metadata"]["conflict_signature"]
    finally:
        store.close()
