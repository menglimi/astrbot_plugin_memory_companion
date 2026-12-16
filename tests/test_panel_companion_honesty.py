"""面板联动状态不许虚标「已安装」。

原缺陷：`companionStatus()` 用 `caps.available === true` 判定「陪伴插件已装」，
而那个字段的含义是**记忆侧自己的 contract 自检通过**——它恒为 true，跟
`astrbot_plugin_private_companion` 装没装毫无关系。于是根本没装陪伴插件的宿主上，
面板照样显示「已连接」「插件加载：-」。

这里做两层守护：

1. 静态断言：app.js 必须读 `companion_installed`，且不得再拿 `caps.available`
   当装没装的依据。
2. 行为断言：把 app.js 里那段**真实代码**截出来交给 node 跑，逐个输入验证
   「没装 / 装了但没活性 / 真装了」三种情况下的 `available`。
   只做静态断言不够——写死 `false` 也能骗过 grep。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PANEL_SCRIPT = ROOT / "pages" / "记忆面板" / "app.js"

# 截取 app.js 里「原因码表 + 健康度文案 + companionStatus」这一段真实代码。
# 起点用常量名、终点用函数名，都不写行号：上面的注释块怎么改都不影响这里。
DRIVER = r"""
const raw = require("fs").readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");
const start = raw.indexOf("const REASON_TEXT = {");
const end = raw.indexOf("\n}\n", raw.indexOf("function companionStatus(")) + 3;
if (start < 0 || end < 3) {
  console.error("SLICE_MISSING");
  process.exit(2);
}
const compact = (v) => (v == null ? "" : String(v).trim().slice(0, 200));
const load = new Function(
  "compact",
  raw.slice(start, end) + "\nreturn { companionStatus, healthText };",
);
const { companionStatus, healthText } = load(compact);

const cases = [
  // 旧后端只给 available=true，没有 companion_installed —— 也必须报「未装」
  ["caps-only-available", { available: true, state: "available" }, { available: false }, false, false],
  ["not-installed", { available: true, companion_installed: false }, { available: false }, false, false],
  ["installed-inactive", { available: true, companion_installed: true }, { available: false }, true, false],
  [
    "installed-active",
    { available: true, companion_installed: true, companion_plugin_name: "astrbot_plugin_private_companion" },
    { available: true, daily_plan_enabled: true, detail_enabled: true },
    true,
    true,
  ],
];

const out = [];
let bad = 0;
for (const [name, caps, personal, wantInstalled, wantAvailable] of cases) {
  const s = companionStatus(caps, personal);
  const ok = s.installed === wantInstalled && s.available === wantAvailable;
  if (!ok) bad += 1;
  out.push({ name, ok, installed: s.installed, available: s.available, reason: s.reason });
}
out.push({ health: healthText("ready"), degraded: healthText("degraded"), unknown: healthText("") });
console.log(JSON.stringify({ bad, out }));
process.exit(bad ? 1 : 0);
"""


class CompanionLinkageHonestyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = PANEL_SCRIPT.read_text(encoding="utf-8")

    def test_installed_flag_comes_from_a_real_presence_field(self) -> None:
        self.assertIn(
            "caps.companion_installed === true",
            self.source,
            "面板必须用后端真实探测出来的 companion_installed 判定装没装",
        )
        self.assertNotIn(
            "available: caps.available === true",
            self.source,
            "caps.available 是「记忆侧 contract 自检通过」，不能当「已安装」用",
        )

    def test_internal_reason_codes_are_not_shown_raw(self) -> None:
        """内部原因码是给日志看的，面板必须翻译过再显示。"""
        self.assertNotIn(
            "原因码：",
            self.source,
            "「原因码：xxx」直接把内部码甩给用户",
        )
        self.assertIn("companion_api_unavailable", self.source, "缺少原因码对照表")

    @unittest.skipIf(shutil.which("node") is None, "容器/CI 没有 node，跳过行为断言")
    def test_uninstalled_companion_never_reports_connected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            driver = Path(tmp) / "probe.js"
            driver.write_text(DRIVER, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(driver), str(PANEL_SCRIPT)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )
        self.assertNotEqual(
            proc.returncode, 2,
            f"没能从 app.js 里截出联动判定那段代码：{proc.stderr.strip()}",
        )
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        for case in payload["out"]:
            if "name" not in case:
                continue
            self.assertTrue(
                case["ok"],
                f"{case['name']}: installed={case['installed']} available={case['available']} "
                f"（reason={case['reason']!r}）",
            )
        self.assertEqual(0, payload["bad"])
        health = payload["out"][-1]
        self.assertEqual("正常", health["health"], "ready 必须翻译成人话")
        self.assertEqual("降级", health["degraded"])
        self.assertEqual("未知", health["unknown"])

    def test_link_item_css_uses_three_column_grid_without_dot_margin_collision(self) -> None:
        css = (ROOT / "pages" / "记忆面板" / "app.css").read_text(encoding="utf-8")
        self.assertNotIn(
            ".link-item span { color: var(--text-3); font-size: 11.5px; margin-left: auto;",
            css,
            "旧规则把 margin-left:auto 误伤到 .link-dot 上，导致联动行整体偏移",
        )
        start = css.index(".link-item {")
        end = css.index("/* ============================================================\n   视图：设置 / 配置", start)
        section = css[start:end]
        self.assertIn("display: grid;", section)
        self.assertIn("grid-template-columns: 8px minmax(72px, auto) minmax(0, 1fr);", section)
        self.assertIn(".link-item .link-dot {", section)
        self.assertIn("margin: 0;", section)
        self.assertIn("color-mix(in srgb, var(--ok)", section)
        self.assertIn(".p6-kpi-grid {", section)
        self.assertIn(".p6-raw-details {", section)
        # 新增的联动与 P6 样式不得写死十六进制或 rgb/rgba 颜色，确保 14 色板深浅全兼容
        self.assertNotRegex(section, r"#[0-9a-fA-F]{3,8}\b")
        self.assertNotRegex(section, r"rgba?\(")

    @unittest.skipIf(shutil.which("node") is None, "容器/CI 没有 node，跳过行为断言")
    def test_companion_view_renders_v2_honest_states_and_p6_kpi_card(self) -> None:
        code = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const ctx = vm.createContext({
  location: { search: "" },
  URLSearchParams,
  CustomEvent: function CustomEvent(type, init) { this.type = type; this.detail = init && init.detail; },
  document: {
    documentElement: { dataset: { theme: "dark" } },
    readyState: "loading",
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  },
  window: { addEventListener() {}, dispatchEvent() {} },
});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const out = vm.runInContext(`(() => {
  const baseCoord = {
    schema_version: "ops.memory.coordination_status.v1",
    contract_fingerprint: "fp123",
    runtime: { health: "ready", reason_code: "runtime_compatible" },
    bridge: { health: "ready", reason_code: "companion_bridge_available" },
    p6: {
      schema_version: "ops.p6.readonly.v1",
      health: "ready",
      reason_code: "",
      counts: { profiles: 12, identity_links: 34, audit_events: 56, operations: 7 },
    },
  };
  const v2EmptyAlbum = VIEWS.companion.render({
    caps: { companion_installed: true, companion_plugin_name: "astrbot_plugin_private_companion" },
    coord: baseCoord,
    personal: {
      available: true,
      plugin_name: "astrbot_plugin_private_companion",
      daily_plan_enabled: true,
      detail_enabled: false,
      role_state_managed: true,
      dates: ["2026-11-30", "2026-11-29"],
      snapshot: { album: [] },
    },
  });
  const v2WithAlbum = VIEWS.companion.render({
    caps: { companion_installed: true, companion_plugin_name: "astrbot_plugin_private_companion" },
    coord: baseCoord,
    personal: {
      available: true,
      plugin_name: "astrbot_plugin_private_companion",
      daily_plan_enabled: true,
      detail_enabled: false,
      role_state_managed: true,
      dates: ["2026-11-30"],
      snapshot: { album: [{ id: "p1" }, { id: "p2" }] },
    },
  });
  const v1DetailOn = VIEWS.companion.render({
    caps: { companion_installed: true, companion_plugin_name: "astrbot_plugin_private_companion" },
    coord: { bridge: { health: "ready", reason_code: "companion_bridge_available" } },
    personal: {
      available: true,
      plugin_name: "astrbot_plugin_private_companion",
      daily_plan_enabled: true,
      detail_enabled: true,
      dates: ["2026-11-30"],
      snapshot: { album: [] },
    },
  });
  const overviewV2 = VIEWS.overview.render({
    stats: { injection_logs: 3 },
    buckets: [],
    core: [],
    caps: { companion_installed: true, companion_plugin_name: "astrbot_plugin_private_companion" },
    personal: { available: true, daily_plan_enabled: true, detail_enabled: false, role_state_managed: true },
    coord: baseCoord,
    memories: [],
    injectionLogs: [],
    bots: [],
  });
  const v1DetailOff = VIEWS.companion.render({
    caps: { companion_installed: true },
    coord: baseCoord,
    personal: { available: true, daily_plan_enabled: true, detail_enabled: false },
  });
  return { v2EmptyAlbum, v2WithAlbum, v1DetailOn, v1DetailOff, overviewV2 };
})()`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        proc = subprocess.run(
            ["node", "-e", code, str(PANEL_SCRIPT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=60,
        )
        out = json.loads(proc.stdout)

        # V2 + 空相册：细化增强为中性 is-off 接管文案，相册为中性 0 张，P6 为 4 格 KPI + 折叠 JSON
        v2 = out["v2EmptyAlbum"]
        self.assertIn(
            '<div class="link-item is-off"><span class="link-dot" aria-hidden="true"></span><span class="link-label">细化增强</span><span class="link-value" title="V2 已由角色状态统一接管">V2 已由角色状态统一接管</span></div>',
            v2,
        )
        self.assertIn(
            '<div class="link-item is-off"><span class="link-dot" aria-hidden="true"></span><span class="link-label">相册</span><span class="link-value" title="0 张（当前日期暂无导出）">0 张（当前日期暂无导出）</span></div>',
            v2,
        )
        self.assertIn('class="p6-kpi-grid"', v2)
        self.assertIn("统一档案", v2)
        self.assertIn("身份映射", v2)
        self.assertIn("审计事件", v2)
        self.assertIn("运维记录", v2)
        self.assertIn('<details class="p6-raw-details"><summary>查看原始契约 JSON</summary>', v2)

        # V2 + 有照片导出：相册切换为 is-ok 并显示真实张数
        self.assertIn(
            '<div class="link-item is-ok"><span class="link-dot" aria-hidden="true"></span><span class="link-label">相册</span><span class="link-value" title="2 张">2 张</span></div>',
            out["v2WithAlbum"],
        )

        # V1 开启细化增强：保持 is-ok「已启用」
        self.assertIn(
            '<div class="link-item is-ok"><span class="link-dot" aria-hidden="true"></span><span class="link-label">细化增强</span><span class="link-value" title="已启用">已启用</span></div>',
            out["v1DetailOn"],
        )

        self.assertIn('title="未启用">未启用</span>', out["v1DetailOff"])
        self.assertNotIn("V2 已由角色状态统一接管", out["v1DetailOff"])

        # 总览页联动卡使用语义化 .link-item 并展示 V2 接管文案
        self.assertIn('class="link-label">Bot 个人记忆</span>', out["overviewV2"])
        self.assertIn("日程已启用 · V2 角色状态接管", out["overviewV2"])

    def test_page_api_removes_obsolete_6x_private_companion_status_dead_code(self) -> None:
        """Refs menglimi/astrbot_plugin_private_companion#1436: no dead 6.x status methods in page_api.py."""
        import ast

        page_api_src = (ROOT / "page_api.py").read_text(encoding="utf-8")
        tree = ast.parse(page_api_src)
        defined_funcs = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertNotIn("_private_companion_status", defined_funcs)
        self.assertNotIn("_resolve_companion_personal_photo_path_from_request", defined_funcs)
        self.assertNotIn("_memory_companion_coordination_status", page_api_src)
        # Active 7.x CompanionPageBridge photo handler stays intact.
        self.assertIn("_read_companion_photo_from_request", defined_funcs)


if __name__ == "__main__":
    unittest.main()
