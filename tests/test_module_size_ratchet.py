"""CI module size ratchet & vertical decomposition boundary guards.

Prevents god-files from regrowing after decomposing ``core/store.py`` (into
``core/storage/*`` + thin facade) and ``core/service.py`` (into
``core/runtime/*`` + thin facade):

1. Any newly added production Python module may not exceed ``2,000`` lines;
2. Every vertical split module under ``core/storage/`` and ``core/runtime/`` must
   remain strictly under ``3,500`` lines and cannot exceed its post-split ratchet;
3. ``core/store.py`` and ``core/service.py`` thin facades are strictly locked at
   or below their slim post-split baselines (ratchet-down only);
4. Pre-existing large modules are grandfathered at their current baselines so
   they cannot grow further;
5. Vertical submodules remain strictly acyclic (never importing their facade)
   and thin-facade monkeypatch propagation preserves 100% test compatibility.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover - direct single-file invocation
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

DEFAULT_NEW_MODULE_MAX_LINES = 2000
SPLIT_MODULE_HARD_CEILING = 3500

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "tests",
        "test",
        "scripts",
        "benchmarks",
        "tools",
        "pages",
        "docs",
        "dist",
        "build",
    }
)

# Slim thin-facade baselines (only decrease, never grow).
FACADE_MAX_LINES: dict[str, int] = {
    "core/store.py": 506,
    "core/service.py": 579,
}

# Post-split vertical modules currently between 2,001 and 3,499 lines.
# Every split module under core/storage/ and core/runtime/ must ALSO stay strictly < 3,500 lines;
# split modules currently <= 2,000 lines are governed directly by DEFAULT_NEW_MODULE_MAX_LINES.
SPLIT_MODULE_RATCHET_LINES: dict[str, int] = {
    "core/storage/profiles.py": 2942,
    "core/storage/schema.py": 2940,
    "core/storage/identities.py": 2806,
    "core/storage/maintenance.py": 2625,
    "core/storage/retrieval.py": 2372,
    "core/storage/memories.py": 2292,
    "core/storage/person_weights.py": 2205,
    "core/storage/graph.py": 2180,
    "core/storage/imports.py": 2095,
    "core/runtime/tools.py": 2630,
    "core/runtime/routing.py": 2610,
    "core/runtime/injection.py": 2550,
    "core/runtime/providers.py": 2500,
    "core/runtime/companion.py": 2470,
    "core/runtime/summaries.py": 2390,
    "core/runtime/bootstrap.py": 2206,
}

# Pre-existing legacy production modules > 2,000 lines locked against growth.
GRANDFATHERED_LEGACY_MAX_LINES: dict[str, int] = {
    "page_api.py": 10644,
    "core/atlas_service.py": 8341,
    "core/retrieval.py": 5860,
    "core/external_api.py": 5600,
    "core/bridge.py": 5140,
    "core/chat_import.py": 4493,
    "core/health_clinic.py": 4385,
    "core/vector_search.py": 3227,
    "core/summarizer.py": 3000,
    "core/structured_llm.py": 2412,
    "core/companion_linkage.py": 2099,
    "core/atlas_spiral_layout.py": 2004,
}


def count_file_lines(path: Path) -> int:
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def collect_production_module_line_counts(repo_root: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in sorted(repo_root.rglob("*.py")):
        rel = path.relative_to(repo_root)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        counts[rel.as_posix()] = count_file_lines(path)
    return counts


def evaluate_module_size_ratchet(
    line_counts: dict[str, int],
    *,
    default_max: int = DEFAULT_NEW_MODULE_MAX_LINES,
    split_hard_ceiling: int = SPLIT_MODULE_HARD_CEILING,
    facade_limits: dict[str, int] = FACADE_MAX_LINES,
    split_limits: dict[str, int] = SPLIT_MODULE_RATCHET_LINES,
    legacy_limits: dict[str, int] = GRANDFATHERED_LEGACY_MAX_LINES,
) -> list[str]:
    violations: list[str] = []
    for rel, lines in sorted(line_counts.items()):
        if rel in facade_limits:
            ceiling = facade_limits[rel]
            if lines > ceiling:
                violations.append(
                    f"thin facade regressed: {rel} has {lines} lines > locked baseline {ceiling}"
                )
            continue

        is_split = rel.startswith("core/storage/") or rel.startswith("core/runtime/")
        if is_split:
            if lines >= split_hard_ceiling:
                violations.append(
                    f"split module exceeded hard ceiling: {rel} has {lines} lines >= {split_hard_ceiling}"
                )
            ceiling = split_limits.get(rel, default_max)
            if lines > ceiling:
                violations.append(
                    f"split module regressed: {rel} has {lines} lines > ratchet {ceiling}"
                )
            continue

        ceiling = legacy_limits.get(rel, default_max)
        if lines > ceiling:
            kind = "legacy module regressed" if rel in legacy_limits else "new module exceeded limit"
            violations.append(f"{kind}: {rel} has {lines} lines > ceiling {ceiling}")
    return violations


class ModuleSizeRatchetTests(unittest.TestCase):
    def test_all_production_modules_obey_size_ratchet(self) -> None:
        counts = collect_production_module_line_counts(ROOT)
        self.assertIn("core/store.py", counts)
        self.assertIn("core/service.py", counts)
        violations = evaluate_module_size_ratchet(counts)
        self.assertEqual([], violations, "Module size ratchet violations:\n" + "\n".join(violations))

    def test_split_packages_all_strictly_under_3500_lines_and_facades_slim(self) -> None:
        storage_files = sorted((ROOT / "core" / "storage").glob("*.py"))
        runtime_files = sorted((ROOT / "core" / "runtime").glob("*.py"))
        self.assertGreaterEqual(len(storage_files), 10)
        self.assertGreaterEqual(len(runtime_files), 10)

        for path in [ROOT / "core" / "store.py", ROOT / "core" / "service.py", *storage_files, *runtime_files]:
            n_lines = count_file_lines(path)
            self.assertLess(
                n_lines,
                SPLIT_MODULE_HARD_CEILING,
                f"{path.relative_to(ROOT).as_posix()} has {n_lines} lines (>= {SPLIT_MODULE_HARD_CEILING})",
            )

        self.assertLessEqual(count_file_lines(ROOT / "core" / "store.py"), FACADE_MAX_LINES["core/store.py"])
        self.assertLessEqual(count_file_lines(ROOT / "core" / "service.py"), FACADE_MAX_LINES["core/service.py"])

    def test_ratchet_evaluator_rejects_regressions_and_oversized_new_modules(self) -> None:
        fake_counts = {
            "core/store.py": FACADE_MAX_LINES["core/store.py"] + 1,
            "core/service.py": FACADE_MAX_LINES["core/service.py"] + 1,
            "core/new_god_file.py": DEFAULT_NEW_MODULE_MAX_LINES + 1,
            "core/storage/schema.py": SPLIT_MODULE_HARD_CEILING,
            "core/runtime/new_big_mixin.py": DEFAULT_NEW_MODULE_MAX_LINES + 1,
            "core/retrieval.py": GRANDFATHERED_LEGACY_MAX_LINES["core/retrieval.py"] + 1,
        }
        violations = evaluate_module_size_ratchet(fake_counts)
        self.assertTrue(any("core/store.py" in v for v in violations))
        self.assertTrue(any("core/service.py" in v for v in violations))
        self.assertTrue(any("core/new_god_file.py" in v for v in violations))
        self.assertTrue(any("core/storage/schema.py" in v and "hard ceiling" in v for v in violations))
        self.assertTrue(any("core/runtime/new_big_mixin.py" in v for v in violations))
        self.assertTrue(any("core/retrieval.py" in v for v in violations))

        ok_counts = {
            "core/store.py": 300,
            "core/service.py": 400,
            "core/clean_new_module.py": 1999,
            "core/storage/schema.py": 2800,
            "core/runtime/routing.py": 2500,
        }
        self.assertEqual([], evaluate_module_size_ratchet(ok_counts))

    def test_vertical_submodules_have_no_circular_imports_to_facades(self) -> None:
        checks = [
            (ROOT / "core" / "storage", {"store"}),
            (ROOT / "core" / "runtime", {"service"}),
        ]
        for directory, forbidden_parents in checks:
            for path in sorted(directory.glob("*.py")):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        if node.level == 2 and mod in forbidden_parents:
                            self.fail(
                                f"Circular facade import in {path.relative_to(ROOT).as_posix()}:{node.lineno}: "
                                f"from ..{mod} import ..."
                            )
                        if any(mod.endswith(f".core.{name}") or mod == f"core.{name}" for name in forbidden_parents):
                            self.fail(
                                f"Circular facade import in {path.relative_to(ROOT).as_posix()}:{node.lineno}: "
                                f"from {mod} import ..."
                            )

    def test_facade_reexports_and_monkeypatch_propagation(self) -> None:
        from astrbot_plugin_memory_companion.core import service as service_mod
        from astrbot_plugin_memory_companion.core import store as store_mod
        from astrbot_plugin_memory_companion.core.runtime import common as runtime_common
        from astrbot_plugin_memory_companion.core.storage import common as storage_common

        # 1. Public & lazy PEP 562 exports intact
        for sym in (
            "MemoryStore",
            "MemoryStoreUnavailableError",
            "encode_time_keyset_cursor",
            "decode_time_keyset_cursor",
            "normalize_vector_precision",
            "_pack_embedding_vector",
            "_unpack_embedding_vector",
            "MemoryPerformancePlan",
            "SourceQuery",
            "portrait_scope_kind",
            "profile_quality_decision",
        ):
            self.assertTrue(hasattr(store_mod, sym), f"Missing core.store.{sym}")

        for sym in (
            "MemoryCompanionService",
            "MemoryRouteDecision",
            "USER_MEMORY_SUMMARY_VERSION",
            "_canonical_history_digest",
            "_cached_large_str_sha256",
            "sanitize_group_prompt_token",
            "RetrievalEngine",
            "HistoricalChatImporter",
            "MemoryAuditManager",
            "CorrectionCascadeCoordinator",
        ):
            self.assertTrue(hasattr(service_mod, sym), f"Missing core.service.{sym}")

        # 2. Facade setattr monkeypatch propagates to submodules and restores cleanly
        orig_detect_mem = storage_common._detect_total_memory_mb
        with patch.object(store_mod, "_detect_total_memory_mb", return_value=4096):
            self.assertEqual(4096, storage_common._detect_total_memory_mb())
        self.assertIs(orig_detect_mem, storage_common._detect_total_memory_mb)

        sentinel_tz = object()
        tz_submods = [m for m in service_mod._RUNTIME_SUBMODULES if "local_tz" in m.__dict__]
        self.assertGreater(len(tz_submods), 0)
        orig_tz = service_mod.local_tz
        with patch.object(service_mod, "local_tz", return_value=sentinel_tz):
            self.assertIs(sentinel_tz, service_mod.local_tz())
            for submod in tz_submods:
                self.assertIs(sentinel_tz, submod.local_tz())
        self.assertIs(orig_tz, service_mod.local_tz)
        for submod in tz_submods:
            self.assertIs(orig_tz, submod.local_tz)

        # 3. Live mutable scalar state stays synchronized across facade and runtime.common
        service_mod._clear_large_str_digest_cache()
        self.assertEqual(0, service_mod._LARGE_STR_DIGEST_CACHE_BYTES)
        _ = service_mod._cached_large_str_sha256("A" * 600)
        self.assertGreater(service_mod._LARGE_STR_DIGEST_CACHE_BYTES, 0)
        self.assertEqual(
            runtime_common._LARGE_STR_DIGEST_CACHE_BYTES,
            service_mod._LARGE_STR_DIGEST_CACHE_BYTES,
        )
        service_mod._clear_large_str_digest_cache()
        self.assertEqual(0, service_mod._LARGE_STR_DIGEST_CACHE_BYTES)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
