from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PanelIntroAndDefaultsTests(unittest.TestCase):
    def test_intro_plays_on_every_load_without_storage_or_motion_skip(self) -> None:
        html = (ROOT / "pages" / "记忆面板" / "legacy.html").read_text(encoding="utf-8")
        script = next(
            part.split("</script>", 1)[0]
            for part in html.split("<script>")[1:]
            if "getElementById(\"intro\")" in part
        )
        self.assertNotIn("sessionStorage", script)
        self.assertNotIn("prefers-reduced-motion", script)
        self.assertNotIn("matchMedia", script)
        self.assertIn("intro-played", script)
        self.assertIn("intro-veil", script)
        self.assertIn("setTimeout(drop, 4000)", script)
        self.assertIn('id="intro"', html)
        self.assertIn("2.7.0-r311", html)

    def test_intro_css_keeps_two_second_animation(self) -> None:
        css = (ROOT / "pages" / "记忆面板" / "app.css").read_text(encoding="utf-8")
        self.assertIn("animation: intro-veil 2s", css)
        self.assertNotIn(".intro { display: none; }", css)

    def test_defaults_and_switch_placement(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        vis = schema["visibility"]["items"]
        self.assertTrue(vis["private_memory_association_enabled"]["default"])
        self.assertTrue(vis["allow_group_public_in_private"]["default"])
        self.assertIn("search_aliases", vis["private_memory_association_enabled"])
        main = schema["conversation_memory"]["items"]
        advanced = schema["conversation_memory_advanced"]["items"]
        for key in (
            "group_actor_relevance_guard_enabled",
            "cross_window_recent_continuity_enabled",
            "cross_window_recent_minutes",
            "cross_window_recent_event_limit",
        ):
            self.assertIn(key, main)
            self.assertNotIn(key, advanced)
        service = (ROOT / "core" / "service.py").read_text(encoding="utf-8")
        self.assertIn('self.config.bool("visibility.private_memory_association_enabled", True)', service)
        self.assertIn('self.config.bool("visibility.allow_group_public_in_private", True)', service)


if __name__ == "__main__":
    unittest.main()
