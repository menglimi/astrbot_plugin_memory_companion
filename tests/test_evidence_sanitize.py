# -*- coding: utf-8 -*-
"""Tests for protocol-markup evidence sanitization and boundary safety."""
from __future__ import annotations

import sqlite3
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
from astrbot_plugin_memory_companion.core.atlas_service import AtlasService  # noqa: E402
from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge, serialize_memory  # noqa: E402
from astrbot_plugin_memory_companion.core.config import ConfigView  # noqa: E402
from astrbot_plugin_memory_companion.core.evidence_sanitize import (  # noqa: E402
    sanitize_evidence_display_text,
    sanitize_protocol_markup,
)
from astrbot_plugin_memory_companion.core.models import MemoryRecord  # noqa: E402
from astrbot_plugin_memory_companion.page_api import PluginPageApi  # noqa: E402


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.payload = payload
        self.json = payload
        self.status_code = status_code


class EvidenceSanitizeTests(unittest.IsolatedAsyncioTestCase):
    def test_static_no_pc_reply_literal_in_service_or_capture_runtime(self) -> None:
        """Keep core/service.py, core/runtime/*.py, and core/capture_runtime.py free of raw outbound reply tags."""
        forbidden = "<" + "pc_reply"
        targets = [ROOT / "core" / "capture_runtime.py", ROOT / "core" / "service.py", *sorted((ROOT / "core" / "runtime").glob("*.py"))]
        for path in targets:
            src = path.read_text(encoding="utf-8")
            self.assertNotIn(forbidden, src, f"Forbidden literal found in {path.relative_to(ROOT)}")

    def test_tiered_protocol_sanitization_and_boundary_safety(self) -> None:
        # Tier A metadata + Tier C split + mention IDs + Tier D reply chain
        raw = (
            '<pc_history_media records="1" />'
            "<pc_meta>{\"tone\":\"warm\"}</pc_meta>"
            "<think>内部推演不要展示</think>"
            "@爱你宝宝(3215751695) 你们聊啥呢"
            "<<PRIVATE_COMPANION_SPLIT>>"
            "@老锤子(3205383066) @小花(猫)(12345678) 刚发了图"
            " [引用链上下文] 直接被引用: [图片]；第2层引用: @天若有晴(1832355519) 问姓名"
            "<pc_boundary_flag reason=\"none\" /><pc_turn_done/><personality_sync>{}</personality_sync>"
            "<!-- private_companion_trace: 42 -->[[TTSBLOCK:abc]][[PCTTS:xyz]]<timer>5m</timer><tts>hi</tts>"
        )
        cleaned = sanitize_evidence_display_text(raw, limit=520)
        for leaked in (
            "<pc_",
            "PRIVATE_COMPANION_SPLIT",
            "<think>",
            "3215751695",
            "3205383066",
            "12345678",
            "1832355519",
            "[引用链上下文]",
            "personality_sync",
            "TTSBLOCK",
            "PCTTS",
            "<timer>",
            "<tts>",
        ):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("@爱你宝宝 你们聊啥呢", cleaned)
        self.assertIn("@老锤子 @小花(猫) 刚发了图", cleaned)
        self.assertIn("引用：[图片]", cleaned)
        self.assertIn("更早引用：@天若有晴 问姓名", cleaned)
        self.assertIn("\n", cleaned)

        # Tier B unwrap keeps dialogue body intact
        wrapped = (
            "<" + "pc_reply slot=\"1\">第一句真实群聊回复</" + "pc_reply>"
            "<pc_seg>第二句真实分段</pc_seg><pc_voice>语音文本</pc_voice>"
        )
        unwrapped = sanitize_evidence_display_text(wrapped, limit=520)
        self.assertEqual("第一句真实群聊回复\n第二句真实分段\n语音文本", unwrapped)

        # <pc_tts> smart fallback: dropped when visible text exists, unwrapped when sole content
        self.assertEqual(
            "早安呀",
            sanitize_evidence_display_text("早安呀<pc_tts>早安呀</pc_tts>", limit=200),
        )
        self.assertEqual(
            "早安呀，起床啦",
            sanitize_evidence_display_text("<pc_tts>早安呀，起床啦</pc_tts>", limit=200),
        )

    def test_unclosed_think_in_user_prose_never_truncated_and_normal_symbols_preserved(self) -> None:
        prose = "今天试了 DeepSeek 的 <think> 标签效果真好，活动(10000) 和 (20260) 还有 <3 与 <<白色相簿2>> 都正常"
        cleaned = sanitize_evidence_display_text(prose, limit=520)
        self.assertEqual(prose, cleaned)

        # Single-line timeline mode preserves exact space replacement for PRIVATE_COMPANION_SPLIT
        timeline = sanitize_protocol_markup(
            "早安呀<<PRIVATE_COMPANION_SPLIT>>昨晚睡得好吗？",
            preserve_newlines=False,
            truncate_unclosed_think=True,
        )
        self.assertEqual("早安呀 昨晚睡得好吗？", " ".join(timeline.split()))

    async def test_serialize_memory_and_page_api_and_bridge_write_path(self) -> None:
        rec = MemoryRecord(
            id="m-san-1",
            content="群聊里讨论了名字",
            evidence=(
                '<pc_history_media records="1" />'
                "@老锤子(3205383066) 问名字<<PRIVATE_COMPANION_SPLIT>>[引用链上下文] 直接被引用: [图片]"
            ),
            metadata={
                "key_facts_with_refs": [
                    {
                        "fact": "老锤子询问名字",
                        "refs": ["ev-1"],
                        "evidence": [
                            {
                                "ref": "ev-1",
                                "quote": "<pc_meta>{}</pc_meta>@老锤子(3205383066) 你叫什么呀<<PRIVATE_COMPANION_SPLIT>>快说",
                            }
                        ],
                    }
                ]
            },
        )
        payload = serialize_memory(rec)
        self.assertNotIn("<pc_history_media", payload["evidence_preview"])
        self.assertNotIn("3205383066", payload["evidence_preview"])
        self.assertIn("@老锤子 问名字", payload["evidence_preview"])
        self.assertIn("引用：[图片]", payload["evidence_preview"])

        fact_ev = payload["key_facts_with_refs"][0]["evidence"][0]["quote"]
        self.assertEqual("@老锤子 你叫什么呀 快说", fact_ev)

        # page_api /memory?include_evidence=1 sanitizes by default; raw_evidence=1 keeps raw DB text
        store = types.SimpleNamespace(get_memory=AsyncMock(return_value=rec))
        plugin = types.SimpleNamespace(
            service=types.SimpleNamespace(config=ConfigView({}), store=store)
        )
        api = PluginPageApi(plugin)
        req_clean = types.SimpleNamespace(args={"id": "m-san-1", "include_evidence": "1"}, headers={})
        req_raw = types.SimpleNamespace(
            args={"id": "m-san-1", "include_evidence": "1", "raw_evidence": "1"},
            headers={},
        )
        with (
            patch.object(page_api_module, "request", req_clean),
            patch.object(page_api_module, "jsonify", side_effect=lambda p: _FakeResponse(p)),
        ):
            r_clean = await api.memory_detail()
        self.assertNotIn("<pc_history_media", r_clean.payload["memory"]["evidence"])
        self.assertIn("@老锤子 问名字", r_clean.payload["memory"]["evidence"])

        with (
            patch.object(page_api_module, "request", req_raw),
            patch.object(page_api_module, "jsonify", side_effect=lambda p: _FakeResponse(p)),
        ):
            r_raw = await api.memory_detail()
        self.assertIn("<pc_history_media", r_raw.payload["memory"]["evidence"])

        # Write side: record_shared_experience sanitizes protocol markup in content & metadata
        captured: dict = {}

        async def _fake_record_external_event(**kwargs):
            captured.update(kwargs)
            return "mem-shared-1"

        bridge = MemoryCompanionBridge(types.SimpleNamespace(record_external_event=_fake_record_external_event))
        mid = await bridge.record_shared_experience(
            content="<pc_meta>{}</pc_meta>一起看了电影<<PRIVATE_COMPANION_SPLIT>>很开心",
            experience_type="watch",
            user_id="u1",
            metadata={"evidence": "<pc_history_media records=\"1\" />@小明(12345678) 电影好看"},
        )
        self.assertEqual("mem-shared-1", mid)
        self.assertEqual("一起看了电影 很开心", captured["content"])
        self.assertEqual("@小明 电影好看", captured["metadata"]["evidence"])

    def test_atlas_service_edge_evidence_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "mem.db"
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            conn.execute(
                """
                CREATE TABLE knowledge_edges (
                    id TEXT PRIMARY KEY,
                    source_node_id TEXT,
                    target_node_id TEXT,
                    relation_type TEXT,
                    confidence REAL,
                    evidence TEXT,
                    source_memory_id TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO knowledge_edges VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "e1",
                    "n1",
                    "n2",
                    "mentions",
                    0.9,
                    '<pc_history_media records="1" />@悲元淳熙(175190288) 聊起了白学<<PRIVATE_COMPANION_SPLIT>>[引用链上下文] 直接被引用: 留雪',
                    "m1",
                ),
            )
            conn.commit()
            edges = AtlasService._fetch_edge_evidence_sync(conn, ["e1"])
            conn.close()
            ev = edges["e1"]["evidence"]
            self.assertNotIn("<pc_history_media", ev)
            self.assertNotIn("175190288", ev)
            self.assertNotIn("PRIVATE_COMPANION_SPLIT", ev)
            self.assertIn("@悲元淳熙 聊起了白学", ev)
            self.assertIn("引用：留雪", ev)


if __name__ == "__main__":
    unittest.main()
