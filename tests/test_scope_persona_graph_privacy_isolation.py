from __future__ import annotations

"""Full-chain privacy isolation regression suite covering:
1. ScopeEnvelope unified boundary contract
2. Cross-scope / cross-persona deduplication & monotonic sensitivity merge
3. Multi-persona isolation across assertions, open loops, summaries, and person snapshots
4. Group person card strict whitelist, scoped identity relations, and unified redaction
5. Knowledge graph safe schema migration, 1-hop visibility, and zombie edge cleanup
6. Cross-window continuity guards, VisibilityPolicy unified bot precondition, and cache keys
"""

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.assertions import ASSERTION_MEMORY_TYPE
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.person_card import (
    build_person_card,
    render_person_card,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.scope_envelope import (
    ScopeEnvelope,
    max_sensitivity,
    normalize_owner_bot_id,
    normalize_platform_family,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


LEGACY_KG_SCHEMA = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    memory_type TEXT NOT NULL,
    subject_kind TEXT NOT NULL DEFAULT '',
    subject_id TEXT NOT NULL DEFAULT '',
    subject_name TEXT NOT NULL DEFAULT '',
    subject_role TEXT NOT NULL DEFAULT '',
    object_kind TEXT NOT NULL DEFAULT '',
    object_id TEXT NOT NULL DEFAULT '',
    object_name TEXT NOT NULL DEFAULT '',
    object_role TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT '',
    sayability TEXT NOT NULL DEFAULT '',
    reality_level TEXT NOT NULL DEFAULT '',
    lifecycle TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    importance REAL NOT NULL DEFAULT 0.3,
    owner_bot_id TEXT NOT NULL DEFAULT '',
    validity_status TEXT NOT NULL DEFAULT 'active',
    valid_from TEXT NOT NULL DEFAULT '',
    valid_to TEXT NOT NULL DEFAULT '',
    salience REAL NOT NULL DEFAULT 0.3,
    durability TEXT NOT NULL DEFAULT 'normal',
    sensitivity TEXT NOT NULL DEFAULT 'private',
    reinforcement_score REAL NOT NULL DEFAULT 0.0,
    injection_count INTEGER NOT NULL DEFAULT 0,
    last_injected_at TEXT NOT NULL DEFAULT '',
    canonical_key TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'auto',
    tags TEXT NOT NULL DEFAULT '[]',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL DEFAULT '',
    last_accessed_at TEXT NOT NULL DEFAULT '',
    access_count INTEGER NOT NULL DEFAULT 0,
    source_plugin TEXT NOT NULL DEFAULT '',
    import_batch_id TEXT NOT NULL DEFAULT '',
    content_fingerprint TEXT NOT NULL DEFAULT '',
    merged_count INTEGER NOT NULL DEFAULT 1,
    supersedes_id TEXT NOT NULL DEFAULT '',
    subject_person_id TEXT NOT NULL DEFAULT '',
    identity_assurance TEXT NOT NULL DEFAULT ''
);
CREATE TABLE knowledge_nodes (
    id TEXT PRIMARY KEY,
    node_type TEXT NOT NULL DEFAULT '',
    node_key TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(node_type, node_key, scope, session_id)
);
CREATE TABLE knowledge_edges (
    id TEXT PRIMARY KEY,
    source_node_id TEXT NOT NULL DEFAULT '',
    target_node_id TEXT NOT NULL DEFAULT '',
    relation_type TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    source_memory_id TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    review_status TEXT NOT NULL DEFAULT 'auto',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(source_node_id, target_node_id, relation_type, source_memory_id)
);
"""


def _make_memory(
    memory_id: str,
    *,
    content: str = "用户非常喜欢在雨天看书和喝热拿铁。",
    evidence: str = "原始聊天证据。",
    scope: str = "private",
    visibility: str = "private_pair",
    group_id: str = "",
    session_id: str = "qq:FriendMessage:u1",
    platform: str = "qq",
    user_id: str = "u1",
    bot_id: str = "bot-1",
    persona_id: str = "",
    memory_type: str = "explicit_memory",
    lifecycle: str = "stable_memory",
    validity_status: str = "active",
    valid_to: str = "",
    sensitivity: str = "internal",
    metadata: dict | None = None,
    tags: list[str] | None = None,
    content_fingerprint: str = "",
) -> MemoryRecord:
    meta = {"owner_bot_id": bot_id}
    if persona_id:
        meta["persona_id"] = persona_id
    if metadata:
        meta.update(metadata)
    return MemoryRecord(
        id=memory_id,
        memory_type=memory_type,
        subject=EntityRef(kind="user", id=user_id, name="小王"),
        object=EntityRef.bot_self(bot_id),
        scope=scope,
        session_id=session_id,
        platform=platform,
        group_id=group_id,
        visibility=visibility,
        sayability="direct",
        reality_level="real_user_fact",
        lifecycle=lifecycle,
        validity_status=validity_status,
        valid_to=valid_to,
        sensitivity=sensitivity,
        content=content,
        evidence=evidence,
        confidence=0.85,
        importance=0.75,
        owner_bot_id=bot_id,
        tags=list(tags or []),
        metadata=meta,
        content_fingerprint=content_fingerprint,
    )


class ScopeEnvelopeContractTests(unittest.TestCase):
    def test_normalization_sensitivity_and_domain_keys(self) -> None:
        self.assertEqual("qq", normalize_platform_family("aiocqhttp"))
        self.assertEqual("qq", normalize_platform_family("onebot_qq"))
        self.assertEqual("telegram", normalize_platform_family("Telegram"))
        self.assertEqual("", normalize_platform_family("unknown"))

        self.assertEqual("", normalize_owner_bot_id("self", "qq"))
        self.assertEqual("", normalize_owner_bot_id("QQ", "qq"))
        self.assertEqual("bot-1", normalize_owner_bot_id("bot-1", "qq"))

        self.assertEqual("private", max_sensitivity("public", "internal", "private"))
        self.assertEqual("restricted", max_sensitivity("private", "restricted"))
        self.assertEqual("private", max_sensitivity("private", "public"))
        self.assertEqual("restricted", max_sensitivity("internal", "unrecognized_level"))

        env_qq = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p1", scope="private",
            visibility="private_pair", platform="qq",
        )
        env_onebot = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p1", scope="private",
            visibility="private_pair", platform="aiocqhttp",
        )
        env_group = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p1", scope="group",
            visibility="group_public", platform="qq", group_id="g1",
        )
        env_p2 = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p2", scope="private",
            visibility="private_pair", platform="qq",
        )
        self.assertTrue(env_qq.can_dedup_merge_with(env_onebot))
        self.assertFalse(env_qq.can_dedup_merge_with(env_group))
        self.assertFalse(env_qq.can_dedup_merge_with(env_p2))
        self.assertEqual(("b1", "p1", "group", "g1"), env_group.relation_bucket_tuple())
        self.assertEqual(("b1", "p1", "private", ""), env_qq.relation_bucket_tuple())


class DedupMergeIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MemoryStore(Path(self.tmp.name) / "memory.db")
        self.store.initialize()
        self.addCleanup(self.store.close)

    async def test_private_evidence_never_merges_into_group_public_memory(self) -> None:
        shared_content = "用户非常喜欢布偶猫并且计划年底再养一只。"
        group_id = await self.store.insert_memory(
            _make_memory(
                "mem-group-public",
                content=shared_content,
                evidence="群里公开说喜欢布偶猫。",
                scope="group",
                visibility="group_public",
                group_id="g1",
                session_id="qq:GroupMessage:g1",
                sensitivity="public",
            )
        )
        private_id = await self.store.insert_memory(
            _make_memory(
                "mem-private-secret",
                content=shared_content,
                evidence="私聊绝密证据：昨晚因为情绪低落抱着猫哭了一夜。",
                scope="private",
                visibility="private_pair",
                group_id="",
                session_id="qq:FriendMessage:u1",
                sensitivity="private",
            )
        )

        self.assertEqual("mem-group-public", group_id)
        self.assertEqual("mem-private-secret", private_id)
        group_row = await self.store.get_memory("mem-group-public")
        private_row = await self.store.get_memory("mem-private-secret")
        self.assertIsNotNone(group_row)
        self.assertIsNotNone(private_row)
        self.assertNotIn("私聊绝密证据", group_row.evidence)
        self.assertEqual("group_public", group_row.visibility)
        self.assertEqual(1, group_row.merged_count)
        self.assertIn("私聊绝密证据", private_row.evidence)

    async def test_cross_group_cross_platform_and_cross_persona_never_merge(self) -> None:
        text = "用户在周末经常去植物园拍照散步。"
        id_g1 = await self.store.insert_memory(
            _make_memory(
                "m-g1", content=text, evidence="G1 公开证据",
                scope="group", visibility="group_public", group_id="g1",
                session_id="qq:GroupMessage:g1", persona_id="p1",
            )
        )
        id_g2 = await self.store.insert_memory(
            _make_memory(
                "m-g2", content=text, evidence="G2 公开证据",
                scope="group", visibility="group_public", group_id="g2",
                session_id="qq:GroupMessage:g2", persona_id="p1",
            )
        )
        id_p1 = await self.store.insert_memory(
            _make_memory(
                "m-p1", content=text, evidence="人格A私密证据",
                scope="private", visibility="private_pair",
                session_id="qq:FriendMessage:u1", persona_id="p1",
            )
        )
        id_p2 = await self.store.insert_memory(
            _make_memory(
                "m-p2", content=text, evidence="人格B私密证据",
                scope="private", visibility="private_pair",
                session_id="qq:FriendMessage:u1", persona_id="p2",
            )
        )
        id_tg = await self.store.insert_memory(
            _make_memory(
                "m-tg", content=text, evidence="Telegram私密证据",
                scope="private", visibility="private_pair",
                session_id="telegram:FriendMessage:u1", platform="telegram", persona_id="p1",
            )
        )
        self.assertEqual({"m-g1", "m-g2", "m-p1", "m-p2", "m-tg"}, {id_g1, id_g2, id_p1, id_p2, id_tg})
        self.assertNotIn("人格B", (await self.store.get_memory("m-p1")).evidence)
        self.assertNotIn("人格A", (await self.store.get_memory("m-p2")).evidence)

    async def test_same_domain_merge_upgrades_sensitivity_monotonically_and_skips_inactive_rows(self) -> None:
        text = "用户每天早上七点起床去公园跑步。"
        first_id = await self.store.insert_memory(
            _make_memory(
                "m-base", content=text, evidence="第一次记录",
                scope="private", visibility="private_pair",
                session_id="qq:FriendMessage:u1", platform="qq",
                persona_id="p1", sensitivity="internal",
            )
        )
        merged_id = await self.store.insert_memory(
            _make_memory(
                "m-upgrade", content=text, evidence="第二次更敏感记录",
                scope="private", visibility="private_pair",
                session_id="aiocqhttp:FriendMessage:u1", platform="aiocqhttp",
                persona_id="p1", sensitivity="private",
            )
        )
        self.assertEqual(first_id, merged_id)
        row = await self.store.get_memory(first_id)
        self.assertEqual("private", row.sensitivity)
        self.assertEqual(2, row.merged_count)

        # Lower incoming sensitivity must never downgrade existing sensitivity.
        downgrade_attempt = await self.store.insert_memory(
            _make_memory(
                "m-downgrade", content=text, evidence="第三次低敏记录",
                scope="private", visibility="private_pair",
                session_id="qq:FriendMessage:u1", platform="qq",
                persona_id="p1", sensitivity="public",
            )
        )
        self.assertEqual(first_id, downgrade_attempt)
        self.assertEqual("private", (await self.store.get_memory(first_id)).sensitivity)

        # Superseded or expired rows must never be reused by fingerprint or person dedup.
        with self.store._lock:
            self.store._conn.execute(
                "UPDATE memories SET validity_status='superseded' WHERE id=?",
                (first_id,),
            )
            self.store._conn.commit()
        fresh_id = await self.store.insert_memory(
            _make_memory(
                "m-fresh-after-superseded", content=text, evidence="重新激活的新记录",
                scope="private", visibility="private_pair",
                session_id="qq:FriendMessage:u1", platform="qq",
                persona_id="p1", sensitivity="internal",
            )
        )
        self.assertEqual("m-fresh-after-superseded", fresh_id)
        self.assertEqual("active", (await self.store.get_memory(fresh_id)).validity_status)

        with self.store._lock:
            self.store._conn.execute(
                "UPDATE memories SET validity_status='expired' WHERE id=?",
                (fresh_id,),
            )
            self.store._conn.commit()
        fresh_after_expired = await self.store.insert_memory(
            _make_memory(
                "m-fresh-after-expired", content=text, evidence="过期后新记录",
                scope="private", visibility="private_pair",
                session_id="qq:FriendMessage:u1", platform="qq",
                persona_id="p1", sensitivity="internal",
            )
        )
        self.assertEqual("m-fresh-after-expired", fresh_after_expired)


class MultiPersonaFullChainIsolationTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self) -> MemoryCompanionService:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"embedding_enabled": False}},
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        return service

    @staticmethod
    def _ctx(persona_id: str) -> SessionContext:
        return SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="小王",
            bot_id="bot-1",
            persona_id=persona_id,
            message_text="聊聊天",
        )

    async def test_assertions_open_loops_and_snapshots_strictly_isolated_by_persona(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        ctx_a = self._ctx("persona_a")
        ctx_b = self._ctx("persona_b")

        # 1. _assertion_record writes persona_id and isolates single-value overwrite
        rec_a = service._assertion_record(
            ctx_a,
            {
                "dimension": "residence",
                "polarity": "positive",
                "value": "居住在北京朝阳区",
                "normalized_value": "居住在北京朝阳区",
                "qualifier": "",
                "durability": "stable",
                "refs": ["ev-a1"],
                "sensitivity": "sensitive",
            },
            "sum-a1",
            ["我住在朝阳区"],
            True,
        )
        rec_b = service._assertion_record(
            ctx_b,
            {
                "dimension": "residence",
                "polarity": "positive",
                "value": "居住在上海静安区",
                "normalized_value": "居住在上海静安区",
                "qualifier": "",
                "durability": "stable",
                "refs": ["ev-b1"],
                "sensitivity": "sensitive",
            },
            "sum-b1",
            ["我住在静安区"],
            True,
        )
        self.assertEqual("persona_a", rec_a.metadata.get("persona_id"))
        self.assertEqual("persona_b", rec_b.metadata.get("persona_id"))
        res_a = await service.store.upsert_assertion(rec_a)
        res_b = await service.store.upsert_assertion(rec_b)
        self.assertTrue(res_a["ok"])
        self.assertTrue(res_b["ok"])
        self.assertEqual([], res_b["superseded"])

        # Persona A's assertion remains active and untouched by Persona B!
        stored_a = await service.store.get_memory(res_a["memory_id"])
        stored_b = await service.store.get_memory(res_b["memory_id"])
        self.assertEqual("active", stored_a.validity_status)
        self.assertEqual("active", stored_b.validity_status)

        # Restricted assertion is also excluded from summary input.
        rec_restricted = service._assertion_record(
            ctx_a,
            {
                "dimension": "health",
                "polarity": "positive",
                "value": "正在服用处方镇静药物",
                "normalized_value": "正在服用处方镇静药物",
                "qualifier": "",
                "durability": "stable",
                "refs": ["ev-a2"],
                "sensitivity": "high",
            },
            "sum-a2",
            ["处方药"],
            True,
        )
        rec_restricted.sensitivity = "restricted"
        await service.store.upsert_assertion(rec_restricted)

        list_a = await service.store.list_active_assertions_for_summary(
            platform="qq", scope="private", owner_bot_id="bot-1",
            persona_id="persona_a", subject_ids=["u1"],
        )
        list_b = await service.store.list_active_assertions_for_summary(
            platform="qq", scope="private", owner_bot_id="bot-1",
            persona_id="persona_b", subject_ids=["u1"],
        )
        self.assertEqual(["居住在北京朝阳区"], [item["value"] for item in list_a])
        self.assertEqual(["居住在上海静安区"], [item["value"] for item in list_b])

        # 2. Open loops are strictly isolated in listing and resolution
        await service.store.insert_memory(
            _make_memory(
                "loop-a", memory_type="open_loop", content="人格A约定周五一起看展",
                persona_id="persona_a", tags=["open_loop"],
                metadata={"open_loop_weight": 0.8},
            )
        )
        await service.store.insert_memory(
            _make_memory(
                "loop-b", memory_type="open_loop", content="人格B约定周六一起吃火锅",
                persona_id="persona_b", tags=["open_loop"],
                metadata={"open_loop_weight": 0.8},
            )
        )
        loops_a = await service.store.list_active_open_loops(
            session_id="qq:FriendMessage:u1", owner_bot_id="bot-1",
            scope="private", persona_id="persona_a",
        )
        loops_b = await service.store.list_active_open_loops(
            session_id="qq:FriendMessage:u1", owner_bot_id="bot-1",
            scope="private", persona_id="persona_b",
        )
        self.assertEqual(["loop-a"], [item["memory_id"] for item in loops_a])
        self.assertEqual(["loop-b"], [item["memory_id"] for item in loops_b])

        # Persona B cannot resolve Persona A's open loop even if it knows the ID.
        cross_resolved = await service.store.resolve_open_loops(
            [{"memory_id": "loop-a", "refs": ["ev-b2"]}],
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="persona_b",
        )
        self.assertEqual([], cross_resolved)
        self.assertEqual(
            ["loop-a"],
            [
                item["memory_id"]
                for item in await service.store.list_active_open_loops(
                    session_id="qq:FriendMessage:u1", owner_bot_id="bot-1",
                    scope="private", persona_id="persona_a",
                )
            ],
        )

        # 3. _person_snapshot_sync filters persona_id, expired, valid_to, restricted, and ACL deny
        past = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
        await service.store.insert_memory(
            _make_memory("snap-a-expired", content="已过期的记忆条目", persona_id="persona_a", validity_status="expired")
        )
        await service.store.insert_memory(
            _make_memory("snap-a-valid-to", content="到期时间已过的记忆条目", persona_id="persona_a", valid_to=past)
        )
        await service.store.insert_memory(
            _make_memory("snap-a-restricted", content="受限敏感记忆条目", persona_id="persona_a", sensitivity="restricted")
        )
        snap_a = await service.store.person_snapshot(
            user_id="u1", platform="qq", bot_id="bot-1", scope="private", persona_id="persona_a",
        )
        snap_b = await service.store.person_snapshot(
            user_id="u1", platform="qq", bot_id="bot-1", scope="private", persona_id="persona_b",
        )
        ids_a = {row["id"] for row in snap_a["memories"]}
        ids_b = {row["id"] for row in snap_b["memories"]}
        self.assertIn("loop-a", ids_a)
        self.assertIn(res_a["memory_id"], ids_a)
        self.assertNotIn("loop-b", ids_a)
        self.assertNotIn(res_b["memory_id"], ids_a)
        self.assertNotIn("snap-a-expired", ids_a)
        self.assertNotIn("snap-a-valid-to", ids_a)
        self.assertNotIn("snap-a-restricted", ids_a)
        self.assertIn("loop-b", ids_b)
        self.assertNotIn("loop-a", ids_b)

        # ACL deny rule blocks denied group memories in person_snapshot
        await service.store.insert_memory(
            _make_memory(
                "grp-g1", content="群1公开事件内容", scope="group",
                visibility="group_public", group_id="g1",
                session_id="qq:GroupMessage:g1", persona_id="persona_a",
            )
        )
        await service.store.insert_memory(
            _make_memory(
                "grp-g2", content="群2受ACL拦截事件内容", scope="group",
                visibility="group_public", group_id="g2",
                session_id="qq:GroupMessage:g2", persona_id="persona_a",
            )
        )
        with service.store._lock:
            service.store._conn.execute(
                "INSERT INTO memory_acl_rules(id, owner_scope, owner_id, reader_scope, reader_id, effect, enabled) "
                "VALUES ('deny-g2-g1', 'group', 'g2', 'group', 'g1', 'deny', 1)"
            )
            service.store._conn.commit()
        grp_snap = await service.store.person_snapshot(
            user_id="u1", platform="qq", bot_id="bot-1",
            scope="group", group_id="g1", persona_id="persona_a", enable_acl_rules=True,
        )
        grp_ids = {row["id"] for row in grp_snap["memories"]}
        self.assertIn("grp-g1", grp_ids)
        self.assertNotIn("grp-g2", grp_ids)


class GroupPersonCardAndRedactionTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self) -> MemoryCompanionService:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"embedding_enabled": False}},
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        return service

    async def test_group_person_card_strips_private_profile_relations_and_redacts_secrets(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        entity = EntityRef(kind="user", id="u1", name="宝宝")

        # Seed global identities.profile with intimate private fields & credential
        await service.store.upsert_identity(
            platform="qq",
            entity=entity,
            aliases=["宝宝", "亲爱的"],
            profile={
                "relation_label": "恋人",
                "relation_address": "宝宝",
                "residence": "朝阳区建国路88号",
                "health": "重度哮喘需随身带喷雾",
                "boundary": "不要提家里矛盾",
                "commitment": "明年一起去冰岛",
                "api_key": "plain_secret_value_without_prefix",
                "note": "令牌 sk-secret1234567890abcdef",
            },
            confidence=0.95,
        )

        # Also absorb private relation hints under (bot-1, persona_a, private)
        private_ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="张三",
            bot_id="bot-1",
            persona_id="persona_a",
            preferred_address="宝宝",
            message_text="晚安",
        )
        await service._absorb_relation_hints(
            private_ctx,
            req=SimpleNamespace(
                system_prompt="<relation>我在宝宝面前就是恋人：说话温柔。他补的一句：只准私下叫宝宝。以本条为准。</relation>"
            ),
        )

        await service.store.insert_memory(
            _make_memory(
                "priv-mem", content="私聊说过银行密码是 654321",
                scope="private", visibility="private_pair",
                session_id="qq:FriendMessage:u1", persona_id="persona_a",
            )
        )
        await service.store.insert_memory(
            _make_memory(
                "group-mem",
                content="群里约定周末爬山，备用令牌 ghp_1234567890abcdefghij1234",
                scope="group", visibility="group_public", group_id="g1",
                session_id="qq:GroupMessage:g1", persona_id="persona_a",
            )
        )

        group_ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="qq",
            user_id="u1",
            user_name="张三",
            group_id="g1",
            group_name="爬山群",
            bot_id="bot-1",
            persona_id="persona_a",
            preferred_address="宝宝",
            message_text="周末见",
        )
        group_card = await service._compose_person_card_block(group_ctx)
        self.assertIn("张三", group_card)
        self.assertIn("周末爬山", group_card)
        self.assertIn("[REDACTED]", group_card)
        for forbidden in (
            "恋人",
            "宝宝",
            "亲爱的",
            "建国路88号",
            "哮喘",
            "家里矛盾",
            "冰岛",
            "654321",
            "plain_secret_value_without_prefix",
            "sk-secret1234567890abcdef",
            "ghp_1234567890abcdefghij1234",
        ):
            self.assertNotIn(forbidden, group_card, f"Group card leaked: {forbidden}")

        # Private card still shows private relation for persona_a, and redacts secrets
        private_card = await service._compose_person_card_block(private_ctx)
        self.assertIn("恋人", private_card)
        self.assertIn("宝宝", private_card)
        self.assertNotIn("plain_secret_value_without_prefix", private_card)
        self.assertNotIn("sk-secret1234567890abcdef", private_card)
        self.assertNotIn("654321", private_card)

    async def test_scoped_identity_relations_isolated_by_bot_persona_scope_group(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        entity = EntityRef(kind="user", id="u1", name="阿哲")

        env_b1_p1_priv = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p1", scope="private", platform="qq",
        )
        env_b1_p2_priv = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p2", scope="private", platform="qq",
        )
        env_b2_p1_priv = ScopeEnvelope.from_fields(
            owner_bot_id="b2", persona_id="p1", scope="private", platform="qq",
        )
        env_b1_p1_g1 = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p1", scope="group", group_id="g1", platform="qq",
        )
        env_b1_p1_g2 = ScopeEnvelope.from_fields(
            owner_bot_id="b1", persona_id="p1", scope="group", group_id="g2", platform="qq",
        )

        await service.store.upsert_identity_relation(
            platform="qq", entity=entity, envelope=env_b1_p1_priv,
            profile={"relation_label": "恋人", "relation_address": "宝宝", "relation_source": "user"},
        )
        await service.store.upsert_identity_relation(
            platform="qq", entity=entity, envelope=env_b1_p2_priv,
            profile={"relation_label": "同事", "relation_address": "张工", "relation_source": "user"},
        )
        await service.store.upsert_identity_relation(
            platform="qq", entity=entity, envelope=env_b1_p1_g1,
            profile={"relation_label": "群友", "relation_address": "老张", "relation_source": "context"},
        )

        self.assertEqual(
            "恋人",
            (await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b1_p1_priv)).get("relation_label"),
        )
        self.assertEqual(
            "同事",
            (await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b1_p2_priv)).get("relation_label"),
        )
        self.assertEqual(
            {},
            await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b2_p1_priv),
        )
        self.assertEqual(
            "群友",
            (await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b1_p1_g1)).get("relation_label"),
        )
        self.assertEqual(
            {},
            await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b1_p1_g2),
        )

    def test_build_and_render_person_card_defense_in_depth(self) -> None:
        card = build_person_card(
            user_id="u1",
            user_name="小李",
            scope="group",
            identity={
                "display_name": "宝宝",
                "aliases": ["宝宝", "老公"],
                "profile": {
                    "residence": "私密住址",
                    "health": "私密病历",
                    "api_key": "raw-secret-123",
                },
            },
            memories=[
                {"id": "p1", "content": "私聊悄悄话", "scope": "private", "visibility": "private_pair"},
                {"id": "g1", "content": "群公开：密码是 abcdef12", "scope": "group", "visibility": "group_public"},
            ],
            relationship_score=99,
            relationship_phase="intimate",
        )
        rendered = render_person_card(card)
        self.assertEqual("小李", card["display_name"])
        self.assertEqual(["小李"], card["aliases"])
        self.assertEqual([], card["facts"])
        self.assertIsNone(card["relationship_score"])
        self.assertEqual("", card["relationship_phase"])
        self.assertNotIn("私聊悄悄话", rendered)
        self.assertNotIn("私密住址", rendered)
        self.assertNotIn("私密病历", rendered)
        self.assertNotIn("raw-secret-123", rendered)
        self.assertNotIn("abcdef12", rendered)
        self.assertIn("[REDACTED]", rendered)


class KnowledgeGraphIsolationAndMigrationTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self) -> MemoryCompanionService:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={"retrieval": {"embedding_enabled": False}},
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        return service

    async def test_group_cannot_hop_through_shared_person_node_to_private_entities(self) -> None:
        service = self.make_service()
        await service.initialize_database()

        # Private memory with a sensitive medical entity
        priv_mem = _make_memory(
            "mem-priv-health",
            content="小王私聊说确诊了罕见神经性偏头痛",
            scope="private",
            visibility="private_pair",
            session_id="qq:FriendMessage:u1",
            bot_id="bot-1",
            persona_id="persona_a",
        )
        await service.store.insert_memory(priv_mem)

        # Even if a shared un-scoped person node exists, private edge must never traverse in group scope.
        shared_person = await service.store.upsert_knowledge_node(
            node_type="person", label="小王", scope="", session_id="", group_id="",
        )
        priv_disease = await service.store.upsert_knowledge_node(
            node_type="fact", label="罕见神经性偏头痛",
            scope="private", session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1", persona_id="persona_a", visibility="private_pair",
            metadata={"source_memory_id": "mem-priv-health"},
        )
        await service.store.upsert_knowledge_edge(
            source_node_id=shared_person,
            target_node_id=priv_disease,
            relation_type="mentioned_fact",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="persona_a",
            visibility="private_pair",
            source_memory_id="mem-priv-health",
        )

        # Group g1 public memory linked to same shared person node
        grp_mem = _make_memory(
            "mem-grp-hobby",
            content="小王在群里说周末打羽毛球",
            scope="group",
            visibility="group_public",
            group_id="g1",
            session_id="qq:GroupMessage:g1",
            bot_id="bot-1",
            persona_id="persona_a",
        )
        await service.store.insert_memory(grp_mem)
        grp_hobby = await service.store.upsert_knowledge_node(
            node_type="fact", label="周末打羽毛球",
            scope="group", session_id="qq:GroupMessage:g1", group_id="g1",
            owner_bot_id="bot-1", persona_id="persona_a", visibility="group_public",
            metadata={"source_memory_id": "mem-grp-hobby"},
        )
        await service.store.upsert_knowledge_edge(
            source_node_id=shared_person,
            target_node_id=grp_hobby,
            relation_type="mentioned_fact",
            scope="group",
            session_id="qq:GroupMessage:g1",
            group_id="g1",
            owner_bot_id="bot-1",
            persona_id="persona_a",
            visibility="group_public",
            source_memory_id="mem-grp-hobby",
        )

        # Group g1 sees ONLY g1 public neighbor, NEVER private medical entity
        g1_terms = await service.store.related_knowledge_terms(
            ["小王"],
            scope="group", session_id="qq:GroupMessage:g1", group_id="g1",
            owner_bot_id="bot-1", persona_id="persona_a",
        )
        self.assertIn("周末打羽毛球", g1_terms)
        self.assertNotIn("罕见神经性偏头痛", g1_terms)

        # Group g2 cannot see g1's edge either
        g2_terms = await service.store.related_knowledge_terms(
            ["小王"],
            scope="group", session_id="qq:GroupMessage:g2", group_id="g2",
            owner_bot_id="bot-1", persona_id="persona_a",
        )
        self.assertNotIn("周末打羽毛球", g2_terms)
        self.assertNotIn("罕见神经性偏头痛", g2_terms)

        # Private bot-1 persona_a sees private entity, while persona_b / bot-2 / u2 do not
        priv_a_terms = await service.store.related_knowledge_terms(
            ["小王"],
            scope="private", session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1", persona_id="persona_a",
        )
        self.assertIn("罕见神经性偏头痛", priv_a_terms)
        self.assertNotIn("周末打羽毛球", priv_a_terms)

        priv_b_terms = await service.store.related_knowledge_terms(
            ["小王"],
            scope="private", session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1", persona_id="persona_b",
        )
        self.assertNotIn("罕见神经性偏头痛", priv_b_terms)

        priv_bot2_terms = await service.store.related_knowledge_terms(
            ["小王"],
            scope="private", session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-2", persona_id="persona_a",
        )
        self.assertNotIn("罕见神经性偏头痛", priv_bot2_terms)

        priv_u2_terms = await service.store.related_knowledge_terms(
            ["小王"],
            scope="private", session_id="qq:FriendMessage:u2",
            owner_bot_id="bot-1", persona_id="persona_a",
        )
        self.assertNotIn("罕见神经性偏头痛", priv_u2_terms)

    async def test_legacy_db_safe_incremental_migration_and_backfill(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "legacy_kg.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(LEGACY_KG_SCHEMA)
            now = "2026-05-01T00:00:00+00:00"
            conn.execute(
                """
                INSERT INTO memories(
                    id, memory_type, subject_kind, subject_id, scope, session_id, platform,
                    group_id, visibility, lifecycle, validity_status, sensitivity,
                    content, owner_bot_id, metadata, created_at, updated_at, occurred_at
                ) VALUES (
                    'legacy-priv-1', 'conversation_summary', 'user', 'u1', 'private',
                    'qq:FriendMessage:u1', 'qq', '', 'private_pair', 'stable_memory',
                    'active', 'private', '小王私聊医院复诊记录', 'bot-1',
                    '{"persona_id":"persona_a","owner_bot_id":"bot-1"}', ?, ?, ?
                )
                """,
                (now, now, now),
            )
            conn.execute(
                """
                INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at)
                VALUES ('n-seed', 'person', 'k1', '小王', '', '', '', ?, ?),
                       ('n-secret', 'fact', 'k2', '协和神经科复诊', 'private', 'qq:FriendMessage:u1', '', ?, ?)
                """,
                (now, now, now, now),
            )
            conn.execute(
                """
                INSERT INTO knowledge_edges(
                    id, source_node_id, target_node_id, relation_type, scope, session_id,
                    group_id, source_memory_id, created_at, updated_at
                ) VALUES ('e-legacy', 'n-seed', 'n-secret', 'mentioned_fact', '', '', '', 'legacy-priv-1', ?, ?)
                """,
                (now, now),
            )
            conn.commit()
        finally:
            conn.close()

        store = MemoryStore(db_path)
        store.initialize()
        self.addCleanup(store.close)
        # Re-initialize must remain idempotent
        store.initialize()

        edge_cols = {row["name"] for row in store._conn.execute("PRAGMA table_info(knowledge_edges)")}
        self.assertTrue({"owner_bot_id", "persona_id", "visibility"}.issubset(edge_cols))
        edge_row = store._conn.execute(
            "SELECT scope, owner_bot_id, persona_id, visibility FROM knowledge_edges WHERE id='e-legacy'"
        ).fetchone()
        self.assertEqual("private", edge_row["scope"])
        self.assertEqual("bot-1", edge_row["owner_bot_id"])
        self.assertEqual("persona_a", edge_row["persona_id"])
        self.assertEqual("private_pair", edge_row["visibility"])

        # Group lookup must never see the migrated private neighbor
        group_terms = await store.related_knowledge_terms(
            ["小王"], scope="group", group_id="g1", session_id="qq:GroupMessage:g1",
            owner_bot_id="bot-1", persona_id="persona_a",
        )
        self.assertNotIn("协和神经科复诊", group_terms)

    async def test_delete_archive_and_superseded_memories_immediately_stop_graph_recall(self) -> None:
        service = self.make_service()
        await service.initialize_database()

        # Verify default-on config in schema and service
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertTrue(schema["maintenance"]["items"]["prune_archived_knowledge_edges_enabled"]["default"])
        self.assertTrue(service.config.bool("maintenance.prune_archived_knowledge_edges_enabled", True))

        for mem_id, label in (
            ("mem-del", "已删除专属实体"),
            ("mem-arc", "已归档专属实体"),
            ("mem-sup", "已替代僵尸实体"),
        ):
            await service.store.insert_memory(
                _make_memory(
                    mem_id, content=f"小王聊到了{label}",
                    scope="private", visibility="private_pair",
                    session_id="qq:FriendMessage:u1", bot_id="bot-1", persona_id="persona_a",
                )
            )
            seed = await service.store.upsert_knowledge_node(
                node_type="person", label="小王",
                scope="private", session_id="qq:FriendMessage:u1",
                owner_bot_id="bot-1", persona_id="persona_a", visibility="private_pair",
            )
            fact = await service.store.upsert_knowledge_node(
                node_type="fact", label=label,
                scope="private", session_id="qq:FriendMessage:u1",
                owner_bot_id="bot-1", persona_id="persona_a", visibility="private_pair",
                metadata={"source_memory_id": mem_id},
            )
            await service.store.upsert_knowledge_edge(
                source_node_id=seed, target_node_id=fact, relation_type="mentioned_fact",
                scope="private", session_id="qq:FriendMessage:u1",
                owner_bot_id="bot-1", persona_id="persona_a", visibility="private_pair",
                source_memory_id=mem_id,
            )

        # 1. Delete immediately cleans edge and stops recall
        self.assertTrue(await service.store.delete_memory("mem-del"))
        # 2. Archive immediately cleans edge by default and stops recall
        self.assertEqual(1, await service.store.archive_memories(["mem-arc"], reason="decay", supersedes_id=""))
        # 3. Superseded (without explicit prune yet) is blocked immediately by 1-hop JOIN
        with service.store._lock:
            service.store._conn.execute(
                "UPDATE memories SET validity_status='superseded' WHERE id='mem-sup'"
            )
            service.store._conn.commit()

        recalled = await service.store.related_knowledge_terms(
            ["小王"],
            scope="private", session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1", persona_id="persona_a",
        )
        self.assertNotIn("已删除专属实体", recalled)
        self.assertNotIn("已归档专属实体", recalled)
        self.assertNotIn("已替代僵尸实体", recalled)

        # Maintenance prune also removes the superseded edge & orphan node
        pruned = await service.store.prune_archived_knowledge_edges(max_edges=100, prune_orphan_nodes=True)
        self.assertGreaterEqual(pruned["deleted_edges"], 1)

    async def test_summary_graph_indexer_and_retrieval_engine_isolate_private_and_persona(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        priv_ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            user_name="小王",
            bot_id="bot-1",
            persona_id="persona_a",
            message_text="最近花粉症又犯了",
        )
        priv_summary = _make_memory(
            "sum-priv-kg-1",
            memory_type="conversation_summary",
            content="小王私聊提到最近重度花粉症发作需要吃抗过敏药",
            scope="private",
            visibility="private_pair",
            session_id="qq:FriendMessage:u1",
            bot_id="bot-1",
            persona_id="persona_a",
        )
        await service.store.insert_memory(priv_summary)
        await service._index_summary_knowledge_graph(
            priv_ctx,
            priv_summary,
            {
                "participants": ["小王"],
                "topics": ["花粉症复发"],
                "key_facts": ["小王私聊重度花粉症需要吃抗过敏药"],
                "associations": [],
            },
            priv_summary.id,
        )
        with service.store._lock:
            edge_rows = service.store._conn.execute(
                "SELECT scope, visibility, owner_bot_id, persona_id FROM knowledge_edges WHERE source_memory_id=?",
                (priv_summary.id,),
            ).fetchall()
        self.assertGreater(len(edge_rows), 0)
        for row in edge_rows:
            self.assertEqual("private", row["scope"])
            self.assertEqual("private_pair", row["visibility"])
            self.assertEqual("bot-1", row["owner_bot_id"])
            self.assertEqual("persona_a", row["persona_id"])

        # RetrievalEngine passes ScopeEnvelope through to related_knowledge_terms
        captured_calls: list[dict] = []
        orig_related = service.store.related_knowledge_terms

        async def spy_related(terms, **kwargs):
            result = await orig_related(terms, **kwargs)
            captured_calls.append({"kwargs": kwargs, "result": result})
            return result

        service.store.related_knowledge_terms = spy_related
        engine = RetrievalEngine(
            service.store,
            VisibilityPolicy(allow_group_public_in_private=False),
            retrieval_mode="basic",
            embedding_enabled=False,
            knowledge_graph_enabled=True,
            knowledge_graph_expansion_limit=12,
        )
        group_ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="qq",
            user_id="u1",
            user_name="小王",
            group_id="g1",
            bot_id="bot-1",
            persona_id="persona_a",
            message_text="小王今天来不来",
        )
        results, _blocked = await engine.search_with_diagnostics("小王", group_ctx, top_k=6)
        self.assertEqual([], results)
        self.assertEqual(1, len(captured_calls))
        self.assertEqual("bot-1", captured_calls[0]["kwargs"].get("owner_bot_id"))
        self.assertEqual("persona_a", captured_calls[0]["kwargs"].get("persona_id"))
        self.assertNotIn("花粉症复发", captured_calls[0]["result"])
        self.assertNotIn("小王私聊重度花粉症需要吃抗过敏药", captured_calls[0]["result"])

    async def test_erase_person_and_clear_all_scrub_scoped_identity_relations(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        entity = EntityRef(kind="user", id="u1", name="阿哲")
        env_b1 = ScopeEnvelope.from_fields(owner_bot_id="b1", persona_id="p1", scope="private", platform="qq")
        env_b2 = ScopeEnvelope.from_fields(owner_bot_id="b2", persona_id="p1", scope="private", platform="qq")
        await service.store.upsert_identity_relation(
            platform="qq", entity=entity, envelope=env_b1,
            profile={"relation_label": "恋人", "relation_address": "宝宝", "relation_source": "user"},
        )
        await service.store.upsert_identity_relation(
            platform="qq", entity=entity, envelope=env_b2,
            profile={"relation_label": "朋友", "relation_address": "阿哲", "relation_source": "user"},
        )
        # Bot-scoped erase removes only b1's relation, keeping b2 intact
        erased = service.store._erase_person_data_sync("u1", platform="qq", bot_id="b1")
        self.assertTrue(erased["ok"])
        self.assertEqual(1, erased["deleted"].get("identity_relations"))
        self.assertEqual({}, await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b1))
        self.assertEqual(
            "朋友",
            (await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b2)).get("relation_label"),
        )
        # clear_all scrubs all remaining identity_relations
        cleared = service.store._clear_all_memory_data_sync()
        self.assertEqual(1, cleared["deleted"].get("identity_relations"))
        self.assertEqual({}, await service.store.identity_relation(platform="qq", entity=entity, envelope=env_b2))


class CrossWindowVisibilityAndCacheKeyTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, config: dict | None = None) -> MemoryCompanionService:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        merged = {
            "retrieval": {"embedding_enabled": False},
            "conversation_memory_advanced": {
                "cross_window_recent_continuity_enabled": True,
                "cross_window_recent_minutes": 30,
                "cross_window_recent_event_limit": 6,
                "cross_window_group_to_private_enabled": True,
                "cross_window_private_to_group_enabled": True,
                "cross_window_group_to_group_enabled": True,
            },
        }
        if config:
            merged.update(config)
        service = MemoryCompanionService(
            context=None,
            config=merged,
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        return service

    async def test_recent_cross_window_enforces_strict_session_acl_persona_and_topology(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        now = datetime.now(timezone.utc)
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g1",
            scope="group",
            subject_id="u1",
            object_id="g1",
            content="群1里人格A说的上线方案。",
            metadata={
                "owner_bot_id": "b1",
                "persona_id": "persona_a",
                "platform": "qq",
                "participant_user_id": "u1",
            },
            occurred_at=(now - timedelta(minutes=2)).isoformat(timespec="seconds"),
        )

        # Matching persona & non-strict succeeds
        ctx_ok = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private", platform="qq", user_id="u1", bot_id="b1",
            persona_id="persona_a", message_text="接着说",
        )
        self.assertIn("上线方案", await service._recent_cross_window_context(ctx_ok))

        # 1. strict_session_only=True must return empty string
        ctx_strict = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private", platform="qq", user_id="u1", bot_id="b1",
            persona_id="persona_a", strict_session_only=True, message_text="接着说",
        )
        self.assertEqual("", await service._recent_cross_window_context(ctx_strict))

        # 2. Different persona_id must return empty string
        ctx_other_persona = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private", platform="qq", user_id="u1", bot_id="b1",
            persona_id="persona_b", message_text="接着说",
        )
        self.assertEqual("", await service._recent_cross_window_context(ctx_other_persona))

        # 3. ACL deny rule blocks group -> private continuity
        with service.store._lock:
            service.store._conn.execute(
                "INSERT INTO memory_acl_rules(id, owner_scope, owner_id, reader_scope, reader_id, effect, enabled) "
                "VALUES ('deny-cw-g1-u1', 'group', 'g1', 'private', 'u1', 'deny', 1)"
            )
            service.store._conn.commit()
        self.assertEqual("", await service._recent_cross_window_context(ctx_ok))

        # 3b. ACL deny rule also blocks private -> group even when user explicitly asks to share
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u1",
            scope="private",
            subject_id="u1",
            object_id="u1",
            content="私聊里刚商量好的秘密预算。",
            metadata={
                "owner_bot_id": "b1",
                "persona_id": "persona_a",
                "platform": "qq",
                "participant_user_id": "u1",
            },
            occurred_at=(now - timedelta(minutes=1)).isoformat(timespec="seconds"),
        )
        with service.store._lock:
            service.store._conn.execute(
                "INSERT INTO memory_acl_rules(id, owner_scope, owner_id, reader_scope, reader_id, effect, enabled) "
                "VALUES ('deny-cw-u1-g2', 'private', 'u1', 'group', 'g2', 'deny', 1)"
            )
            service.store._conn.commit()
        ctx_group_share = SessionContext(
            session_id="qq:GroupMessage:g2",
            scope="group", platform="qq", user_id="u1", group_id="g2", bot_id="b1",
            persona_id="persona_a", message_text="把刚才私聊的内容带到群里继续说吧。",
        )
        shared_res = await service._recent_cross_window_context(ctx_group_share)
        self.assertNotIn("秘密预算", shared_res)
        # Denying g1 -> g2 as well blocks all cross-window routes into g2
        with service.store._lock:
            service.store._conn.execute(
                "INSERT INTO memory_acl_rules(id, owner_scope, owner_id, reader_scope, reader_id, effect, enabled) "
                "VALUES ('deny-cw-g1-g2', 'group', 'g1', 'group', 'g2', 'deny', 1)"
            )
            service.store._conn.commit()
        self.assertEqual("", await service._recent_cross_window_context(ctx_group_share))

        # 4. Topology switch disabled blocks cross-window continuity
        service_no_topo = self.make_service(
            {"scope_control": {"private_topology_enabled": False, "group_topology_enabled": True}}
        )
        await service_no_topo.initialize_database()
        await service_no_topo.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g1",
            scope="group",
            subject_id="u1",
            object_id="g1",
            content="拓扑关闭时绝不能跨窗。",
            metadata={"owner_bot_id": "b1", "persona_id": "persona_a", "platform": "qq", "participant_user_id": "u1"},
            occurred_at=(now - timedelta(minutes=1)).isoformat(timespec="seconds"),
        )
        self.assertEqual("", await service_no_topo._recent_cross_window_context(ctx_ok))

    async def test_visibility_policy_shareable_bot_precondition_and_core_memories(self) -> None:
        policy = VisibilityPolicy()
        # Both owner_bot_id column alone and metadata["owner_bot_id"] must isolate shareable rows
        mem_col_only = MemoryRecord(
            id="shareable-col",
            scope="private",
            platform="qq",
            visibility="shareable",
            lifecycle="stable_memory",
            owner_bot_id="bot-a",
            subject=EntityRef(kind="user", id="u1"),
            object=EntityRef(kind="bot", id="self"),
            content="Bot A 可分享核心记忆",
            metadata={},
        )
        mem_meta = MemoryRecord(
            id="shareable-meta",
            scope="private",
            platform="qq",
            visibility="shareable",
            lifecycle="stable_memory",
            owner_bot_id="bot-a",
            subject=EntityRef(kind="user", id="u1"),
            object=EntityRef.bot_self("bot-a"),
            content="Bot A 可分享记忆",
            metadata={"owner_bot_id": "bot-a"},
        )
        ctx_a = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1", bot_id="bot-a")
        ctx_b = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1", bot_id="bot-b")
        ctx_empty = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1", bot_id="")

        for mem in (mem_col_only, mem_meta):
            self.assertEqual((True, "shareable"), policy.is_visible(mem, ctx_a))
            self.assertEqual((False, "other_bot_owner"), policy.is_visible(mem, ctx_b))
            self.assertEqual((False, "owner_bot_context_missing"), policy.is_visible(mem, ctx_empty))

        # End-to-end core_memories_for_context isolation across bots for shareable core memory
        service = self.make_service()
        await service.initialize_database()
        core_block = MemoryRecord(
            id="core-shareable-bot-a",
            memory_type="core_memory",
            scope="private",
            platform="qq",
            visibility="shareable",
            lifecycle="stable_memory",
            owner_bot_id="bot-a",
            subject=EntityRef(kind="user", id="u1"),
            object=EntityRef.bot_self("bot-a"),
            content="仅属于 Bot A 的核心规则",
            source_plugin="memory_companion_core",
            metadata={"core_enabled": True, "owner_bot_id": "bot-a"},
        )
        await service.store.insert_memory(core_block)
        vis_a = await service.core_memories_for_context(ctx_a)
        vis_b = await service.core_memories_for_context(ctx_b)
        self.assertEqual(["core-shareable-bot-a"], [item.id for item in vis_a])
        self.assertEqual([], vis_b)

    async def test_retrieval_cache_key_includes_strict_session_only_and_persona(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        base = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private", platform="qq", user_id="u1", bot_id="bot-1",
            persona_id="persona_a", strict_session_only=False,
        )
        strict = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private", platform="qq", user_id="u1", bot_id="bot-1",
            persona_id="persona_a", strict_session_only=True,
        )
        other_persona = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private", platform="qq", user_id="u1", bot_id="bot-1",
            persona_id="persona_b", strict_session_only=False,
        )
        key_base = await service._retrieval_cache_key("slots", "猫", base, 6)
        key_strict = await service._retrieval_cache_key("slots", "猫", strict, 6)
        key_other = await service._retrieval_cache_key("slots", "猫", other_persona, 6)
        self.assertTrue(key_base)
        self.assertNotEqual(key_base, key_strict)
        self.assertNotEqual(key_base, key_other)

    async def test_knowledge_edges_source_memory_index_is_full_and_used_by_query_plan(self) -> None:
        service = self.make_service()
        await service.initialize_database()
        index_row = service.store._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
        ).fetchone()
        self.assertIsNotNone(index_row)
        index_sql = str(index_row["sql"] or "")
        self.assertNotIn("WHERE", index_sql.upper())
        plan_rows = service.store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM knowledge_edges WHERE source_memory_id = ?",
            ("mem-1",),
        ).fetchall()
        plan_text = "\n".join(str(row["detail"]) for row in plan_rows)
        self.assertIn("idx_knowledge_edges_source_memory", plan_text)
        self.assertNotIn("SCAN knowledge_edges", plan_text)


class RedTeamPrivacyHardeningRegressionTests(unittest.IsolatedAsyncioTestCase):
    """P0-7, P0-8, P1-7, P1-9, P1-6 regression suite for PR #199."""

    def make_service(self, config: dict | None = None) -> MemoryCompanionService:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        merged = {
            "retrieval": {"embedding_enabled": False},
            "conversation_memory_advanced": {
                "cross_window_recent_continuity_enabled": True,
                "cross_window_recent_minutes": 30,
                "cross_window_recent_event_limit": 6,
                "cross_window_group_to_private_enabled": True,
            },
        }
        if config:
            merged.update(config)
        service = MemoryCompanionService(
            context=None,
            config=merged,
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        return service

    async def test_p0_7_graph_conflict_unattributed_and_empty_private_session_fail_closed(self) -> None:
        service = self.make_service()
        await service.initialize_database()

        seed = await service.store.upsert_knowledge_node(
            node_type="person", label="阿林", scope="", session_id="", group_id="",
        )
        # 1. Conflicting multi-bot metadata on edge/node must never fail-open
        conflict_node = await service.store.upsert_knowledge_node(
            node_type="fact",
            label="冲突归属秘密词",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-a",
            persona_id="p1",
            visibility="private_pair",
            metadata={"owner_bot_id": "bot-b"},
        )
        await service.store.upsert_knowledge_edge(
            source_node_id=seed,
            target_node_id=conflict_node,
            relation_type="mentioned_fact",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-a",
            persona_id="p1",
            visibility="private_pair",
            metadata={"owner_bot_id": "bot-b"},
        )
        # 2. Unattributed node/edge (owner_bot_id='') must never fail-open in scoped lookup
        unattr_node = await service.store.upsert_knowledge_node(
            node_type="fact",
            label="无归属漂浮秘密词",
            scope="group",
            group_id="g1",
            owner_bot_id="",
            persona_id="",
            visibility="group_public",
        )
        await service.store.upsert_knowledge_edge(
            source_node_id=seed,
            target_node_id=unattr_node,
            relation_type="mentioned_fact",
            scope="group",
            group_id="g1",
            owner_bot_id="",
            persona_id="",
            visibility="group_public",
        )
        # 3. Private node/edge with empty session_id must never leak to any private user
        empty_sess_node = await service.store.upsert_knowledge_node(
            node_type="fact",
            label="空会话私聊秘密词",
            scope="private",
            session_id="",
            owner_bot_id="bot-a",
            persona_id="p1",
            visibility="private_pair",
        )
        await service.store.upsert_knowledge_edge(
            source_node_id=seed,
            target_node_id=empty_sess_node,
            relation_type="mentioned_fact",
            scope="private",
            session_id="",
            owner_bot_id="bot-a",
            persona_id="p1",
            visibility="private_pair",
        )

        priv_res = await service.store.related_knowledge_terms(
            ["阿林"],
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-a",
            persona_id="p1",
        )
        self.assertNotIn("冲突归属秘密词", priv_res)
        self.assertNotIn("空会话私聊秘密词", priv_res)

        grp_res = await service.store.related_knowledge_terms(
            ["阿林"],
            scope="group",
            session_id="qq:GroupMessage:g1",
            group_id="g1",
            owner_bot_id="bot-a",
            persona_id="p1",
        )
        self.assertNotIn("冲突归属秘密词", grp_res)
        self.assertNotIn("无归属漂浮秘密词", grp_res)
        self.assertNotIn("空会话私聊秘密词", grp_res)

    async def test_p0_7_visibility_explicit_person_link_enforces_owner_bot_and_persona(self) -> None:
        policy = VisibilityPolicy()
        person_id = "person_" + "d" * 24
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-new",
            persona_id="p1",
            subject_person_id=person_id,
            identity_assurance="explicit_linked",
        )
        # Different persona must fail closed (both cross-platform and same-platform)
        other_persona = _make_memory(
            "exp-other-persona",
            scope="private",
            platform="web",
            session_id="web:FriendMessage:u2",
            bot_id="bot-old",
            persona_id="p2",
        )
        other_persona.subject_person_id = person_id
        other_persona.identity_assurance = "explicit_linked"
        self.assertFalse(policy.explicit_person_link_matches(other_persona, ctx))
        self.assertFalse(policy.is_visible(other_persona, ctx)[0])
        same_plat_other_persona = _make_memory(
            "exp-same-plat-other-persona",
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:u2",
            bot_id="bot-old",
            persona_id="p2",
        )
        same_plat_other_persona.subject_person_id = person_id
        same_plat_other_persona.identity_assurance = "explicit_linked"
        self.assertEqual((False, "persona_mismatch"), policy.is_visible(same_plat_other_persona, ctx))

        # Empty owner_bot_id must never pass explicit_person_link_matches
        empty_owner = _make_memory(
            "exp-empty-owner",
            scope="private",
            platform="web",
            session_id="web:FriendMessage:u2",
            bot_id="",
            persona_id="p1",
        )
        empty_owner.object = EntityRef(kind="user", id="u2")
        empty_owner.subject_person_id = person_id
        empty_owner.identity_assurance = "explicit_linked"
        self.assertFalse(policy.explicit_person_link_matches(empty_owner, ctx))
        self.assertFalse(policy.is_visible(empty_owner, ctx)[0])

        # Valid explicit link (non-empty bot IDs + matching persona) succeeds
        valid = _make_memory(
            "exp-valid",
            scope="private",
            platform="web",
            session_id="web:FriendMessage:u2",
            bot_id="bot-old",
            persona_id="p1",
        )
        valid.subject_person_id = person_id
        valid.identity_assurance = "explicit_linked"
        self.assertEqual((True, "explicit_linked_person"), policy.is_visible(valid, ctx))

    async def test_p0_8_person_snapshot_platform_family_private_session_empty_bot_and_portrait_envelope(self) -> None:
        from astrbot_plugin_memory_companion.core.portrait_service import PortraitService

        service = self.make_service()
        await service.initialize_database()
        # Same user_id across Telegram vs QQ and across two private sessions
        await service.store.insert_memory(
            _make_memory(
                "tg-priv",
                user_id="10001",
                platform="telegram",
                session_id="telegram:FriendMessage:10001",
                scope="private",
                visibility="private_pair",
                bot_id="bot-1",
                content="Telegram 专属秘密",
            )
        )
        await service.store.insert_memory(
            _make_memory(
                "qq-priv-s1",
                user_id="10001",
                platform="aiocqhttp",
                session_id="onebot_qq:FriendMessage:10001",
                scope="private",
                visibility="private_pair",
                bot_id="bot-1",
                content="QQ 会话1秘密",
            )
        )
        await service.store.insert_memory(
            _make_memory(
                "qq-priv-s2",
                user_id="10001",
                platform="qq",
                session_id="onebot_qq:FriendMessage:10001-alt",
                scope="private",
                visibility="private_pair",
                bot_id="bot-1",
                content="QQ 另一私聊会话秘密",
            )
        )
        await service.store.insert_memory(
            _make_memory(
                "qq-unattributed",
                user_id="10001",
                platform="qq",
                session_id="onebot_qq:FriendMessage:10001",
                scope="private",
                visibility="private_pair",
                bot_id="",
                content="无归属旧行",
            )
        )

        # QQ snapshot blocks Telegram AND blocks other private session, while unifying QQ family aliases
        qq_snap = await service.store.person_snapshot(
            user_id="10001",
            platform="onebot_qq",
            bot_id="bot-1",
            scope="private",
            session_id="onebot_qq:FriendMessage:10001",
        )
        qq_ids = {row["id"] for row in qq_snap["memories"]}
        self.assertIn("qq-priv-s1", qq_ids)
        self.assertNotIn("tg-priv", qq_ids)
        self.assertNotIn("qq-priv-s2", qq_ids)

        # Empty bot_id must NEVER expose bot-1's rows
        empty_bot_snap = await service.store.person_snapshot(
            user_id="10001",
            platform="onebot_qq",
            bot_id="",
            scope="private",
            session_id="onebot_qq:FriendMessage:10001",
        )
        empty_bot_ids = {row["id"] for row in empty_bot_snap["memories"]}
        self.assertEqual({"qq-unattributed"}, empty_bot_ids)

        # PortraitService._self_built_profile_dto passes ScopeEnvelope to identity_profile
        entity = EntityRef(kind="user", id="10001", name="阿哲")
        await service.store.upsert_identity(
            platform="qq", entity=entity, aliases=[], profile={"display_name": "阿哲"}, confidence=0.9
        )
        await service.store.upsert_identity_relation(
            platform="qq",
            entity=entity,
            envelope=ScopeEnvelope.from_fields(owner_bot_id="bot-1", persona_id="p1", scope="private", platform="qq"),
            profile={"relation_label": "挚友", "relation_address": "小哲", "relation_source": "user"},
        )
        await service.store.upsert_identity_relation(
            platform="qq",
            entity=entity,
            envelope=ScopeEnvelope.from_fields(owner_bot_id="bot-1", persona_id="p2", scope="private", platform="qq"),
            profile={"relation_label": "同事", "relation_address": "哲哥", "relation_source": "user"},
        )
        portrait = PortraitService(service.store, service.config)
        ctx_p1 = SessionContext(
            session_id="onebot_qq:FriendMessage:10001",
            scope="private",
            platform="qq",
            user_id="10001",
            user_name="阿哲",
            bot_id="bot-1",
            persona_id="p1",
        )
        ctx_p2 = SessionContext(
            session_id="onebot_qq:FriendMessage:10001",
            scope="private",
            platform="qq",
            user_id="10001",
            user_name="阿哲",
            bot_id="bot-1",
            persona_id="p2",
        )
        built_p1 = await portrait._self_built_profile_dto(ctx_p1, legacy_scope="private")
        built_p2 = await portrait._self_built_profile_dto(ctx_p2, legacy_scope="private")
        self.assertIsNotNone(built_p1)
        self.assertIsNotNone(built_p2)
        self.assertEqual("挚友", built_p1["dto"]["identity_summary"]["relation_label"])
        self.assertEqual("同事", built_p2["dto"]["identity_summary"]["relation_label"])

    async def test_p1_7_dedup_strict_session_and_acl_fail_closed_and_recent_fact_persona_and_backfill_retry(self) -> None:
        from unittest.mock import AsyncMock, patch

        service = self.make_service()
        await service.initialize_database()

        # 1. Dedup rejects strict_session_only cross-session merge and unattributed/conflict merges
        text = "用户喜欢清晨去江边骑行锻炼身体。"
        m1 = await service.store.insert_memory(
            _make_memory(
                "dedup-strict-1",
                content=text,
                evidence="会话1证据",
                session_id="qq:FriendMessage:u1-a",
                metadata={"strict_session_only": True},
            )
        )
        m2 = await service.store.insert_memory(
            _make_memory(
                "dedup-strict-2",
                content=text,
                evidence="会话2证据",
                session_id="qq:FriendMessage:u1-b",
                metadata={"strict_session_only": True},
            )
        )
        self.assertNotEqual(m1, m2)

        unattr_1 = await service.store.insert_memory(
            _make_memory("dedup-unattr-1", content=text, bot_id="", metadata={})
        )
        unattr_2 = await service.store.insert_memory(
            _make_memory("dedup-unattr-2", content=text, bot_id="", metadata={})
        )
        self.assertNotEqual(unattr_1, unattr_2)

        # 2. _recent_cross_window_context fails closed when list_acl_rules raises
        now = datetime.now(timezone.utc)
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:GroupMessage:g1",
            scope="group",
            subject_id="u1",
            object_id="g1",
            content="绝不能在 ACL 异常时泄露的群聊内容。",
            metadata={"owner_bot_id": "b1", "persona_id": "p1", "platform": "qq", "participant_user_id": "u1"},
            occurred_at=(now - timedelta(minutes=1)).isoformat(timespec="seconds"),
        )
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            persona_id="p1",
            message_text="继续",
        )
        with patch.object(
            service.store, "list_acl_rules", AsyncMock(side_effect=sqlite3.OperationalError("database is locked"))
        ):
            self.assertEqual("", await service._recent_cross_window_context(ctx))

        # 3. _recent_fact_guard_context enforces persona_id isolation
        await service.store.add_timeline_event(
            event_type="user_message",
            session_id="qq:FriendMessage:u1",
            scope="private",
            subject_id="u1",
            object_id="b1",
            content="我刚吃完火锅，今天特别开心。",
            metadata={"owner_bot_id": "b1", "persona_id": "p1", "platform": "qq"},
            occurred_at=(now - timedelta(minutes=2)).isoformat(timespec="seconds"),
        )
        ctx_p2 = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            persona_id="p2",
            message_text="聊点别的",
        )
        self.assertIn("火锅", await service._recent_fact_guard_context(ctx))
        self.assertEqual("", await service._recent_fact_guard_context(ctx_p2))

        # 4. knowledge_nodes backfill failure withholds completion marker so next initialize retries
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        retry_store = MemoryStore(Path(tmp.name) / "backfill_retry.db")
        retry_store.initialize()
        self.addCleanup(retry_store.close)
        with retry_store._lock:
            retry_store._conn.execute(
                "DELETE FROM schema_metadata WHERE key='knowledge_graph_scope_backfill_v1'"
            )
            retry_store._conn.commit()
        real_conn = retry_store._conn

        class _FailingNodesConn:
            def execute(self, sql, params=()):
                if "UPDATE knowledge_nodes" in str(sql) and "json_valid(metadata)" in str(sql):
                    raise sqlite3.OperationalError("simulated lock timeout")
                return real_conn.execute(sql, params)

            def __getattr__(self, name):
                return getattr(real_conn, name)

        retry_store._conn = _FailingNodesConn()  # type: ignore[assignment]
        try:
            retry_store._ensure_knowledge_graph_columns_sync()
        finally:
            retry_store._conn = real_conn
        marker = retry_store._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='knowledge_graph_scope_backfill_v1'"
        ).fetchone()
        self.assertIsNone(marker)
        # Subsequent clean run succeeds and records completion marker
        retry_store._ensure_knowledge_graph_columns_sync()
        marker_after = retry_store._conn.execute(
            "SELECT value FROM schema_metadata WHERE key='knowledge_graph_scope_backfill_v1'"
        ).fetchone()
        self.assertIsNotNone(marker_after)

    async def test_p1_9_and_p1_6_read_conn_snapshot_batch_graph_and_partial_index_upgrade(self) -> None:
        from unittest.mock import patch

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "legacy_partial_idx.db"

        # Seed a legacy partial index with WHERE clause and verify initialize() upgrades it
        init_store = MemoryStore(db_path)
        init_store.initialize()
        with init_store._lock:
            init_store._conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
            init_store._conn.execute(
                "CREATE INDEX idx_knowledge_edges_source_memory "
                "ON knowledge_edges(source_memory_id) WHERE source_memory_id != ''"
            )
            init_store._conn.commit()
        init_store.close()

        upgraded = MemoryStore(db_path)
        upgraded.initialize()
        self.addCleanup(upgraded.close)
        idx_row = upgraded._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
        ).fetchone()
        self.assertIsNotNone(idx_row)
        self.assertNotIn("WHERE", str(idx_row["sql"] or "").upper())
        plan = "\n".join(
            str(r["detail"])
            for r in upgraded._conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM knowledge_edges WHERE source_memory_id = ?",
                ("m-1",),
            ).fetchall()
        )
        self.assertIn("idx_knowledge_edges_source_memory", plan)
        self.assertNotIn("SCAN knowledge_edges", plan)

        # Verify _person_snapshot_sync uses _read_conn_sync() rather than holding self._lock
        await upgraded.insert_memory(
            _make_memory(
                "ro-snap-1",
                user_id="u1",
                platform="qq",
                session_id="qq:FriendMessage:u1",
                bot_id="bot-1",
                content="只读快照测试记忆",
            )
        )
        read_conn_calls = 0
        orig_read_conn = upgraded._read_conn_sync

        def spy_read_conn():
            nonlocal read_conn_calls
            read_conn_calls += 1
            return orig_read_conn()

        with patch.object(upgraded, "_read_conn_sync", side_effect=spy_read_conn):
            snap = await upgraded.person_snapshot(
                user_id="u1",
                platform="qq",
                bot_id="bot-1",
                scope="private",
                session_id="qq:FriendMessage:u1",
            )
        self.assertEqual(1, len(snap["memories"]))
        self.assertGreaterEqual(read_conn_calls, 1)

        # Verify batched fallback live-edge check respects expired valid_to and eliminates N+1
        past = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds")
        await upgraded.insert_memory(
            _make_memory(
                "m-stale-src",
                content="旧源记忆已归档",
                lifecycle="archived",
                scope="private",
                session_id="qq:FriendMessage:u1",
                bot_id="bot-1",
                persona_id="p1",
            )
        )
        await upgraded.insert_memory(
            _make_memory(
                "m-expired-edge",
                content="已过期有效期的边源记忆",
                valid_to=past,
                scope="private",
                session_id="qq:FriendMessage:u1",
                bot_id="bot-1",
                persona_id="p1",
            )
        )
        await upgraded.insert_memory(
            _make_memory(
                "m-live-edge",
                content="有效活跃的边源记忆",
                scope="private",
                session_id="qq:FriendMessage:u1",
                bot_id="bot-1",
                persona_id="p1",
            )
        )
        n_exp = await upgraded.upsert_knowledge_node(
            node_type="fact",
            label="批量检测过期节点",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="p1",
            visibility="private_pair",
            metadata={"source_memory_id": "m-stale-src"},
        )
        n_live = await upgraded.upsert_knowledge_node(
            node_type="fact",
            label="批量检测活跃节点",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="p1",
            visibility="private_pair",
            metadata={"source_memory_id": "m-stale-src"},
        )
        n_peer = await upgraded.upsert_knowledge_node(
            node_type="topic",
            label="关联活跃话题",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="p1",
            visibility="private_pair",
        )
        await upgraded.upsert_knowledge_edge(
            source_node_id=n_exp,
            target_node_id=n_peer,
            relation_type="about_topic",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="p1",
            visibility="private_pair",
            source_memory_id="m-expired-edge",
        )
        await upgraded.upsert_knowledge_edge(
            source_node_id=n_live,
            target_node_id=n_peer,
            relation_type="about_topic",
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="p1",
            visibility="private_pair",
            source_memory_id="m-live-edge",
        )
        res = await upgraded.related_knowledge_terms(
            ["批量检测"],
            scope="private",
            session_id="qq:FriendMessage:u1",
            owner_bot_id="bot-1",
            persona_id="p1",
        )
        self.assertIn("批量检测活跃节点", res)
        self.assertIn("关联活跃话题", res)
        self.assertNotIn("批量检测过期节点", res)

    async def test_bridge_active_gate_and_bot_self_defense_in_depth_zero_leak(self) -> None:
        from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge

        service = self.make_service(
            {
                "visibility": {
                    "enable_acl_rules": True,
                    "allow_self_timeline_everywhere": True,
                    "allow_group_public_in_private": False,
                }
            }
        )
        await service.initialize_database()
        bridge = MemoryCompanionBridge(service)

        # 1) record_shared_experience & record_persona_life respect attribution and never hardcode bot_self
        shared_id = await bridge.record_shared_experience(
            content="SECRET_BRIDGE_SHARED_901 京都夜晚散步",
            experience_type="journey",
            owner_bot_id="bot-a",
            user_id="u-owner",
            persona_id="p-aria",
            role_id="companion",
            platform="onebot_qq",
            session_id="onebot_qq:FriendMessage:u-owner",
            scope="private",
            source_plugin="astrbot_plugin_map_companion",
        )
        life_id = await bridge.record_persona_life(
            content="SECRET_BRIDGE_LIFE_902 私聊备忘",
            scope="private",
            user_id="u-owner",
            owner_bot_id="bot-a",
            persona_id="p-aria",
            role_id="companion",
            platform="onebot_qq",
            session_id="onebot_qq:FriendMessage:u-owner",
            source_plugin="astrbot_plugin_map_companion",
        )
        shared_rec = await service.store.get_memory(shared_id)
        life_rec = await service.store.get_memory(life_id)
        assert shared_rec is not None and life_rec is not None
        self.assertEqual("private_pair", shared_rec.visibility)
        self.assertEqual("bot-a", shared_rec.owner_bot_id)
        self.assertEqual("p-aria", shared_rec.metadata.get("persona_id"))
        self.assertEqual("private_pair", life_rec.visibility)
        self.assertEqual("bot-a", life_rec.owner_bot_id)
        self.assertEqual("p-aria", life_rec.metadata.get("persona_id"))

        # Owner private search sees both
        owner_ctx = SessionContext(
            session_id="onebot_qq:FriendMessage:u-owner",
            scope="private",
            platform="onebot_qq",
            user_id="u-owner",
            bot_id="bot-a",
            persona_id="p-aria",
        )
        owner_hits = await service.search("SECRET_BRIDGE_SHARED_901 SECRET_BRIDGE_LIFE_902", owner_ctx, top_k=10)
        self.assertEqual({shared_id, life_id}, {item.memory.id for item in owner_hits})

        # Stranger group / other user / other bot / other persona -> 0 hits
        for leak_ctx in (
            SessionContext(
                session_id="onebot_qq:GroupMessage:g-stranger",
                scope="group",
                platform="onebot_qq",
                user_id="u-stranger",
                group_id="g-stranger",
                bot_id="bot-a",
                persona_id="p-aria",
            ),
            SessionContext(
                session_id="onebot_qq:FriendMessage:u-stranger",
                scope="private",
                platform="onebot_qq",
                user_id="u-stranger",
                bot_id="bot-a",
                persona_id="p-aria",
            ),
            SessionContext(
                session_id="onebot_qq:FriendMessage:u-owner",
                scope="private",
                platform="onebot_qq",
                user_id="u-owner",
                bot_id="bot-b",
                persona_id="p-aria",
            ),
            SessionContext(
                session_id="onebot_qq:FriendMessage:u-owner",
                scope="private",
                platform="onebot_qq",
                user_id="u-owner",
                bot_id="bot-a",
                persona_id="p-other",
            ),
        ):
            self.assertEqual(
                [],
                await service.search("SECRET_BRIDGE_SHARED_901 SECRET_BRIDGE_LIFE_902", leak_ctx, top_k=10),
            )

        # 2) VisibilityPolicy defense-in-depth blocks legacy bot_self with private scope/sensitivity/user object
        policy = VisibilityPolicy(allow_self_timeline_everywhere=True)
        group_ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:g-999",
            scope="group",
            platform="onebot_qq",
            user_id="u-stranger",
            group_id="g-999",
            bot_id="bot-a",
            persona_id="p-aria",
        )
        other_priv_ctx = SessionContext(
            session_id="onebot_qq:FriendMessage:u-stranger",
            scope="private",
            platform="onebot_qq",
            user_id="u-stranger",
            bot_id="bot-a",
            persona_id="p-aria",
        )
        legacy_priv_scope = MemoryRecord(
            id="leg_bs_priv",
            scope="private",
            session_id="onebot_qq:FriendMessage:u-owner",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot-a"),
            object=EntityRef.bot_self("bot-a"),
            visibility="bot_self",
            owner_bot_id="bot-a",
            metadata={"owner_bot_id": "bot-a", "persona_id": "p-aria"},
        )
        legacy_user_obj = MemoryRecord(
            id="leg_bs_user",
            scope="unknown",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot-a"),
            object=EntityRef(kind="user", id="u-owner"),
            visibility="bot_self",
            sensitivity="public",
            owner_bot_id="bot-a",
            metadata={"owner_bot_id": "bot-a", "persona_id": "p-aria"},
        )
        legacy_priv_sens = MemoryRecord(
            id="leg_bs_sens",
            scope="unknown",
            session_id="",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot-a"),
            object=EntityRef.bot_self("bot-a"),
            visibility="bot_self",
            sensitivity="private",
            owner_bot_id="bot-a",
            metadata={"owner_bot_id": "bot-a", "persona_id": "p-aria"},
        )
        legacy_meta_bound = MemoryRecord(
            id="leg_bs_meta_bound",
            scope="unknown",
            session_id="onebot_qq:FriendMessage:u-owner",
            platform="onebot_qq",
            subject=EntityRef.bot_self("bot-a"),
            object=EntityRef.bot_self("bot-a"),
            visibility="bot_self",
            sensitivity="internal",
            owner_bot_id="bot-a",
            metadata={"owner_bot_id": "bot-a", "persona_id": "p-aria", "user_id": "u-owner"},
        )
        self.assertFalse(policy.is_visible(legacy_priv_scope, group_ctx)[0])
        self.assertFalse(policy.is_visible(legacy_priv_scope, other_priv_ctx)[0])
        self.assertTrue(policy.is_visible(legacy_priv_scope, owner_ctx)[0])
        self.assertFalse(policy.is_visible(legacy_user_obj, group_ctx)[0])
        self.assertFalse(policy.is_visible(legacy_user_obj, other_priv_ctx)[0])
        self.assertTrue(policy.is_visible(legacy_user_obj, owner_ctx)[0])
        self.assertFalse(policy.is_visible(legacy_priv_sens, group_ctx)[0])
        self.assertFalse(policy.is_visible(legacy_priv_sens, other_priv_ctx)[0])
        self.assertFalse(policy.is_visible(legacy_meta_bound, group_ctx)[0])
        self.assertFalse(policy.is_visible(legacy_meta_bound, other_priv_ctx)[0])
        self.assertTrue(policy.is_visible(legacy_meta_bound, owner_ctx)[0])

        # 3) deactivate() blocks all bridge writes and reads with zero DB penetration
        bridge.deactivate()
        self.assertEqual("", await bridge.record_event(content="AFTER_SHUTDOWN_EVENT"))
        self.assertEqual("", await bridge.record_persona_life(content="AFTER_SHUTDOWN_LIFE", user_id="u-owner"))
        self.assertEqual(
            "",
            await bridge.record_shared_experience(
                content="AFTER_SHUTDOWN_SHARED", experience_type="journey", user_id="u-owner", bot_id="bot-a"
            ),
        )
        self.assertEqual([], await bridge.search("SECRET_BRIDGE_SHARED_901", session_context=owner_ctx))
        for res in (
            await bridge.run_unified_profile_portrait_batch("p1"),
            await bridge.read_unified_profile_portrait({"person_id": "p1"}),
            await bridge.unified_profile_portrait_status("p1"),
            await bridge.read_bot_personal_profile("q"),
            await bridge.read_bot_profile("daily_schedule", "q"),
        ):
            self.assertFalse(res.get("ok"))
            self.assertEqual("bridge_inactive", res.get("error_code"))
        with service.store._lock:
            row_count = service.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        self.assertEqual(2, row_count)


if __name__ == "__main__":
    unittest.main()
