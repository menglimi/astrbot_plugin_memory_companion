"""开场动画的行为守护（无渲染器验证）。

必须成立的性质：

1. **不吃点击** —— `.intro` 的 `pointer-events` 恒为 none。
2. **不靠 JS 收尾** —— 最后一帧 keyframe 自带 `visibility:hidden`。
3. **每次整页加载都播放 2 秒** —— 不再用会话存储或减少动效分支提前摘掉幕布；
   旧逻辑在 WebView/iframe 里可能因 sessionStorage 抛错而直接跳过动画。

第 3 条用真实的内联脚本 + 最小 DOM 桩在 node 里跑。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "pages" / "记忆面板"
LEGACY_HTML = PANEL / "legacy.html"
APP_CSS = PANEL / "app.css"
INTRO_TITLE = "我会牢牢记住你"

DRIVER = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
const code = scripts.find((s) => s.includes('getElementById("intro")'));
if (!code) { console.error("NO_INTRO_SCRIPT"); process.exit(2); }

function run({ fireAnimationEnd, advanceToTimeout, wrongTarget }) {
  const listeners = {};
  let timers = [];
  const node = {
    parentNode: {
      removeChild(child) { child.removed = true; this.child = null; },
    },
    removed: false,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
  };
  const bodyClasses = [];
  const sandbox = {
    window: {
      setTimeout: (fn) => { timers.push(fn); return timers.length; },
    },
    document: {
      getElementById: (id) => (id === "intro" ? node : null),
      body: { classList: { add: (c) => bodyClasses.push(c) } },
    },
  };
  const names = Object.keys(sandbox);
  const values = names.map((n) => sandbox[n]);
  new Function(...names, code)(...values);
  if (fireAnimationEnd) {
    const event = {
      target: wrongTarget ? {} : node,
      animationName: "intro-veil",
    };
    (listeners.animationend || []).forEach((fn) => fn(event));
  }
  if (advanceToTimeout) timers.forEach((fn) => fn());
  return { removed: node.removed, timerCount: timers.length, classes: bodyClasses };
}

const out = {
  normalThenAnimationEnd: run({ fireAnimationEnd: true }),
  wrongTargetAnimationEnd: run({ fireAnimationEnd: true, wrongTarget: true }),
  normalNoEvent: run({}),
  normalTimeoutFallback: run({ advanceToTimeout: true }),
};
console.log(JSON.stringify(out));
"""


class IntroAnimationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = LEGACY_HTML.read_text(encoding="utf-8")
        cls.css = APP_CSS.read_text(encoding="utf-8")

    def test_title_is_given_immediately_on_first_screen(self) -> None:
        self.assertIn(f'class="intro-title">{INTRO_TITLE}<', self.html)
        body_at = self.html.index("<body>")
        intro_at = self.html.index('class="intro"')
        self.assertLess(body_at, intro_at, "开场遮罩必须紧跟 <body>，否则会闪一下面板")

    def test_overlay_never_swallows_clicks(self) -> None:
        block = re.search(r"\.intro \{[^}]*\}", self.css)
        self.assertIsNotNone(block, "找不到 .intro 规则")
        self.assertIn("pointer-events: none", block.group(0))

    def test_overlay_hides_itself_without_javascript(self) -> None:
        veil = re.search(r"@keyframes intro-veil \{([\s\S]*?)\n\}", self.css)
        self.assertIsNotNone(veil, "找不到 intro-veil 关键帧")
        self.assertIn("visibility: hidden", veil.group(1), "最后一帧必须自己隐藏遮罩")
        rule = re.search(r"\.intro \{[^}]*\}", self.css).group(0)
        self.assertRegex(rule, r"animation:\s*intro-veil[^;]*\bforwards\b")

    def test_reduced_motion_does_not_hide_intro(self) -> None:
        self.assertNotIn(".intro { display: none; }", self.css)
        self.assertNotIn("prefers-reduced-motion", self.html)

    def test_css_defines_every_keyframe_it_uses(self) -> None:
        used = set(re.findall(r"animation:\s*(intro-[a-z]+)", self.css))
        defined = set(re.findall(r"@keyframes\s+(intro-[a-z]+)", self.css))
        self.assertTrue(used, "开场动画没有被 CSS 引用，规则可能写错了位置")
        self.assertEqual(set(), used - defined, "引用了不存在的关键帧")

    def test_title_has_a_solid_colour_fallback(self) -> None:
        base = re.search(r"\.intro-title \{[^}]*\}", self.css)
        self.assertIsNotNone(base)
        self.assertIn("color: var(--text)", base.group(0), "标题必须有实色兜底")
        self.assertNotIn("-webkit-text-fill-color", base.group(0))
        guarded = re.search(r"@supports[^}]*\{\s*\.intro-title \{[^}]*\}", self.css)
        self.assertIsNotNone(guarded, "扫描光必须包在 @supports 里")
        self.assertIn("-webkit-text-fill-color: transparent", guarded.group(0))

    @unittest.skipIf(shutil.which("node") is None, "容器/CI 没有 node，跳过行为断言")
    def test_intro_script_cleans_up_without_session_or_motion_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            driver = Path(tmp) / "probe.js"
            driver.write_text(DRIVER, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(driver), str(LEGACY_HTML)],
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertNotEqual(proc.returncode, 2, f"没找到开场脚本：{proc.stderr.strip()}")
        import json

        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(out["normalThenAnimationEnd"]["removed"], "动画结束必须摘掉节点")
        self.assertEqual(1, out["normalThenAnimationEnd"]["timerCount"])
        self.assertFalse(
            out["wrongTargetAnimationEnd"]["removed"],
            "子元素冒泡的 animationend 不能提前摘掉幕布",
        )
        self.assertFalse(out["normalNoEvent"]["removed"])
        self.assertTrue(out["normalTimeoutFallback"]["removed"], "超时兜底必须摘掉节点")
        self.assertIn("intro-played", out["normalThenAnimationEnd"]["classes"])


if __name__ == "__main__":
    unittest.main()
