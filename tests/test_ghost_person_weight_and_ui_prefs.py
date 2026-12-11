# -*- coding: utf-8 -*-
"""Regression tests for ghost person-weight prevention, cross-surface fallback,
legacy merge pruning, empty legacy bucket filtering, and extended /ui-preferences persistence.
"""
from __future__ import annotations

import json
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

import astrbot_plugin_memory_companion.page_api as page_api_module  # noqa: E402
from astrbot_plugin_memory_companion.core.config import ConfigView  # noqa: E402
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord  # noqa: E402
from astrbot_plugin_memory_companion.core.store import MemoryStore  # noqa: E402
from astrbot_plugin_memory_companion.page_api import PluginPageApi  # noqa: E402


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.payload = payload
        self.json = payload
        self.status_code = status_code


def _fake_jsonify(payload: dict) -> _FakeResponse:
    return _FakeResponse(payload)


def _record(
    doc_id: str,
    user_id: str,
    content: str,
    *,
    owner_bot_id: str = "bot-main",
    platform: str = "aiocqhttp",
    durability: str = "normal",
) -> MemoryRecord:
    return MemoryRecord(
        id=doc_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id=user_id, name="测试联系人"),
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


class GhostPersonWeightStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)

    def _weight_rows(self, user_id: str | None = None) -> list[dict]:
        with self.store._lock:
            if user_id is None:
                rows = self.store._conn.execute(
                    "SELECT bot_id, platform, user_id, weight, correction, source "
                    "FROM person_weights ORDER BY bot_id, platform, user_id"
                ).fetchall()
            else:
                rows = self.store._conn.execute(
                    "SELECT bot_id, platform, user_id, weight, correction, source "
                    "FROM person_weights WHERE user_id=? ORDER BY bot_id, platform",
                    (user_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def _insert_raw_weight(
        self,
        *,
        bot_id: str,
        platform: str,
        user_id: str,
        weight: int = 0,
        base: float = 0.0,
        correction: int = 0,
        band: str = "stranger",
        source: str = "auto",
    ) -> None:
        now = "2026-01-01T00:00:00+00:00"
        with self.store._lock:
            self.store._conn.execute(
                """
                INSERT INTO person_weights (
                    bot_id, platform, user_id, weight, base, correction,
                    band, source, confidence, components, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.0, '{}', ?, ?)
                """,
                (
                    bot_id,
                    platform,
                    user_id,
                    weight,
                    base,
                    correction,
                    band,
                    source,
                    now,
                    now,
                ),
            )
            self.store._conn.commit()

    async def test_zero_memory_lookup_does_not_insert_ghost_row(self) -> None:
        result = await self.store.person_weight(
            user_id="u-stranger", platform="mobile_bridge", bot_id=""
        )
        self.assertEqual(0, result["weight"])
        self.assertEqual("stranger", result["band"])
        self.assertEqual("auto", result["source"])
        self.assertEqual([], self._weight_rows("u-stranger"))

        # Even if an unrelated emotion_event exists for the same user_id
        # (producing non-zero evidence score while memory_count == 0),
        # 0 memories + 0 weight + 0 correction must never insert a ghost row.
        now_iso = "2026-12-01T00:00:00+00:00"
        with self.store._lock:
            self.store._conn.execute(
                """
                INSERT INTO emotion_events (
                    event_id, revision, event_type, actor_ref, target_ref,
                    intensity, confidence, valence_hint, occurred_at, created_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "ev-1",
                    "praise",
                    json.dumps({"kind": "user", "id": "u-stranger"}),
                    json.dumps({"kind": "bot", "id": "bot-main"}),
                    0.8,
                    0.9,
                    0.9,
                    now_iso,
                    now_iso,
                ),
            )
            self.store._conn.commit()
        after_ev = await self.store.person_weight(
            user_id="u-stranger", platform="mobile_bridge", bot_id=""
        )
        self.assertEqual(0, after_ev["weight"])
        self.assertEqual([], self._weight_rows("u-stranger"))

    async def test_cross_surface_fallback_reads_real_weight_readonly_and_isolates_bots(
        self,
    ) -> None:
        for idx in range(5):
            await self.store.insert_memory(
                _record(
                    f"m-a-{idx}",
                    "u-bridge",
                    f"重要交流记录 {idx}。",
                    owner_bot_id="bot-main",
                    platform="aiocqhttp",
                    durability="pinned" if idx < 2 else "normal",
                )
            )
        await self.store.insert_memory(
            _record(
                "m-b-0",
                "u-bridge",
                "另一通道交流。",
                owner_bot_id="bot-main",
                platform="onebot_qq",
            )
        )
        primary = await self.store.person_weight(
            user_id="u-bridge", platform="aiocqhttp", bot_id="bot-main"
        )
        secondary = await self.store.person_weight(
            user_id="u-bridge", platform="onebot_qq", bot_id="bot-main"
        )
        # aiocqhttp and onebot_qq coalesce into canonical platform "qq" (single row, equal weight).
        self.assertEqual(primary["weight"], secondary["weight"])
        # An unrelated platform family (e.g. telegram) stays isolated with its own lower weight.
        await self.store.insert_memory(
            _record(
                "m-tg-0",
                "u-bridge",
                "跨平台一条记忆。",
                owner_bot_id="bot-main",
                platform="telegram",
            )
        )
        tg_weight = await self.store.person_weight(
            user_id="u-bridge", platform="telegram", bot_id="bot-main"
        )
        self.assertGreater(primary["weight"], tg_weight["weight"])
        before_rows = self._weight_rows("u-bridge")
        self.assertEqual(2, len(before_rows))

        # 1) Empty bot_id + synthetic platform falls back read-only to highest real row
        bridge_read = await self.store.person_weight(
            user_id="u-bridge", platform="android", bot_id=""
        )
        self.assertEqual(primary["weight"], bridge_read["weight"])
        self.assertEqual(primary["band"], bridge_read["band"])
        self.assertEqual(before_rows, self._weight_rows("u-bridge"))

        # 2) Same real bot_id + synthetic platform falls back read-only within that bot
        same_bot_read = await self.store.person_weight(
            user_id="u-bridge", platform="android", bot_id="bot-main"
        )
        self.assertEqual(primary["weight"], same_bot_read["weight"])
        self.assertEqual(before_rows, self._weight_rows("u-bridge"))

        # 3) Different real bot_id remains isolated (weight=0) and writes 0 ghost rows
        other_bot = await self.store.person_weight(
            user_id="u-bridge", platform="aiocqhttp", bot_id="bot-other"
        )
        self.assertEqual(0, other_bot["weight"])
        self.assertEqual("stranger", other_bot["band"])
        self.assertEqual(before_rows, self._weight_rows("u-bridge"))

    async def test_merge_legacy_person_bots_prunes_ghost_rows_without_migrating(
        self,
    ) -> None:
        # Real user on bot-main
        await self.store.insert_memory(
            _record(
                "m-main",
                "u-real",
                "正式机器人记忆。",
                owner_bot_id="bot-main",
                platform="aiocqhttp",
            )
        )
        await self.store.person_weight(
            user_id="u-real", platform="aiocqhttp", bot_id="bot-main"
        )
        # Pre-existing polluted ghost row (bot_id="", platform="android", weight=0)
        self._insert_raw_weight(
            bot_id="",
            platform="android",
            user_id="u-real",
            weight=0,
            correction=0,
            source="auto",
        )
        # Real legacy row with an actual memory
        await self.store.insert_memory(
            _record(
                "m-leg",
                "u-legacy",
                "历史未归属真实记忆。",
                owner_bot_id="",
                platform="qq",
            )
        )
        await self.store.person_weight(user_id="u-legacy", platform="qq", bot_id="")
        # Manual-override legacy row with 0 memories (must NOT be pruned as ghost!)
        self._insert_raw_weight(
            bot_id="self",
            platform="qq",
            user_id="u-manual",
            weight=0,
            correction=-5,
            source="user",
        )

        preview = await self.store.merge_legacy_person_bots(
            target_bot_id="bot-main", source_bot_ids=["", "self"], dry_run=True
        )
        self.assertTrue(preview["dry_run"])
        self.assertEqual(1, preview["pruned_ghost_rows"])
        self.assertEqual(2, preview["will_move_new"])
        self.assertEqual(0, preview["will_merge_existing"])
        self.assertEqual(3, preview["affected_weight_rows"])
        self.assertEqual(1, preview["affected_memories"])

        applied = await self.store.merge_legacy_person_bots(
            target_bot_id="bot-main", source_bot_ids=["", "self"], dry_run=False
        )
        self.assertFalse(applied["dry_run"])
        self.assertEqual(1, applied["pruned_ghost_rows"])
        self.assertEqual(2, applied["moved_weight_rows"])
        self.assertEqual(0, applied["merged_weight_rows"])
        self.assertEqual(1, applied["updated_memories"])

        # Ghost (platform='android', weight=0) must be DELETED, never moved to bot-main!
        rows = self._weight_rows()
        keys = {(r["bot_id"], r["platform"], r["user_id"]) for r in rows}
        self.assertNotIn(("", "android", "u-real"), keys)
        self.assertNotIn(("bot-main", "android", "u-real"), keys)
        self.assertIn(("bot-main", "qq", "u-real"), keys)
        self.assertIn(("bot-main", "qq", "u-legacy"), keys)
        self.assertIn(("bot-main", "qq", "u-manual"), keys)

    async def test_prune_ghost_person_weights_idempotent_and_list_cards_self_heals(
        self,
    ) -> None:
        # 1) Ghost row (0 memory, 0 weight, 0 correction, auto) -> should be pruned
        self._insert_raw_weight(
            bot_id="", platform="android", user_id="u-ghost", weight=0, correction=0, source="auto"
        )
        # 2) Row with weight > 0 (0 memories) -> preserved
        self._insert_raw_weight(
            bot_id="bot-main", platform="qq", user_id="u-weighted", weight=12, correction=0, source="auto"
        )
        # 3) Row with correction != 0 (0 memories, 0 weight) -> preserved
        self._insert_raw_weight(
            bot_id="bot-main", platform="qq", user_id="u-corr", weight=0, correction=-3, source="auto"
        )
        # 4) Row with source='user' (0 memories, 0 weight, 0 correction) -> preserved
        self._insert_raw_weight(
            bot_id="bot-main", platform="qq", user_id="u-manual", weight=0, correction=0, source="user"
        )
        # 5) Row with memory_count > 0 (0 weight, 0 correction, auto) -> preserved
        await self.store.insert_memory(
            _record("m-keep", "u-has-mem", "有效记忆。", owner_bot_id="bot-main", platform="qq")
        )
        self._insert_raw_weight(
            bot_id="bot-main", platform="qq", user_id="u-has-mem", weight=0, correction=0, source="auto"
        )

        dry = await self.store.prune_ghost_person_weights(dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(1, dry["pruned_ghost_rows"])
        self.assertEqual(1, dry["affected_people"])

        first = await self.store.prune_ghost_person_weights(dry_run=False)
        self.assertFalse(first["dry_run"])
        self.assertEqual(1, first["pruned_ghost_rows"])
        second = await self.store.prune_ghost_person_weights(dry_run=False)
        self.assertEqual(0, second["pruned_ghost_rows"])

        remaining_users = {r["user_id"] for r in self._weight_rows()}
        self.assertEqual({"u-weighted", "u-corr", "u-manual", "u-has-mem"}, remaining_users)

        # Re-inject a ghost row and confirm list_person_cards self-heals without showing empty legacy bucket
        self._insert_raw_weight(
            bot_id="", platform="android", user_id="u-ghost-2", weight=0, correction=0, source="auto"
        )
        listed = await self.store.list_person_cards()
        self.assertNotIn("u-ghost-2", {it["user_id"] for it in listed["items"]})
        self.assertNotIn("", {b["bot_id"] for b in listed["bots"]})
        self.assertEqual([], self._weight_rows("u-ghost-2"))

    async def test_prune_ghost_person_weights_uses_run_sync_or_recoverable_op(self) -> None:
        import inspect

        src = inspect.getsource(MemoryStore.prune_ghost_person_weights)
        self.assertNotIn("asyncio.to_thread", src)
        self.assertIn("_run_sync", src)
        self.assertIn("_run_recoverable_database_operation", src)

        # 1. Without _run_sync (standalone), routes through _run_recoverable_database_operation
        called_recoverable = []
        run_sync = self.store._run_sync

        async def _spy_recoverable(fn, *args, **kwargs):
            called_recoverable.append((fn, args, kwargs))
            return await run_sync(fn, *args, **kwargs)

        with (
            patch.object(self.store, "_run_sync", None, create=True),
            patch.object(self.store, "_run_recoverable_database_operation", side_effect=_spy_recoverable),
        ):
            res = await self.store.prune_ghost_person_weights(bot_ids=["bot-main"], dry_run=True)
        self.assertTrue(res["ok"])
        self.assertEqual(1, len(called_recoverable))
        self.assertEqual(self.store._prune_ghost_person_weights_sync, called_recoverable[0][0])

        # 2. When _run_sync barrier exists (e.g. merged with #200), prefers _run_sync
        called_run_sync = []

        async def _spy_run_sync(fn, *args, **kwargs):
            called_run_sync.append((fn, args, kwargs))
            return fn(*args, **kwargs)

        self.store._run_sync = _spy_run_sync
        try:
            res2 = await self.store.prune_ghost_person_weights(dry_run=True)
        finally:
            delattr(self.store, "_run_sync")
        self.assertTrue(res2["ok"])
        self.assertEqual(1, len(called_run_sync))
        self.assertEqual(self.store._prune_ghost_person_weights_sync, called_run_sync[0][0])


class UiPreferencesExtendedValidationTests(unittest.IsolatedAsyncioTestCase):
    def _build_api(self, tmp_dir: Path) -> PluginPageApi:
        plugin = types.SimpleNamespace(
            service=types.SimpleNamespace(
                config=ConfigView({"appearance": {"ui_style": "控制台", "theme": "月白"}}),
                data_dir=tmp_dir,
            )
        )
        return PluginPageApi(plugin)

    def test_decorate_people_bots_omits_zero_person_legacy_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            api = self._build_api(Path(tmp))
            decorated = api._decorate_people_bots(
                [
                    {"bot_id": "bot-main", "people": 3},
                    {"bot_id": "", "people": 0},
                    {"bot_id": "self", "people": 0},
                    {"bot_id": "self", "people": 2},
                ]
            )
            self.assertEqual(
                [("bot-main", 3), ("self", 2)],
                [(item["bot_id"], item["people"]) for item in decorated],
            )

    async def test_ui_preferences_defaults_save_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            api = self._build_api(tmp_path)
            with patch.object(page_api_module, "jsonify", _fake_jsonify):
                initial = await api.ui_preferences()
                self.assertEqual(200, initial.status_code)
                self.assertFalse(initial.payload["readiness_bar_dismissed"])
                self.assertFalse(initial.payload["tour_seen"])
                self.assertEqual("", initial.payload["atlas_star_colorway"])

                # Save all three new fields together
                with patch.object(
                    api,
                    "_json",
                    AsyncMock(
                        return_value={
                            "readiness_bar_dismissed": True,
                            "tour_seen": True,
                            "atlas_star_colorway": "observatory",
                        }
                    ),
                ):
                    saved = await api.ui_preferences_save()
                self.assertEqual(200, saved.status_code)
                self.assertTrue(saved.payload["readiness_bar_dismissed"])
                self.assertTrue(saved.payload["tour_seen"])
                self.assertEqual("observatory", saved.payload["atlas_star_colorway"])

                persisted_file = json.loads(
                    (tmp_path / "ui_preferences.json").read_text(encoding="utf-8")
                )
                self.assertTrue(persisted_file["readiness_bar_dismissed"])
                self.assertTrue(persisted_file["tour_seen"])
                self.assertEqual("observatory", persisted_file["atlas_star_colorway"])

                fetched = await api.ui_preferences()
                self.assertEqual(200, fetched.status_code)
                self.assertTrue(fetched.payload["readiness_bar_dismissed"])
                self.assertTrue(fetched.payload["tour_seen"])
                self.assertEqual("observatory", fetched.payload["atlas_star_colorway"])

                # Validate every allowed atlas colorway plus empty reset
                for colorway in (
                    "archival_ivory",
                    "spectrum",
                    "obsidian_gold",
                    "classic",
                    "OBSERVATORY",
                    "",
                ):
                    with patch.object(
                        api,
                        "_json",
                        AsyncMock(return_value={"atlas_star_colorway": colorway}),
                    ):
                        res = await api.ui_preferences_save()
                    self.assertEqual(200, res.status_code, f"colorway={colorway!r}")
                    self.assertEqual(colorway.lower(), res.payload["atlas_star_colorway"])

                # Restore readiness_bar_dismissed to False
                with patch.object(
                    api,
                    "_json",
                    AsyncMock(return_value={"readiness_bar_dismissed": False}),
                ):
                    restored = await api.ui_preferences_save()
                self.assertEqual(200, restored.status_code)
                self.assertFalse(restored.payload["readiness_bar_dismissed"])
                self.assertTrue(restored.payload["tour_seen"])

                # Reject invalid types / unknown colorways / empty payload with HTTP 400
                for bad_payload in (
                    {"readiness_bar_dismissed": "true"},
                    {"tour_seen": 1},
                    {"atlas_star_colorway": "neon_unknown"},
                    {"atlas_star_colorway": 42},
                    {},
                ):
                    with patch.object(api, "_json", AsyncMock(return_value=bad_payload)):
                        bad = await api.ui_preferences_save()
                    self.assertEqual(400, bad.status_code, f"payload={bad_payload!r}")


if __name__ == "__main__":
    unittest.main()
