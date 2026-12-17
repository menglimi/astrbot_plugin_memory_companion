from __future__ import annotations

import asyncio
import importlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

capture_mod = importlib.import_module("astrbot_plugin_memory_companion.core.capture_runtime")
models_mod = importlib.import_module("astrbot_plugin_memory_companion.core.models")
service_mod = importlib.import_module("astrbot_plugin_memory_companion.core.service")

CaptureRuntime = capture_mod.CaptureRuntime
INCOMING_CAPTURE_RECEIPT_ATTR = capture_mod.INCOMING_CAPTURE_RECEIPT_ATTR
LEGACY_CAPTURE_RECEIPT_ATTR = capture_mod.LEGACY_CAPTURE_RECEIPT_ATTR
OUTGOING_CAPTURE_RECEIPT_ATTR = capture_mod.OUTGOING_CAPTURE_RECEIPT_ATTR
OUTGOING_SEGMENTS_EXTRA_KEY = capture_mod.OUTGOING_SEGMENTS_EXTRA_KEY
extract_outgoing_capture_segments = capture_mod.extract_outgoing_capture_segments
get_incoming_capture_receipt = capture_mod.get_incoming_capture_receipt
has_outgoing_capture_receipt = capture_mod.has_outgoing_capture_receipt
set_outgoing_capture_receipt = capture_mod.set_outgoing_capture_receipt
MemoryCompanionService = service_mod.MemoryCompanionService
SessionContext = models_mod.SessionContext
json_loads = models_mod.json_loads


class _Plain:
    def __init__(self, text: str) -> None:
        self.text = text


_Plain.__name__ = "Plain"


class _FakeEvent:
    def __init__(
        self,
        *,
        session_id: str,
        message_id: str,
        message_text: str,
        scope: str = "group",
        platform: str = "aiocqhttp",
        user_id: str = "u_c",
        user_name: str = "用户C",
        group_id: str = "g_100",
        group_name: str = "测试群",
        bot_id: str = "bot_1",
        extras: dict | None = None,
    ) -> None:
        self.unified_msg_origin = session_id
        self.message_str = message_text
        self.extra = dict(extras or {})
        self.session_id = session_id
        self.platform_meta = SimpleNamespace(name=platform, id=platform)
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            message=[_Plain(message_text)],
            timestamp=datetime.now(timezone.utc).timestamp(),
            self_id=bot_id,
            group_id=group_id if scope == "group" else "",
            sender=SimpleNamespace(user_id=user_id, nickname=user_name),
        )
        self._scope = scope
        self._user_id = user_id
        self._user_name = user_name
        self._group_id = group_id
        self._group_name = group_name
        self._bot_id = bot_id
        self._platform = platform

    def get_extra(self, key: str, default=None):
        return self.extra.get(key, default)

    def get_sender_id(self) -> str:
        return self._user_id

    def get_sender_name(self) -> str:
        return self._user_name

    def get_group_id(self) -> str:
        return self._group_id if self._scope == "group" else ""

    def get_self_id(self) -> str:
        return self._bot_id

    def get_platform_name(self) -> str:
        return self._platform


class _FakeProviderRequest:
    def __init__(self, prompt: str = "", contexts: list | None = None) -> None:
        self.prompt = prompt
        self.system_prompt = ""
        self.contexts = list(contexts or [])


class _FakeLLMResponse:
    def __init__(self, text: str, *, role: str = "assistant") -> None:
        self.role = role
        self.completion_text = text
        self.tools_call_name = None
        self.tools_call_extra_content = None


def _make_service(tmp_path: Path, *, with_capture_runtime: bool = True) -> MemoryCompanionService:
    service = MemoryCompanionService(
        context=None,
        config={
            "memory_capture": {
                "enabled": True,
                "capture_user_messages": True,
                "capture_bot_responses": True,
                "reliable_sources_enabled": with_capture_runtime,
                "source_capture_enabled": with_capture_runtime,
            },
            "memory_summary": {"enabled": False},
        },
        plugin_root=ROOT,
        data_dir=tmp_path,
    )
    service._background_grace_seconds = 0
    if with_capture_runtime:
        service.capture = CaptureRuntime(service)
        service.capture.set_source_capture_enabled(True, actor="test")
    return service


def _bind_event_ctx(service: MemoryCompanionService, event: _FakeEvent) -> SessionContext:
    ctx = SessionContext(
        session_id=event.unified_msg_origin,
        scope=event._scope,
        platform=event._platform,
        user_id=event._user_id,
        user_name=event._user_name,
        group_id=event._group_id if event._scope == "group" else "",
        group_name=event._group_name if event._scope == "group" else "",
        bot_id=event._bot_id,
        persona_id="persona_1",
        message_id=event.message_obj.message_id,
        message_text=event.message_str,
    )

    async def _resolve(_ev, **_kwargs):
        return ctx

    service.identity.resolve_event_context = _resolve
    return ctx


async def _flush_bg(service: MemoryCompanionService) -> None:
    daemon_attrs = (
        "_wal_checkpoint_task",
        "_acl_reconcile_task",
        "_lifecycle_task",
        "_portrait_dispatch_task",
        "_summary_recovery_task",
    )
    for _ in range(5):
        daemon_tasks = {getattr(service, attr, None) for attr in daemon_attrs}
        capture_obj = getattr(service, "capture", None)
        if capture_obj is not None:
            daemon_tasks.add(getattr(capture_obj, "task", None))
        pending = [
            task
            for task in list(getattr(service, "_background_tasks", set()) or ())
            if not task.done()
            and task not in daemon_tasks
            and "capture-async" in (task.get_name() or "")
        ]
        if not pending:
            await asyncio.sleep(0)
            break
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_dod1_group_at_text_turn_captures_both_user_and_bot_response_with_capture_runtime(
    tmp_path: Path,
) -> None:
    """DoD 1: on_llm_request incoming capture receipt must NOT block handle_llm_response."""
    service = _make_service(tmp_path, with_capture_runtime=True)
    try:
        ev = _FakeEvent(
            session_id="aiocqhttp:GroupMessage:g_100",
            message_id="msg-group-1",
            message_text="你会弹李斯特的钟吗？",
            user_id="u_b",
            user_name="用户B",
            group_id="g_100",
        )
        ctx = _bind_event_ctx(service, ev)

        await service.handle_llm_request(ev, _FakeProviderRequest(prompt=ev.message_str))
        await _flush_bg(service)

        incoming_receipt = getattr(ev, INCOMING_CAPTURE_RECEIPT_ATTR, None)
        assert isinstance(incoming_receipt, dict)
        assert incoming_receipt.get("status") == "committed"
        # Backward-compat mirror stays intact for legacy incoming readers (e.g., role_input_sources).
        assert getattr(ev, LEGACY_CAPTURE_RECEIPT_ATTR, None) is incoming_receipt
        assert get_incoming_capture_receipt(ev) is incoming_receipt
        assert has_outgoing_capture_receipt(ev) is False

        await service.handle_llm_response(ev, _FakeLLMResponse("李斯特的《钟》当然会弹。"))
        await _flush_bg(service)

        rows = await service.store.recent_timeline(
            limit=10,
            scope="group",
            session_id=ctx.session_id,
            entity_id=ctx.group_id,
        )
        by_type = {row["event_type"]: row for row in rows}
        assert set(by_type) == {"user_message", "bot_response"}
        assert "李斯特的钟" in by_type["user_message"]["content"]
        assert by_type["bot_response"]["content"] == "李斯特的《钟》当然会弹。"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_dod2_explicit_and_legacy_outgoing_receipts_skip_without_duplicate(
    tmp_path: Path,
) -> None:
    """DoD 2: explicit _memory_outgoing_capture_receipt and legacy delivery owners prevent duplicates."""
    service = _make_service(tmp_path, with_capture_runtime=True)
    try:
        # Case A: explicit attribute on event after incoming capture
        ev_a = _FakeEvent(
            session_id="aiocqhttp:GroupMessage:g_200",
            message_id="msg-a",
            message_text="测试显式出站回执属性",
            group_id="g_200",
        )
        _bind_event_ctx(service, ev_a)
        await service.capture.incoming(ev_a)
        set_outgoing_capture_receipt(ev_a, {"status": "committed", "operation": "out-attr-1"})
        assert has_outgoing_capture_receipt(ev_a) is True
        await service.handle_llm_response(ev_a, _FakeLLMResponse("不应重复写入A。"))

        # Case B: explicit key inside event.extra after incoming capture
        ev_b = _FakeEvent(
            session_id="aiocqhttp:GroupMessage:g_200",
            message_id="msg-b",
            message_text="测试extra出站回执",
            group_id="g_200",
            extras={OUTGOING_CAPTURE_RECEIPT_ATTR: {"status": "committed", "operation": "out-extra-1"}},
        )
        _bind_event_ctx(service, ev_b)
        await service.capture.incoming(ev_b)
        assert has_outgoing_capture_receipt(ev_b) is True
        await service.handle_llm_response(ev_b, _FakeLLMResponse("不应重复写入B。"))

        # Case C: legacy external delivery owner overwrites _memory_capture_receipt after incoming()
        ev_c = _FakeEvent(
            session_id="aiocqhttp:GroupMessage:g_200",
            message_id="msg-c",
            message_text="测试旧版覆盖回执",
            group_id="g_200",
        )
        _bind_event_ctx(service, ev_c)
        await service.capture.incoming(ev_c)
        setattr(ev_c, LEGACY_CAPTURE_RECEIPT_ATTR, {"status": "committed", "operation": "legacy-out-c"})
        assert has_outgoing_capture_receipt(ev_c) is True
        await service.handle_llm_response(ev_c, _FakeLLMResponse("不应重复写入C。"))

        # Case D: legacy external delivery owner sets _memory_capture_receipt without incoming()
        ev_d = _FakeEvent(
            session_id="aiocqhttp:GroupMessage:g_200",
            message_id="msg-d",
            message_text="测试无入站旧版出站回执",
            group_id="g_200",
        )
        _bind_event_ctx(service, ev_d)
        setattr(ev_d, LEGACY_CAPTURE_RECEIPT_ATTR, {"status": "committed", "operation": "legacy-out-d"})
        assert has_outgoing_capture_receipt(ev_d) is True
        await service.handle_llm_response(ev_d, _FakeLLMResponse("不应重复写入D。"))

        # Case E: CaptureRuntime.submit(..., direction='outgoing', event=...) stamps outgoing receipt
        ev_e = _FakeEvent(
            session_id="aiocqhttp:GroupMessage:g_200",
            message_id="msg-e",
            message_text="测试submit出站",
            group_id="g_200",
        )
        ctx_e = _bind_event_ctx(service, ev_e)
        await service.capture.incoming(ev_e, ctx_e)
        out_identity = service.capture.identity(ctx_e, direction="outgoing", message="delivery:t-e")
        now_iso = datetime.now(timezone.utc).isoformat()
        sub_res = await service.capture.submit(
            out_identity,
            {
                "body": "由投递方提交的正文。",
                "media": [],
                "source_message_at": now_iso,
                "observed_at": now_iso,
                "evidence": "platform_accepted",
            },
            event=ev_e,
        )
        assert sub_res["status"] == "committed"
        assert getattr(ev_e, OUTGOING_CAPTURE_RECEIPT_ATTR, None) == sub_res
        await service.handle_llm_response(ev_e, _FakeLLMResponse("由投递方提交的正文。"))

        rows = await service.store.recent_timeline(
            limit=30,
            scope="group",
            session_id="aiocqhttp:GroupMessage:g_200",
            entity_id="g_200",
        )
        bot_rows = [r for r in rows if r["event_type"] == "bot_response"]
        # Only Case E's single submit() row exists; none of A/B/C/D/E double-wrote via handle_llm_response.
        assert [r["content"] for r in bot_rows] == ["由投递方提交的正文。"]
    finally:
        service.close()


@pytest.mark.asyncio
async def test_short_window_10s_idempotent_dedupe_prevents_double_write_and_allows_after_ttl(
    tmp_path: Path,
) -> None:
    """10s (session_id, role='assistant', normalized_text) guard blocks races and cross-path double writes."""
    service = _make_service(tmp_path, with_capture_runtime=True)
    try:
        sid = "aiocqhttp:FriendMessage:u_1"
        ev1 = _FakeEvent(
            session_id=sid,
            message_id="m-1",
            message_text="在吗",
            scope="private",
            user_id="u_1",
            user_name="小明",
            group_id="",
        )
        ev2 = _FakeEvent(
            session_id=sid,
            message_id="m-2",
            message_text="在吗",
            scope="private",
            user_id="u_1",
            user_name="小明",
            group_id="",
        )
        ctx = _bind_event_ctx(service, ev1)

        # Simultaneous concurrent calls with different message_ids and whitespace variants -> 1 row only
        await asyncio.gather(
            service.handle_llm_response(ev1, _FakeLLMResponse("我在，  马上来！")),
            service.handle_llm_response(ev2, _FakeLLMResponse("我在， 马上来！")),
        )
        rows = await service.store.recent_timeline(limit=10, scope="private", session_id=sid, entity_id=ctx.user_id)
        bot_rows = [r for r in rows if r["event_type"] == "bot_response"]
        assert len(bot_rows) == 1

        # Cross-path: an external delivery wrote via record_visible_turn 5 seconds ago (no receipt on event).
        five_sec_ago = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        await service.record_visible_turn(
            role="assistant",
            content="已经帮你想好方案了。",
            scope="private",
            session_id=sid,
            platform="aiocqhttp",
            user_id="u_1",
            message_id="bridge-99",
            metadata={"bot_id": "bot_1", "persona_id": "persona_1"},
            occurred_at=five_sec_ago,
        )
        # Even if in-memory cache were cleared (e.g., process restart), 10s DB window still blocks double write.
        service._recent_outgoing_dedupe.clear()
        ev3 = _FakeEvent(
            session_id=sid,
            message_id="m-3",
            message_text="嗯",
            scope="private",
            user_id="u_1",
            user_name="小明",
            group_id="",
        )
        _bind_event_ctx(service, ev3)
        await service.handle_llm_response(ev3, _FakeLLMResponse("已经帮你想好方案了。"))
        rows_after = await service.store.recent_timeline(limit=10, scope="private", session_id=sid, entity_id=ctx.user_id)
        matching = [r for r in rows_after if r["event_type"] == "bot_response" and r["content"] == "已经帮你想好方案了。"]
        assert len(matching) == 1

        # Beyond 10s TTL (both monotonic cache & DB timestamp > 10s old) -> genuine repeat is allowed.
        twenty_sec_ago = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()
        with service.store._lock:
            service.store._conn.execute(
                "UPDATE timeline SET occurred_at=?, created_at=? WHERE session_id=? AND content=?",
                (twenty_sec_ago, twenty_sec_ago, sid, "已经帮你想好方案了。"),
            )
            service.store._conn.commit()
        service._recent_outgoing_dedupe.clear()
        ev4 = _FakeEvent(
            session_id=sid,
            message_id="m-4",
            message_text="再来一次",
            scope="private",
            user_id="u_1",
            user_name="小明",
            group_id="",
        )
        _bind_event_ctx(service, ev4)
        await service.handle_llm_response(ev4, _FakeLLMResponse("已经帮你想好方案了。"))
        rows_final = await service.store.recent_timeline(limit=10, scope="private", session_id=sid, entity_id=ctx.user_id)
        matching_final = [r for r in rows_final if r["event_type"] == "bot_response" and r["content"] == "已经帮你想好方案了。"]
        assert len(matching_final) == 2
    finally:
        service.close()


@pytest.mark.asyncio
async def test_multitarget_outgoing_segments_attributes_each_recipient_and_passes_summary_context(
    tmp_path: Path,
) -> None:
    """Multi-target group segments via neutral event.extra._memory_outgoing_segments attribute B/A/D cleanly."""
    service = _make_service(tmp_path, with_capture_runtime=True)
    try:
        sid = "aiocqhttp:GroupMessage:g_300"
        ev_c = _FakeEvent(
            session_id=sid,
            message_id="M_C",
            message_text="既然你回复的是他，那我就继续吃了",
            scope="group",
            user_id="U_C",
            user_name="用户C",
            group_id="g_300",
            extras={
                OUTGOING_SEGMENTS_EXTRA_KEY: [
                    {"target_sender_id": "U_B", "quote_msg_id": "M_B", "text": "李斯特的《钟》当然会弹。"},
                    {"target_sender_id": "U_A", "quote_msg_id": "M_A", "text": "拉赫玛尼诺夫第三协奏曲更耗神。"},
                    {"target_sender_id": "U_D", "quote_msg_id": "M_D", "text": "《白色相簿2》我当然没玩过。"},
                ]
            },
        )
        ctx = _bind_event_ctx(service, ev_c)

        # Simulate incoming capture on triggering event ev_c first
        await service.handle_llm_request(ev_c, _FakeProviderRequest(prompt=ev_c.message_str))
        await _flush_bg(service)

        await service.handle_llm_response(ev_c, _FakeLLMResponse("fallback raw text not used when segments exist"))
        # Replay must be strictly idempotent (0 duplicates)
        await service.handle_llm_response(ev_c, _FakeLLMResponse("fallback raw text not used when segments exist"))
        await _flush_bg(service)

        rows = await service.store.recent_timeline(limit=20, scope="group", session_id=sid, entity_id="g_300")
        bot_rows = [r for r in rows if r["event_type"] == "bot_response"]
        bot_rows.sort(key=lambda r: (r["occurred_at"], r["id"]))
        assert len(bot_rows) == 3

        expected = [
            ("U_B", "M_B", "李斯特的《钟》当然会弹。"),
            ("U_A", "M_A", "拉赫玛尼诺夫第三协奏曲更耗神。"),
            ("U_D", "M_D", "《白色相簿2》我当然没玩过。"),
        ]
        for idx, (row, (exp_uid, exp_mid, exp_text)) in enumerate(zip(bot_rows, expected)):
            assert row["object_id"] == "g_300"
            assert row["content"] == exp_text
            meta = json_loads(row["metadata"], {})
            assert meta["participant_user_id"] == exp_uid
            # Triggering speaker C's nickname MUST NOT leak onto B/A/D segments
            assert meta["participant_user_name"] == ""
            assert meta["reply_to_user_id"] == exp_uid
            assert meta["reply_to_message_id"] == exp_mid
            assert meta["message_id"] == f"M_C#seg:{idx}"
            assert meta["multi_target_reply"] is True
            assert meta["reply_segment_index"] == idx
            assert meta["reply_segment_count"] == 3

        # Summarizer transcript lines explicitly surface reply_to_user_id & reply_to_message_id
        lines, _ = service.summarizer._transcript_lines_and_rows(bot_rows)
        parsed_lines = [json.loads(line) for line in lines]
        assert [(l["reply_to_user_id"], l["reply_to_message_id"]) for l in parsed_lines] == [
            ("U_B", "M_B"),
            ("U_A", "M_A"),
            ("U_D", "M_D"),
        ]

        # Group summary batch identity validation MUST pass with zero group_target_mismatch
        all_window = await service.store.unsummarized_timeline_window(session_id=sid, scope="group", limit=20)
        summary_ctx, err = service._summary_context_from_sources(
            sid,
            "group",
            {"platform": "aiocqhttp", "bot_id": "bot_1", "persona_id": "persona_1", "group_id": "g_300"},
            all_window["rows"],
        )
        assert err == ""
        assert summary_ctx is not None
        assert summary_ctx.group_id == "g_300"

        # Distinct recipients receiving identical short text in the same multi-target turn MUST BOTH be captured
        ev_same_text = _FakeEvent(
            session_id=sid,
            message_id="M_SAME",
            message_text="收到吗",
            scope="group",
            user_id="U_C",
            user_name="用户C",
            group_id="g_300",
            extras={
                OUTGOING_SEGMENTS_EXTRA_KEY: [
                    {"target_sender_id": "U_B", "quote_msg_id": "M_B2", "text": "好的没问题！"},
                    {"target_sender_id": "U_A", "quote_msg_id": "M_A2", "text": "好的没问题！"},
                ]
            },
        )
        _bind_event_ctx(service, ev_same_text)
        await service.handle_llm_response(ev_same_text, _FakeLLMResponse("好的没问题！"))
        rows_same = await service.store.recent_timeline(limit=20, scope="group", session_id=sid, entity_id="g_300")
        same_bot_rows = [r for r in rows_same if r["event_type"] == "bot_response" and r["content"] == "好的没问题！"]
        assert {json_loads(r["metadata"], {})["reply_to_user_id"] for r in same_bot_rows} == {"U_B", "U_A"}

        # Cross-turn regression: Turn 1 already replied to M_B_OLD (message_id="M_B_OLD"),
        # then Turn 2 (M_C2) quotes M_B_OLD again with brand-new follow-up content -> MUST NOT drop,
        # and replaying Turn 2 MUST remain 0-duplicate!
        ev_t1 = _FakeEvent(
            session_id=sid,
            message_id="M_B_OLD",
            message_text="你会弹钟吗？",
            scope="group",
            user_id="U_B",
            user_name="用户B",
            group_id="g_300",
        )
        _bind_event_ctx(service, ev_t1)
        await service.handle_llm_response(ev_t1, _FakeLLMResponse("会弹一点。"))

        ev_t2 = _FakeEvent(
            session_id=sid,
            message_id="M_C2",
            message_text="我也有问题",
            scope="group",
            user_id="U_C",
            user_name="用户C",
            group_id="g_300",
            extras={
                OUTGOING_SEGMENTS_EXTRA_KEY: [
                    {"target_sender_id": "U_B", "quote_msg_id": "M_B_OLD", "text": "对了B，刚才忘了说我最爱钟的结尾段。"},
                    {"target_sender_id": "U_C", "quote_msg_id": "M_C2", "text": "C你说吧，我在听。"},
                ]
            },
        )
        _bind_event_ctx(service, ev_t2)
        await service.handle_llm_response(ev_t2, _FakeLLMResponse("ignored"))
        # Replay Turn 2 -> still 0 duplicates!
        await service.handle_llm_response(ev_t2, _FakeLLMResponse("ignored"))

        rows_cross = await service.store.recent_timeline(limit=30, scope="group", session_id=sid, entity_id="g_300")
        cross_texts = [
            r["content"]
            for r in rows_cross
            if r["event_type"] == "bot_response"
            and r["content"] in {"会弹一点。", "对了B，刚才忘了说我最爱钟的结尾段。", "C你说吧，我在听。"}
        ]
        assert sorted(cross_texts) == sorted(
            ["会弹一点。", "对了B，刚才忘了说我最爱钟的结尾段。", "C你说吧，我在听。"]
        )
        followup_row = next(
            r for r in rows_cross if r["event_type"] == "bot_response" and r["content"] == "对了B，刚才忘了说我最爱钟的结尾段。"
        )
        followup_meta = json_loads(followup_row["metadata"], {})
        assert followup_meta["message_id"] == "M_C2#seg:0"
        assert followup_meta["reply_to_message_id"] == "M_B_OLD"
        assert followup_meta["reply_to_user_id"] == "U_B"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_window_reset_clears_outgoing_dedupe_so_post_reset_greeting_is_captured(
    tmp_path: Path,
) -> None:
    """After /reset (mark_window_reset), identical Bot greeting within 10s is not dropped."""
    service = _make_service(tmp_path, with_capture_runtime=True)
    try:
        sid = "aiocqhttp:FriendMessage:u_reset"
        ev1 = _FakeEvent(
            session_id=sid,
            message_id="M_R1",
            message_text="你好",
            scope="private",
            user_id="u_reset",
            user_name="用户R",
            group_id="",
        )
        _bind_event_ctx(service, ev1)
        await service.handle_llm_response(ev1, _FakeLLMResponse("你好呀，请问有什么我可以帮你的？"))

        # Simulate /reset right after Turn 1 (advance reset_at slightly past Turn 1's occurred_at)
        service.mark_window_reset(
            sid,
            reset_at=datetime.now(timezone.utc) + timedelta(milliseconds=5),
        )

        ev2 = _FakeEvent(
            session_id=sid,
            message_id="M_R2",
            message_text="你好",
            scope="private",
            user_id="u_reset",
            user_name="用户R",
            group_id="",
        )
        _bind_event_ctx(service, ev2)
        await service.handle_llm_response(ev2, _FakeLLMResponse("你好呀，请问有什么我可以帮你的？"))

        rows = await service.store.recent_timeline(limit=10, scope="private", session_id=sid, entity_id="u_reset")
        bot_rows = [r for r in rows if r["event_type"] == "bot_response"]
        assert len(bot_rows) == 2
        assert {json_loads(r["metadata"], {})["message_id"] for r in bot_rows} == {"M_R1", "M_R2"}
    finally:
        service.close()


@pytest.mark.asyncio
async def test_no_pc_xml_coupling_and_empty_segments_fallback_to_single_reply(tmp_path: Path) -> None:
    """MC never parses private_companion <pc_reply> XML tags; absent/empty segments fall back to single capture."""
    targets = [ROOT / "core" / "capture_runtime.py", ROOT / "core" / "service.py", *sorted((ROOT / "core" / "runtime").glob("*.py"))]
    for path in targets:
        src = path.read_text(encoding="utf-8")
        assert "<pc_reply" not in src, f"Forbidden PC XML tag parsing found in {path.relative_to(ROOT)}"

    service = _make_service(tmp_path, with_capture_runtime=True)
    try:
        sid = "aiocqhttp:GroupMessage:g_400"
        ev = _FakeEvent(
            session_id=sid,
            message_id="M_400",
            message_text="普通群聊消息",
            scope="group",
            user_id="U_1",
            user_name="小蓝",
            group_id="g_400",
            extras={OUTGOING_SEGMENTS_EXTRA_KEY: []},
        )
        _bind_event_ctx(service, ev)
        assert extract_outgoing_capture_segments(ev) == []

        await service.handle_llm_response(ev, _FakeLLMResponse("这是常规单条回复。"))
        rows = await service.store.recent_timeline(limit=10, scope="group", session_id=sid, entity_id="g_400")
        bot_rows = [r for r in rows if r["event_type"] == "bot_response"]
        assert len(bot_rows) == 1
        assert bot_rows[0]["content"] == "这是常规单条回复。"
        meta = json_loads(bot_rows[0]["metadata"], {})
        assert "multi_target_reply" not in meta
        assert meta["participant_user_id"] == "U_1"
    finally:
        service.close()
