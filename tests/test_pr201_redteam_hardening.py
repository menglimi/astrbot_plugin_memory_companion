# -*- coding: utf-8 -*-
"""Regression guards for PR #201 red-team hardening (P0-5, P0-6, P0-9, P0-12, P1-5, P1-6, P1-8, P1-9, P2-2)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import vector_search
from astrbot_plugin_memory_companion.core.continuity import ContinuityContractError, TimeWindow
from astrbot_plugin_memory_companion.core.memory_lifecycle import evaluate_memory_lifecycle
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    clean_text,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy
from .test_summary_batch_recovery import Provider as SummaryMockProvider


def _make_record(
    memory_id: str,
    *,
    content: str = "测试记忆内容",
    memory_type: str = "conversation_summary",
    scope: str = "private",
    platform: str = "qq",
    bot_id: str = "b1",
    user_id: str = "u1",
    session_id: str = "qq:FriendMessage:u1",
    group_id: str = "",
    visibility: str = "private_pair",
    lifecycle: str = "stable_memory",
    validity_status: str = "active",
    review_status: str = "auto",
    importance: float = 0.5,
    salience: float = 0.5,
    occurred_at: str = "",
    valid_from: str = "",
    valid_to: str = "",
    metadata: dict | None = None,
    source_plugin: str = "memory_companion",
) -> MemoryRecord:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta = {"persona_id": "p1", "owner_bot_id": bot_id}
    if metadata:
        meta.update(metadata)
    return MemoryRecord(
        id=memory_id,
        memory_type=memory_type,
        subject=EntityRef(kind="user", id=user_id, name="小月"),
        object=EntityRef.bot_self(bot_id),
        owner_bot_id=bot_id,
        scope=scope,
        platform=platform,
        session_id=session_id,
        group_id=group_id,
        visibility=visibility,
        sayability="direct",
        reality_level="real_user_fact",
        lifecycle=lifecycle,
        validity_status=validity_status,
        review_status=review_status,
        content=content,
        importance=importance,
        salience=salience,
        confidence=0.85,
        occurred_at=occurred_at or now,
        created_at=occurred_at or now,
        updated_at=occurred_at or now,
        valid_from=valid_from,
        valid_to=valid_to,
        metadata=meta,
        source_plugin=source_plugin,
    ).ensure_defaults()


def _make_service(tmp_dir: Path, config_override: dict | None = None) -> MemoryCompanionService:
    cfg: dict = {
        "enabled": True,
        "startup": {"background_grace_seconds": 60},
        "retrieval": {"embedding_enabled": False, "rerank_enabled": False},
        "memory_injection": {"enabled": True, "core_memory_enabled": True},
        "maintenance": {
            "memory_decay_enabled": True,
            "memory_decay_gradual_enabled": False,
            "memory_decay_archive_without_summary": True,
            "memory_decay_after_days": 30,
            "memory_decay_idle_days": 30,
            "memory_decay_min_items_per_summary": 2,
            "memory_decay_max_items_per_summary": 24,
        },
    }
    if config_override:
        for key, value in config_override.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key] = {**cfg[key], **value}
            else:
                cfg[key] = value
    svc = MemoryCompanionService(
        context=None,
        config=cfg,
        plugin_root=ROOT,
        data_dir=tmp_dir,
    )
    svc._schedule_memory_embedding = lambda *args, **kwargs: None  # type: ignore[method-assign]
    return svc


class P05DecayDataProtectionTests(unittest.IsolatedAsyncioTestCase):
    """P0-5: provider_failed never cold-archives, consumed_ids only archived, SQL fade path & low fade_floor."""

    async def test_provider_failure_never_triggers_cold_archive_while_empty_summary_does(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                old_ts = (datetime.now(timezone.utc) - timedelta(days=240)).isoformat(timespec="seconds")
                for i in range(4):
                    await service.store.insert_memory(
                        _make_record(
                            f"decay_fail_{i}",
                            content=f"旧对话片段 {i} 聊到去海边散步和拍照计划",
                            occurred_at=old_ts,
                            importance=0.35,
                            salience=0.20,
                        )
                    )

                class _TimeoutProvider:
                    async def text_chat(self, *args, **kwargs):
                        raise TimeoutError("429 upstream timeout")

                async def _failing_attempts(_ctx):
                    return [{"provider": _TimeoutProvider(), "provider_id": "p_fail", "source": "primary"}]

                service._summary_provider_attempts = _failing_attempts  # type: ignore[method-assign]
                report_fail = await service._run_memory_decay()

                self.assertEqual(0, report_fail["archived"])
                self.assertEqual(0, report_fail["summaries"])
                self.assertGreaterEqual(report_fail["skipped_groups"], 1)
                self.assertTrue(any(r.get("reason") == "provider_failed" for r in report_fail.get("reports", [])))
                for i in range(4):
                    rec = await service.store.get_memory(f"decay_fail_{i}")
                    assert rec is not None
                    self.assertEqual("stable_memory", rec.lifecycle)

                # Genuine empty summary (provider succeeded without exception) still honors cold-archive config.
                class _EmptyProvider:
                    async def text_chat(self, *args, **kwargs):
                        return SimpleNamespace(completion_text='{"summary": ""}')

                async def _empty_attempts(_ctx):
                    return [{"provider": _EmptyProvider(), "provider_id": "p_empty", "source": "primary"}]

                service._summary_provider_attempts = _empty_attempts  # type: ignore[method-assign]
                report_empty = await service._run_memory_decay()
                self.assertEqual(4, report_empty["archived"])
                for i in range(4):
                    rec = await service.store.get_memory(f"decay_fail_{i}")
                    assert rec is not None
                    self.assertEqual("archived", rec.lifecycle)
            finally:
                await service.aclose()

    async def test_decay_only_archives_consumed_ids_preserving_truncated_tail(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            # Force prompt truncation after ~2 records.
            service = _make_service(
                Path(tmp),
                {"maintenance": {"memory_decay_summary_input_chars": 850}},
            )
            try:
                old_ts = (datetime.now(timezone.utc) - timedelta(days=240)).isoformat(timespec="seconds")
                records: list[MemoryRecord] = []
                for i in range(6):
                    rec = _make_record(
                        f"trunc_{i}",
                        content=f"第{i}条较长历史记忆：" + ("周末去公园野餐聊天" * 18),
                        occurred_at=old_ts,
                        importance=0.35,
                        salience=0.20,
                    )
                    await service.store.insert_memory(rec)
                    records.append(rec)

                seen_prompts: list[str] = []

                class _OkProvider:
                    async def text_chat(self, *args, **kwargs):
                        seen_prompts.append(str(kwargs.get("prompt") or ""))
                        return SimpleNamespace(
                            completion_text=json.dumps(
                                {
                                    "summary": "浓缩摘要：记录了前几条公园野餐回忆。",
                                    "sensitivity": "internal",
                                    "memory_tier": "normal",
                                    "open_loops": [],
                                },
                                ensure_ascii=False,
                            )
                        )

                async def _ok_attempts(_ctx):
                    return [{"provider": _OkProvider(), "provider_id": "p_ok", "source": "primary"}]

                service._summary_provider_attempts = _ok_attempts  # type: ignore[method-assign]
                group = {
                    "bucket": "private:u1",
                    "items": [{"record": rec, "score": 0.8} for rec in records],
                }
                result = await service._summarize_decay_group(group)

                self.assertTrue(result.get("summary_id"))
                consumed_ids = set(result.get("consumed_ids") or [])
                self.assertGreaterEqual(len(consumed_ids), 1)
                self.assertLess(len(consumed_ids), len(records))
                self.assertEqual(len(consumed_ids), result.get("archived"))
                for rec in records:
                    stored = await service.store.get_memory(rec.id)
                    assert stored is not None
                    if rec.id in consumed_ids:
                        self.assertEqual("archived", stored.lifecycle)
                    else:
                        self.assertEqual("stable_memory", stored.lifecycle)
            finally:
                await service.aclose()

    async def test_decay_sql_excludes_top_level_and_nested_faded_and_handles_bad_date(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "decay_pool.db")
            store.initialize()
            try:
                now = datetime.now(timezone.utc)
                faded_1h_ago = (now - timedelta(hours=1)).isoformat(timespec="seconds")
                exclude_since = (now - timedelta(hours=24)).isoformat(timespec="seconds")

                top_level_ids: list[str] = []
                for i in range(40):
                    occ = (now - timedelta(days=400 - i)).isoformat(timespec="seconds")
                    rec = _make_record(
                        f"top_{i:02d}",
                        content=f"顶层淡化测试记忆 {i}",
                        occurred_at=occ,
                        importance=0.50,
                        salience=0.50,
                    )
                    await store.insert_memory(rec)
                    top_level_ids.append(rec.id)
                # Real production write path: writes top-level $.fade_level & $.faded_at.
                await store.fade_memories(
                    [{"id": mid, "salience": 0.35, "fade_level": 1} for mid in top_level_ids]
                )

                # Legacy nested $.decay_fade.* path.
                for i in range(10):
                    occ = (now - timedelta(days=350 - i)).isoformat(timespec="seconds")
                    await store.insert_memory(
                        _make_record(
                            f"nested_{i:02d}",
                            content=f"嵌套淡化测试记忆 {i}",
                            occurred_at=occ,
                            importance=0.50,
                            salience=0.40,
                            metadata={"decay_fade": {"fade_level": 1, "faded_at": faded_1h_ago}},
                        )
                    )

                # Corrupt date string must NOT be silently dropped by SQLite NOT(NULL).
                await store.insert_memory(
                    _make_record(
                        "bad_date_row",
                        content="坏日期字段测试记忆",
                        occurred_at=(now - timedelta(days=340)).isoformat(timespec="seconds"),
                        importance=0.50,
                        salience=0.40,
                        metadata={"fade_level": 1, "faded_at": "not-a-valid-date"},
                    )
                )

                # Unfaded newer records that must NOT starve behind the 50 faded rows.
                for i in range(10):
                    occ = (now - timedelta(days=200 - i)).isoformat(timespec="seconds")
                    await store.insert_memory(
                        _make_record(
                            f"fresh_{i:02d}",
                            content=f"待衰减新候选 {i}",
                            occurred_at=occ,
                            importance=0.50,
                            salience=0.50,
                        )
                    )

                pool = await store.list_decay_candidate_pool(
                    limit=20,
                    exclude_faded_since=exclude_since,
                    fade_floor=0.25,
                )
                pool_ids = {r.id for r in pool}
                self.assertTrue(pool_ids.isdisjoint(set(top_level_ids)))
                self.assertTrue(pool_ids.isdisjoint({f"nested_{i:02d}" for i in range(10)}))
                self.assertIn("bad_date_row", pool_ids)
                for i in range(10):
                    self.assertIn(f"fresh_{i:02d}", pool_ids)
            finally:
                store.close()

    async def test_split_decay_fade_low_floor_and_dirty_fade_level(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(
                Path(tmp),
                {
                    "maintenance": {
                        "memory_decay_gradual_enabled": True,
                        "memory_decay_fade_floor_percent": 1,  # 0.01 < old hardcoded 0.02 clamp!
                        "memory_decay_fade_ratio_percent": 50,
                        "memory_decay_fade_interval_days": 0,
                    }
                },
            )
            try:
                rec = _make_record(
                    "low_floor_rec",
                    salience=0.02,
                    metadata={"fade_level": "corrupt_non_int"},
                )
                fade_updates, archive_items, held = service._split_decay_fade([{"record": rec, "score": 0.9}])
                self.assertEqual(0, held)
                self.assertEqual([], archive_items)
                self.assertEqual(1, len(fade_updates))
                self.assertLessEqual(fade_updates[0]["salience"], 0.01)
                self.assertEqual(1, fade_updates[0]["fade_level"])

                # Applying the faded salience reaches <= floor and enters archive_items.
                rec.salience = fade_updates[0]["salience"]
                fade_updates2, archive_items2, _ = service._split_decay_fade([{"record": rec, "score": 0.9}])
                self.assertEqual([], fade_updates2)
                self.assertEqual(1, len(archive_items2))
            finally:
                await service.aclose()


class P06SummaryRepairLeaseTests(unittest.IsolatedAsyncioTestCase):
    """P0-6: summary validation failure repair preserves lease and retries immediately with delay=0."""

    async def test_validation_failure_repair_preserves_lease_even_when_default_preserve_is_false(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(
                Path(tmp),
                {
                    "memory_summary": {
                        "enabled": True,
                        "min_events": 1,
                        "trigger_event_count": 1,
                        "max_events_per_summary": 1,
                        "max_retries": 3,
                        "retry_backoff_seconds": 60,
                        "max_calls_per_session_hour": 10,
                        "request_max_retries": 1,
                        "auto_drain_enabled": True,
                    }
                },
            )
            try:
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u_rep",
                    scope="private",
                    platform="qq",
                    user_id="u_rep",
                    bot_id="b1",
                    persona_id="p1",
                )
                event_id = await service.store.add_timeline_event(
                    event_type="user_message",
                    session_id=ctx.session_id,
                    scope=ctx.scope,
                    subject_id=ctx.user_id,
                    object_id=ctx.user_id,
                    content="小月今天分享了自己刚买的咖啡豆，说烘焙香气很喜欢。",
                    metadata={"platform": "qq", "owner_bot_id": "b1", "persona_id": "p1", "sender_name": "小月"},
                    occurred_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
                invalid = {
                    "outcome": "memory",
                    "summary": "小月分享了自己刚买的咖啡豆，说烘焙香气很喜欢。",
                    "summary_refs": ["nonexistent-event"],
                    "key_facts": [],
                    "importance": 0.5,
                }
                valid = {
                    "outcome": "memory",
                    "summary": "小月分享了自己刚买的咖啡豆，说烘焙香气很喜欢。",
                    "summary_refs": [event_id],
                    "key_facts": [],
                    "importance": 0.5,
                }
                provider = SummaryMockProvider([invalid, valid])

                async def _attempts(*_a, **_kw):
                    return [{"provider": provider, "provider_id": "p0", "source": "primary"}]

                service._summary_provider_attempts = _attempts  # type: ignore[method-assign]

                orig_defer = service.store.defer_summary_batch
                defer_calls: list[dict] = []

                async def _strict_defer(*args, **kwargs):
                    defer_calls.append(dict(kwargs))
                    # Simulate stricter store default preserve_lease=False when caller omits it.
                    if "preserve_lease" not in kwargs or kwargs["preserve_lease"] is None:
                        kwargs["preserve_lease"] = False
                    return await orig_defer(*args, **kwargs)

                service.store.defer_summary_batch = _strict_defer  # type: ignore[method-assign]

                memory_id = await service.maybe_summarize_session(ctx)
                self.assertTrue(memory_id)
                self.assertEqual(2, len(provider.calls))
                self.assertTrue(defer_calls)
                self.assertTrue(defer_calls[0].get("preserve_lease"))
                self.assertEqual(0, defer_calls[0].get("delay"))

                record = await service.store.get_memory(memory_id)
                assert record is not None
                self.assertEqual("stable_memory", record.lifecycle)
            finally:
                await service.aclose()


class P09Layer2KvFreezeIsolationAndLockTests(unittest.IsolatedAsyncioTestCase):
    """P0-9: strict persona/bot/strict_session_only isolation, thread-safe lock, and full mutation invalidation."""

    async def test_fallback_forbids_unknown_bot_multi_persona_and_strict_session_crossing(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                ctx_p1 = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                    strict_session_only=False,
                )
                service._store_frozen_core_memory_snapshot(
                    ctx_p1,
                    max_chars=1000,
                    prefix_text="<core_memory>Persona1Secret</core_memory>",
                    core_ids=["core_1"],
                    core_refs=[{"id": "core_1"}],
                )

                # Empty/unknown/generic bot_id MUST NOT reuse b1's frozen core memory.
                for bad_bot in ("", "self", "bot", "bot_self", "b2"):
                    ctx_bad_bot = SessionContext(
                        session_id="qq:FriendMessage:u1",
                        scope="private",
                        platform="qq",
                        user_id="u1",
                        bot_id=bad_bot,
                        persona_id="",
                    )
                    self.assertIsNone(
                        service._get_frozen_core_memory_snapshot(
                            ctx_bad_bot, max_chars=1000, allow_fallback_persona=True
                        ),
                        f"leaked snapshot to bot_id={bad_bot!r}",
                    )

                # strict_session_only is part of cache key -> must not cross-hit.
                ctx_strict = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                    strict_session_only=True,
                )
                self.assertIsNone(
                    service._get_frozen_core_memory_snapshot(ctx_strict, max_chars=1000)
                )

                # Single-persona same non-empty bot_id timeout fallback still works.
                ctx_fallback = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="",
                )
                hit = service._get_frozen_core_memory_snapshot(
                    ctx_fallback, max_chars=1000, allow_fallback_persona=True
                )
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertIn("Persona1Secret", hit.prefix_text)

                # Once a second persona is observed/cached on the session, fallback MUST refuse!
                ctx_p2 = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p2",
                )
                service._store_frozen_core_memory_snapshot(
                    ctx_p2,
                    max_chars=1000,
                    prefix_text="<core_memory>Persona2Secret</core_memory>",
                    core_ids=["core_2"],
                    core_refs=[{"id": "core_2"}],
                )
                self.assertIsNone(
                    service._get_frozen_core_memory_snapshot(
                        ctx_fallback, max_chars=1000, allow_fallback_persona=True
                    )
                )

                # Multi-persona host persona_manager also blocks persona fallback even with 1 cached entry.
                service._invalidate_frozen_core_memory_cache()
                service.context = SimpleNamespace(
                    persona_manager=SimpleNamespace(personas=[{"name": "p1"}, {"name": "p2"}])
                )
                service._store_frozen_core_memory_snapshot(
                    ctx_p1,
                    max_chars=1000,
                    prefix_text="<core_memory>Persona1Secret</core_memory>",
                    core_ids=["core_1"],
                    core_refs=[{"id": "core_1"}],
                )
                self.assertIsNone(
                    service._get_frozen_core_memory_snapshot(
                        ctx_fallback, max_chars=1000, allow_fallback_persona=True
                    )
                )
            finally:
                await service.aclose()

    async def test_frozen_cache_concurrent_threads_zero_ordereddict_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                errors: list[BaseException] = []
                stop = threading.Event()

                def _writer(tid: int) -> None:
                    try:
                        for i in range(250):
                            ctx = SessionContext(
                                session_id=f"qq:FriendMessage:u{tid}_{i % 8}",
                                scope="private",
                                platform="qq",
                                user_id=f"u{tid}_{i % 8}",
                                bot_id="b1",
                                persona_id="p1",
                            )
                            service._store_frozen_core_memory_snapshot(
                                ctx,
                                max_chars=800,
                                prefix_text=f"core-{tid}-{i}",
                                core_ids=[f"c_{i % 6}"],
                                core_refs=[{"id": f"c_{i % 6}"}],
                            )
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                def _reader() -> None:
                    try:
                        while not stop.is_set():
                            for idx in range(8):
                                ctx = SessionContext(
                                    session_id=f"qq:FriendMessage:u0_{idx}",
                                    scope="private",
                                    platform="qq",
                                    user_id=f"u0_{idx}",
                                    bot_id="b1",
                                    persona_id="",
                                )
                                service._get_frozen_core_memory_snapshot(
                                    ctx, max_chars=800, allow_fallback_persona=True
                                )
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                def _invalidator() -> None:
                    try:
                        for i in range(250):
                            if i % 3 == 0:
                                service._on_store_core_memory_mutation(reason="update", memory_id=f"c_{i % 6}")
                            elif i % 3 == 1:
                                service._invalidate_frozen_core_memory_cache(session_id=f"qq:FriendMessage:u1_{i % 8}")
                            else:
                                service._on_store_core_memory_mutation(reason="clear")
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                threads = [
                    threading.Thread(target=_writer, args=(0,)),
                    threading.Thread(target=_writer, args=(1,)),
                    threading.Thread(target=_reader),
                    threading.Thread(target=_invalidator),
                ]
                for t in threads:
                    t.start()
                threads[0].join()
                threads[1].join()
                threads[3].join()
                stop.set()
                threads[2].join()
                self.assertEqual([], errors)
            finally:
                await service.aclose()

    async def test_store_update_and_archive_paths_invalidate_frozen_core_cache(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    platform="qq",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                )
                core_rec = _make_record(
                    "core_mut_1",
                    memory_type="core_memory",
                    content="核心规则V1",
                    metadata={"core_memory": True, "persona_id": "p1", "owner_bot_id": "b1"},
                )
                await service.store.save_core_memory(core_rec)

                def _warm() -> None:
                    service._store_frozen_core_memory_snapshot(
                        ctx,
                        max_chars=1000,
                        prefix_text="frozen-v1",
                        core_ids=["core_mut_1"],
                        core_refs=[{"id": "core_mut_1"}],
                    )

                # 1. update_memory_payload invalidates
                _warm()
                self.assertTrue(await service.store.update_memory_payload("core_mut_1", content="核心规则V2"))
                self.assertIsNone(service._get_frozen_core_memory_snapshot(ctx, max_chars=1000))

                # 2. update_memory_visibility invalidates
                _warm()
                self.assertTrue(await service.store.update_memory_visibility("core_mut_1", "shareable"))
                self.assertIsNone(service._get_frozen_core_memory_snapshot(ctx, max_chars=1000))

                # 3. update_memory_owner_bot invalidates
                _warm()
                self.assertTrue(await service.store.update_memory_owner_bot("core_mut_1", "b2"))
                self.assertIsNone(service._get_frozen_core_memory_snapshot(ctx, max_chars=1000))

                # 4. update_memory_lifecycle (archived) invalidates
                _warm()
                self.assertTrue(await service.store.update_memory_lifecycle("core_mut_1", "archived"))
                self.assertIsNone(service._get_frozen_core_memory_snapshot(ctx, max_chars=1000))

                # 5. archive_memories invalidates
                core_rec2 = _make_record(
                    "core_mut_2",
                    memory_type="core_memory",
                    content="核心规则V3",
                    metadata={"core_memory": True, "persona_id": "p1", "owner_bot_id": "b1"},
                )
                await service.store.save_core_memory(core_rec2)
                service._store_frozen_core_memory_snapshot(
                    ctx,
                    max_chars=1000,
                    prefix_text="frozen-v3",
                    core_ids=["core_mut_2"],
                    core_refs=[{"id": "core_mut_2"}],
                )
                self.assertEqual(1, await service.store.archive_memories(["core_mut_2"], reason="manual"))
                self.assertIsNone(service._get_frozen_core_memory_snapshot(ctx, max_chars=1000))

                _warm()
                await service.store.upsert_acl_rule(
                    owner_scope="private", owner_id="u1", reader_scope="group", reader_id="g1", effect="deny"
                )
                self.assertIsNone(service._get_frozen_core_memory_snapshot(ctx, max_chars=1000))
            finally:
                await service.aclose()


class P012VectorZeroDivAndScopeMetadataTests(unittest.TestCase):
    """P0-12: empty/non-finite query never ZeroDivisionError; _slim_corpus_memory preserves permission fields."""

    def test_search_embeddings_sync_guards_empty_and_non_finite_queries(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "vec_guard.db")
            store.initialize()
            try:
                cancelled = threading.Event()
                for bad_query in ([], [float("nan"), 1.0], [float("inf"), 0.5], [True, 1.0]):
                    mems, scores, info = vector_search.search_embeddings_sync(
                        store,
                        "prov",
                        bad_query,  # type: ignore[arg-type]
                        "rev-1",
                        ("auth",),
                        lambda _m: True,
                        False,
                        5,
                        0.1,
                        32,
                        1200,
                        0.0,
                        cancelled,
                    )
                    self.assertEqual([], mems)
                    self.assertEqual({}, scores)
                    self.assertEqual("empty_or_invalid_query", info.get("embedding_reason"))
            finally:
                store.close()

    def test_normalize_embedding_vector_and_shared_cache_reject_bad_vectors(self) -> None:
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([float("nan"), 0.5]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([float("inf"), 1.0]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([0.0, 0.0]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([True, 1.0]))
        huge = MemoryCompanionService._normalize_embedding_vector([1e308, 1e308])
        self.assertEqual(2, len(huge))
        self.assertAlmostEqual(math.sqrt(0.5), huge[0], places=6)
        self.assertAlmostEqual(math.sqrt(0.5), huge[1], places=6)

        provider = object()
        vector_search.clear_shared_query_embedding_cache()
        vector_search.put_shared_query_embedding(provider, "p1", "zero", [0.0, 0.0])
        vector_search.put_shared_query_embedding(provider, "p1", "nan", [float("nan"), 1.0])
        self.assertEqual([], vector_search.get_shared_query_embedding(provider, "p1", "zero", 30.0))
        self.assertEqual([], vector_search.get_shared_query_embedding(provider, "p1", "nan", 30.0))

    def test_slim_corpus_memory_preserves_permission_and_scope_keys(self) -> None:
        rec = _make_record(
            "together_1",
            source_plugin="together_companion",
            metadata={
                "bot_id": "b1",
                "owner_bot_id": "b1",
                "participant_user_id": "u1",
                "group_id": "g1",
                "session_id": "qq:FriendMessage:u1",
                "scope": "private",
                "visibility": "private_pair",
                "visibility_ceiling": "private_pair",
                "strict_session_only": True,
                "platform": "qq",
                "platform_family": "qq",
                "source_start_at": "2026-01-01T00:00:00+00:00",
                "source_end_at": "2026-01-01T01:00:00+00:00",
                "huge_unused_blob": "z" * 4096,
            },
        )
        slim = vector_search._slim_corpus_memory(rec)
        for key in (
            "bot_id",
            "owner_bot_id",
            "participant_user_id",
            "group_id",
            "session_id",
            "scope",
            "visibility",
            "visibility_ceiling",
            "strict_session_only",
            "platform",
            "platform_family",
            "source_start_at",
            "source_end_at",
        ):
            self.assertIn(key, slim.metadata, f"missing key {key} in slim metadata")
            self.assertEqual(rec.metadata[key], slim.metadata[key])
        self.assertNotIn("huge_unused_blob", slim.metadata)

        # VisibilityPolicy decision MUST be identical for full vs slim record (no VectorSnapshotChanged loop).
        policy = VisibilityPolicy()
        ctx_match = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            persona_id="p1",
        )
        ctx_other = SessionContext(
            session_id="qq:FriendMessage:u2",
            scope="private",
            platform="qq",
            user_id="u2",
            bot_id="b1",
            persona_id="p1",
        )
        self.assertEqual(policy.is_visible(rec, ctx_match), policy.is_visible(slim, ctx_match))
        self.assertEqual(policy.is_visible(rec, ctx_other), policy.is_visible(slim, ctx_other))


class P15TimezonesBitemporalAndMidnightTests(unittest.IsolatedAsyncioTestCase):
    """P1-5 & P1-9: naive/aware datetime comparison, cross-midnight/DST anchor, naive .timestamp(), N+1, FTS tenant filter."""

    def test_bitemporal_and_timewindow_handle_naive_and_aware_datetimes(self) -> None:
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            persona_id="p1",
        )
        superseded = _make_record(
            "bt_1",
            validity_status="superseded",
            valid_from="2025-01-10T00:00:00+00:00",
            valid_to="2025-05-01T00:00:00+00:00",
        )
        # Naive historical_window and naive now must NOT raise TypeError.
        score = evaluate_memory_lifecycle(
            superseded,
            ctx,
            now=datetime(2026, 1, 1, 12, 0, 0),
            historical_window=(datetime(2025, 2, 1), datetime(2025, 3, 1)),
        )
        self.assertTrue(score.eligible)

        # Inverted valid_from > valid_to interval must NOT match.
        inverted = _make_record(
            "bt_inv",
            validity_status="superseded",
            valid_from="2025-06-01T00:00:00+00:00",
            valid_to="2025-01-01T00:00:00+00:00",
        )
        self.assertFalse(
            evaluate_memory_lifecycle(
                inverted,
                ctx,
                historical_window=(datetime(2025, 2, 1), datetime(2025, 3, 1)),
            ).eligible
        )

        # Continuity TimeWindow mixed naive + aware bounds.
        tw = TimeWindow(start="2026-01-01T00:00:00", end="2026-01-02T00:00:00Z")
        self.assertEqual("2026-01-01T00:00:00", tw.start)
        with self.assertRaises(ContinuityContractError):
            TimeWindow(start="2026-01-03T00:00:00Z", end="2026-01-02T00:00:00")

    def test_summarizer_cross_midnight_and_dst_calendar_anchor(self) -> None:
        # Cross-midnight batch summarized 3 days later must anchor on dates[-1] (2026-12-02), NOT _now_local (2026-12-05).
        rows = [
            {"occurred_at": "2026-12-01T15:58:00+00:00"},  # 23:58 +08:00
            {"occurred_at": "2026-12-01T16:02:00+00:00"},  # 00:02 +08:00 (2026-12-02)
        ]
        shanghai = ZoneInfo("Asia/Shanghai")
        with (
            patch.object(MemorySummarizer, "_local_tz", return_value=shanghai),
            patch.object(
                MemorySummarizer,
                "_now_local",
                return_value=datetime(2026, 12, 5, 10, 0, tzinfo=shanghai),
            ),
        ):
            anchor, prev_d, next_d = MemorySummarizer._relative_time_anchor(rows)
        self.assertEqual(("2026-12-02", "2026-12-01", "2026-12-03"), (anchor, prev_d, next_d))

        # DST 25-hour fall-back day (2026-11-01 in America/New_York): tomorrow MUST be 2026-11-02, not 2026-11-01!
        ny = ZoneInfo("America/New_York")
        fall_rows = [{"occurred_at": "2026-11-01T12:00:00-05:00"}]
        with patch.object(MemorySummarizer, "_local_tz", return_value=ny):
            self.assertEqual(
                ("2026-11-01", "2026-10-31", "2026-11-02"),
                MemorySummarizer._relative_time_anchor(fall_rows),
            )
        # DST spring-forward next day (2026-03-09 in America/New_York): yesterday MUST be 2026-03-08, not 2026-03-07!
        spring_rows = [{"occurred_at": "2026-03-09T12:00:00-04:00"}]
        with patch.object(MemorySummarizer, "_local_tz", return_value=ny):
            self.assertEqual(
                ("2026-03-09", "2026-03-08", "2026-03-10"),
                MemorySummarizer._relative_time_anchor(spring_rows),
            )

    def test_service_naive_iso_timestamp_matches_utc_without_local_drift(self) -> None:
        pos_naive = MemoryCompanionService._source_semantic_position({"occurred_at": "2026-12-06T12:00:00"})
        pos_utc = MemoryCompanionService._source_semantic_position({"occurred_at": "2026-12-06T12:00:00+00:00"})
        self.assertEqual(pos_naive[0], pos_utc[0])
        # Pre-1970 date must not crash on Windows.
        pos_old = MemoryCompanionService._source_semantic_position({"occurred_at": "1960-01-01T00:00:00"})
        self.assertLess(pos_old[0], 0.0)

    async def test_decay_person_factors_batches_without_n_plus_1(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                pool: list[MemoryRecord] = []
                for i in range(25):
                    rec = _make_record(
                        f"pw_{i}",
                        user_id=f"user_{i}",
                        session_id=f"qq:FriendMessage:user_{i}",
                    )
                    await service.store.insert_memory(rec)
                    pool.append(rec)
                await service.store.set_person_weight(user_id="user_0", weight=90, platform="qq", bot_id="b1")

                with (
                    patch.object(service.store, "person_weight", new_callable=AsyncMock) as single_mock,
                    patch.object(
                        service.store,
                        "person_weights_batch",
                        wraps=service.store.person_weights_batch,
                    ) as batch_spy,
                ):
                    factors = await service._decay_person_factors(pool)
                    self.assertEqual(0, single_mock.await_count)
                    self.assertEqual(1, batch_spy.await_count)
                self.assertEqual(25, len(factors))
                self.assertGreater(factors[("b1", "qq", "user_0")], factors[("b1", "qq", "user_1")])
            finally:
                await service.aclose()

    async def test_fts_candidate_rows_tenant_prefilter_prevents_limit_starvation(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "fts_tenant.db")
            store.initialize()
            try:
                # 25 high-TF high-importance rows for bot_A / group_1 matching "拿铁"
                for i in range(25):
                    await store.insert_memory(
                        _make_record(
                            f"a_{i}",
                            content=f"拿铁 拿铁 拿铁 拿铁 {i}",
                            bot_id="bot_A",
                            scope="group",
                            group_id="g1",
                            session_id="qq:GroupMessage:g1",
                            visibility="group_public",
                            importance=0.95,
                        )
                    )
                # 2 lower-TF rows for bot_B / group_2 matching "拿铁"
                for i in range(2):
                    await store.insert_memory(
                        _make_record(
                            f"b_{i}",
                            content=(
                                f"周末一起整理书架规划旅行路线并且讨论摄影器材与电影片单时"
                                f"顺便提到以后有机会想喝一杯拿铁记录{i}"
                            ),
                            bot_id="bot_B",
                            scope="group",
                            group_id="g2",
                            session_id="qq:GroupMessage:g2",
                            visibility="group_public",
                            importance=0.45,
                        )
                    )

                with store._read_conn_sync() as conn:
                    # Unfiltered limit=5 is dominated by bot_A rows.
                    unfiltered_ids = {
                        str(r["id"]) for r in store._fts_candidate_rows(conn, ["拿铁"], 5, False)
                    }
                    self.assertTrue(unfiltered_ids.isdisjoint({"b_0", "b_1"}))
                    # Tenant-filtered limit=5 finds bot_B's rows immediately without starvation.
                    filtered_ids = {
                        str(r["id"])
                        for r in store._fts_candidate_rows(
                            conn,
                            ["拿铁"],
                            5,
                            False,
                            owner_bot_id="bot_B",
                            scope="group",
                            group_id="g2",
                        )
                    }
                    self.assertEqual({"b_0", "b_1"}, filtered_ids)
            finally:
                store.close()


class P18P22P16FtsSanitizeAndPartialIndexTests(unittest.IsolatedAsyncioTestCase):
    """P1-8, P2-2, P1-6: empty FTS no rebuild loop, KG CJK LEFT JOIN misalignment, RO KG FTS probe, clean_text, partial index upgrade."""

    async def test_empty_and_symbol_only_memories_do_not_trigger_infinite_fts_rebuild(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "empty_fts.db"
            store = MemoryStore(db_path)
            store.initialize()
            try:
                await store.insert_memory(_make_record("ok_1", content="正常的中文记忆内容"))
                # Insert a raw row whose _memory_fts_text is guaranteed empty "".
                with store._lock, store._conn:
                    store._conn.execute(
                        """
                        INSERT INTO memories(
                            id, memory_type, subject_kind, subject_id, subject_name,
                            object_kind, object_id, object_name, scope, session_id, group_id,
                            visibility, sayability, reality_level, lifecycle, review_status,
                            content, evidence, tags, metadata, created_at, updated_at, source_plugin
                        ) VALUES (
                            'empty_row_1', '', '', '', '', '', '', '', '', '', '',
                            'private_pair', 'direct', 'real_user_fact', 'stable_memory', 'auto',
                            '', '', '[]', '{}', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 'memory_companion'
                        )
                        """
                    )
                    row = store._conn.execute("SELECT * FROM memories WHERE id='empty_row_1'").fetchone()
                    self.assertEqual("", store._memory_fts_text(row))
                    store._upsert_memory_fts_row(row)
            finally:
                store.close()

            # Cold reopen #1: counts already match -> 0 rebuilds!
            store2 = MemoryStore(db_path)
            try:
                with patch.object(
                    store2, "_rebuild_memory_fts_sync", wraps=store2._rebuild_memory_fts_sync
                ) as rebuild_spy:
                    store2.initialize()
                    self.assertEqual(0, rebuild_spy.call_count)
            finally:
                store2.close()

            # Cold reopen #2 after forced rebuild also keeps counts equal -> 0 rebuilds next time!
            store3 = MemoryStore(db_path)
            try:
                store3.initialize()
                with store3._lock:
                    store3._rebuild_memory_fts_sync()
                    store3._conn.commit()
            finally:
                store3.close()

            store4 = MemoryStore(db_path)
            try:
                with patch.object(
                    store4, "_rebuild_memory_fts_sync", wraps=store4._rebuild_memory_fts_sync
                ) as rebuild_spy:
                    store4.initialize()
                    self.assertEqual(0, rebuild_spy.call_count)
            finally:
                store4.close()

    async def test_kg_cjk_fts_left_join_misalignment_and_read_only_probe(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "kg_fts_ro.db"
            store = MemoryStore(db_path)
            store.initialize()
            try:
                n1 = await store.upsert_knowledge_node(node_type="topic", label="重庆火锅")
                n2 = await store.upsert_knowledge_node(node_type="topic", label="抹茶拿铁")
                # Corrupt rowid->node_id mapping while keeping COUNT(*) identical (2 == 2).
                with store._lock, store._conn:
                    rows = store._conn.execute(
                        "SELECT rowid, id FROM knowledge_nodes ORDER BY rowid ASC"
                    ).fetchall()
                    r1, id1 = int(rows[0]["rowid"]), str(rows[0]["id"])
                    r2, id2 = int(rows[1]["rowid"]), str(rows[1]["id"])
                    store._conn.execute("DELETE FROM knowledge_label_cjk_fts")
                    store._conn.execute(
                        "INSERT INTO knowledge_label_cjk_fts(rowid, node_id, search_text) VALUES (?, ?, ?)",
                        (r1, id2, "错位文本"),
                    )
                    store._conn.execute(
                        "INSERT INTO knowledge_label_cjk_fts(rowid, node_id, search_text) VALUES (?, ?, ?)",
                        (r2, id1, "错位文本"),
                    )
                    self.assertTrue(store._knowledge_cjk_fts_is_misaligned_sync())
                    store._ensure_knowledge_cjk_fts_sync()
                    self.assertFalse(store._knowledge_cjk_fts_is_misaligned_sync())
                self.assertIn("重庆火锅", await store.related_knowledge_terms(["火锅"], limit=5))
                self.assertTrue(n1 and n2)
            finally:
                store.close()

            ro_store = MemoryStore(db_path, read_only=True)
            try:
                ro_store.initialize()
                self.assertTrue(ro_store._knowledge_trgm_enabled)
                self.assertTrue(ro_store._knowledge_cjk_fts_enabled)
            finally:
                ro_store.close()

    def test_clean_text_strips_nul_and_lone_surrogates(self) -> None:
        self.assertEqual("hithere", clean_text("hi\x00there"))
        cleaned = clean_text("hello \ud800world\udfff 🎉")
        self.assertEqual("hello world 🎉", cleaned)
        self.assertEqual(cleaned, cleaned.encode("utf-8").decode("utf-8"))

    def test_legacy_partial_idx_knowledge_edges_source_memory_upgrades_to_full_index(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "legacy_partial_idx.db"
            store = MemoryStore(db_path)
            store.initialize()
            try:
                with store._lock, store._conn:
                    store._conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
                    store._conn.execute(
                        "CREATE INDEX idx_knowledge_edges_source_memory "
                        "ON knowledge_edges(source_memory_id) WHERE source_memory_id != ''"
                    )
                    before_sql = store._conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
                    ).fetchone()[0]
                    self.assertIn("WHERE", before_sql.upper())
                    before_plan = " | ".join(
                        str(r[3])
                        for r in store._conn.execute(
                            "EXPLAIN QUERY PLAN SELECT id FROM knowledge_edges WHERE source_memory_id = ?",
                            ("mem-1",),
                        ).fetchall()
                    )
                    self.assertIn("SCAN knowledge_edges", before_plan)
            finally:
                store.close()

            reopened = MemoryStore(db_path)
            try:
                reopened.initialize()
                after_sql = reopened._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
                ).fetchone()[0]
                self.assertNotIn("WHERE", after_sql.upper())
                after_plan = " | ".join(
                    str(r[3])
                    for r in reopened._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT id FROM knowledge_edges WHERE source_memory_id = ?",
                        ("mem-1",),
                    ).fetchall()
                )
                self.assertIn("idx_knowledge_edges_source_memory", after_plan)
                self.assertNotIn("SCAN knowledge_edges", after_plan)
            finally:
                reopened.close()


class P12DecayProtectionRoleBucketAndGeoMetadataTests(unittest.IsolatedAsyncioTestCase):
    """P1-2: 300d durable/milestone protection, role_id decay bucketing, and geo_* metadata preservation."""

    async def test_p1_2_300d_durable_and_memorable_geo_capsules_not_archived(self) -> None:
        from astrbot_plugin_memory_companion.core.memory_tier import (
            TIER_IMPORTANT,
            classify_tier,
            is_protected_from_retention,
        )

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            # Aggressive low decay thresholds to prove durable & memorable markers stay protected
            service = _make_service(
                Path(tmp),
                {
                    "maintenance": {
                        "memory_decay_enabled": True,
                        "memory_decay_gradual_enabled": False,
                        "memory_decay_after_days": 30,
                        "memory_decay_idle_days": 15,
                        "memory_decay_score_threshold_percent": 50,
                        "memory_decay_archive_without_summary": True,
                    }
                },
            )
            try:
                old_300d = (datetime.now(timezone.utc) - timedelta(days=300)).isoformat(timespec="seconds")
                protected_cases = [
                    ("dur_explicit", "durable", {"geo_city": "京都", "role_id": "companion"}),
                    ("dur_milestone", "normal", {"geo_event_kind": "journey_milestone", "geo_city": "京都"}),
                    ("dur_cobuild", "normal", {"geo_event_kind": "co_build_milestone", "geo_city": "京都"}),
                    ("dur_manual_pin", "normal", {"geo_event_kind": "manual_pin", "geo_city": "京都"}),
                    ("dur_wishlist", "normal", {"wishlist_status": "visited", "geo_city": "京都"}),
                    ("dur_memorable", "normal", {"memorable": True, "geo_city": "京都"}),
                ]
                for rec_id, dur, meta in protected_cases:
                    self.assertTrue(is_protected_from_retention(durability=dur, metadata=meta))
                    self.assertEqual(
                        TIER_IMPORTANT,
                        classify_tier("普通游记正文", durability=dur, metadata=meta),
                    )
                    rec = _make_record(
                        rec_id,
                        content=f"300天前纪念胶囊 {rec_id}",
                        occurred_at=old_300d,
                        importance=0.45,
                        salience=0.45,
                        metadata=dict(meta),
                    )
                    rec.durability = dur
                    await service.store.insert_memory(rec)
                    self.assertIsNone(service._decay_candidate(rec, person_factor=0.3))

                # Ordinary non-durable 300d footprint remains eligible as control
                ordinary = _make_record(
                    "ordinary_footprint_300d",
                    content="300天前路过便利店",
                    occurred_at=old_300d,
                    importance=0.35,
                    salience=0.35,
                    metadata={"geo_event_kind": "footprint", "geo_city": "京都"},
                )
                ordinary.durability = "normal"
                await service.store.insert_memory(ordinary)
                self.assertIsNotNone(service._decay_candidate(ordinary))

                report = await service._run_memory_decay()
                self.assertEqual(1, report["candidates"])
                for rec_id, _, _ in protected_cases:
                    stored = await service.store.get_memory(rec_id)
                    assert stored is not None
                    self.assertEqual("stable_memory", stored.lifecycle)
                    self.assertEqual("durable", stored.durability)
                stored_ord = await service.store.get_memory("ordinary_footprint_300d")
                assert stored_ord is not None
                self.assertEqual("archived", stored_ord.lifecycle)
            finally:
                await service.aclose()

    def test_p1_2_decay_groups_separate_different_role_ids(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                old_ts = (datetime.now(timezone.utc) - timedelta(days=260)).isoformat(timespec="seconds")
                rec_a1 = _make_record(
                    "role_a_1",
                    content="角色A京都散步1",
                    occurred_at=old_ts,
                    metadata={"owner_bot_id": "bot-1", "persona_id": "p1", "role_id": "Role_Alpha"},
                )
                rec_a2 = _make_record(
                    "role_a_2",
                    content="角色A京都散步2",
                    occurred_at=old_ts,
                    metadata={"owner_bot_id": "bot-1", "persona_id": "p1", "role_id": "role_alpha"},
                )
                rec_b1 = _make_record(
                    "role_b_1",
                    content="角色B京都散步1",
                    occurred_at=old_ts,
                    metadata={"owner_bot_id": "bot-1", "persona_id": "p1", "role_id": "role_beta"},
                )
                groups = service._decay_groups(
                    [
                        {"record": rec_a1, "score": 0.9},
                        {"record": rec_a2, "score": 0.85},
                        {"record": rec_b1, "score": 0.88},
                    ]
                )
                self.assertEqual(2, len(groups))
                by_ids = [
                    {item["record"].id for item in grp["items"]}
                    for grp in groups
                ]
                self.assertIn({"role_a_1", "role_a_2"}, by_ids)
                self.assertIn({"role_b_1"}, by_ids)
                for grp in groups:
                    roles = {
                        str(item["record"].metadata.get("role_id") or "").lower()
                        for item in grp["items"]
                    }
                    self.assertEqual(1, len(roles))
            finally:
                service.close()

    async def test_p1_2_decay_summary_preserves_consistent_geo_metadata_and_role_id(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = _make_service(Path(tmp))
            try:
                old_ts = (datetime.now(timezone.utc) - timedelta(days=260)).isoformat(timespec="seconds")
                records: list[MemoryRecord] = []
                for idx in range(4):
                    rec = _make_record(
                        f"geo_sum_{idx}",
                        content=f"在京都塔展望台聊天的第{idx}段日常回忆",
                        occurred_at=old_ts,
                        importance=0.38,
                        salience=0.20,
                        metadata={
                            "owner_bot_id": "bot-1",
                            "persona_id": "p1",
                            "role_id": "companion_aria",
                            "source_surface": "map_companion",
                            "geo_world_id": "world_jp",
                            "geo_city": "京都",
                            "geo_place_id": "place_kyoto_tower",
                            "geo_place_name": "京都塔",
                            "geo_room_name": "展望台",
                        },
                    )
                    await service.store.insert_memory(rec)
                    records.append(rec)

                class _GeoSummaryProvider:
                    async def text_chat(self, *args, **kwargs):
                        return SimpleNamespace(
                            completion_text=json.dumps(
                                {
                                    "summary": "压缩摘要：在京都塔展望台的几次轻松聊天回忆。",
                                    "sensitivity": "private",
                                    "memory_tier": "normal",
                                    "open_loops": [],
                                },
                                ensure_ascii=False,
                            )
                        )

                async def _attempts(_ctx):
                    return [{"provider": _GeoSummaryProvider(), "provider_id": "p_geo", "source": "primary"}]

                service._summary_provider_attempts = _attempts  # type: ignore[method-assign]
                groups = service._decay_groups([{"record": r, "score": 0.9} for r in records])
                self.assertEqual(1, len(groups))
                result = await service._summarize_decay_group(groups[0])
                summary_id = str(result.get("summary_id") or "")
                self.assertTrue(summary_id)

                summary_rec = await service.store.get_memory(summary_id)
                assert summary_rec is not None
                meta = summary_rec.metadata
                self.assertEqual("companion_aria", meta.get("role_id"))
                self.assertEqual("world_jp", meta.get("geo_world_id"))
                self.assertEqual("京都", meta.get("geo_city"))
                self.assertEqual("place_kyoto_tower", meta.get("geo_place_id"))
                self.assertEqual("京都塔", meta.get("geo_place_name"))
                self.assertEqual("展望台", meta.get("geo_room_name"))
                self.assertEqual("map_companion", meta.get("source_surface"))
            finally:
                await service.aclose()


if __name__ == "__main__":
    unittest.main()
