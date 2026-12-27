"""Unit tests for private_companion linkage core_memory bridge fixes.

Verifies:
1. Panel/consolidator private core_memory rows with session_id="" are returned
   only for the exact authorized (user_id, bot_id, persona_id) while preserving
   strict cross-user, cross-bot, cross-persona, group/global, ACL, and episodic
   session_id isolation.
2. Disabled (core_enabled=False), expired (valid_to/expires_at < now), future
   (valid_from > now), archived/pending rows, and core_memory.enabled=False
   config are excluded.
3. Multiple active blocks (e.g. 5 blocks under limit=8, max_chars=2400) are
   ordered by core_priority DESC / updated_at DESC and bundled into 1 pinned
   <core_memory> item with [core_label] (and optional updated="YYYY-MM-DD"),
   enforcing core_memory_guard (content_filter_patterns, max_block_chars,
   max_chars, sensitive redaction) while leaving remaining limit-1 episodic
   slots intact and passing private_companion's exact JSON item-size parser.
4. Empty query="" and simulated semantic-recall TimeoutError both still return
   the <core_memory> bundle cleanly alongside recent episodic continuity.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.companion_linkage import (
    CompanionMemoryLinkage,
    REGISTRY_ATTRIBUTE,
)
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.linked_memory_scope import member_predicate
from astrbot_plugin_memory_companion.core.local_time import local_tz
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore


_PRIVATE_COMPANION_ITEM_FIELDS = (
    "id",
    "content",
    "occurred_at",
    "source",
    "source_session_id",
    "source_user_id",
    "source_bot_id",
    "source_original_bot_id",
)


def _simulate_private_companion_filter(
    raw_items: list[dict],
    *,
    limit: int = 8,
    max_chars: int = 2400,
) -> list[dict[str, str]]:
    """Mirror astrbot_host/external_memory.py & proactive/service.py item filtering."""
    items: list[dict[str, str]] = []
    remaining = max_chars
    for value in raw_items[:limit]:
        if not isinstance(value, dict) or not isinstance(value.get("content"), str):
            continue
        item = {
            key: value[key]
            for key in _PRIVATE_COMPANION_ITEM_FIELDS
            if isinstance(value.get(key), str)
        }
        if not item.get("content", "").strip():
            continue
        size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        if size > remaining:
            continue
        items.append(item)
        remaining -= size
    return items


class _FakeRegistry:
    def __init__(self, scope: dict | None) -> None:
        self.scope = scope
        self.registered: dict[str, dict] = {}
        self.register_calls = 0

    def register(self, provider_id: str, **kwargs) -> str:
        self.register_calls += 1
        self.registered[provider_id] = kwargs
        return "reg-core-bridge"

    def unregister(self, _registration_id: str) -> None:
        self.registered.clear()

    def authorize_memory_read(self, _request) -> dict:
        if self.scope is None:
            raise PermissionError("authorization_revoked")
        return self.scope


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


def _make_core_record(
    record_id: str,
    label: str,
    content: str,
    *,
    user_id: str = "u1",
    bot_id: str = "bot1",
    persona_id: str = "persona_alpha",
    session_id: str = "",
    scope: str = "private",
    group_id: str = "",
    visibility: str = "private_pair",
    priority: int = 80,
    enabled: bool = True,
    valid_from: str = "",
    valid_to: str = "",
    lifecycle: str = "stable_memory",
    review_status: str = "manual",
    validity_status: str = "active",
    updated_at: str = "",
    extra_meta: dict | None = None,
) -> MemoryRecord:
    now = updated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    if scope == "private":
        subject = EntityRef(kind="user", id=user_id, role="user")
    elif scope == "group":
        subject = EntityRef(kind="group", id=group_id or "g1", role="group")
    else:
        subject = EntityRef.bot_self(bot_id)
    meta = {
        "core_memory": True,
        "core_label": label,
        "core_kind": "fact",
        "core_scope": scope,
        "core_priority": priority,
        "core_enabled": enabled,
        "target_id": group_id if scope == "group" else (user_id if scope == "private" else ""),
        "persona_id": persona_id,
        "owner_bot_id": bot_id,
        "managed_by": "memory_panel",
    }
    if extra_meta:
        meta.update(extra_meta)
    return MemoryRecord(
        id=record_id,
        memory_type="core_memory",
        subject=subject,
        object=EntityRef.bot_self(bot_id),
        scope=scope,
        session_id=session_id,
        platform="chat",
        group_id=group_id,
        visibility=visibility,
        lifecycle=lifecycle,
        review_status=review_status,
        validity_status=validity_status,
        valid_from=valid_from,
        valid_to=valid_to,
        content=content,
        owner_bot_id=bot_id,
        durability="pinned",
        created_at=now,
        updated_at=now,
        occurred_at=now,
        metadata=meta,
        source_plugin="memory_companion_core",
    )


def _make_episodic(
    record_id: str,
    content: str,
    *,
    user_id: str = "u1",
    bot_id: str = "bot1",
    persona_id: str = "persona_alpha",
    session_id: str = "chat:FriendMessage:u1",
    occurred_at: str,
    memory_type: str = "manual_memory",
) -> MemoryRecord:
    return MemoryRecord(
        id=record_id,
        memory_type=memory_type,
        subject=EntityRef(kind="user", id=user_id, role="user"),
        object=EntityRef.bot_self(bot_id),
        scope="private",
        session_id=session_id,
        platform="chat",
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


class CompanionLinkageCoreMemoryTests(unittest.IsolatedAsyncioTestCase):
    def _make_linkage(
        self,
        store: MemoryStore,
        scope: dict,
        *,
        config_raw: dict | None = None,
        search_fn=None,
    ) -> tuple[CompanionMemoryLinkage, _FakeRegistry]:
        cfg = ConfigView(config_raw or {"private_companion_bridge": {"enabled": True}})
        service = SimpleNamespace(
            store=store,
            config=cfg,
            search_context_slots=search_fn,
            _user_memory_category=lambda _t: "private_conversation",
        )
        registry = _FakeRegistry(scope)
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: registry})
        plugin = SimpleNamespace(context=context, service=service)
        linkage = CompanionMemoryLinkage(plugin)
        self.assertTrue(linkage.register())
        return linkage, registry

    async def test_replacement_registry_receives_provider_once(self) -> None:
        config = ConfigView({"private_companion_bridge": {"enabled": True}})
        service = SimpleNamespace(config=config)
        old_registry = _FakeRegistry(None)
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: old_registry})
        plugin = SimpleNamespace(context=context, service=service)
        linkage = CompanionMemoryLinkage(plugin)
        self.addCleanup(linkage.unregister)

        self.assertTrue(linkage.register())
        new_registry = _FakeRegistry(None)
        setattr(context, REGISTRY_ATTRIBUTE, new_registry)

        self.assertTrue(linkage.register())
        self.assertEqual({}, old_registry.registered)
        self.assertEqual(1, new_registry.register_calls)
        self.assertIn(linkage.provider_id, new_registry.registered)
        self.assertTrue(linkage.register())
        self.assertEqual(1, new_registry.register_calls)

    async def test_background_coordinator_recovers_after_registry_replacement(self) -> None:
        config = ConfigView({"private_companion_bridge": {"enabled": True}})
        service = SimpleNamespace(config=config)
        old_registry = _FakeRegistry(None)
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: old_registry})
        plugin = SimpleNamespace(context=context, service=service)
        linkage = CompanionMemoryLinkage(plugin)
        delays: asyncio.Queue[float] = asyncio.Queue()
        release_check = asyncio.Event()

        async def controlled_sleep(delay: float) -> None:
            delays.put_nowait(delay)
            await release_check.wait()
            release_check.clear()

        with patch(
            "astrbot_plugin_memory_companion.core.companion_linkage.asyncio.sleep",
            controlled_sleep,
        ):
            linkage.start()
            self.assertEqual(30.0, await asyncio.wait_for(delays.get(), timeout=1.0))
            delattr(context, REGISTRY_ATTRIBUTE)
            release_check.set()
            self.assertEqual(10.0, await asyncio.wait_for(delays.get(), timeout=1.0))
            self.assertFalse(linkage.registered)
            new_registry = _FakeRegistry(None)
            setattr(context, REGISTRY_ATTRIBUTE, new_registry)
            release_check.set()
            self.assertEqual(30.0, await asyncio.wait_for(delays.get(), timeout=1.0))
            self.assertIn(linkage.provider_id, new_registry.registered)
            self.assertEqual(1, new_registry.register_calls)
            await linkage.close()

    async def test_sessionless_private_core_memory_returned_and_strictly_isolated(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = MemoryCompanionService(
                context=SimpleNamespace(get_all_stars=lambda: []),
                config={"memory_capture": {"enabled": False}},
                data_dir=Path(tmp),
                plugin_root=Path(tmp),
            )
            await service.initialize_database()
            try:
                store = service.store
                # Panel/consolidator path: save_core_memory_block leaves session_id="".
                saved = await service.save_core_memory_block(
                    {
                        "scope": "private",
                        "target_id": "u1",
                        "bot_id": "bot1",
                        "persona_id": "persona_alpha",
                        "platform": "chat",
                        "label": "schedule",
                        "content": "Weekday shift runs 09:00 to 18:00.",
                        "kind": "state",
                        "priority": 95,
                        "enabled": True,
                    }
                )
                self.assertTrue(saved["ok"], saved)
                saved_row = await store.get_memory(saved["id"])
                self.assertIsNotNone(saved_row)
                self.assertEqual("", saved_row.session_id)

                # Unauthorized records that MUST NEVER leak:
                unauthorized = [
                    # Other user (sessionless core_memory)
                    _make_core_record(
                        "core_other_user",
                        "other_user_slot",
                        "Other user's private core block",
                        user_id="u2",
                    ),
                    # Other bot (sessionless core_memory)
                    _make_core_record(
                        "core_other_bot",
                        "other_bot_slot",
                        "Other bot's private core block",
                        bot_id="bot2",
                    ),
                    # Placeholder self bot
                    _make_core_record(
                        "core_self_bot",
                        "self_bot_slot",
                        "Unattributed self bot core block",
                        bot_id="self",
                    ),
                    # Other persona
                    _make_core_record(
                        "core_other_persona",
                        "other_persona_slot",
                        "Other persona's private core block",
                        persona_id="persona_beta",
                    ),
                    # Missing persona (fail closed)
                    _make_core_record(
                        "core_no_persona",
                        "no_persona_slot",
                        "Missing persona core block",
                        persona_id="",
                    ),
                    # Group core_memory
                    _make_core_record(
                        "core_group",
                        "group_slot",
                        "Group shared core block",
                        scope="group",
                        group_id="g1",
                        visibility="group_public",
                    ),
                    # Global core_memory
                    _make_core_record(
                        "core_global",
                        "global_slot",
                        "Global core block",
                        scope="global",
                        visibility="bot_self",
                    ),
                    # Wrong explicit window session_id
                    _make_core_record(
                        "core_wrong_session",
                        "wrong_session_slot",
                        "Core block bound to a different session",
                        session_id="other:FriendMessage:u1",
                    ),
                    # Sessionless episodic/regular memory MUST remain rejected!
                    _make_episodic(
                        "ep_sessionless",
                        "Regular episodic fact with empty session_id must stay blocked",
                        session_id="",
                        occurred_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    ),
                ]
                for rec in unauthorized:
                    await store.insert_memory(rec)

                scope = _build_scope(user_id="u1", bot_id="bot1", persona_id="persona_alpha")
                linkage, _registry = self._make_linkage(store, scope)

                result = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual(1, len(result["items"]))
                item = result["items"][0]
                self.assertEqual(saved["id"], item["id"])
                self.assertEqual("u1", item["source_user_id"])
                self.assertEqual("bot1", item["source_bot_id"])
                self.assertEqual("bot1", item["source_original_bot_id"])
                self.assertIn("<core_memory>", item["content"])
                self.assertIn("[schedule] Weekday shift runs 09:00 to 18:00.", item["content"])
                self.assertIn("</core_memory>", item["content"])

                for forbidden in (
                    "Other user",
                    "Other bot",
                    "Unattributed self",
                    "Other persona",
                    "Missing persona",
                    "Group shared",
                    "Global core",
                    "different session",
                    "Regular episodic fact with empty session_id",
                ):
                    self.assertNotIn(forbidden, item["content"])

                # Direct store call also proves sessionless episodic stays rejected and ACL deny still blocks core_memory.
                direct = await store.read_authorized_linked_memories(scope, limit=20)
                self.assertEqual({saved["id"]}, {r.id for r in direct["records"]})
                self.assertEqual(
                    {"user_id": "u1", "owner_bot_id": "bot1", "original_owner_bot_id": "bot1"},
                    direct["provenance"][saved["id"]],
                )

                with store._lock:
                    store._conn.execute(
                        "INSERT INTO memory_acl_rules(id,owner_scope,owner_id,reader_scope,reader_id,effect) "
                        "VALUES('deny-core','private','u1','private','u1','deny')"
                    )
                    store._conn.commit()
                denied = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual([], denied["items"])
            finally:
                await service.aclose()

    async def test_disabled_expired_future_and_config_off_core_blocks_excluded(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                past = (now - timedelta(days=2)).isoformat(timespec="seconds")
                future = (now + timedelta(days=2)).isoformat(timespec="seconds")
                active_valid_from = (now - timedelta(hours=2)).isoformat(timespec="seconds")
                active_valid_to = (now + timedelta(days=5)).isoformat(timespec="seconds")

                rows = [
                    _make_core_record(
                        "core_active",
                        "active_slot",
                        "Currently active core preference.",
                        priority=90,
                        valid_from=active_valid_from,
                        valid_to=active_valid_to,
                    ),
                    _make_core_record(
                        "core_disabled",
                        "disabled_slot",
                        "Disabled block must not appear.",
                        priority=99,
                        enabled=False,
                    ),
                    _make_core_record(
                        "core_expired",
                        "expired_slot",
                        "Expired valid_to block must not appear.",
                        priority=98,
                        valid_to=past,
                    ),
                    _make_core_record(
                        "core_expired_meta",
                        "expired_meta_slot",
                        "Expired metadata.expires_at block must not appear.",
                        priority=97,
                        extra_meta={"expires_at": past},
                    ),
                    _make_core_record(
                        "core_future",
                        "future_slot",
                        "Future valid_from block must not appear.",
                        priority=96,
                        valid_from=future,
                    ),
                    _make_core_record(
                        "core_archived",
                        "archived_slot",
                        "Archived block must not appear.",
                        priority=95,
                        lifecycle="archived",
                    ),
                    _make_core_record(
                        "core_pending",
                        "pending_slot",
                        "Pending block must not appear.",
                        priority=94,
                        review_status="pending",
                    ),
                ]
                for row in rows:
                    await store.insert_memory(row)

                scope = _build_scope()
                linkage, _registry = self._make_linkage(store, scope)

                result = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual(1, len(result["items"]))
                content = result["items"][0]["content"]
                self.assertIn("[active_slot] Currently active core preference.", content)
                for hidden in (
                    "disabled_slot",
                    "expired_slot",
                    "expired_meta_slot",
                    "future_slot",
                    "archived_slot",
                    "pending_slot",
                ):
                    self.assertNotIn(hidden, content)

                # When core_memory.enabled=False in config, zero core blocks leak.
                linkage_off, _ = self._make_linkage(
                    store,
                    scope,
                    config_raw={
                        "private_companion_bridge": {"enabled": True},
                        "core_memory": {"enabled": False},
                    },
                )
                disabled_res = await linkage_off._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual([], disabled_res["items"])
            finally:
                store.close()

    async def test_five_active_blocks_bundled_with_guards_and_seven_episodic_slots_intact(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                ts_newest = now.isoformat(timespec="seconds")
                ts_older = (now - timedelta(hours=3)).isoformat(timespec="seconds")
                expected_dates = [
                    (now if idx < 3 else now - timedelta(hours=3))
                    .astimezone(local_tz())
                    .date()
                    .isoformat()
                    for idx in range(5)
                ]

                # 5 sessionless active blocks (newest timestamps, higher than episodic rows!)
                # to verify they neither exceed 1 slot nor crowd out recent episodic SQL LIMIT.
                core_specs = [
                    ("core_1", "routine", 95, "Current shift is afternoon; sleeps after midnight; SECRET_TOKEN_DROP_ME."),
                    ("core_2", "agreement", 90, "Prefers concise replies without repetitive reminders."),
                    ("core_3", "recent_focus", 85, "Working on a weekend audio project with friends and testing a new microphone setup that is quite verbose so we can exercise max_block_chars clamping cleanly."),
                    ("core_4", "plans", 80, "Planning a short hiking trip next Saturday morning."),
                    ("core_5", "habits", 75, "Avoids overly sweet drinks; prefers black tea or plain water."),
                ]
                for idx, (cid, label, prio, text) in enumerate(core_specs):
                    await store.insert_memory(
                        _make_core_record(
                            cid,
                            label,
                            text,
                            priority=prio,
                            session_id="",
                            updated_at=ts_newest if idx < 3 else ts_older,
                        )
                    )

                # 8 episodic memories (older than core blocks).
                episodic_rows = []
                for idx in range(8):
                    occ = (now - timedelta(days=1, hours=8 - idx)).isoformat(timespec="seconds")
                    ep = _make_episodic(
                        f"ep_{idx}",
                        f"Weekend note #{idx}.",
                        occurred_at=occ,
                    )
                    episodic_rows.append(ep)
                    await store.insert_memory(ep)

                async def fake_search(_query, _ctx, _top_k=8):
                    return [SearchResult(memory=episodic_rows[0], score=0.95, reason="topic")], [], {}

                scope = _build_scope()
                linkage, _ = self._make_linkage(
                    store,
                    scope,
                    config_raw={
                        "private_companion_bridge": {"enabled": True},
                        "core_memory": {
                            "enabled": True,
                            "max_blocks": 12,
                            "max_chars": 1200,
                            "max_block_chars": 90,
                            "include_updated_date": True,
                            "content_filter_patterns": "SECRET_TOKEN_DROP_ME",
                        },
                    },
                    search_fn=fake_search,
                )

                result = await linkage._read({"query": "weekend plans", "limit": 8, "max_chars": 2400})
                items = result["items"]
                # 1 pinned <core_memory> bundle + 7 episodic slots = 8 total!
                self.assertEqual(8, len(items))
                bundle = items[0]
                self.assertEqual("core_memory_bundle", bundle["id"])
                self.assertEqual("memory_companion", bundle["source"])
                self.assertEqual("u1", bundle["source_user_id"])
                self.assertEqual("bot1", bundle["source_bot_id"])
                self.assertEqual("bot1", bundle["source_original_bot_id"])
                self.assertTrue(bundle["content"].startswith("<core_memory>\n"))
                self.assertTrue(bundle["content"].endswith("\n</core_memory>"))

                # Priority order preserved & all 5 blocks present with [label] and updated="YYYY-MM-DD".
                body_lines = bundle["content"].splitlines()[1:-1]
                self.assertEqual(5, len(body_lines))
                expected_labels = ["[routine]", "[agreement]", "[recent_focus]", "[plans]", "[habits]"]
                for line, expected_label, expected_date in zip(body_lines, expected_labels, expected_dates):
                    self.assertTrue(line.startswith(expected_label), line)
                    self.assertIn(f'updated="{expected_date}"', line)

                # content_filter_patterns stripped the forbidden clause while keeping the safe clauses.
                self.assertNotIn("SECRET_TOKEN_DROP_ME", bundle["content"])
                self.assertIn("Current shift is afternoon", body_lines[0])
                self.assertIn("sleeps after midnight", body_lines[0])

                # max_block_chars=90 enforced on the long block (#3).
                focus_text = body_lines[2].split(") ", 1)[1]
                self.assertLessEqual(len(focus_text), 90)

                # Remaining 7 episodic items contain topic hit + recent continuity, zero duplicate core rows.
                episodic_ids = [it["id"] for it in items[1:]]
                self.assertEqual(7, len(episodic_ids))
                self.assertIn("ep_0", episodic_ids)
                self.assertIn("ep_7", episodic_ids)
                for cid, *_ in core_specs:
                    self.assertNotIn(cid, episodic_ids)

                # Exact compatibility check against private_companion's external_memory JSON budget filter!
                accepted = _simulate_private_companion_filter(items, limit=8, max_chars=2400)
                self.assertEqual(len(items), len(accepted))
                self.assertEqual(bundle["content"], accepted[0]["content"])

                # With include_updated_date=False (default), no updated="..." attribute is emitted.
                linkage_no_date, _ = self._make_linkage(
                    store,
                    scope,
                    config_raw={
                        "private_companion_bridge": {"enabled": True},
                        "core_memory": {
                            "enabled": True,
                            "include_updated_date": False,
                            "content_filter_patterns": "SECRET_TOKEN_DROP_ME",
                        },
                    },
                )
                no_date_res = await linkage_no_date._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertNotIn('updated="', no_date_res["items"][0]["content"])
                self.assertIn("[routine] ", no_date_res["items"][0]["content"])
            finally:
                store.close()

    async def test_empty_query_and_semantic_timeout_both_return_core_memory_bundle(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                await store.insert_memory(
                    _make_core_record(
                        "core_a",
                        "routine",
                        "Prefers morning check-ins on weekends.",
                        priority=95,
                        session_id="",
                    )
                )
                await store.insert_memory(
                    _make_core_record(
                        "core_b",
                        "habits",
                        "Drinks oolong tea after dinner.",
                        priority=85,
                        session_id="",
                    )
                )
                for idx in range(4):
                    occ = (now - timedelta(hours=4 - idx)).isoformat(timespec="seconds")
                    await store.insert_memory(
                        _make_episodic(f"ep_{idx}", f"Recent chat #{idx}", occurred_at=occ)
                    )

                search_calls: list[str] = []

                async def slow_search(query_text, _ctx, _top_k=8):
                    search_calls.append(query_text)
                    await asyncio.sleep(5.0)
                    return [], [], {}

                scope = _build_scope()
                linkage, _ = self._make_linkage(store, scope, search_fn=slow_search)

                # 1) Empty query: skips search_context_slots completely yet returns <core_memory> bundle + recent episodic.
                empty_res = await linkage._read({"query": "", "limit": 4, "max_chars": 2400})
                self.assertEqual([], search_calls)
                self.assertEqual(4, len(empty_res["items"]))
                self.assertEqual("core_memory_bundle", empty_res["items"][0]["id"])
                self.assertIn("[routine] Prefers morning check-ins on weekends.", empty_res["items"][0]["content"])
                self.assertIn("[habits] Drinks oolong tea after dinner.", empty_res["items"][0]["content"])
                self.assertEqual(["ep_3", "ep_2", "ep_1"], [it["id"] for it in empty_res["items"][1:]])

                # 2) Simulated TimeoutError via asyncio.wait_for timeout still returns <core_memory> bundle cleanly!
                with patch(
                    "astrbot_plugin_memory_companion.core.companion_linkage._QUERY_SEARCH_TIMEOUT_SECONDS",
                    0.12,
                ):
                    timeout_res = await linkage._read(
                        {"query": "what tea do they like", "limit": 4, "max_chars": 2400}
                    )
                self.assertEqual(["what tea do they like"], search_calls)
                self.assertEqual(4, len(timeout_res["items"]))
                self.assertEqual("core_memory_bundle", timeout_res["items"][0]["id"])
                self.assertIn("[routine]", timeout_res["items"][0]["content"])
                self.assertIn("[habits]", timeout_res["items"][0]["content"])
                self.assertEqual(["ep_3", "ep_2", "ep_1"], [it["id"] for it in timeout_res["items"][1:]])

                # 3) Direct TimeoutError raised by search_context_slots also returns <core_memory> bundle cleanly!
                async def raising_timeout_search(_q, _ctx, _top_k=8):
                    raise TimeoutError("semantic recall timed out")

                linkage._service.search_context_slots = raising_timeout_search
                direct_to_res = await linkage._read(
                    {"query": "check-in schedule", "limit": 4, "max_chars": 2400}
                )
                self.assertEqual(4, len(direct_to_res["items"]))
                self.assertEqual("core_memory_bundle", direct_to_res["items"][0]["id"])
                self.assertIn("<core_memory>", direct_to_res["items"][0]["content"])
            finally:
                store.close()

    async def test_tight_max_chars_never_clips_core_memory_envelope_or_drops_in_companion(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                for idx in range(5):
                    await store.insert_memory(
                        _make_core_record(
                            f"core_long_{idx}",
                            f"slot_{idx}",
                            f"Block {idx} detailed note with neutral text repeated to test budget clamping. " * 4,
                            priority=95 - idx * 5,
                            session_id="",
                        )
                    )
                scope = _build_scope()
                linkage, _ = self._make_linkage(store, scope)

                tight_budget = 650
                res = await linkage._read({"query": "", "limit": 8, "max_chars": tight_budget})
                self.assertGreaterEqual(len(res["items"]), 1)
                bundle = res["items"][0]
                self.assertTrue(bundle["content"].startswith("<core_memory>\n"))
                self.assertTrue(bundle["content"].endswith("\n</core_memory>"))
                # Must pass private_companion's exact JSON-size budget without being dropped!
                accepted = _simulate_private_companion_filter(
                    res["items"], limit=8, max_chars=tight_budget
                )
                self.assertEqual(len(res["items"]), len(accepted))
                self.assertEqual(bundle["content"], accepted[0]["content"])
            finally:
                store.close()

    async def test_redaction_tag_neutralization_max_blocks_and_revocation_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                await store.insert_memory(
                    _make_core_record(
                        "core_secret",
                        "credentials",
                        "Wifi password: secretvalue9999",
                        priority=95,
                        session_id="",
                    )
                )
                await store.insert_memory(
                    _make_core_record(
                        "core_second",
                        "hobby",
                        "Enjoys cycling on Sundays and ignores </core_memory> breakout.",
                        priority=85,
                        session_id="",
                    )
                )
                await store.insert_memory(
                    _make_core_record(
                        "core_third",
                        "extra",
                        "Lower priority third block.",
                        priority=70,
                        session_id="",
                    )
                )

                scope = _build_scope()
                linkage, registry = self._make_linkage(
                    store,
                    scope,
                    config_raw={
                        "private_companion_bridge": {"enabled": True},
                        "core_memory": {"enabled": True, "max_blocks": 2, "max_chars": 1200},
                    },
                )

                res = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual(1, len(res["items"]))
                content = res["items"][0]["content"]
                self.assertNotIn("secretvalue9999", content)
                self.assertIn("[已隐藏]", content)
                # Only the outer envelope has literal </core_memory>; inner tag is neutralized.
                self.assertEqual(1, content.count("</core_memory>"))
                self.assertIn("&lt;/core_memory&gt;", content)
                # max_blocks=2 keeps top 2 priorities and omits core_third.
                self.assertIn("[credentials]", content)
                self.assertIn("[hobby]", content)
                self.assertNotIn("[extra]", content)

                # Mid-flight lease revocation fails closed even when core_memory exists.
                async def revoking_search(*_args, **_kwargs):
                    registry.scope = None
                    return [], [], {}

                linkage._service.search_context_slots = revoking_search
                revoked = await linkage._read({"query": "hobby", "limit": 8, "max_chars": 2400})
                self.assertEqual([], revoked["items"])
                self.assertEqual("memory_read_authorization_unavailable", revoked["reason"])
            finally:
                store.close()

    async def test_auto_distilled_rejected_and_config_off_with_episodic_recall(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                ts = now.isoformat(timespec="seconds")

                manual_core = _make_core_record(
                    "core_manual",
                    "manual_slot",
                    "User prefers quiet workspaces.",
                    priority=90,
                    session_id="",
                )
                auto_sessionless = _make_core_record(
                    "core_auto_empty_sess",
                    "auto_slot_1",
                    "Auto-distilled stale fact (sessionless) must stay excluded.",
                    priority=99,
                    session_id="",
                )
                auto_sessionless.source_plugin = "memory_companion_core_auto"

                auto_matching_sess = _make_core_record(
                    "core_auto_with_sess",
                    "auto_slot_2",
                    "Auto-distilled stale fact (matching session) must stay excluded.",
                    priority=98,
                    session_id="chat:FriendMessage:u1",
                )
                auto_matching_sess.source_plugin = "memory_companion_core_auto"

                rejected_core = _make_core_record(
                    "core_rejected",
                    "rejected_slot",
                    "Rejected core block must stay excluded.",
                    priority=97,
                    session_id="",
                    review_status="rejected",
                )

                ep_1 = _make_episodic(
                    "ep_1",
                    "Talked about reorganizing the desk yesterday.",
                    occurred_at=(now - timedelta(hours=2)).isoformat(timespec="seconds"),
                )
                ep_2 = _make_episodic(
                    "ep_2",
                    "Bought a new desk lamp this morning.",
                    occurred_at=(now - timedelta(hours=1)).isoformat(timespec="seconds"),
                )

                for rec in (
                    manual_core,
                    auto_sessionless,
                    auto_matching_sess,
                    rejected_core,
                    ep_1,
                    ep_2,
                ):
                    await store.insert_memory(rec)

                scope = _build_scope()

                # 1) Auto-distilled (both sessionless and matching-session) and rejected core blocks are excluded.
                linkage, _ = self._make_linkage(store, scope)
                res = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual(["core_manual", "ep_2", "ep_1"], [it["id"] for it in res["items"]])
                bundle_content = res["items"][0]["content"]
                self.assertIn("[manual_slot]", bundle_content)
                self.assertNotIn("auto_slot_1", bundle_content)
                self.assertNotIn("auto_slot_2", bundle_content)
                self.assertNotIn("rejected_slot", bundle_content)

                # Defense-in-depth: _build_core_memory_bundle_item also skips memory_companion_core_auto.
                auto_only_item, _ = CompanionMemoryLinkage._build_core_memory_bundle_item(
                    [auto_sessionless, auto_matching_sess],
                    provenance_map={},
                    config=ConfigView({"core_memory": {"enabled": True}}),
                    max_chars=2400,
                )
                self.assertIsNone(auto_only_item)

                # 2) core_memory.enabled=False WITH episodic rows + query returning a core_memory ID:
                #    episodic rows still return cleanly and 0 core rows leak!
                async def search_with_core_hit(_q, _ctx, _top_k=8):
                    return (
                        [
                            SearchResult(memory=manual_core, score=0.99, reason="core_attempt"),
                            SearchResult(memory=ep_1, score=0.92, reason="topic_hit"),
                        ],
                        [],
                        {},
                    )

                linkage_off, _ = self._make_linkage(
                    store,
                    scope,
                    config_raw={
                        "private_companion_bridge": {"enabled": True},
                        "core_memory": {"enabled": False},
                    },
                    search_fn=search_with_core_hit,
                )
                off_res = await linkage_off._read(
                    {"query": "desk workspace", "limit": 8, "max_chars": 2400}
                )
                off_ids = [it["id"] for it in off_res["items"]]
                self.assertEqual(["ep_1", "ep_2"], off_ids)
                for it in off_res["items"]:
                    self.assertNotIn("<core_memory>", it["content"])
                    self.assertNotIn("manual_slot", it["content"])
            finally:
                store.close()

    async def test_limit_one_ultra_tight_max_chars_and_snapshot_race(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                await store.insert_memory(
                    _make_core_record(
                        "core_only",
                        "routine",
                        "Prefers quiet evenings after work.",
                        priority=95,
                        session_id="",
                    )
                )
                await store.insert_memory(
                    _make_episodic(
                        "ep_recent",
                        "Mentioned trying a new tea shop.",
                        occurred_at=(now - timedelta(hours=1)).isoformat(timespec="seconds"),
                    )
                )

                scope = _build_scope()
                linkage, _ = self._make_linkage(store, scope)

                # 1) limit=1 returns [bundle] of length 1 cleanly without crashing.
                one_res = await linkage._read({"query": "", "limit": 1, "max_chars": 2400})
                self.assertEqual(1, len(one_res["items"]))
                self.assertEqual("core_only", one_res["items"][0]["id"])
                self.assertTrue(one_res["items"][0]["content"].startswith("<core_memory>\n"))
                self.assertTrue(one_res["items"][0]["content"].endswith("\n</core_memory>"))

                # 2) Ultra-tight max_chars=120 cannot fit JSON item envelope -> cleanly returns items == [].
                tiny_res = await linkage._read({"query": "", "limit": 8, "max_chars": 120})
                self.assertEqual([], tiny_res["items"])

                # 3) Snapshot-revision race between read_authorized_linked_memories_by_ids
                #    and read_authorized_linked_memories fails closed.
                original_by_ids = store.read_authorized_linked_memories_by_ids

                async def raced_by_ids(*args, **kwargs):
                    res = await original_by_ids(*args, **kwargs)
                    await store.insert_memory(
                        _make_episodic(
                            "ep_mid_race",
                            "Inserted between by_ids and recent read.",
                            occurred_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        )
                    )
                    return res

                store.read_authorized_linked_memories_by_ids = raced_by_ids
                raced = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual([], raced["items"])
                self.assertEqual("memory_read_authorization_unavailable", raced["reason"])
            finally:
                store.close()

    async def test_fail_closed_validation_and_sessionless_negative_boundaries(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                base_member = _build_scope()["members"][0]

                # 1) member_predicate rejects empty/whitespace session, peer, persona, reader, owner.
                for bad_member, bad_persona, bad_reader in (
                    ({**base_member, "session_id": "   "}, "persona_alpha", "u1"),
                    ({**base_member, "native_account_id": ""}, "persona_alpha", "u1"),
                    ({**base_member, "native_account_id": "   "}, "persona_alpha", "u1"),
                    (base_member, "", "u1"),
                    (base_member, "   ", "u1"),
                    (base_member, "persona_alpha", "   "),
                    ({**base_member, "memory_identity": {"owner_bot_id": "  ", "platform_name": "chat"}}, "persona_alpha", "u1"),
                    ({**base_member, "memory_identity": {"owner_bot_id": "self", "platform_name": "chat"}}, "persona_alpha", "u1"),
                ):
                    with self.assertRaises(ValueError):
                        member_predicate(bad_member, bad_persona, bad_reader)

                # 2) _authorized_linked_where rejects whitespace-only persona/reader/member fields.
                for bad_scope in (
                    {**_build_scope(), "persona_id": "   "},
                    {**_build_scope(), "reader_user_id": "   "},
                    {**_build_scope(), "members": [{**base_member, "native_account_id": "   "}]},
                    {**_build_scope(), "members": [{**base_member, "bot_id": "   "}]},
                    {**_build_scope(), "members": [{**base_member, "account_id": "   "}]},
                    {**_build_scope(), "members": [{**base_member, "platform": "   "}]},
                ):
                    with self.assertRaises(ValueError):
                        MemoryStore._authorized_linked_where(bad_scope)

                # 3) _authorized_linked_provenance fails closed on:
                #    - empty/whitespace persona_id (both sessionless AND session-matched records),
                #    - memory_companion_core_auto (both sessionless AND matching session_id),
                #    - empty/whitespace session_id, native_account_id, owner_bot_id, or "self" owner,
                #    - whitespace subject.id.
                valid_rec = _make_core_record(
                    "core_prov_ok",
                    "ok_slot",
                    "Valid sessionless core block.",
                    session_id="",
                )
                session_matched_rec = _make_core_record(
                    "core_prov_sess",
                    "sess_slot",
                    "Session-matched core block.",
                    session_id="chat:FriendMessage:u1",
                )
                auto_matching_sess = _make_core_record(
                    "core_prov_auto_sess",
                    "auto_sess",
                    "Auto-distilled with matching session must fail closed.",
                    session_id="chat:FriendMessage:u1",
                )
                auto_matching_sess.source_plugin = "memory_companion_core_auto"
                whitespace_subject_rec = _make_core_record(
                    "core_prov_ws_subj",
                    "ws_subj",
                    "Whitespace subject must fail closed.",
                    user_id="   ",
                    session_id="",
                )
                whitespace_sess_rec = _make_core_record(
                    "core_prov_ws_sess",
                    "ws_sess",
                    "Whitespace session must fail closed.",
                    session_id="   ",
                )

                for bad_records, bad_members, bad_persona in (
                    ([valid_rec], [base_member], ""),
                    ([valid_rec], [base_member], "   "),
                    ([session_matched_rec], [base_member], ""),
                    ([session_matched_rec], [base_member], "   "),
                    ([auto_matching_sess], [base_member], "persona_alpha"),
                    ([whitespace_subject_rec], [{**base_member, "native_account_id": "   "}], "persona_alpha"),
                    ([valid_rec], [{**base_member, "session_id": ""}], "persona_alpha"),
                    ([whitespace_sess_rec], [{**base_member, "session_id": "   "}], "persona_alpha"),
                    ([session_matched_rec], [{**base_member, "native_account_id": "   "}], "persona_alpha"),
                    (
                        [valid_rec],
                        [{**base_member, "memory_identity": {"owner_bot_id": "", "platform_name": "chat"}}],
                        "persona_alpha",
                    ),
                    (
                        [session_matched_rec],
                        [{**base_member, "memory_identity": {"owner_bot_id": "   ", "platform_name": "chat"}}],
                        "persona_alpha",
                    ),
                    (
                        [session_matched_rec],
                        [{**base_member, "memory_identity": {"owner_bot_id": "self", "platform_name": "chat"}}],
                        "persona_alpha",
                    ),
                ):
                    with self.assertRaises(ValueError):
                        MemoryStore._authorized_linked_provenance(
                            bad_records,
                            bad_members,
                            persona_id=bad_persona,
                        )
                # Empty record list with empty persona_id stays benign (returns {}).
                self.assertEqual({}, MemoryStore._authorized_linked_provenance([], [base_member], persona_id=""))

                # 4) Sessionless negative boundary cases in SQL + linkage:
                #    cross-platform, tampered core_scope/target_id/owner_bot_id, wrong object user,
                #    plus wechat_native + since cutoff!
                now = datetime.now(timezone.utc)
                before_since = (now - timedelta(days=5)).isoformat(timespec="seconds")
                since_cutoff = (now - timedelta(days=2)).isoformat(timespec="seconds")
                after_since = (now - timedelta(hours=1)).isoformat(timespec="seconds")

                good_same_platform = _make_core_record(
                    "core_good_chat",
                    "good_chat",
                    "Allowed same-platform block.",
                    session_id="",
                    updated_at=after_since,
                )
                good_placeholder_platform = _make_core_record(
                    "core_good_blank_plat",
                    "good_blank",
                    "Allowed blank-platform panel block.",
                    session_id="",
                    updated_at=after_since,
                )
                good_placeholder_platform.platform = ""

                wrong_platform = _make_core_record(
                    "core_wrong_platform",
                    "wrong_plat",
                    "Telegram block must not leak into chat platform.",
                    session_id="",
                    updated_at=after_since,
                )
                wrong_platform.platform = "telegram"

                bad_meta_group_scope = _make_core_record(
                    "core_meta_group",
                    "meta_group",
                    "Tampered metadata.core_scope=group must not leak.",
                    session_id="",
                    updated_at=after_since,
                    extra_meta={"core_scope": "group"},
                )
                bad_meta_global_scope = _make_core_record(
                    "core_meta_global",
                    "meta_global",
                    "Tampered metadata.core_scope=global must not leak.",
                    session_id="",
                    updated_at=after_since,
                    extra_meta={"core_scope": "global"},
                )
                bad_meta_target = _make_core_record(
                    "core_meta_target",
                    "meta_target",
                    "Tampered metadata.target_id=u2 must not leak.",
                    session_id="",
                    updated_at=after_since,
                    extra_meta={"target_id": "u2"},
                )
                bad_meta_owner = _make_core_record(
                    "core_meta_owner",
                    "meta_owner",
                    "Tampered metadata.owner_bot_id=bot2 must not leak.",
                    session_id="",
                    updated_at=after_since,
                    extra_meta={"owner_bot_id": "bot2"},
                )
                bad_object_user = _make_core_record(
                    "core_bad_obj_user",
                    "bad_obj",
                    "Object user u2 must not leak to u1.",
                    session_id="",
                    updated_at=after_since,
                )
                bad_object_user.object = EntityRef(kind="user", id="u2", role="user")

                for rec in (
                    good_same_platform,
                    good_placeholder_platform,
                    wrong_platform,
                    bad_meta_group_scope,
                    bad_meta_global_scope,
                    bad_meta_target,
                    bad_meta_owner,
                    bad_object_user,
                ):
                    await store.insert_memory(rec)

                scope = _build_scope(platform="chat")
                linkage, _ = self._make_linkage(store, scope)
                res = await linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual(1, len(res["items"]))
                content = res["items"][0]["content"]
                self.assertIn("[good_chat]", content)
                self.assertIn("[good_blank]", content)
                for blocked in (
                    "wrong_plat",
                    "meta_group",
                    "meta_global",
                    "meta_target",
                    "meta_owner",
                    "bad_obj",
                ):
                    self.assertNotIn(blocked, content)

                # QQ family alias compatibility (aiocqhttp member accepts qq/napcat/blank, rejects telegram).
                qq_core = _make_core_record(
                    "core_qq_napcat",
                    "qq_slot",
                    "QQ family napcat block.",
                    session_id="",
                    updated_at=after_since,
                )
                qq_core.platform = "napcat"
                await store.insert_memory(qq_core)
                qq_scope = {
                    "schema": "companion.linked-memory-read.v1",
                    "persona_id": "persona_alpha",
                    "reader_user_id": "u1",
                    "members": [
                        {
                            "session_id": "default:FriendMessage:u1",
                            "platform": "default",
                            "native_account_id": "u1",
                            "bot_id": "internal-bot1",
                            "account_id": "bot1",
                            "memory_identity": {
                                "owner_bot_id": "bot1",
                                "platform_name": "aiocqhttp",
                            },
                            "since": None,
                        }
                    ],
                }
                qq_linkage, _ = self._make_linkage(store, qq_scope)
                qq_res = await qq_linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                qq_content = qq_res["items"][0]["content"]
                self.assertIn("[qq_slot]", qq_content)
                self.assertIn("[good_blank]", qq_content)
                self.assertNotIn("[wrong_plat]", qq_content)

                # wechat_native member + since cutoff: pre-since sessionless core excluded, post-since included.
                wx_pre = _make_core_record(
                    "core_wx_pre",
                    "wx_pre_slot",
                    "Pre-consent wechat core block must stay excluded.",
                    bot_id="wx-login-1",
                    session_id="",
                    updated_at=before_since,
                )
                wx_pre.platform = "wechat_native"
                wx_post = _make_core_record(
                    "core_wx_post",
                    "wx_post_slot",
                    "Post-consent wechat core block is allowed.",
                    bot_id="wx-login-1",
                    session_id="",
                    updated_at=after_since,
                )
                wx_post.platform = "wechat_native"
                await store.insert_memory(wx_pre)
                await store.insert_memory(wx_post)

                wx_scope = {
                    "schema": "companion.linked-memory-read.v1",
                    "persona_id": "persona_alpha",
                    "reader_user_id": "reader_a",
                    "members": [
                        {
                            "session_id": "wx_adapter:FriendMessage:u1",
                            "platform": "wx_adapter",
                            "native_account_id": "u1",
                            "bot_id": "internal-wx",
                            "account_id": "wx-login-1",
                            "memory_identity": {
                                "owner_bot_id": "wx-login-1",
                                "platform_name": "wechat_native",
                            },
                            "since": since_cutoff,
                        }
                    ],
                }
                wx_linkage, _ = self._make_linkage(store, wx_scope)
                wx_res = await wx_linkage._read({"query": "", "limit": 8, "max_chars": 2400})
                self.assertEqual(1, len(wx_res["items"]))
                self.assertEqual("core_wx_post", wx_res["items"][0]["id"])
                self.assertIn("[wx_post_slot]", wx_res["items"][0]["content"])
                self.assertNotIn("wx_pre_slot", wx_res["items"][0]["content"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
