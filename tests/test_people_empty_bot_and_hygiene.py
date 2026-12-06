# -*- coding: utf-8 -*-
"""回归测试：人物面板空 bot_id 哨兵筛选、历史来源归并与昵称/群名/画像/分类器数据净化。"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()
PAGES = ROOT / "pages" / "记忆面板"

import astrbot_plugin_memory_companion.page_api as page_api_module  # noqa: E402
from astrbot_plugin_memory_companion.core.classifier import MemoryClassifier  # noqa: E402
from astrbot_plugin_memory_companion.core.identity import (  # noqa: E402
    IdentityResolver,
    clean_group_display_name,
    is_noisy_display_name,
    sanitize_display_name,
)
from astrbot_plugin_memory_companion.core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.profile_quality import (  # noqa: E402
    extract_profile_candidates,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore  # noqa: E402
from astrbot_plugin_memory_companion.page_api import PluginPageApi  # noqa: E402


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code


def _fake_jsonify(payload: dict) -> _FakeResponse:
    return _FakeResponse(payload)


def _record(
    doc_id: str,
    user_id: str,
    content: str,
    *,
    owner_bot_id: str = "bot-main",
    platform: str = "qq",
    durability: str = "normal",
) -> MemoryRecord:
    return MemoryRecord(
        id=doc_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id=user_id),
        object=EntityRef(kind="bot", id=owner_bot_id or "none"),
        platform=platform,
        scope="private",
        visibility="private_pair",
        lifecycle="stable_memory",
        owner_bot_id=owner_bot_id,
        durability=durability,
        content=content,
        occurred_at="",
    )


class _DummyGroupObject:
    def __init__(self, group_id: str, group_name: str) -> None:
        self.group_id = group_id
        self.group_name = group_name

    def __str__(self) -> str:
        return f"Group ID: {self.group_id} Name: {self.group_name} Avatar: N/A"


class PeopleEmptyBotAndMergeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)

    async def test_empty_bot_sentinel_filters_only_unattributed_rows_and_preserves_bot_list(
        self,
    ) -> None:
        await self.store.upsert_identity(
            platform="qq", entity=EntityRef(kind="user", id="u-main", name="正式群友")
        )
        await self.store.upsert_identity(
            platform="qq", entity=EntityRef(kind="user", id="u-legacy", name="历史访客")
        )
        await self.store.upsert_identity(
            platform="qq", entity=EntityRef(kind="user", id="u-self", name="旧版访客")
        )
        await self.store.insert_memory(
            _record("m-main", "u-main", "正式机器人的记忆。", owner_bot_id="bot-main")
        )
        await self.store.insert_memory(
            _record("m-empty", "u-legacy", "空来源历史记忆。", owner_bot_id="")
        )
        await self.store.insert_memory(
            _record("m-self", "u-self", "旧版 self 记忆。", owner_bot_id="self")
        )
        await self.store.person_weight(user_id="u-main", platform="qq", bot_id="bot-main")
        await self.store.person_weight(user_id="u-legacy", platform="qq", bot_id="")
        await self.store.person_weight(user_id="u-self", platform="qq", bot_id="self")

        # 1) __empty__ 只返回 bot_id="" 的人物，且 bots 列表完整保留三个来源供下拉切换。
        empty_view = await self.store.list_person_cards(bot_id="__empty__")
        self.assertEqual("ok", empty_view["state"])
        self.assertEqual(["u-legacy"], [item["user_id"] for item in empty_view["items"]])
        self.assertEqual(1, empty_view["items"][0]["memory_count"])
        self.assertEqual(
            ["空来源历史记忆。"],
            [entry["content"] for entry in empty_view["items"][0]["top"]],
        )
        bot_keys = {item["bot_id"] for item in empty_view["bots"]}
        self.assertEqual({"bot-main", "self", ""}, bot_keys)

        # 2) __all__ 与 "" 都返回全部合并视图。
        all_view = await self.store.list_person_cards(bot_id="__all__")
        self.assertEqual(3, all_view["total"])

        # 3) 单人详情同样支持 __empty__ 精准筛选。
        detail = await self.store.person_panel_detail(
            user_id="u-legacy", platform="qq", bot_id="__empty__"
        )
        self.assertEqual("ok", detail["state"])
        self.assertEqual("__empty__", detail["bot_id"])
        self.assertEqual(1, detail["total"])
        self.assertEqual("空来源历史记忆。", detail["memories"][0]["content"])

    async def test_empty_bot_erase_preserves_other_sources_and_global_identity(self) -> None:
        await self.store.upsert_identity(
            platform="qq", entity=EntityRef(kind="user", id="u-shared", name="共同好友")
        )
        await self.store.insert_memory(
            _record("m-empty", "u-shared", "空来源记忆。", owner_bot_id="")
        )
        await self.store.insert_memory(
            _record("m-main", "u-shared", "正式机器人记忆。", owner_bot_id="bot-main")
        )
        await self.store.person_weight(user_id="u-shared", platform="qq", bot_id="")
        await self.store.person_weight(user_id="u-shared", platform="qq", bot_id="bot-main")
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id="onebot:FriendMessage:u-shared",
            scope="private",
            subject_id="u-shared",
            object_id="u-shared",
            content="空来源原文。",
            metadata={"platform": "qq", "bot_id": "", "owner_bot_id": ""},
        )
        await self.store.add_timeline_event(
            event_type="user_message",
            session_id="onebot:FriendMessage:u-shared",
            scope="private",
            subject_id="u-shared",
            object_id="u-shared",
            content="正式来源原文。",
            metadata={"platform": "qq", "bot_id": "bot-main", "owner_bot_id": "bot-main"},
        )

        result = await self.store.erase_person_data(
            user_id="u-shared", platform="qq", bot_id="__empty__"
        )

        self.assertTrue(result["ok"])
        self.assertEqual("__empty__", result["bot_id"])
        with self.store._lock:
            remaining_memories = self.store._conn.execute(
                "SELECT owner_bot_id FROM memories WHERE subject_id='u-shared' ORDER BY id"
            ).fetchall()
            remaining_timeline = self.store._conn.execute(
                "SELECT bot_id FROM timeline WHERE subject_id='u-shared' ORDER BY bot_id"
            ).fetchall()
            remaining_weights = self.store._conn.execute(
                "SELECT bot_id FROM person_weights WHERE user_id='u-shared' ORDER BY bot_id"
            ).fetchall()
            identity_count = self.store._conn.execute(
                "SELECT COUNT(*) FROM identities WHERE entity_id='u-shared'"
            ).fetchone()[0]
        self.assertEqual(["bot-main"], [row["owner_bot_id"] for row in remaining_memories])
        self.assertEqual(["bot-main"], [row["bot_id"] for row in remaining_timeline])
        self.assertEqual(["bot-main"], [row["bot_id"] for row in remaining_weights])
        self.assertEqual(1, identity_count)

    async def test_person_erase_passes_empty_bot_sentinel_to_store(self) -> None:
        eraser = AsyncMock(return_value={"ok": True, "deleted": {}})
        api = PluginPageApi(
            types.SimpleNamespace(service=types.SimpleNamespace(store=types.SimpleNamespace(erase_person_data=eraser)))
        )
        api._json = AsyncMock(
            return_value={"user_id": "u-empty", "platform": "qq", "bot_id": "__empty__"}
        )
        with patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            response = await api.person_erase()

        self.assertEqual(200, response.status_code)
        eraser.assert_awaited_once_with(
            user_id="u-empty", platform="qq", bot_id="__empty__"
        )

    async def test_merge_legacy_person_bots_dry_run_and_apply_preserve_manual_weight(
        self,
    ) -> None:
        await self.store.insert_memory(
            _record("m1", "u-shared", "旧空来源记忆。", owner_bot_id="")
        )
        await self.store.insert_memory(
            _record("m2", "u-shared", "新机器人记忆。", owner_bot_id="bot-main")
        )
        await self.store.insert_memory(
            _record("m3", "u-only-self", "旧 self 独有记忆。", owner_bot_id="self")
        )
        await self.store.person_weight(user_id="u-shared", platform="qq", bot_id="")
        await self.store.person_weight(user_id="u-shared", platform="qq", bot_id="bot-main")
        await self.store.person_weight(user_id="u-only-self", platform="qq", bot_id="self")
        # 模拟旧空来源行带有更高的人工修正分量（直接写入该行）
        with self.store._lock:
            self.store._conn.execute(
                "UPDATE person_weights SET weight=88, correction=40, band='imprint', source='user' "
                "WHERE bot_id='' AND platform='qq' AND user_id='u-shared'"
            )
            self.store._conn.commit()

        preview = await self.store.merge_legacy_person_bots(
            target_bot_id="bot-main", source_bot_ids=["", "self"], dry_run=True
        )
        self.assertTrue(preview["dry_run"])
        self.assertEqual(2, preview["affected_weight_rows"])
        self.assertEqual(2, preview["affected_people"])
        self.assertEqual(2, preview["affected_memories"])
        self.assertEqual(1, preview["will_merge_existing"])
        self.assertEqual(1, preview["will_move_new"])

        # dry_run 不应修改任何数据
        before = await self.store.list_person_cards(bot_id="__empty__")
        self.assertEqual(1, before["total"])

        applied = await self.store.merge_legacy_person_bots(
            target_bot_id="bot-main", source_bot_ids=["", "self"], dry_run=False
        )
        self.assertFalse(applied["dry_run"])
        self.assertEqual(1, applied["moved_weight_rows"])
        self.assertEqual(1, applied["merged_weight_rows"])
        self.assertEqual(2, applied["updated_memories"])

        after = await self.store.list_person_cards()
        self.assertEqual([{"bot_id": "bot-main", "people": 2}], after["bots"])
        cards = {item["user_id"]: item for item in after["items"]}
        self.assertEqual(88, cards["u-shared"]["weight"])
        self.assertEqual("user", cards["u-shared"]["source"])
        self.assertEqual(2, cards["u-shared"]["memory_count"])
        self.assertEqual(1, cards["u-only-self"]["memory_count"])

        with self.assertRaises(ValueError):
            await self.store.merge_legacy_person_bots(target_bot_id="self")
        with self.assertRaises(ValueError):
            await self.store.merge_legacy_person_bots(
                target_bot_id="bot-main", source_bot_ids=["other-real-bot"]
            )

    async def test_page_api_people_labels_and_merge_route_security(self) -> None:
        await self.store.insert_memory(
            _record("m1", "u1", "正式记忆。", owner_bot_id="bot-qq-10001")
        )
        await self.store.insert_memory(
            _record("m2", "u2", "空来源记忆。", owner_bot_id="")
        )
        await self.store.insert_memory(
            _record("m3", "u3", "旧版来源记忆。", owner_bot_id="self")
        )
        await self.store.person_weight(user_id="u1", platform="qq", bot_id="bot-qq-10001")
        await self.store.person_weight(user_id="u2", platform="qq", bot_id="")
        await self.store.person_weight(user_id="u3", platform="qq", bot_id="self")

        persona_manager = types.SimpleNamespace(
            selected_default_persona_v3={"name": "测试角色"},
            default_persona="测试角色",
        )
        plugin = types.SimpleNamespace(
            service=types.SimpleNamespace(store=self.store),
            context=types.SimpleNamespace(
                persona_manager=persona_manager,
                get_config=lambda: {"dashboard": {"username": "admin"}},
            ),
        )
        api = PluginPageApi(plugin)
        self.assertIn("/people/merge-legacy-bots", page_api_module.UI_DANGEROUS_ENDPOINTS)
        self.assertIn("/people/merge-legacy-bots", page_api_module.UI_DANGEROUS_REASONS)

        with patch.object(
            page_api_module,
            "request",
            types.SimpleNamespace(args={"bot_id": "__empty__", "limit": "24"}),
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            resp = await api.people()
        self.assertEqual(200, resp.status_code)
        body = resp.payload
        self.assertTrue(body["success"])
        self.assertEqual(["u2"], [item["user_id"] for item in body["items"]])
        by_bot = {item["bot_id"]: item for item in body["bots"]}
        self.assertEqual("__empty__", by_bot[""]["filter_value"])
        self.assertEqual("未归属历史记录（空来源）", by_bot[""]["label"])
        self.assertTrue(by_bot[""]["legacy"])
        self.assertEqual("旧版默认来源（self）", by_bot["self"]["label"])
        self.assertEqual("测试角色（bot-qq-10001）", by_bot["bot-qq-10001"]["label"])
        self.assertFalse(by_bot["bot-qq-10001"]["legacy"])

        # 危险写端点通过 _wrap_route 包装时，未带 confirm 必须拒绝
        guarded = api._wrap_route(
            "/people/merge-legacy-bots", api.people_merge_legacy_bots
        )
        with patch.object(
            page_api_module,
            "request",
            types.SimpleNamespace(
                method="POST",
                headers={},
                get_json=AsyncMock(
                    return_value={"target_bot_id": "bot-qq-10001", "dry_run": True}
                ),
            ),
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            denied = await guarded()
        self.assertEqual(400, denied.status_code)
        self.assertEqual("confirm_required", denied.payload["error"])

        # 带 confirm 执行 dry_run 与正式归并
        with patch.object(
            page_api_module,
            "request",
            types.SimpleNamespace(
                method="POST",
                headers={},
                get_json=AsyncMock(
                    return_value={
                        "target_bot_id": "bot-qq-10001",
                        "source_bot_ids": ["__empty__", "self"],
                        "dry_run": True,
                        "confirm": "CONFIRM:/people/merge-legacy-bots",
                    }
                ),
            ),
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            preview = await guarded()
        self.assertEqual(200, preview.status_code)
        self.assertEqual(2, preview.payload["affected_people"])

        with patch.object(
            page_api_module,
            "request",
            types.SimpleNamespace(
                method="POST",
                headers={},
                get_json=AsyncMock(
                    return_value={
                        "target_bot_id": "bot-qq-10001",
                        "source_bot_ids": ["__empty__", "self"],
                        "dry_run": "false",
                        "confirm": "CONFIRM:/people/merge-legacy-bots",
                    }
                ),
            ),
        ), patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify):
            merged = await guarded()
        self.assertEqual(200, merged.status_code)
        self.assertFalse(merged.payload["dry_run"])
        self.assertEqual(2, merged.payload["moved_weight_rows"])
        self.assertEqual(2, merged.payload["updated_memories"])

    def test_people_js_renders_friendly_bot_labels_and_sends_empty_sentinel(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required for people.js sentinel filter verification")
        code = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8");

(async () => {
  const nodes = {};
  const makeNode = (id) => {
    const listeners = {};
    return {
      id,
      hidden: false,
      innerHTML: "",
      textContent: "",
      value: "",
      attrs: {},
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
      dispatch(type, evt) { (listeners[type] || []).forEach((fn) => fn(evt || {})); },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      focus() {},
    };
  };
  const calls = [];
  const bots = [
    { bot_id: "bot-qq-10001", filter_value: "bot-qq-10001", label: "测试角色（bot-qq-10001）", legacy: false, people: 105 },
    { bot_id: "self", filter_value: "self", label: "旧版默认来源（self）", legacy: true, people: 10 },
    { bot_id: "", filter_value: "__empty__", label: "未归属历史记录（空来源）", legacy: true, people: 4 },
  ];
  const bridge = {
    onContext() { return () => {}; },
    apiGet(endpoint, query) {
      calls.push({ endpoint, query: query || null });
      if (endpoint === "page/people") {
        const items = query && query.bot_id === "__empty__"
          ? [{ user_id: "u-empty", display_name: "历史访客", bot_id: "", bot_ids: [], platform: "qq", platforms: ["qq"], weight: 20, band: "familiar", band_label: "认识的人", memory_count: 1, imprint_count: 0, top: [] }]
          : [{ user_id: "u-all", display_name: "正式群友", bot_id: "bot-qq-10001", bot_ids: ["bot-qq-10001"], platform: "qq", platforms: ["qq"], weight: 60, band: "close", band_label: "亲近的人", memory_count: 5, imprint_count: 0, top: [] }];
        return Promise.resolve({ success: true, data: { items, bots, total: items.length } });
      }
      if (endpoint === "page/ui-preferences") return Promise.resolve({ success: true, data: {} });
      if (endpoint === "page/maintenance/summary_status") return Promise.resolve({ success: true, data: { status: null } });
      return Promise.resolve({ success: true, data: {} });
    },
    apiPost() { return Promise.resolve({ success: true, data: {} }); },
  };
  const ctx = vm.createContext({
    location: { search: "", origin: "null" },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    document: {
      documentElement: { dataset: {} },
      getElementById(id) { return nodes[id] || (nodes[id] = makeNode(id)); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {},
    },
    window: { AstrBotPluginPage: bridge, addEventListener() {} },
  });
  vm.runInContext(source, ctx);
  await new Promise((r) => setTimeout(r, 30));

  const initialFilterHtml = nodes.botFilter.innerHTML;
  const initialSummaryHtml = nodes.summary.innerHTML;

  // 选择未归属空来源哨兵
  nodes.botFilter.value = "__empty__";
  nodes.botFilter.dispatch("change");
  await new Promise((r) => setTimeout(r, 30));

  const peopleCalls = calls.filter((c) => c.endpoint === "page/people");
  process.stdout.write(JSON.stringify({
    initialFilterHtml,
    initialSummaryHtml,
    filterHiddenAfterSelect: nodes.botFilter.hidden,
    peopleCalls,
    gridHtml: nodes.grid.innerHTML,
  }));
})();
"""
        raw = subprocess.run(
            [node, "-e", code, str(PAGES / "people.js")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        out = json.loads(raw)
        self.assertIn('value="__all__"', out["initialFilterHtml"])
        self.assertIn('value="__empty__"', out["initialFilterHtml"])
        self.assertIn("未归属历史记录（空来源）（4 人）", out["initialFilterHtml"])
        self.assertIn("旧版默认来源（self）（10 人）", out["initialFilterHtml"])
        self.assertIn("测试角色（bot-qq-10001）（105 人）", out["initialFilterHtml"])
        self.assertNotIn(">（4 人）<", out["initialFilterHtml"])
        self.assertIn("mergeLegacyBotsBtn", out["initialSummaryHtml"])
        self.assertFalse(out["filterHiddenAfterSelect"])
        self.assertEqual(2, len(out["peopleCalls"]))
        self.assertIsNone((out["peopleCalls"][0]["query"] or {}).get("bot_id"))
        self.assertEqual("__empty__", out["peopleCalls"][1]["query"]["bot_id"])
        self.assertIn('data-bot="__empty__"', out["gridHtml"])


class IdentityProfileAndClassifierHygieneTests(unittest.IsolatedAsyncioTestCase):
    async def test_identity_sanitizes_reaction_suffix_and_group_object_repr(self) -> None:
        self.assertEqual(
            "😊某群友😊（动漫党）",
            sanitize_display_name("😊某群友😊（动漫党）回应了你的消息:❤"),
        )
        self.assertEqual("小李", sanitize_display_name("小李 撤回了一条消息"))
        self.assertEqual("阿哲", sanitize_display_name("阿哲拍了拍你并送了一朵花"))
        self.assertEqual("", sanitize_display_name("回应了你的消息:❤"))
        self.assertTrue(is_noisy_display_name("小王回应了你的消息:👍"))
        self.assertFalse(is_noisy_display_name("普通昵称"))
        self.assertEqual(
            "动漫讨论群",
            clean_group_display_name("Group ID: 100001 Name: 动漫讨论群 Avatar: N/A"),
        )

        event = types.SimpleNamespace(
            unified_msg_origin="onebot:GroupMessage:100001",
            get_platform_name=lambda: "onebot",
            get_group_id=lambda: "100001",
            get_group_name=lambda: "",
            get_sender_id=lambda: "u-99",
            get_sender_name=lambda: "😊某群友😊回应了你的消息:❤",
            get_self_id=lambda: "bot-1",
            message_obj=types.SimpleNamespace(
                group=_DummyGroupObject("100001", "动漫讨论群"),
                message_str="晚上好",
                message_id="msg-1",
            ),
        )
        ctx = await IdentityResolver().resolve_event_context(event, resolve_persona=False)
        self.assertEqual("动漫讨论群", ctx.group_name)
        self.assertEqual("😊某群友😊", ctx.user_name)

    async def test_store_upsert_identity_sanitizes_and_preserves_clean_name(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = MemoryStore(Path(temp.name) / "memory_companion.db")
        store.initialize()
        self.addCleanup(store.close)

        await store.upsert_identity(
            platform="qq",
            entity=EntityRef(kind="user", id="u1", name="某群友回应了你的消息:❤"),
            aliases=["某群友回应了你的消息:❤"],
        )
        # 后续遇到纯噪声名称（清洗后为空）时，不能覆盖掉已有干净显示名
        await store.upsert_identity(
            platform="qq",
            entity=EntityRef(kind="user", id="u1", name="回应了你的消息:👍"),
        )
        await store.insert_memory(
            _record("m-hygiene", "u1", "在群里聊过一次。", owner_bot_id="bot-1")
        )
        await store.person_weight(user_id="u1", platform="qq", bot_id="bot-1")
        cards = await store.list_person_cards(bot_id="bot-1")
        self.assertEqual("某群友", cards["items"][0]["display_name"])
        self.assertEqual(["某群友"], cards["items"][0]["aliases"])

        # 即使历史库里已写入未清洗的反应后缀，读取展示时也会即时清洗
        with store._lock:
            store._conn.execute(
                "UPDATE identities SET display_name=? WHERE entity_id='u1'",
                ("历史群友回应了你的消息:❤",),
            )
            store._conn.commit()
        cards_after = await store.list_person_cards(bot_id="bot-1")
        self.assertEqual("历史群友", cards_after["items"][0]["display_name"])

    def test_occupation_regex_rejects_dangshi_and_narrative_clauses(self) -> None:
        for false_positive in (
            "我当时还以为这条支线会直接通关",
            "我当然知道这件事",
            "我当作没看见",
            "我当年也在东京留学",
            "我当初觉得很难",
            "我当一名以为大家都会同意的人",
        ):
            with self.subTest(false_positive=false_positive):
                cands = extract_profile_candidates(false_positive)
                occupations = [c for c in cands if c.get("profile_dimension") == "occupation"]
                self.assertEqual([], occupations)

        for valid_text, expected in (
            ("我从事软件开发", "软件开发"),
            ("我担任项目经理", "项目经理"),
            ("我当一名钢琴老师", "钢琴老师"),
            ("我当医生", "医生"),
            ("我是做前端开发的", "前端开发"),
        ):
            with self.subTest(valid_text=valid_text):
                cands = extract_profile_candidates(valid_text)
                occupations = [
                    c.get("profile_value")
                    for c in cands
                    if c.get("profile_dimension") == "occupation"
                ]
                self.assertEqual([expected], occupations)

    def test_classifier_removes_redundant_phrasing(self) -> None:
        classifier = MemoryClassifier()
        ctx_explicit = SessionContext(
            session_id="onebot:FriendMessage:u1",
            scope="private",
            platform="onebot",
            user_id="u1",
            user_name="小王",
            bot_id="bot-1",
            message_id="m1",
            message_text="记住我周五晚上要练琴",
        )
        derived = classifier.derived_user_memories(ctx_explicit, source_memory_id="s1")
        self.assertEqual(1, len(derived))
        self.assertEqual("小王要求记住：我周五晚上要练琴", derived[0].content)
        self.assertNotIn("明确表达过：明确要求", derived[0].content)

        ctx_profile = SessionContext(
            session_id="onebot:FriendMessage:u1",
            scope="private",
            platform="onebot",
            user_id="u1",
            user_name="小王",
            bot_id="bot-1",
            message_id="m2",
            message_text="我从事软件开发",
        )
        derived_profile = classifier.derived_user_memories(
            ctx_profile, source_memory_id="s2"
        )
        self.assertEqual(1, len(derived_profile))
        self.assertEqual("小王：职业是 软件开发", derived_profile[0].content)


if __name__ == "__main__":
    unittest.main()
