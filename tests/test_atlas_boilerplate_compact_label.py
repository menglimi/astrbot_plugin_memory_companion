# -*- coding: utf-8 -*-
"""Regression tests for boilerplate-free semantic cluster/memory label compaction."""
from __future__ import annotations

import unittest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

bootstrap_package()

from astrbot_plugin_memory_companion.core.atlas_service import _compact_label  # noqa: E402
from astrbot_plugin_memory_companion.core.sensitive_data import redact_sensitive_text  # noqa: E402


class AtlasBoilerplateLabelTests(unittest.TestCase):
    def test_compact_label_strips_narrative_boilerplate_before_truncation(self) -> None:
        cases = [
            (
                "Bot 主动向 小明 发送：今晚一起去吃寿喜烧顺便聊聊新游戏进展吧",
                "今晚一起去吃寿喜烧",
                "Bot 主动向",
            ),
            (
                "Bot 主动联系对方时说：记得带伞，天气预报说傍晚会下大雨",
                "记得带伞",
                "Bot 主动联系",
            ),
            (
                "Bot 在 2026-08-02 凌晨 01:15 向星野发送：周末一起去天文馆看星空展",
                "周末一起去天文馆",
                "Bot 在 2026",
            ),
            (
                "用户本轮图片视觉摘要：图片类型：手冲咖啡滤杯与耶加雪菲咖啡豆特写",
                "手冲咖啡滤杯",
                "图片视觉摘要",
            ),
            (
                "我在 游戏交流群 群里看到：大家在讨论暗黑4新赛季的游侠配装思路",
                "大家在讨论暗黑4新赛季",
                "我在 游戏交流群",
            ),
            (
                "2026年8月2日晚上9点，Bot 主动向 阿白 说：图片视觉摘要：图片类型：夕阳下的海边灯塔",
                "夕阳下的海边灯塔",
                "图片类型",
            ),
        ]
        for raw, expected_sub, forbidden_sub in cases:
            with self.subTest(raw=raw):
                out = _compact_label(raw, max_chars=18)
                self.assertIn(expected_sub, out)
                self.assertNotIn(forbidden_sub, out)
                self.assertLessEqual(len(out), 18)

    def test_redaction_runs_before_boilerplate_stripping(self) -> None:
        raw = "Bot 主动向 小明 发送：秘钥 sk-1234567890abcdef1234567890abcdef 晚饭吃拉面"
        safe_content = redact_sensitive_text(raw)
        label = _compact_label(safe_content, max_chars=28)
        self.assertNotIn("Bot 主动向", label)
        self.assertNotIn("sk-1234567890abcdef", label)
        self.assertIn("晚饭吃拉面", label)


if __name__ == "__main__":
    unittest.main()
