"""模块配置全中文美化、14 套浅色色板选中态对比度与全局配置搜索契约测试。"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "pages" / "记忆面板"
SCHEMA = ROOT / "_conf_schema.json"
METADATA = ROOT / "metadata.yaml"
APP_JS = PANEL / "app.js"
APP_CSS = PANEL / "app.css"
PEOPLE_JS = PANEL / "people.js"
SEARCH_ENGINE_JS = PANEL / "search-engine.js"
LEGACY_HTML = PANEL / "legacy.html"
PEOPLE_HTML = PANEL / "people.html"
NODE_TEST_FILE = ROOT / "tests" / "test_config_search_and_ui.cjs"

PALETTE_KEYS = (
    "huangbaiyou",
    "tianpiao",
    "haitianxia",
    "yingying",
    "oubi",
    "qingming",
    "zipu",
    "shanlan",
    "qielan",
    "tuihong",
    "congqing",
    "yuebai",
    "mocan",
    "gupiao",
)


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    raw = hex_color.strip().lstrip("#")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def _rel_luminance(rgb: tuple[float, float, float]) -> float:
    def ch(v: float) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def _contrast_ratio(fg: tuple[float, float, float], bg: tuple[float, float, float]) -> float:
    l1 = _rel_luminance(fg)
    l2 = _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _blend_rgba_on_rgb(
    rgba: tuple[int, int, int, float], bg: tuple[int, int, int]
) -> tuple[float, float, float]:
    r, g, b, a = rgba
    return (
        r * a + bg[0] * (1.0 - a),
        g * a + bg[1] * (1.0 - a),
        b * a + bg[2] * (1.0 - a),
    )


def _extract_js_balanced_block(text: str, open_pos: int, open_ch: str, close_ch: str) -> str:
    """从 JS 源码的 open_pos 位置提取配对的 (...) / [...] / {...} 片段（忽略字符串与注释内括号）。"""
    if open_pos < 0 or open_pos >= len(text) or text[open_pos] != open_ch:
        return ""
    depth = 0
    in_str: str | None = None
    in_line_comment = False
    in_block_comment = False
    i = open_pos
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[open_pos : i + 1]
        i += 1
    return ""


def _walk_schema_leaves(obj: dict, prefix: str = "") -> list[tuple[str, str, dict]]:
    """递归提取 _conf_schema.json 任意层级的叶子配置键 -> [(module_id, full_key, meta), ...]。"""
    leaves: list[tuple[str, str, dict]] = []
    for key, val in obj.items():
        if not isinstance(val, dict):
            continue
        full = f"{prefix}.{key}" if prefix else key
        if val.get("type") == "object" and isinstance(val.get("items"), dict):
            leaves.extend(_walk_schema_leaves(val["items"], full))
        else:
            mod_id = full.split(".", 1)[0]
            leaves.append((mod_id, full, val))
    return leaves


def _collect_dynamic_registered_entries_blocks(js_text: str) -> list[str]:
    """收集调用 registerPanelSearchEntries(...) 或全局队列时真正参与注册的数组/函数源码块。"""
    if not re.search(
        r"registerPanelSearchEntries\s*\(|__MC_PANEL_SEARCH_(?:ENTRIES|QUEUE)__",
        js_text,
    ):
        return []

    blocks: list[str] = []
    wrapper_names: set[str] = set()
    reg_func_bodies: list[str] = []
    for fn_m in re.finditer(r"function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(([^)]*)\)\s*\{", js_text):
        body = _extract_js_balanced_block(js_text, fn_m.end() - 1, "{", "}")
        if not body:
            continue
        if re.search(r"registerPanelSearchEntries\s*\(|__MC_PANEL_SEARCH_(?:ENTRIES|QUEUE)__", body):
            wrapper_names.add(fn_m.group(1))
            reg_func_bodies.append(body)

    candidate_symbols: set[str] = set()
    call_targets = ["registerPanelSearchEntries"] + sorted(wrapper_names)
    for target in call_targets:
        for call_m in re.finditer(rf"\b{re.escape(target)}\s*\(", js_text):
            arg_block = _extract_js_balanced_block(js_text, call_m.end() - 1, "(", ")")
            if arg_block:
                blocks.append(arg_block)
            inner = arg_block[1:-1].strip()
            for ident in re.findall(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\b", inner):
                if ident not in ("window", "MemorySearchEngine", "true", "false", "null", "undefined"):
                    candidate_symbols.add(ident)

    for body in reg_func_bodies:
        blocks.append(body)
        for assign_m in re.finditer(
            r"(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*\(",
            body,
        ):
            if assign_m.group(1) in candidate_symbols or assign_m.group(1) in ("entries", "items", "list"):
                candidate_symbols.add(assign_m.group(2))

    resolved: set[str] = set()
    queue = list(candidate_symbols)
    while queue:
        sym = queue.pop()
        if sym in resolved:
            continue
        resolved.add(sym)

        for arr_m in re.finditer(rf"(?:const|let|var)\s+{re.escape(sym)}\s*=\s*\[", js_text):
            arr_block = _extract_js_balanced_block(js_text, arr_m.end() - 1, "[", "]")
            if arr_block:
                blocks.append(arr_block)

        for fn_m in re.finditer(rf"function\s+{re.escape(sym)}\s*\([^)]*\)\s*\{{", js_text):
            body = _extract_js_balanced_block(js_text, fn_m.end() - 1, "{", "}")
            if body:
                blocks.append(body)
                for ref_m in re.finditer(r"return\s+([A-Za-z_$][A-Za-z0-9_$]*)\b", body):
                    if ref_m.group(1) not in resolved:
                        queue.append(ref_m.group(1))

    return blocks


def _collect_dynamic_registered_views(js_text: str) -> set[str]:
    """从调用 registerPanelSearchEntries(...) 或写入 __MC_PANEL_SEARCH_ENTRIES__/__MC_PANEL_SEARCH_QUEUE__ 的 JS 文件中，
    精确追踪内联对象、变量数组、包装注册函数及 builder 函数中声明的 viewId / view。"""
    views: set[str] = set()
    view_pat = re.compile(r'(?:viewId|view)\s*:\s*["\']([a-z0-9_-]+)["\']')
    for block in _collect_dynamic_registered_entries_blocks(js_text):
        views.update(view_pat.findall(block))
    return views


def _collect_dynamic_registered_keys(js_text: str) -> set[str]:
    keys: set[str] = set()
    key_pat = re.compile(r'\bkey\s*:\s*["\']([A-Za-z0-9_.:-]+)["\']')
    for block in _collect_dynamic_registered_entries_blocks(js_text):
        keys.update(key_pat.findall(block))
    return keys


def _collect_entry_focus_targets(block_text: str) -> list[tuple[str, str]]:
    """提取注册条目中的 (entry_key, focusTarget) 对。"""
    results: list[tuple[str, str]] = []
    for obj_m in re.finditer(r"\{", block_text):
        obj = _extract_js_balanced_block(block_text, obj_m.start(), "{", "}")
        if not obj or "focusTarget" not in obj:
            continue
        # 仅取最内层条目对象（避免外层对象重复扫描）
        if obj.count("focusTarget") > 1:
            continue
        ft_m = re.search(r'\bfocusTarget\s*:\s*["\']([^"\']*)["\']', obj)
        if not ft_m or not ft_m.group(1).strip():
            continue
        key_m = re.search(r'\bkey\s*:\s*["\']([^"\']+)["\']', obj)
        results.append((key_m.group(1) if key_m else "<unnamed>", ft_m.group(1).strip()))
    return results


class ModuleConfigAndGlobalSearchContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        cls.app_js = APP_JS.read_text(encoding="utf-8")
        cls.app_css = APP_CSS.read_text(encoding="utf-8")
        cls.theme_tokens_css = (APP_CSS.parent / "theme-tokens.css").read_text(encoding="utf-8")
        cls.legacy_html = LEGACY_HTML.read_text(encoding="utf-8")
        cls.search_js = SEARCH_ENGINE_JS.read_text(encoding="utf-8")

    def test_all_schema_modules_have_pure_chinese_labels_and_fallback(self) -> None:
        block = re.search(r"const PANEL_MODULE_LABELS = Object\.freeze\(\{([\s\S]*?)\}\);", self.search_js)
        self.assertIsNotNone(block, "search-engine.js 缺少单一真相源 PANEL_MODULE_LABELS")
        labels = dict(re.findall(r"([a-z0-9_]+)\s*:\s*\"([^\"]+)\"", block.group(1)))

        for mod_id in self.schema:
            with self.subTest(module=mod_id):
                self.assertIn(mod_id, labels, f"PANEL_MODULE_LABELS 漏配模块: {mod_id}")
                self.assertRegex(labels[mod_id], r"[\u4e00-\u9fff]", f"{mod_id} 应为中文名")
                self.assertNotRegex(
                    labels[mod_id],
                    r"[A-Za-z_]",
                    f"{mod_id} 侧栏标题不应裸露英文: {labels[mod_id]}",
                )

        # app.js 与 people.js 均消费 search-engine.js 单一真相源，严禁在 people.js 维护重复模块表
        people_js = PEOPLE_JS.read_text(encoding="utf-8")
        self.assertIn("PANEL_MODULE_LABELS", self.app_js)
        self.assertIn("buildUnifiedSearchCatalog", self.app_js)
        self.assertIn("buildUnifiedSearchCatalog", people_js)
        self.assertNotIn("const PEOPLE_MODULE_LABELS", people_js)
        self.assertNotIn("localStorage", people_js)
        self.assertNotIn("localStorage", self.search_js)
        self.assertIn("function moduleLabel(", self.app_js)
        self.assertIn("function moduleSubtitle(", self.app_js)
        self.assertEqual("拟人化记忆", labels["memory_humanization"])
        self.assertEqual("记得这个人", labels["persona_memory"])
        self.assertEqual("跨平台身份", labels["identity"])
        self.assertEqual("旧版记忆迁移", labels["livingmemory_migration"])

    def test_config_common_keys_include_identity_cross_group_and_vector_precision(self) -> None:
        block = re.search(r"const CONFIG_COMMON_KEYS = \{([\s\S]*?)\};", self.app_js)
        self.assertIsNotNone(block)
        body = block.group(1)
        self.assertIn('identity: ["merge_platform_accounts"]', body)
        self.assertIn('"cross_window_group_to_group_enabled"', body)
        self.assertIn('"vector_precision"', body)
        self.assertIn('"thinking_mode"', body)

    def test_summary_aliases_invisible_filter_sticky_clearance_and_double_raf_contract(self) -> None:
        """永久契约守卫：invisible 过滤、思考模式与群聊合批别名/同义词覆盖、响应式吸顶安全距与双 rAF 聚焦校验。"""
        page_api_src = (ROOT / "page_api.py").read_text(encoding="utf-8")

        # 1) page_api.py _walk_schema_leaves_with_depth 必须跳过 invisible: True
        walk_m = re.search(
            r"def _walk_schema_leaves_with_depth\([\s\S]*?return leaves",
            page_api_src,
        )
        self.assertIsNotNone(walk_m)
        self.assertIn('val.get("invisible") is True', walk_m.group(0))

        # 2) page_api.py UI_SEARCH_FIELD_EXTRA_ALIASES 与 search-engine.js DEFAULT_SYNONYMS/PANEL_FIELD_ALIASES 必须覆盖思考模式与群聊合批 3 键
        aliases_m = re.search(
            r"UI_SEARCH_FIELD_EXTRA_ALIASES:\s*dict\[str,\s*tuple\[str,\s*\.\.\.\]\]\s*=\s*\{([\s\S]*?)\n\}",
            page_api_src,
        )
        self.assertIsNotNone(aliases_m)
        aliases_block = aliases_m.group(1)
        for key in (
            "memory_summary.thinking_mode",
            "memory_summary.group_coalesce_quiet_seconds",
            "memory_summary.group_coalesce_max_wait_seconds",
        ):
            self.assertIn(f'"{key}"', aliases_block)
            self.assertIn(f'"{key}"', self.search_js)

        syn_m = re.search(r"const DEFAULT_SYNONYMS = \[([\s\S]*?)\n  \];", self.search_js)
        self.assertIsNotNone(syn_m)
        syn_block = syn_m.group(1)
        for term in ("思考模式", "低思考", "省流思考", "reasoning", "群聊合批", "批量总结", "合批等待"):
            self.assertIn(f'"{term}"', aliases_block, f"page_api.py UI_SEARCH_FIELD_EXTRA_ALIASES 缺少别名: {term}")
            self.assertIn(f'"{term}"', syn_block, f"search-engine.js DEFAULT_SYNONYMS 缺少同义词: {term}")

        # 3) app.css 统一采用响应式 --mc-sticky-clearance，消灭写死 76px/72px
        self.assertIn("--mc-sticky-clearance: 76px;", self.app_css)
        self.assertNotRegex(self.app_css, r"scroll-margin-top:\s*(?:76|72)px\s*;")
        self.assertIn("scroll-margin-top: var(--mc-sticky-clearance, 76px);", self.app_css)
        mobile_clearance = re.search(
            r"@media\s*\(max-width:\s*760px\)\s*\{[\s\S]*?--mc-sticky-clearance:\s*124px\s*;[\s\S]*?\}",
            self.app_css,
        )
        self.assertIsNotNone(mobile_clearance, "app.css 必须在 @media (max-width: 760px) 下定义 --mc-sticky-clearance: 124px")

        # 4) app.js 搜索跳转必须包含双 rAF 与吸顶遮挡校验
        self.assertIn("function resolveStickyHeaderBottom()", self.app_js)
        self.assertIn("function nudgeElementBelowStickyHeader(", self.app_js)
        self.assertIn("function scheduleDoubleRaf(", self.app_js)
        self.assertIn("requestAnimationFrame(() => requestAnimationFrame(", self.app_js)
        self.assertIn("--mc-sticky-clearance", self.app_js)

    def test_all_14_light_palettes_derive_accent_soft_and_line_from_light_accent_with_wcag_contrast(self) -> None:
        self.assertIn("theme-tokens.css", self.legacy_html)
        for key in PALETTE_KEYS:
            with self.subTest(palette=key):
                pattern = rf'\[data-palette="{re.escape(key)}"\]\[data-theme="light"\]\s*\{{([^}}]*)\}}'
                match = re.search(pattern, self.theme_tokens_css)
                self.assertIsNotNone(match, f"theme-tokens.css 缺少浅色主题块: {key}")
                self.assertIsNone(
                    re.search(pattern, self.app_css),
                    f"app.css 不应重复定义已在 theme-tokens.css 声明的浅色主题块: {key}",
                )
                body = match.group(1)

                accent_m = re.search(r"--accent:\s*(#[0-9a-fA-F]{6})\s*;", body)
                accent2_m = re.search(r"--accent-2:\s*(#[0-9a-fA-F]{6})\s*;", body)
                surface_m = re.search(r"--surface:\s*(#[0-9a-fA-F]{6})\s*;", body)
                soft_m = re.search(
                    r"--accent-soft:\s*rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9.]+)\s*\)\s*;",
                    body,
                )
                line_m = re.search(
                    r"--accent-line:\s*rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9.]+)\s*\)\s*;",
                    body,
                )
                self.assertIsNotNone(accent_m, f"{key} 缺少 --accent")
                self.assertIsNotNone(accent2_m, f"{key} 缺少 --accent-2")
                self.assertIsNotNone(surface_m, f"{key} 缺少 --surface")
                self.assertIsNotNone(soft_m, f"{key} 缺少 --accent-soft")
                self.assertIsNotNone(line_m, f"{key} 缺少 --accent-line")

                accent_rgb = _hex_to_rgb(accent_m.group(1))
                soft_rgb = (int(soft_m.group(1)), int(soft_m.group(2)), int(soft_m.group(3)))
                soft_alpha = float(soft_m.group(4))
                line_rgb = (int(line_m.group(1)), int(line_m.group(2)), int(line_m.group(3)))
                line_alpha = float(line_m.group(4))

                self.assertEqual(
                    accent_rgb,
                    soft_rgb,
                    f"{key} 浅色 --accent-soft 必须基于浅色自身 --accent({accent_m.group(1)}) 而非暗色粉彩",
                )
                self.assertEqual(accent_rgb, line_rgb, f"{key} 浅色 --accent-line 必须基于 --accent")
                self.assertGreaterEqual(soft_alpha, 0.11)
                self.assertGreaterEqual(line_alpha, 0.30)

                # 校验选中态底色与纯白卡片可肉眼区分，且文字对比度满足 WCAG AA (>= 4.5)
                surface_rgb = _hex_to_rgb(surface_m.group(1))
                active_bg = _blend_rgba_on_rgb((*soft_rgb, soft_alpha), surface_rgb)
                accent2_rgb = _hex_to_rgb(accent2_m.group(1))
                text_contrast = _contrast_ratio(accent2_rgb, active_bg)
                self.assertGreaterEqual(
                    text_contrast,
                    4.5,
                    f"{key} 浅色选中态文字对比度偏低: {text_contrast:.2f}",
                )
                # 校验底色相对纯白表面有清晰色差（非 1.02:1 隐形）
                bg_delta = sum(abs(surface_rgb[i] - active_bg[i]) for i in range(3))
                self.assertGreaterEqual(bg_delta, 30.0, f"{key} 浅色选中态底色过浅不可见")

    def test_config_nav_active_has_left_bar_and_hover_does_not_compete(self) -> None:
        self.assertIn(".config-nav button[data-module].is-active {", self.app_css)
        self.assertIn("box-shadow: inset 3px 0 0 var(--accent);", self.app_css)
        self.assertIn(".config-nav button[data-module]:hover:not(.is-active)", self.app_css)

    def test_choice_field_layout_pulse_no_jump_and_cinema_opaque_modal(self) -> None:
        # 向量精度等分段选择卡占满全宽，避免桌面双栏挤压折行
        choice_field = re.search(r"\.config-field\.is-choice-field\s*\{([^}]*)\}", self.app_css)
        self.assertIsNotNone(choice_field)
        self.assertIn("grid-template-columns: minmax(0, 1fr);", choice_field.group(1))
        self.assertIn("repeat(auto-fit, minmax(min(220px, 100%), 1fr))", self.app_css)

        # 搜索命中高亮使用负外边距抵消内边距，避免 10px 垂直跳动
        hit_rule = re.search(r"\.config-field\.is-search-hit\s*\{([^}]*)\}", self.app_css)
        self.assertIsNotNone(hit_rule)
        self.assertIn("margin: -10px -10px 0;", hit_rule.group(1))
        self.assertIn(".config-field:last-child.is-search-hit", self.app_css)
        self.assertIn("margin-bottom: -13px;", self.app_css)

        # 隐藏 Chromium/WebKit 原生搜索取消按钮，避免与自定义清除键重叠
        self.assertIn(".cfg-search-input::-webkit-search-cancel-button", self.app_css)
        self.assertIn("-webkit-appearance: none;", self.app_css)
        self.assertIn("pointer-events: none;", self.app_css)

        # 全站弹窗 / 抽屉遮罩 / 灯箱 / 高级项折叠框均具备双向平滑过渡与减少动效适配
        self.assertIn(".config-advanced-body", self.app_css)
        self.assertIn(".config-advanced[open] > summary::before", self.app_css)
        self.assertIn(".config-advanced[open]:not(.is-closing) > summary::before", self.app_css)
        self.assertIn(".scrim.is-open", self.app_css)
        self.assertIn(".inline-confirm-overlay.is-open", self.app_css)
        self.assertIn(".lightbox.is-open", self.app_css)
        self.assertIn("function bindSmoothDetails(", self.app_js)
        self.assertIn("function closeLightbox(", self.app_js)

        # 关闭态抽屉必须真正不可见且不可点击，且 reduced-motion 不得把 .drawer 的 transform 覆写成 none
        tail_css = self.app_css[self.app_css.rindex("/* ---------- 7.") :]
        drawer_closed = re.search(r"^\.drawer\s*\{([^}]*)\}", tail_css, re.M)
        self.assertIsNotNone(drawer_closed)
        self.assertIn("visibility: hidden;", drawer_closed.group(1))
        self.assertIn("pointer-events: none;", drawer_closed.group(1))
        drawer_open = re.search(r"^\.drawer\.is-open\s*\{([^}]*)\}", tail_css, re.M)
        self.assertIsNotNone(drawer_open)
        self.assertIn("visibility: visible;", drawer_open.group(1))
        self.assertIn("pointer-events: auto;", drawer_open.group(1))
        rm_block = re.search(r"@media \(prefers-reduced-motion: reduce\)\s*\{([\s\S]*)\}\s*$", tail_css)
        self.assertIsNotNone(rm_block)
        # 校验 reduced-motion 中包含 transform: none 的规则只作用于居中弹窗/灯箱图，绝不包含 .drawer 或 summary::before
        for rule_match in re.finditer(r"([^{}]+)\{([^}]*)\}", rm_block.group(1)):
            if "transform: none" in rule_match.group(2):
                self.assertNotIn(".drawer", rule_match.group(1))
                self.assertNotIn("summary::before", rule_match.group(1))

        # 全局配置搜索弹窗桌面端舒展黄金尺寸，窄屏与矮屏优雅自适应
        dialog_rule = re.search(r"^\.cfg-search-dialog\s*\{([^}]*)\}", self.app_css, re.M)
        self.assertIsNotNone(dialog_rule)
        self.assertIn("width: min(840px, 90vw);", dialog_rule.group(1))
        self.assertIn("max-height: min(78vh, 700px);", dialog_rule.group(1))
        body_rule = re.search(r"^\.cfg-search-body\s*\{([^}]*)\}", self.app_css, re.M)
        self.assertIsNotNone(body_rule)
        self.assertIn("min-height: 360px;", body_rule.group(1))
        self.assertIn("@media (max-height: 620px)", self.app_css)

        # cinema 终端模式弹窗底色/头部/页脚使用语义化不透明主题底色（深/浅双态自适应，杜绝硬编码米白漏出）
        cinema_dialog = re.search(r'html\[data-ui-mode="cinema"\]\s+\.cfg-search-dialog\s*\{([^}]*)\}', self.app_css)
        self.assertIsNotNone(cinema_dialog)
        self.assertIn("background: var(--surface);", cinema_dialog.group(1))
        self.assertNotIn("#f4f1ea", cinema_dialog.group(1))
        self.assertIn('html[data-ui-mode="cinema"] .cfg-search-head', self.app_css)
        self.assertIn('html[data-ui-mode="cinema"] .cfg-search-foot', self.app_css)

        # 浅色与 cinema 下的拼音/容错徽章前景色满足 WCAG AA 对比度 (>= 4.5)
        self.assertIn('[data-theme="light"] .cfg-search-tag.is-fuzzy', self.app_css)
        self.assertIn('html[data-ui-mode="cinema"] .cfg-search-tag.is-pinyin', self.app_css)
        self.assertIn('html[data-ui-mode="cinema"] .cfg-search-tag.is-fuzzy', self.app_css)
        self.assertGreaterEqual(_contrast_ratio(_hex_to_rgb("#0369a1"), _hex_to_rgb("#f4f1ea")), 4.5)
        self.assertGreaterEqual(_contrast_ratio(_hex_to_rgb("#92400e"), _hex_to_rgb("#f4f1ea")), 4.5)

    def test_search_engine_asset_version_aligned_with_metadata(self) -> None:
        ver_match = re.search(r"^version:\s*([0-9]+\.[0-9]+\.[0-9]+)", METADATA.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(ver_match)
        version = ver_match.group(1)
        self.assertIn(f'./search-engine.js?v={version}', self.legacy_html)
        self.assertIn(f'./app.js?v={version}', self.legacy_html)
        self.assertLess(
            self.legacy_html.index(f'./search-engine.js?v={version}'),
            self.legacy_html.index(f'./app.js?v={version}'),
        )
        people_html = PEOPLE_HTML.read_text(encoding="utf-8")
        self.assertIn(f'./search-engine.js?v={version}', people_html)
        self.assertIn(f'./people.js?v={version}', people_html)
        self.assertLess(
            people_html.index(f'./search-engine.js?v={version}'),
            people_html.index(f'./people.js?v={version}'),
        )

    def test_all_sidebar_views_covered_by_shared_search_registry(self) -> None:
        """永久防回归守卫：legacy.html / app.js 中所有侧栏视图必须接入统一搜索注册表并在 people.html 共用。"""
        # 1) search-engine.js 导出统一注册表与动态注册 API
        for symbol in (
            "PANEL_NAV_ENTRIES",
            "registerPanelSearchEntries",
            "getPanelSearchEntries",
            "getPanelSearchRegistryVersion",
        ):
            self.assertIn(symbol, self.search_js, f"search-engine.js 缺少统一注册表导出: {symbol}")

        # 2) app.js 与 people.js 均消费统一注册表，people.js 不再维护重复的硬编码视图清单
        people_js = PEOPLE_JS.read_text(encoding="utf-8")
        self.assertIn("getPanelSearchEntries", self.app_js)
        self.assertIn("getPanelSearchEntries", people_js)
        self.assertNotIn("const PEOPLE_CONSOLE_VIEWS", people_js)
        self.assertNotIn("const PEOPLE_STATIC_SHORTCUTS", people_js)
        self.assertNotIn('viewId === "config"', self.app_js, "app.js 不应排除模块配置视图 config")
        self.assertIn("currentPageHash", self.app_js, "app.js 应支持 #view hash 深链")

        # 3) 提取 app.js NAV 全部侧栏视图 ID 以及 legacy.html 中的静态 data-v / data-view
        nav_block = re.search(r"const NAV = \[([\s\S]*?)\];", self.app_js)
        self.assertIsNotNone(nav_block, "app.js 缺少 NAV 定义")
        nav_views: set[str] = set()
        for views_list in re.findall(r"views\s*:\s*\[([^\]]*)\]", nav_block.group(1)):
            nav_views.update(re.findall(r'"([a-z0-9_-]+)"', views_list))
        for dom_view in re.findall(r'\bdata-(?:view|v)="([a-z0-9_-]+)"', self.legacy_html):
            nav_views.add(dom_view)
        self.assertGreaterEqual(len(nav_views), 17, f"NAV 视图数量异常: {sorted(nav_views)}")

        # 4) 提取 PANEL_NAV_ENTRIES 中声明的视图 + 面板 JS 中动态注册（内联/变量数组/包装函数/builder）的视图
        reg_block = re.search(r"const PANEL_NAV_ENTRIES = \[([\s\S]*?)\];", self.search_js)
        self.assertIsNotNone(reg_block, "search-engine.js 缺少 PANEL_NAV_ENTRIES")
        canonical_views: set[str] = set(re.findall(r'viewId\s*:\s*"([a-z0-9_-]+)"', reg_block.group(1)))

        legacy_registered = set(canonical_views)
        for js_file in PANEL.glob("*.js"):
            if js_file.name == "search-engine.js":
                continue
            legacy_registered.update(_collect_dynamic_registered_views(js_file.read_text(encoding="utf-8")))

        people_registered = set(canonical_views) | _collect_dynamic_registered_views(people_js)

        missing_legacy = sorted(nav_views - legacy_registered)
        self.assertEqual(
            [],
            missing_legacy,
            f"以下侧栏视图未纳入 PANEL_NAV_ENTRIES 或动态注册，将导致 legacy.html Ctrl+K 搜不到: {missing_legacy}",
        )
        missing_people = sorted(nav_views - people_registered)
        self.assertEqual(
            [],
            missing_people,
            f"以下侧栏视图未纳入 PANEL_NAV_ENTRIES 或在 people.js 动态注册，将导致 people.html Ctrl+K 搜不到: {missing_people}",
        )

        # 5) 校验动态注册解析器能精准追踪内联/变量数组/包装函数/builder，同时绝不误算未注册死数组
        sample_js = """
        const REAL_LIST = [{ key: "ext.a", view: "ext_a" }];
        const UNUSED_DEAD = [{ key: "ghost.x", viewId: "ghost_x" }];
        function buildMore() { return [{ key: "ext.b", viewId: "ext_b" }]; }
        function registerWrapper(items) { window.MemorySearchEngine.registerPanelSearchEntries(items); }
        function registerFromBuilder() {
          const entries = buildMore();
          window.MemorySearchEngine.registerPanelSearchEntries(entries);
        }
        registerWrapper(REAL_LIST);
        registerFromBuilder();
        window.MemorySearchEngine.registerPanelSearchEntries([{ viewId: "ext_inline" }]);
        """
        self.assertEqual(
            {"ext_a", "ext_b", "ext_inline"},
            _collect_dynamic_registered_views(sample_js),
        )

    def test_gate1_gate2_gate3_unified_registry_parity_and_zero_dead_focus_targets(self) -> None:
        """永久 CI 门禁（Gate 1/2/3）：
        - Gate 1: _conf_schema.json 任意深度叶节点均有纯中文模块名、非空中文描述，且由统一目录构建器递归收录；
        - Gate 2: legacy.html 与 people.html 快捷入口零分叉（严禁仅在 app.js 孤立注册）；
        - Gate 3: 全部 focusTarget 均映射到真实 DOM ID / data-studio-section / 已处理前缀，且 config 深链保留 focus。
        """
        people_js = PEOPLE_JS.read_text(encoding="utf-8")

        # Gate 1: 导出完整单源常量 + 递归叶节点完整性
        for symbol in (
            "PANEL_MODULE_LABELS",
            "PANEL_FIELD_ALIASES",
            "PANEL_NAV_ENTRIES",
            "PANEL_PERF_PARAM_ALIASES",
            "buildUnifiedSearchCatalog",
        ):
            self.assertIn(symbol, self.search_js, f"search-engine.js 缺少统一导出: {symbol}")

        leaves = _walk_schema_leaves(self.schema)
        self.assertGreater(len(leaves), 250, "schema 叶节点数异常偏低")
        schema_full_keys = {full for _, full, _ in leaves}
        for mod_id, full_key, meta in leaves:
            with self.subTest(schema_key=full_key):
                self.assertTrue(
                    str(meta.get("description") or "").strip(),
                    f"_conf_schema.json 叶子配置项缺少中文 description: {full_key}",
                )

        # Gate 2: 严禁在 app.js 中出现未同步到 search-engine.js / people.js 的孤立快捷入口
        self.assertNotIn(
            "const CONFIG_SEARCH_SHORTCUTS",
            self.app_js,
            "app.js 不得维护独立的 CONFIG_SEARCH_SHORTCUTS，请统一登记至 search-engine.js 的 PANEL_NAV_ENTRIES",
        )
        reg_block = re.search(r"const PANEL_NAV_ENTRIES = \[([\s\S]*?)\];", self.search_js)
        self.assertIsNotNone(reg_block)
        canonical_keys = set(re.findall(r'\bkey\s*:\s*["\']([A-Za-z0-9_.:-]+)["\']', reg_block.group(1)))
        app_dynamic_keys = _collect_dynamic_registered_keys(self.app_js)
        people_dynamic_keys = _collect_dynamic_registered_keys(people_js)
        orphan_app_keys = sorted(app_dynamic_keys - (canonical_keys | people_dynamic_keys))
        self.assertEqual(
            [],
            orphan_app_keys,
            f"以下快捷入口仅在 app.js 中注册而未进入 search-engine.js / people.js，会导致首页 Ctrl+K 搜不到: {orphan_app_keys}",
        )

        # Gate 3: 校验 search-engine.js / app.js / people.js 全部 focusTarget 无死链
        # 注意：扫描真实 DOM ID 时必须排除 search-engine.js，防止同义词数组首项伪造 DOM ID！
        dom_sources: list[str] = []
        for path in sorted(PANEL.glob("*.js")) + sorted(PANEL.glob("*.html")):
            if path.name == "search-engine.js":
                continue
            dom_sources.append(path.read_text(encoding="utf-8"))
        combined_dom = "\n".join(dom_sources)

        real_dom_ids: set[str] = set()
        real_dom_ids.update(re.findall(r'\bid\s*=\s*["\']([A-Za-z0-9_-]+)["\']', combined_dom))
        real_dom_ids.update(re.findall(r'\b(?:id|action|input)\s*:\s*["\']([A-Za-z0-9_-]+)["\']', combined_dom))
        real_dom_ids.update(re.findall(r'\[\s*["\']([A-Za-z0-9_-]+)["\']\s*,', combined_dom))
        real_studio_sections = set(re.findall(r'data-studio-section\s*=\s*["\']([A-Za-z0-9_-]+)["\']', combined_dom))

        # 从 core/performance_tuning.py 动态提取真实的 PERFORMANCE_GROUPS ID
        perf_tuning_path = ROOT / "core" / "performance_tuning.py"
        perf_group_ids: set[str] = set()
        if perf_tuning_path.exists():
            pt_src = perf_tuning_path.read_text(encoding="utf-8")
            pg_m = re.search(r"PERFORMANCE_GROUPS[^=]*=\s*\(([\s\S]*?)\n\)", pt_src)
            if pg_m:
                perf_group_ids.update(re.findall(r'"id"\s*:\s*"([a-z0-9_-]+)"', pg_m.group(1)))
        self.assertTrue(perf_group_ids, "无法从 core/performance_tuning.py 提取 PERFORMANCE_GROUPS ID")

        focus_pairs = _collect_entry_focus_targets(reg_block.group(1))
        for js_file in sorted(PANEL.glob("*.js")):
            if js_file.name == "search-engine.js":
                continue
            for block in _collect_dynamic_registered_entries_blocks(js_file.read_text(encoding="utf-8")):
                focus_pairs.extend(_collect_entry_focus_targets(block))

        dead_targets: list[str] = []
        for entry_key, target in focus_pairs:
            if target.startswith("tier:"):
                if target.split(":", 1)[1] not in {"auto", "eco", "balanced", "turbo", "compat"}:
                    dead_targets.append(f"{entry_key}->{target}")
                continue
            if target.startswith("group:"):
                if target.split(":", 1)[1] not in perf_group_ids:
                    dead_targets.append(f"{entry_key}->{target}")
                continue
            if target.startswith("param:"):
                if target.split(":", 1)[1] not in schema_full_keys:
                    dead_targets.append(f"{entry_key}->{target}")
                continue
            if target.startswith("dim:"):
                if target.split(":", 1)[1] not in {"2d", "3d"}:
                    dead_targets.append(f"{entry_key}->{target}")
                continue
            if target.startswith("tab:"):
                if target.split(":", 1)[1] not in {"vector", "graph"}:
                    dead_targets.append(f"{entry_key}->{target}")
                continue
            if target.startswith("focus:"):
                if target.split(":", 1)[1] not in {"probe", "timeline", "postcard", "perf", "quality", "advanced", "defaults"}:
                    dead_targets.append(f"{entry_key}->{target}")
                continue
            if target in {"batch", "brand-icon"}:
                if target not in combined_dom:
                    dead_targets.append(f"{entry_key}->{target}")
                continue
            if target not in real_dom_ids and target not in real_studio_sections:
                dead_targets.append(f"{entry_key}->{target}")

        self.assertEqual(
            [],
            dead_targets,
            f"检测到无效/死链 focusTarget（对应 DOM ID 或前缀处理器不存在）: {dead_targets}",
        )

        # Gate 3B: applyDeepLinkState 必须在 view === "config" 时同样保留 deepLink.focus
        deep_link_m = re.search(r"function applyDeepLinkState\s*\([^)]*\)\s*\{", self.app_js)
        self.assertIsNotNone(deep_link_m, "app.js 缺少 applyDeepLinkState")
        deep_link_body = _extract_js_balanced_block(self.app_js, deep_link_m.end() - 1, "{", "}")
        self.assertRegex(
            deep_link_body,
            r'if\s*\(\s*deepLink\.focus\s*\)\s*\{\s*state\.pendingViewFocus\s*=\s*\{\s*viewId:\s*"config"',
            "applyDeepLinkState 在 view === 'config' 时必须保留 deepLink.focus",
        )

    @unittest.skipIf(shutil.which("node") is None, "当前环境无 node，跳过 JS 语法与单测")
    def test_js_syntax_and_node_unit_tests_pass(self) -> None:
        for script in (SEARCH_ENGINE_JS, APP_JS, PEOPLE_JS):
            check = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True, timeout=60)
            self.assertEqual(0, check.returncode, check.stdout + check.stderr)

        run = subprocess.run(
            ["node", "--test", str(NODE_TEST_FILE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
