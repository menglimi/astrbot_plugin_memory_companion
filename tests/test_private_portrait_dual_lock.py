"""Regression tests for private-chat portrait dual-lock fix and atmosphere-hint typo."""
from __future__ import annotations

import unittest

from .package_bootstrap import bootstrap_package

bootstrap_package()

from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.portrait import (
    classify_sensitivity,
    cross_scene_whitelisted_fact,
    deterministic_memory_sensitivity,
)


class PrivatePortraitDualLockTests(unittest.TestCase):
    def test_benign_idioms_not_false_positive_locked_while_redlines_hold(self) -> None:
        for benign in ("打游戏自杀式掉分太好笑了", "这是流量密码也是财富密码", "我的Steam账号换头像了"):
            with self.subTest(benign=benign):
                self.assertEqual(
                    "low",
                    classify_sensitivity(benign, scope="private", portrait_allow_owner_sensitivity_override=True),
                )
                self.assertEqual(
                    "internal",
                    deterministic_memory_sensitivity(
                        benign,
                        scope="private",
                        portrait_allow_owner_sensitivity_override=True,
                    ),
                )

        # Acute crisis and explicit credentials stay strictly locked
        self.assertEqual("restricted", deterministic_memory_sensitivity("最近觉得活着没意思想轻生", scope="private"))
        self.assertEqual("restricted", deterministic_memory_sensitivity("他说有自杀念头", scope="private"))
        self.assertEqual("private", deterministic_memory_sensitivity("密码是12345678", scope="private"))
        self.assertEqual(
            "high",
            classify_sensitivity("我的密码是 abc12345", scope="private", portrait_allow_owner_sensitivity_override=True),
        )

    def test_private_owner_override_unlocks_high_personal_facts_but_group_stays_blocked(self) -> None:
        for dim, text in (
            ("health", "最近感冒去医院开了感冒药"),
            ("finance", "下个月发工资准备还一部分房贷"),
            ("relationship", "和家里人约好周末一起吃饭"),
        ):
            with self.subTest(dim=dim):
                self.assertTrue(
                    cross_scene_whitelisted_fact(
                        dimension=dim,
                        claim_summary=text,
                        sensitivity="high",
                        source_scope="private",
                        target_scope="private",
                        llm_cross_scene_safe=True,
                        portrait_allow_owner_sensitivity_override=True,
                    )
                )
                self.assertFalse(
                    cross_scene_whitelisted_fact(
                        dimension=dim,
                        claim_summary=text,
                        sensitivity="high",
                        source_scope="private",
                        target_scope="group:qq:10001",
                        llm_cross_scene_safe=True,
                        portrait_allow_owner_sensitivity_override=True,
                    )
                )

    def test_atmosphere_hint_typo_and_neutral_mood_fixed(self) -> None:
        sad_hint = InjectionComposer._atmosphere_hint("neutral", 0.1, "难过", 50.0)
        self.assertIn("安慰自己", sad_hint)
        self.assertNotIn("安惑自己", sad_hint)
        self.assertEqual("", InjectionComposer._atmosphere_hint("neutral", 0.1, "neutral", 50.0))


if __name__ == "__main__":
    unittest.main()
