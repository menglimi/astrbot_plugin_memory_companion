"""Comprehensive unit, ACL, and regression tests for Summarizer and core-memory consolidator relational glossary, supersedes_id, and playful_seed prompt/schema tests.
"""

from __future__ import annotations

from contextlib import ExitStack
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

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.companion_linkage import (
    CompanionMemoryLinkage,
    REGISTRY_ATTRIBUTE,
)
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.core_memory_consolidator import (
    consolidate_core_memories,
    get_core_memory_consolidator_schema,
)
from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.local_time import local_tz
from astrbot_plugin_memory_companion.core.memory_lifecycle import (
    is_open_loop_candidate,
    is_open_loop_resolved,
    open_loop_expired,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.prospective_loops import (
    PLAYFUL_SEED_DEFAULT_TTL,
    RELATIONAL_GLOSSARY_CORE_LABEL,
    SOFT_MISS_RETIRE_THRESHOLD,
    apply_open_loop_closure,
    apply_open_loop_soft_miss,
    merge_relational_glossary_entries,
    should_surface_open_loop_for_recency,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.structured_schemas import (
    get_summarizer_schema,
    normalize_schema_for_gemini,
    to_anthropic_tool_definition,
    validate_openai_strict_schema,
)
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer


_PC_ITEM_FIELDS = (
    "id",
    "content",
    "occurred_at",
    "source",
    "source_session_id",
    "source_user_id",
    "source_bot_id",
    "source_original_bot_id",
)


class _FakeRegistry:
    def __init__(self, scope: dict | None) -> None:
        self.scope = scope
        self.registered: dict[str, dict] = {}

    def register(self, provider_id: str, **kwargs) -> str:
        self.registered[provider_id] = kwargs
        return "reg-prospective"

    def unregister(self, _registration_id: str) -> None:
        self.registered.clear()

    def authorize_memory_read(self, _request) -> dict:
        if self.scope is None:
            raise PermissionError("authorization_revoked")
        return self.scope


class _RecordingProvider:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def text_chat(self, *, prompt: str = "", **_kwargs):
        self.prompts.append(prompt)
        body = self.responses.pop(0) if self.responses else {"outcome": "no_memory"}
        return SimpleNamespace(completion_text=json.dumps(body, ensure_ascii=False))


def _build_scope(
    *,
    user_id: str = "u1",
    bot_id: str = "bot1",
    persona_id: str = "persona_alpha",
    platform: str = "chat",
    since: str | None = None,
) -> dict:
    return {
        "schema": "companion.linked-memory-read.v1",
        "persona_id": persona_id,
        "reader_user_id": user_id,
        "members": [
            {
                "session_id": f"{platform}:FriendMessage:{user_id}",
                "platform": platform,
                "native_account_id": user_id,
                "bot_id": f"internal-{bot_id}",
                "account_id": bot_id,
                "memory_identity": {"owner_bot_id": bot_id, "platform_name": platform},
                "since": since,
            }
        ],
    }


def _make_open_loop_record(
    record_id: str,
    topic: str,
    *,
    user_id: str = "u1",
    bot_id: str = "bot1",
    persona_id: str = "persona_alpha",
    platform: str = "chat",
    scope: str = "private",
    group_id: str = "",
    session_id: str | None = None,
    visibility: str = "private_pair",
    sensitivity: str = "internal",
    occurred_at: str,
    kind: str = "promise",
    owner: str = "both",
    due_at: str = "",
    surface_phrase: str = "",
    true_meaning: str = "",
    recurrence: str = "",
    playful_seed: bool = False,
    soft_miss_count: int = 0,
    valid_to: str = "",
    extra_meta: dict | None = None,
) -> MemoryRecord:
    sid = session_id if session_id is not None else (
        f"{platform}:GroupMessage:{group_id or 'g1'}" if scope == "group" else f"{platform}:FriendMessage:{user_id}"
    )
    loop_entry: dict = {
        "topic": topic,
        "kind": kind,
        "owner": owner,
        "due_at": due_at,
        "refs": ["e1"],
    }
    if surface_phrase:
        loop_entry["surface_phrase"] = surface_phrase
    if true_meaning:
        loop_entry["true_meaning"] = true_meaning
    if recurrence:
        loop_entry["recurrence"] = recurrence
    if playful_seed:
        loop_entry["playful_seed"] = True
    if soft_miss_count > 0:
        loop_entry["soft_miss_count"] = soft_miss_count
    meta: dict = {
        "persona_id": persona_id,
        "owner_bot_id": bot_id,
        "open_loops_structured": True,
        "open_loops": [loop_entry],
        "open_loop_weight": 0.78,
        "promise_weight": 0.75 if kind == "promise" else 0.35,
    }
    if playful_seed:
        meta["playful_seed"] = True
    if soft_miss_count > 0:
        meta["soft_miss_count"] = soft_miss_count
    if valid_to:
        meta["open_loop_valid_to"] = valid_to
    if extra_meta:
        meta.update(extra_meta)
    return MemoryRecord(
        id=record_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id=user_id, name="小晴", role="user"),
        object=EntityRef.bot_self(bot_id),
        scope=scope,
        group_id=group_id,
        session_id=sid,
        platform=platform,
        visibility=visibility,
        sensitivity=sensitivity,
        lifecycle="stable_memory",
        review_status="auto",
        validity_status="active",
        content=topic,
        owner_bot_id=bot_id,
        created_at=occurred_at,
        updated_at=occurred_at,
        occurred_at=occurred_at,
        metadata=meta,
    )


def _make_plain_episodic(
    record_id: str,
    content: str,
    *,
    occurred_at: str,
    user_id: str = "u1",
    bot_id: str = "bot1",
    persona_id: str = "persona_alpha",
    platform: str = "chat",
) -> MemoryRecord:
    return MemoryRecord(
        id=record_id,
        memory_type="manual_memory",
        subject=EntityRef(kind="user", id=user_id, role="user"),
        object=EntityRef.bot_self(bot_id),
        scope="private",
        session_id=f"{platform}:FriendMessage:{user_id}",
        platform=platform,
        visibility="private_pair",
        lifecycle="stable_memory",
        review_status="auto",
        validity_status="active",
        content=content,
        owner_bot_id=bot_id,
        created_at=occurred_at,
        updated_at=occurred_at,
        occurred_at=occurred_at,
        metadata={"persona_id": persona_id, "owner_bot_id": bot_id},
    )


class ProspectiveGlossaryPromptTests(unittest.TestCase):
    def test_schemas_are_openai_strict_gemini_safe_and_kv_cache_invariant(self) -> None:
        for is_group in (False, True):
            s0 = get_summarizer_schema(is_group, False)
            s1 = get_summarizer_schema(is_group, True)
            self.assertEqual(s0, s1)
            self.assertEqual([], validate_openai_strict_schema(s0))
            ol_props = s0["properties"]["open_loops"]["items"]["properties"]
            for field in ("surface_phrase", "true_meaning", "due_at", "recurrence", "playful_seed", "supersedes_id", "valid_to"):
                self.assertIn(field, ol_props)
            if not is_group:
                self.assertIn("relational_glossary", s0["properties"])
            else:
                self.assertNotIn("relational_glossary", s0["properties"])
            gem = normalize_schema_for_gemini(s0)
            self.assertEqual("object", gem["type"])
            anth = to_anthropic_tool_definition("emit_summary", s0)
            self.assertEqual("object", anth["input_schema"]["type"])

        cons_schema = get_core_memory_consolidator_schema()
        self.assertEqual([], validate_openai_strict_schema(cons_schema))
        self.assertIn("playful_seed", cons_schema["properties"]["actions"]["items"]["properties"])
        self.assertEqual("object", normalize_schema_for_gemini(cons_schema)["type"])

    def test_summarizer_handles_both_rich_and_sparse_weaker_model_json_and_filters_sarcasm(self) -> None:
        summarizer = MemorySummarizer()
        rows = [
            {
                "id": "e1",
                "event_type": "user_message",
                "scope": "private",
                "subject_id": "u1",
                "subject_name": "小晴",
                "content": "以后我说补给就是去超市采购，下周三一起去补给吧！",
                "occurred_at": "2026-12-27T14:00:00+08:00",
            },
            {
                "id": "e2",
                "event_type": "user_message",
                "scope": "private",
                "subject_id": "u1",
                "subject_name": "小晴",
                "content": "哈哈其实我还挺想要早安吻的",
                "occurred_at": "2026-12-27T14:02:00+08:00",
            },
        ]
        active = [{"memory_id": "mem_prev_dinner", "topic": "周二去补给", "surface_phrase": "补给", "true_meaning": "去超市采购", "due_at": "2026-12-29"}]
        prompt = summarizer._build_prompt(rows, "private", active_open_loops=active)
        self.assertIn("暗号:补给↔去超市采购", prompt)
        self.assertIn("due:2026-12-29", prompt)

        # Rich JSON (flagship model)
        rich = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-12-27 下午小晴约定用补给指代去超市采购，并约好下周三去补给，还笑着说想要早安吻。",
                "summary_refs": ["e1", "e2"],
                "sentiment": "positive",
                "open_loops": [
                    {
                        "topic": "下周三一起去超市采购",
                        "kind": "promise",
                        "owner": "both",
                        "due_at": "2027-01-06",
                        "surface_phrase": "补给",
                        "true_meaning": "去超市采购",
                        "recurrence": "once",
                        "playful_seed": False,
                        "supersedes_id": "mem_prev_dinner",
                        "valid_to": "",
                        "refs": ["e1"],
                    },
                    {
                        "topic": "以后早上想要早安吻",
                        "kind": "promise",
                        "owner": "bot",
                        "due_at": "",
                        "surface_phrase": "",
                        "true_meaning": "早安吻",
                        "recurrence": "daily",
                        "playful_seed": True,
                        "supersedes_id": "mem_hallucinated_id",
                        "valid_to": "",
                        "refs": ["e2"],
                    },
                ],
                "relational_glossary": [
                    {"surface_phrase": "补给", "true_meaning": "去超市采购", "kind": "shared_code", "playful_seed": False, "refs": ["e1"]},
                    {"surface_phrase": "", "true_meaning": "早安吻", "kind": "warm_wish", "playful_seed": True, "refs": ["e2"]},
                ],
                "resolved_open_loop_ids": [],
            },
            rows,
            active_open_loops=active,
        )
        self.assertEqual(2, len(rich["open_loops"]))
        self.assertEqual("补给", rich["open_loops"][0]["surface_phrase"])
        self.assertEqual("去超市采购", rich["open_loops"][0]["true_meaning"])
        self.assertEqual("mem_prev_dinner", rich["open_loops"][0]["supersedes_id"])
        self.assertTrue(rich["open_loops"][1]["playful_seed"])
        self.assertNotIn("supersedes_id", rich["open_loops"][1])  # hallucinated ID stripped!
        self.assertEqual(2, len(rich["relational_glossary"]))

        # Sparse / weaker-model JSON (omits ALL new fields!)
        sparse = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-12-27 下午小晴约好下周三去补给。",
                "summary_refs": ["e1"],
                "open_loops": [
                    {"topic": "下周三一起去补给", "kind": "promise", "owner": "both", "due_at": "2027-01-06", "refs": ["e1"]}
                ],
            },
            rows,
        )
        self.assertEqual(1, len(sparse["open_loops"]))
        self.assertEqual("下周三一起去补给", sparse["open_loops"][0]["topic"])
        self.assertNotIn("surface_phrase", sparse["open_loops"][0])
        self.assertEqual([], sparse["relational_glossary"])

        # Negative sarcasm/venting filtered out cleanly!
        sarcasm_rows = [
            {
                "id": "e_sarc",
                "event_type": "user_message",
                "scope": "private",
                "subject_id": "u1",
                "subject_name": "小晴",
                "content": "气死我了明天记得把我拉黑算了",
                "occurred_at": "2026-12-27T15:00:00+08:00",
            }
        ]
        sarcasm_norm = summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-12-27 下午小晴生气说气话要拉黑。",
                "summary_refs": ["e_sarc"],
                "sentiment": "negative",
                "summary_epistemic_stance": "joke_or_sarcasm",
                "open_loops": [
                    {"topic": "明天把我拉黑", "kind": "promise", "owner": "bot", "playful_seed": True, "refs": ["e_sarc"]}
                ],
                "relational_glossary": [
                    {"surface_phrase": "拉黑", "true_meaning": "生气气话", "kind": "warm_wish", "playful_seed": True, "refs": ["e_sarc"]}
                ],
            },
            sarcasm_rows,
        )
        self.assertEqual([], sarcasm_norm["open_loops"])
        self.assertEqual([], sarcasm_norm["relational_glossary"])



class ProspectiveGlossaryE2EAsyncTests(unittest.IsolatedAsyncioTestCase):
    def _make_linkage(
        self,
        store: MemoryStore,
        scope: dict,
        *,
        config_raw: dict | None = None,
    ) -> tuple[CompanionMemoryLinkage, _FakeRegistry]:
        cfg = ConfigView(config_raw or {"private_companion_bridge": {"enabled": True}})
        service = SimpleNamespace(
            store=store,
            config=cfg,
            search_context_slots=None,
            _user_memory_category=lambda _t: "private_conversation",
        )
        registry = _FakeRegistry(scope)
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: registry})
        plugin = SimpleNamespace(context=context, service=service)
        linkage = CompanionMemoryLinkage(plugin)
        self.assertTrue(linkage.register())
        return linkage, registry

    async def test_e2e_summarizer_glossary_into_core_memory_supersedes_and_consolidator_seed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={
                    "retrieval": {"embedding_enabled": False},
                    "core_memory": {"enabled": True, "consolidator_enabled": True, "consolidator_window_hour": 4},
                    "memory_summary": {
                        "enabled": True,
                        "min_events": 1,
                        "max_events_per_batch": 20,
                        "max_calls_per_batch": 2,
                        "hourly_call_limit": 50,
                        "enable_auto_summary": False,
                    },
                    "memory_capture": {"proposal_mode": "hybrid"},
                    "private_companion_bridge": {"enabled": True},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *args: None

            tz = local_tz()
            now_local = datetime.now(tz)
            r1_dt = now_local - timedelta(days=1)
            r1_iso = r1_dt.isoformat(timespec="seconds")
            r1_date = r1_dt.strftime("%Y-%m-%d")
            r2_iso = now_local.isoformat(timespec="seconds")
            r2_date = now_local.strftime("%Y-%m-%d")
            next_week = (now_local.date() + timedelta(days=6)).isoformat()

            priv_ctx = SessionContext(
                session_id="chat:FriendMessage:u1",
                scope="private",
                platform="chat",
                user_id="u1",
                user_name="小晴",
                bot_id="bot1",
                persona_id="persona_alpha",
            )
            e1 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u1",
                object_id="bot1",
                content="以后我说补给就是去超市采购，明天一起去补给吧",
                occurred_at=r1_iso,
                metadata={"sender_name": "小晴", "owner_bot_id": "bot1", "persona_id": "persona_alpha"},
            )
            p1 = _RecordingProvider(
                [
                    {
                        "outcome": "memory",
                        "summary": f"{r1_date} 小晴约定用补给指代去超市采购，并约好明天去补给。",
                        "summary_refs": [e1],
                        "topics": ["补给", "吃饭"],
                        "key_facts": [],
                        "assertions": [],
                        "associations": [],
                        "routine_check_notes": [],
                        "self_experience": "",
                        "sentiment": "positive",
                        "open_loops": [
                            {
                                "topic": "明天一起去补给",
                                "kind": "promise",
                                "owner": "both",
                                "due_at": r2_date,
                                "surface_phrase": "补给",
                                "true_meaning": "去超市采购",
                                "recurrence": "once",
                                "playful_seed": False,
                                "supersedes_id": "",
                                "valid_to": "",
                                "refs": [e1],
                            }
                        ],
                        "relational_glossary": [
                            {
                                "surface_phrase": "补给",
                                "true_meaning": "去超市采购",
                                "kind": "shared_code",
                                "playful_seed": False,
                                "refs": [e1],
                            }
                        ],
                        "resolved_open_loop_ids": [],
                        "importance": 0.72,
                    }
                ]
            )

            async def _att1(*_a, **_kw):
                return [{"provider": p1, "provider_id": "p1", "source": "primary"}]

            service._summary_provider_attempts = _att1
            sum1_id = await service.maybe_summarize_session(priv_ctx, force=True)
            self.assertTrue(sum1_id)

            # Reactive Layer-2 <core_memory> IMMEDIATELY contains the dual-meaning gloss!
            core_blocks = await service.core_memories_for_context(priv_ctx)
            prefix_text, _core_ids, _refs = InjectionComposer.compose_core_memory_prefix(core_blocks)
            self.assertIn(RELATIONAL_GLOSSARY_CORE_LABEL, prefix_text)
            self.assertIn("暗号「补给」↔「去超市采购」", prefix_text)
            self.assertIn("可直说也可顺口玩梗", prefix_text)

            # Proactive companion_linkage._read() sees BOTH <core_memory> AND the active open_loop!
            scope = _build_scope()
            registry = _FakeRegistry(scope)
            linkage = CompanionMemoryLinkage(
                SimpleNamespace(context=SimpleNamespace(**{REGISTRY_ATTRIBUTE: registry}), service=service)
            )
            self.assertTrue(linkage.register())
            proactive_r1 = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
            self.assertIn("暗号「补给」↔「去超市采购」", proactive_r1["items"][0]["content"])
            self.assertEqual([sum1_id], [lp["memory_id"] for lp in proactive_r1["open_loops"]])
            self.assertEqual("补给", proactive_r1["open_loops"][0]["surface_phrase"])
            self.assertEqual("去超市采购", proactive_r1["open_loops"][0]["true_meaning"])

            # bridge_search_open_loops also surfaces future/today due_at even within <0.5d, strictly persona-isolated!
            bridge_loops = await service.bridge_search_open_loops(
                session_id=priv_ctx.session_id, owner_bot_id="bot1", persona_id="persona_alpha", limit=3,
            )
            self.assertEqual([sum1_id], [b["memory_id"] for b in bridge_loops])
            self.assertEqual("补给", bridge_loops[0]["surface_phrase"])
            other_persona_bridge = await service.bridge_search_open_loops(
                session_id=priv_ctx.session_id, owner_bot_id="bot1", persona_id="persona_beta", limit=3,
            )
            self.assertEqual([], other_persona_bridge)

            # Round 2: user reschedules -> supersedes_id automatically closes sum1_id!
            e2 = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id="u1",
                object_id="bot1",
                content="今天临时加班，补给改到下周再去吧",
                occurred_at=r2_iso,
                metadata={"sender_name": "小晴", "owner_bot_id": "bot1", "persona_id": "persona_alpha"},
            )
            p2 = _RecordingProvider(
                [
                    {
                        "outcome": "memory",
                        "summary": f"{r2_date} 小晴因为加班，把补给改约到了下周。",
                        "summary_refs": [e2],
                        "topics": ["补给"],
                        "key_facts": [],
                        "assertions": [],
                        "associations": [],
                        "routine_check_notes": [],
                        "self_experience": "",
                        "sentiment": "neutral",
                        "open_loops": [
                            {
                                "topic": "下周再去补给",
                                "kind": "promise",
                                "owner": "both",
                                "due_at": next_week,
                                "surface_phrase": "补给",
                                "true_meaning": "去超市采购",
                                "recurrence": "once",
                                "playful_seed": False,
                                "supersedes_id": sum1_id,
                                "valid_to": "",
                                "refs": [e2],
                            }
                        ],
                        "relational_glossary": [],
                        "resolved_open_loop_ids": [],
                        "importance": 0.68,
                    }
                ]
            )

            async def _att2(*_a, **_kw):
                return [{"provider": p2, "provider_id": "p2", "source": "primary"}]

            service._summary_provider_attempts = _att2
            sum2_id = await service.maybe_summarize_session(priv_ctx, force=True)
            self.assertTrue(sum2_id)
            old_sum = await service.store.get_memory(sum1_id)
            self.assertEqual("stable_memory", old_sum.lifecycle)
            self.assertTrue(is_open_loop_resolved(old_sum))
            self.assertEqual("superseded", old_sum.metadata.get("open_loop_status"))
            self.assertEqual(sum2_id, old_sum.metadata.get("superseded_by"))

            proactive_r2 = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
            self.assertEqual([sum2_id], [lp["memory_id"] for lp in proactive_r2["open_loops"]])
            self.assertEqual(next_week, proactive_r2["open_loops"][0]["due_at"])

            # CoreMemoryConsolidator supports playful_seed auto 7-day TTL AND sparse legacy actions!
            cons_provider = _RecordingProvider(
                [
                    {
                        "actions": [
                            {
                                "op": "set",
                                "label": "morning_wish",
                                "kind": "preference",
                                "priority": 65,
                                "content": "小念头：对方笑着提过想要早安吻（随心情自然互动）",
                                "valid_from": "",
                                "valid_to": "",
                                "playful_seed": True,
                                "reason": "warm playful wish 7d trial",
                            }
                        ]
                    }
                ]
            )
            service._summary_provider = AsyncMock(return_value=cons_provider)
            cons_now = datetime(now_local.year, now_local.month, now_local.day, 5, 0, tzinfo=tz)
            cons_res = await consolidate_core_memories(service, now=cons_now, force=True)
            self.assertTrue(cons_res["ok"], cons_res)
            self.assertEqual(1, cons_res["applied"])
            all_core = await service.store.list_core_memories(limit=50, include_expired=True)
            wish_block = next(b for b in all_core if (b.metadata or {}).get("core_label") == "morning_wish")
            expected_end_date = (cons_now + PLAYFUL_SEED_DEFAULT_TTL).date().isoformat()
            self.assertTrue(wish_block.valid_to)
            self.assertEqual(
                expected_end_date,
                datetime.fromisoformat(wish_block.valid_to.replace("Z", "+00:00")).astimezone(tz).date().isoformat(),
            )
            self.assertTrue((wish_block.metadata or {}).get("playful_seed"))

            # Mixed open_loops (7-day seed + durable 30-day promise without valid_to)
            # MUST NEVER set record-level open_loop_valid_to!
            ev_mix = await service.store.add_timeline_event(
                event_type="user_message",
                session_id=priv_ctx.session_id,
                scope="private",
                subject_id=priv_ctx.user_id,
                object_id=priv_ctx.user_id,
                content="下个月一起去旅行，顺便这几天也提醒我看展",
                occurred_at=(now_local + timedelta(minutes=10)).isoformat(),
                metadata={"platform": "qq", "owner_bot_id": "bot1", "bot_id": "bot1", "persona_id": "p_main"},
            )
            p3 = _RecordingProvider(
                [
                    {
                        "outcome": "memory",
                        "summary": "约好下个月一起去旅行，并顺口提了这几天看展。",
                        "summary_refs": [ev_mix],
                        "open_loops": [
                            {
                                "topic": "这几天看展",
                                "kind": "promise",
                                "owner": "both",
                                "playful_seed": True,
                                "valid_to": (now_local + timedelta(days=7)).date().isoformat(),
                                "refs": [ev_mix],
                            },
                            {
                                "topic": "下个月一起去旅行",
                                "kind": "promise",
                                "owner": "both",
                                "playful_seed": False,
                                "valid_to": "",
                                "refs": [ev_mix],
                            },
                        ],
                    }
                ]
            )

            async def _att3(*_a, **_kw):
                return [{"provider": p3, "provider_id": "p3", "source": "primary"}]

            service._summary_provider_attempts = _att3
            sum3_id = await service.maybe_summarize_session(priv_ctx, force=True)
            self.assertTrue(sum3_id)
            sum3_rec = await service.store.get_memory(sum3_id)
            self.assertNotIn("open_loop_valid_to", sum3_rec.metadata or {})



if __name__ == "__main__":
    unittest.main()
