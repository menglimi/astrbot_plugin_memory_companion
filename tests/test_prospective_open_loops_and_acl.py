"""Comprehensive unit, ACL, and regression tests for Prospective open-loop lifecycle, ACL isolation, redaction, and companion linkage surfacing.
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


class PureDomainProspectiveUnitTests(unittest.TestCase):
    def test_recency_cutoff_relaxed_only_for_future_today_due_or_overnight(self) -> None:
        tz = local_tz()
        # Local morning 08:00
        now_local = datetime(2026, 12, 28, 8, 0, tzinfo=tz)
        now_utc = now_local.astimezone(timezone.utc)

        # 1) Same local day, 2h ago, no due_at -> blocked (< 0.5d)
        same_day_plain = _make_open_loop_record(
            "ol_same_day",
            "待会儿继续聊那部剧",
            occurred_at=(now_local - timedelta(hours=2)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        )
        self.assertFalse(should_surface_open_loop_for_recency(same_day_plain, now=now_utc, tz=tz))

        # 2) Same local day, 2h ago, PAST due_at -> still blocked
        same_day_past_due = _make_open_loop_record(
            "ol_past_due",
            "昨天说好发歌单",
            occurred_at=(now_local - timedelta(hours=2)).astimezone(timezone.utc).isoformat(timespec="seconds"),
            due_at="2026-12-27",
        )
        self.assertFalse(should_surface_open_loop_for_recency(same_day_past_due, now=now_utc, tz=tz))

        # 3) Same local day, 1h ago, FUTURE due_at ("下周去补给") -> SURFACES!
        future_due = _make_open_loop_record(
            "ol_future_due",
            "下周三一起去补给",
            occurred_at=(now_local - timedelta(hours=1)).astimezone(timezone.utc).isoformat(timespec="seconds"),
            due_at="2027-01-04",
            surface_phrase="补给",
            true_meaning="去超市采购",
        )
        self.assertTrue(should_surface_open_loop_for_recency(future_due, now=now_utc, tz=tz))

        # 4) Same local day, 1h ago, TODAY due_at -> SURFACES!
        today_due = _make_open_loop_record(
            "ol_today_due",
            "今晚把练琴录音发你",
            occurred_at=(now_local - timedelta(hours=1)).astimezone(timezone.utc).isoformat(timespec="seconds"),
            due_at="2026-12-28",
        )
        self.assertTrue(should_surface_open_loop_for_recency(today_due, now=now_utc, tz=tz))

        # 5) Overnight crossover: yesterday 23:30 -> today 08:00 (8.5h = 0.35d < 0.5d, no due_at) -> SURFACES!
        overnight = _make_open_loop_record(
            "ol_overnight",
            "醒来后顺口聊起早安吻",
            occurred_at=datetime(2026, 12, 27, 23, 30, tzinfo=tz).astimezone(timezone.utc).isoformat(timespec="seconds"),
        )
        self.assertTrue(should_surface_open_loop_for_recency(overnight, now=now_utc, tz=tz))

        # 6) Older than 0.5d (18h ago, no due_at) -> SURFACES!
        older = _make_open_loop_record(
            "ol_older",
            "周末整理书单",
            occurred_at=(now_local - timedelta(hours=18)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        )
        self.assertTrue(should_surface_open_loop_for_recency(older, now=now_utc, tz=tz))

    def test_soft_miss_organic_fade_and_playful_seed_seven_day_ttl(self) -> None:
        now = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
        meta1, out1 = apply_open_loop_soft_miss(
            {"open_loops": [{"topic": "早安吻", "kind": "promise", "playful_seed": True}]},
            now_iso=now.isoformat(timespec="seconds"),
            reason="quiet_hours",
        )
        self.assertEqual(1, out1["soft_miss_count"])
        self.assertFalse(out1["retired"])
        self.assertEqual("active", out1["status"])
        rec1 = _make_open_loop_record(
            "ol_seed_1", "早安吻", occurred_at=now.isoformat(timespec="seconds"),
            playful_seed=True, soft_miss_count=1,
        )
        self.assertFalse(is_open_loop_resolved(rec1))

        meta2, out2 = apply_open_loop_soft_miss(
            meta1,
            now_iso=(now + timedelta(days=1)).isoformat(timespec="seconds"),
            reason="unengaged",
        )
        self.assertEqual(SOFT_MISS_RETIRE_THRESHOLD, out2["soft_miss_count"])
        self.assertTrue(out2["retired"])
        self.assertEqual("retired", out2["status"])
        self.assertEqual("retired", meta2["open_loop_status"])
        self.assertTrue(meta2["resolved_at"])

        rec_retired = _make_open_loop_record(
            "ol_seed_2", "早安吻", occurred_at=now.isoformat(timespec="seconds"),
            playful_seed=True, extra_meta=meta2,
        )
        self.assertTrue(is_open_loop_resolved(rec_retired))

        # Playful seed expires at >7 days while normal open loop stays valid past 7 days
        seed_rec = _make_open_loop_record(
            "ol_seed_ttl", "想要早安吻",
            occurred_at=(now - timedelta(days=8)).isoformat(timespec="seconds"),
            playful_seed=True,
        )
        normal_rec = _make_open_loop_record(
            "ol_normal_ttl", "下个月去书店",
            occurred_at=(now - timedelta(days=8)).isoformat(timespec="seconds"),
            playful_seed=False,
        )
        self.assertTrue(open_loop_expired(seed_rec, now=now))
        self.assertFalse(open_loop_expired(normal_rec, now=now))

        # Closure with explicit valid_to
        closed_meta, closed_out = apply_open_loop_closure(
            {"open_loops": [{"topic": "去补给"}]},
            status="cancelled",
            now_iso=now.isoformat(timespec="seconds"),
            reason="user_veto",
        )
        self.assertTrue(closed_out["retired"])
        self.assertEqual("cancelled", closed_meta["open_loop_status"])
        self.assertTrue(closed_meta["open_loop_valid_to"])

    def test_relational_glossary_merge_promotes_seed_and_preserves_dual_meaning(self) -> None:
        now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        entries1, content1, vt1 = merge_relational_glossary_entries(
            [],
            [{"surface_phrase": "", "true_meaning": "早安吻", "kind": "warm_wish", "playful_seed": True, "refs": ["e1"]}],
            now_utc=now,
        )
        self.assertEqual(1, len(entries1))
        self.assertTrue(vt1)  # 7-day trial TTL when only seeds exist
        self.assertIn("早安吻", content1)
        self.assertIn("试探中", content1)

        # User confirms & also agrees on shared code "补给" <-> "去超市采购"
        entries2, content2, vt2 = merge_relational_glossary_entries(
            entries1,
            [
                {"surface_phrase": "", "true_meaning": "早安吻", "kind": "warm_wish", "playful_seed": False, "refs": ["e2"]},
                {"surface_phrase": "补给", "true_meaning": "去超市采购", "kind": "shared_code", "playful_seed": False, "refs": ["e3"]},
            ],
            now_utc=now + timedelta(days=1),
        )
        self.assertEqual(2, len(entries2))
        self.assertEqual("", vt2)  # promoted to ongoing durable
        self.assertIn("暗号「补给」↔「去超市采购」", content2)
        self.assertIn("可直说也可顺口玩梗", content2)
        self.assertNotIn("禁止", content2)

        # Expired seed is pruned on next merge
        expired_seed = [{
            "surface_phrase": "",
            "true_meaning": "晚安小故事",
            "kind": "warm_wish",
            "playful_seed": True,
            "valid_to": (now - timedelta(days=1)).isoformat(timespec="seconds"),
            "refs": ["e0"],
        }]
        entries3, content3, _ = merge_relational_glossary_entries(expired_seed, [], now_utc=now)
        self.assertEqual([], entries3)
        self.assertEqual("", content3)

    def test_prospective_loops_imports_and_runs_in_bare_python_without_astrbot(self) -> None:
        import subprocess
        import sys

        probe = (
            "import sys\n"
            "class _BlockAstrBot:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'astrbot' or name.startswith('astrbot.'):\n"
            "            raise ModuleNotFoundError(name)\n"
            "        return None\n"
            "sys.meta_path.insert(0, _BlockAstrBot())\n"
            "from core import prospective_loops, memory_lifecycle\n"
            "m1, o1 = prospective_loops.apply_open_loop_soft_miss({'open_loops': [{'topic': '早安吻'}]}, now_iso='2026-12-28T08:00:00+00:00')\n"
            "m2, o2 = prospective_loops.apply_open_loop_soft_miss(m1, now_iso='2026-12-29T08:00:00+00:00')\n"
            "assert o1['soft_miss_count'] == 1 and not o1['retired']\n"
            "assert o2['soft_miss_count'] == 2 and o2['retired'] and o2['status'] == 'retired'\n"
            "entries, content, vt = prospective_loops.merge_relational_glossary_entries([], [{'surface_phrase': '补给', 'true_meaning': '去超市采购', 'kind': 'shared_code', 'playful_seed': False, 'refs': ['e1']}])\n"
            "assert len(entries) == 1 and '补给' in content and '去超市采购' in content and vt == ''\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(0, proc.returncode, f"Bare-Python import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


class CompanionLinkageAndLifecycleAsyncTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_linkage_read_surfaces_bounded_open_loops_with_acl_and_overnight_relaxation(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                tz = local_tz()
                now_local = datetime.now(tz)
                now_utc = now_local.astimezone(timezone.utc)
                today_iso = now_local.date().isoformat()
                next_week_iso = (now_local.date() + timedelta(days=7)).isoformat()
                # Ensure "1h ago" stays on the same local calendar day for the same-day negative test
                same_day_recent = (
                    (now_utc - timedelta(minutes=30))
                    if (now_utc - timedelta(minutes=30)).astimezone(tz).date() == now_local.date()
                    else now_utc
                ).isoformat(timespec="seconds")
                overnight_ts = (
                    datetime(now_local.year, now_local.month, now_local.day, 0, 0, tzinfo=tz)
                    - timedelta(minutes=30)
                ).astimezone(timezone.utc).isoformat(timespec="seconds")
                two_days_ago = (now_utc - timedelta(days=2)).isoformat(timespec="seconds")

                # 3 eligible authorized open loops (cap MUST be <= 2!) + 1 same-day non-due (MUST be filtered!)
                # + 1 resolved (MUST be filtered!) + 6 unauthorized cross-user/bot/persona/group/restricted!
                records = [
                    _make_open_loop_record(
                        "ol_future_codeword",
                        "下周一起去补给",
                        occurred_at=same_day_recent,
                        due_at=next_week_iso,
                        surface_phrase="补给",
                        true_meaning="去超市采购",
                        recurrence="weekly",
                    ),
                    _make_open_loop_record(
                        "ol_overnight_wish",
                        "明早想收到早安吻",
                        occurred_at=overnight_ts,
                        playful_seed=True,
                        recurrence="daily",
                    ),
                    _make_open_loop_record(
                        "ol_old_third",
                        "帮小晴整理音乐播放列表",
                        occurred_at=two_days_ago,
                    ),
                    _make_open_loop_record(
                        "ol_same_day_nodue",
                        "刚聊到一半的电影",
                        occurred_at=same_day_recent,
                    ),
                    _make_open_loop_record(
                        "ol_resolved",
                        "已经发过的歌单",
                        occurred_at=two_days_ago,
                        extra_meta={"resolved_at": two_days_ago, "open_loop_status": "resolved"},
                    ),
                    # Unauthorized loops that MUST NEVER leak:
                    _make_open_loop_record("ol_other_user", "他人约定", user_id="u2", occurred_at=two_days_ago, due_at=today_iso),
                    _make_open_loop_record("ol_other_bot", "他号约定", bot_id="bot2", occurred_at=two_days_ago, due_at=today_iso),
                    _make_open_loop_record("ol_self_bot", "未归属约定", bot_id="self", occurred_at=two_days_ago, due_at=today_iso),
                    _make_open_loop_record("ol_other_persona", "他人格约定", persona_id="persona_beta", occurred_at=two_days_ago, due_at=today_iso),
                    _make_open_loop_record("ol_group", "群里约定", scope="group", group_id="g1", visibility="group_public", occurred_at=two_days_ago, due_at=today_iso),
                    _make_open_loop_record("ol_restricted", "私密受限约定", sensitivity="restricted", occurred_at=two_days_ago, due_at=today_iso),
                ]
                for rec in records:
                    await store.insert_memory(rec)
                # Insert 10 newer plain episodic memories to verify open loops are NOT crowded out!
                for idx in range(10):
                    await store.insert_memory(
                        _make_plain_episodic(
                            f"ep_new_{idx}",
                            f"普通日常碎片 #{idx}",
                            occurred_at=(now_utc - timedelta(seconds=10 - idx)).isoformat(timespec="seconds"),
                        )
                    )

                scope = _build_scope()
                linkage, registry = self._make_linkage(store, scope)

                res = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                loops = res["open_loops"]
                self.assertEqual(2, len(loops))
                loop_ids = [item["memory_id"] for item in loops]
                # Future due_at codeword promise ranks #1!
                self.assertEqual("ol_future_codeword", loop_ids[0])
                self.assertEqual("补给", loops[0]["surface_phrase"])
                self.assertEqual("去超市采购", loops[0]["true_meaning"])
                self.assertEqual(next_week_iso, loops[0]["due_at"])
                self.assertEqual("weekly", loops[0]["recurrence"])
                self.assertNotIn("ol_same_day_nodue", loop_ids)
                self.assertNotIn("ol_resolved", loop_ids)
                for bad_id in ("ol_other_user", "ol_other_bot", "ol_self_bot", "ol_other_persona", "ol_group", "ol_restricted"):
                    self.assertNotIn(bad_id, loop_ids)

                # Backward-compatible text items present, deduplicated, and fit old PC 8-field contract!
                item_ids = [it["id"] for it in res["items"]]
                self.assertEqual(len(item_ids), len(set(item_ids)))
                self.assertIn("ol_future_codeword", item_ids)
                cw_item = next(it for it in res["items"] if it["id"] == "ol_future_codeword")
                self.assertEqual(set(_PC_ITEM_FIELDS), set(cw_item.keys()))
                self.assertIn("暗号「补给」↔「去超市采购」", cw_item["content"])
                self.assertIn("可直说也可顺口玩梗", cw_item["content"])

                # Zero max_chars returns empty items AND empty open_loops (no leakage!)
                zero_res = await linkage._read({"query": "", "limit": 8, "max_chars": 0})
                self.assertEqual([], zero_res["items"])
                self.assertEqual([], zero_res["open_loops"])

                # ACL deny rule blocks ALL open_loops immediately
                with store._lock:
                    store._conn.execute(
                        "INSERT INTO memory_acl_rules(id,owner_scope,owner_id,reader_scope,reader_id,effect) "
                        "VALUES('deny-ol','private','u1','private','u1','deny')"
                    )
                    store._conn.commit()
                denied_res = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual([], denied_res["items"])
                self.assertEqual([], denied_res["open_loops"])

                # Revoked lease fails closed cleanly
                registry.scope = None
                revoked_res = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual([], revoked_res["items"])
                self.assertEqual([], revoked_res["open_loops"])
            finally:
                store.close()

    async def test_linkage_lifecycle_actions_soft_miss_veto_fulfill_and_acl_enforcement(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                two_days_ago = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
                await store.insert_memory(
                    _make_open_loop_record("ol_miss_target", "明早早安吻", occurred_at=two_days_ago, playful_seed=True)
                )
                await store.insert_memory(
                    _make_open_loop_record("ol_veto_target", "周末去补给", occurred_at=two_days_ago, surface_phrase="补给", true_meaning="去超市采购")
                )
                await store.insert_memory(
                    _make_open_loop_record("ol_fulfill_target", "发新练的吉他音频", occurred_at=two_days_ago)
                )
                await store.insert_memory(
                    _make_plain_episodic("plain_1", "普通聊天气记录", occurred_at=two_days_ago)
                )

                scope = _build_scope()
                linkage, _registry = self._make_linkage(store, scope)
                ctx_doc = {
                    "scope": {
                        "kind": "private",
                        "platform": "chat",
                        "native_scope_id": "u1",
                        "bot_id": "bot1",
                        "session_id": "chat:FriendMessage:u1",
                    },
                    "user": {"id": "u1"},
                }

                # 1) Cross-bot / cross-persona / cross-user / group / plain-memory attacks MUST fail closed!
                for bad_req in (
                    {"kind": "open_loop_lifecycle", "memory_id": "ol_miss_target", "action": "cancelled", "context": ctx_doc, "owner_bot_id": "bot2", "persona_id": "persona_alpha"},
                    {"kind": "open_loop_lifecycle", "memory_id": "ol_miss_target", "action": "cancelled", "context": ctx_doc, "owner_bot_id": "bot1", "persona_id": "persona_beta"},
                    {"kind": "open_loop_lifecycle", "memory_id": "ol_miss_target", "action": "cancelled", "context": ctx_doc, "owner_bot_id": "self", "persona_id": "persona_alpha"},
                    {"kind": "open_loop_lifecycle", "memory_id": "ol_miss_target", "action": "cancelled", "scope": "group", "session_id": "chat:FriendMessage:u1", "owner_bot_id": "bot1", "persona_id": "persona_alpha"},
                    {"kind": "open_loop_lifecycle", "memory_id": "plain_1", "action": "cancelled", "context": ctx_doc, "owner_bot_id": "bot1", "persona_id": "persona_alpha"},
                ):
                    denied = await linkage.update_open_loop_lifecycle(bad_req)
                    self.assertFalse(denied["ok"], bad_req)

                # 2) Soft miss #1 increments to 1 (stays active), soft miss #2 retires softly!
                m1 = await linkage.update_open_loop_lifecycle(
                    {
                        "memory_id": "ol_miss_target",
                        "action": "soft_miss",
                        "reason": "quiet_hours",
                        "context": ctx_doc,
                        "owner_bot_id": "bot1",
                        "persona_id": "persona_alpha",
                    }
                )
                self.assertTrue(m1["ok"], m1)
                self.assertEqual(1, m1["soft_miss_count"])
                self.assertFalse(m1["retired"])

                # Still surfaced after 1 soft miss (with soft_miss_count == 1)
                mid_read = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                by_id = {lp["memory_id"]: lp for lp in mid_read["open_loops"]}
                if "ol_miss_target" in by_id:
                    self.assertEqual(1, by_id["ol_miss_target"]["soft_miss_count"])

                # Miss #2 via _write(kind="open_loop_lifecycle") -> returns memory_id & softly retires!
                written_id = await linkage._write(
                    {
                        "kind": "open_loop_lifecycle",
                        "memory_id": "ol_miss_target",
                        "action": "soft_miss",
                        "reason": "unengaged",
                        "context": ctx_doc,
                        "owner_bot_id": "bot1",
                        "persona_id": "persona_alpha",
                    }
                )
                self.assertEqual("ol_miss_target", written_id)
                retired_rec = await store.get_memory("ol_miss_target")
                self.assertEqual("stable_memory", retired_rec.lifecycle)
                self.assertTrue(is_open_loop_resolved(retired_rec))
                self.assertEqual(2, retired_rec.metadata["soft_miss_count"])
                self.assertEqual("retired", retired_rec.metadata["open_loop_status"])

                # Duplicate soft miss on already retired loop rejected cleanly
                m3 = await linkage.update_open_loop_lifecycle(
                    {
                        "memory_id": "ol_miss_target",
                        "action": "soft_miss",
                        "context": ctx_doc,
                        "owner_bot_id": "bot1",
                        "persona_id": "persona_alpha",
                    }
                )
                self.assertFalse(m3["ok"])
                self.assertEqual("already_closed", m3["code"])

                # 3) User veto / WebUI forget via lease-authorized request -> cancelled!
                veto_res = await linkage.update_open_loop_lifecycle(
                    {
                        "memory_id": "ol_veto_target",
                        "action": "forgotten",
                        "reason": "user_veto",
                        "_memory_read_lease": object(),
                    }
                )
                self.assertTrue(veto_res["ok"], veto_res)
                self.assertEqual("cancelled", veto_res["status"])
                self.assertTrue(is_open_loop_resolved(await store.get_memory("ol_veto_target")))

                # 4) Fulfilled via MemoryCompanionBridge.update_open_loop_lifecycle!
                bridge_service = SimpleNamespace(
                    store=store,
                    update_open_loop_lifecycle=store.update_open_loop_lifecycle,
                )
                bridge = MemoryCompanionBridge(bridge_service)
                fulfill_res = await bridge.update_open_loop_lifecycle(
                    memory_id="ol_fulfill_target",
                    action="fulfilled",
                    session_id="chat:FriendMessage:u1",
                    owner_bot_id="bot1",
                    persona_id="persona_alpha",
                    user_id="u1",
                )
                self.assertTrue(fulfill_res["ok"], fulfill_res)
                self.assertEqual("resolved", fulfill_res["status"])

                # All 3 closed -> zero active open loops remain!
                final_read = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual([], final_read["open_loops"])
            finally:
                store.close()

    async def test_adversarial_open_loop_attribution_conflict_and_bot_subject_user_acl(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                await self._run_adversarial_open_loop_acl_checks(store)
            finally:
                store.close()

    async def _run_adversarial_open_loop_acl_checks(self, store: MemoryStore) -> None:
            now = datetime.now(timezone.utc)
            now_iso = now.isoformat()
            due_iso = (now + timedelta(days=2)).isoformat()
            sid = "qq:FriendMessage:adv_uA"

            # 1. Attribution-conflict open loop: column owner_bot_id='botA' vs metadata botB.
            conflict_rec = _make_open_loop_record(
                "ol_conflict_bot",
                "周末散步",
                user_id="uA",
                bot_id="botA",
                persona_id="p_main",
                platform="qq",
                session_id=sid,
                occurred_at=now_iso,
                due_at=due_iso,
                extra_meta={"owner_bot_id": "botB", "bot_id": "botB"},
            )
            # Clean control open loop in the exact same session/bot/persona.
            clean_rec = _make_open_loop_record(
                "ol_clean_botA",
                "周日喝热可可",
                user_id="uA",
                bot_id="botA",
                persona_id="p_main",
                platform="qq",
                session_id=sid,
                occurred_at=now_iso,
                due_at=due_iso,
                extra_meta={"bot_id": "botA"},
            )
            await store.insert_memory(conflict_rec)
            await store.insert_memory(clean_rec)
            from astrbot_plugin_memory_companion.core.scope_envelope import ScopeEnvelope
            stored_conflict = await store.get_memory("ol_conflict_bot")
            self.assertTrue(ScopeEnvelope.from_record(stored_conflict).has_attribution_conflict)

            # Read path MUST hide attribution-conflicting record while keeping clean record.
            listed = await store.list_active_open_loops(
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                limit=8,
            )
            self.assertEqual(["ol_clean_botA"], [item["memory_id"] for item in listed])

            # Write lifecycle path MUST reject attribution-conflicting record.
            conflict_cancel = await store.update_open_loop_lifecycle(
                memory_id="ol_conflict_bot",
                action="cancelled",
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                user_id="uA",
            )
            self.assertFalse(conflict_cancel["ok"])
            self.assertEqual("unauthorized_scope", conflict_cancel["code"])
            still_open = await store.get_memory("ol_conflict_bot")
            self.assertFalse(is_open_loop_resolved(still_open))

            # Summary auto-resolve path MUST also skip attribution-conflicting record.
            resolved_ids = await store.resolve_open_loops(
                [{"memory_id": "ol_conflict_bot", "refs": ["ev_1"], "status": "resolved"}],
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
            )
            self.assertEqual([], resolved_ids)

            # 2. Bot-subject private conversation_summary open loop owned via metadata user_id / participant_user_ids.
            bot_subj_rec = MemoryRecord(
                id="ol_bot_subj_uA",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="botA", name="小晴"),
                object=EntityRef(kind="session", id=sid, name="私聊"),
                content="答应对方向对方汇报明晚演唱会情况。",
                scope="private",
                platform="qq",
                session_id=sid,
                owner_bot_id="botA",
                visibility="private_pair",
                sensitivity="internal",
                lifecycle="stable_memory",
                review_status="auto",
                validity_status="active",
                occurred_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
                metadata={
                    "persona_id": "p_main",
                    "owner_bot_id": "botA",
                    "user_id": "uA",
                    "open_loops_structured": True,
                    "open_loops": [{"topic": "明晚演唱会汇报", "kind": "promise", "owner": "bot", "due_at": due_iso, "refs": ["e1"]}],
                    "open_loop_weight": 0.9,
                },
            )
            bot_subj_participants_rec = MemoryRecord(
                id="ol_bot_subj_part_uA",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="botA", name="小晴"),
                object=EntityRef(kind="session", id=sid, name="私聊"),
                content="约定周末一起看新番。",
                scope="private",
                platform="qq",
                session_id=sid,
                owner_bot_id="botA",
                visibility="private_pair",
                sensitivity="internal",
                lifecycle="stable_memory",
                review_status="auto",
                validity_status="active",
                occurred_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
                metadata={
                    "persona_id": "p_main",
                    "owner_bot_id": "botA",
                    "participant_user_ids": ["uA"],
                    "open_loops_structured": True,
                    "open_loops": [{"topic": "周末看新番", "kind": "promise", "owner": "both", "due_at": due_iso, "refs": ["e1"]}],
                    "open_loop_weight": 0.85,
                },
            )
            await store.insert_memory(bot_subj_rec)
            await store.insert_memory(bot_subj_participants_rec)

            # Cross-user uB MUST be rejected on both metadata user_id and single participant_user_ids!
            for target_id in ("ol_bot_subj_uA", "ol_bot_subj_part_uA"):
                cross_res = await store.update_open_loop_lifecycle(
                    memory_id=target_id,
                    action="cancelled",
                    session_id=sid,
                    owner_bot_id="botA",
                    persona_id="p_main",
                    user_id="uB",
                )
                self.assertFalse(cross_res["ok"], (target_id, cross_res))
                self.assertEqual("unauthorized_scope", cross_res["code"])
                stored = await store.get_memory(target_id)
                self.assertFalse(is_open_loop_resolved(stored))

            # Omitting user_id MUST fail closed immediately with unauthorized_scope (zero empty-user_id ACL bypass).
            denied_omitted = await store.update_open_loop_lifecycle(
                memory_id="ol_bot_subj_uA",
                action="cancelled",
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                user_id="",
            )
            self.assertFalse(denied_omitted["ok"])
            self.assertEqual("unauthorized_scope", denied_omitted["code"])
            # Explicit private ACL deny rule for owner uA MUST block authorized owner uA.
            with store._lock:
                store._conn.execute(
                    "INSERT INTO memory_acl_rules(id,owner_scope,owner_id,reader_scope,reader_id,effect) "
                    "VALUES('deny-adv-uA','private','uA','private','uA','deny')"
                )
                store._conn.commit()
            denied_same = await store.update_open_loop_lifecycle(
                memory_id="ol_bot_subj_uA",
                action="cancelled",
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                user_id="uA",
            )
            self.assertFalse(denied_same["ok"])
            self.assertEqual("acl_denied", denied_same["code"])

            # Removing the deny rule restores authorized owner uA lifecycle cancellation.
            with store._lock:
                with store._transaction_sync():
                    store._conn.execute("DELETE FROM memory_acl_rules WHERE owner_id='uA'")
            allowed_same = await store.update_open_loop_lifecycle(
                memory_id="ol_bot_subj_uA",
                action="cancelled",
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                user_id="uA",
            )
            self.assertTrue(allowed_same["ok"], allowed_same)
            self.assertEqual("cancelled", allowed_same["status"])

            # 3. Multi-participant bot-subject open loop MUST fail closed for outsiders AND enforce ACL across all participants.
            multi_part_rec = MemoryRecord(
                id="ol_bot_subj_multi_uAB",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="botA", name="小晴"),
                object=EntityRef(kind="session", id=sid, name="私聊"),
                content="约定周末一起整理清单。",
                scope="private",
                platform="qq",
                session_id=sid,
                owner_bot_id="botA",
                visibility="private_pair",
                sensitivity="internal",
                lifecycle="stable_memory",
                review_status="auto",
                validity_status="active",
                occurred_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
                metadata={
                    "persona_id": "p_main",
                    "owner_bot_id": "botA",
                    "participant_user_ids": ["uA", "uB"],
                    "open_loops_structured": True,
                    "open_loops": [{"topic": "周末整理清单", "kind": "todo", "owner": "both", "due_at": due_iso, "refs": ["e1"]}],
                    "open_loop_weight": 0.85,
                },
            )
            await store.insert_memory(multi_part_rec)
            outsider_res = await store.update_open_loop_lifecycle(
                memory_id="ol_bot_subj_multi_uAB",
                action="cancelled",
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                user_id="uC",
            )
            self.assertFalse(outsider_res["ok"], outsider_res)
            self.assertEqual("unauthorized_scope", outsider_res["code"])
            # Private deny rule for participant uB MUST block even when uA or empty user_id calls!
            with store._lock:
                store._conn.execute(
                    "INSERT INTO memory_acl_rules(id,owner_scope,owner_id,reader_scope,reader_id,effect) "
                    "VALUES('deny-adv-uB','private','uB','private','uB','deny')"
                )
                store._conn.commit()
            denied_by_other_part = await store.update_open_loop_lifecycle(
                memory_id="ol_bot_subj_multi_uAB",
                action="cancelled",
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                user_id="uA",
            )
            self.assertFalse(denied_by_other_part["ok"], denied_by_other_part)
            self.assertEqual("acl_denied", denied_by_other_part["code"])
            with store._lock:
                with store._transaction_sync():
                    store._conn.execute("DELETE FROM memory_acl_rules WHERE owner_id='uB'")
            allowed_part = await store.update_open_loop_lifecycle(
                memory_id="ol_bot_subj_multi_uAB",
                action="cancelled",
                session_id=sid,
                owner_bot_id="botA",
                persona_id="p_main",
                user_id="uA",
            )
            self.assertTrue(allowed_part["ok"], allowed_part)
            self.assertEqual("cancelled", allowed_part["status"])

            # 4. Non-lease linkage lifecycle write with missing user_id MUST fail closed!
            linkage_empty_uid, _ = self._make_linkage(
                store,
                _build_scope(user_id="uA", bot_id="botA", persona_id="p_main", platform="qq"),
            )
            legacy_no_meta_user_rec = MemoryRecord(
                id="ol_legacy_no_meta_user",
                memory_type="conversation_summary",
                subject=EntityRef(kind="bot", id="botA", name="小晴"),
                object=EntityRef(kind="session", id=sid, name="私聊"),
                content="下周复查资料。",
                scope="private",
                platform="qq",
                session_id=sid,
                owner_bot_id="botA",
                visibility="private_pair",
                sensitivity="internal",
                lifecycle="stable_memory",
                review_status="auto",
                validity_status="active",
                occurred_at=now_iso,
                created_at=now_iso,
                updated_at=now_iso,
                metadata={
                    "persona_id": "p_main",
                    "owner_bot_id": "botA",
                    "open_loops_structured": True,
                    "open_loops": [{"topic": "下周复查资料", "kind": "todo", "owner": "both", "due_at": due_iso, "refs": ["e1"]}],
                    "open_loop_weight": 0.85,
                },
            )
            await store.insert_memory(legacy_no_meta_user_rec)
            non_lease_empty_user = await linkage_empty_uid.update_open_loop_lifecycle(
                {
                    "memory_id": "ol_legacy_no_meta_user",
                    "action": "cancelled",
                    "session_id": sid,
                    "owner_bot_id": "botA",
                    "persona_id": "p_main",
                }
            )
            self.assertFalse(non_lease_empty_user["ok"])
            self.assertEqual("unauthorized_scope", non_lease_empty_user["code"])
            # Mismatched caller user_id against private :FriendMessage:adv_uA target MUST fail closed!
            non_lease_wrong_session_target = await linkage_empty_uid.update_open_loop_lifecycle(
                {
                    "memory_id": "ol_legacy_no_meta_user",
                    "action": "cancelled",
                    "session_id": sid,
                    "owner_bot_id": "botA",
                    "persona_id": "p_main",
                    "user_id": "uB",
                }
            )
            self.assertFalse(non_lease_wrong_session_target["ok"])
            self.assertEqual("unauthorized_scope", non_lease_wrong_session_target["code"])

            # 5. Lease lifecycle path MUST cleanly close legacy persona_id="" wechat_native open loops surfaced by linkage!
            legacy_persona_sid = "wechat_native:FriendMessage:uA"
            legacy_tl_id = await store.add_timeline_event(
                event_type="user_message",
                session_id=legacy_persona_sid,
                scope="private",
                subject_id="uA",
                object_id="uA",
                content="周末一起整理旧相册吧",
                metadata={
                    "platform": "wechat_native",
                    "bot_id": "botA",
                    "owner_bot_id": "botA",
                    "persona_id": "p_main",
                    "user_id": "uA",
                },
            )
            legacy_persona_rec = _make_open_loop_record(
                "ol_legacy_empty_persona",
                "一起整理旧相册",
                user_id="uA",
                bot_id="botA",
                persona_id="",
                platform="wechat_native",
                session_id=legacy_persona_sid,
                occurred_at=now_iso,
                due_at=due_iso,
                extra_meta={"source_event_ids": [legacy_tl_id]},
            )
            legacy_persona_rec.source_plugin = "memory_companion"
            await store.insert_memory(legacy_persona_rec)
            lease_linkage, _ = self._make_linkage(
                store,
                _build_scope(user_id="uA", bot_id="botA", persona_id="p_main", platform="wechat_native"),
            )
            lease_close = await lease_linkage.update_open_loop_lifecycle(
                {
                    "memory_id": "ol_legacy_empty_persona",
                    "action": "cancelled",
                    "reason": "user_veto",
                    "_memory_read_lease": object(),
                }
            )
            self.assertTrue(lease_close["ok"], lease_close)
            self.assertEqual("cancelled", lease_close["status"])

    async def test_bridge_search_open_loops_redacts_secrets_and_blocks_attribution_conflict_and_preserves_glossary(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = MemoryCompanionService(
                context=None,
                config={
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                    "memory_capture": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp) / "bridge_redaction",
            )
            await service.initialize_database()
            try:
                now = datetime.now(timezone.utc)
                now_iso = now.isoformat()
                due_iso = (now + timedelta(days=2)).isoformat()
                sid = "qq:FriendMessage:u_red"
                secret_token = "sk-proj-1234567890abcdef1234567890abcdef"

                secret_rec = _make_open_loop_record(
                    "ol_secret_redaction",
                    f"记得检查密钥 {secret_token} 的配置",
                    user_id="u_red",
                    bot_id="bot1",
                    persona_id="p1",
                    platform="qq",
                    session_id=sid,
                    occurred_at=now_iso,
                    due_at=due_iso,
                )
                conflict_rec = _make_open_loop_record(
                    "ol_fallback_conflict",
                    "冲突机器人的私聊约定",
                    user_id="u_red",
                    bot_id="bot1",
                    persona_id="p1",
                    platform="qq",
                    session_id=sid,
                    occurred_at=now_iso,
                    due_at=due_iso,
                    extra_meta={"owner_bot_id": "bot2", "bot_id": "bot2"},
                )
                await service.store.insert_memory(secret_rec)
                await service.store.insert_memory(conflict_rec)

                # Simulate fallback self.search(...) returning BOTH secret_rec AND conflict_rec!
                from astrbot_plugin_memory_companion.core.models import SearchResult
                service.search = AsyncMock(
                    return_value=[
                        SearchResult(memory=conflict_rec, score=0.95),
                        SearchResult(memory=secret_rec, score=0.90),
                    ]
                )
                results = await service.bridge_search_open_loops(
                    session_id=sid,
                    owner_bot_id="bot1",
                    persona_id="p1",
                    limit=5,
                )
                self.assertEqual(["ol_secret_redaction"], [item["memory_id"] for item in results])
                self.assertNotIn(secret_token, results[0]["content"])
                self.assertNotIn(secret_token, json.dumps(results[0]["open_loops"], ensure_ascii=False))

                # Updating a core_memory block without extra_metadata MUST preserve relational_glossary!
                glossary_entries = [
                    {"surface_phrase": "去补给", "true_meaning": "去超市采购", "kind": "shared_code", "playful_seed": False}
                ]
                first_save = await service.save_core_memory_block(
                    {
                        "label": "双人默契",
                        "content": "暗号「去补给」↔「去超市采购」",
                        "kind": "preference",
                        "priority": 70,
                        "scope": "private",
                        "target_id": "u_red",
                        "bot_id": "bot1",
                        "persona_id": "p1",
                        "platform": "qq",
                        "session_id": sid,
                        "extra_metadata": {"relational_glossary": glossary_entries},
                    }
                )
                self.assertTrue(first_save["ok"], first_save)
                second_save = await service.save_core_memory_block(
                    {
                        "id": first_save["id"],
                        "label": "双人默契",
                        "content": "暗号「去补给」↔「去超市采购」；每周五晚上散步",
                        "kind": "preference",
                        "priority": 72,
                        "scope": "private",
                        "target_id": "u_red",
                        "bot_id": "bot1",
                        "persona_id": "p1",
                        "platform": "qq",
                        "session_id": sid,
                        "managed_by": "daily_consolidator",
                    }
                )
                self.assertTrue(second_save["ok"], second_save)
                reloaded = await service.store.get_memory(first_save["id"])
                self.assertEqual(glossary_entries, (reloaded.metadata or {}).get("relational_glossary"))

                # Pruning an entry from content MUST reconcile preserved relational_glossary metadata!
                pruned_save = await service.save_core_memory_block(
                    {
                        "id": first_save["id"],
                        "label": "双人默契",
                        "content": "每周五晚上散步",
                        "kind": "preference",
                        "priority": 72,
                        "scope": "private",
                        "target_id": "u_red",
                        "bot_id": "bot1",
                        "persona_id": "p1",
                        "platform": "qq",
                        "session_id": sid,
                        "managed_by": "daily_consolidator",
                    }
                )
                self.assertTrue(pruned_save["ok"], pruned_save)
                reloaded_pruned = await service.store.get_memory(first_save["id"])
                self.assertNotIn("relational_glossary", reloaded_pruned.metadata or {})
            finally:
                await service.aclose()
                service.close()

    async def test_valid_to_iso_local_eod_redaction_persona_filter_and_legacy_wechat_lease_close(self) -> None:
        from astrbot_plugin_memory_companion.core.companion_linkage import (
            CompanionMemoryLinkage,
            REGISTRY_ATTRIBUTE,
        )
        from astrbot_plugin_memory_companion.core.local_time import local_tz
        from astrbot_plugin_memory_companion.core.models import SearchResult
        from astrbot_plugin_memory_companion.core.prospective_loops import (
            compute_record_open_loop_valid_to,
            extract_structured_open_loop_payload,
            merge_relational_glossary_entries,
            normalize_open_loop_entry,
        )

        # 1) Non-ISO valid_to dropped in normalization and NEVER immediately expired
        norm_bad = normalize_open_loop_entry({"topic": "下周去补给", "valid_to": "下周", "refs": ["e1"]})
        self.assertNotIn("valid_to", norm_bad)

        tz = local_tz()
        today_local = datetime(2026, 12, 28, 9, 0, 0, tzinfo=tz)
        today_utc_morning = today_local.astimezone(timezone.utc)
        rec_malformed = MemoryRecord(
            id="ol_bad_vt",
            memory_type="open_loop",
            content="约定事项",
            created_at=(today_utc_morning - timedelta(days=1)).isoformat(),
            occurred_at=(today_utc_morning - timedelta(days=1)).isoformat(),
            metadata={"open_loop_valid_to": "下周"},
        )
        self.assertFalse(open_loop_expired(rec_malformed, now=today_utc_morning))

        # Date-only YYYY-MM-DD expires after local 23:59:59 (not 00:00 UTC)
        rec_day = MemoryRecord(
            id="ol_day_vt",
            memory_type="open_loop",
            content="今天截止事项",
            created_at=(today_utc_morning - timedelta(days=1)).isoformat(),
            occurred_at=(today_utc_morning - timedelta(days=1)).isoformat(),
            metadata={"open_loop_valid_to": "2026-12-28"},
        )
        self.assertFalse(open_loop_expired(rec_day, now=today_utc_morning))
        after_eod = datetime(2026, 12, 29, 0, 0, 1, tzinfo=tz).astimezone(timezone.utc)
        self.assertTrue(open_loop_expired(rec_day, now=after_eod))

        # 2) compute_record_open_loop_valid_to refuses partial/non-ISO promotion and compares parsed UTC
        self.assertEqual(
            "",
            compute_record_open_loop_valid_to(
                [
                    {"topic": "7天小念头", "valid_to": "2027-01-04", "playful_seed": True},
                    {"topic": "30天长期承诺", "valid_to": ""},
                ]
            ),
        )
        self.assertEqual(
            "2027-01-12",
            compute_record_open_loop_valid_to(
                [
                    {"topic": "A", "valid_to": "2027-01-10T23:00:00+00:00"},
                    {"topic": "B", "valid_to": "2027-01-12"},
                ]
            ),
        )

        # 3) merge_relational_glossary_entries compares seed_ends by parsed UTC datetime
        _merged, _content, block_vt = merge_relational_glossary_entries(
            [{"surface_phrase": "A", "true_meaning": "甲", "kind": "shared_code", "playful_seed": True, "valid_to": "2027-01-05T12:00:00+00:00", "refs": ["e1"]}],
            [{"surface_phrase": "B", "true_meaning": "乙", "kind": "shared_code", "playful_seed": True, "valid_to": "2027-01-08", "refs": ["e2"]}],
        )
        self.assertEqual("2027-01-08", block_vt)

        # 4) Redact BEFORE truncating in extract_structured_open_loop_payload
        secret = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"
        long_rec = MemoryRecord(
            id="ol_secret_edge",
            memory_type="open_loop",
            content=("前导文本" * 72) + " " + secret,
            metadata={"open_loops": [{"topic": "秘密待办"}]},
        )
        payload = extract_structured_open_loop_payload(long_rec)
        self.assertNotIn("sk-proj-abc", payload["content"])

        # 5) Legacy wechat_native empty owner_bot_id lease closure + memory_reason redaction + persona filter
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            service = MemoryCompanionService(
                context=SimpleNamespace(),
                config={"retrieval": {"embedding_enabled": False}, "private_companion_bridge": {"enabled": True}},
                plugin_root=root,
                data_dir=root,
                defer_database_initialization=False,
            )
            try:
                store = service.store
                two_days_ago = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
                ev_wx_id = await store.add_timeline_event(
                    event_type="user_message",
                    session_id="wechat_native:FriendMessage:uA",
                    scope="private",
                    subject_id="uA",
                    object_id="uA",
                    content="下周一起去补给",
                    occurred_at=two_days_ago,
                    metadata={
                        "owner_bot_id": "botA",
                        "bot_id": "botA",
                        "persona_id": "p_main",
                        "platform": "wechat_native",
                    },
                )
                legacy_wx = MemoryRecord(
                    id="ol_wx_empty_owner",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="user", id="uA", name="Alice", role="user"),
                    object=EntityRef(kind="bot", id="self", name="小晴", role="bot"),
                    scope="private",
                    session_id="wechat_native:FriendMessage:uA",
                    platform="wechat_native",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    source_plugin="memory_companion",
                    content="下周一起去补给",
                    owner_bot_id="",
                    occurred_at=two_days_ago,
                    created_at=two_days_ago,
                    metadata={
                        "user_id": "uA",
                        "persona_id": "",
                        "source_event_ids": [ev_wx_id],
                        "open_loop_weight": 0.9,
                        "open_loops": [{"topic": "下周一起去补给", "kind": "promise", "owner": "both"}],
                    },
                )
                await store.insert_memory(legacy_wx)
                scope = {
                    "schema": "companion.linked-memory-read.v1",
                    "persona_id": "p_main",
                    "reader_user_id": "uA",
                    "members": [
                        {
                            "session_id": "wechat_native:FriendMessage:uA",
                            "platform": "wechat_native",
                            "native_account_id": "uA",
                            "bot_id": "internal-botA",
                            "account_id": "botA",
                            "memory_identity": {
                                "owner_bot_id": "botA",
                                "platform_name": "wechat_native",
                            },
                            "since": None,
                        }
                    ],
                }

                class _Reg:
                    def register(self, *_a, **_kw):
                        return "r1"

                    def unregister(self, *_a):
                        pass

                    def authorize_memory_read(self, _req):
                        return scope

                reg = _Reg()
                plugin = SimpleNamespace(context=SimpleNamespace(**{REGISTRY_ATTRIBUTE: reg}), service=service)
                linkage = CompanionMemoryLinkage(plugin)
                self.assertTrue(linkage.register())
                direct_res = await linkage.update_open_loop_lifecycle(
                    {
                        "memory_id": "ol_wx_empty_owner",
                        "action": "fulfilled",
                        "session_id": "wechat_native:FriendMessage:uA",
                        "platform": "wechat_native",
                        "user_id": "uA",
                        "owner_bot_id": "botA",
                        "persona_id": "p_main",
                    }
                )
                self.assertFalse(direct_res["ok"])
                self.assertEqual("not_found", direct_res["code"])
                lease_res = await linkage.update_open_loop_lifecycle(
                    {"_memory_read_lease": "lease-ok", "memory_id": "ol_wx_empty_owner", "action": "fulfilled"}
                )
                self.assertTrue(lease_res["ok"], lease_res)

                # memory_reason redaction + bridge_search_open_loops persona filter
                secret_loop = MemoryRecord(
                    id="ol_reason_secret",
                    memory_type="open_loop",
                    subject=EntityRef(kind="user", id="uA", name="Alice", role="user"),
                    object=EntityRef(kind="bot", id="botA", name="小晴", role="bot"),
                    scope="private",
                    session_id="aiocqhttp:FriendMessage:uA",
                    platform="aiocqhttp",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    content="周五一起整理歌单",
                    owner_bot_id="botA",
                    occurred_at=two_days_ago,
                    created_at=two_days_ago,
                    metadata={
                        "persona_id": "persona_b",
                        "owner_bot_id": "botA",
                        "open_loop_weight": 0.9,
                        "memory_reason": f"密钥 {secret} 触发",
                        "open_loops": [{"topic": "周五一起整理歌单", "kind": "promise"}],
                    },
                )
                await store.insert_memory(secret_loop)
                listed = await store.list_active_open_loops(
                    session_id="aiocqhttp:FriendMessage:uA",
                    owner_bot_id="botA",
                    persona_id="persona_b",
                    limit=5,
                )
                self.assertEqual(1, len(listed))
                self.assertNotIn("sk-proj-abc", listed[0]["memory_reason"])

                service.search = AsyncMock(return_value=[SearchResult(memory=secret_loop, score=0.95)])
                cross_persona = await service.bridge_search_open_loops(
                    session_id="aiocqhttp:FriendMessage:uA",
                    owner_bot_id="botA",
                    persona_id="persona_a",
                    limit=5,
                )
                self.assertEqual([], cross_persona)
            finally:
                await service.aclose()
                service.close()


if __name__ == "__main__":
    unittest.main()
