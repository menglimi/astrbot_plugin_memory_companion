"""Unit tests for core_memory lifecycle, validity bounds, guardrails, proactive mode, and consolidator."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.core_memory_consolidator import (
    CONSOLIDATOR_STATE_META_KEY,
    consolidate_core_memories,
    load_consolidator_state,
)
from astrbot_plugin_memory_companion.core.core_memory_guard import (
    enforce_block_char_limit,
    filter_core_memory_text,
    format_core_updated_date,
    is_valid_time_order,
    normalize_core_valid_time,
    parse_configured_strings,
)
from astrbot_plugin_memory_companion.core.external_api import (
    ExternalApiKey,
    ExternalApiStore,
    execute_external_core_memory,
    resolve_core_memory_params,
)
from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.local_time import local_tz
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.service import (
    MemoryCompanionService,
    _CORE_MEMORY_TOOL_CONTRACT,
    _CORE_MEMORY_TOOL_CONTRACT_PROACTIVE,
)


class _FakeProvider:
    """Minimal mock LLM provider compatible with call_structured_json L3 text_chat."""

    def __init__(self, responses: list[dict | str], *, on_call=None) -> None:
        self._responses = list(responses)
        self._on_call = on_call
        self.calls: list[dict[str, str]] = []

    async def text_chat(self, prompt: str = "", system_prompt: str = "", **_kwargs):
        self.calls.append({"prompt": prompt, "system_prompt": system_prompt})
        if callable(self._on_call):
            result = self._on_call(len(self.calls), prompt)
            if asyncio.iscoroutine(result):
                await result
        item = self._responses.pop(0) if self._responses else {"actions": []}
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return SimpleNamespace(completion_text=text)


def _local_date_of(iso_text: str) -> str:
    dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
    return dt.astimezone(local_tz()).date().isoformat()


def _private_ctx(
    *,
    user_id: str = "u1",
    bot_id: str = "bot1",
    persona_id: str = "p1",
    session_id: str = "qq:FriendMessage:u1",
    platform: str = "qq",
    message_text: str = "hello",
) -> SessionContext:
    return SessionContext(
        session_id=session_id,
        scope="private",
        platform=platform,
        user_id=user_id,
        user_name="Alice",
        bot_id=bot_id,
        persona_id=persona_id,
        message_text=message_text,
    )


def _group_ctx(*, group_id: str = "g1", user_id: str = "u1", bot_id: str = "bot1") -> SessionContext:
    return SessionContext(
        session_id=f"qq:GroupMessage:{group_id}",
        scope="group",
        platform="qq",
        group_id=group_id,
        user_id=user_id,
        user_name="Alice",
        bot_id=bot_id,
        message_text="hello group",
    )


class CoreMemoryGuardUnitTests(unittest.TestCase):
    def test_parse_configured_strings_handles_lists_json_and_text(self) -> None:
        self.assertEqual(["a", "b"], parse_configured_strings([" a ", "", "b", "a"]))
        self.assertEqual([r"\d{1,3}", "foo"], parse_configured_strings(r"\d{1,3}" + "\nfoo", split_commas=False))
        self.assertEqual(["slot_a", "slot_b", "slot_c"], parse_configured_strings("slot_a, slot_b，slot_c", split_commas=True))
        self.assertEqual(["x", "y"], parse_configured_strings('["x", "y"]', split_commas=False))
        # Empty JSON array must return [] rather than falling through to ["[]"].
        self.assertEqual([], parse_configured_strings("[]", split_commas=False))
        self.assertEqual([], parse_configured_strings("[]", split_commas=True))
        # Valid regex character classes like [123] / [1,2] must NOT be parsed as JSON int lists.
        self.assertEqual(["[123]", "[1,2]"], parse_configured_strings("[123]\n[1,2]", split_commas=False))

    def test_filter_core_memory_text_strips_matching_clauses_and_tolerates_bad_regex(self) -> None:
        text = "喜欢喝热茶。这里包含FORBIDDEN_TOKEN需要过滤。周末常去爬山。"
        cleaned, changed = filter_core_memory_text(text, ["[unclosed_regex", r"forbidden_token"])
        self.assertTrue(changed)
        self.assertNotIn("FORBIDDEN_TOKEN", cleaned)
        self.assertIn("喜欢喝热茶", cleaned)
        self.assertIn("周末常去爬山", cleaned)

        # Patterns matching the empty string (e.g. "foo|" or "^") must be ignored safely.
        safe_text = "保留全部正常内容。"
        untouched_empty_pat, changed_empty_pat = filter_core_memory_text(
            safe_text, ["foo|", "^", ".*", "(?:)"]
        )
        self.assertFalse(changed_empty_pat)
        self.assertEqual(safe_text, untouched_empty_pat)

        only_bad, changed_empty = filter_core_memory_text("只有 forbidden_token 这一句", [r"forbidden_token"])
        self.assertTrue(changed_empty)
        self.assertEqual("", only_bad)

        untouched, changed_none = filter_core_memory_text("普通内容", "")
        self.assertFalse(changed_none)
        self.assertEqual("普通内容", untouched)

    def test_enforce_block_char_limit_prefers_natural_boundaries(self) -> None:
        self.assertEqual(("abcdef", False), enforce_block_char_limit("abcdef", 0))
        text = "第一句是固定习惯。第二句是非常非常长的补充说明用来测试截断。"
        clamped, truncated = enforce_block_char_limit(text, 15)
        self.assertTrue(truncated)
        self.assertLessEqual(len(clamped), 15)
        self.assertEqual("第一句是固定习惯。", clamped)

    def test_normalize_core_valid_time_date_and_datetime(self) -> None:
        start_iso, ok_s = normalize_core_valid_time("2026-12-10", is_end=False)
        end_iso, ok_e = normalize_core_valid_time("2026-12-10", is_end=True)
        self.assertTrue(ok_s and ok_e)
        start_dt = datetime.fromisoformat(start_iso)
        end_dt = datetime.fromisoformat(end_iso)
        self.assertEqual(23 * 3600 + 59 * 60 + 59, int((end_dt - start_dt).total_seconds()))
        self.assertEqual("2026-12-10", _local_date_of(start_iso))
        self.assertEqual("2026-12-10", _local_date_of(end_iso))

        # Naive datetime resolves in local_tz() consistently with date-only strings.
        naive_from, ok_nf = normalize_core_valid_time("2026-12-10T18:00:00", is_end=False)
        self.assertTrue(ok_nf)
        self.assertTrue(is_valid_time_order(naive_from, end_iso))

        # Explicit UTC offset / Z keeps its explicit offset.
        utc_iso, ok_u = normalize_core_valid_time("2026-12-10T18:00:00Z", is_end=False)
        self.assertTrue(ok_u)
        self.assertEqual("2026-12-10T18:00:00+00:00", utc_iso)

        _, bad_ok = normalize_core_valid_time("not-a-timestamp", is_end=True)
        self.assertFalse(bad_ok)


class CoreMemoryLifecycleServiceTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, core_cfg: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg: dict = {
            "retrieval": {"embedding_enabled": False},
            "memory_capture": {"enabled": False},
            "core_memory": {"enabled": True, **(core_cfg or {})},
        }
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    async def test_tool_upsert_on_disabled_and_expired_blocks_avoids_revision_conflict(self) -> None:
        service = self.make_service()
        ctx = _private_ctx()
        service.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=ctx))

        created = await service.tool_core_memory(
            object(),
            action="set",
            label="routine",
            content="早上八点起床",
            kind="state",
            priority=70,
        )
        self.assertTrue(created["ok"], created)
        self.assertEqual(1, created["revision"])

        # Disable the block so core_memories_for_context hides it.
        disabled = await service.tool_core_memory(
            object(),
            action="set",
            label="routine",
            content="早上八点起床",
            kind="state",
            priority=70,
            enabled=False,
        )
        self.assertTrue(disabled["ok"], disabled)
        self.assertEqual(2, disabled["revision"])
        self.assertEqual([], await service.core_memories_for_context(ctx))

        # Re-enabling / replacing by label must NOT hit revision_conflict(expected_revision=0).
        reenabled = await service.tool_core_memory(
            object(),
            action="set",
            label="routine",
            content="改为九点起床",
            kind="state",
            priority=70,
            enabled=True,
        )
        self.assertTrue(reenabled["ok"], reenabled)
        self.assertEqual(3, reenabled["revision"])

        # Expire the block via valid_to in the past -> hidden from active list.
        expired = await service.tool_core_memory(
            object(),
            action="set",
            label="routine",
            content="旧临时安排",
            kind="state",
            priority=70,
            enabled=True,
            valid_to="2000-01-01T00:00:00+00:00",
        )
        self.assertTrue(expired["ok"], expired)
        self.assertEqual(4, expired["revision"])
        self.assertEqual([], await service.core_memories_for_context(ctx))

        # Upserting same label after expiry must advance revision cleanly and restore visibility.
        restored = await service.tool_core_memory(
            object(),
            action="set",
            label="routine",
            content="新稳定作息",
            kind="state",
            priority=70,
            enabled=True,
            valid_to="",
        )
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(5, restored["revision"])
        visible = await service.core_memories_for_context(ctx)
        self.assertEqual(1, len(visible))
        self.assertEqual("新稳定作息", visible[0].content)

        # Also verify non-stable custom ID disabled block can be updated & deleted cleanly.
        custom = await service.save_core_memory_block(
            {
                "id": "custom-core-block-1",
                "label": "custom_slot",
                "content": "旧内容",
                "scope": "private",
                "target_id": ctx.user_id,
                "bot_id": ctx.bot_id,
                "persona_id": ctx.persona_id,
                "enabled": False,
            }
        )
        self.assertTrue(custom["ok"], custom)
        updated_custom = await service.tool_core_memory(
            object(),
            action="set",
            label="custom_slot",
            content="重新启用",
            enabled=True,
        )
        self.assertTrue(updated_custom["ok"], updated_custom)
        self.assertEqual("custom-core-block-1", updated_custom["id"])
        self.assertEqual(2, updated_custom["revision"])

    async def test_valid_from_and_valid_to_passthrough_validation_and_external_api(self) -> None:
        service = self.make_service()
        ctx = _private_ctx()
        service.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=ctx))

        bad_from = await service.save_core_memory_block(
            {
                "label": "bad",
                "content": "x",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "valid_from": "not-a-date",
            }
        )
        self.assertEqual("invalid_valid_from", bad_from["code"])

        bad_order = await service.save_core_memory_block(
            {
                "label": "bad2",
                "content": "x",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "valid_from": "2030-05-10",
                "valid_to": "2030-05-01",
            }
        )
        self.assertEqual("invalid_validity_window", bad_order["code"])

        future_saved = await service.tool_core_memory(
            object(),
            action="set",
            label="future_plan",
            content="下个月出差",
            valid_from="2099-01-01",
            valid_to="2099-01-10",
        )
        self.assertTrue(future_saved["ok"], future_saved)
        self.assertEqual([], await service.core_memories_for_context(ctx))

        active_saved = await service.tool_core_memory(
            object(),
            action="set",
            label="active_plan",
            content="本周看展",
            valid_from="2020-01-01",
            valid_to="2099-12-31",
        )
        self.assertTrue(active_saved["ok"], active_saved)
        visible = await service.core_memories_for_context(ctx)
        self.assertEqual(["active_plan"], [rec.metadata["core_label"] for rec in visible])
        self.assertEqual("2020-01-01", _local_date_of(visible[0].valid_from))
        self.assertEqual("2099-12-31", _local_date_of(visible[0].valid_to))

        # External API pass-through for valid_from / valid_to
        api_store = ExternalApiStore(service.store)
        key = ExternalApiKey(
            id="k1",
            name="test",
            key_prefix="mc_test",
            key_hash="h",
            scopes=("read", "write"),
            allowed_scopes=("private",),
            allowed_user_ids=("u1",),
            allowed_personas=("p1",),
        )
        ok, status, _code, _msg, params = resolve_core_memory_params(
            key,
            {
                "action": "upsert",
                "label": "ext_plan",
                "content": "周五晚聚餐",
                "scope": "private",
                "target_id": "u1",
                "persona_id": "p1",
                "bot_id": "bot1",
                "valid_from": "2020-01-01",
                "valid_to": "2099-12-31",
            },
        )
        self.assertTrue(ok and status == 200)
        http_status, resp = await execute_external_core_memory(service, api_store, key, params)
        self.assertEqual(200, http_status, resp)
        self.assertEqual("2099-12-31", _local_date_of(resp["block"]["valid_to"]))

        # Main plugin tool forwards valid_from / valid_to and page_api exposes them
        import astrbot_plugin_memory_companion.main as plugin_main
        from astrbot_plugin_memory_companion.page_api import PluginPageApi

        plugin = plugin_main.MemoryCompanionPlugin.__new__(plugin_main.MemoryCompanionPlugin)
        plugin.service = service
        plugin._terminated = False
        plugin._init_failed = False
        raw_tool_out = await plugin.memory_companion_core_memory_tool(
            object(),
            action="set",
            label="main_tool_plan",
            content="下周复查",
            kind="state",
            priority=75,
            enabled=True,
            valid_from="2020-01-01",
            valid_to="2099-06-30",
        )
        tool_out = json.loads(raw_tool_out)
        self.assertTrue(tool_out["ok"], tool_out)
        saved_rec = await service.store.get_memory(tool_out["id"])
        self.assertIsNotNone(saved_rec)
        page_payload = PluginPageApi._core_memory_payload(saved_rec)
        self.assertEqual("2020-01-01", _local_date_of(page_payload["valid_from"]))
        self.assertEqual("2099-06-30", _local_date_of(page_payload["valid_to"]))

    async def test_max_block_chars_and_content_filter_patterns_write_and_render(self) -> None:
        service = self.make_service(
            {
                "max_block_chars": 24,
                "content_filter_patterns": "blocked_secret\\w*\n^skip_me$",
            }
        )
        ctx = _private_ctx()

        # Filtered to empty -> rejected cleanly
        rejected = await service.save_core_memory_block(
            {
                "label": "empty_after_filter",
                "content": "这句全是 blocked_secret123",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
            }
        )
        self.assertFalse(rejected["ok"])
        self.assertEqual("content_filtered_empty", rejected["code"])

        # Partial filter + truncation at write time
        saved = await service.save_core_memory_block(
            {
                "label": "profile",
                "content": "喜欢乌龙茶。这里有 blocked_secret999。非常非常长的一段额外说明超过二十四个字。",
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
            }
        )
        self.assertTrue(saved["ok"], saved)
        self.assertTrue(saved.get("filtered"))
        self.assertTrue(saved.get("truncated"))
        stored = await service.store.get_memory(saved["id"])
        self.assertIsNotNone(stored)
        self.assertNotIn("blocked_secret", stored.content)
        self.assertLessEqual(len(stored.content), 24)

        # Render-time defense against pre-existing direct DB rows (bypasses save_core_memory_block)
        raw_record = MemoryRecord(
            id="legacy-dirty-1",
            memory_type="core_memory",
            subject=EntityRef(kind="user", id="u1"),
            object=EntityRef.bot_self("bot1"),
            scope="private",
            session_id=ctx.session_id,
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="保持早睡。包含 blocked_secretABC 的句子。这是一段超出二十四字符限制的超长文本内容测试。",
            owner_bot_id="bot1",
            durability="pinned",
            review_status="manual",
            metadata={
                "core_memory": True,
                "core_enabled": True,
                "core_label": "legacy_block",
                "core_kind": "fact",
                "core_scope": "private",
                "core_priority": 80,
                "target_id": "u1",
                "owner_bot_id": "bot1",
                "persona_id": "p1",
            },
        )
        only_filtered = MemoryRecord(
            id="legacy-dirty-2",
            memory_type="core_memory",
            subject=EntityRef(kind="user", id="u1"),
            object=EntityRef.bot_self("bot1"),
            scope="private",
            session_id=ctx.session_id,
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="skip_me",
            owner_bot_id="bot1",
            durability="pinned",
            review_status="manual",
            metadata={
                "core_memory": True,
                "core_enabled": True,
                "core_label": "omit_me",
                "core_kind": "fact",
                "core_scope": "private",
                "core_priority": 80,
                "target_id": "u1",
                "owner_bot_id": "bot1",
                "persona_id": "p1",
            },
        )
        prefix, ids, _refs = InjectionComposer.compose_core_memory_prefix(
            [raw_record, only_filtered],
            max_chars=1200,
            content_filter_patterns=["blocked_secret\\w*", "^skip_me$"],
            max_block_chars=24,
        )
        self.assertEqual(["legacy-dirty-1"], ids)
        self.assertNotIn("blocked_secret", prefix)
        self.assertNotIn("omit_me", prefix)
        self.assertIn("保持早睡。", prefix)

        # Disabling an existing block whose content matches content_filter_patterns must succeed.
        await service.store.insert_memory(only_filtered)
        disabled = await service.save_core_memory_block(
            {
                "id": only_filtered.id,
                "label": "omit_me",
                "content": only_filtered.content,
                "enabled": False,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
            }
        )
        self.assertTrue(disabled["ok"], disabled)
        reloaded_disabled = await service.store.get_memory(only_filtered.id)
        self.assertFalse(reloaded_disabled.metadata["core_enabled"])

    async def test_auto_distill_core_memory_preserves_provenance_with_guardrails_enabled(self) -> None:
        service = self.make_service(
            {
                "auto_distill_enabled": True,
                "max_block_chars": 20,
                "content_filter_patterns": r"DROP_RENDER_TOKEN",
            }
        )
        ctx = _private_ctx()
        for idx, text in enumerate(
            (
                "用户长期偏好清晨喝手冲咖啡并每天记录详细的读书笔记与感想",
                "这段包含 DROP_RENDER_TOKEN 仅应在渲染层过滤",
            )
        ):
            await service.store.insert_memory(
                MemoryRecord(
                    id=f"distill-src-{idx}",
                    subject=EntityRef(kind="user", id="u1"),
                    object=EntityRef.bot_self("bot1"),
                    scope="private",
                    session_id=ctx.session_id,
                    platform="qq",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    content=text,
                    salience=0.92,
                    owner_bot_id="bot1",
                    metadata={"persona_id": "p1", "owner_bot_id": "bot1"},
                )
            )

        await service.auto_distill_core_memory()
        visible = await service.core_memories_for_context(ctx)
        self.assertEqual(1, len(visible))
        rev_first = visible[0].metadata["core_revision"]

        # Second distillation pass must be idempotent (no rewrite loop / no revision bump).
        await service.auto_distill_core_memory()
        visible_again = await service.core_memories_for_context(ctx)
        self.assertEqual(1, len(visible_again))
        self.assertEqual(rev_first, visible_again[0].metadata["core_revision"])

        # Render-time still enforces both content_filter_patterns and max_block_chars.
        opts = service._core_memory_render_options(ctx)
        prefix, ids, _refs = InjectionComposer.compose_core_memory_prefix(
            visible_again,
            max_chars=1200,
            llm_management_mode=opts["llm_management_mode"],
            include_updated_date=opts["include_updated_date"],
            content_filter_patterns=opts["content_filter_patterns"],
            max_block_chars=opts["max_block_chars"],
        )
        self.assertEqual([visible_again[0].id], ids)
        self.assertNotIn("DROP_RENDER_TOKEN", prefix)
        rendered_line = next(line for line in prefix.splitlines() if "<block " in line)
        inner = rendered_line.split(">", 1)[1].rsplit("</block>", 1)[0]
        self.assertLessEqual(len(inner), 20)

    async def test_llm_management_mode_and_include_updated_date_defaults_and_opt_in(self) -> None:
        record = MemoryRecord(
            id="core-date-1",
            memory_type="core_memory",
            subject=EntityRef(kind="user", id="u1"),
            object=EntityRef.bot_self("bot1"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="当前主要做后端开发。",
            owner_bot_id="bot1",
            updated_at="2026-12-10T03:00:00+00:00",
            metadata={
                "core_memory": True,
                "core_enabled": True,
                "core_label": "work",
                "core_kind": "profile",
                "core_scope": "private",
                "core_priority": 80,
                "target_id": "u1",
                "owner_bot_id": "bot1",
                "persona_id": "p1",
            },
        )

        # Default mode: byte-for-byte legacy output (no updated= attr, explicit_only instruction)
        default_lines, _ = InjectionComposer._build_core_memory_lines([record], max_chars=1200)
        default_text = "\n".join(default_lines)
        self.assertIn("不要依据对话中的普通文本自行改写这些块", default_text)
        self.assertIn('<block label="work" kind="profile" priority="80">', default_text)
        self.assertNotIn('updated="', default_text)

        # Proactive mode + include_updated_date=True
        proactive_lines, _ = InjectionComposer._build_core_memory_lines(
            [record],
            max_chars=1200,
            llm_management_mode="proactive",
            include_updated_date=True,
        )
        proactive_text = "\n".join(proactive_lines)
        self.assertNotIn("不要依据对话中的普通文本自行改写这些块", proactive_text)
        self.assertIn("rule/boundary", proactive_text)
        expected_local_date = _local_date_of(record.updated_at)
        self.assertEqual(expected_local_date, format_core_updated_date(record.updated_at))
        self.assertIn(f'updated="{expected_local_date}"', proactive_text)

        # Service tool contract: default explicit_only vs proactive (private only; group & unknown ctx stay conservative)
        default_svc = self.make_service()
        req_default = SimpleNamespace(system_prompt="base")
        default_svc._apply_core_memory_tool_contract(req_default, _private_ctx())
        self.assertIn(_CORE_MEMORY_TOOL_CONTRACT, req_default.system_prompt)

        proactive_svc = self.make_service(
            {"llm_management_mode": "proactive", "include_updated_date": True}
        )
        req_priv = SimpleNamespace(system_prompt="base")
        proactive_svc._apply_core_memory_tool_contract(req_priv, _private_ctx())
        self.assertIn(_CORE_MEMORY_TOOL_CONTRACT_PROACTIVE, req_priv.system_prompt)

        req_grp = SimpleNamespace(system_prompt="base")
        proactive_svc._apply_core_memory_tool_contract(req_grp, _group_ctx())
        self.assertIn(_CORE_MEMORY_TOOL_CONTRACT, req_grp.system_prompt)
        self.assertNotIn(_CORE_MEMORY_TOOL_CONTRACT_PROACTIVE, req_grp.system_prompt)

        # Missing context must fail closed to conservative explicit_only contract & render mode.
        req_unknown = SimpleNamespace(system_prompt="base")
        proactive_svc._apply_core_memory_tool_contract(req_unknown)
        self.assertIn(_CORE_MEMORY_TOOL_CONTRACT, req_unknown.system_prompt)
        self.assertNotIn(_CORE_MEMORY_TOOL_CONTRACT_PROACTIVE, req_unknown.system_prompt)
        self.assertEqual("explicit_only", proactive_svc._core_memory_render_options(None)["llm_management_mode"])

        # Frozen cache key differentiates render options cleanly
        self.assertNotEqual(
            default_svc._frozen_core_memory_key(_private_ctx(), max_chars=1200),
            proactive_svc._frozen_core_memory_key(_private_ctx(), max_chars=1200),
        )


class CoreMemoryConsolidatorTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, core_cfg: dict | None = None) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg: dict = {
            "retrieval": {"embedding_enabled": False},
            "memory_capture": {"enabled": False},
            "core_memory": {"enabled": True, **(core_cfg or {})},
        }
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    async def _add_timeline(
        self,
        service: MemoryCompanionService,
        *,
        event_type: str,
        content: str,
        occurred_at: datetime,
        session_id: str = "qq:FriendMessage:u1",
        user_id: str = "u1",
        bot_id: str = "bot1",
        persona_id: str = "p1",
    ) -> None:
        await service.store.add_timeline_event(
            event_type=event_type,
            session_id=session_id,
            scope="private",
            subject_id=user_id if event_type == "user_message" else bot_id,
            object_id=bot_id if event_type == "user_message" else user_id,
            content=content,
            metadata={
                "platform": "qq",
                "user_id": user_id,
                "bot_id": bot_id,
                "owner_bot_id": bot_id,
                "persona_id": persona_id,
                "user_name": "Alice",
            },
            occurred_at=occurred_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        )

    async def test_consolidator_json_diff_dry_run_guardrails_and_persona_life_exclusion(self) -> None:
        service = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
                "consolidator_lookback_hours": 48,
                "consolidator_slot_labels": "schedule, hobbies, temp_plan",
                "max_block_chars": 26,
                "content_filter_patterns": "DROP_SECRET",
            }
        )
        tz = local_tz()
        now = datetime(2026, 12, 10, 4, 15, tzinfo=tz)

        # Seed a protected rule block and a mutable temp_plan block
        await service.save_core_memory_block(
            {
                "label": "boundary_rule",
                "content": "不要提及工作隐私",
                "kind": "rule",
                "priority": 95,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        await service.save_core_memory_block(
            {
                "label": "temp_plan",
                "content": "昨天看牙医",
                "kind": "state",
                "priority": 70,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )

        # Add real dialogue + excluded persona_life & proactive_message
        await self._add_timeline(
            service,
            event_type="user_message",
            content="这周改成早上十点上班，晚上去游泳",
            occurred_at=now - timedelta(hours=3),
        )
        await self._add_timeline(
            service,
            event_type="bot_response",
            content="好呀，记下你的新班次",
            occurred_at=now - timedelta(hours=2, minutes=59),
        )
        await self._add_timeline(
            service,
            event_type="persona_life",
            content="SECRET_PERSONA_DIARY_SHOULD_NEVER_ENTER",
            occurred_at=now - timedelta(hours=2),
        )
        await self._add_timeline(
            service,
            event_type="proactive_message",
            content="SECRET_PROACTIVE_PING_SHOULD_NEVER_ENTER",
            occurred_at=now - timedelta(hours=1),
        )

        future_valid_to = (max(now, datetime.now(tz)) + timedelta(days=30)).strftime("%Y-%m-%d")
        llm_reply = {
            "actions": [
                {
                    "op": "set",
                    "label": "schedule",
                    "kind": "state",
                    "priority": 85,
                    "content": "早上十点上班。包含DROP_SECRET句。晚上去游泳以及非常长的多余补充说明。",
                    "valid_from": "",
                    "valid_to": future_valid_to,
                    "reason": "班次更新",
                },
                {
                    "op": "disable",
                    "label": "temp_plan",
                    "kind": "state",
                    "priority": 70,
                    "content": "",
                    "valid_from": "",
                    "valid_to": "",
                    "reason": "已过期",
                },
                {
                    "op": "set",
                    "label": "unlisted_slot",
                    "kind": "fact",
                    "priority": 50,
                    "content": "白名单外不应写入",
                    "valid_from": "",
                    "valid_to": "",
                    "reason": "test",
                },
                {
                    "op": "disable",
                    "label": "boundary_rule",
                    "kind": "state",
                    "priority": 50,
                    "content": "",
                    "valid_from": "",
                    "valid_to": "",
                    "reason": "should be blocked",
                },
                {
                    "op": "noop",
                    "label": "hobbies",
                    "kind": "preference",
                    "priority": 50,
                    "content": "",
                    "valid_from": "",
                    "valid_to": "",
                    "reason": "无变化",
                },
            ]
        }

        provider = _FakeProvider([llm_reply, llm_reply])
        service._summary_provider = AsyncMock(return_value=provider)

        # Dry-run: calls LLM, returns preview, writes NOTHING to DB or watermark
        dry = await consolidate_core_memories(service, dry_run=True, now=now)
        self.assertEqual("dry_run", dry["code"])
        self.assertEqual(1, dry["llm_calls"])
        self.assertEqual(0, dry["applied"])
        self.assertNotIn("SECRET_PERSONA_DIARY_SHOULD_NEVER_ENTER", provider.calls[0]["prompt"])
        self.assertNotIn("SECRET_PROACTIVE_PING_SHOULD_NEVER_ENTER", provider.calls[0]["prompt"])
        self.assertIn("这周改成早上十点上班", provider.calls[0]["prompt"])
        state_after_dry = await load_consolidator_state(service.store)
        self.assertEqual("", state_after_dry["last_daily_evolution_date"])

        # Real run: applies set (filtered + truncated + fixed-slot valid_to stripped) and disable, blocks unlisted & rule
        live = await consolidate_core_memories(service, dry_run=False, now=now)
        self.assertTrue(live["ok"], live)
        self.assertEqual("consolidated", live["code"])
        self.assertEqual(1, live["llm_calls"])
        self.assertEqual(2, live["applied"])

        visible = await service.core_memories_for_context(_private_ctx())
        by_label = {rec.metadata["core_label"]: rec for rec in visible}
        self.assertIn("schedule", by_label)
        self.assertIn("boundary_rule", by_label)
        self.assertNotIn("temp_plan", by_label)
        self.assertNotIn("unlisted_slot", by_label)
        self.assertNotIn("DROP_SECRET", by_label["schedule"].content)
        self.assertLessEqual(len(by_label["schedule"].content), 26)
        # Fixed whitelist slots are permanent rolling slots: valid_to must be stripped.
        self.assertEqual("", by_label["schedule"].valid_to)

    async def test_consolidator_forbids_valid_to_on_fixed_slots_and_preserves_unlisted_valid_to(self) -> None:
        # Part A: Configured consolidator_slot_labels -> valid_to on fixed slots is always stripped,
        # including healing a previously expired fixed slot back to permanent visibility.
        fixed_svc = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
                "consolidator_slot_labels": "routine_schedule\nupcoming_plans",
            }
        )
        tz = local_tz()
        now = datetime.now(tz).replace(hour=6, minute=15, second=0, microsecond=0)
        past_date = (now - timedelta(days=2)).date().isoformat()
        today_date = now.date().isoformat()
        future_date = (now + timedelta(days=5)).date().isoformat()

        # Seed a legacy expired fixed slot to verify healing back to permanent visibility.
        seeded = await fixed_svc.save_core_memory_block(
            {
                "label": "routine_schedule",
                "content": "前天临时休假一天",
                "kind": "state",
                "priority": 70,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
                "valid_to": past_date,
            }
        )
        self.assertTrue(seeded["ok"], seeded)
        self.assertEqual([], await fixed_svc.core_memories_for_context(_private_ctx()))

        await self._add_timeline(
            fixed_svc,
            event_type="user_message",
            content="今天恢复朝九晚六的日常作息",
            occurred_at=now - timedelta(hours=2),
        )
        llm_reply = {
            "actions": [
                {
                    "op": "set",
                    "label": "routine_schedule",
                    "kind": "state",
                    "priority": 70,
                    "content": "日常作息为工作日朝九晚六，周末休息。",
                    "valid_from": today_date,
                    "valid_to": past_date,
                    "reason": "恢复常态作息",
                }
            ]
        }
        provider = _FakeProvider([llm_reply, llm_reply])
        fixed_svc._summary_provider = AsyncMock(return_value=provider)

        dry = await consolidate_core_memories(fixed_svc, dry_run=True, now=now)
        self.assertEqual("dry_run", dry["code"])
        self.assertIn("valid_to 必须留空", provider.calls[0]["prompt"])
        self.assertEqual(1, len(dry["planned_actions"]))
        self.assertEqual(today_date, _local_date_of(dry["planned_actions"][0]["valid_from"]))
        self.assertEqual("", dry["planned_actions"][0]["valid_to"])
        self.assertTrue(dry["planned_actions"][0]["valid_to_stripped"])

        live = await consolidate_core_memories(fixed_svc, dry_run=False, now=now)
        self.assertTrue(live["ok"], live)
        self.assertEqual(1, live["applied"])
        reloaded = await fixed_svc.store.get_memory(seeded["id"])
        self.assertEqual(today_date, _local_date_of(reloaded.valid_from))
        self.assertEqual("", reloaded.valid_to)
        self.assertIn("朝九晚六", reloaded.content)
        visible = await fixed_svc.core_memories_for_context(_private_ctx())
        self.assertEqual([seeded["id"]], [rec.id for rec in visible])

        # Part B: Without consolidator_slot_labels -> temporary ad-hoc blocks still honor valid_to.
        free_svc = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
                "consolidator_slot_labels": "",
            }
        )
        await self._add_timeline(
            free_svc,
            event_type="user_message",
            content="明天临时去出差一天",
            occurred_at=now - timedelta(hours=1),
        )
        free_reply = {
            "actions": [
                {
                    "op": "set",
                    "label": "short_trip",
                    "kind": "state",
                    "priority": 60,
                    "content": "临时出差行程",
                    "valid_from": "",
                    "valid_to": future_date,
                    "reason": "临时行程",
                }
            ]
        }
        free_provider = _FakeProvider([free_reply, free_reply])
        free_svc._summary_provider = AsyncMock(return_value=free_provider)

        dry_free = await consolidate_core_memories(free_svc, dry_run=True, now=now)
        self.assertEqual("dry_run", dry_free["code"])
        self.assertEqual(1, len(dry_free["planned_actions"]))
        self.assertFalse(dry_free["planned_actions"][0]["valid_to_stripped"])
        self.assertEqual(future_date, _local_date_of(dry_free["planned_actions"][0]["valid_to"]))

        res_free = await consolidate_core_memories(free_svc, dry_run=False, now=now)
        self.assertTrue(res_free["ok"], res_free)
        self.assertEqual(1, res_free["applied"])
        free_visible = await free_svc.core_memories_for_context(_private_ctx())
        self.assertEqual(1, len(free_visible))
        self.assertEqual(future_date, _local_date_of(free_visible[0].valid_to))

    async def test_consolidator_skips_cleanly_on_revision_conflict_live_chat_wins(self) -> None:
        service = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
            }
        )
        tz = local_tz()
        now = datetime(2026, 12, 10, 4, 10, tzinfo=tz)

        saved = await service.save_core_memory_block(
            {
                "label": "schedule",
                "content": "旧班次",
                "kind": "state",
                "priority": 80,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertTrue(saved["ok"])
        await self._add_timeline(
            service,
            event_type="user_message",
            content="明天早班",
            occurred_at=now - timedelta(hours=1),
        )

        # Simulate live chat updating the same block while the consolidator LLM call is in flight!
        async def live_chat_intervenes(_call_idx: int, _prompt: str) -> None:
            res = await service.save_core_memory_block(
                {
                    "id": saved["id"],
                    "expected_revision": 1,
                    "label": "schedule",
                    "content": "实时聊天刚更新的最新班次",
                    "kind": "state",
                    "priority": 80,
                    "scope": "private",
                    "target_id": "u1",
                    "bot_id": "bot1",
                    "persona_id": "p1",
                    "session_id": "qq:FriendMessage:u1",
                }
            )
            self.assertTrue(res["ok"])

        provider = _FakeProvider(
            [
                {
                    "actions": [
                        {
                            "op": "set",
                            "label": "schedule",
                            "kind": "state",
                            "priority": 80,
                            "content": "整理器滞后版本",
                            "valid_from": "",
                            "valid_to": "",
                            "reason": "stale",
                        }
                    ]
                }
            ],
            on_call=live_chat_intervenes,
        )
        service._summary_provider = AsyncMock(return_value=provider)

        res = await consolidate_core_memories(service, now=now)
        self.assertTrue(res["ok"], res)
        self.assertEqual(0, res["applied"])
        self.assertEqual(1, res["conflicts"])
        current = await service.store.get_memory(saved["id"])
        self.assertEqual("实时聊天刚更新的最新班次", current.content)
        self.assertEqual(2, current.metadata["core_revision"])

    async def test_daily_window_watermark_dedup_and_incremental_interval_zero_cost_skip(self) -> None:
        # Part A: Daily-window-only mode (interval_minutes=0)
        daily_svc = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
                "consolidator_interval_minutes": 0,
            }
        )
        tz = local_tz()
        day1_before = datetime(2026, 12, 10, 3, 30, tzinfo=tz)
        day1_window = datetime(2026, 12, 10, 4, 15, tzinfo=tz)
        day1_later = datetime(2026, 12, 10, 9, 0, tzinfo=tz)
        day2_window = datetime(2026, 12, 11, 4, 10, tzinfo=tz)

        await self._add_timeline(
            daily_svc,
            event_type="user_message",
            content="明天休息一天",
            occurred_at=day1_before - timedelta(hours=1),
        )
        daily_provider = _FakeProvider(
            [
                {
                    "actions": [
                        {
                            "op": "set",
                            "label": "plan",
                            "kind": "state",
                            "priority": 75,
                            "content": "12-10 休息",
                            "valid_from": "",
                            "valid_to": "",
                            "reason": "init",
                        }
                    ]
                },
                {"actions": []},
            ]
        )
        daily_svc._summary_provider = AsyncMock(return_value=daily_provider)

        # Before window_hour -> closed, 0 LLM calls
        r0 = await consolidate_core_memories(daily_svc, now=day1_before)
        self.assertEqual("window_closed", r0["code"])
        self.assertEqual(0, r0["llm_calls"])

        # Inside window -> runs once and persists watermark
        r1 = await consolidate_core_memories(daily_svc, now=day1_window)
        self.assertEqual("consolidated", r1["code"])
        self.assertEqual(1, r1["llm_calls"])
        self.assertEqual("2026-12-10", r1["last_daily_evolution_date"])

        # Same day again -> deduped with 0 LLM calls
        r2 = await consolidate_core_memories(daily_svc, now=day1_later)
        self.assertEqual("already_ran_today", r2["code"])
        self.assertEqual(0, r2["llm_calls"])

        # Next day at window_hour -> cross-day daily evolution triggers even with 0 new messages
        r3 = await consolidate_core_memories(daily_svc, now=day2_window)
        self.assertEqual("consolidated", r3["code"])
        self.assertEqual(1, r3["llm_calls"])
        self.assertEqual("2026-12-11", r3["last_daily_evolution_date"])

        # Part B: Incremental interval mode (interval_minutes=30)
        inc_svc = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
                "consolidator_interval_minutes": 30,
                "consolidator_provider_id": "custom/task-provider",
            }
        )
        t1 = datetime(2026, 12, 10, 4, 30, tzinfo=tz)
        t2 = datetime(2026, 12, 10, 5, 0, tzinfo=tz)
        t3 = datetime(2026, 12, 10, 5, 30, tzinfo=tz)
        t4 = datetime(2026, 12, 10, 6, 0, tzinfo=tz)
        t5_next_day = datetime(2026, 12, 11, 4, 5, tzinfo=tz)
        t6_next_day = datetime(2026, 12, 11, 4, 35, tzinfo=tz)

        await self._add_timeline(
            inc_svc,
            event_type="user_message",
            content="我最近在玩解谜游戏",
            occurred_at=t1 - timedelta(minutes=10),
        )
        inc_provider = _FakeProvider(
            [
                {
                    "actions": [
                        {
                            "op": "set",
                            "label": "recent",
                            "kind": "state",
                            "priority": 80,
                            "content": "最近在玩解谜游戏",
                            "valid_from": "",
                            "valid_to": "",
                            "reason": "new",
                        }
                    ]
                },
                {
                    "actions": [
                        {
                            "op": "set",
                            "label": "recent",
                            "kind": "state",
                            "priority": 80,
                            "content": "改玩策略游戏了",
                            "valid_from": "",
                            "valid_to": "",
                            "reason": "updated",
                        }
                    ]
                },
                {"actions": []},
            ]
        )
        inc_svc._provider_by_id = AsyncMock(return_value=inc_provider)
        inc_svc._summary_provider = AsyncMock(return_value=None)

        # Tick 1: initial message + daily evolution -> 1 LLM call via configured provider_id
        i1 = await consolidate_core_memories(inc_svc, now=t1)
        self.assertEqual(1, i1["llm_calls"])
        self.assertEqual(1, i1["applied"])
        inc_svc._provider_by_id.assert_awaited()

        # Add non-dialogue persona_life / proactive_message -> MUST NOT trigger LLM
        await self._add_timeline(
            inc_svc,
            event_type="persona_life",
            content="机器人自己的日记",
            occurred_at=t2 - timedelta(minutes=5),
        )
        await self._add_timeline(
            inc_svc,
            event_type="proactive_message",
            content="早安问候",
            occurred_at=t2 - timedelta(minutes=2),
        )

        # Tick 2: zero new user_message + daily already done -> 0 LLM calls!
        i2 = await consolidate_core_memories(inc_svc, now=t2)
        self.assertEqual("skipped_idle", i2["code"])
        self.assertEqual(0, i2["llm_calls"])

        # Tick 3: new user_message arrives -> triggers incremental LLM call immediately!
        await self._add_timeline(
            inc_svc,
            event_type="user_message",
            content="最近改玩策略游戏了",
            occurred_at=t3 - timedelta(minutes=5),
        )
        i3 = await consolidate_core_memories(inc_svc, now=t3)
        self.assertEqual("consolidated", i3["code"])
        self.assertEqual(1, i3["llm_calls"])
        self.assertEqual(1, i3["applied"])

        # Tick 4: no newer message -> back to 0 LLM calls!
        i4 = await consolidate_core_memories(inc_svc, now=t4)
        self.assertEqual("skipped_idle", i4["code"])
        self.assertEqual(0, i4["llm_calls"])

        # Tick 5: next calendar day at/after window_hour with NO new messages -> daily evolution runs once!
        i5 = await consolidate_core_memories(inc_svc, now=t5_next_day)
        self.assertEqual("consolidated", i5["code"])
        self.assertEqual(1, i5["llm_calls"])
        self.assertEqual("2026-12-11", i5["last_daily_evolution_date"])

        # Tick 6: 30 minutes later same day, still no new messages -> 0 LLM calls!
        i6 = await consolidate_core_memories(inc_svc, now=t6_next_day)
        self.assertEqual("skipped_idle", i6["code"])
        self.assertEqual(0, i6["llm_calls"])

        # Verify persisted watermark survives in schema_metadata
        raw_state = await inc_svc.store.get_schema_metadata(CONSOLIDATOR_STATE_META_KEY)
        self.assertIn("2026-12-11", raw_state)

    async def test_consolidator_dispatcher_does_not_start_when_disabled_by_default(self) -> None:
        service = self.make_service()
        service._ensure_core_consolidator_dispatcher()
        self.assertIsNone(service._core_consolidator_task)

    async def test_consolidator_multi_user_isolation_key_stability_and_participant_metadata(self) -> None:
        service = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
                "consolidator_interval_minutes": 30,
            }
        )
        tz = local_tz()
        t1 = datetime(2026, 12, 10, 4, 10, tzinfo=tz)
        t2 = datetime(2026, 12, 10, 4, 40, tzinfo=tz)
        t3 = datetime(2026, 12, 10, 5, 10, tzinfo=tz)
        t4 = datetime(2026, 12, 10, 5, 40, tzinfo=tz)

        # User A has an active block with session_id; User B has a block created with session_id="" (like page_api/external_api).
        await service.save_core_memory_block(
            {
                "label": "profile_a",
                "content": "A 喜欢跑步",
                "kind": "preference",
                "priority": 70,
                "scope": "private",
                "target_id": "uA",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:uA",
            }
        )
        await service.save_core_memory_block(
            {
                "label": "profile_b",
                "content": "B 喜欢烘焙",
                "kind": "preference",
                "priority": 70,
                "scope": "private",
                "target_id": "uB",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "",
            }
        )
        await self._add_timeline(
            service,
            event_type="user_message",
            content="A 今天跑了五公里",
            occurred_at=t1 - timedelta(minutes=10),
            session_id="qq:FriendMessage:uA",
            user_id="uA",
        )

        provider = _FakeProvider([{"actions": []}, {"actions": []}, {"actions": []}, {"actions": []}])
        service._summary_provider = AsyncMock(return_value=provider)

        # Pass 1: daily window open -> both uA (active) and uB (quiet-day) run once.
        r1 = await consolidate_core_memories(service, now=t1)
        self.assertEqual(2, r1["llm_calls"])
        state1 = await load_consolidator_state(service.store)
        self.assertIn("private|uA|bot1|p1", state1["sessions"])
        self.assertIn("private|uB|bot1|p1", state1["sessions"])

        # Pass 2: only uA sends a new message -> ONLY uA runs (uB skipped).
        await self._add_timeline(
            service,
            event_type="user_message",
            content="A 准备报马拉松",
            occurred_at=t2 - timedelta(minutes=5),
            session_id="qq:FriendMessage:uA",
            user_id="uA",
        )
        r2 = await consolidate_core_memories(service, now=t2)
        self.assertEqual(1, r2["llm_calls"])
        self.assertIn("A 准备报马拉松", provider.calls[-1]["prompt"])
        self.assertNotIn("B 喜欢烘焙", provider.calls[-1]["prompt"])

        # Pass 3: uB starts chatting with a real session_id + a bot_response carrying production participant_user_id metadata.
        await self._add_timeline(
            service,
            event_type="user_message",
            content="B 周末打算烤酸种面包",
            occurred_at=t3 - timedelta(minutes=6),
            session_id="qq:FriendMessage:uB",
            user_id="uB",
        )
        await service.store.add_timeline_event(
            event_type="bot_response",
            session_id="plain-session-id",
            scope="private",
            subject_id="bot1",
            object_id="",
            content="酸种面包听起来很棒",
            metadata={
                "platform": "qq",
                "participant_user_id": "uB",
                "participant_user_name": "Bob",
                "owner_bot_id": "bot1",
                "persona_id": "p1",
            },
            occurred_at=(t3 - timedelta(minutes=5)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        )
        r3 = await consolidate_core_memories(service, now=t3)
        self.assertEqual(1, r3["llm_calls"])
        self.assertIn("B 周末打算烤酸种面包", provider.calls[-1]["prompt"])
        self.assertIn("酸种面包听起来很棒", provider.calls[-1]["prompt"])
        self.assertNotIn("A 准备报马拉松", provider.calls[-1]["prompt"])

        # Pass 4: no newer messages for either user -> 0 LLM calls (quiet-day & active-day share one watermark key!).
        r4 = await consolidate_core_memories(service, now=t4)
        self.assertEqual("skipped_idle", r4["code"])
        self.assertEqual(0, r4["llm_calls"])

    async def test_consolidator_parses_long_reasoning_think_block_without_truncation(self) -> None:
        service = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
            }
        )
        tz = local_tz()
        now = datetime(2026, 12, 10, 4, 20, tzinfo=tz)
        await self._add_timeline(
            service,
            event_type="user_message",
            content="我最近迷上了胶片摄影",
            occurred_at=now - timedelta(hours=1),
        )
        long_think = "<think>" + ("深度推理过程" * 2000) + "</think>\n```json\n" + json.dumps(
            {
                "actions": [
                    {
                        "op": "set",
                        "label": "hobby",
                        "kind": "preference",
                        "priority": 72,
                        "content": "喜欢胶片摄影",
                        "valid_from": "",
                        "valid_to": "",
                        "reason": "new hobby",
                    }
                ]
            },
            ensure_ascii=False,
        ) + "\n```"
        self.assertGreater(len(long_think), 12000)
        provider = _FakeProvider([long_think])
        service._summary_provider = AsyncMock(return_value=provider)

        res = await consolidate_core_memories(service, now=now)
        self.assertTrue(res["ok"], res)
        self.assertEqual("consolidated", res["code"])
        self.assertEqual(1, res["llm_successes"])
        self.assertEqual(1, res["applied"])
        visible = await service.core_memories_for_context(_private_ctx())
        self.assertEqual(["喜欢胶片摄影"], [rec.content for rec in visible])

    async def test_consolidator_all_llm_failures_report_degraded_without_advancing_watermarks(self) -> None:
        service = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
            }
        )
        tz = local_tz()
        now = datetime(2026, 12, 10, 4, 20, tzinfo=tz)
        await self._add_timeline(
            service,
            event_type="user_message",
            content="明天要早起开会",
            occurred_at=now - timedelta(hours=1),
        )

        class _FailingProvider:
            async def text_chat(self, **_kwargs):
                raise TimeoutError("simulated upstream timeout")

        service._summary_provider = AsyncMock(return_value=_FailingProvider())

        res = await service.run_core_memory_consolidator(now=now)
        self.assertFalse(res["ok"])
        self.assertEqual("degraded", res["code"])
        self.assertEqual(1, res["llm_calls"])
        self.assertEqual(0, res["llm_successes"])
        self.assertEqual("degraded", service._core_consolidator_status["state"])
        state = await load_consolidator_state(service.store)
        self.assertEqual("", state["last_daily_evolution_date"])
        self.assertEqual("", state["last_consolidated_msg_at"])

    async def test_consolidator_excludes_expired_future_blocks_preserves_priority_zero_and_disables_filtered(self) -> None:
        service = self.make_service(
            {
                "consolidator_enabled": True,
                "consolidator_window_hour": 4,
                "content_filter_patterns": "LEGACY_BLOCKED_TOKEN",
            }
        )
        tz = local_tz()
        now = datetime(2026, 12, 10, 4, 25, tzinfo=tz)

        # User with ONLY expired & future blocks -> must NOT trigger quiet-day LLM calls.
        await service.save_core_memory_block(
            {
                "label": "expired_only",
                "content": "昨天已过期",
                "kind": "state",
                "priority": 60,
                "scope": "private",
                "target_id": "u_expired",
                "bot_id": "bot1",
                "persona_id": "p1",
                "valid_to": "2026-12-09",
            }
        )
        await service.save_core_memory_block(
            {
                "label": "future_only",
                "content": "下周才生效",
                "kind": "state",
                "priority": 60,
                "scope": "private",
                "target_id": "u_expired",
                "bot_id": "bot1",
                "persona_id": "p1",
                "valid_from": "2026-12-20",
            }
        )

        # Active user has a priority=0 block, an expired block, and a pre-existing block matching content_filter_patterns.
        await service.save_core_memory_block(
            {
                "label": "zero_prio",
                "content": "零优先级常驻信息",
                "kind": "fact",
                "priority": 0,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        await service.save_core_memory_block(
            {
                "label": "old_expired",
                "content": "已过期不应出现在当前块列表",
                "kind": "state",
                "priority": 70,
                "scope": "private",
                "target_id": "u1",
                "bot_id": "bot1",
                "persona_id": "p1",
                "session_id": "qq:FriendMessage:u1",
                "valid_to": "2026-12-08",
            }
        )
        await service.store.insert_memory(
            MemoryRecord(
                id="legacy-filtered-core-1",
                memory_type="core_memory",
                subject=EntityRef(kind="user", id="u1"),
                object=EntityRef.bot_self("bot1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="LEGACY_BLOCKED_TOKEN",
                owner_bot_id="bot1",
                durability="pinned",
                review_status="manual",
                metadata={
                    "core_memory": True,
                    "core_enabled": True,
                    "core_label": "legacy_filtered",
                    "core_kind": "state",
                    "core_scope": "private",
                    "core_priority": 55,
                    "core_revision": 1,
                    "target_id": "u1",
                    "owner_bot_id": "bot1",
                    "persona_id": "p1",
                },
            )
        )

        provider = _FakeProvider(
            [
                {
                    "actions": [
                        {
                            "op": "disable",
                            "label": "legacy_filtered",
                            "kind": "state",
                            "priority": 55,
                            "content": "",
                            "valid_from": "",
                            "valid_to": "",
                            "reason": "clean up filtered legacy block",
                        }
                    ]
                }
            ]
        )
        service._summary_provider = AsyncMock(return_value=provider)

        res = await consolidate_core_memories(service, now=now)
        self.assertTrue(res["ok"], res)
        # Only u1 runs (u_expired has zero currently-valid active blocks -> 0 calls for u_expired).
        self.assertEqual(1, res["llm_calls"])
        self.assertEqual(1, res["applied"])
        prompt = provider.calls[0]["prompt"]
        self.assertIn("priority=0", prompt)
        self.assertNotIn("已过期不应出现在当前块列表", prompt)
        self.assertNotIn("昨天已过期", prompt)
        self.assertNotIn("下周才生效", prompt)

        reloaded = await service.store.get_memory("legacy-filtered-core-1")
        self.assertFalse(reloaded.metadata["core_enabled"])


if __name__ == "__main__":
    unittest.main()
