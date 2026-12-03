from __future__ import annotations

from contextlib import ExitStack
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.absorb import RELATION_SOURCE_USER
from astrbot_plugin_memory_companion.core.assertions import ASSERTION_MEMORY_TYPE
from astrbot_plugin_memory_companion.core.models import EntityRef, SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer


class _StaticProvider:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0
        self.last_prompt = ""

    async def text_chat(self, **kwargs):
        self.calls += 1
        self.last_prompt = str(kwargs.get("prompt") or "")
        return SimpleNamespace(
            completion_text=json.dumps(self.payload, ensure_ascii=False)
        )


def _base_config() -> dict:
    return {
        "startup": {"background_grace_seconds": 60},
        "memory_summary": {
            "min_events": 1,
            "trigger_event_count": 1,
            "max_events_per_summary": 20,
            "max_retries": 2,
            "retry_backoff_seconds": 0,
            "max_calls_per_session_hour": 60,
        },
        "memory_capture": {
            "enabled": True,
            "capture_user_messages": True,
            "extract_stable_facts": True,
            "proposal_mode": "hybrid",
            "hybrid_demote_regex_to_candidate": True,
        },
        "retrieval": {"embedding_enabled": False},
        "source_semantic": {"enabled": False},
    }


class ApplySpeakerNamesUnitTests(unittest.TestCase):
    def test_override_and_fallback_preserve_identity_keys_and_do_not_mutate_input(self) -> None:
        raw_id = "0123456789ABCDEF0123456789ABCDEF"
        raw_rows = [
            {
                "id": "e1",
                "event_type": "user_message",
                "subject_id": raw_id,
                "content": "我今天做了咖喱饭",
                "metadata": {"sender_name": "PlatNick"},
                "occurred_at": "2026-11-26T18:00:00+08:00",
            },
            {
                "id": "e2",
                "event_type": "user_message",
                "subject_id": raw_id,
                "content": "味道还不错",
                "metadata": {"sender_name": ""},
                "occurred_at": "2026-11-26T18:01:00+08:00",
            },
            {
                "id": "e3",
                "event_type": "bot_response",
                "subject_id": "self",
                "content": "听起来很香",
                "metadata": {"sender_name": "小伴"},
                "occurred_at": "2026-11-26T18:02:00+08:00",
            },
            {
                "id": "e4",
                "event_type": "user_message",
                "subject_id": "u_other",
                "content": "我也想吃",
                "metadata": {"sender_name": "FreshGroupNick"},
                "occurred_at": "2026-11-26T18:03:00+08:00",
            },
            {
                "id": "e5",
                "event_type": "user_message",
                "subject_id": "u_empty",
                "content": "路过围观",
                "metadata": {"sender_name": "u_empty"},
                "occurred_at": "2026-11-26T18:04:00+08:00",
            },
        ]

        resolved = MemorySummarizer.apply_speaker_names(
            raw_rows,
            override_names={raw_id: "阿青"},
            fallback_names={"u_other": "StaleNick", "u_empty": "林溪"},
        )

        # Input rows must never be mutated in place.
        self.assertEqual("PlatNick", raw_rows[0]["metadata"]["sender_name"])
        self.assertEqual("", raw_rows[1]["metadata"]["sender_name"])
        self.assertNotIn("raw_sender_name", raw_rows[0]["metadata"])

        # Override replaces both platform nick and empty sender_name while keeping subject_id.
        self.assertEqual("阿青", resolved[0]["metadata"]["sender_name"])
        self.assertEqual("PlatNick", resolved[0]["metadata"]["raw_sender_name"])
        self.assertEqual(raw_id, resolved[0]["subject_id"])
        self.assertEqual("阿青", resolved[1]["metadata"]["sender_name"])

        # Bot row untouched.
        self.assertEqual("小伴", resolved[2]["metadata"]["sender_name"])
        self.assertEqual("self", resolved[2]["subject_id"])

        # Fallback never overwrites a usable platform nickname, but fills raw-ID sender_name.
        self.assertEqual("FreshGroupNick", resolved[3]["metadata"]["sender_name"])
        self.assertEqual("林溪", resolved[4]["metadata"]["sender_name"])

        # Transcript and participants reflect resolved display names while keeping speaker_id.
        summarizer = MemorySummarizer()
        lines, _ = summarizer._transcript_lines_and_rows(resolved)
        parsed = [json.loads(line) for line in lines]
        self.assertEqual("阿青", parsed[0]["speaker"])
        self.assertEqual(raw_id, parsed[0]["speaker_id"])
        self.assertEqual("阿青", parsed[1]["speaker"])
        self.assertEqual("Bot: 小伴", parsed[2]["speaker"])
        self.assertEqual("FreshGroupNick", parsed[3]["speaker"])
        self.assertEqual("林溪", parsed[4]["speaker"])
        self.assertEqual(["阿青", "Bot", "FreshGroupNick", "林溪"], summarizer._participants_from_rows(resolved))


class SummarySpeakerPreferredAddressIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_store_relation_address_priority_and_platform_isolation(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            uid = "AA11BB22CC33DD44EE55FF6677889900"

            # Cross-platform user-confirmed relation_address (platform="") saved by People Panel
            # should apply when the platform-specific row has no relation_address.
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=uid, name="PlatNick"),
                aliases=[],
                profile={"last_scope": "private"},
                confidence=0.8,
            )
            await service.store.upsert_identity(
                platform="",
                entity=EntityRef(kind="user", id=uid, name=""),
                aliases=[],
                profile={
                    "relation_address": "阿青",
                    "relation_label": "好友",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.9,
            )
            # Unrelated platform entry must not interfere.
            await service.store.upsert_identity(
                platform="feishu",
                entity=EntityRef(kind="user", id=uid, name="OtherPlat"),
                aliases=[],
                profile={
                    "relation_address": "飞书昵称",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.95,
            )
            self.assertEqual(
                "阿青",
                await service.store.resolve_identity_relation_address(uid, platform="qq_official"),
            )

            # Exact-platform user-confirmed relation_address overrides cross-platform fallback.
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=uid, name="PlatNick"),
                aliases=[],
                profile={
                    "relation_address": "小青",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.9,
            )
            self.assertEqual(
                "小青",
                await service.store.resolve_identity_relation_address(uid, platform="qq_official"),
            )

            # Explicit user clear ("") on the exact platform respects the clear instead of
            # resurrecting an older lower-priority entry.
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=uid, name="PlatNick"),
                aliases=[],
                profile={
                    "relation_address": "",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.9,
            )
            self.assertEqual(
                "",
                await service.store.resolve_identity_relation_address(uid, platform="qq_official"),
            )

    async def test_private_summary_uses_relation_address_in_prompt_memory_assertions_and_kg(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            raw_id = "ABCDEF0123456789ABCDEF0123456789"
            priv_ctx = SessionContext(
                session_id=f"qq_official:FriendMessage:{raw_id}",
                scope="private",
                platform="qq_official",
                user_id=raw_id,
                user_name="",  # Simulates qq_official omitting sender_name
                bot_id="bot_official_1",
            )
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=raw_id, name="PlatNick"),
                aliases=["PlatNick"],
                profile={
                    "relation_label": "死党",
                    "relation_address": "阿青",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.9,
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id=raw_id,
                object_id=priv_ctx.bot_id,
                content="我特别喜欢喝桂花乌龙茶",
                metadata={"sender_name": ""},
                occurred_at="2026-11-26T20:00:00+08:00",
            )
            e2 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id=raw_id,
                object_id=priv_ctx.bot_id,
                content="周末准备去城西书店逛逛",
                metadata={"sender_name": "PlatNick"},
                occurred_at="2026-11-26T20:05:00+08:00",
            )

            provider = _StaticProvider(
                {
                    "outcome": "memory",
                    "summary": "2026-11-26 晚上阿青和我聊起喜欢喝桂花乌龙茶，还打算周末去城西书店逛逛。",
                    "canonical_summary": "2026-11-26 晚上阿青表示喜欢桂花乌龙茶并计划周末去城西书店。",
                    "summary_refs": [e1, e2],
                    "topics": ["饮品", "周末计划"],
                    "key_facts": [
                        {
                            "fact": "阿青特别喜欢喝桂花乌龙茶",
                            "subject_ids": [raw_id],
                            "refs": [e1],
                            "evidence": [{"ref": e1, "quote": "特别喜欢喝桂花乌龙茶"}],
                        }
                    ],
                    "assertions": [
                        {
                            "subject": "阿青",
                            "predicate": "preference",
                            "value": "特别喜欢喝桂花乌龙茶",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "sensitivity": "low",
                            "cross_scene_safe": True,
                            "refs": [e1],
                        }
                    ],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "positive",
                    "memory_tier": "normal",
                    "sensitivity": "internal",
                    "importance": 0.7,
                }
            )

            async def _attempts(*_args, **_kwargs):
                return [{"provider": provider, "provider_id": "p0", "source": "primary"}]

            service._summary_provider_attempts = _attempts
            summary_id = await service.maybe_summarize_session(priv_ctx)
            self.assertTrue(summary_id)

            # Prompt receives preferred address in session label & transcript speaker,
            # while keeping raw account id in speaker_id for stable attribution.
            self.assertIn("会话：私聊 阿青", provider.last_prompt)
            self.assertIn('"speaker":"阿青"', provider.last_prompt)
            self.assertIn(f'"speaker_id":"{raw_id}"', provider.last_prompt)
            self.assertNotIn(f'"speaker":"{raw_id}"', provider.last_prompt)
            self.assertNotIn('"speaker":"PlatNick"', provider.last_prompt)

            # Memory record keeps stable subject_id while using preferred address as subject_name.
            summary_mem = await service.store.get_memory(summary_id)
            self.assertIsNotNone(summary_mem)
            self.assertEqual(raw_id, summary_mem.subject.id)
            self.assertEqual("阿青", summary_mem.subject.name)
            self.assertIn("阿青", summary_mem.content)
            self.assertNotIn(raw_id, summary_mem.content)
            self.assertEqual(["阿青"], summary_mem.metadata.get("participants"))

            # Knowledge graph uses preferred address for person/window nodes and does NOT
            # mint a duplicate raw-ID person node from key_facts[].subject_ids.
            kg_nodes = service.store._conn.execute(
                "SELECT node_type, label FROM knowledge_nodes"
            ).fetchall()
            person_labels = [row["label"] for row in kg_nodes if row["node_type"] == "person"]
            window_labels = [row["label"] for row in kg_nodes if row["node_type"] == "window"]
            self.assertEqual(["阿青"], person_labels)
            self.assertEqual(["私聊 阿青"], window_labels)
            self.assertFalse(any(raw_id in row["label"] for row in kg_nodes))

            # Assertion authored with preferred address binds cleanly to raw_id.
            assertion_rows = service.store._conn.execute(
                "SELECT subject_id, subject_name, content FROM memories WHERE memory_type=?",
                (ASSERTION_MEMORY_TYPE,),
            ).fetchall()
            self.assertEqual(1, len(assertion_rows))
            self.assertEqual(raw_id, assertion_rows[0]["subject_id"])
            self.assertEqual("阿青", assertion_rows[0]["subject_name"])

    async def test_private_summary_falls_back_to_identity_display_name_when_sender_empty(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            raw_id = "11223344556677889900AABBCCDDEEFF"
            priv_ctx = SessionContext(
                session_id=f"qq_official:FriendMessage:{raw_id}",
                scope="private",
                platform="qq_official",
                user_id=raw_id,
                user_name="",
                bot_id="bot_official_1",
            )
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=raw_id, name="林溪"),
                aliases=[],
                profile={},
                confidence=0.85,
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id=raw_id,
                object_id=priv_ctx.bot_id,
                content="今晚打算早点睡",
                metadata={"sender_name": ""},
                occurred_at="2026-11-26T22:00:00+08:00",
            )
            provider = _StaticProvider(
                {
                    "outcome": "memory",
                    "summary": "2026-11-26 晚上林溪说今晚打算早点睡。",
                    "canonical_summary": "2026-11-26 晚上林溪计划早点休息。",
                    "summary_refs": [e1],
                    "topics": ["作息"],
                    "key_facts": [],
                    "assertions": [],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "neutral",
                    "importance": 0.55,
                }
            )

            async def _attempts(*_args, **_kwargs):
                return [{"provider": provider, "provider_id": "p0", "source": "primary"}]

            service._summary_provider_attempts = _attempts
            summary_id = await service.maybe_summarize_session(priv_ctx)
            self.assertTrue(summary_id)
            self.assertIn("会话：私聊 林溪", provider.last_prompt)
            self.assertIn('"speaker":"林溪"', provider.last_prompt)
            self.assertNotIn(f'"speaker":"{raw_id}"', provider.last_prompt)

    async def test_group_summary_never_leaks_private_relation_address_but_fills_missing_sender_name(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            uid1 = "FEDCBA9876543210FEDCBA9876543210"
            uid2 = "00112233445566778899AABBCCDDEEFF"
            group_ctx = SessionContext(
                session_id="qq_official:GroupMessage:g100",
                scope="group",
                platform="qq_official",
                user_id=uid1,
                user_name="阿木",
                group_id="g100",
                group_name="读书会",
                bot_id="bot_official_1",
            )
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=uid1, name="阿木"),
                aliases=[],
                profile={
                    "relation_address": "私密昵称",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.95,
            )
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=uid2, name="小陈"),
                aliases=[],
                profile={
                    "relation_address": "另一个私密称呼",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.95,
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=group_ctx.session_id,
                scope="group",
                subject_id=uid1,
                object_id=group_ctx.group_id,
                content="这周读完第三章吧",
                metadata={"sender_name": "阿木"},
                occurred_at="2026-11-26T20:00:00+08:00",
            )
            e2 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=group_ctx.session_id,
                scope="group",
                subject_id=uid2,
                object_id=group_ctx.group_id,
                content="好呀没问题",
                metadata={"sender_name": ""},
                occurred_at="2026-11-26T20:01:00+08:00",
            )
            provider = _StaticProvider(
                {
                    "outcome": "memory",
                    "summary": "2026-11-26 晚上在读书会群里，阿木提议这周读完第三章，小陈表示同意。",
                    "canonical_summary": "2026-11-26 晚上读书会群里阿木与小陈约定本周读完第三章。",
                    "summary_refs": [e1, e2],
                    "topics": ["读书会"],
                    "key_facts": [],
                    "assertions": [],
                    "associations": [],
                    "routine_check_notes": [],
                    "participants": ["阿木", "小陈"],
                    "self_experience": "",
                    "sentiment": "positive",
                    "importance": 0.65,
                }
            )

            async def _attempts(*_args, **_kwargs):
                return [{"provider": provider, "provider_id": "p0", "source": "primary"}]

            service._summary_provider_attempts = _attempts
            summary_id = await service.maybe_summarize_session(group_ctx)
            self.assertTrue(summary_id)

            # Private relation_address must NEVER appear in group prompts.
            self.assertNotIn("私密昵称", provider.last_prompt)
            self.assertNotIn("另一个私密称呼", provider.last_prompt)
            # Group member with empty sender_name gets identity display_name instead of raw ID.
            self.assertIn('"speaker":"阿木"', provider.last_prompt)
            self.assertIn('"speaker":"小陈"', provider.last_prompt)
            self.assertNotIn(f'"speaker":"{uid2}"', provider.last_prompt)

    async def test_resummarize_and_backlog_enrichment_use_private_relation_address(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None, config=_base_config(), plugin_root=ROOT, data_dir=Path(tmp)
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            raw_id = "99887766554433221100AABBCCDDEEFF"
            session_id = f"qq_official:FriendMessage:{raw_id}"
            await service.store.upsert_identity(
                platform="qq_official",
                entity=EntityRef(kind="user", id=raw_id, name="OldPlatNick"),
                aliases=[],
                profile={
                    "relation_address": "阿青",
                    "relation_source": RELATION_SOURCE_USER,
                },
                confidence=0.9,
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=session_id,
                scope="private",
                subject_id=raw_id,
                object_id="bot_1",
                content="我刚买了一盆迷迭香",
                metadata={"sender_name": "OldPlatNick", "platform": "qq_official", "bot_id": "bot_1"},
                occurred_at="2026-11-26T14:00:00+08:00",
            )
            e2 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=session_id,
                scope="private",
                subject_id=raw_id,
                object_id="bot_1",
                content="准备放在阳台上晒太阳",
                metadata={"sender_name": "", "platform": "qq_official", "bot_id": "bot_1"},
                occurred_at="2026-11-26T14:02:00+08:00",
            )

            # 1) Backlog enrichment picks up relation_address over platform nickname.
            enriched_ctx = await service._enrich_backlog_summary_context(
                session_id=session_id, scope="private"
            )
            self.assertEqual("阿青", enriched_ctx.user_name)

            # 2) Initial summary + one-click resummarize both use relation_address without
            # failing source-version checks on raw_rows.
            provider = _StaticProvider(
                {
                    "outcome": "memory",
                    "summary": "2026-11-26 下午阿青买了一盆迷迭香，打算放在阳台上晒太阳。",
                    "canonical_summary": "2026-11-26 下午阿青买了迷迭香放在阳台。",
                    "summary_refs": [e1, e2],
                    "topics": ["植物"],
                    "key_facts": [],
                    "assertions": [],
                    "associations": [],
                    "routine_check_notes": [],
                    "self_experience": "",
                    "sentiment": "positive",
                    "importance": 0.65,
                }
            )

            async def _attempts(*_args, **_kwargs):
                return [{"provider": provider, "provider_id": "p0", "source": "primary"}]

            service._summary_provider_attempts = _attempts
            summary_id = await service.maybe_summarize_session(enriched_ctx)
            self.assertTrue(summary_id)

            provider.last_prompt = ""
            resum = await service.resummarize_memory_from_timeline(summary_id, action="apply")
            self.assertTrue(resum.get("ok"))
            self.assertIn("会话：私聊 阿青", provider.last_prompt)
            self.assertIn('"speaker":"阿青"', provider.last_prompt)
            self.assertNotIn('"speaker":"OldPlatNick"', provider.last_prompt)
            self.assertNotIn(f'"speaker":"{raw_id}"', provider.last_prompt)


if __name__ == "__main__":
    unittest.main()
