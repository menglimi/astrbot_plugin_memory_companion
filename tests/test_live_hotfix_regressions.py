"""Focused regression tests for the production live hotfix (P1-1, P1-3, P1-5)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import importlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfoNotFoundError

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core import local_time
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService


class LiveHotfixRegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_service(self, config: dict | None = None) -> MemoryCompanionService:
        return MemoryCompanionService(
            context=None,
            config=config or {},
            plugin_root=ROOT,
            data_dir=self.tmp_dir / "svc",
        )

    async def test_p1_1_summary_recovery_onebot_aliases_casefold_and_umo_reconcile(self) -> None:
        service = self._make_service()
        try:
            base_identity = {
                "owner_bot_id": "b1",
                "persona_id": "persona-1",
                "participant_user_id": "1538054427",
            }
            # Mixed OneBot aliases + case variants must unify cleanly to aiocqhttp.
            for alias in ("onebot_qq", "OneBot_QQ", "onebot11", "napcat_qq", "llonebot", "lagrange"):
                with self.subTest(alias=alias):
                    events = [
                        {
                            "session_id": f"{alias}:FriendMessage:1538054427",
                            "scope": "private",
                            "event_type": "user_message",
                            "subject_id": "1538054427",
                            "object_id": "1538054427",
                            "metadata": {**base_identity, "platform": alias},
                        },
                        {
                            "session_id": f"{alias}:FriendMessage:1538054427",
                            "scope": "private",
                            "event_type": "bot_response",
                            "subject_id": "b1",
                            "object_id": "1538054427",
                            "metadata": {**base_identity, "platform": "Aiocqhttp"},
                        },
                    ]
                    ctx, reason = service._summary_context_from_sources(
                        f"{alias}:FriendMessage:1538054427",
                        "private",
                        {**base_identity, "platform": alias},
                        events,
                    )
                    self.assertEqual("", reason)
                    self.assertIsNotNone(ctx)
                    assert ctx is not None
                    self.assertEqual("aiocqhttp", ctx.platform)

            # Casefold non-OneBot platforms: Telegram vs telegram must NOT conflict.
            tg_events = [
                {
                    "session_id": "telegram:FriendMessage:u9",
                    "scope": "private",
                    "event_type": "user_message",
                    "subject_id": "u9",
                    "object_id": "u9",
                    "metadata": {
                        "platform": "Telegram",
                        "owner_bot_id": "b1",
                        "persona_id": "p1",
                        "participant_user_id": "u9",
                    },
                },
                {
                    "session_id": "telegram:FriendMessage:u9",
                    "scope": "private",
                    "event_type": "bot_response",
                    "subject_id": "b1",
                    "object_id": "u9",
                    "metadata": {
                        "platform": "telegram",
                        "owner_bot_id": "b1",
                        "persona_id": "p1",
                        "participant_user_id": "u9",
                    },
                },
            ]
            ctx_tg, reason_tg = service._summary_context_from_sources(
                "telegram:FriendMessage:u9", "private", {}, tg_events
            )
            self.assertEqual("", reason_tg)
            self.assertIsNotNone(ctx_tg)
            assert ctx_tg is not None
            self.assertEqual("telegram", ctx_tg.platform)

            # Custom adapter UMO `<adapter>:FriendMessage:<id>` mixing `<adapter>` and `aiocqhttp` reconciles.
            custom_events = [
                {
                    "session_id": "my_qq_adapter:FriendMessage:1538054427",
                    "scope": "private",
                    "event_type": "user_message",
                    "subject_id": "1538054427",
                    "object_id": "1538054427",
                    "metadata": {**base_identity, "platform": "my_qq_adapter"},
                },
                {
                    "session_id": "my_qq_adapter:FriendMessage:1538054427",
                    "scope": "private",
                    "event_type": "bot_response",
                    "subject_id": "b1",
                    "object_id": "1538054427",
                    "metadata": {**base_identity, "platform": "aiocqhttp"},
                },
            ]
            ctx_custom, reason_custom = service._summary_context_from_sources(
                "my_qq_adapter:FriendMessage:1538054427", "private", {}, custom_events
            )
            self.assertEqual("", reason_custom)
            self.assertIsNotNone(ctx_custom)
            assert ctx_custom is not None
            self.assertEqual("aiocqhttp", ctx_custom.platform)

            # Genuine cross-platform conflict (telegram vs discord) is still rejected.
            bad_events = [
                {
                    "session_id": "telegram:FriendMessage:u9",
                    "scope": "private",
                    "event_type": "user_message",
                    "subject_id": "u9",
                    "object_id": "u9",
                    "metadata": {
                        "platform": "telegram",
                        "owner_bot_id": "b1",
                        "persona_id": "p1",
                        "participant_user_id": "u9",
                    },
                },
                {
                    "session_id": "telegram:FriendMessage:u9",
                    "scope": "private",
                    "event_type": "bot_response",
                    "subject_id": "b1",
                    "object_id": "u9",
                    "metadata": {
                        "platform": "discord",
                        "owner_bot_id": "b1",
                        "persona_id": "p1",
                        "participant_user_id": "u9",
                    },
                },
            ]
            ctx_bad, reason_bad = service._summary_context_from_sources(
                "telegram:FriendMessage:u9", "private", {}, bad_events
            )
            self.assertIsNone(ctx_bad)
            self.assertEqual("platform_conflict", reason_bad)
        finally:
            await service.aclose()

    async def test_p1_1_unassigned_capture_disabled_window_enters_backoff(self) -> None:
        service = self._make_service(
            {
                "memory_summary": {
                    "enabled": True,
                    "recovery_enabled": True,
                    "recovery_startup_delay_seconds": 0,
                    "recovery_poll_interval_seconds": 5,
                    "recovery_disabled_retry_seconds": 3600,
                }
            }
        )
        try:
            window_calls = 0
            rounds = 0

            async def _fake_sessions(**_kw):
                return [{"session_id": "onebot_qq:FriendMessage:u42", "scope": "private"}]

            async def _fake_window(**_kw):
                nonlocal window_calls
                window_calls += 1
                return {
                    "rows": [
                        {
                            "id": "e1",
                            "session_id": "onebot_qq:FriendMessage:u42",
                            "scope": "private",
                            "event_type": "user_message",
                            "subject_id": "u42",
                            "object_id": "u42",
                            "metadata": {
                                "platform": "onebot_qq",
                                "owner_bot_id": "b1",
                                "persona_id": "p1",
                                "participant_user_id": "u42",
                            },
                        }
                    ]
                }

            async def _fake_sleep(_seconds: float) -> None:
                nonlocal rounds
                rounds += 1
                if rounds >= 3:
                    service._closing = True

            service.store.summary_recovery_sessions = _fake_sessions  # type: ignore[method-assign]
            service.store.summary_budget_available = AsyncMock(return_value=True)  # type: ignore[method-assign]
            service.store.next_summary_batch = AsyncMock(return_value=None)  # type: ignore[method-assign]
            service.store.unsummarized_timeline_window = _fake_window  # type: ignore[method-assign]
            service._summary_window_ready = lambda *_a, **_k: True  # type: ignore[method-assign]
            service._scope_feature_enabled = lambda *_a, **_k: False  # type: ignore[method-assign]
            service.recover_transient_quarantined_batches = AsyncMock(return_value=0)  # type: ignore[method-assign]

            with patch("astrbot_plugin_memory_companion.core.service.asyncio.sleep", side_effect=_fake_sleep):
                await service._summary_recovery_loop()

            # Window was inspected only once across 3 poll rounds thanks to unassigned_retry_at backoff.
            self.assertEqual(1, window_calls)
            self.assertEqual(3, rounds)
        finally:
            await service.aclose()

    async def test_p1_3_bridge_record_persona_life_and_proactive_absorb_role_id_and_extra_kwargs(
        self,
    ) -> None:
        recorded: list[dict] = []

        class _FakePlugin:
            async def record_external_event(self, **kwargs):
                recorded.append(kwargs)
                return f"mem-{len(recorded)}"

        bridge = MemoryCompanionBridge(_FakePlugin())

        mid1 = await bridge.record_persona_life(
            content="今天在咖啡馆画画",
            role_id="role-laya",
            owner_bot_id="b1",
            persona_id="p1",
            location_name="星辰咖啡馆",
            mood_intensity=0.8,
            unused_none=None,
        )
        self.assertEqual("mem-1", mid1)
        meta1 = recorded[0]["metadata"]
        self.assertEqual("role-laya", meta1["role_id"])
        self.assertEqual("b1", meta1["owner_bot_id"])
        self.assertEqual("p1", meta1["persona_id"])
        self.assertEqual("星辰咖啡馆", meta1["location_name"])
        self.assertEqual(0.8, meta1["mood_intensity"])
        self.assertNotIn("unused_none", meta1)

        mid2 = await bridge.record_proactive_message(
            content="晚上好呀，今天过得怎么样？",
            session_id="onebot_qq:FriendMessage:u100",
            platform="onebot_qq",
            scope="private",
            role_id="role-laya",
            user_id="u100",
            owner_bot_id="b1",
            trigger_kind="evening_checkin",
        )
        self.assertEqual("mem-2", mid2)
        meta2 = recorded[1]["metadata"]
        self.assertEqual("role-laya", meta2["role_id"])
        self.assertEqual("evening_checkin", meta2["trigger_kind"])
        self.assertEqual("u100", meta2["user_id"])

    def test_p1_5_local_time_import_falls_back_to_utc_plus_8_without_tzdata(self) -> None:
        # Simulate bare Windows environment missing tzdata where ZoneInfo raises ZoneInfoNotFoundError.
        with patch("zoneinfo.ZoneInfo", side_effect=ZoneInfoNotFoundError("Asia/Shanghai")):
            reloaded = importlib.reload(local_time)
            try:
                tz = reloaded.local_tz()
                now = reloaded.local_now()
                self.assertIsInstance(now, datetime)
                self.assertEqual(timedelta(hours=8), tz.utcoffset(now))
                self.assertEqual(timedelta(hours=8), now.utcoffset())
                self.assertEqual("Asia/Shanghai", reloaded.timezone_name())
            finally:
                pass
        # Reload normally so subsequent tests in the same process keep the standard ZoneInfo object.
        importlib.reload(local_time)


if __name__ == "__main__":
    unittest.main()
