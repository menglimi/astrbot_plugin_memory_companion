"""Regression tests ensuring _add_time_window_timeline_slot respects /reset window boundaries."""
from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.time_intent import TimeIntent


class ResetTimelineSlotIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_time_window_timeline_slot_excludes_rows_before_reset(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            svc = MemoryCompanionService(
                context=None,
                config={"retrieval": {"embedding_enabled": False}},
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(svc.close)

            session_id = "qq:FriendMessage:u-reset-slot"
            now = datetime.now(timezone.utc)
            before_ts = (now - timedelta(minutes=20)).isoformat(timespec="seconds")
            reset_at = now - timedelta(minutes=10)
            after_ts = (now - timedelta(minutes=2)).isoformat(timespec="seconds")

            await svc.store.add_timeline_event(
                event_type="user_message",
                session_id=session_id,
                scope="private",
                subject_id="u-reset-slot",
                object_id="b1",
                content="重置前的旧发言不应在时间窗口中复活",
                metadata={"platform": "qq", "owner_bot_id": "b1", "user_id": "u-reset-slot"},
                occurred_at=before_ts,
            )
            await svc.store.add_timeline_event(
                event_type="user_message",
                session_id=session_id,
                scope="private",
                subject_id="u-reset-slot",
                object_id="b1",
                content="重置后的新发言应当正常召回",
                metadata={"platform": "qq", "owner_bot_id": "b1", "user_id": "u-reset-slot"},
                occurred_at=after_ts,
            )

            svc.mark_window_reset(session_id, reset_at=reset_at)
            ctx = SessionContext(
                scope="private",
                platform="qq",
                user_id="u-reset-slot",
                session_id=session_id,
                bot_id="b1",
                message_text="刚才我们聊了什么",
            )
            slot_map: dict[str, list] = {}
            intent = TimeIntent(
                active=True,
                label="最近一小时",
                start_at=(now - timedelta(hours=1)).isoformat(timespec="seconds"),
                end_at=(now + timedelta(minutes=5)).isoformat(timespec="seconds"),
            )
            await svc._add_time_window_timeline_slot(ctx, slot_map, intent)

            contents = [item.memory.content for item in slot_map.get("time_window_timeline") or []]
            self.assertTrue(any("重置后的新发言" in c for c in contents), contents)
            self.assertFalse(any("重置前的旧发言" in c for c in contents), contents)

    async def test_group_time_window_timeline_slot_excludes_rows_before_reset(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            svc = MemoryCompanionService(
                context=None,
                config={"retrieval": {"embedding_enabled": False}},
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(svc.close)

            session_id = "qq:GroupMessage:g-reset-slot"
            now = datetime.now(timezone.utc)
            before_ts = (now - timedelta(minutes=30)).isoformat(timespec="seconds")
            reset_at = now - timedelta(minutes=15)
            after_ts = (now - timedelta(minutes=3)).isoformat(timespec="seconds")

            await svc.store.add_timeline_event(
                event_type="user_message",
                session_id=session_id,
                scope="group",
                subject_id="u1",
                object_id="g-reset-slot",
                content="群聊重置前的旧话题",
                metadata={"platform": "qq", "owner_bot_id": "b1", "group_id": "g-reset-slot"},
                occurred_at=before_ts,
            )
            await svc.store.add_timeline_event(
                event_type="user_message",
                session_id=session_id,
                scope="group",
                subject_id="u1",
                object_id="g-reset-slot",
                content="群聊重置后的新话题",
                metadata={"platform": "qq", "owner_bot_id": "b1", "group_id": "g-reset-slot"},
                occurred_at=after_ts,
            )

            svc.mark_window_reset(session_id, reset_at=reset_at)
            ctx = SessionContext(
                scope="group",
                platform="qq",
                user_id="u1",
                group_id="g-reset-slot",
                session_id=session_id,
                bot_id="b1",
                message_text="刚才群里聊了什么",
            )
            slot_map: dict[str, list] = {}
            intent = TimeIntent(
                active=True,
                label="最近一小时",
                start_at=(now - timedelta(hours=1)).isoformat(timespec="seconds"),
                end_at=(now + timedelta(minutes=5)).isoformat(timespec="seconds"),
            )
            await svc._add_time_window_timeline_slot(ctx, slot_map, intent)

            contents = [item.memory.content for item in slot_map.get("time_window_timeline") or []]
            self.assertTrue(any("群聊重置后的新话题" in c for c in contents), contents)
            self.assertFalse(any("群聊重置前的旧话题" in c for c in contents), contents)


if __name__ == "__main__":
    unittest.main()
