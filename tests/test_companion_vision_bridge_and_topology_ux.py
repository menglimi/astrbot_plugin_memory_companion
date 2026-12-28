from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import types
import unittest

from core.companion_linkage import CompanionMemoryLinkage
from core.companion_vision_bridge import (
    attach_companion_vision_listener,
    detach_companion_vision_listener,
    ingest_companion_vision_caption_ready,
    sync_companion_v2_hash_only_observations,
)
from core.config import ConfigView
from core.image_memory import (
    COMPANION_V2_IMAGE_OBSERVATIONS_KEY,
    compute_dhash64,
    compute_sha256_hex,
    current_photo_terms,
    extract_companion_v2_image_observations,
    extract_companion_v2_probe_hashes,
    extract_inbound_image_captions,
    extract_inbound_image_entries,
    recall_visual_memories,
    record_image_observation,
)
from core.models import SessionContext
from core.panel_topology_api import build_short_term_topology_snapshot
from core.store import MemoryStore


def _make_sample_png_bytes(seed: int = 1) -> bytes:
    """Create a small deterministic PNG image via Pillow (or fallback bytes if Pillow missing)."""
    try:
        from PIL import Image
        import io

        img = Image.new("RGB", (16, 16))
        px = img.load()
        for y in range(16):
            for x in range(16):
                px[x, y] = ((x * 13 + seed * 29) % 256, (y * 17 + seed * 7) % 256, ((x + y) * 11) % 256)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return f"fake-png-payload-{seed}".encode("utf-8") * 16


class _DummyPart:
    def __init__(self, text: str) -> None:
        self.text = text


class _DummyReq:
    def __init__(self, extra_parts=None, image_urls=None) -> None:
        self.extra_user_content_parts = list(extra_parts or ())
        self.image_urls = list(image_urls or ())
        self.system_prompt = "BASE_SYSTEM_PROMPT"


class _DummyEvent:
    def __init__(self, extra=None, messages=None) -> None:
        self.extra = dict(extra or {})
        self.message_obj = types.SimpleNamespace(message=list(messages or ()), raw_message=None)

    def get_messages(self):
        return list(self.message_obj.message)


class _DummyExtensionBus:
    """Matches real ``CompanionExtensionBus.subscribe_event/unsubscribe_event`` signature."""

    def __init__(self) -> None:
        self.handlers: dict[str, list] = {}
        self.subscriber_ids: list[str | None] = []

    def subscribe_event(self, topic: str, callback, *, subscriber_id=None, is_active=None):
        self.handlers.setdefault(topic, []).append(callback)
        self.subscriber_ids.append(subscriber_id)
        return f"tok:{topic}:{len(self.handlers[topic])}"

    def unsubscribe_event(self, token: str) -> bool:
        parts = str(token).split(":")
        if len(parts) >= 2 and parts[1] in self.handlers:
            self.handlers[parts[1]].clear()
            return True
        return False

    async def emit(self, event_name: str, payload):
        for cb in list(self.handlers.get(event_name, ())):
            res = cb(payload)
            if asyncio.iscoroutine(res):
                await res


class _DummyRegistry:
    def __init__(self, bus=None) -> None:
        self.extension_bus = bus
        self.registered = {}

    def register(self, provider_id: str, **kwargs) -> str:
        reg_id = f"reg-{provider_id}"
        self.registered[reg_id] = kwargs
        return reg_id

    def unregister(self, reg_id: str) -> None:
        self.registered.pop(reg_id, None)


class CompanionVisionBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = MemoryStore(str(self.tmp_path / "memory.db"))
        self.store.initialize()

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_v2_observations_preferred_and_standalone_fallback_preserved(self) -> None:
        png_bytes = _make_sample_png_bytes(3)
        thumb_file = self.tmp_path / "cat_thumb.png"
        thumb_file.write_bytes(png_bytes)
        expected_sha = compute_sha256_hex(png_bytes)

        # 1. Companion V2 observation present -> preferred over <image_caption>, stickers ignored
        event = _DummyEvent(
            extra={
                COMPANION_V2_IMAGE_OBSERVATIONS_KEY: [
                    {
                        "sha256": expected_sha,
                        "caption": "一只趴在书桌旁晒太阳的橘猫",
                        "caption_status": "ready",
                        "thumb_path": str(thumb_file),
                        "is_sticker": False,
                        "message_id": "m-1",
                    },
                    {
                        "sha256": "deadbeef" * 8,
                        "caption": "搞笑猫猫表情包",
                        "caption_status": "ready",
                        "is_sticker": True,
                        "message_id": "m-2",
                    },
                    {
                        "sha256": "11112222" * 8,
                        "caption": "尚未完成的占位描述",
                        "caption_status": "pending",
                        "is_sticker": False,
                    },
                ]
            }
        )
        req = _DummyReq(extra_parts=[_DummyPart("<image_caption>旧宿主描述</image_caption>")])

        obs = extract_companion_v2_image_observations(event=event, req=req)
        self.assertEqual(len(obs), 2)
        self.assertEqual(obs[0].caption, "一只趴在书桌旁晒太阳的橘猫")
        self.assertEqual(obs[1].caption, "")  # pending status does not leak caption

        terms = current_photo_terms(event, req)
        self.assertEqual(terms, ["一只趴在书桌旁晒太阳的橘猫"])

        entries = extract_inbound_image_entries(event=event, req=req)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][0], png_bytes)
        self.assertEqual(entries[0][1], "一只趴在书桌旁晒太阳的橘猫")

        # 2. All-sticker Companion V2 observations -> returns empty photo terms
        sticker_event = _DummyEvent(
            extra={
                COMPANION_V2_IMAGE_OBSERVATIONS_KEY: [
                    {"sha256": "abcd" * 16, "caption": "贴纸", "caption_status": "ready", "is_sticker": True}
                ]
            }
        )
        self.assertEqual(current_photo_terms(sticker_event, req), [])

        # 3. Standalone (no _companion_v2_image_observations) -> falls back cleanly to <image_caption>
        standalone_event = _DummyEvent(messages=[{"type": "image", "data": {"sub_type": "0"}}])
        standalone_terms = current_photo_terms(standalone_event, req)
        self.assertEqual(standalone_terms, ["旧宿主描述"])
        self.assertEqual(extract_inbound_image_captions(event=standalone_event, req=req), ["旧宿主描述"])

    async def test_hash_only_v2_observation_sync_and_recall(self) -> None:
        ctx = SessionContext(
            session_id="qq:FriendMessage:10001",
            scope="private",
            platform="aiocqhttp",
            user_id="10001",
            bot_id="bot-real-1",
            persona_id="persona_a",
        )
        png_bytes = _make_sample_png_bytes(7)
        sha = compute_sha256_hex(png_bytes)
        dhash = compute_dhash64(png_bytes) or "a1b2c3d4e5f60718"

        # Hash-only event (thumb_path absent)
        scheduled: list[tuple[str, str]] = []
        fake_service = types.SimpleNamespace(
            store=self.store,
            _visual_embedding_space=lambda: "test-space",
            _lookup_cached_text_embedding=lambda _text: None,
            _schedule_image_asset_embedding=lambda _ctx, asset_id="", caption="": scheduled.append((asset_id, caption)),
        )
        event = _DummyEvent(
            extra={
                COMPANION_V2_IMAGE_OBSERVATIONS_KEY: [
                    {
                        "sha256": sha,
                        "dhash64": dhash,
                        "caption": "桌上的抹茶千层蛋糕",
                        "caption_status": "ready",
                        "is_sticker": False,
                    }
                ]
            }
        )
        saved = await sync_companion_v2_hash_only_observations(fake_service, ctx, event=event)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["caption"], "桌上的抹茶千层蛋糕")
        self.assertEqual(len(scheduled), 1)

        # Later turn recalls strictly via probe_digests without loading raw image bytes
        probes = extract_companion_v2_probe_hashes(event=event)
        self.assertEqual(probes, [(sha, dhash)])
        matches, _ms = await recall_visual_memories(
            self.store,
            ctx=ctx,
            probe_digests=probes,
        )
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].caption, "桌上的抹茶千层蛋糕")
        self.assertEqual(matches[0].match_kind, "exact_sha256")

    async def test_cep_v2_vision_caption_ready_listener_and_scope_isolation(self) -> None:
        bus = _DummyExtensionBus()
        registry = _DummyRegistry(bus=bus)
        scheduled: list[tuple[str, str]] = []
        service = types.SimpleNamespace(
            store=self.store,
            config=ConfigView({}),
            _visual_embedding_space=lambda: "test-space",
            _lookup_cached_text_embedding=lambda _text: None,
            _schedule_image_asset_embedding=lambda _ctx, asset_id="", caption="": scheduled.append((asset_id, caption)),
        )
        context = types.SimpleNamespace(_private_companion_memory_providers=registry)
        plugin = types.SimpleNamespace(context=context, service=service)
        linkage = CompanionMemoryLinkage(plugin)

        self.assertTrue(linkage.register())
        self.assertEqual(len(bus.handlers.get("vision.caption.ready", ())), 1)

        # Emit CEP v2 vision.caption.ready for private chat
        sha_priv = "ab" * 32
        await bus.emit(
            "vision.caption.ready",
            {
                "sha256": sha_priv,
                "dhash64": "0123456789abcdef",
                "caption": "海边日落时分的粉色晚霞",
                "caption_status": "ready",
                "scope": "private",
                "session_id": "qq:FriendMessage:20001",
                "user_id": "20001",
                "owner_bot_id": "bot-real-1",
                "persona_id": "persona_a",
                "platform": "aiocqhttp",
                "is_sticker": False,
            },
        )
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][1], "海边日落时分的粉色晚霞")

        # Private chat can recall it
        priv_ctx = SessionContext(
            session_id="qq:FriendMessage:20001",
            scope="private",
            platform="aiocqhttp",
            user_id="20001",
            bot_id="bot-real-1",
            persona_id="persona_a",
        )
        matches, _ = await recall_visual_memories(self.store, ctx=priv_ctx, probe_digests=[(sha_priv, "0123456789abcdef")])
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].caption, "海边日落时分的粉色晚霞")

        # Group chat MUST NOT see private visual asset (ScopeEnvelope isolation)
        grp_ctx = SessionContext(
            session_id="qq:GroupMessage:99901",
            scope="group",
            platform="aiocqhttp",
            user_id="20001",
            group_id="99901",
            bot_id="bot-real-1",
            persona_id="persona_a",
        )
        grp_matches, _ = await recall_visual_memories(self.store, ctx=grp_ctx, probe_digests=[(sha_priv, "0123456789abcdef")])
        self.assertEqual(grp_matches, [])

        # Unscoped or sticker payloads rejected safely
        self.assertIsNone(await ingest_companion_vision_caption_ready(self.store, {"sha256": "cd" * 32, "caption": "无归属"}))
        self.assertIsNone(
            await ingest_companion_vision_caption_ready(
                self.store,
                {
                    "sha256": "ef" * 32,
                    "caption": "贴纸",
                    "is_sticker": True,
                    "scope": "private",
                    "session_id": "qq:FriendMessage:20001",
                    "user_id": "20001",
                },
            )
        )

        # Nested CEP v2 payloads (`data.context.scope`) MUST be parsed both when body["scope"]
        # is omitted and when body["scope"] is a string (no operator-precedence drop).
        sha_nested_omitted = "11" * 32
        nested_res_1 = await ingest_companion_vision_caption_ready(
            self.store,
            {
                "data": {
                    "sha256": sha_nested_omitted,
                    "dhash64": "fedcba9876543210",
                    "caption": "嵌套事件里的东京塔夜景",
                    "caption_status": "ready",
                    "context": {
                        "scope": {
                            "kind": "private",
                            "session_id": "qq:FriendMessage:20001",
                            "platform": "aiocqhttp",
                            "account_id": "bot-real-1",
                            "persona_id": "persona_a",
                        },
                        "user": {"id": "20001"},
                    },
                }
            },
            service=service,
        )
        self.assertIsNotNone(nested_res_1)
        nested_matches_1, _ = await recall_visual_memories(
            self.store, ctx=priv_ctx, probe_digests=[(sha_nested_omitted, "fedcba9876543210")]
        )
        self.assertEqual(len(nested_matches_1), 1)
        self.assertEqual(nested_matches_1[0].caption, "嵌套事件里的东京塔夜景")

        sha_nested_str = "22" * 32
        nested_res_2 = await ingest_companion_vision_caption_ready(
            self.store,
            {
                "data": {
                    "scope": "private",
                    "sha256": sha_nested_str,
                    "dhash64": "1122334455667788",
                    "caption": "带字符串 scope 的嵌套事件咖啡杯",
                    "caption_status": "ready",
                    "context": {
                        "scope": {
                            "kind": "private",
                            "session_id": "qq:FriendMessage:20001",
                            "platform": "aiocqhttp",
                            "account_id": "bot-real-1",
                            "persona_id": "persona_a",
                        },
                        "user": {"id": "20001"},
                    },
                }
            },
            service=service,
        )
        self.assertIsNotNone(nested_res_2)
        nested_matches_2, _ = await recall_visual_memories(
            self.store, ctx=priv_ctx, probe_digests=[(sha_nested_str, "1122334455667788")]
        )
        self.assertEqual(len(nested_matches_2), 1)
        self.assertEqual(nested_matches_2[0].caption, "带字符串 scope 的嵌套事件咖啡杯")

        # Unregister detaches listener cleanly
        linkage.unregister()
        self.assertEqual(len(bus.handlers.get("vision.caption.ready", ())), 0)

    def test_topology_short_term_snapshot_reflects_config_and_linkage(self) -> None:
        cfg = ConfigView(
            {
                "conversation_memory_advanced": {
                    "cross_window_recent_continuity_enabled": True,
                    "cross_window_recent_minutes": 45,
                    "cross_window_recent_event_limit": 20,
                    "cross_window_group_to_private_enabled": True,
                    "cross_window_group_to_group_enabled": False,
                    "trusted_group_recent_private_mode": "summary_only",
                    "trusted_group_recent_private_owner_only": False,
                    "trusted_group_recent_private_redact": True,
                },
                "private_companion_bridge": {
                    "enabled": True,
                    "dedupe_prompt_context": True,
                },
            }
        )
        fake_linkage = types.SimpleNamespace(
            status=lambda: {"registered": True, "handles_model_memory": True}
        )
        plugin = types.SimpleNamespace(
            service=types.SimpleNamespace(config=cfg, _companion_linkage=fake_linkage),
            companion_linkage=fake_linkage,
        )
        snap = build_short_term_topology_snapshot(plugin)
        self.assertTrue(snap["cross_window_recent_continuity_enabled"])
        self.assertEqual(snap["cross_window_recent_minutes"], 45)
        self.assertEqual(snap["cross_window_recent_event_limit"], 20)
        self.assertEqual(snap["trusted_group_recent_private_mode"], "summary_only")
        self.assertFalse(snap["trusted_group_recent_private_owner_only"])
        self.assertTrue(snap["trusted_group_recent_private_redact"])
        self.assertTrue(snap["companion_v2_linked"])
        self.assertEqual(snap["companion_v2_dedup_strategy"], "coverage_negotiated")
        self.assertIn("我会永远陪着你", snap["roles"]["companion"])
        self.assertIn("我会牢牢记住你", snap["roles"]["memory"])

        # Canonical defaults match _conf_schema.json (120 min, 6 events, g2g=True) when omitted
        default_plugin = types.SimpleNamespace(
            service=types.SimpleNamespace(config=ConfigView({}), _companion_linkage=None),
            companion_linkage=None,
        )
        default_snap = build_short_term_topology_snapshot(default_plugin)
        self.assertEqual(default_snap["cross_window_recent_minutes"], 120)
        self.assertEqual(default_snap["cross_window_recent_event_limit"], 6)
        self.assertTrue(default_snap["cross_window_group_to_group_enabled"])

    def test_laya_gate_status_snapshot_exposes_all_decision_knobs(self) -> None:
        from core.recall_gate import build_laya_gate_status_snapshot

        cfg = ConfigView(
            {
                "recall_gate": {"mode": "laya_only", "timeout_seconds": 1.5},
                "memory_capture": {"write_gate_engine": "auto_jev", "write_gate_async_timeout_seconds": 4.0},
                "private_companion_bridge": {"enable_p5_b1_recall_gate": True, "enable_p5_b1_bridge_gate": True},
                "memory_summary": {"worthiness_gate_enabled": True},
                "retrieval": {"temporal_llm_fallback_enabled": True},
            }
        )
        snap = build_laya_gate_status_snapshot(cfg)
        self.assertEqual(snap["recall_gate_mode"], "laya_only")
        self.assertEqual(snap["recall_gate_timeout_seconds"], 1.5)
        self.assertEqual(snap["write_gate_engine"], "auto_jev")
        self.assertTrue(snap["enable_p5_b1_recall_gate"])
        self.assertTrue(snap["enable_p5_b1_bridge_gate"])
        self.assertTrue(snap["summary_worthiness_gate_enabled"])
        self.assertTrue(snap["temporal_llm_fallback_enabled"])


if __name__ == "__main__":
    unittest.main()
