from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.latency import (
    DEFAULT_MEMORY_HOOK_BUDGET_SECONDS,
    DEFAULT_RECALL_LATENCY_BUDGET_MS,
    MAX_MEMORY_HOOK_BUDGET_SECONDS,
    TIER_MEMORY_HOOK_BUDGET_SECONDS,
    TIER_RECALL_LATENCY_BUDGET_MS,
    bounded_memory_hook_budget_seconds,
)
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.operations import PRESETS, apply_preset
from astrbot_plugin_memory_companion.core import performance_tuning as perf_mod
from astrbot_plugin_memory_companion.core.performance_tuning import (
    ATLAS_SENTINELS,
    CROSS_MODULE_ZERO_SENTINELS,
    PERFORMANCE_PARAMS,
    PERFORMANCE_TIER_SPECS,
    SQLITE_SENTINELS,
    _detect_cgroup_cpu_limit,
    _detect_cgroup_memory_mb,
    _is_sentinel_value,
    build_performance_config_updates,
    detect_host_hardware,
    resolve_performance_plan,
    resolve_tier_defaults,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi
main_module = importlib.import_module("astrbot_plugin_memory_companion.main")


class _SaveableConfig(dict):
    """Minimal AstrBotConfig stand-in supporting save_config() and config_path."""

    def __init__(self, initial: dict | None = None, config_path: str = ""):
        super().__init__(initial or {})
        self.config_path = config_path
        self.save_calls = 0

    def save_config(self) -> None:
        self.save_calls += 1


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200):
        self.payload = payload
        self.json = payload
        self.status_code = status_code


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class PerformanceTierAndHardwareTests(unittest.TestCase):
    def test_five_tiers_resolve_expected_matrix(self) -> None:
        self.assertEqual(5, len(PERFORMANCE_TIER_SPECS))
        self.assertEqual(19, len(PERFORMANCE_PARAMS))

        hw_low = detect_host_hardware(host_memory_mb=1536, cpu_count=2, is_32bit=False)
        plan_auto_low = resolve_performance_plan({}, hardware=hw_low)
        self.assertEqual("auto", plan_auto_low.requested_profile)
        self.assertEqual("eco", plan_auto_low.effective_tier)
        self.assertEqual(8, plan_auto_low.sqlite_cache_size_mb)
        self.assertEqual(0, plan_auto_low.sqlite_mmap_size_mb)
        self.assertEqual(2, plan_auto_low.sqlite_read_pool_size)
        self.assertEqual("NORMAL", plan_auto_low.sqlite_synchronous)
        self.assertEqual("float16", plan_auto_low.vector_precision)
        self.assertEqual(64, plan_auto_low.vector_snapshot_cache_mb)
        self.assertFalse(plan_auto_low.startup_vector_warmup_enabled)
        self.assertEqual(1, plan_auto_low.embedding_background_concurrency)
        self.assertEqual(2.0, plan_auto_low.hook_request_budget_seconds)
        self.assertEqual(1200, plan_auto_low.recall_latency_budget_ms)
        self.assertEqual(4 * 1024 * 1024, plan_auto_low.wal_checkpoint_min_bytes)
        self.assertEqual(90, plan_auto_low.background_grace_seconds)

        hw_mid = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)
        plan_auto_mid = resolve_performance_plan({}, hardware=hw_mid)
        self.assertEqual("balanced", plan_auto_mid.effective_tier)
        self.assertEqual(32, plan_auto_mid.sqlite_cache_size_mb)
        self.assertEqual(256, plan_auto_mid.sqlite_mmap_size_mb)
        self.assertEqual(4, plan_auto_mid.sqlite_read_pool_size)
        self.assertEqual("float32", plan_auto_mid.vector_precision)
        self.assertEqual(256, plan_auto_mid.vector_snapshot_cache_mb)
        self.assertTrue(plan_auto_mid.startup_vector_warmup_enabled)
        self.assertEqual(2, plan_auto_mid.embedding_background_concurrency)
        self.assertEqual(3.0, plan_auto_mid.hook_request_budget_seconds)
        self.assertEqual(1800, plan_auto_mid.recall_latency_budget_ms)
        self.assertEqual(8 * 1024 * 1024, plan_auto_mid.wal_checkpoint_min_bytes)
        self.assertEqual(60, plan_auto_mid.background_grace_seconds)

        hw_high = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        plan_auto_high = resolve_performance_plan({}, hardware=hw_high)
        self.assertEqual("turbo", plan_auto_high.effective_tier)
        self.assertEqual(64, plan_auto_high.sqlite_cache_size_mb)
        self.assertEqual(512, plan_auto_high.sqlite_mmap_size_mb)
        self.assertEqual(4, plan_auto_high.sqlite_read_pool_size)
        self.assertEqual(512, plan_auto_high.vector_snapshot_cache_mb)
        self.assertEqual(4, plan_auto_high.embedding_background_concurrency)
        self.assertEqual(2200, plan_auto_high.recall_latency_budget_ms)
        self.assertEqual(16 * 1024 * 1024, plan_auto_high.wal_checkpoint_min_bytes)
        self.assertEqual(30, plan_auto_high.background_grace_seconds)

        hw_32g = detect_host_hardware(host_memory_mb=32768, cpu_count=16, is_32bit=False)
        plan_32g = resolve_performance_plan({"performance": {"profile": "turbo"}}, hardware=hw_32g)
        self.assertEqual(1024, plan_32g.sqlite_mmap_size_mb)
        self.assertEqual(4, plan_32g.sqlite_read_pool_size)

        plan_compat = resolve_performance_plan({"performance": {"profile": "compat"}}, hardware=hw_32g)
        self.assertEqual("compat", plan_compat.effective_tier)
        self.assertEqual(16, plan_compat.sqlite_cache_size_mb)
        self.assertEqual(0, plan_compat.sqlite_mmap_size_mb)
        self.assertEqual(2, plan_compat.sqlite_read_pool_size)
        self.assertEqual("FULL", plan_compat.sqlite_synchronous)
        self.assertEqual("float32", plan_compat.vector_precision)
        self.assertEqual(128, plan_compat.vector_snapshot_cache_mb)
        self.assertFalse(plan_compat.startup_vector_warmup_enabled)
        self.assertEqual(1, plan_compat.embedding_background_concurrency)
        self.assertEqual(5.0, plan_compat.hook_request_budget_seconds)
        self.assertEqual(3000, plan_compat.recall_latency_budget_ms)
        self.assertEqual(4 * 1024 * 1024, plan_compat.wal_checkpoint_min_bytes)
        self.assertEqual(120, plan_compat.background_grace_seconds)

    def test_cgroup_v2_and_v1_memory_and_cpu_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v2_mem = root / "memory.max"
            v1_mem = root / "memory.limit_in_bytes"
            v2_cpu = root / "cpu.max"
            v1_quota = root / "cpu.cfs_quota_us"
            v1_period = root / "cpu.cfs_period_us"

            # cgroup v2 finite limit takes priority
            v2_mem.write_text("2147483648\n", encoding="utf-8")
            v1_mem.write_text("4294967296\n", encoding="utf-8")
            mb, src = _detect_cgroup_memory_mb(v2_path=v2_mem, v1_path=v1_mem)
            self.assertEqual(2048, mb)
            self.assertEqual("cgroup_v2", src)

            # cgroup v2 "max" falls back to v1 finite limit
            v2_mem.write_text("max\n", encoding="utf-8")
            v1_mem.write_text("1073741824\n", encoding="utf-8")
            mb, src = _detect_cgroup_memory_mb(v2_path=v2_mem, v1_path=v1_mem)
            self.assertEqual(1024, mb)
            self.assertEqual("cgroup_v1", src)

            # cgroup v1 huge kernel sentinel means unlimited
            v1_mem.write_text("9223372036854771712\n", encoding="utf-8")
            mb, src = _detect_cgroup_memory_mb(v2_path=v2_mem, v1_path=v1_mem)
            self.assertIsNone(mb)
            self.assertEqual("", src)

            # cgroup CPU quota v2 and v1
            v2_cpu.write_text("200000 100000\n", encoding="utf-8")
            self.assertEqual(2, _detect_cgroup_cpu_limit(v2_path=v2_cpu, v1_quota_path=v1_quota, v1_period_path=v1_period))
            v2_cpu.write_text("max 100000\n", encoding="utf-8")
            v1_quota.write_text("150000\n", encoding="utf-8")
            v1_period.write_text("100000\n", encoding="utf-8")
            self.assertEqual(2, _detect_cgroup_cpu_limit(v2_path=v2_cpu, v1_quota_path=v1_quota, v1_period_path=v1_period))

        # Container cgroup limit tighter than host RAM drives eco recommendation
        hw = detect_host_hardware(host_memory_mb=32768, cgroup_memory_mb=2048, cpu_count=2, is_32bit=False)
        self.assertEqual(2048, hw.effective_memory_mb)
        self.assertEqual("cgroup_v2", hw.memory_source)
        self.assertEqual("eco", hw.recommended_tier)
        self.assertIn("cgroup", hw.recommendation_reason)

    def test_anti_oom_clamping_and_32bit_mmap_guard(self) -> None:
        hw_1g = detect_host_hardware(host_memory_mb=1024, cpu_count=2, is_32bit=False)
        _updated, plan = build_performance_config_updates(
            {},
            profile="turbo",
            overrides={
                "performance.sqlite_cache_size_mb": 256,
                "performance.sqlite_mmap_size_mb": 1024,
                "retrieval_advanced.vector_snapshot_cache_mb": 1024,
            },
            hardware=hw_1g,
        )
        # 10% of 1024 = 102 MB; 25% of 1024 = 256 MB; 30% of 1024 = 307 MB
        self.assertEqual(102, plan.sqlite_cache_size_mb)
        self.assertEqual(256, plan.sqlite_mmap_size_mb)
        self.assertEqual(307, plan.vector_snapshot_cache_mb)
        clamped_keys = {item["key"] for item in plan.clamped_fields}
        self.assertEqual(
            {
                "performance.sqlite_cache_size_mb",
                "performance.sqlite_mmap_size_mb",
                "retrieval_advanced.vector_snapshot_cache_mb",
            },
            clamped_keys,
        )
        for item in plan.clamped_fields:
            self.assertIn("防爆内存保护", item["reason"])

        # 32-bit environment forces mmap_size_mb = 0 even when overridden
        hw_32bit = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=True)
        _u32, plan_32 = build_performance_config_updates(
            {},
            profile="balanced",
            overrides={"performance.sqlite_mmap_size_mb": 512},
            hardware=hw_32bit,
        )
        self.assertEqual(0, plan_32.sqlite_mmap_size_mb)
        self.assertTrue(any(c["key"] == "performance.sqlite_mmap_size_mb" and "32 位" in c["reason"] for c in plan_32.clamped_fields))

    def test_sparse_overrides_preserve_reset_and_functional_preset_orthogonality(self) -> None:
        hw = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        raw: dict = {}

        # Apply eco + 2 sparse overrides
        raw, plan1 = build_performance_config_updates(
            raw,
            profile="eco",
            overrides={
                "memory_injection.hook_request_budget_seconds": 6.0,
                "performance.sqlite_cache_size_mb": 24,
            },
            hardware=hw,
        )
        self.assertEqual(2, len(plan1.overrides))
        self.assertEqual(6.0, plan1.hook_request_budget_seconds)
        self.assertEqual(24, plan1.sqlite_cache_size_mb)
        self.assertEqual(SQLITE_SENTINELS["performance.sqlite_mmap_size_mb"], raw["performance"]["sqlite_mmap_size_mb"])

        # Switch eco -> turbo keeping sparse overrides
        raw, plan2 = build_performance_config_updates(
            raw,
            profile="turbo",
            preserve_overrides=True,
            hardware=hw,
        )
        self.assertEqual("turbo", plan2.effective_tier)
        self.assertEqual(6.0, plan2.hook_request_budget_seconds)
        self.assertEqual(24, plan2.sqlite_cache_size_mb)
        self.assertEqual(512, plan2.sqlite_mmap_size_mb)  # adopted turbo default
        self.assertEqual("float32", plan2.vector_precision)  # adopted turbo default

        # Restore single override to follow tier via None
        raw, plan3 = build_performance_config_updates(
            raw,
            overrides={"memory_injection.hook_request_budget_seconds": None},
            preserve_overrides=True,
            hardware=hw,
        )
        self.assertEqual(3.0, plan3.hook_request_budget_seconds)
        self.assertNotIn("memory_injection.hook_request_budget_seconds", plan3.overrides)
        self.assertIn("performance.sqlite_cache_size_mb", plan3.overrides)

        # Reset all overrides
        raw, plan4 = build_performance_config_updates(
            raw,
            profile="turbo",
            reset_overrides=True,
            hardware=hw,
        )
        self.assertEqual({}, plan4.overrides)
        self.assertEqual(64, plan4.sqlite_cache_size_mb)
        self.assertEqual(0, raw["performance"]["sqlite_cache_size_mb"])

        # Reject unknown or protected security keys
        with self.assertRaises(ValueError):
            build_performance_config_updates(
                raw,
                overrides={"visibility.enable_acl_rules": False},
                hardware=hw,
            )

        # Functional presets (light / standard / companion) have ZERO overlap with performance params
        perf_keys = {spec.key for spec in PERFORMANCE_PARAMS}
        for preset_name, preset_values in PRESETS.items():
            self.assertEqual(set(), perf_keys & set(preset_values), f"{preset_name} overlaps performance params")
        apply_preset(raw, "companion")
        plan_after_func = resolve_performance_plan(raw, hardware=hw)
        self.assertEqual("turbo", plan_after_func.effective_tier)
        self.assertEqual(64, plan_after_func.sqlite_cache_size_mb)

    def test_hook_budget_ceiling_8s_and_plugin_profile_fallback(self) -> None:
        self.assertEqual(8.0, MAX_MEMORY_HOOK_BUDGET_SECONDS)
        self.assertEqual(3.0, DEFAULT_MEMORY_HOOK_BUDGET_SECONDS)
        self.assertEqual(1800, DEFAULT_RECALL_LATENCY_BUDGET_MS)
        self.assertEqual(5.0, bounded_memory_hook_budget_seconds(5.0))
        self.assertEqual(8.0, bounded_memory_hook_budget_seconds(8.0))
        self.assertEqual(8.0, bounded_memory_hook_budget_seconds(15.0))

        shell_empty = main_module.MemoryCompanionPlugin.__new__(main_module.MemoryCompanionPlugin)
        shell_empty.service = SimpleNamespace(config=ConfigView({}))
        self.assertEqual(0.0, shell_empty._hook_request_budget_seconds())

        shell_compat = main_module.MemoryCompanionPlugin.__new__(main_module.MemoryCompanionPlugin)
        shell_compat.service = SimpleNamespace(config=ConfigView({"performance": {"profile": "compat"}}))
        self.assertEqual(5.0, shell_compat._hook_request_budget_seconds())

        # Schema-materialized default 2.0 alongside performance section must align with performance plan
        hw_mid = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)
        with patch.object(perf_mod, "detect_host_hardware", return_value=hw_mid):
            for profile_name, expected_budget in (
                ("auto", 3.0),
                ("eco", 2.0),
                ("balanced", 3.0),
                ("compat", 5.0),
            ):
                shell = main_module.MemoryCompanionPlugin.__new__(main_module.MemoryCompanionPlugin)
                shell.service = SimpleNamespace(
                    config=ConfigView(
                        {
                            "performance": {"profile": profile_name},
                            "memory_injection": {"hook_request_budget_seconds": 2.0},
                        }
                    )
                )
                self.assertEqual(expected_budget, shell._hook_request_budget_seconds(), profile_name)
                self.assertEqual(
                    resolve_performance_plan(shell.service.config, hardware=hw_mid).hook_request_budget_seconds,
                    shell._hook_request_budget_seconds(),
                )

            # Explicit low budget 0.15s (>= MIN 0.1s) must NOT be silently lifted to 0.5s
            shell_low = main_module.MemoryCompanionPlugin.__new__(main_module.MemoryCompanionPlugin)
            shell_low.service = SimpleNamespace(
                config=ConfigView(
                    {
                        "performance": {"profile": "auto"},
                        "memory_injection": {"hook_request_budget_seconds": 0.15},
                    }
                )
            )
            self.assertEqual(0.15, shell_low._hook_request_budget_seconds())
            self.assertEqual(
                0.15,
                resolve_performance_plan(shell_low.service.config, hardware=hw_mid).hook_request_budget_seconds,
            )

    def test_zero_sentinel_budget_keys_follow_tier_and_never_clamp_to_minimums(self) -> None:
        hw_mid = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)

        # Single source of truth: latency.py tier maps drive performance_tuning defaults
        self.assertIs(TIER_MEMORY_HOOK_BUDGET_SECONDS, perf_mod.TIER_MEMORY_HOOK_BUDGET_SECONDS)
        self.assertIs(TIER_RECALL_LATENCY_BUDGET_MS, perf_mod.TIER_RECALL_LATENCY_BUDGET_MS)
        for tier in ("eco", "balanced", "turbo", "compat"):
            tier_defs = resolve_tier_defaults(tier, hw_mid)
            self.assertEqual(
                TIER_MEMORY_HOOK_BUDGET_SECONDS[tier],
                tier_defs["memory_injection.hook_request_budget_seconds"],
            )
            self.assertEqual(
                TIER_RECALL_LATENCY_BUDGET_MS[tier],
                tier_defs["retrieval_advanced.recall_latency_budget_ms"],
            )

        # Minimal zero-budget repro without explicit performance profile falls back to balanced defaults
        minimal_plan = resolve_performance_plan(
            {
                "memory_injection": {"hook_request_budget_seconds": 0.0},
                "retrieval_advanced": {"recall_latency_budget_ms": 0},
            },
            hardware=hw_mid,
        )
        self.assertEqual("balanced", minimal_plan.effective_tier)
        self.assertEqual(3.0, minimal_plan.hook_request_budget_seconds)
        self.assertEqual(1800, minimal_plan.recall_latency_budget_ms)
        self.assertEqual({}, minimal_plan.overrides)
        self.assertEqual((), minimal_plan.clamped_fields)

        sentinel_inputs = (
            0,
            0.0,
            -0.0,
            -1,
            -0.5,
            "",
            "   ",
            None,
            float("nan"),
            float("inf"),
            float("-inf"),
            "nan",
            "inf",
            "-inf",
        )
        for managed in (False, True):
            for tier, expected_hook, expected_recall, expected_conc, expected_wal in (
                ("eco", 2.0, 1200, 1, 4 * 1024 * 1024),
                ("balanced", 3.0, 1800, 2, 8 * 1024 * 1024),
                ("turbo", 3.0, 2200, 4, 16 * 1024 * 1024),
                ("compat", 5.0, 3000, 1, 4 * 1024 * 1024),
            ):
                for zero_val in sentinel_inputs:
                    with self.subTest(managed=managed, tier=tier, zero_val=zero_val):
                        cfg = {
                            "performance": {"profile": tier, "managed_by_profile": managed, "applied_tier": tier},
                            "memory_injection": {"hook_request_budget_seconds": zero_val},
                            "retrieval_advanced": {
                                "recall_latency_budget_ms": zero_val,
                                "embedding_background_concurrency": zero_val,
                            },
                            "maintenance": {"wal_checkpoint_min_bytes": zero_val},
                        }
                        plan = resolve_performance_plan(cfg, hardware=hw_mid)
                        self.assertEqual(expected_hook, plan.hook_request_budget_seconds)
                        self.assertEqual(expected_recall, plan.recall_latency_budget_ms)
                        self.assertEqual(expected_conc, plan.embedding_background_concurrency)
                        self.assertEqual(expected_wal, plan.wal_checkpoint_min_bytes)
                        self.assertEqual({}, plan.overrides)
                        self.assertEqual((), plan.clamped_fields)

                        shell = main_module.MemoryCompanionPlugin.__new__(main_module.MemoryCompanionPlugin)
                        shell.service = SimpleNamespace(config=ConfigView(cfg))
                        with patch.object(perf_mod, "detect_host_hardware", return_value=hw_mid):
                            self.assertEqual(expected_hook, shell._hook_request_budget_seconds())

        # Explicit positive overrides are preserved cleanly without clamping
        positive_plan = resolve_performance_plan(
            {
                "performance": {"profile": "balanced"},
                "memory_injection": {"hook_request_budget_seconds": 2.5},
                "retrieval_advanced": {
                    "recall_latency_budget_ms": 2500,
                    "embedding_background_concurrency": 3,
                },
                "maintenance": {"wal_checkpoint_min_bytes": 12 * 1024 * 1024},
            },
            hardware=hw_mid,
        )
        self.assertEqual(2.5, positive_plan.hook_request_budget_seconds)
        self.assertEqual(2500, positive_plan.recall_latency_budget_ms)
        self.assertEqual(3, positive_plan.embedding_background_concurrency)
        self.assertEqual(12 * 1024 * 1024, positive_plan.wal_checkpoint_min_bytes)
        self.assertEqual((), positive_plan.clamped_fields)

        # Raw sentinel overrides even when stale stored_overrides still holds a positive number
        plan_stale_cleared = resolve_performance_plan(
            {
                "performance": {
                    "profile": "compat",
                    "managed_by_profile": True,
                    "applied_tier": "compat",
                    "overrides": {
                        "memory_injection.hook_request_budget_seconds": 6.5,
                        "retrieval_advanced.recall_latency_budget_ms": 4000,
                    },
                },
                "memory_injection": {"hook_request_budget_seconds": 0.0},
                "retrieval_advanced": {"recall_latency_budget_ms": float("nan")},
            },
            hardware=hw_mid,
        )
        self.assertEqual(5.0, plan_stale_cleared.hook_request_budget_seconds)
        self.assertEqual(3000, plan_stale_cleared.recall_latency_budget_ms)
        self.assertEqual({}, plan_stale_cleared.overrides)
        self.assertEqual((), plan_stale_cleared.clamped_fields)

        # Passing 0 / -1 / NaN via POST /performance/tuning clears an existing override cleanly
        raw, plan_set = build_performance_config_updates(
            {},
            profile="balanced",
            overrides={
                "memory_injection.hook_request_budget_seconds": 6.0,
                "retrieval_advanced.recall_latency_budget_ms": 4000,
                "retrieval_advanced.embedding_background_concurrency": 5,
                "maintenance.wal_checkpoint_min_bytes": 16 * 1024 * 1024,
            },
            hardware=hw_mid,
        )
        self.assertEqual(6.0, plan_set.hook_request_budget_seconds)
        self.assertEqual(4000, plan_set.recall_latency_budget_ms)
        self.assertEqual(5, plan_set.embedding_background_concurrency)
        self.assertEqual(16 * 1024 * 1024, plan_set.wal_checkpoint_min_bytes)
        _updated, plan_reset = build_performance_config_updates(
            raw,
            overrides={
                "memory_injection.hook_request_budget_seconds": 0,
                "retrieval_advanced.recall_latency_budget_ms": -1,
                "retrieval_advanced.embedding_background_concurrency": 0,
                "maintenance.wal_checkpoint_min_bytes": float("nan"),
            },
            hardware=hw_mid,
        )
        self.assertEqual(3.0, plan_reset.hook_request_budget_seconds)
        self.assertEqual(1800, plan_reset.recall_latency_budget_ms)
        self.assertEqual(2, plan_reset.embedding_background_concurrency)
        self.assertEqual(8 * 1024 * 1024, plan_reset.wal_checkpoint_min_bytes)
        self.assertEqual({}, plan_reset.overrides)
        self.assertEqual((), plan_reset.clamped_fields)

    def test_zero_means_auto_metadata_matches_all_zero_sentinel_specs(self) -> None:
        expected_zero_auto_keys = (
            {k for k, v in SQLITE_SENTINELS.items() if v == 0}
            | {k for k, v in ATLAS_SENTINELS.items() if v == 0}
            | set(CROSS_MODULE_ZERO_SENTINELS)
        )
        actual_zero_auto_keys = {spec.key for spec in PERFORMANCE_PARAMS if spec.zero_means_auto}
        self.assertEqual(expected_zero_auto_keys, actual_zero_auto_keys)
        for spec in PERFORMANCE_PARAMS:
            self.assertEqual(spec.zero_means_auto, spec.to_dict()["zero_means_auto"], spec.key)
            if spec.zero_means_auto:
                self.assertIn(spec.value_type, {"int", "float"}, spec.key)
                self.assertTrue(_is_sentinel_value(spec.key, 0), spec.key)
                self.assertTrue(_is_sentinel_value(spec.key, 0.0), spec.key)
                self.assertTrue(_is_sentinel_value(spec.key, -1), spec.key)
                self.assertTrue(_is_sentinel_value(spec.key, float("nan")), spec.key)
                self.assertTrue(_is_sentinel_value(spec.key, float("inf")), spec.key)

    def test_clamp_kind_distinguishes_range_bound_from_ram_oom(self) -> None:
        hw_1g = detect_host_hardware(host_memory_mb=1024, cpu_count=2, is_32bit=False)
        _u1, plan_range = build_performance_config_updates(
            {},
            profile="balanced",
            overrides={
                "memory_injection.hook_request_budget_seconds": 0.05,
                "retrieval_advanced.recall_latency_budget_ms": 200,
            },
            hardware=hw_1g,
        )
        self.assertEqual(0.1, plan_range.hook_request_budget_seconds)
        self.assertEqual(500, plan_range.recall_latency_budget_ms)
        range_by_key = {c["key"]: c for c in plan_range.clamped_fields}
        self.assertEqual("range_bound", range_by_key["memory_injection.hook_request_budget_seconds"]["kind"])
        self.assertEqual("range_bound", range_by_key["retrieval_advanced.recall_latency_budget_ms"]["kind"])

        _u2, plan_upper = build_performance_config_updates(
            {},
            profile="balanced",
            overrides={"memory_injection.hook_request_budget_seconds": 12.0},
            hardware=hw_1g,
        )
        self.assertEqual(8.0, plan_upper.hook_request_budget_seconds)
        self.assertEqual(1, len(plan_upper.clamped_fields))
        self.assertEqual("range_bound", plan_upper.clamped_fields[0]["kind"])

        _u3, plan_mixed = build_performance_config_updates(
            {},
            profile="turbo",
            overrides={
                "performance.sqlite_cache_size_mb": 256,
                "memory_injection.hook_request_budget_seconds": 0.05,
            },
            hardware=hw_1g,
        )
        mixed_by_key = {c["key"]: c for c in plan_mixed.clamped_fields}
        self.assertEqual("ram_oom", mixed_by_key["performance.sqlite_cache_size_mb"]["kind"])
        self.assertEqual("range_bound", mixed_by_key["memory_injection.hook_request_budget_seconds"]["kind"])

        hw_32bit = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=True)
        _u4, plan_32 = build_performance_config_updates(
            {},
            profile="balanced",
            overrides={"performance.sqlite_mmap_size_mb": 512},
            hardware=hw_32bit,
        )
        mmap_items = [c for c in plan_32.clamped_fields if c["key"] == "performance.sqlite_mmap_size_mb"]
        self.assertEqual(1, len(mmap_items))
        self.assertEqual("ram_oom", mmap_items[0]["kind"])


class StoreHotReloadDiskGuardAndApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_store_hot_reload_updates_pragmas_and_rolls_read_pool_safely(self) -> None:
        hw = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        plan_balanced = resolve_performance_plan({"performance": {"profile": "balanced"}}, hardware=hw)
        plan_compat = resolve_performance_plan({"performance": {"profile": "compat"}}, hardware=hw)

        store = MemoryStore(self.tmp_dir / "hot_reload.db", performance_plan=plan_balanced)
        store.initialize()
        try:
            self.assertEqual(-32768, store._conn.execute("PRAGMA cache_size").fetchone()[0])
            expected_balanced_mmap = 0 if sys.platform == "win32" else 256 * 1024 * 1024
            self.assertEqual(expected_balanced_mmap, store._conn.execute("PRAGMA mmap_size").fetchone()[0])
            self.assertEqual(1, store._conn.execute("PRAGMA synchronous").fetchone()[0])  # NORMAL = 1
            self.assertEqual(4, store._read_pool_max)

            # Open dedicated read connections AND have 1 idle + 1 in-flight pooled connection simultaneously
            rconn, _ = store._read_connection_for_bundle()
            tconn, _ = store._timeline_read_connection()
            vconn, _ = store._vector_read_connection()
            pooled_idle = store._acquire_pooled_read_conn_sync()
            pooled_inflight = store._acquire_pooled_read_conn_sync()
            store._release_pooled_read_conn_sync(pooled_idle)
            try:
                gen_before = store._read_pool_generation
                report = store.apply_performance_plan(plan_compat)
                self.assertEqual(gen_before + 1, report["read_pool_generation"])
                self.assertEqual(2, report["read_pool_max"])
                self.assertEqual(2, store._read_pool_max)
                self.assertEqual(1, report["idle_connections_recycled"])

                # Main and dedicated read connections updated live
                self.assertEqual(-16384, store._conn.execute("PRAGMA cache_size").fetchone()[0])
                self.assertEqual(0, store._conn.execute("PRAGMA mmap_size").fetchone()[0])
                self.assertEqual(2, store._conn.execute("PRAGMA synchronous").fetchone()[0])  # FULL = 2
                for conn in (rconn, tconn, vconn):
                    self.assertEqual(-16384, conn.execute("PRAGMA cache_size").fetchone()[0])
                    self.assertEqual(0, conn.execute("PRAGMA mmap_size").fetchone()[0])

                # In-flight pooled connection still completes its query and closes cleanly on release
                self.assertEqual(1, pooled_inflight.execute("SELECT 1").fetchone()[0])
            finally:
                store._release_pooled_read_conn_sync(pooled_inflight)
            self.assertNotIn(pooled_inflight, store._read_pool_all)
            self.assertEqual(0, len(store._read_pool_idle))

            # Next pooled checkout picks up new generation & role-tiered pool PRAGMAs (<= 8 MiB)
            fresh = store._acquire_pooled_read_conn_sync()
            try:
                self.assertEqual(-8192, fresh.execute("PRAGMA cache_size").fetchone()[0])
                self.assertEqual(0, fresh.execute("PRAGMA mmap_size").fetchone()[0])
                self.assertEqual(store._read_pool_generation, store._read_pool_conn_gen[fresh])
            finally:
                store._release_pooled_read_conn_sync(fresh)
        finally:
            store.close()

    async def test_full_vacuum_22x_disk_preflight_and_exclusive_lock(self) -> None:
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config=_SaveableConfig({"startup": {"background_grace_seconds": 0}}),
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            # 1) Disk space too low -> full VACUUM blocked cleanly, regular slimming still works
            with patch.object(service.store, "_available_disk_bytes", return_value=10 * 1024 * 1024):
                health = await service.database_health_snapshot()
                self.assertFalse(health["primary"]["disk_preflight"]["ok"])
                self.assertIn("2.2", health["primary"]["disk_preflight"]["message"])

                blocked = await service.optimize_and_shrink_database(
                    transcode_limit=0,
                    run_full_vacuum=True,
                )
                self.assertFalse(blocked["ok"])
                self.assertEqual("insufficient_disk_space", blocked["error_code"])
                self.assertIn("2.2", blocked["error"])

                regular = await service.optimize_and_shrink_database(
                    transcode_limit=0,
                    run_full_vacuum=False,
                )
                self.assertTrue(regular["ok"])

            # 2) Concurrent optimize_and_shrink_database rejected cleanly via exclusive asyncio.Lock
            started = asyncio.Event()
            release = asyncio.Event()
            orig_opt = service.store.optimize_and_shrink

            async def _slow_opt(*args, **kwargs):
                started.set()
                await release.wait()
                return await orig_opt(*args, **kwargs)

            with patch.object(service.store, "optimize_and_shrink", side_effect=_slow_opt):
                first_task = asyncio.create_task(
                    service.optimize_and_shrink_database(transcode_limit=0, run_full_vacuum=False)
                )
                await asyncio.wait_for(started.wait(), timeout=2.0)
                second = await service.optimize_and_shrink_database(transcode_limit=0, run_full_vacuum=False)
                self.assertFalse(second["ok"])
                self.assertEqual("db_optimize_in_progress", second["error_code"])
                release.set()
                first = await first_task
                self.assertTrue(first["ok"])

            # 3) Disk usage probe failure (None / OSError) -> fail-closed blocks full VACUUM, regular slimming works
            with patch.object(service.store, "_available_disk_bytes", return_value=None):
                health_unavail = await service.database_health_snapshot()
                self.assertFalse(health_unavail["primary"]["disk_preflight"]["ok"])
                self.assertEqual("disk_usage_unavailable", health_unavail["primary"]["disk_preflight"]["reason"])
                self.assertIn("无法读取磁盘剩余空间", health_unavail["primary"]["disk_preflight"]["message"])
                self.assertIn("一键常规无损瘦身", health_unavail["primary"]["disk_preflight"]["message"])

                blocked_unavail = await service.optimize_and_shrink_database(
                    transcode_limit=0,
                    run_full_vacuum=True,
                )
                self.assertFalse(blocked_unavail["ok"])
                self.assertEqual("disk_usage_unavailable", blocked_unavail["error_code"])
                self.assertEqual(
                    "full_vacuum_blocked_disk_usage_unavailable",
                    blocked_unavail["primary"]["vacuum_mode"],
                )
                self.assertIn("一键常规无损瘦身", blocked_unavail["error"])

                regular_unavail = await service.optimize_and_shrink_database(
                    transcode_limit=0,
                    run_full_vacuum=False,
                )
                self.assertTrue(regular_unavail["ok"])

            # 4) Scoped store (req041_scoped.db) full VACUUM enforces independent 2.2x + 64 MiB & fail-closed preflight
            scoped = service.scoped_store
            with scoped._transaction() as conn:
                conn.execute(
                    """INSERT INTO scoped_records(
                           namespace_scope, record_kind, record_id, revision,
                           payload_json, payload_hash, policy_version, migration_epoch,
                           deleted, erased, updated_at
                       ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)""",
                    ("ns:test", "memory", "rec-keep-1", 1, '{"text":"keep"}', "hash1", "v1", "ep1", 1.0),
                )

            def _seed_old_scoped_op(event_id: str) -> None:
                with scoped._transaction() as conn:
                    conn.execute(
                        """INSERT INTO scoped_operations(
                               event_id, migration_epoch, request_hash, result_code, created_at
                           ) VALUES(?, ?, ?, ?, ?)""",
                        (event_id, "ep1", "rh1", "ok", 1.0),
                    )

            _seed_old_scoped_op("op-old-low")
            with patch.object(scoped, "_available_disk_bytes", return_value=8 * 1024 * 1024):
                scoped_health_low = scoped.health_snapshot()
                self.assertFalse(scoped_health_low["disk_preflight"]["ok"])
                self.assertEqual("insufficient_disk_space", scoped_health_low["disk_preflight"]["reason"])

                scoped_low = scoped.prune_expired_operations(run_full_vacuum=True)
                self.assertEqual(1, scoped_low["deleted_operations"])
                self.assertFalse(scoped_low["disk_preflight"]["ok"])
                self.assertEqual("full_vacuum_blocked_insufficient_disk_space", scoped_low["vacuum_mode"])
                self.assertEqual("insufficient_disk_space", scoped_low["vacuum_skipped_reason"])
                self.assertIn("2.2", scoped_low["vacuum_skipped_message"])

            _seed_old_scoped_op("op-old-none")
            with patch.object(scoped, "_available_disk_bytes", return_value=None):
                scoped_health_none = scoped.health_snapshot()
                self.assertFalse(scoped_health_none["disk_preflight"]["ok"])
                self.assertEqual("disk_usage_unavailable", scoped_health_none["disk_preflight"]["reason"])

                scoped_none = scoped.prune_expired_operations(run_full_vacuum=True)
                self.assertEqual(1, scoped_none["deleted_operations"])
                self.assertFalse(scoped_none["disk_preflight"]["ok"])
                self.assertEqual("full_vacuum_blocked_disk_usage_unavailable", scoped_none["vacuum_mode"])
                self.assertEqual("disk_usage_unavailable", scoped_none["vacuum_skipped_reason"])

            _seed_old_scoped_op("op-old-ok")
            with patch.object(scoped, "_available_disk_bytes", return_value=512 * 1024 * 1024):
                scoped_ok = scoped.prune_expired_operations(run_full_vacuum=True)
                self.assertEqual(1, scoped_ok["deleted_operations"])
                self.assertTrue(scoped_ok["disk_preflight"]["ok"])
                self.assertTrue(scoped_ok["vacuumed"])
                self.assertEqual("full_vacuum_incremental_enabled", scoped_ok["vacuum_mode"])

            # Verify business data in scoped_records is untouched across all prune/vacuum paths
            with scoped._connection() as conn:
                kept = conn.execute(
                    "SELECT COUNT(*) FROM scoped_records WHERE record_id='rec-keep-1'"
                ).fetchone()[0]
                self.assertEqual(1, int(kept))
        finally:
            service.close()

    async def test_performance_tuning_and_db_optimize_api_auth_csrf_and_persistence(self) -> None:
        cfg = _SaveableConfig({"startup": {"background_grace_seconds": 0}}, config_path=str(self.tmp_dir / "cfg.json"))
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config=cfg,
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            plugin = SimpleNamespace(service=service, context=SimpleNamespace(), terminated=False)
            api = PluginPageApi(plugin)
            wrapped_tuning = api._wrap_route("/performance/tuning", api.performance_tuning)
            wrapped_csrf = api._wrap_route("/ui/csrf", api.ui_csrf)
            wrapped_optimize = api._wrap_route("/maintenance/db_optimize", api.db_optimize)

            async def _call(fn, *, method="GET", payload=None, headers=None):
                req = SimpleNamespace(
                    args={},
                    method=method,
                    get_json=AsyncMock(return_value=payload if payload is not None else {}),
                )
                if headers is not None:
                    req.headers = headers
                with patch.object(page_api_module, "request", req), patch.object(
                    page_api_module, "jsonify", side_effect=_fake_jsonify
                ):
                    return await fn()

            # 1) GET /performance/tuning succeeds and returns complete metadata
            get_resp = await _call(wrapped_tuning, method="GET")
            self.assertEqual(200, get_resp.status_code)
            tuning = get_resp.payload["tuning"]
            self.assertEqual(5, len(tuning["tiers"]))
            self.assertEqual(5, len(tuning["groups"]))
            self.assertEqual(19, len(tuning["params"]))
            self.assertIn("hardware", tuning)
            self.assertIn("db_summary", tuning)

            # 2) POST /performance/tuning enforces CSRF for browser requests
            browser_headers = {"Origin": "http://127.0.0.1:6185"}
            no_csrf = await _call(
                wrapped_tuning,
                method="POST",
                payload={"profile": "eco"},
                headers=browser_headers,
            )
            self.assertEqual(403, no_csrf.status_code)
            self.assertEqual("csrf_required", no_csrf.payload["error"])

            csrf_resp = await _call(wrapped_csrf, method="GET")
            token = csrf_resp.payload["token"]

            # 3) POST /performance/tuning enforces dashboard admin check
            with patch.object(api, "_dashboard_admin_state", return_value="denied"):
                denied = await _call(
                    wrapped_tuning,
                    method="POST",
                    payload={"profile": "eco", "csrf_token": token},
                    headers=browser_headers,
                )
            self.assertEqual(403, denied.status_code)
            self.assertEqual("admin_required", denied.payload["error"])

            # 4) Valid admin + CSRF persists config & hot-reloads store PRAGMAs + semaphore
            with patch.object(api, "_dashboard_admin_state", return_value="allowed"):
                ok_resp = await _call(
                    wrapped_tuning,
                    method="POST",
                    payload={
                        "profile": "compat",
                        "overrides": {"memory_injection.hook_request_budget_seconds": 6.5},
                        "preserve_overrides": False,
                        "csrf_token": token,
                    },
                    headers=browser_headers,
                )
            self.assertEqual(200, ok_resp.status_code)
            self.assertGreaterEqual(cfg.save_calls, 1)
            saved_tuning = ok_resp.payload["tuning"]
            self.assertEqual("compat", saved_tuning["profile"])
            self.assertEqual(6.5, saved_tuning["effective_values"]["memory_injection.hook_request_budget_seconds"])
            self.assertEqual(1, saved_tuning["override_count"])
            self.assertEqual(2, service.store._conn.execute("PRAGMA synchronous").fetchone()[0])
            self.assertEqual(0, service.store._conn.execute("PRAGMA mmap_size").fetchone()[0])
            self.assertEqual(1, service._embedding_background_concurrency)

            # 5) POST /maintenance/db_optimize returns 400 when 2.2x disk preflight fails
            with (
                patch.object(api, "_dashboard_admin_state", return_value="allowed"),
                patch.object(service.store, "_available_disk_bytes", return_value=1024),
            ):
                low_disk = await _call(
                    wrapped_optimize,
                    method="POST",
                    payload={"run_full_vacuum": True, "transcode_limit": 0, "csrf_token": token},
                    headers=browser_headers,
                )
            self.assertEqual(400, low_disk.status_code)
            self.assertEqual("insufficient_disk_space", low_disk.payload["error_code"])

            # 6) /ui/capabilities marks tuning and db health/optimize routes visible
            cap_resp = await _call(api.ui_capabilities, method="GET")
            by_path = {row["path"]: row for row in cap_resp.payload["endpoints"]}
            for path in ("/performance/tuning", "/maintenance/db_health", "/maintenance/db_optimize"):
                self.assertEqual("visible", by_path[path]["exposure"])
        finally:
            service.close()

    async def test_runtime_retrieval_and_warmup_enforce_anti_oom_over_schema_defaults(self) -> None:
        hw_1g = detect_host_hardware(host_memory_mb=1024, cpu_count=2, is_32bit=False)
        ctx = SessionContext(
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="b1",
            persona_id="p1",
            session_id="qq:FriendMessage:u1",
        )
        # 1) Full schema defaults present in raw config on 1 GiB host -> auto->eco applies strictly
        schema_like_cfg = _SaveableConfig(
            {
                "performance": {"profile": "auto"},
                "retrieval": {"mode": "basic", "embedding_enabled": True},
                "retrieval_advanced": {
                    "vector_precision": "float32",
                    "vector_snapshot_cache_mb": 512,
                    "startup_vector_warmup_enabled": True,
                    "recall_latency_budget_ms": 1800,
                },
                "startup": {"background_grace_seconds": 60},
            }
        )
        with patch.object(perf_mod, "detect_host_hardware", return_value=hw_1g):
            service = MemoryCompanionService(
                context=SimpleNamespace(),
                config=schema_like_cfg,
                plugin_root=ROOT,
                data_dir=self.tmp_dir / "anti_oom_schema",
            )
            try:
                self.assertEqual(90, service._background_grace_seconds)
                self.assertEqual("float16", service.store.vector_storage_precision)
                self.assertEqual(64 * 1024 * 1024, service.store.vector_snapshot_cache_bytes)
                self.assertFalse(service.schedule_startup_vector_warmup())

                engine = await service._retrieval_engine(ctx)
                self.assertEqual(64 * 1024 * 1024, service.store.vector_snapshot_cache_bytes)
                self.assertEqual(1200, engine.latency_budget_ms)

                # 2) User manually writes oversized 2048 MB -> Anti-OOM 30% cap (307 MB) holds on next turn
                schema_like_cfg["retrieval_advanced"]["vector_snapshot_cache_mb"] = 2048
                service.refresh_performance_tuning()
                self.assertEqual(307 * 1024 * 1024, service.store.vector_snapshot_cache_bytes)
                await service._retrieval_engine(ctx)
                self.assertEqual(307 * 1024 * 1024, service.store.vector_snapshot_cache_bytes)
            finally:
                service.close()

    async def test_config_module_update_performance_switch_syncs_cross_module_without_false_overrides(self) -> None:
        hw_mid = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)
        cfg = _SaveableConfig({"startup": {"background_grace_seconds": 0}}, config_path=str(self.tmp_dir / "mod.json"))
        with patch.object(perf_mod, "detect_host_hardware", return_value=hw_mid):
            service = MemoryCompanionService(
                context=SimpleNamespace(),
                config=cfg,
                plugin_root=ROOT,
                data_dir=self.tmp_dir / "mod_switch",
            )
            try:
                plugin = SimpleNamespace(service=service, context=SimpleNamespace(), terminated=False)
                api = PluginPageApi(plugin)

                # Step 1: Save balanced via /performance/tuning (managed_by_profile=True, applied_tier="balanced")
                await service.apply_performance_tuning(profile="balanced", reset_overrides=True)
                self.assertEqual("balanced", cfg["performance"]["applied_tier"])
                self.assertEqual("float32", cfg["retrieval_advanced"]["vector_precision"])
                self.assertEqual(256, cfg["retrieval_advanced"]["vector_snapshot_cache_mb"])

                # Step 2: Switch profile to eco via generic POST /config/module/update (module="performance")
                payload = {"module": "performance", "values": {"profile": "eco"}}
                payload["confirm"] = api._expected_confirmation("/config/module/update", payload)[0]
                req = SimpleNamespace(args={}, method="POST", get_json=AsyncMock(return_value=payload))
                wrapped_update = api._wrap_route("/config/module/update", api.config_module_update)
                with patch.object(page_api_module, "request", req), patch.object(
                    page_api_module, "jsonify", side_effect=_fake_jsonify
                ):
                    resp = await wrapped_update()
                self.assertEqual(200, resp.status_code)

                # All cross-module keys synced to eco with ZERO phantom overrides
                snap = await service.get_performance_tuning_snapshot()
                self.assertEqual("eco", snap["profile"])
                self.assertEqual("eco", snap["effective_tier"])
                self.assertEqual(0, snap["override_count"])
                self.assertEqual("float16", cfg["retrieval_advanced"]["vector_precision"])
                self.assertEqual(64, cfg["retrieval_advanced"]["vector_snapshot_cache_mb"])
                self.assertEqual(2.0, cfg["memory_injection"]["hook_request_budget_seconds"])
                self.assertEqual(1200, cfg["retrieval_advanced"]["recall_latency_budget_ms"])
                self.assertEqual(-8192, service.store._conn.execute("PRAGMA cache_size").fetchone()[0])
                self.assertEqual(0, service.store._conn.execute("PRAGMA mmap_size").fetchone()[0])

                # Step 3: Even a direct external edit to profile (AstrBot native config) uses applied_tier cleanly
                cfg["performance"]["profile"] = "compat"
                plan_external = resolve_performance_plan(cfg, hardware=hw_mid)
                self.assertEqual("compat", plan_external.effective_tier)
                self.assertEqual({}, plan_external.overrides)
                self.assertEqual(5.0, plan_external.hook_request_budget_seconds)
                self.assertEqual("FULL", plan_external.sqlite_synchronous)
            finally:
                service.close()

    def test_waiting_read_pool_thread_observes_hot_expanded_capacity(self) -> None:
        hw = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        plan_eco = resolve_performance_plan({"performance": {"profile": "eco"}}, hardware=hw)
        plan_turbo = resolve_performance_plan({"performance": {"profile": "turbo"}}, hardware=hw)
        store = MemoryStore(self.tmp_dir / "pool_wake.db", performance_plan=plan_eco)
        store.initialize()
        first_conn = None
        second_conn: list = []
        acquired = threading.Event()
        errors: list[BaseException] = []
        try:
            # eco has _read_pool_max=2 -> extra_cap=1; hold the single overflow slot
            first_conn = store._acquire_pooled_read_conn_sync()

            def _waiter() -> None:
                try:
                    conn = store._acquire_pooled_read_conn_sync()
                    second_conn.append(conn)
                    acquired.set()
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    acquired.set()

            thread = threading.Thread(target=_waiter, daemon=True)
            thread.start()
            # Give waiter time to enter _read_pool_cond.wait() under eco capacity
            self.assertFalse(acquired.wait(timeout=0.08))

            # Hot-expand pool capacity to turbo (8) while first_conn is STILL held
            store.apply_performance_plan(plan_turbo)
            self.assertTrue(acquired.wait(timeout=2.0), "等待线程应在热扩容后立刻感知新 extra_cap 并唤醒")
            self.assertEqual([], errors)
            self.assertEqual(1, len(second_conn))
            self.assertEqual(1, second_conn[0].execute("SELECT 1").fetchone()[0])
        finally:
            if second_conn:
                store._release_pooled_read_conn_sync(second_conn[0])
            if first_conn is not None:
                store._release_pooled_read_conn_sync(first_conn)
            store.close()


if __name__ == "__main__":
    unittest.main()
