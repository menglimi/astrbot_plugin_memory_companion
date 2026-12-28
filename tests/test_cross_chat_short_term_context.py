from __future__ import annotations

import hashlib
import importlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

compat_mod = importlib.import_module("astrbot_plugin_memory_companion.core.astrbot_compat")
bridge_mod = importlib.import_module("astrbot_plugin_memory_companion.core.cross_window_bridge")
config_mod = importlib.import_module("astrbot_plugin_memory_companion.core.config")
gcw_mod = importlib.import_module("astrbot_plugin_memory_companion.core.group_capture_window")
models_mod = importlib.import_module("astrbot_plugin_memory_companion.core.models")
service_mod = importlib.import_module("astrbot_plugin_memory_companion.core.service")
source_query_mod = importlib.import_module("astrbot_plugin_memory_companion.core.source_query")
store_mod = importlib.import_module("astrbot_plugin_memory_companion.core.store")

ConfigView = config_mod.ConfigView
GroupCaptureWindow = gcw_mod.GroupCaptureWindow
MemoryCompanionService = service_mod.MemoryCompanionService
MemoryStore = store_mod.MemoryStore
SessionContext = models_mod.SessionContext
utc_now = models_mod.utc_now


async def _make_service(tmp_path: Path, raw_cfg: dict | None = None) -> MemoryCompanionService:
    svc = MemoryCompanionService(
        context=SimpleNamespace(get_all_stars=lambda: []),
        config=raw_cfg or {},
        plugin_root=ROOT,
        data_dir=tmp_path,
    )
    await svc.initialize_database()
    svc._group_capture_window = GroupCaptureWindow()
    return svc


def test_semantic_coverage_negotiation_never_suppresses_signal_only_or_user_only_topics() -> None:
    # 1) signal_only (e.g., group chat with private_contact: true) -> NEVER suppress
    req_sig = SimpleNamespace(
        system_prompt="<companion_v2_context>【最近其他窗口对话】</companion_v2_context>",
        prompt="",
        extra_user_content_parts=[],
        contexts=[],
        _companion_v2_injected_sections=["cross_window"],
        _companion_v2_cross_window_coverage="signal_only",
    )
    st_sig = compat_mod.detect_private_companion_request(req_sig)
    assert st_sig["cross_window_coverage"] == "signal_only"
    assert bridge_mod.should_suppress_recent_cross_window(st_sig, True, "group") is False
    assert bridge_mod.should_suppress_recent_cross_window(st_sig, True, "private") is False

    # 2) user_only_topics (missing bot replies) -> NEVER suppress
    req_u = SimpleNamespace(
        system_prompt="",
        prompt="",
        extra_user_content_parts=[],
        contexts=[],
        _companion_v2_injected_sections=["cross_window"],
        _companion_v2_cross_window_coverage="user_only_topics",
    )
    st_u = compat_mod.detect_private_companion_request(req_u)
    assert bridge_mod.should_suppress_recent_cross_window(st_u, True, "private") is False

    # 3) Legacy private_companion without _companion_v2_cross_window_coverage -> conservative non-suppression
    req_legacy = SimpleNamespace(
        system_prompt="",
        prompt="",
        extra_user_content_parts=[],
        contexts=[],
        _companion_v2_injected_sections=["cross_window"],
    )
    st_legacy = compat_mod.detect_private_companion_request(req_legacy)
    assert st_legacy["cross_window_coverage"] == ""
    assert bridge_mod.resolve_cross_window_coverage(st_legacy, "group") == "signal_only"
    assert bridge_mod.resolve_cross_window_coverage(st_legacy, "private") == "user_only_topics"
    assert bridge_mod.should_suppress_recent_cross_window(st_legacy, True, "private") is False
    assert bridge_mod.should_suppress_recent_cross_window(st_legacy, True, "group") is False

    # 4) Explicit full_turns -> suppress cleanly to avoid duplicate tokens
    req_full = SimpleNamespace(
        system_prompt="",
        prompt="",
        extra_user_content_parts=[],
        contexts=[],
        _companion_v2_injected_sections=["cross_window"],
        _companion_v2_cross_window_coverage="full_turns",
    )
    st_full = compat_mod.detect_private_companion_request(req_full)
    assert bridge_mod.should_suppress_recent_cross_window(st_full, True, "private") is True
    assert bridge_mod.should_suppress_recent_cross_window(st_full, False, "private") is False


@pytest.mark.asyncio
async def test_decoupled_from_skip_long_memory_and_o1_single_window_cache_zero_sql(
    tmp_path: Path,
) -> None:
    svc = await _make_service(tmp_path)
    priv_ctx = SessionContext(
        session_id="qq:FriendMessage:u1",
        scope="private",
        platform="qq",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
        message_text="笑死",
    )
    # 1) Single-window cold check marks empty -> second call hits O(1) cache with ZERO SQL!
    first = await svc._recent_cross_window_context(priv_ctx)
    assert first == ""
    called = {"count": 0}
    orig_query = svc.store.recent_cross_window_timeline

    async def _counting_query(*args, **kwargs):
        called["count"] += 1
        return await orig_query(*args, **kwargs)

    svc.store.recent_cross_window_timeline = _counting_query
    second = await svc._recent_cross_window_context(priv_ctx)
    assert second == ""
    assert called["count"] == 0  # provably 0 SQL queries on single-window chat!

    # 2) User speaks in group -> O(1) cache wakes up & skip_long_memory=True STILL loads recent_cross_window_context!
    grp_ctx = SessionContext(
        session_id="qq:GroupMessage:g1",
        scope="group",
        platform="qq",
        group_id="g1",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
        message_text="推荐一家拉面店吧",
    )
    meta = svc._cross_window_event_metadata(grp_ctx)
    await svc.store.add_timeline_event(
        event_type="user_message",
        session_id=grp_ctx.session_id,
        scope="group",
        subject_id="u1",
        object_id="g1",
        content="推荐一家拉面店吧",
        metadata=meta,
    )
    await svc.store.add_timeline_event(
        event_type="bot_response",
        session_id=grp_ctx.session_id,
        scope="group",
        subject_id="b1",
        object_id="g1",
        content="推荐街角那家豚骨拉面",
        metadata=meta,
    )

    req = SimpleNamespace(system_prompt="", contexts=[], prompt="", extra_user_content_parts=[])
    await svc._inject_memories_impl(priv_ctx, req)
    injected_text = "\n".join(str(getattr(p, "text", p) or "") for p in getattr(req, "extra_user_content_parts", []) or [])
    assert "推荐一家拉面店吧" in injected_text
    assert "豚骨拉面" in injected_text
    svc.store.close()


@pytest.mark.asyncio
async def test_silent_group_capture_window_readonly_peek_zero_db_writes(tmp_path: Path) -> None:
    svc = await _make_service(tmp_path)
    grp_ctx = SessionContext(
        session_id="qq:GroupMessage:g_silent",
        scope="group",
        platform="qq",
        group_id="g_silent",
        group_name="闲聊群",
        user_id="u1",
        user_name="小明",
        bot_id="b1",
        persona_id="persona_a",
        message_id="m_silent_1",
        message_text="我刚买了一杯冰美式",
    )
    ok = svc._record_silent_group_window_message(
        grp_ctx,
        message_text=grp_ctx.message_text,
        observed_at=utc_now(),
    )
    assert ok is True

    # Verify DB timeline has ZERO rows written!
    with svc.store._read_conn_sync() as conn:
        assert conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0] == 0

    priv_ctx = SessionContext(
        session_id="qq:FriendMessage:u1",
        scope="private",
        platform="qq",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
        message_text="刚才在群里说的喝的",
    )
    cw = await svc._recent_cross_window_context(priv_ctx)
    assert "冰美式" in cw

    # Still ZERO DB writes and buffer still intact (read-only peek)!
    with svc.store._read_conn_sync() as conn:
        assert conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0] == 0
    assert len(svc._group_capture_window.peek_recent_user_messages("u1", bot_id="b1", platform="qq")) == 1
    svc.store.close()


@pytest.mark.asyncio
async def test_trusted_group_private_bridge_respects_all_three_configurable_controls(
    tmp_path: Path,
) -> None:
    # Verify schema exposes all 3 controls with clear Chinese risk warnings and safe defaults.
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    cm = schema["conversation_memory_advanced"]["items"]
    assert cm["trusted_group_recent_private_mode"]["default"] == "off"
    assert set(cm["trusted_group_recent_private_mode"]["options"]) == {"off", "summary_only", "recent_turns"}
    assert cm["trusted_group_recent_private_owner_only"]["default"] is True
    assert "风险" in cm["trusted_group_recent_private_owner_only"]["hint"]
    assert cm["trusted_group_recent_private_redact"]["default"] is True
    assert "风险" in cm["trusted_group_recent_private_redact"]["hint"]

    svc = await _make_service(
        tmp_path,
        {
            "visibility": {"enable_acl_rules": True},
            "conversation_memory": {
                "trusted_group_recent_private_mode": "off",
                "trusted_group_recent_private_owner_only": True,
                "trusted_group_recent_private_redact": True,
            },
        },
    )
    priv_ctx = SessionContext(
        session_id="qq:FriendMessage:owner_1",
        scope="private",
        platform="qq",
        user_id="owner_1",
        bot_id="b1",
        persona_id="persona_a",
        message_text="我的备用手机号是 13812345678，今晚去吃烤肉",
    )
    pmeta = svc._cross_window_event_metadata(priv_ctx)
    await svc.store.add_timeline_event(
        event_type="user_message",
        session_id=priv_ctx.session_id,
        scope="private",
        subject_id="owner_1",
        object_id="owner_1",
        content=priv_ctx.message_text,
        metadata=pmeta,
    )
    await svc.store.add_timeline_event(
        event_type="bot_response",
        session_id=priv_ctx.session_id,
        scope="private",
        subject_id="b1",
        object_id="owner_1",
        content="好呀，今晚烤肉见！",
        metadata=pmeta,
    )

    owner_in_group = SessionContext(
        session_id="qq:GroupMessage:g_trusted",
        scope="group",
        platform="qq",
        group_id="g_trusted",
        user_id="owner_1",
        bot_id="b1",
        persona_id="persona_a",
        message_text="今晚吃啥来着",
    )
    stranger_in_group = SessionContext(
        session_id="qq:GroupMessage:g_trusted",
        scope="group",
        platform="qq",
        group_id="g_trusted",
        user_id="other_2",
        bot_id="b1",
        persona_id="persona_a",
        message_text="你们私聊说啥了",
    )

    # 1) mode="off" even with ACL ALLOW -> zero bridging
    await svc.store.upsert_acl_rule(
        owner_scope="private",
        owner_id="owner_1",
        reader_scope="group",
        reader_id="g_trusted",
        effect="allow",
    )
    assert await svc._recent_cross_window_context(owner_in_group) == ""

    # 2) mode="summary_only" + owner_only=True + redact=True -> owner gets redacted summary; stranger gets ""
    svc.config.raw["conversation_memory"]["trusted_group_recent_private_mode"] = "summary_only"
    res_summary = await svc._recent_cross_window_context(owner_in_group)
    assert "烤肉" in res_summary
    assert "13812345678" not in res_summary  # redacted!
    assert await svc._recent_cross_window_context(stranger_in_group) == ""  # owner_only=True blocks other speaker!

    # 3) mode="recent_turns" + owner_only=True + redact=True -> paired turns, still redacted, still blocks stranger
    svc.config.raw["conversation_memory"]["trusted_group_recent_private_mode"] = "recent_turns"
    res_turns = await svc._recent_cross_window_context(owner_in_group)
    assert "烤肉" in res_turns
    assert "好呀，今晚烤肉见！" in res_turns
    assert "13812345678" not in res_turns
    assert await svc._recent_cross_window_context(stranger_in_group) == ""

    # 4) Explicit opt-out: owner_only=False -> respects user choice (zero over-defensiveness!)
    svc.config.raw["conversation_memory"]["trusted_group_recent_private_owner_only"] = False
    res_other = await svc._recent_cross_window_context(stranger_in_group)
    assert "烤肉" in res_other
    assert "13812345678" not in res_other  # still redacted while redact=True

    # 5) Explicit opt-out: redact=False -> respects user choice (keeps raw text!)
    svc.config.raw["conversation_memory"]["trusted_group_recent_private_redact"] = False
    res_unredacted = await svc._recent_cross_window_context(owner_in_group)
    assert "13812345678" in res_unredacted

    # 6) Unauthorized group (no topology ALLOW) -> ALWAYS zero bridging regardless of settings!
    unauth_group = SessionContext(
        session_id="qq:GroupMessage:g_public",
        scope="group",
        platform="qq",
        group_id="g_public",
        user_id="owner_1",
        bot_id="b1",
        persona_id="persona_a",
        message_text="今晚吃啥",
    )
    assert await svc._recent_cross_window_context(unauth_group) == ""
    svc.store.close()


@pytest.mark.asyncio
async def test_sources_action_recent_and_target_scope_returns_paired_turns_and_accurate_coverage(
    tmp_path: Path,
) -> None:
    svc = await _make_service(
        tmp_path,
        {
            "visibility": {"allow_group_public_in_private": True, "enable_acl_rules": True},
            "memory_reconstruction": {"enabled": True},
            "memory_tools": {"enable_reconstruction_tool": True},
        },
    )
    grp_ctx = SessionContext(
        session_id="qq:GroupMessage:g1",
        scope="group",
        platform="qq",
        group_id="g1",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
    )
    gmeta = svc._cross_window_event_metadata(grp_ctx)
    await svc.store.add_timeline_event(
        event_type="user_message",
        session_id="qq:GroupMessage:g1",
        scope="group",
        subject_id="u1",
        object_id="g1",
        content="方案一和方案二哪个更好",
        metadata=gmeta,
    )
    await svc.store.add_timeline_event(
        event_type="bot_response",
        session_id="qq:GroupMessage:g1",
        scope="group",
        subject_id="b1",
        object_id="g1",
        content="方案二更稳妥，成本更低",
        metadata=gmeta,
    )
    # Also record a silent buffered group message from the same user
    svc._record_silent_group_window_message(
        SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="qq",
            group_id="g1",
            user_id="u1",
            bot_id="b1",
            persona_id="persona_a",
            message_id="m_buf_9",
            message_text="对了预算别超过五百",
        ),
        message_text="对了预算别超过五百",
        observed_at=utc_now(),
    )
    # Another member's message in g1 must NEVER leak!
    other_ctx = SessionContext(
        session_id="qq:GroupMessage:g1",
        scope="group",
        platform="qq",
        group_id="g1",
        user_id="u_other",
        bot_id="b1",
        persona_id="persona_a",
    )
    await svc.store.add_timeline_event(
        event_type="user_message",
        session_id="qq:GroupMessage:g1",
        scope="group",
        subject_id="u_other",
        object_id="g1",
        content="别人私密吐槽内容",
        metadata=svc._cross_window_event_metadata(other_ctx),
    )

    priv_ctx = SessionContext(
        session_id="qq:FriendMessage:u1",
        scope="private",
        platform="qq",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
    )
    svc.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=priv_ctx))
    event = SimpleNamespace(unified_msg_origin="qq:FriendMessage:u1")

    res = await source_query_mod.query_sources(
        svc,
        event,
        action="recent",
        target_scope="authorized_groups",
        limit=10,
    )
    assert res["ok"] is True
    assert res["status"] == "page"
    assert res["coverage"]["scope"] == "authorized_groups"
    assert res["coverage"]["selection"] == "recent"
    excerpts = [item["excerpt"] for item in res["sources"]]
    roles = {item["speaker_role"] for item in res["sources"]}
    assert any("方案一和方案二" in e for e in excerpts)
    assert any("方案二更稳妥" in e for e in excerpts)  # paired bot_response included!
    assert any("预算别超过五百" in e for e in excerpts)  # read-only buffered group message included!
    assert not any("别人私密吐槽" in e for e in excerpts)  # other group member never leaked!
    assert roles == {"user", "assistant"}

    # Buffered group message source_ref can be dereferenced cleanly via action="read" and action="context"
    buf_item = next(item for item in res["sources"] if item["source_kind"] == "buffered_group_message")
    read_buf = await source_query_mod.query_sources(
        svc, event, action="read", source_ref=buf_item["source_ref"]
    )
    assert read_buf["ok"] is True
    assert read_buf["status"] == "page"
    assert "预算别超过五百" in read_buf["sources"][0]["excerpt"]

    ctx_buf = await source_query_mod.query_sources(
        svc, event, action="context", source_ref=buf_item["source_ref"], limit=5
    )
    assert ctx_buf["ok"] is True
    assert any("预算别超过五百" in item["excerpt"] for item in ctx_buf["sources"])
    svc.store.close()


@pytest.mark.asyncio
async def test_cross_window_security_regressions_zero_ttl_pii_redaction_acl_and_persona_isolation(
    tmp_path: Path,
) -> None:
    svc = await _make_service(
        tmp_path,
        {
            "visibility": {"allow_group_public_in_private": False, "enable_acl_rules": True},
            "conversation_memory": {
                "cross_window_recent_continuity_enabled": True,
                "cross_window_recent_minutes": 120,
                "trusted_group_recent_private_mode": "recent_turns",
                "trusted_group_recent_private_owner_only": True,
                "trusted_group_recent_private_redact": True,
                "cross_window_private_to_group_enabled": True,
            },
            "memory_reconstruction": {"enabled": True},
            "memory_tools": {"enable_reconstruction_tool": True},
        },
    )

    # 1) allow_group_public_in_private=False blocks unauthorized silent buffer & SQL rows,
    #    and persona_id isolates Persona A silent buffer from Persona B.
    grp_unauth_a = SessionContext(
        session_id="qq:GroupMessage:g_unauth",
        scope="group",
        platform="qq",
        group_id="g_unauth",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
        message_id="m_unauth_1",
        message_text="未授权群聊里的秘密话题",
    )
    grp_auth_a = SessionContext(
        session_id="qq:GroupMessage:g_allowed",
        scope="group",
        platform="qq",
        group_id="g_allowed",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
        message_id="m_auth_1",
        message_text="已授权群聊里的手冲咖啡",
    )
    svc._record_silent_group_window_message(grp_unauth_a, message_text=grp_unauth_a.message_text, observed_at=utc_now())
    svc._record_silent_group_window_message(grp_auth_a, message_text=grp_auth_a.message_text, observed_at=utc_now())
    await svc.store.upsert_acl_rule(
        owner_scope="group", owner_id="g_allowed", reader_scope="private", reader_id="u1", effect="allow"
    )

    priv_a = SessionContext(
        session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1", bot_id="b1", persona_id="persona_a"
    )
    priv_b = SessionContext(
        session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1", bot_id="b1", persona_id="persona_b"
    )
    cw_a = await svc._recent_cross_window_context(priv_a)
    assert "已授权群聊里的手冲咖啡" in cw_a
    assert "未授权群聊里的秘密话题" not in cw_a
    assert await svc._recent_cross_window_context(priv_b) == ""

    # 2) cross_window_recent_minutes == 0 genuinely disables bridging completely!
    svc.config.raw["conversation_memory"]["cross_window_recent_minutes"] = 0
    assert await svc._recent_cross_window_context(priv_a) == ""
    svc.config.raw["conversation_memory"]["cross_window_recent_minutes"] = 120

    # 3) Trusted-group private source read ALWAYS redacts PII even with capture_profile="memory.source-capture.v1"
    #    and action="context" stays scoped to private anchor session!
    pmeta = {**svc._cross_window_event_metadata(priv_a), "capture_profile": "memory.source-capture.v1"}
    priv_id = await svc.store.add_timeline_event(
        event_type="user_message",
        session_id=priv_a.session_id,
        scope="private",
        subject_id="u1",
        object_id="u1",
        content="私聊备用号 13912345678 邮箱 alice@example.com 今晚去看展",
        metadata=pmeta,
    )
    await svc.store.add_timeline_event(
        event_type="user_message",
        session_id="qq:GroupMessage:g_trusted_src",
        scope="group",
        subject_id="u1",
        object_id="g_trusted_src",
        content="群里插一句闲聊",
        metadata=svc._cross_window_event_metadata(
            SessionContext(
                session_id="qq:GroupMessage:g_trusted_src",
                scope="group",
                platform="qq",
                group_id="g_trusted_src",
                user_id="u1",
                bot_id="b1",
                persona_id="persona_a",
            )
        ),
    )
    await svc.store.upsert_acl_rule(
        owner_scope="private", owner_id="u1", reader_scope="group", reader_id="g_trusted_src", effect="allow"
    )
    trusted_grp_ctx = SessionContext(
        session_id="qq:GroupMessage:g_trusted_src",
        scope="group",
        platform="qq",
        group_id="g_trusted_src",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
    )
    svc.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=trusted_grp_ctx))
    grp_ev = SimpleNamespace(unified_msg_origin=trusted_grp_ctx.session_id)
    src_res = await source_query_mod.query_sources(
        svc, grp_ev, action="recent", target_scope="authorized_all", limit=10
    )
    assert src_res["ok"] is True
    joined = "\n".join(item["excerpt"] for item in src_res["sources"])
    assert "今晚去看展" in joined
    assert "13912345678" not in joined
    assert "alice@example.com" not in joined

    ctx_res = await source_query_mod.query_sources(
        svc, grp_ev, action="context", source_ref=f"timeline:{priv_id}", target_scope="authorized_all", limit=5
    )
    assert ctx_res["ok"] is True
    assert any("今晚去看展" in item["excerpt"] for item in ctx_res["sources"])
    assert all("群里插一句闲聊" not in item["excerpt"] for item in ctx_res["sources"])

    # 4) Non-trusted group still falls back to legacy_share when user explicitly shares private context
    non_trusted_grp_ctx = SessionContext(
        session_id="qq:GroupMessage:g_other_public",
        scope="group",
        platform="qq",
        group_id="g_other_public",
        user_id="u1",
        bot_id="b1",
        persona_id="persona_a",
        message_text="把我刚才私聊里说的去看展的事在群里说一下吧",
    )
    cw_legacy = await svc._recent_cross_window_context(non_trusted_grp_ctx)
    assert "今晚去看展" in cw_legacy
    svc.store.close()


def test_zone_c_injection_preserves_zone_a_and_b_kv_cache_prefix_sha256(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeTextPart:
        def __init__(self, text: str) -> None:
            self.text = text
            self._no_save = False

        def mark_as_temp(self):
            self._no_save = True
            return self

    monkeypatch.setattr(compat_mod, "TextPart", _FakeTextPart)
    req = SimpleNamespace(
        system_prompt="STATIC_ZONE_A_SYSTEM_PROMPT",
        contexts=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
        prompt="current user turn",
        extra_user_content_parts=[],
    )
    zone_a_before = hashlib.sha256(req.system_prompt.encode("utf-8")).hexdigest()
    zone_b_before = hashlib.sha256(json.dumps(req.contexts, sort_keys=True).encode("utf-8")).hexdigest()

    injected = compat_mod.append_temp_text(req, "<recent_cross_window_context>test</recent_cross_window_context>")
    assert injected is True
    assert len(req.extra_user_content_parts) == 1
    assert req.extra_user_content_parts[0]._no_save is True
    assert hashlib.sha256(req.system_prompt.encode("utf-8")).hexdigest() == zone_a_before
    assert hashlib.sha256(json.dumps(req.contexts, sort_keys=True).encode("utf-8")).hexdigest() == zone_b_before


@pytest.mark.asyncio
async def test_single_window_timeline_writes_preserve_o1_negative_cache_hit_while_other_window_invalidates(
    tmp_path: Path,
) -> None:
    svc = await _make_service(
        tmp_path,
        {
            "visibility": {"allow_group_public_in_private": True, "enable_acl_rules": True},
            "conversation_memory": {
                "cross_window_recent_continuity_enabled": True,
                "cross_window_recent_minutes": 120,
                "cross_window_group_to_private_enabled": True,
            },
        },
    )
    priv_ctx = SessionContext(
        session_id="qq:FriendMessage:u_solo",
        scope="private",
        platform="qq",
        user_id="u_solo",
        bot_id="b1",
        persona_id="persona_a",
    )
    sql_calls = 0
    orig_recent = svc.store.recent_cross_window_timeline

    async def _counted_recent(*args, **kwargs):
        nonlocal sql_calls
        sql_calls += 1
        return await orig_recent(*args, **kwargs)

    svc.store.recent_cross_window_timeline = _counted_recent  # type: ignore[method-assign]

    # First check is cold -> executes SQL once and marks negative cache.
    assert await svc._recent_cross_window_context(priv_ctx) == ""
    assert sql_calls == 1

    # Steady-state single-window writes to the SAME session must NOT invalidate the negative cache.
    for idx in range(3):
        await svc.store.add_timeline_event(
            event_type="user_message",
            session_id=priv_ctx.session_id,
            scope="private",
            subject_id="u_solo",
            object_id="u_solo",
            content=f"单窗第 {idx} 轮消息",
            metadata=svc._cross_window_event_metadata(priv_ctx),
        )
        assert await svc._recent_cross_window_context(priv_ctx) == ""
    assert sql_calls == 1

    # A write to ANOTHER session (even directly to store) immediately invalidates negative cache.
    other_grp_ctx = SessionContext(
        session_id="qq:GroupMessage:g_other_inv",
        scope="group",
        platform="qq",
        group_id="g_other_inv",
        user_id="u_solo",
        bot_id="b1",
        persona_id="persona_a",
    )
    await svc.store.add_timeline_event(
        event_type="user_message",
        session_id=other_grp_ctx.session_id,
        scope="group",
        subject_id="u_solo",
        object_id="g_other_inv",
        content="另一群里刚聊到浅烘耶加雪菲",
        metadata={
            "owner_bot_id": "b1",
            "persona_id": "persona_a",
            "platform": "qq",
            "participant_user_id": "u_solo",
        },
    )
    res = await svc._recent_cross_window_context(priv_ctx)
    assert sql_calls == 2
    assert "浅烘耶加雪菲" in res
    svc.store.close()
