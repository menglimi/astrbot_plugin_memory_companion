"""Permanent AST boundary guard preventing new direct `astrbot` imports in core/."""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover - direct single-file invocation
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

# Explicit, tiny allowlist of compatibility shims permitted to touch `astrbot.*`.
# Any other file under `core/` MUST remain 100% standalone-importable.
ALLOWED_ASTRBOT_IMPORT_FILES: frozenset[str] = frozenset(
    {
        "core/astrbot_compat.py",
        "core/identity.py",
    }
)


def _find_direct_astrbot_imports(core_dir: Path, repo_root: Path) -> list[str]:
    violations: list[str] = []
    for path in sorted(core_dir.rglob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if rel in ALLOWED_ASTRBOT_IMPORT_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "astrbot" or alias.name.startswith("astrbot."):
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mod = node.module or ""
                if mod == "astrbot" or mod.startswith("astrbot."):
                    violations.append(f"{rel}:{node.lineno}: from {mod} import ...")
    return violations


class StandaloneImportBoundaryTests(unittest.TestCase):
    def test_core_has_no_direct_astrbot_imports_outside_allowlist(self) -> None:
        violations = _find_direct_astrbot_imports(ROOT / "core", ROOT)
        self.assertEqual(
            [],
            violations,
            "Direct `astrbot` imports in core/ must route through core/astrbot_compat.py:\n"
            + "\n".join(violations),
        )

    def test_consolidated_modules_are_clean_and_compat_exports_exist(self) -> None:
        from astrbot_plugin_memory_companion.core import astrbot_compat

        for symbol in (
            "resolve_decision_score_question_cls",
            "resolve_decision_choice_question_cls",
            "resolve_decision_boolean_question_cls",
            "resolve_decision_provider_type",
        ):
            self.assertTrue(callable(getattr(astrbot_compat, symbol, None)), symbol)

        for rel in ("core/write_gates.py", "core/recall_gate.py", "core/recall_guard.py"):
            self.assertNotIn(rel, ALLOWED_ASTRBOT_IMPORT_FILES)

    def test_core_modules_import_cleanly_without_astrbot_installed(self) -> None:
        import subprocess
        import sys

        probe = (
            "import sys\n"
            "class _BlockAstrBot:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'astrbot' or name.startswith('astrbot.'):\n"
            "            raise ModuleNotFoundError(name)\n"
            "        return None\n"
            "sys.meta_path.insert(0, _BlockAstrBot())\n"
            "from core import astrbot_compat, first_person_verifier, map_authorization, performance_tuning, query_session, recall_gate, recall_guard, write_gates\n"
            "assert performance_tuning.resolve_performance_plan({}).turn_engine_budget_ms >= 0\n"
            "assert astrbot_compat.resolve_decision_provider_type() == 'decision'\n"
            "assert map_authorization._is_valid_private_session_id('telegram:PrivateMessage:123', 'telegram')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            0,
            proc.returncode,
            f"Bare-Python import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
