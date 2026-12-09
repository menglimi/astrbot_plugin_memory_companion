# -*- coding: utf-8 -*-
"""PR 2: memory_person_links 规范化关联表、群聊人物记忆打通、0-Token 无损回溯与索引守卫专项测试。"""
from __future__ import annotations

import importlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    quart_stub = types.ModuleType("quart")
    quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    quart_stub.request = SimpleNamespace(args={}, method="GET")
    quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = quart_stub

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.health_clinic import (
    HEALTH_CLINIC_PROBES,
    PROBE_GHOST_PERSON_WEIGHT_ROWS,
    PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS,
    apply_health_clinic_fix,
    preview_health_clinic_fix_sync,
    run_health_clinic_scan,
    run_health_clinic_scan_sync,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    utc_now,
)
from astrbot_plugin_memory_companion.core.scope_envelope import ScopeEnvelope
from astrbot_plugin_memory_companion.core.store import MemoryStore

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi

BOT_A = "bot-main"
PLATFORM = "aiocqhttp"
PEOPLE_JS = ROOT / "pages" / "记忆面板" / "people.js"
_PLAIN_SCAN_RE = re.compile(r"\bSCAN\s+([A-Za-z0-9_]+)\b")


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


def _explain(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> list[str]:
    return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _base_table_full_scans(plan: list[str], tables: set[str]) -> list[str]:
    bad: list[str] = []
    for step in plan:
        upper = step.upper()
        match = _PLAIN_SCAN_RE.search(step)
        if not match:
            continue
        tbl = match.group(1)
        if tbl not in tables:
            continue
        if "USING INDEX" in upper or "USING COVERING INDEX" in upper or "USING INTEGER PRIMARY KEY" in upper:
            continue
        bad.append(step)
    return bad


def _group_summary_record(
    memory_id: str,
    *,
    group_id: str = "grp-100",
    bot_id: str = BOT_A,
    platform: str = PLATFORM,
    content: str = "群里聊了周末京都旅行计划和钢琴练习。",
    occurred_at: str = "2026-12-09T04:30:00+00:00",
    participant_user_ids: list[str] | None = None,
    key_facts_with_refs: list[dict] | None = None,
    source_event_ids: list[str] | None = None,
    persona_id: str = "default",
    extra_meta: dict | None = None,
) -> MemoryRecord:
    meta = {
        "owner_bot_id": bot_id,
        "persona_id": persona_id,
        "key_facts_with_refs": list(key_facts_with_refs or []),
        "source_event_ids": list(source_event_ids or []),
    }
    if participant_user_ids is not None:
        meta["participant_user_ids"] = list(participant_user_ids)
    if extra_meta:
        meta.update(extra_meta)
    return MemoryRecord(
        id=memory_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="bot", id=bot_id, name="和纱", role="bot"),
        object=EntityRef(kind="group", id=group_id, name="音乐社", role="group"),
        scope="group",
        session_id=f"{platform}:GroupMessage:{group_id}",
        platform=platform,
        group_id=group_id,
        visibility="group_public",
        lifecycle="stable_memory",
        owner_bot_id=bot_id,
        content=content,
        occurred_at=occurred_at,
        created_at=occurred_at,
        updated_at=occurred_at,
        metadata=meta,
    )


def _private_record(
    memory_id: str,
    *,
    user_id: str,
    bot_id: str = BOT_A,
    platform: str = PLATFORM,
    content: str = "私聊里说最近一直在练肖邦叙事曲。",
    memory_type: str = "conversation_summary",
    durability: str = "normal",
    occurred_at: str = "2026-12-08T10:00:00+00:00",
    persona_id: str = "default",
    extra_meta: dict | None = None,
) -> MemoryRecord:
    meta = {"owner_bot_id": bot_id, "persona_id": persona_id}
    if extra_meta:
        meta.update(extra_meta)
    return MemoryRecord(
        id=memory_id,
        memory_type=memory_type,
        subject=EntityRef(kind="user", id=user_id, name=user_id),
        object=EntityRef(kind="bot", id=bot_id, name="和纱"),
        scope="private",
        session_id=f"{platform}:FriendMessage:{user_id}",
        platform=platform,
        visibility="private_pair",
        lifecycle="stable_memory",
        owner_bot_id=bot_id,
        durability=durability,
        content=content,
        occurred_at=occurred_at,
        created_at=occurred_at,
        updated_at=occurred_at,
        metadata=meta,
    )


class MemoryPersonLinksAndBackfillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "memory_companion.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()
        self.addCleanup(self.store.close)

    def _service_stub(self) -> SimpleNamespace:
        store = self.store
        config = ConfigView({})

        async def _create_backup(*, trigger: str = "manual", note: str = "", pinned: bool = False):
            created = store.create_managed_backup_sync(
                trigger=trigger,
                note=note,
                pinned=pinned,
                auto_prune=True,
            )
            created.pop("path", None)
            return created

        return SimpleNamespace(
            store=store,
            config=config,
            data_dir=Path(self._tmp.name),
            create_backup=_create_backup,
        )

    async def _seed_batch_and_finish(
        self,
        *,
        batch_id: str,
        session_id: str,
        events: list[tuple[str, str, str]],
        record: MemoryRecord,
    ) -> str:
        """写入 timeline 事件、建立 summary_batch 并通过 finish_summary_batch 原子提交。"""
        event_ids: list[str] = []
        with self.store._lock, self.store._transaction_sync():
            now = utc_now()
            for eid, speaker_id, text in events:
                event_ids.append(eid)
                self.store._conn.execute(
                    """
                    INSERT INTO timeline(
                        id, event_type, session_id, scope, subject_id, object_id,
                        content, metadata, occurred_at, created_at, bot_id
                    ) VALUES (?, 'user_message', ?, 'group', ?, ?, ?, '{}', ?, ?, ?)
                    """,
                    (
                        eid,
                        session_id,
                        speaker_id,
                        record.group_id,
                        text,
                        record.occurred_at,
                        now,
                        record.owner_bot_id,
                    ),
                )
            self.store._conn.execute(
                """
                INSERT INTO summary_batches(
                    id, session_id, scope, state, automatic_calls, repair_used,
                    metadata, created_at, updated_at
                ) VALUES (?, ?, 'group', 'pending', 0, 0, '{}', ?, ?)
                """,
                (batch_id, session_id, now, now),
            )
            for eid in event_ids:
                self.store._conn.execute(
                    "INSERT INTO summary_batch_events(batch_id, event_id) VALUES (?, ?)",
                    (batch_id, eid),
                )
        return await self.store.finish_summary_batch(
            batch_id,
            event_ids,
            record=record,
        )

    async def test_schema_indexes_and_zero_memory_row_fanout(self) -> None:
        with self.store._lock:
            indexes = {
                row["name"]
                for row in self.store._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='memory_person_links'"
                ).fetchall()
            }
        self.assertTrue(
            {"idx_mpl_user_bot_occ", "idx_mpl_bot_role_user", "idx_mpl_memory"}.issubset(indexes)
        )

        # 一条 3 人参与的群聊摘要只能占 1 行 memories、1 行 FTS，绝不扇出复制 memories。
        rec = _group_summary_record(
            "mem-grp-1",
            participant_user_ids=["u_a", "u_b", "u_c"],
            key_facts_with_refs=[
                {"fact": "u_a 周末要去京都看红叶", "refs": ["ev-1"], "subject_ids": ["u_a"]},
                {"fact": "u_b 买了新键盘", "refs": ["ev-2"], "subject_ids": ["u_b"]},
            ],
        )
        await self.store.insert_memory(rec)

        with self.store._lock:
            mem_cnt = self.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            fts_cnt = self.store._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0]
            links = self.store._conn.execute(
                "SELECT user_id, link_role, fact_excerpt FROM memory_person_links "
                "WHERE memory_id='mem-grp-1' ORDER BY user_id, link_role"
            ).fetchall()
        self.assertEqual(1, mem_cnt)
        self.assertEqual(1, fts_cnt)
        self.assertEqual(
            [
                ("u_a", "fact_subject", "u_a 周末要去京都看红叶"),
                ("u_a", "participant", ""),
                ("u_b", "fact_subject", "u_b 买了新键盘"),
                ("u_b", "participant", ""),
                ("u_c", "participant", ""),
            ],
            [(r["user_id"], r["link_role"], r["fact_excerpt"]) for r in links],
        )

    async def test_dod1_new_group_user_appears_immediately_with_zero_assertions(self) -> None:
        """DoD 1：从未私聊的新群友在群聊触发 1 次摘要（0 断言）后立即出现在 /people。"""
        await self.store.upsert_identity(
            platform=PLATFORM,
            entity=EntityRef(kind="group", id="grp-music", name="轻音部群"),
        )
        await self.store.upsert_identity(
            platform=PLATFORM,
            entity=EntityRef(kind="user", id="new_member", name="阿明"),
        )
        ts = "2026-12-09T05:10:00+00:00"
        rec = _group_summary_record(
            "mem-grp-new",
            group_id="grp-music",
            occurred_at=ts,
            participant_user_ids=["new_member"],
            key_facts_with_refs=[
                {"fact": "阿明刚入坑黑胶唱片机", "refs": ["tl-1"], "subject_ids": ["new_member"]},
            ],
            source_event_ids=["tl-1"],
        )
        await self._seed_batch_and_finish(
            batch_id="sb-new-1",
            session_id=f"{PLATFORM}:GroupMessage:grp-music",
            events=[("tl-1", "new_member", "我昨天刚买了一台黑胶唱片机！")],
            record=rec,
        )

        cards = await self.store.list_person_cards(bot_id=BOT_A, sort="recent")
        self.assertEqual("ok", cards["state"])
        self.assertEqual(["new_member"], [c["user_id"] for c in cards["items"]])
        card = cards["items"][0]
        self.assertEqual("阿明", card["display_name"])
        self.assertEqual(ts, card["last_seen"])
        self.assertEqual(1, card["memory_count"])
        self.assertEqual(0, card["direct_memory_count"])
        self.assertEqual(1, card["group_memory_count"])
        self.assertGreaterEqual(card["weight"], 1)
        self.assertEqual("阿明刚入坑黑胶唱片机", card["top"][0]["content"])
        self.assertEqual("fact_subject", card["top"][0]["link_role"])
        self.assertEqual("轻音部群", card["top"][0]["group_name"])

        # Probe 5 绝不能把纯群聊关联人物误判成幽灵行。
        scan = run_health_clinic_scan_sync(self.store)
        p5 = next(p for p in scan["probes"] if p["probe_id"] == PROBE_GHOST_PERSON_WEIGHT_ROWS)
        self.assertTrue(p5["healthy"])

    async def test_dod2_existing_group_user_updates_last_seen_detail_and_caps_chatter_weight(self) -> None:
        """DoD 2：已有群友新参与群聊总结后 last_seen 立即跃升至 12 月，详情标注群名与事实片段，且纯水群刷屏受封顶约束。"""
        await self.store.upsert_identity(
            platform=PLATFORM,
            entity=EntityRef(kind="group", id="grp-dev", name="极客吹水群"),
        )
        await self.store.upsert_identity(
            platform=PLATFORM,
            entity=EntityRef(kind="user", id="old_friend", name="小周"),
        )
        # 11 月的旧断言
        old_assertion = MemoryRecord(
            id="asrt-nov",
            memory_type="assertion",
            subject=EntityRef(kind="user", id="old_friend", name="小周"),
            object=EntityRef(kind="bot", id=BOT_A),
            scope="group",
            group_id="grp-dev",
            platform=PLATFORM,
            visibility="group_public",
            lifecycle="stable_memory",
            owner_bot_id=BOT_A,
            content="小周喜欢喝手冲浅烘咖啡",
            occurred_at="2026-11-15T12:00:00+00:00",
            metadata={
                "profile_dimension": "preference",
                "profile_polarity": "positive",
                "profile_value": "手冲浅烘咖啡",
                "normalized_value": "手冲浅烘咖啡",
                "profile_cardinality": "multi",
                "assertion_evidence_refs": ["ev-old"],
            },
        )
        up = await self.store.upsert_assertion(old_assertion)
        self.assertTrue(up["ok"])
        await self.store.person_weight(user_id="old_friend", platform=PLATFORM, bot_id=BOT_A)

        # 12 月新群聊摘要（无新断言，有 fact_subject + participant）
        dec_ts = "2026-12-09T04:55:00+00:00"
        dec_rec = _group_summary_record(
            "mem-dec-1",
            group_id="grp-dev",
            occurred_at=dec_ts,
            content="群里大家讨论了周末去滑雪的装备和天气预报，小周说他新换了一块单板。",
            participant_user_ids=["old_friend"],
            key_facts_with_refs=[
                {"fact": "小周新换了一块单板准备周末去滑雪", "refs": ["tl-d1"], "subject_ids": ["old_friend"]},
            ],
            source_event_ids=["tl-d1"],
        )
        await self._seed_batch_and_finish(
            batch_id="sb-dec-1",
            session_id=f"{PLATFORM}:GroupMessage:grp-dev",
            events=[("tl-d1", "old_friend", "我刚换了块新单板，周末冲雪场！")],
            record=dec_rec,
        )

        cards = await self.store.list_person_cards(bot_id=BOT_A)
        card = next(c for c in cards["items"] if c["user_id"] == "old_friend")
        self.assertEqual(dec_ts, card["last_seen"])
        self.assertEqual(2, card["memory_count"])
        self.assertEqual(1, card["direct_memory_count"])
        self.assertEqual(1, card["group_memory_count"])

        detail = await self.store.person_panel_detail(user_id="old_friend", bot_id=BOT_A)
        self.assertEqual(2, detail["total"])
        self.assertEqual(1, detail["direct_count"])
        self.assertEqual(1, detail["group_count"])
        self.assertEqual({"subject": 1, "fact_subject": 1, "participant": 0}, detail["link_role_counts"])
        newest = detail["memories"][0]
        self.assertEqual("mem-dec-1", newest["id"])
        self.assertEqual("fact_subject", newest["link_role"])
        self.assertEqual("小周新换了一块单板准备周末去滑雪", newest["fact_excerpt"])
        self.assertEqual("极客吹水群", newest["group_name"])
        self.assertTrue(newest["is_shared_group"])

        # 纯路人冒泡刷屏 80 条 participant 摘要：有效广度受封顶约束，绝不会被刷成刻骨/重要人物。
        for i in range(80):
            await self.store.insert_memory(
                _group_summary_record(
                    f"mem-spam-{i}",
                    group_id="grp-dev",
                    occurred_at=f"2026-12-0{(i % 8) + 1}T01:{i % 60:02d}:00+00:00",
                    content=f"闲聊水群片段 {i}",
                    participant_user_ids=["chatter_only"],
                )
            )
        chatter_weight = await self.store.person_weight(
            user_id="chatter_only", platform=PLATFORM, bot_id=BOT_A, max_age_seconds=0
        )
        self.assertLess(chatter_weight["weight"], 45)
        self.assertNotIn(chatter_weight["band"], ("important", "imprint", "close"))

    async def test_dod3_scope_envelope_privacy_isolation_between_private_and_groups(self) -> None:
        """DoD 3：私聊隔离零污染、私聊隐私绝不泄入群聊人卡、群 A 事实绝不跨群泄入群 B。"""
        # 私聊隐私记忆
        await self.store.insert_memory(
            _private_record(
                "priv-secret",
                user_id="u_dual",
                content="私聊秘密：体检报告显示有点贫血。",
                occurred_at="2026-12-09T01:00:00+00:00",
            )
        )
        # 群 A 公开事实
        await self.store.insert_memory(
            _group_summary_record(
                "grp-a-sum",
                group_id="grp-A",
                content="群 A 聊天记录。",
                occurred_at="2026-12-09T02:00:00+00:00",
                participant_user_ids=["u_dual"],
                key_facts_with_refs=[
                    {"fact": "在群 A 推荐了一家拉面馆", "refs": ["e1"], "subject_ids": ["u_dual"]},
                ],
            )
        )
        # 群 B 公开事实
        await self.store.insert_memory(
            _group_summary_record(
                "grp-b-sum",
                group_id="grp-B",
                content="群 B 聊天记录。",
                occurred_at="2026-12-09T03:00:00+00:00",
                participant_user_ids=["u_dual"],
                key_facts_with_refs=[
                    {"fact": "在群 B 分享了摄影器材清单", "refs": ["e2"], "subject_ids": ["u_dual"]},
                ],
            )
        )

        # 1) 私聊人物卡（未开启 allow_group_public_in_private）：只看到私聊记忆，0 群聊摘要混入！
        priv_env = ScopeEnvelope.from_fields(
            owner_bot_id=BOT_A,
            persona_id="default",
            scope="private",
            platform=PLATFORM,
            session_id=f"{PLATFORM}:FriendMessage:u_dual",
            user_id="u_dual",
        )
        priv_snap = await self.store.person_snapshot(
            user_id="u_dual",
            platform=PLATFORM,
            bot_id=BOT_A,
            scope="private",
            session_id=f"{PLATFORM}:FriendMessage:u_dual",
            persona_id="default",
            allow_group_public_in_private=False,
            envelope=priv_env,
        )
        priv_ids = [m["id"] for m in priv_snap["memories"]]
        self.assertEqual(["priv-secret"], priv_ids)

        # 2) 群 A 人物卡：只能看到群 A 的 fact_subject，绝不泄露私聊秘密，也绝不跨群泄露群 B 事实！
        grp_a_env = ScopeEnvelope.from_fields(
            owner_bot_id=BOT_A,
            persona_id="default",
            scope="group",
            platform=PLATFORM,
            group_id="grp-A",
            session_id=f"{PLATFORM}:GroupMessage:grp-A",
            user_id="u_dual",
        )
        grp_a_snap = await self.store.person_snapshot(
            user_id="u_dual",
            platform=PLATFORM,
            bot_id=BOT_A,
            scope="group",
            group_id="grp-A",
            session_id=f"{PLATFORM}:GroupMessage:grp-A",
            persona_id="default",
            envelope=grp_a_env,
        )
        grp_a_contents = [m["content"] for m in grp_a_snap["memories"]]
        self.assertEqual(["在群 A 推荐了一家拉面馆"], grp_a_contents)
        self.assertNotIn("私聊秘密", " ".join(grp_a_contents))
        self.assertNotIn("群 B", " ".join(grp_a_contents))

    async def test_dod4_unlink_erase_and_merge_legacy_bots_preserve_shared_group_memories(self) -> None:
        """DoD 4：单条解绑与整人擦除绝不伤害群友 B 的共享摘要，且 merge_legacy_person_bots 同步更新 bot_id。"""
        shared_rec = _group_summary_record(
            "mem-shared-ab",
            group_id="grp-shared",
            content="A 和 B 一起约了周五去听音乐会。",
            participant_user_ids=["user_a", "user_b"],
            key_facts_with_refs=[
                {"fact": "user_a 抢到了音乐会前排票", "refs": ["e1"], "subject_ids": ["user_a"]},
                {"fact": "user_b 负责买周边场刊", "refs": ["e2"], "subject_ids": ["user_b"]},
            ],
        )
        await self.store.insert_memory(shared_rec)
        await self.store.insert_memory(_private_record("priv-a", user_id="user_a", content="A 的私聊记忆"))
        await self.store.person_weight(user_id="user_a", platform=PLATFORM, bot_id=BOT_A)
        await self.store.person_weight(user_id="user_b", platform=PLATFORM, bot_id=BOT_A)

        # 1) 单条解绑 API（POST /person/unlink）：仅解绑 user_a，user_b 与群聊摘要本体完好无损。
        api = PluginPageApi(SimpleNamespace(service=SimpleNamespace(store=self.store)))
        fake_req = SimpleNamespace(
            get_json=AsyncMock(return_value={"user_id": "user_a", "memory_id": "mem-shared-ab", "bot_id": BOT_A})
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ):
            resp = await api.person_unlink()
        self.assertEqual(200, resp.status_code)
        self.assertEqual("unlinked", resp.payload["mode"])
        self.assertTrue(resp.payload["suppressed"])

        detail_a = await self.store.person_panel_detail(user_id="user_a", bot_id=BOT_A)
        detail_b = await self.store.person_panel_detail(user_id="user_b", bot_id=BOT_A)
        self.assertEqual(["priv-a"], [m["id"] for m in detail_a["memories"]])
        self.assertEqual(["mem-shared-ab"], [m["id"] for m in detail_b["memories"]])

        # 即使强制重跑回溯，已屏蔽的 user_a 绝不会死灰复燃！
        await self.store.backfill_memory_person_links(force=True, refresh_weights=False)
        detail_a_after_bf = await self.store.person_panel_detail(user_id="user_a", bot_id=BOT_A)
        self.assertEqual(["priv-a"], [m["id"] for m in detail_a_after_bf["memories"]])

        # 2) 整人擦除 user_a：删掉 A 的全部痕迹，但共享群聊摘要本体与 B 的关联 100% 完好！
        erase_res = await self.store.erase_person_data(user_id="user_a")
        self.assertTrue(erase_res["ok"])
        with self.store._lock:
            shared_exists = self.store._conn.execute(
                "SELECT COUNT(*) FROM memories WHERE id='mem-shared-ab'"
            ).fetchone()[0]
            a_links = self.store._conn.execute(
                "SELECT COUNT(*) FROM memory_person_links WHERE user_id='user_a'"
            ).fetchone()[0]
            a_sups = self.store._conn.execute(
                "SELECT COUNT(*) FROM memory_person_link_suppressions WHERE user_id='user_a'"
            ).fetchone()[0]
        self.assertEqual(1, shared_exists)
        self.assertEqual(0, a_links)
        self.assertEqual(0, a_sups)
        await self.store.backfill_memory_person_links(force=True, refresh_weights=False)
        detail_a_after_erase = await self.store.person_panel_detail(user_id="user_a", bot_id=BOT_A)
        self.assertEqual([], detail_a_after_erase["memories"])
        detail_b_after_erase = await self.store.person_panel_detail(user_id="user_b", bot_id=BOT_A)
        self.assertEqual(["mem-shared-ab"], [m["id"] for m in detail_b_after_erase["memories"]])

        # 3) merge_legacy_person_bots 同步更新 memory_person_links.bot_id
        legacy_rec = _group_summary_record(
            "mem-legacy-bot",
            bot_id="",
            group_id="grp-shared",
            participant_user_ids=["user_legacy"],
        )
        await self.store.insert_memory(legacy_rec)
        await self.store.person_weight(user_id="user_legacy", platform=PLATFORM, bot_id="")
        merge_res = await self.store.merge_legacy_person_bots(target_bot_id=BOT_A, source_bot_ids=("",))
        self.assertTrue(merge_res["ok"])
        self.assertGreaterEqual(merge_res["updated_person_links"], 1)
        with self.store._lock:
            link_bots = {
                r["bot_id"]
                for r in self.store._conn.execute(
                    "SELECT bot_id FROM memory_person_links WHERE memory_id='mem-legacy-bot'"
                ).fetchall()
            }
        self.assertEqual({BOT_A}, link_bots)

    async def test_dod5_zero_token_backfill_tombstone_recovery_manual_weight_preservation_and_probe7(self) -> None:
        """DoD 5：0-Token 分批无损回溯（含 timeline + message_source_tombstones）+ 人工分量 0 漂移 + Probe 7 全闭环。"""
        now = utc_now()
        # 1) 构造 3 种历史群聊摘要（绕过实时链接写入以模拟升级前的历史库）
        with self.store._lock, self.store._transaction_sync():
            # 存活 timeline（模拟 11 月下旬未清理原文）
            self.store._conn.execute(
                """
                INSERT INTO timeline(id, event_type, session_id, scope, subject_id, object_id, content, metadata, occurred_at, created_at, bot_id)
                VALUES ('tl-live-1', 'user_message', 's1', 'group', 'u_nov_late', 'g1', '我买了新吉他', '{}', '2026-11-25T10:00:00+00:00', ?, ?)
                """,
                (now, BOT_A),
            )
            # 仅剩墓碑（模拟 11 月上旬 30 天清理后的 message_source_tombstones）
            self.store._conn.execute(
                """
                INSERT INTO message_source_tombstones(
                    source_id, event_type, scope, session_id, subject_id, object_id,
                    message_id, platform, owner_bot_id, persona_id, deleted_at
                ) VALUES ('tl-tomb-1', 'user_message', 'group', 's1', 'u_nov_early', 'g1', 'm1', ?, ?, 'default', ?)
                """,
                (PLATFORM, BOT_A, now),
            )

            # 摘要 A（12 月，带 participant_user_ids + subject_ids）
            meta_dec = json.dumps(
                {
                    "participant_user_ids": ["u_dec", "u_manual"],
                    "key_facts_with_refs": [
                        {"fact": "u_dec 正在备考日语 N1", "refs": ["x1"], "subject_ids": ["u_dec"]}
                    ],
                },
                ensure_ascii=False,
            )
            # 摘要 B（11 月下旬，仅带 source_event_ids + key_facts_with_refs[].refs 无 subject_ids）
            meta_nov_late = json.dumps(
                {
                    "source_event_ids": ["tl-live-1"],
                    "key_facts_with_refs": [
                        {"fact": "买了新吉他", "refs": ["tl-live-1"]}
                    ],
                },
                ensure_ascii=False,
            )
            # 摘要 C（11 月上旬，仅带 source_event_ids，原文已进 message_source_tombstones）
            meta_nov_early = json.dumps({"source_event_ids": ["tl-tomb-1"]}, ensure_ascii=False)

            for mid, ts, meta_json in (
                ("hist-dec", "2026-12-09T04:00:00+00:00", meta_dec),
                ("hist-nov-late", "2026-11-25T10:05:00+00:00", meta_nov_late),
                ("hist-nov-early", "2026-11-10T09:00:00+00:00", meta_nov_early),
            ):
                self.store._conn.execute(
                    """
                    INSERT INTO memories(
                        id, memory_type, subject_kind, subject_id, subject_name,
                        object_kind, object_id, object_name, scope, session_id, platform,
                        group_id, visibility, lifecycle, validity_status, content,
                        owner_bot_id, metadata, occurred_at, created_at, updated_at
                    ) VALUES (?, 'conversation_summary', 'bot', ?, '和纱', 'group', 'g1', '主群',
                              'group', 's1', ?, 'g1', 'group_public', 'stable_memory', 'active',
                              '历史群聊摘要内容', ?, ?, ?, ?, ?)
                    """,
                    (mid, BOT_A, PLATFORM, BOT_A, meta_json, ts, ts, ts),
                )

            # 预置人工分量（source='user'，weight=74，correction=14）与冻结自动分量（停在 11-16）
            self.store._conn.execute(
                """
                INSERT INTO person_weights(bot_id, platform, user_id, weight, base, correction, band, source, components, created_at, updated_at)
                VALUES
                    (?, ?, 'u_manual', 74, 60.0, 14, 'important', 'user', '{"memory_count": 5}', '2026-11-16T19:34:16+00:00', '2026-11-30T15:18:07+00:00'),
                    (?, ?, 'u_dec', 20, 20.0, 0, 'acquaintance', 'auto', '{"memory_count": 1}', '2026-11-16T19:34:16+00:00', '2026-11-16T19:34:16+00:00')
                """,
                (BOT_A, PLATFORM, BOT_A, PLATFORM),
            )
            # 模拟升级前未写 backfill 标记
            self.store._conn.execute(
                "DELETE FROM schema_metadata WHERE key = ?",
                (MemoryStore.MEMORY_PERSON_LINKS_BACKFILL_KEY,),
            )

        # 2) Health Clinic Probe 7 只读扫描必须精准报警
        scan = await run_health_clinic_scan(self.store)
        self.assertIn(PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS, HEALTH_CLINIC_PROBES)
        p7 = next(p for p in scan["probes"] if p["probe_id"] == PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS)
        self.assertFalse(p7["healthy"])
        self.assertTrue(p7["fixable"])
        self.assertGreaterEqual(p7["affected_count"], 3)

        # 干跑预览必须纯只读
        preview = preview_health_clinic_fix_sync(self.store, PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS)
        self.assertTrue(preview["dry_run"])
        self.assertFalse(preview["already_healthy"])
        self.assertEqual(3, preview["counts"]["unlinked_group_summaries"])
        self.assertEqual(1, preview["counts"]["manual_weights_preserved"])
        with self.store._lock:
            self.assertEqual(0, self.store._conn.execute("SELECT COUNT(*) FROM memory_person_links").fetchone()[0])

        # 3) 执行一键自愈（冷备前置 + 分批 0-Token 回溯 + 刷新自动分量）
        service = self._service_stub()
        fix = await apply_health_clinic_fix(
            self.store, service, PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS
        )
        self.assertTrue(fix["ok"])
        self.assertFalse(fix["already_healthy"])
        self.assertIsNotNone(fix["backup"])
        self.assertEqual(3, fix["details"]["group_summaries_linked"])

        # 核验 3 条群聊摘要 100% 恢复，含墓碑回溯与 refs 反查 fact_subject
        with self.store._lock:
            rows = self.store._conn.execute(
                "SELECT memory_id, user_id, link_role, fact_excerpt FROM memory_person_links "
                "ORDER BY memory_id, user_id, link_role"
            ).fetchall()
            manual_row = self.store._conn.execute(
                "SELECT weight, base, correction, band, source, updated_at FROM person_weights WHERE user_id='u_manual'"
            ).fetchone()
            marker_val = self.store._conn.execute(
                "SELECT value FROM schema_metadata WHERE key=?",
                (MemoryStore.MEMORY_PERSON_LINKS_BACKFILL_KEY,),
            ).fetchone()["value"]
        self.assertEqual("v1", marker_val)
        link_triples = {(r["memory_id"], r["user_id"], r["link_role"]) for r in rows}
        self.assertIn(("hist-dec", "u_dec", "fact_subject"), link_triples)
        self.assertIn(("hist-dec", "u_manual", "participant"), link_triples)
        self.assertIn(("hist-nov-late", "u_nov_late", "fact_subject"), link_triples)
        self.assertIn(("hist-nov-late", "u_nov_late", "participant"), link_triples)
        self.assertIn(("hist-nov-early", "u_nov_early", "participant"), link_triples)

        # 人工分量 0 漂移（weight/base/correction/band/source/updated_at 一字不改！）
        self.assertEqual(74, manual_row["weight"])
        self.assertEqual(60.0, manual_row["base"])
        self.assertEqual(14, manual_row["correction"])
        self.assertEqual("important", manual_row["band"])
        self.assertEqual("user", manual_row["source"])
        self.assertEqual("2026-11-30T15:18:07+00:00", manual_row["updated_at"])

        # 缺失的新群友（u_nov_late / u_nov_early）已自动建档进入 /people！
        cards = await self.store.list_person_cards(bot_id=BOT_A)
        card_uids = {c["user_id"] for c in cards["items"]}
        self.assertTrue({"u_dec", "u_manual", "u_nov_late", "u_nov_early"}.issubset(card_uids))

        # 幂等复验：Probe 7 转绿，重复修复与重复 backfill 均为零写入。
        p7_after = next(
            p for p in fix["scan"]["probes"] if p["probe_id"] == PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS
        )
        self.assertTrue(p7_after["healthy"])
        repeat_fix = await apply_health_clinic_fix(
            self.store, service, PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS
        )
        self.assertTrue(repeat_fix["already_healthy"])
        repeat_bf = await self.store.backfill_memory_person_links(force=False)
        self.assertTrue(repeat_bf["skipped"])

    async def test_explain_query_plan_uses_idx_mpl_with_zero_full_scans_and_zero_json_scan(self) -> None:
        """性能红线守卫：多千行 ANALYZE 后，全部人物查询 100% 走 idx_mpl_*，0 FULL TABLE SCAN、0 运行时 JSON 解码扫描。"""
        with self.store._lock, self.store._transaction_sync():
            conn = self.store._conn
            mem_rows = []
            mpl_rows = []
            for i in range(1500):
                mid = f"perf-mem-{i:04d}"
                is_grp = i % 2 == 0
                scope = "group" if is_grp else "private"
                gid = f"grp-{i % 10}" if is_grp else ""
                uid = f"u-{i % 40}"
                bot = f"bot-{i % 3}"
                ts = f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}T{i % 24:02d}:{i % 60:02d}:00+00:00"
                mem_rows.append((
                    mid,
                    "conversation_summary" if is_grp else "assertion",
                    scope,
                    PLATFORM,
                    f"s-{i % 20}",
                    gid,
                    bot,
                    "bot" if is_grp else "user",
                    bot if is_grp else uid,
                    "和纱" if is_grp else uid,
                    "group" if is_grp else "bot",
                    gid if is_grp else bot,
                    gid if is_grp else "和纱",
                    f"性能守卫测试记忆 {i}",
                    "active",
                    "auto",
                    "stable_memory",
                    "group_public" if is_grp else "private_pair",
                    "normal",
                    0.7,
                    ts,
                    ts,
                    ts,
                ))
                if is_grp:
                    mpl_rows.append((mid, uid, bot, PLATFORM, "group", gid, "fact_subject", f"事实 {i}", ts, ts, ts))
                    mpl_rows.append((mid, uid, bot, PLATFORM, "group", gid, "participant", "", ts, ts, ts))
                    mpl_rows.append((mid, f"u-{(i + 1) % 40}", bot, PLATFORM, "group", gid, "participant", "", ts, ts, ts))
                else:
                    mpl_rows.append((mid, uid, bot, PLATFORM, "private", "", "subject", "", ts, ts, ts))
            conn.executemany(
                """
                INSERT INTO memories(
                    id, memory_type, scope, platform, session_id, group_id, owner_bot_id,
                    subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                    content, validity_status, review_status, lifecycle, visibility,
                    durability, importance, occurred_at, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                mem_rows,
            )
            conn.executemany(
                """
                INSERT INTO memory_person_links(
                    memory_id, user_id, bot_id, platform, scope, group_id,
                    link_role, fact_excerpt, occurred_at, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                mpl_rows,
            )
            conn.execute("ANALYZE")

        hi_sql = MemoryStore._MPL_HIGHEST_ROLE_EXISTS_SQL
        queries = [
            (
                "list_person_cards_stats",
                """
                SELECT mpl.user_id, mpl.bot_id,
                       COUNT(DISTINCT mpl.memory_id) AS memory_count,
                       MAX(mpl.occurred_at) AS last_at
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE mpl.user_id IN (?, ?, ?)
                  AND mpl.bot_id IN (?, '')
                  AND m.lifecycle!='archived'
                  AND COALESCE(m.validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                GROUP BY mpl.user_id, mpl.bot_id
                """,
                ("u-0", "u-1", "u-2", "bot-0"),
            ),
            (
                "person_panel_detail_list",
                f"""
                SELECT m.id, m.content, mpl.link_role, mpl.fact_excerpt, mpl.occurred_at
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE mpl.user_id=? AND mpl.bot_id=?
                  AND {hi_sql}
                  AND m.lifecycle!='archived'
                  AND COALESCE(m.validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                ORDER BY mpl.occurred_at DESC
                LIMIT 80
                """,
                ("u-0", "bot-0"),
            ),
            (
                "person_top_memories_batch",
                f"""
                WITH ranked AS (
                    SELECT mpl.user_id, m.id, mpl.link_role, mpl.occurred_at,
                           ROW_NUMBER() OVER (
                               PARTITION BY mpl.user_id
                               ORDER BY mpl.occurred_at DESC
                           ) AS rn
                    FROM memory_person_links mpl
                    JOIN memories m ON m.id = mpl.memory_id
                    WHERE mpl.user_id IN (?, ?, ?)
                      AND mpl.bot_id IN (?, '')
                      AND {hi_sql}
                      AND m.lifecycle!='archived'
                      AND COALESCE(m.validity_status, 'active') NOT IN
                          ('archived', 'deleted', 'superseded', 'quarantined')
                )
                SELECT user_id, id, link_role, occurred_at FROM ranked WHERE rn <= 3
                """,
                ("u-0", "u-1", "u-2", "bot-0"),
            ),
            (
                "person_weight_stats",
                f"""
                SELECT COUNT(*) AS total, MAX(mpl.occurred_at) AS last_at
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE mpl.user_id=? AND mpl.bot_id IN (?, '')
                  AND {hi_sql}
                  AND m.lifecycle!='archived'
                  AND COALESCE(m.validity_status, 'active') NOT IN
                      ('archived', 'deleted', 'superseded', 'quarantined')
                """,
                ("u-0", "bot-0"),
            ),
            (
                "person_snapshot_same_group_facts",
                """
                SELECT m.id, mpl.fact_excerpt
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE mpl.user_id=? AND mpl.link_role='fact_subject'
                  AND mpl.scope='group' AND mpl.group_id=?
                  AND m.scope='group' AND m.group_id=?
                  AND m.lifecycle!='archived'
                ORDER BY mpl.occurred_at DESC
                LIMIT 9
                """,
                ("u-0", "grp-0", "grp-0"),
            ),
        ]

        with self.store._read_conn_sync() as conn:
            for name, sql, params in queries:
                with self.subTest(query=name):
                    low = sql.lower()
                    self.assertNotIn("json_each", low)
                    self.assertNotIn("json_extract", low)
                    plan = _explain(conn, sql, params)
                    scans = _base_table_full_scans(plan, {"memories", "memory_person_links"})
                    self.assertEqual([], scans, f"{name} 出现全表扫描: {plan}")
                    joined_plan = "\n".join(plan)
                    self.assertIn("idx_mpl_user_bot_occ", joined_plan, f"{name} 未命中 idx_mpl_user_bot_occ: {plan}")

    def test_people_js_renders_group_badges_filters_and_routes_shared_unlink(self) -> None:
        """前端专项验证：来源微徽标、群聊事实折叠展开、来源筛选切换与共享群聊记忆走 /person/unlink。"""
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required")
        harness = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8");

(async () => {
  const nodes = {};
  let forgetButtons = [];
  let filterButtons = [];
  const posts = [];
  const makeNode = (id) => {
    const attrs = {};
    const listeners = {};
    const classes = new Set();
    const node = {
      id,
      hidden: id === "drawer" || id === "scrim" || id === "toast",
      _html: "",
      textContent: "",
      value: "",
      scrollTop: 0,
      disabled: false,
      attrs,
      dataset: {},
      classList: {
        toggle(name, force) { if (force) classes.add(name); else classes.delete(name); return Boolean(force); },
        contains(name) { return classes.has(name); },
      },
      get innerHTML() { return this._html; },
      set innerHTML(v) {
        this._html = String(v);
        if (id === "drawerBody" || id === "drawerMemoryList") {
          const reForget = /data-forget="([^"]+)"\s+data-shared-group="([^"]+)"/g;
          forgetButtons = [...this._html.matchAll(reForget)].map((m) => {
            const btn = makeNode(`forget_${m[1]}`);
            btn.dataset = { forget: m[1], sharedGroup: m[2] };
            return btn;
          });
          if (id === "drawerBody") {
            const reFilter = /data-mem-filter="([^"]+)"/g;
            filterButtons = [...this._html.matchAll(reFilter)].map((m) => {
              const btn = makeNode(`filter_${m[1]}`);
              btn.dataset = { memFilter: m[1] };
              return btn;
            });
          }
        }
      },
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
      dispatch(type, evt) { return Promise.all((listeners[type] || []).map((fn) => fn(evt || {}))); },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      contains() { return false; },
      querySelectorAll(sel) {
        if (sel === "[data-forget]") return forgetButtons;
        if (sel === "[data-mem-filter]") return filterButtons;
        return [];
      },
      focus() {},
    };
    if (id === "personConfirm") {
      let onClose = null;
      node.open = false;
      node.showModal = () => { node.open = true; };
      node.addEventListener = (type, fn) => { if (type === "close") onClose = fn; };
      node.close = (value) => {
        node.open = false;
        if (value !== undefined) node.returnValue = value;
        const h = onClose;
        onClose = null;
        if (h) h();
      };
    }
    return node;
  };

  let memories = [
    {
      id: "m_grp_fact",
      content: "整段群聊摘要：大家聊了很久，最后阿明说周末要去练琴。",
      fact_excerpt: "阿明周末要去琴房练肖邦",
      link_role: "fact_subject",
      scope: "group",
      group_id: "g1",
      group_name: "轻音部<script>",
      is_shared_group: true,
      tier: "normal",
      memory_type: "conversation_summary",
      occurred_at: "2026-12-09",
    },
    {
      id: "m_priv_assert",
      content: "阿明喜欢蓝山咖啡",
      fact_excerpt: "",
      link_role: "subject",
      scope: "private",
      group_id: "",
      group_name: "",
      is_shared_group: false,
      tier: "important",
      memory_type: "assertion",
      occurred_at: "2026-11-20",
    },
  ];

  const bridge = {
    onContext() { return () => {}; },
    apiGet(endpoint) {
      if (endpoint === "page/ui-preferences") return Promise.resolve({ success: true, data: { dark_mode: true } });
      if (endpoint === "page/ui/csrf") return Promise.resolve({ success: true, data: { token: "csrf-1" } });
      if (endpoint === "page/people") return Promise.resolve({ success: true, data: { items: [], total: 0, bots: [] } });
      if (endpoint === "page/person") {
        return Promise.resolve({
          success: true,
          data: {
            user_id: "u_ming",
            display_name: "阿明",
            platform: "aiocqhttp",
            profile: {},
            weight: { weight: 32, band: "familiar", band_label: "熟人" },
            total: memories.length,
            direct_count: memories.filter((m) => !m.is_shared_group).length,
            group_count: memories.filter((m) => m.is_shared_group).length,
            memories: memories.slice(),
          },
        });
      }
      return Promise.resolve({ success: true, data: {} });
    },
    apiPost(endpoint, body) {
      posts.push({ endpoint, body });
      if (endpoint === "page/person/unlink") {
        memories = memories.filter((m) => m.id !== body.memory_id);
        return Promise.resolve({ success: true, data: { ok: true, mode: "unlinked" } });
      }
      if (endpoint === "page/memory/update") {
        return Promise.resolve({ success: true, data: { ok: true } });
      }
      return Promise.resolve({ success: true, data: {} });
    },
  };

  const ctx = vm.createContext({
    location: { search: "", origin: "null" },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    document: {
      documentElement: { dataset: {} },
      activeElement: null,
      getElementById(id) { return nodes[id] || (nodes[id] = makeNode(id)); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {},
    },
    window: { AstrBotPluginPage: bridge, addEventListener() {} },
  });
  vm.runInContext(source, ctx);
  await new Promise((r) => setTimeout(r, 20));
  await vm.runInContext('openPerson("u_ming", "aiocqhttp", "bot-main")', ctx);

  const initialHtml = nodes.drawerBody.innerHTML;
  // 切到仅群聊筛选
  const groupPill = filterButtons.find((b) => b.dataset.memFilter === "group");
  await groupPill.dispatch("click");
  const groupOnlyHtml = nodes.drawerMemoryList.innerHTML;

  // 点击共享群聊记录的「让她忘掉这条」 -> 必须走 page/person/unlink！
  const p1 = forgetButtons[0].dispatch("click");
  nodes.personConfirm.close("confirm");
  await p1;

  // 点击私聊断言的「让她忘掉这条」 -> 保持走 page/memory/update！
  const p2 = forgetButtons[0].dispatch("click");
  nodes.personConfirm.close("confirm");
  await p2;

  process.stdout.write(JSON.stringify({ initialHtml, groupOnlyHtml, posts }));
})();
"""
        proc = subprocess.run(
            [node, "-e", harness, str(PEOPLE_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(0, proc.returncode, f"Node harness failed:\n{proc.stderr}\n{proc.stdout}")
        out = json.loads(proc.stdout)
        self.assertIn("群聊 · 轻音部&lt;script&gt;", out["initialHtml"])
        self.assertNotIn("<script>", out["initialHtml"])
        self.assertIn("群聊事实", out["initialHtml"])
        self.assertIn("阿明周末要去琴房练肖邦", out["initialHtml"])
        self.assertIn("展开完整群聊摘要", out["initialHtml"])
        self.assertIn("断言", out["initialHtml"])
        self.assertIn("阿明周末要去琴房练肖邦", out["groupOnlyHtml"])
        self.assertNotIn("蓝山咖啡", out["groupOnlyHtml"])
        self.assertEqual("page/person/unlink", out["posts"][0]["endpoint"])
        self.assertEqual("m_grp_fact", out["posts"][0]["body"]["memory_id"])
        self.assertEqual("u_ming", out["posts"][0]["body"]["user_id"])
        self.assertEqual("page/memory/update", out["posts"][1]["endpoint"])
        self.assertEqual("m_priv_assert", out["posts"][1]["body"]["id"])


if __name__ == "__main__":
    unittest.main()
