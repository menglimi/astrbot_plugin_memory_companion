"""CI Gate: AST parity between runtime ``config.*`` reads and ``_conf_schema.json``.

Prevents hidden user-facing runtime knobs from silently drifting out of
``_conf_schema.json`` (and therefore out of WebUI rendering & Ctrl+K search).
Every dotted ``config.{get,bool,int,float,str,list}(...)`` call in production
Python code MUST resolve to one of:
  1. A leaf entry in ``_conf_schema.json``;
  2. A canonical alias in ``ConfigView.ALIASES`` (whose target exists in schema);
  3. An explicitly documented entry in ``INTERNAL_RUNTIME_CONFIG_KEYS`` below.
"""

from __future__ import annotations

import ast
import json
import re
import unittest
from pathlib import Path

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView

SCHEMA_PATH = ROOT / "_conf_schema.json"
_EXCLUDED_TOP_DIRS = frozenset({"tests", "benchmarks", "scripts", "tools", "docs", "data"})
_CONFIG_READ_METHODS = frozenset({"get", "bool", "int", "float", "str", "list"})
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# Explicitly documented internal / non-user-facing or tri-state override keys.
# Every entry MUST carry a clear rationale and MUST still exist in production code
# (stale allowlist entries fail CI).
INTERNAL_RUNTIME_CONFIG_KEYS: dict[str, str] = {
    "memory_summary.fallback_provider_ids": (
        "Internal probe-cache invalidation salt in core/service.py; user-facing "
        "summary fallbacks are configured via memory_summary.fallback_provider_id "
        "/ private_fallback_provider_id / group_fallback_provider_id."
    ),
    "memory_tools.enable_source_discovery": (
        "Tri-state None|bool runtime override in core/query_session.py that defaults "
        "to following source_semantic.enabled; declaring a bool schema entry with "
        "default=false would override and break source_semantic.enabled."
    ),
}


def _collect_schema_leaves(schema: dict) -> dict[str, dict]:
    leaves: dict[str, dict] = {}

    def _visit(node: dict, prefix: str) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") == "object" and isinstance(node.get("items"), dict):
            for key, child in node["items"].items():
                _visit(child, f"{prefix}.{key}" if prefix else str(key))
            return
        if prefix:
            leaves[prefix] = node

    for section, body in schema.items():
        if isinstance(body, dict) and isinstance(body.get("items"), dict):
            for key, child in body["items"].items():
                _visit(child, f"{section}.{key}")
        elif isinstance(body, dict):
            leaves[str(section)] = body
    return leaves


def _scan_production_dotted_config_reads() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted(ROOT.rglob("*.py")):
        try:
            rel = path.relative_to(ROOT)
        except ValueError:
            continue
        if not rel.parts or "__pycache__" in rel.parts or rel.parts[0] in _EXCLUDED_TOP_DIRS:
            continue
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel.as_posix())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in _CONFIG_READ_METHODS:
                continue
            receiver = ast.unparse(node.func.value)
            if "config" not in receiver.lower() and not receiver.endswith("cfg"):
                continue
            if not node.args:
                continue
            first_arg = node.args[0]
            if not (isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str)):
                continue
            key = first_arg.value.strip()
            if "." not in key or key.startswith(".") or " " in key:
                continue
            found.setdefault(key, []).append(f"{rel.as_posix()}:{node.lineno}")
    return found


class RuntimeConfigSchemaParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.schema_leaves = _collect_schema_leaves(cls.schema)
        cls.runtime_reads = _scan_production_dotted_config_reads()

    def test_every_runtime_config_read_is_declared_aliased_or_allowlisted(self) -> None:
        aliases = set(ConfigView.ALIASES.keys())
        allowlisted = set(INTERNAL_RUNTIME_CONFIG_KEYS.keys())
        unregistered = sorted(
            key
            for key in self.runtime_reads
            if key not in self.schema_leaves and key not in aliases and key not in allowlisted
        )
        details = [f"  {key} ({', '.join(self.runtime_reads[key])})" for key in unregistered]
        self.assertEqual(
            [],
            unregistered,
            "以下运行时 config.* 读取键既未写入 _conf_schema.json，也不在 ConfigView.ALIASES "
            "或 INTERNAL_RUNTIME_CONFIG_KEYS 白名单中（会导致 WebUI 与搜索不可见）：\n"
            + "\n".join(details),
        )

    def test_internal_allowlist_entries_are_justified_and_non_stale(self) -> None:
        for key, rationale in INTERNAL_RUNTIME_CONFIG_KEYS.items():
            with self.subTest(key=key):
                self.assertTrue(rationale.strip(), f"{key} 缺少白名单说明")
                self.assertIn(
                    key,
                    self.runtime_reads,
                    f"INTERNAL_RUNTIME_CONFIG_KEYS 存在过期条目（生产代码已不再读取）: {key}",
                )
                self.assertNotIn(
                    key,
                    self.schema_leaves,
                    f"{key} 已注册进 _conf_schema.json，应从 INTERNAL_RUNTIME_CONFIG_KEYS 移除",
                )
                self.assertNotIn(
                    key,
                    ConfigView.ALIASES,
                    f"{key} 已在 ConfigView.ALIASES 映射，应从 INTERNAL_RUNTIME_CONFIG_KEYS 移除",
                )

    def test_newly_registered_runtime_keys_have_safe_defaults_and_chinese_copy(self) -> None:
        expected_defaults: dict[str, object] = {
            "core_memory.session_freeze_idle_seconds": 1800.0,
            "memory_summary.worthiness_gate_enabled": True,
            "memory_summary.enable_style_repair": False,
            "memory_summary.auto_drain_startup_delay_seconds": 120,
            "memory_summary.max_total_attempts_per_run": 0,
            "memory_summary.run_total_budget_seconds": 0.0,
            "memory_capture.hybrid_demote_regex_to_candidate": True,
            "memory_capture.source_capture_enabled": True,
            "memory_capture.source_retention_days": 7,
            "maintenance.reinforcement_heat_decay_enabled": True,
            "maintenance.reinforcement_heat_half_life_days": 30,
            "maintenance.reinforcement_heat_min_interval_hours": 24,
            "maintenance.reinforcement_heat_max_rows": 5000,
            "retrieval.temporal_llm_fallback_enabled": False,
            "retrieval.temporal_llm_provider_id": "",
            "retrieval_advanced.embedding_failure_cooldown_threshold": 2,
            "retrieval_advanced.embedding_failure_cooldown_seconds": 30.0,
            "conversation_memory.observe_inline_timeout_seconds": 0.04,
        }
        for full_key, expected_default in expected_defaults.items():
            with self.subTest(key=full_key):
                self.assertIn(full_key, self.schema_leaves)
                meta = self.schema_leaves[full_key]
                self.assertEqual(expected_default, meta.get("default"))
                self.assertRegex(str(meta.get("description") or ""), _CJK_RE)
                self.assertRegex(str(meta.get("hint") or ""), _CJK_RE)

        # Principle of Least Surprise guard: thinking_mode stays "inherit".
        self.assertEqual(
            "inherit",
            self.schema_leaves["memory_summary.thinking_mode"]["default"],
        )

    def test_privacy_guard_alias_maps_cleanly_to_visibility_ssot(self) -> None:
        cfg_enabled = ConfigView({"visibility": {"allow_group_public_in_private": True}})
        self.assertTrue(cfg_enabled.bool("privacy_guard.allow_group_public_in_private", False))

        cfg_default = ConfigView({})
        self.assertFalse(cfg_default.bool("privacy_guard.allow_group_public_in_private", False))

        cfg_legacy_override = ConfigView(
            {
                "visibility": {"allow_group_public_in_private": False},
                "privacy_guard": {"allow_group_public_in_private": True},
            }
        )
        self.assertTrue(cfg_legacy_override.bool("privacy_guard.allow_group_public_in_private", False))


if __name__ == "__main__":
    unittest.main()
