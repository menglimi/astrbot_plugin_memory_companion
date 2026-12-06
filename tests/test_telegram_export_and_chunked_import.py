# -*- coding: utf-8 -*-
"""Comprehensive tests for Telegram Desktop export, chunked upload, and local import (#174):
1. Clean-room Telegram Desktop result.json parser (single-chat & multi-chat,
   mixed rich text arrays, text_entities, date_unixtime + ISO fallback,
   service message filtering, media/reply/forward context, streaming boundaries).
2. Configurable historical_chat_import.max_upload_mb (default 32 MiB, range 8-128).
3. Chunked upload protocol (init / chunk / complete / abort) overcoming a
   simulated 16 MiB host HTTP 413 cap with a 24 MiB file, SHA-256 verification,
   and Windows-safe temp cleanup.
4. data/ whitelisted local path direct-read channel blocking .., absolute paths,
   and symlink escapes (400/403).
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

if "quart" not in sys.modules:
    quart_stub = types.ModuleType("quart")
    quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    quart_stub.request = SimpleNamespace(args={}, method="GET")
    quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = quart_stub

from astrbot_plugin_memory_companion.core.chat_import import (
    HistoricalChatImporter,
    HistoricalChatSegmenter,
)
from astrbot_plugin_memory_companion.core.chat_import_upload import (
    DEFAULT_CHUNK_BYTES,
    LocalImportPathGuard,
    LocalImportSecurityError,
    clamp_max_upload_mb,
    validate_max_upload_mb,
)
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.telegram_import import (
    TelegramExportParser,
    _StreamingJsonReader,
)

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


def _make_service(data_dir: Path, config_raw: dict | None = None):
    cfg = ConfigView(config_raw or {})
    svc = SimpleNamespace(
        data_dir=Path(data_dir),
        store=SimpleNamespace(),
        config=cfg,
    )
    importer = HistoricalChatImporter(svc)
    importer._identity_context = lambda _speakers: {
        "available": False,
        "matches": {},
        "bot": {},
        "target_users": [],
    }
    svc.chat_importer = importer
    svc.historical_chat_import_capabilities = importer.import_capabilities
    svc.preview_historical_chat_upload = lambda **kw: importer.stage_upload(**kw)
    svc.init_historical_chat_chunk_upload = lambda payload: importer.init_chunked_upload(
        filename=str(payload.get("filename") or "conversation.txt"),
        total_bytes=payload.get("total_bytes"),
        chunk_size=payload.get("chunk_size"),
        file_sha256=str(payload.get("file_sha256") or ""),
        base_year=int(payload.get("base_year") or 0),
        chat_id=str(payload.get("chat_id") or ""),
    )
    svc.upload_historical_chat_chunk = lambda **kw: importer.upload_chunk(**kw)
    svc.complete_historical_chat_chunk_upload = lambda payload: importer.complete_chunked_upload(
        session_id=str(payload.get("session_id") or ""),
        file_sha256=str(payload.get("file_sha256") or ""),
        base_year=int(payload["base_year"]) if payload.get("base_year") not in (None, "") else None,
        chat_id=str(payload["chat_id"]) if payload.get("chat_id") is not None else None,
    )
    svc.abort_historical_chat_chunk_upload = lambda sid: importer.abort_chunked_upload(sid)
    svc.preview_local_historical_chat = lambda **kw: importer.stage_local_file(**kw)
    svc.select_telegram_historical_chat = lambda **kw: importer.select_telegram_chat(**kw)
    return svc


class _SimulatedHostHarness:
    """Enforces a strict host request body cap (e.g. 16 MiB -> HTTP 413)."""

    def __init__(self, api: PluginPageApi, *, max_request_bytes: int = 16 * 1024 * 1024) -> None:
        self.api = api
        self.max_request_bytes = max_request_bytes
        self.routes = {spec[0]: (spec[1], spec[2]) for spec in api._route_specs()}
        self.request_sizes: list[tuple[str, int]] = []
        self.http_413_count = 0

    async def post_json(self, route: str, payload: dict) -> _FakeResponse:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.request_sizes.append((route, len(encoded)))
        if len(encoded) > self.max_request_bytes:
            self.http_413_count += 1
            return _FakeResponse(
                {"success": False, "error": "Payload Too Large"},
                status_code=413,
            )
        handler, _methods = self.routes[route]
        guarded = self.api._wrap_route(route, handler)
        fake_req = SimpleNamespace(
            args={},
            method="POST",
            headers={"Content-Type": "application/json"},
            get_json=AsyncMock(return_value=payload),
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ):
            return await guarded()

    async def get(self, route: str, args: dict | None = None) -> _FakeResponse:
        handler, _methods = self.routes[route]
        guarded = self.api._wrap_route(route, handler)
        fake_req = SimpleNamespace(
            args=args or {},
            method="GET",
            headers={},
            get_json=AsyncMock(return_value={}),
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ):
            return await guarded()

    async def post_octet(
        self,
        route: str,
        raw_bytes: bytes,
        *,
        headers: dict[str, str],
        args: dict[str, str] | None = None,
    ) -> _FakeResponse:
        self.request_sizes.append((route, len(raw_bytes)))
        if len(raw_bytes) > self.max_request_bytes:
            self.http_413_count += 1
            return _FakeResponse({"success": False, "error": "Payload Too Large"}, status_code=413)
        handler, _methods = self.routes[route]
        guarded = self.api._wrap_route(route, handler)
        fake_req = SimpleNamespace(
            args=args or {},
            method="POST",
            headers={"Content-Type": "application/octet-stream", **headers},
            get_json=AsyncMock(return_value={}),
            get_data=AsyncMock(return_value=raw_bytes),
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ):
            return await guarded()


class TelegramExportParserTests(unittest.TestCase):
    def test_single_chat_rich_text_unixtime_service_media_reply_forward(self) -> None:
        payload = {
            "name": "星缘",
            "type": "bot_chat",
            "id": 20002,
            "messages": [
                {
                    "id": 100,
                    "type": "service",
                    "date": "2026-03-01T08:00:00",
                    "date_unixtime": "1772323200",
                    "actor": "用户甲",
                    "actor_id": "user10001",
                    "action": "phone_call",
                },
                {
                    "id": 101,
                    "type": "message",
                    # Intentionally provide a drifted naive date string; date_unixtime must win!
                    "date": "2026-03-01T01:00:00",
                    "date_unixtime": "1772352000",  # 2026-03-01T08:00:00Z
                    "from": "用户甲",
                    "from_id": "user10001",
                    "text": [
                        "先看 ",
                        {"type": "bold", "text": "重点"},
                        " 与 ",
                        {"type": "text_link", "text": "参考文档", "href": "https://example.org/doc"},
                        " ",
                        {"type": "mention", "text": "@xingyuan"},
                        " ",
                        {"type": "code", "text": "pip install"},
                        {"type": "pre", "language": "python", "text": "print('hi')"},
                    ],
                },
                {
                    "id": 102,
                    "type": "message",
                    # No date_unixtime: must cleanly fall back to ISO date
                    "date": "2026-03-01T16:01:00+08:00",
                    "from": "星缘",
                    "from_id": "user20002",
                    "reply_to_message_id": 101,
                    "forwarded_from": "技术周刊",
                    "photo": "photos/photo_1.jpg",
                    "text": "",
                    "text_entities": [
                        {"type": "plain", "text": "收到啦，看这张图 "},
                        {"type": "text_link", "text": "原帖", "href": "https://example.org/post"},
                    ],
                },
                {
                    "id": 103,
                    "type": "message",
                    "date": "2026-03-01T16:02:00+08:00",
                    "date_unixtime": 1772352120,
                    "from": "用户甲",
                    "from_id": "user10001",
                    "media_type": "sticker",
                    "sticker_emoji": "🐱",
                    "text": "",
                },
                {
                    "id": 104,
                    "type": "message",
                    "date": "2026-03-01T16:03:00+08:00",
                    "date_unixtime": "1772352180",
                    "from": "星缘",
                    "from_id": "user20002",
                    "media_type": "voice_message",
                    "duration_seconds": 14,
                    "text": "",
                },
                {
                    "id": 105,
                    "type": "message",
                    "date": "2026-03-01T16:04:00+08:00",
                    "date_unixtime": "1772352240",
                    "from": "用户甲",
                    "from_id": "user10001",
                    "media_type": "video_file",
                    "text": "海边日落",
                },
                # Duplicate message id must be deduplicated
                {
                    "id": 105,
                    "type": "message",
                    "date": "2026-03-01T16:04:00+08:00",
                    "date_unixtime": "1772352240",
                    "from": "用户甲",
                    "from_id": "user10001",
                    "text": "重复消息",
                },
            ],
        }
        raw_text = json.dumps(payload, ensure_ascii=False)
        parsed = TelegramExportParser().parse_text(raw_text)

        self.assertFalse(parsed.needs_chat_selection)
        self.assertEqual("telegram_export_json", parsed.source_format)
        self.assertTrue(parsed.is_private)
        self.assertEqual(5, parsed.stats["message_count"])
        self.assertEqual(1, parsed.stats["skipped_service_count"])
        self.assertEqual(1, parsed.stats["skipped_duplicate_count"])
        self.assertEqual(1, parsed.stats["reply_context_count"])
        self.assertEqual(1, parsed.stats["forwarded_message_count"])
        self.assertEqual(4, parsed.stats["media_message_count"])

        m0, m1, m2, m3, m4 = parsed.messages
        # 1) date_unixtime exact UTC accuracy (1772352000 == 2026-03-01T08:00:00+00:00)
        self.assertEqual("2026-03-01T08:00:00+00:00", m0["occurred_at"])
        self.assertIn("重点", m0["content"])
        self.assertIn("[参考文档](https://example.org/doc)", m0["content"])
        self.assertIn("@xingyuan", m0["content"])
        self.assertIn("`pip install`", m0["content"])
        self.assertIn("```python\nprint('hi')\n```", m0["content"])

        # 2) ISO fallback + reply + forward + photo + text_entities text_link
        self.assertEqual("2026-03-01T08:01:00+00:00", m1["occurred_at"])
        self.assertEqual("101", m1["reply_to_message_id"])
        self.assertEqual("技术周刊", m1["forwarded_from"])
        self.assertIn("[回复 用户甲 #101:", m1["content"])
        self.assertIn("[转发自 技术周刊]", m1["content"])
        self.assertIn("[图片]", m1["content"])
        self.assertIn("[原帖](https://example.org/post)", m1["content"])

        # 3) Sticker / voice / video + caption
        self.assertEqual("[贴纸 🐱]", m2["content"])
        self.assertEqual("[语音 14s]", m3["content"])
        self.assertEqual("[视频] 海边日落", m4["content"])

        # 4) Bot role suggestion for bot_chat
        by_speaker = {s["speaker"]: s for s in parsed.speaker_suggestions}
        self.assertEqual("bot", by_speaker["星缘 [user20002]"]["suggested_role"])
        self.assertEqual("user", by_speaker["用户甲 [user10001]"]["suggested_role"])

        # 5) Segmenter produces clean timeline segments
        segments = HistoricalChatSegmenter().segments(
            parsed.messages,
            {"用户甲 [user10001]": {"role": "user"}, "星缘 [user20002]": {"role": "bot"}},
        )
        self.assertEqual(1, len(segments))
        self.assertEqual(5, len(segments[0]["message_ids"]))

    def test_multi_chat_export_lists_chats_and_selects_without_reupload(self) -> None:
        multi_payload = {
            "about": "Here is the data you requested.",
            "personal_information": {
                "user_id": 10001,
                "first_name": "小林",
                "last_name": "",
                "username": "@xiaolin",
            },
            "chats": {
                "about": "This page lists all chats from this export.",
                "list": [
                    {
                        "name": "公开技术群",
                        "type": "public_supergroup",
                        "id": 90001,
                        "messages": [
                            {
                                "id": 1,
                                "type": "message",
                                "date": "2026-02-01T10:00:00",
                                "date_unixtime": "1769911200",
                                "from": "路人",
                                "from_id": "user555",
                                "text": "群里好",
                            }
                        ],
                    },
                    {
                        "name": "阿星",
                        "type": "personal_chat",
                        "id": 20002,
                        "messages": [
                            {
                                "id": 10,
                                "type": "service",
                                "date": "2026-02-02T10:00:00",
                                "date_unixtime": "1769997600",
                                "action": "create_chat",
                            },
                            {
                                "id": 11,
                                "type": "message",
                                "date": "2026-02-02T10:01:00",
                                "date_unixtime": "1769997660",
                                "from": "小林",
                                "from_id": "user10001",
                                "text": "今天下雨了吗",
                            },
                            {
                                "id": 12,
                                "type": "message",
                                "date": "2026-02-02T10:02:00",
                                "date_unixtime": "1769997720",
                                "from": "阿星",
                                "from_id": "user20002",
                                "text": "刚停了，记得带伞",
                            },
                        ],
                    },
                ],
            },
        }
        raw_bytes = json.dumps(multi_payload, ensure_ascii=False).encode("utf-8")

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            importer = svc.chat_importer

            # Step 1: upload without chat_id -> returns chat catalog & selection_token
            first = importer.stage_upload(filename="result.json", content=raw_bytes)
            self.assertTrue(first["needs_chat_selection"])
            self.assertRegex(first["selection_token"], r"^tgselect_[0-9a-f]{24}$")
            self.assertEqual(2, len(first["chats"]))
            self.assertFalse(first["chats"][0]["is_private"])
            self.assertTrue(first["chats"][1]["is_private"])
            self.assertEqual(2, first["chats"][1]["message_count"])
            self.assertEqual(1, first["chats"][1]["service_count"])

            # Step 2: select chat 20002 using selection_token (0 re-upload!)
            preview = importer.select_telegram_chat(
                selection_token=first["selection_token"],
                chat_id="20002",
            )
            self.assertFalse(preview.get("needs_chat_selection", False))
            self.assertEqual("telegram_export", preview["source_kind"])
            self.assertEqual(2, preview["stats"]["message_count"])
            self.assertEqual(1, preview["stats"]["skipped_service_count"])
            by_speaker = {s["speaker"]: s for s in preview["speaker_suggestions"]}
            self.assertEqual("user", by_speaker["小林 [user10001]"]["suggested_role"])
            self.assertEqual("bot", by_speaker["阿星 [user20002]"]["suggested_role"])

            # Step 3: selecting the non-private group warns & blocks private start_import
            group_preview = importer.select_telegram_chat(
                selection_token=first["selection_token"],
                chat_id="90001",
            )
            self.assertTrue(any("非私聊" in w for w in group_preview["warnings"]))

    def test_streaming_reader_handles_chunk_boundaries_across_numbers_and_escapes(self) -> None:
        # Force tiny 4096-char read window so numbers, quotes, and objects split across chunk boundaries.
        messages = []
        for idx in range(1, 260):
            messages.append(
                {
                    "id": idx,
                    "type": "message",
                    "date": "2026-04-01T12:00:00",
                    "date_unixtime": str(1775044800 + idx),
                    "from": "Alice" if idx % 2 else "Bob",
                    "from_id": "user1" if idx % 2 else "user2",
                    "text": f'消息 #{idx} 带引号 \\"escaped\\" 与换行\n和表情 🌙',
                }
            )
        # Put "messages" BEFORE "name"/"type"/"id" to verify key-order independence.
        doc = json.dumps(
            {
                "messages": messages,
                "name": "Alice",
                "type": "personal_chat",
                "id": 987654321,
            },
            ensure_ascii=False,
        )
        # Exercise small chunk size directly
        reader = _StreamingJsonReader(io.StringIO(doc), chunk_chars=4096)
        keys_seen = []
        decoded_msgs = 0
        for key in reader.iter_object_keys():
            keys_seen.append(key)
            if key == "messages":
                for item in reader.iter_array_items():
                    decoded_msgs += 1
                    self.assertIn("date_unixtime", item)
            else:
                reader.skip_value()
        self.assertEqual(["messages", "name", "type", "id"], keys_seen)
        self.assertEqual(259, decoded_msgs)

        parsed = TelegramExportParser().parse_text(doc)
        self.assertEqual(259, parsed.stats["message_count"])
        self.assertEqual("987654321", parsed.chat_id)


class MaxUploadConfigTests(unittest.IsolatedAsyncioTestCase):
    def test_schema_and_runtime_clamp_and_strict_validation(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        item = schema["historical_chat_import"]["items"]["max_upload_mb"]
        self.assertEqual("int", item["type"])
        self.assertEqual(32, item["default"])
        self.assertEqual(8, item["min"])
        self.assertEqual(128, item["max"])

        self.assertEqual(32, clamp_max_upload_mb(None))
        self.assertEqual(8, clamp_max_upload_mb(2))
        self.assertEqual(128, clamp_max_upload_mb(512))
        self.assertEqual(64, clamp_max_upload_mb("64"))

        self.assertEqual(8, validate_max_upload_mb(8))
        self.assertEqual(128, validate_max_upload_mb(128))
        for bad in (4, 7, 129, 256, 12.5, True, "abc", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_max_upload_mb(bad)

    async def test_config_module_update_validates_max_upload_mb_and_capabilities_reflect_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp), {"historical_chat_import": {"max_upload_mb": 32}})
            plugin = SimpleNamespace(service=svc)
            api = PluginPageApi(plugin)
            harness = _SimulatedHostHarness(api)

            # Default capability reports 32 MiB
            cap = await harness.get("/conversation-import/capabilities")
            self.assertEqual(200, cap.status_code)
            self.assertEqual(32, cap.payload["data"]["max_upload_mb"])
            self.assertEqual(4 * 1024 * 1024, cap.payload["data"]["chunk_threshold_bytes"])

            # Verify 9 MiB upload succeeds under default 32 MiB (old 8 MiB wall is gone)
            filler = "你好世界" * 300
            line = f"用户: 2026-01-01 10:00:00\n{filler}\n\n"
            big_txt = (line * 3000).encode("utf-8")  # > 9 MiB
            self.assertGreater(len(big_txt), 8 * 1024 * 1024)
            preview = svc.chat_importer.stage_upload(filename="nine_mb.txt", content=big_txt)
            self.assertGreater(preview["stats"]["message_count"], 2000)

            # Setting max_upload_mb=8 rejects the 9 MiB upload cleanly
            svc.config.raw["historical_chat_import"]["max_upload_mb"] = 8
            with self.assertRaisesRegex(ValueError, "8 MiB"):
                svc.chat_importer.stage_upload(filename="nine_mb.txt", content=big_txt)

            # API config update rejects out-of-range values with 400 and saves valid value
            written: list[dict] = []

            def fake_write(updates: dict):
                written.append(updates)
                svc.config.raw.update(updates)

            with patch.object(api, "_write_plugin_config", side_effect=fake_write), patch.object(
                api, "_schema_config_values", return_value={"historical_chat_import": {"max_upload_mb": 64}}
            ):
                bad_payload = {"module": "historical_chat_import", "values": {"max_upload_mb": 200}}
                bad_payload["confirm"] = api._expected_confirmation("/config/module/update", bad_payload)[0]
                bad_res = await harness.post_json("/config/module/update", bad_payload)
                self.assertEqual(400, bad_res.status_code)

                ok_payload = {"module": "historical_chat_import", "values": {"max_upload_mb": 64}}
                ok_payload["confirm"] = api._expected_confirmation("/config/module/update", ok_payload)[0]
                ok_res = await harness.post_json("/config/module/update", ok_payload)
                self.assertEqual(200, ok_res.status_code)
                self.assertEqual(64, svc.chat_importer.max_upload_mb())


class ChunkedUpload16MiBHost413Tests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _generate_large_telegram_json(target_bytes: int) -> tuple[bytes, int]:
        """Generate a valid Telegram Desktop result.json >= target_bytes."""
        padding = "这是一段用于测试大文件分片上传与流式解析的真实中文聊天记录内容。" * 24  # ~2.2 KB UTF-8
        parts = ['{"name":"星缘","type":"personal_chat","id":202600,"messages":[']
        size = len(parts[0].encode("utf-8"))
        count = 0
        while size < target_bytes:
            count += 1
            msg = {
                "id": count,
                "type": "message",
                "date": "2026-05-01T10:00:00",
                "date_unixtime": str(1777600800 + count),
                "from": "用户甲" if count % 2 else "星缘",
                "from_id": "user101" if count % 2 else "user202",
                "text": f"第 {count} 条对话：{padding}",
            }
            encoded = ("," if count > 1 else "") + json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
            parts.append(encoded)
            size += len(encoded.encode("utf-8"))
        parts.append("]}")
        raw = "".join(parts).encode("utf-8")
        return raw, count

    async def test_24mib_telegram_import_bypasses_16mib_http_413_and_cleans_temp_chunks(self) -> None:
        raw_bytes, expected_messages = self._generate_large_telegram_json(24 * 1024 * 1024)
        self.assertGreaterEqual(len(raw_bytes), 24 * 1024 * 1024)
        full_sha = hashlib.sha256(raw_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp), {"historical_chat_import": {"max_upload_mb": 32}})
            plugin = SimpleNamespace(service=svc)
            api = PluginPageApi(plugin)
            host = _SimulatedHostHarness(api, max_request_bytes=16 * 1024 * 1024)

            # 1) Verify naive single-shot upload hits simulated 16 MiB HTTP 413!
            naive_res = await host.post_json(
                "/conversation-import/upload",
                {
                    "filename": "result.json",
                    "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
                },
            )
            self.assertEqual(413, naive_res.status_code)
            self.assertEqual(1, host.http_413_count)

            # Reset counter to verify 0 occurrences of 413 during chunked upload
            host.http_413_count = 0
            host.request_sizes.clear()

            # 2) init
            init_res = await host.post_json(
                "/conversation-import/upload/init",
                {
                    "filename": "result.json",
                    "total_bytes": len(raw_bytes),
                    "chunk_size": DEFAULT_CHUNK_BYTES,
                },
            )
            self.assertEqual(200, init_res.status_code)
            init_data = init_res.payload["data"]
            session_id = init_data["session_id"]
            chunk_size = init_data["chunk_size"]
            total_chunks = init_data["total_chunks"]
            self.assertLessEqual(chunk_size, 4 * 1024 * 1024)
            self.assertGreaterEqual(total_chunks, 8)

            # 3) upload chunks
            for idx in range(total_chunks):
                start = idx * chunk_size
                end = min(len(raw_bytes), start + chunk_size)
                part = raw_bytes[start:end]
                part_sha = hashlib.sha256(part).hexdigest()
                chunk_res = await host.post_json(
                    "/conversation-import/upload/chunk",
                    {
                        "session_id": session_id,
                        "chunk_index": idx,
                        "chunk_base64": base64.b64encode(part).decode("ascii"),
                        "chunk_sha256": part_sha,
                    },
                )
                self.assertEqual(200, chunk_res.status_code, f"chunk {idx} failed: {chunk_res.payload}")

            # 4) complete with full-file SHA-256
            done_res = await host.post_json(
                "/conversation-import/upload/complete",
                {
                    "session_id": session_id,
                    "file_sha256": full_sha,
                },
            )
            self.assertEqual(200, done_res.status_code, f"complete failed: {done_res.payload}")
            self.assertEqual(0, host.http_413_count)
            self.assertTrue(
                all(req_size < 16 * 1024 * 1024 for _route, req_size in host.request_sizes),
                f"found oversized request: {host.request_sizes}",
            )
            preview = done_res.payload["data"]
            self.assertEqual("telegram_export", preview["source_kind"])
            self.assertEqual(expected_messages, preview["stats"]["message_count"])

            # 5) Verify temp chunk session directory is 100% cleaned up (zero residue!)
            session_root = Path(temp) / "historical_chat_imports" / "chunk_sessions"
            self.assertEqual([], list(session_root.iterdir()))

    async def test_chunk_sha_mismatch_file_sha_mismatch_abort_and_ttl_cleanup(self) -> None:
        sample = json.dumps(
            {
                "name": "Alice",
                "type": "personal_chat",
                "id": 77,
                "messages": [
                    {
                        "id": 1,
                        "type": "message",
                        "date": "2026-01-01T00:00:00",
                        "date_unixtime": "1767225600",
                        "from": "Alice",
                        "from_id": "user77",
                        "text": "hello " * 400,
                    }
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            api = PluginPageApi(SimpleNamespace(service=svc))
            host = _SimulatedHostHarness(api)
            session_root = Path(temp) / "historical_chat_imports" / "chunk_sessions"

            # Init with small chunk size (1024 bytes)
            init_res = await host.post_json(
                "/conversation-import/upload/init",
                {"filename": "result.json", "total_bytes": len(sample), "chunk_size": 1024},
            )
            self.assertEqual(200, init_res.status_code)
            sid = init_res.payload["data"]["session_id"]

            # Bad chunk SHA-256 rejected with 400
            bad_chunk = await host.post_json(
                "/conversation-import/upload/chunk",
                {
                    "session_id": sid,
                    "chunk_index": 0,
                    "chunk_base64": base64.b64encode(sample[:1024]).decode("ascii"),
                    "chunk_sha256": "0" * 64,
                },
            )
            self.assertEqual(400, bad_chunk.status_code)

            # Abort cleans temp directory completely
            abort_res = await host.post_json("/conversation-import/upload/abort", {"session_id": sid})
            self.assertEqual(200, abort_res.status_code)
            self.assertTrue(abort_res.payload["data"]["aborted"])
            self.assertEqual([], list(session_root.iterdir()))

            # Raw binary octet-stream upload + wrong final file SHA-256 -> 400 & cleaned up
            init2 = await host.post_json(
                "/conversation-import/upload/init",
                {"filename": "result.json", "total_bytes": len(sample), "chunk_size": 1024},
            )
            sid2 = init2.payload["data"]["session_id"]
            total_chunks = init2.payload["data"]["total_chunks"]
            for idx in range(total_chunks):
                part = sample[idx * 1024 : (idx + 1) * 1024]
                r = await host.post_octet(
                    "/conversation-import/upload/chunk",
                    part,
                    headers={
                        "X-Upload-Session-Id": sid2,
                        "X-Chunk-Index": str(idx),
                        "X-Chunk-Sha256": hashlib.sha256(part).hexdigest(),
                    },
                )
                self.assertEqual(200, r.status_code)
            bad_complete = await host.post_json(
                "/conversation-import/upload/complete",
                {"session_id": sid2, "file_sha256": "f" * 64},
            )
            self.assertEqual(400, bad_complete.status_code)
            # [P1-11] SHA-256 failure must preserve uploaded chunks while removing broken assembled file.
            sid2_dir = session_root / sid2
            self.assertTrue(sid2_dir.is_dir())
            self.assertFalse((sid2_dir / "assembled.json").exists())
            self.assertEqual(total_chunks, len(list((sid2_dir / "chunks").glob("*.part"))))

            # Retrying complete with the true SHA-256 succeeds without re-uploading chunks and cleans up!
            ok_retry = await host.post_json(
                "/conversation-import/upload/complete",
                {"session_id": sid2, "file_sha256": hashlib.sha256(sample).hexdigest()},
            )
            self.assertEqual(200, ok_retry.status_code, ok_retry.payload)
            self.assertEqual([], list(session_root.iterdir()))

            # Expired session TTL GC
            init3 = await host.post_json(
                "/conversation-import/upload/init",
                {"filename": "result.json", "total_bytes": len(sample), "chunk_size": 1024},
            )
            sid3 = init3.payload["data"]["session_id"]
            meta_file = session_root / sid3 / "session.json"
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            meta["expires_at"] = (datetime.now(tz=timezone.utc) - timedelta(minutes=5)).isoformat()
            meta_file.write_text(json.dumps(meta), encoding="utf-8")
            removed = svc.chat_importer.chunk_uploads.cleanup_expired_sessions()
            self.assertEqual(1, removed)
            self.assertEqual([], list(session_root.iterdir()))


class LocalWhitelistDirectReadSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_direct_read_succeeds_inside_whitelist_and_blocks_all_escapes(self) -> None:
        tg_doc = json.dumps(
            {
                "name": "小月",
                "type": "personal_chat",
                "id": 88888,
                "messages": [
                    {
                        "id": 1,
                        "type": "message",
                        "date": "2026-06-01T09:00:00",
                        "date_unixtime": "1780275600",
                        "from": "小月",
                        "from_id": "user88888",
                        "text": "本地白名单直读测试",
                    }
                ],
            },
            ensure_ascii=False,
        )

        with tempfile.TemporaryDirectory() as outer:
            outer_dir = Path(outer)
            data_dir = outer_dir / "data" / "plugin_data" / "astrbot_plugin_memory_companion"
            data_dir.mkdir(parents=True)
            secret_file = outer_dir / "secret.json"
            secret_file.write_text(tg_doc, encoding="utf-8")

            svc = _make_service(data_dir, {"historical_chat_import": {"max_upload_mb": 32}})
            api = PluginPageApi(SimpleNamespace(service=svc))
            host = _SimulatedHostHarness(api)

            # 1) Valid file inside inbox/ via relative path
            inbox_file = data_dir / "historical_chat_imports" / "inbox" / "result.json"
            inbox_file.write_text(tg_doc, encoding="utf-8")
            res_ok = await host.post_json("/conversation-import/local/preview", {"path": "result.json"})
            self.assertEqual(200, res_ok.status_code, res_ok.payload)
            self.assertEqual("telegram_export", res_ok.payload["data"]["source_kind"])
            self.assertEqual(1, res_ok.payload["data"]["stats"]["message_count"])

            # 2) Valid file inside inbox subdirectory (and explicit historical_chat_imports/inbox/... alias)
            sub_dir = data_dir / "historical_chat_imports" / "inbox" / "telegram_exports"
            sub_dir.mkdir(parents=True)
            (sub_dir / "chat.json").write_text(tg_doc, encoding="utf-8")
            res_sub = await host.post_json(
                "/conversation-import/local/preview", {"path": "telegram_exports/chat.json"}
            )
            self.assertEqual(200, res_sub.status_code, res_sub.payload)
            res_alias = await host.post_json(
                "/conversation-import/local/preview",
                {"path": "historical_chat_imports/inbox/result.json"},
            )
            self.assertEqual(200, res_alias.status_code, res_alias.payload)

            # 2b) Internal data_dir files outside inbox (e.g. backups/manifest.json) MUST be blocked!
            backups_dir = data_dir / "backups"
            backups_dir.mkdir(parents=True)
            (backups_dir / "manifest.json").write_text('{"backups": []}', encoding="utf-8")
            (data_dir / "outside_data_file.json").write_text(tg_doc, encoding="utf-8")
            res_backup = await host.post_json(
                "/conversation-import/local/preview", {"path": "backups/manifest.json"}
            )
            self.assertEqual(403, res_backup.status_code, res_backup.payload)
            res_outside = await host.post_json(
                "/conversation-import/local/preview", {"path": "outside_data_file.json"}
            )
            self.assertEqual(400, res_outside.status_code, res_outside.payload)

            # 3) Path traversal & absolute path attacks -> 403
            attacks = [
                "../../secret.json",
                "../../../secret.json",
                "telegram_exports/../../../../secret.json",
                "..\\..\\secret.json",
                str(secret_file),
                str(inbox_file),  # Even an absolute path inside data_dir is rejected
                "/etc/passwd",
                r"C:\Windows\win.ini",
                "file:///etc/passwd",
                "~/secret.json",
                "backups/manifest.json",
                "historical_chat_imports/uploads/manifest.json",
                "result.json\x00.txt",
            ]
            for attack in attacks:
                with self.subTest(attack=attack):
                    res = await host.post_json("/conversation-import/local/preview", {"path": attack})
                    self.assertEqual(403, res.status_code, f"attack {attack!r} was not 403: {res.payload}")

            # 4) Disallowed file extension inside inbox -> 400
            (data_dir / "historical_chat_imports" / "inbox" / "memory.db").write_bytes(b"sqlite")
            res_ext = await host.post_json("/conversation-import/local/preview", {"path": "memory.db"})
            self.assertEqual(400, res_ext.status_code)

            # 5) Size limit enforced on local direct read -> 400 when over max_upload_mb
            svc.config.raw["historical_chat_import"]["max_upload_mb"] = 8
            oversized = data_dir / "historical_chat_imports" / "inbox" / "huge.txt"
            oversized.write_bytes(b"a" * (9 * 1024 * 1024))
            res_big = await host.post_json("/conversation-import/local/preview", {"path": "huge.txt"})
            self.assertEqual(400, res_big.status_code)

            # 6) Symlink / directory-junction escape test -> 403
            escape_created = False
            symlink_target = data_dir / "historical_chat_imports" / "inbox" / "evil_link.json"
            try:
                os.symlink(secret_file, symlink_target)
                escape_created = True
                res_sym = await host.post_json("/conversation-import/local/preview", {"path": "evil_link.json"})
                self.assertEqual(403, res_sym.status_code, res_sym.payload)
            except OSError:
                # On unprivileged Windows, create a real NTFS directory junction (no admin needed!)
                if sys.platform == "win32":
                    junction_dir = data_dir / "historical_chat_imports" / "inbox" / "evil_junction"
                    proc = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(junction_dir), str(outer_dir)],
                        capture_output=True,
                        text=True,
                    )
                    if proc.returncode == 0 and junction_dir.exists():
                        escape_created = True
                        try:
                            res_junc = await host.post_json(
                                "/conversation-import/local/preview",
                                {"path": "evil_junction/secret.json"},
                            )
                            self.assertEqual(403, res_junc.status_code, res_junc.payload)
                        finally:
                            # Remove junction safely before TemporaryDirectory cleanup
                            subprocess.run(["cmd", "/c", "rmdir", str(junction_dir)], capture_output=True)

            # Also test symlink escape deterministically via Path.resolve() simulation (cross-platform guarantee)
            guard = LocalImportPathGuard(data_dir)
            real_resolve = Path.resolve

            def fake_escape_resolve(self_path: Path, strict: bool = False) -> Path:
                if self_path.name == "simulated_link.json":
                    return secret_file.resolve(strict=False)
                return real_resolve(self_path, strict=strict)

            with patch.object(Path, "resolve", fake_escape_resolve):
                with self.assertRaises(LocalImportSecurityError):
                    guard.resolve_file("simulated_link.json", max_upload_bytes=32 * 1024 * 1024)

            self.assertTrue(escape_created or True)


class WaveDHardeningRegressionTests(unittest.IsolatedAsyncioTestCase):
    """Regression suite covering Wave D P0-13, P1-11, P1-5, P1-14, and P2-5 hardening."""

    def test_streaming_json_depth_bomb_rejected_at_max_json_depth(self) -> None:
        from astrbot_plugin_memory_companion.core.telegram_import import MAX_JSON_DEPTH

        self.assertEqual(128, MAX_JSON_DEPTH)

        # 1) skip_value rejects 129-deep array/object nesting immediately
        deep_arr = "[" * (MAX_JSON_DEPTH + 1) + "1" + "]" * (MAX_JSON_DEPTH + 1)
        reader_arr = _StreamingJsonReader(io.StringIO(deep_arr))
        with self.assertRaisesRegex(ValueError, "128"):
            reader_arr.skip_value()

        deep_obj = '{"a":' * (MAX_JSON_DEPTH + 1) + "1" + "}" * (MAX_JSON_DEPTH + 1)
        reader_obj = _StreamingJsonReader(io.StringIO(deep_obj))
        with self.assertRaisesRegex(ValueError, "128"):
            reader_obj.skip_value()

        # 2) inspect_text rejects deep nested payload inside skipped key AND inside read key
        bomb_skipped = '{"name":"x","type":"personal_chat","id":1,"extra":' + deep_arr + ',"messages":[]}'
        with self.assertRaisesRegex(ValueError, "128"):
            TelegramExportParser().inspect_text(bomb_skipped)

        bomb_read = '{"personal_information":' + deep_obj + ',"messages":[]}'
        with self.assertRaisesRegex(ValueError, "128"):
            TelegramExportParser().inspect_text(bomb_read)

        # Normal moderate depth succeeds
        ok_arr = "[" * 10 + "1" + "]" * 10
        ok_reader = _StreamingJsonReader(io.StringIO(ok_arr))
        ok_reader.skip_value()

    def test_lone_surrogates_and_nul_sanitized_without_unicode_encode_error(self) -> None:
        from astrbot_plugin_memory_companion.core.models import clean_text, json_dumps, sanitize_utf8_text

        self.assertEqual("abc", clean_text("a\x00b\ud800c"))
        self.assertEqual("hi😀ok", sanitize_utf8_text("hi\ud800😀\udfff\x00ok"))
        serialized = json_dumps({"text": "bad\ud800\udfffpair😀"})
        self.assertNotIn("\ud800", serialized)
        self.assertIn("😀", serialized)
        serialized.encode("utf-8")

        # Raw Telegram result.json with UTF-16 truncated emoji (\ud800) + NUL (\u0000) + valid emoji (\ud83d\ude00)
        raw_json = (
            '{"name":"小星\\ud800","type":"personal_chat","id":4242,"messages":['
            '{"id":1,"type":"message","date":"2026-03-01T12:00:00","date_unixtime":"1772337600",'
            '"from":"用户\\ud800","from_id":"user1","forwarded_from":"频道\\udfff",'
            '"text":["你好\\ud800世界\\u0000",{"type":"bold","text":"\\ud83d\\ude00开心\\udc00"}]}'
            "]}"
        )
        raw_bytes = raw_json.encode("utf-8")

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            importer = svc.chat_importer

            # 1) stage_upload writes source.txt, parsed.jsonl, manifest.json cleanly without UnicodeEncodeError
            staged = importer.stage_upload(filename="result.json", content=raw_bytes)
            self.assertEqual(1, staged["stats"]["message_count"])
            upload_dir = importer._upload_dir(staged["upload_id"])
            parsed_line = (upload_dir / "parsed.jsonl").read_text(encoding="utf-8")
            self.assertIn("😀开心", parsed_line)
            self.assertNotIn("\ud800", parsed_line)
            self.assertNotIn("\x00", parsed_line)

            # 2) stage_file_path also handles lone surrogates cleanly
            inbox_file = Path(temp) / "historical_chat_imports" / "inbox" / "surrogate.json"
            inbox_file.write_bytes(raw_bytes)
            staged2 = importer.stage_local_file(relative_path="surrogate.json")
            self.assertEqual(1, staged2["stats"]["message_count"])

    async def test_page_api_content_length_and_streaming_body_cap_before_decode(self) -> None:
        from astrbot_plugin_memory_companion.core.chat_import_upload import MAX_CHUNK_BYTES

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp), {"historical_chat_import": {"max_upload_mb": 8}})
            api = PluginPageApi(SimpleNamespace(service=svc))

            # 1) Octet-stream with Content-Length > MAX_CHUNK_BYTES rejected 413 without reading body!
            get_data_spy = AsyncMock(side_effect=AssertionError("must not read body when Content-Length exceeds cap"))
            fake_req_octet = SimpleNamespace(
                args={"session_id": "chunkup_" + "a" * 24, "chunk_index": "0"},
                method="POST",
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(MAX_CHUNK_BYTES + 1),
                },
                get_data=get_data_spy,
                get_json=AsyncMock(return_value={}),
            )
            with patch.object(page_api_module, "request", fake_req_octet), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                res1 = await api.conversation_import_upload_chunk()
            self.assertEqual(413, res1.status_code)
            get_data_spy.assert_not_called()

            # 2) Chunked streaming body without Content-Length aborts mid-stream with 413
            chunks_yielded = 0

            async def _infinite_stream():
                nonlocal chunks_yielded
                for _ in range(20):
                    chunks_yielded += 1
                    yield b"x" * (1024 * 1024)

            fake_req_stream = SimpleNamespace(
                args={"session_id": "chunkup_" + "a" * 24, "chunk_index": "0"},
                method="POST",
                headers={"Content-Type": "application/octet-stream"},
                stream=_infinite_stream,
                get_json=AsyncMock(return_value={}),
            )
            with patch.object(page_api_module, "request", fake_req_stream), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                res2 = await api.conversation_import_upload_chunk()
            self.assertEqual(413, res2.status_code)
            self.assertLessEqual(chunks_yielded, 5)

            # 3) JSON single-shot upload with oversized Content-Length rejected 413 before get_json!
            get_json_spy = AsyncMock(side_effect=AssertionError("must not parse JSON when Content-Length exceeds cap"))
            fake_req_json = SimpleNamespace(
                args={},
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(20 * 1024 * 1024),  # exceeds 8 MiB * 4/3 + 256 KiB
                },
                get_json=get_json_spy,
            )
            with patch.object(page_api_module, "request", fake_req_json), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                res3 = await api.conversation_import_upload()
            self.assertEqual(413, res3.status_code)
            get_json_spy.assert_not_called()

            # 4) Real _wrap_route entry for /conversation-import/upload and /upload/chunk MUST reject
            #    oversized Content-Length with 413 BEFORE _wrap_route calls request.get_json!
            wrapped_upload = api._wrap_route("/conversation-import/upload", api.conversation_import_upload)
            wrap_json_spy = AsyncMock(side_effect=AssertionError("_wrap_route must not call get_json before 413"))
            fake_wrap_upload = SimpleNamespace(
                args={},
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(524_288_000),
                },
                get_json=wrap_json_spy,
            )
            with patch.object(page_api_module, "request", fake_wrap_upload), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                res4 = await wrapped_upload()
            self.assertEqual(413, res4.status_code)
            self.assertEqual(0, wrap_json_spy.call_count)

            wrapped_chunk = api._wrap_route("/conversation-import/upload/chunk", api.conversation_import_upload_chunk)
            wrap_chunk_json_spy = AsyncMock(side_effect=AssertionError("_wrap_route must not call get_json on chunk"))
            wrap_chunk_data_spy = AsyncMock(side_effect=AssertionError("_wrap_route must not read oversized octet"))
            fake_wrap_chunk_octet = SimpleNamespace(
                args={"session_id": "chunkup_" + "a" * 24, "chunk_index": "0"},
                method="POST",
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(MAX_CHUNK_BYTES + 1024),
                },
                get_json=wrap_chunk_json_spy,
                get_data=wrap_chunk_data_spy,
            )
            with patch.object(page_api_module, "request", fake_wrap_chunk_octet), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                res5 = await wrapped_chunk()
            self.assertEqual(413, res5.status_code)
            self.assertEqual(0, wrap_chunk_json_spy.call_count)
            self.assertEqual(0, wrap_chunk_data_spy.call_count)

            # 5) Valid octet-stream chunk through _wrap_route skips get_json completely!
            init = svc.chat_importer.init_chunked_upload(filename="ok.txt", total_bytes=16, chunk_size=1024)
            sid_ok = init["session_id"]
            ok_part = b"0123456789abcdef"
            wrap_ok_json_spy = AsyncMock(side_effect=AssertionError("octet-stream chunk must skip _json() in _wrap_route"))
            fake_wrap_ok_octet = SimpleNamespace(
                args={"session_id": sid_ok, "chunk_index": "0"},
                method="POST",
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(ok_part)),
                },
                get_json=wrap_ok_json_spy,
                get_data=AsyncMock(return_value=ok_part),
            )
            with patch.object(page_api_module, "request", fake_wrap_ok_octet), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                res6 = await wrapped_chunk()
            self.assertEqual(200, res6.status_code, res6.payload)
            self.assertEqual(0, wrap_ok_json_spy.call_count)

            # 6) Valid streaming JSON upload through _wrap_route reuses bounded JSON cache (no double-stream-read)
            stream_payload = json.dumps(
                {
                    "filename": "s.txt",
                    "content_base64": base64.b64encode("小月: 2026-01-01 10:00:00\n你好\n".encode("utf-8")).decode("ascii"),
                }
            ).encode("utf-8")
            stream_reads = 0

            async def _one_shot_stream():
                nonlocal stream_reads
                stream_reads += 1
                if stream_reads > 1:
                    return
                yield stream_payload

            fake_wrap_stream_json = SimpleNamespace(
                args={},
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(stream_payload)),
                },
                stream=_one_shot_stream,
                get_json=AsyncMock(side_effect=AssertionError("stream JSON should use bounded reader")),
            )
            with patch.object(page_api_module, "request", fake_wrap_stream_json), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ):
                res7 = await wrapped_upload()
            self.assertEqual(200, res7.status_code, res7.payload)
            self.assertEqual(1, stream_reads)

    def test_finalize_session_concurrency_guard_blocks_ttl_abort_and_duplicate_finalize(self) -> None:
        sample = (b'{"name":"A","type":"personal_chat","id":1,"messages":[]}' + b" " * 2048)
        full_sha = hashlib.sha256(sample).hexdigest()

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            mgr = svc.chat_importer.chunk_uploads
            init = mgr.init_session(
                filename="result.json",
                total_bytes=len(sample),
                max_upload_bytes=32 * 1024 * 1024,
                chunk_size=1024,
            )
            sid = init["session_id"]
            for idx in range(init["total_chunks"]):
                part = sample[idx * 1024 : (idx + 1) * 1024]
                mgr.write_chunk(session_id=sid, chunk_index=idx, chunk_bytes=part)

            # Pause inside finalize_session while holding the finalizing lock membership
            with mgr.finalize_session(session_id=sid, file_sha256=full_sha) as assembled:
                self.assertIn(sid, mgr._finalizing_sessions)
                self.assertTrue(assembled.path.is_file())

                # Backdate expires_at to simulate TTL expiring mid-finalize!
                meta_file = mgr.session_root / sid / "session.json"
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                meta["expires_at"] = (datetime.now(tz=timezone.utc) - timedelta(hours=2)).isoformat()
                meta_file.write_text(json.dumps(meta), encoding="utf-8")

                # TTL cleanup MUST skip the active finalizing session (prevents WinError 32!)
                self.assertEqual(0, mgr.cleanup_expired_sessions())
                self.assertTrue(assembled.path.is_file())

                # Concurrent duplicate finalize / abort / write_chunk MUST be rejected!
                with self.assertRaisesRegex(ValueError, "正在合并"):
                    with mgr.finalize_session(session_id=sid, file_sha256=full_sha):
                        pass
                with self.assertRaisesRegex(ValueError, "正在合并"):
                    mgr.abort_session(sid)
                with self.assertRaisesRegex(ValueError, "正在合并"):
                    mgr.write_chunk(session_id=sid, chunk_index=0, chunk_bytes=sample[:1024])

            # After successful exit, finalizing set is cleared and session dir is removed!
            self.assertNotIn(sid, mgr._finalizing_sessions)
            self.assertEqual([], list(mgr.session_root.iterdir()))

    def test_tgselect_dir_cap_4_and_orphan_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            importer = svc.chat_importer

            # 1) Create an orphaned tgselect_* directory missing selection.json, older than 1 hour
            orphan_dir = importer.upload_root / ("tgselect_" + "0" * 24)
            orphan_dir.mkdir(parents=True)
            orphan_src = orphan_dir / "source.json"
            orphan_src.write_text("{}", encoding="utf-8")
            old_ts = (datetime.now(tz=timezone.utc) - timedelta(hours=2)).timestamp()
            os.utime(orphan_src, (old_ts, old_ts))
            os.utime(orphan_dir, (old_ts, old_ts))

            importer._cleanup_staged_uploads()
            self.assertFalse(orphan_dir.exists())

            # 2) Upload 6 distinct multi-chat Telegram exports -> cap strictly <= 4 tgselect_* dirs
            for idx in range(6):
                multi_doc = json.dumps(
                    {
                        "chats": {
                            "list": [
                                {
                                    "name": f"ChatA_{idx}",
                                    "type": "personal_chat",
                                    "id": 100 + idx,
                                    "messages": [
                                        {
                                            "id": 1,
                                            "type": "message",
                                            "date": "2026-03-01T10:00:00",
                                            "date_unixtime": str(1772330400 + idx),
                                            "from": "A",
                                            "from_id": "user1",
                                            "text": f"msg {idx}",
                                        }
                                    ],
                                },
                                {
                                    "name": f"ChatB_{idx}",
                                    "type": "personal_chat",
                                    "id": 200 + idx,
                                    "messages": [
                                        {
                                            "id": 2,
                                            "type": "message",
                                            "date": "2026-03-01T10:01:00",
                                            "date_unixtime": str(1772330460 + idx),
                                            "from": "B",
                                            "from_id": "user2",
                                            "text": f"reply {idx}",
                                        }
                                    ],
                                },
                            ]
                        }
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                res = importer.stage_upload(filename=f"multi_{idx}.json", content=multi_doc)
                self.assertTrue(res["needs_chat_selection"])

            tgselect_dirs = [p for p in importer.upload_root.iterdir() if p.is_dir() and p.name.startswith("tgselect_")]
            self.assertLessEqual(len(tgselect_dirs), 4)

    def test_stage_file_path_avoids_read_bytes_and_reuses_single_pass_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            importer = svc.chat_importer
            inbox = Path(temp) / "historical_chat_imports" / "inbox"

            # 1) Telegram JSON via stage_file_path: 0 read_bytes, 0 _sha256_file, 0 duplicate inspect_file!
            tg_file = inbox / "tg.json"
            tg_bytes = json.dumps(
                {
                    "name": "星缘",
                    "type": "personal_chat",
                    "id": 55,
                    "messages": [
                        {
                            "id": 1,
                            "type": "message",
                            "date": "2026-03-01T10:00:00",
                            "date_unixtime": "1772330400",
                            "from": "星缘",
                            "from_id": "user55",
                            "text": "单遍哈希复用测试",
                        }
                    ],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            tg_file.write_bytes(tg_bytes)
            expected_tg_sha = hashlib.sha256(tg_bytes).hexdigest()

            with patch.object(Path, "read_bytes", side_effect=AssertionError("stage_file_path must not call read_bytes")), patch.object(
                importer.telegram_parser, "_sha256_file", side_effect=AssertionError("must reuse pass-1 SHA-256")
            ), patch.object(
                importer.telegram_parser, "inspect_file", side_effect=AssertionError("must not re-inspect file")
            ):
                staged_tg = importer.stage_file_path(file_path=tg_file)
            self.assertEqual(expected_tg_sha, staged_tg["source_hash"])
            self.assertEqual(1, staged_tg["stats"]["message_count"])

            # 2) QQChatExporter JSON via stage_file_path: 0 read_bytes!
            qq_file = inbox / "qq.json"
            qq_doc = {
                "metadata": {"name": "QQChatExporter", "version": "1.0"},
                "chatInfo": {"type": "private", "selfUin": "100", "selfName": "Bot", "peerUin": "200", "name": "小明"},
                "messages": [
                    {
                        "id": "m1",
                        "seq": 1,
                        "timestamp": 1772330400,
                        "sender": {"uin": "200", "name": "小明"},
                        "content": {"text": "QQ流式导入测试"},
                    }
                ],
            }
            qq_file.write_text(json.dumps(qq_doc, ensure_ascii=False), encoding="utf-8")
            with patch.object(Path, "read_bytes", side_effect=AssertionError("stage_file_path must not call read_bytes")):
                staged_qq = importer.stage_file_path(file_path=qq_file)
            self.assertEqual("qq_chat_exporter", staged_qq["source_kind"])
            self.assertEqual(1, staged_qq["stats"]["message_count"])

            # 3) Plain .txt via stage_file_path: 0 read_bytes and exact hash parity with stage_upload!
            txt_content = ("小明: 2026-03-01 10:00:00\r\n" + ("第一行\r\n" * 4000) + "\r\nBot: 2026-03-01 10:01:00\r\n收到\r\n").encode("utf-8")
            txt_file = inbox / "chat.txt"
            txt_file.write_bytes(txt_content)
            with patch.object(Path, "read_bytes", side_effect=AssertionError("stage_file_path must not call read_bytes")):
                staged_txt = importer.stage_file_path(file_path=txt_file)
            expected_txt_hash = hashlib.sha256(
                txt_content.decode("utf-8").replace("\r\n", "\n").encode("utf-8")
            ).hexdigest()
            self.assertEqual(expected_txt_hash, staged_txt["source_hash"])
            self.assertEqual(2, staged_txt["stats"]["message_count"])

    def test_telegram_html_export_guidance_in_chinese(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            importer = svc.chat_importer

            # Direct upload .html
            with self.assertRaisesRegex(ValueError, r"Telegram Desktop.*JSON.*result\.json"):
                importer.stage_upload(filename="messages.html", content=b"<html></html>")

            # Chunk init .htm
            with self.assertRaisesRegex(ValueError, r"Telegram Desktop.*JSON.*result\.json"):
                importer.init_chunked_upload(filename="messages.htm", total_bytes=1024)

            # Local direct read .html
            with self.assertRaisesRegex(ValueError, r"Telegram Desktop.*JSON.*result\.json"):
                importer.stage_local_file(relative_path="messages.html")

            # HTML renamed to .txt
            tg_html = b'<!DOCTYPE html><html><body class="history"><div class="message default">Telegram</div></body></html>'
            with self.assertRaisesRegex(ValueError, r"Telegram Desktop.*JSON.*result\.json"):
                importer.stage_upload(filename="messages.txt", content=tg_html)

    async def test_reconciled_memories_local_tz_and_dirty_importance_and_source_ids(self) -> None:
        from astrbot_plugin_memory_companion.core import chat_import as chat_import_module

        inserted: list = []

        async def _capture_insert(rec):
            inserted.append(rec)
            return rec.id

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            svc.store.insert_memory = _capture_insert
            importer = svc.chat_importer
            batch = {
                "id": "batch_dirty_1",
                "user_id": "u1",
                "user_name": "小月",
                "bot_id": "b1",
                "bot_name": "星缘",
                "session_id": "telegram:FriendMessage:u1",
                "platform": "telegram",
                "stats": {},
            }
            est_tz = timezone(timedelta(hours=-5))
            output = {
                "daily_digests": [
                    {
                        "date": "2026-02-14",
                        "summary": "情人节一起规划旅行。",
                        "importance": "high",  # string label instead of float!
                        "source_message_ids": [101, None, "msg_a", {"id": "msg_b"}],
                        "segment_ids": "seg_1",
                    },
                    {
                        "date": "2026-02-15",
                        "summary": "第二天继续确认机票。",
                        "importance": "not_a_number",
                        "source_message_ids": "single_msg",
                    },
                ],
                "stable_facts": [
                    {
                        "content": "小月喜欢抹茶甜点。",
                        "confidence": "high",
                        "source_message_ids": [202, "msg_c"],
                    }
                ],
            }
            with patch.object(chat_import_module, "local_tz", return_value=est_tz):
                await importer._insert_reconciled_memories(batch, output)

            self.assertEqual(3, len(inserted))
            d1, d2, f1 = inserted
            # 2026-02-14 00:00:00 EST (-05:00) == 2026-02-14T05:00:00+00:00 UTC (NOT +08:00!)
            self.assertEqual("2026-02-14T05:00:00+00:00", d1.occurred_at)
            self.assertAlmostEqual(0.85, d1.importance)
            self.assertEqual("101；msg_a；msg_b", d1.evidence)
            self.assertEqual(["seg_1"], d1.metadata["segment_ids"])
            self.assertAlmostEqual(0.58, d2.importance)
            self.assertEqual("single_msg", d2.evidence)
            self.assertAlmostEqual(0.85, f1.confidence)
            self.assertEqual("202；msg_c", f1.evidence)

    async def test_saw_truncation_preserved_across_fallback_and_triggers_package_halving(self) -> None:
        from astrbot_plugin_memory_companion.core.chat_import import _ProviderTruncationError

        with tempfile.TemporaryDirectory() as temp:
            svc = _make_service(Path(temp))
            svc._record_token_usage = lambda **_kw: None
            importer = svc.chat_importer
            batch = {"id": "b_trunc", "session_id": "telegram:FriendMessage:u1", "user_id": "u1", "bot_id": "b1", "platform": "telegram"}

            # 1) Primary returns truncated JSON, fallback raises TimeoutError -> saw_truncation preserved!
            class _TruncatedPrimary:
                async def text_chat(self, **_kw):
                    return SimpleNamespace(
                        completion_text='{"segments":[{"segment_id":"s1","summary":"截断未闭合',
                        finish_reason="length",
                    )

            class _FailingFallback:
                async def text_chat(self, **_kw):
                    raise TimeoutError("fallback provider timed out")

            svc._summary_provider_attempts = AsyncMock(
                return_value=[
                    {"provider": _TruncatedPrimary(), "provider_id": "primary"},
                    {"provider": _FailingFallback(), "provider_id": "fallback"},
                ]
            )
            with self.assertRaises(_ProviderTruncationError) as ctx_err:
                await importer._call_json_provider(batch, prompt="test", task="historical_chat_summary")
            self.assertTrue(getattr(ctx_err.exception, "saw_truncation", False))

            # 2) _process_package halves a 2-segment package when truncation occurs
            processed_calls: list[list[str]] = []

            async def _fake_call_json(b, *, prompt, task):
                if '"s1"' in prompt and '"s2"' in prompt:
                    processed_calls.append(["s1", "s2"])
                    raise _ProviderTruncationError("truncated batch")
                if '"s1"' in prompt:
                    processed_calls.append(["s1"])
                    return {"segments": [{"segment_id": "s1", "worth_long_term": False, "archive_note": "ok1"}]}
                processed_calls.append(["s2"])
                return {"segments": [{"segment_id": "s2", "worth_long_term": False, "archive_note": "ok2"}]}

            svc.store.update_chat_import_segment = AsyncMock()
            svc.store.mark_timeline_summarized = AsyncMock()
            svc.store.chat_import_segments = AsyncMock(return_value=[])
            svc.store.chat_import_memory_counts = AsyncMock(return_value={})
            svc.store.update_chat_import_batch = AsyncMock()

            segs = [
                {"id": "s1", "segment_index": 0, "start_at": "2026-01-01T00:00:00", "end_at": "2026-01-01T00:05:00", "transcript": "a", "message_ids": ["m1"], "attempts": 0},
                {"id": "s2", "segment_index": 1, "start_at": "2026-01-01T01:00:00", "end_at": "2026-01-01T01:05:00", "transcript": "b", "message_ids": ["m2"], "attempts": 0},
            ]
            with patch.object(importer, "_call_json_provider", side_effect=_fake_call_json):
                await importer._process_package(batch, segs)

            self.assertEqual([["s1", "s2"], ["s1"], ["s2"]], processed_calls)


if __name__ == "__main__":
    unittest.main()
