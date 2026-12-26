"""Regression tests for Refs #293: RerankCircuitBreaker reload reset & structured 401/403 auth diagnostics."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy
from astrbot_plugin_memory_companion.core.operations import (
    build_operational_report,
    extract_auth_status_code,
    extract_provider_api_base_host,
    is_siliconflow_host,
    observe_provider_auth_status,
)
from astrbot_plugin_memory_companion.core.retrieval import RerankCircuitBreaker, RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore


class _StatusError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None, code: int | str | None = None, response: object | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code
        if response is not None:
            self.response = response


class _DummyRerankProvider:
    def __init__(self, *, api_base: str = "https://api.siliconflow.cn/v1", fail_with: BaseException | None = None) -> None:
        self.provider_config = {"id": "sf-rerank", "api_base": api_base}
        self.fail_with = fail_with
        self.calls = 0

    async def rerank(self, query: str, documents: list[str], top_n: int | None = None) -> list[dict[str, float | int]]:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return [{"index": idx, "relevance_score": 0.9 - idx * 0.05} for idx in range(len(documents))]


class _DummyEmbeddingProvider:
    def __init__(self, *, api_base: str = "https://api.openai.com/v1", fail_with: BaseException | None = None) -> None:
        self.provider_config = {"id": "emb-main", "api_base": api_base}
        self.fail_with = fail_with
        self.calls = 0

    async def get_embedding(self, text: str) -> list[float]:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return [0.6, 0.8]


class AuthBreakerUnitTests(unittest.TestCase):
    def test_breaker_resets_immediately_on_provider_instance_reload_and_keeps_legacy_compat(self) -> None:
        breaker = RerankCircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
        old_provider = _DummyRerankProvider()
        new_provider = _DummyRerankProvider()
        self.assertNotEqual(id(old_provider), id(new_provider))

        # Two consecutive 401 failures trip the breaker for old_provider.
        breaker.record_failure("sf-rerank", now=100.0, provider_obj_id=id(old_provider))
        self.assertFalse(breaker.is_open("sf-rerank", now=100.0, provider_obj_id=id(old_provider)))
        breaker.record_failure("sf-rerank", now=100.0, provider_obj_id=id(old_provider))

        # Same instance stays tripped inside cooldown window.
        self.assertTrue(breaker.is_open("sf-rerank", now=105.0, provider_obj_id=id(old_provider)))
        self.assertEqual((False, False), breaker.allow_request("sf-rerank", now=105.0, provider_obj_id=id(old_provider)))
        # Legacy caller omitting provider_obj_id still sees open circuit.
        self.assertEqual((False, False), breaker.allow_request("sf-rerank", now=105.0))

        # Reloaded provider instance resets breaker in 0ms without waiting 60s.
        self.assertFalse(breaker.is_open("sf-rerank", now=105.0, provider_obj_id=id(new_provider)))
        self.assertEqual((True, False), breaker.allow_request("sf-rerank", now=105.0, provider_obj_id=id(new_provider)))
        self.assertFalse(breaker.is_open("sf-rerank", now=105.0))

    def test_breaker_mid_threshold_reload_clears_old_strike_and_legacy_none_flow(self) -> None:
        breaker = RerankCircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
        old_p, new_p = _DummyRerankProvider(), _DummyRerankProvider()

        breaker.record_failure("sf-rerank", now=10.0, provider_obj_id=id(old_p))
        breaker.record_failure("sf-rerank", now=11.0, provider_obj_id=id(new_p))
        self.assertFalse(breaker.is_open("sf-rerank", now=11.0, provider_obj_id=id(new_p)))

        # Pure legacy calls without provider_obj_id keep exact historical behavior.
        breaker.record_failure("legacy-p", now=20.0)
        breaker.record_failure("legacy-p", now=20.0)
        self.assertTrue(breaker.is_open("legacy-p", now=30.0))
        self.assertEqual((False, False), breaker.allow_request("legacy-p", now=30.0))
        self.assertEqual((True, True), breaker.allow_request("legacy-p", now=85.0))
        breaker.record_success("legacy-p")
        self.assertFalse(breaker.is_open("legacy-p", now=85.0))

    def test_structured_auth_status_and_siliconflow_host_detection(self) -> None:
        self.assertEqual(401, extract_auth_status_code(_StatusError("unauth", status_code=401)))
        self.assertEqual(403, extract_auth_status_code(_StatusError("forbid", response=SimpleNamespace(status_code=403))))
        self.assertEqual(401, extract_auth_status_code(_StatusError("code_int", code=401)))
        self.assertEqual(403, extract_auth_status_code(_StatusError("code_str", code="403")))

        wrapped = RuntimeError("outer")
        wrapped.__cause__ = _StatusError("inner", status_code=401)
        self.assertEqual(401, extract_auth_status_code(wrapped))

        # Strictly structured: non-auth codes and plain prose strings must return None.
        self.assertIsNone(extract_auth_status_code(_StatusError("billing", status_code=402)))
        self.assertIsNone(extract_auth_status_code(_StatusError("rate", status_code=429)))
        self.assertIsNone(extract_auth_status_code(RuntimeError("HTTP 401 Unauthorized in message text only")))

        sf_prov = SimpleNamespace(provider_config={"api_base": "https://api.siliconflow.cn/v1"})
        self.assertEqual("api.siliconflow.cn", extract_provider_api_base_host(sf_prov))
        self.assertTrue(is_siliconflow_host("api.siliconflow.cn"))
        self.assertTrue(is_siliconflow_host("siliconflow.cn"))
        self.assertFalse(is_siliconflow_host("api.openai.com"))
        self.assertFalse(is_siliconflow_host("siliconflow.cn.evil.com"))
        self.assertFalse(is_siliconflow_host("fakesiliconflow.cn"))
        spoofed = SimpleNamespace(provider_config={"api_base": "https://evil.example/api.siliconflow.cn"})
        self.assertFalse(is_siliconflow_host(extract_provider_api_base_host(spoofed)))


class AuthDiagnosticsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        raw_cfg = {"retrieval": {"mode": "rerank", "rerank_provider_id": "sf-rerank", "embedding_enabled": True, "embedding_provider_id": "emb-main"}}
        self.service = MemoryCompanionService(context=None, config=raw_cfg, plugin_root=self.root, data_dir=self.root)
        self.store = self.service.store

    async def asyncTearDown(self) -> None:
        self.service.close()
        self._temp.cleanup()

    async def test_rerank_401_trips_warns_siliconflow_and_reloaded_provider_recovers_in_0ms(self) -> None:
        ctx = SessionContext(scope="private", session_id="qq:FriendMessage:u1", platform="qq", user_id="u1", bot_id="b1")
        for idx in range(2):
            await self.store.insert_memory(
                MemoryRecord(
                    id=f"mem_r_{idx}",
                    memory_type="user_preference",
                    subject=EntityRef(kind="user", id="u1", name="小明"),
                    object=EntityRef(kind="bot", id="b1", name="助手"),
                    scope="private",
                    session_id=ctx.session_id,
                    platform="qq",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    content=f"用户喜欢乌龙茶和抹茶甜品 {idx}",
                )
            )

        breaker = RerankCircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
        old_rerank = _DummyRerankProvider(
            api_base="https://api.siliconflow.cn/v1",
            fail_with=_StatusError("invalid token", status_code=401),
        )
        observer = lambda role, **kw: observe_provider_auth_status(self.service, role, **kw)

        for _ in range(2):
            engine = RetrievalEngine(
                self.store, VisibilityPolicy(), retrieval_mode="rerank",
                rerank_provider=old_rerank, rerank_provider_id="sf-rerank",
                rerank_circuit_breaker=breaker, auth_status_observer=observer,
            )
            await engine.search("乌龙茶", ctx, top_k=2)

        self.assertEqual(2, old_rerank.calls)
        self.assertTrue(breaker.is_open("sf-rerank", provider_obj_id=id(old_rerank)))

        # Operational report surfaces structured 401 warning + SiliconFlow 2027-01-01 rotation reminder.
        report = await build_operational_report(self.service)
        self.assertEqual(401, report["auth_errors"]["rerank"]["status_code"])
        self.assertEqual("api.siliconflow.cn", report["auth_errors"]["rerank"]["api_base_host"])
        self.assertTrue(any("HTTP 401" in w and "2027-01-01" in w and "硅基流动" in w for w in report["warnings"]))

        # Same instance stays blocked by circuit breaker.
        engine_blocked = RetrievalEngine(
            self.store, VisibilityPolicy(), retrieval_mode="rerank",
            rerank_provider=old_rerank, rerank_provider_id="sf-rerank",
            rerank_circuit_breaker=breaker, auth_status_observer=observer,
        )
        await engine_blocked.search("乌龙茶", ctx, top_k=2)
        self.assertEqual(2, old_rerank.calls)
        self.assertEqual("rerank_circuit_open", engine_blocked.last_path_info.get("reason"))

        # Reloaded provider instance resets breaker in 0ms, succeeds, and clears auth warning.
        new_rerank = _DummyRerankProvider(api_base="https://api.siliconflow.cn/v1", fail_with=None)
        engine_reloaded = RetrievalEngine(
            self.store, VisibilityPolicy(), retrieval_mode="rerank",
            rerank_provider=new_rerank, rerank_provider_id="sf-rerank",
            rerank_circuit_breaker=breaker, auth_status_observer=observer,
        )
        await engine_reloaded.search("乌龙茶", ctx, top_k=2)
        self.assertEqual(1, new_rerank.calls)
        self.assertTrue(engine_reloaded.last_path_info.get("rerank_applied"))

        cleared_report = await build_operational_report(self.service)
        self.assertNotIn("rerank", cleared_report["auth_errors"])
        self.assertFalse(any("Rerank（重排）" in w and "鉴权失败" in w for w in cleared_report["warnings"]))

    async def test_embedding_and_summary_auth_warnings_generic_vs_siliconflow_and_reload_autoclear(self) -> None:
        # 1) Embedding 403 on non-SiliconFlow host -> generic clean warning, NO SiliconFlow text.
        old_emb = _DummyEmbeddingProvider(
            api_base="https://api.openai.com/v1",
            fail_with=_StatusError("forbidden", response=SimpleNamespace(status_code=403)),
        )
        with self.assertRaises(_StatusError):
            await self.service._embed_text_with_provider(old_emb, "hello world", provider_id="emb-main")

        # 2) Summary 401 on SiliconFlow host -> appends 2027-01-01 rotation reminder.
        old_summary = SimpleNamespace(provider_config={"id": "sf-sum", "api_base": "https://api.siliconflow.cn/v1"})
        observe_provider_auth_status(
            self.service, "summary", provider_id="sf-sum", provider=old_summary,
            error=_StatusError("unauthorized", status_code=401),
        )

        report = await build_operational_report(self.service)
        emb_warnings = [w for w in report["warnings"] if "Embedding（向量）" in w and "鉴权失败" in w]
        sum_warnings = [w for w in report["warnings"] if "总结模型（Summary）" in w and "鉴权失败" in w]
        self.assertEqual(1, len(emb_warnings))
        self.assertIn("HTTP 403", emb_warnings[0])
        self.assertNotIn("硅基流动", emb_warnings[0])
        self.assertNotIn("2027-01-01", emb_warnings[0])

        self.assertEqual(1, len(sum_warnings))
        self.assertIn("HTTP 401", sum_warnings[0])
        self.assertIn("2027-01-01", sum_warnings[0])

        # 3) Successful embedding call clears embedding warning immediately.
        ok_emb = _DummyEmbeddingProvider(api_base="https://api.openai.com/v1", fail_with=None)
        vec = await self.service._embed_text_with_provider(ok_emb, "hello world", provider_id="emb-main")
        self.assertTrue(bool(vec))
        report_after_emb = await build_operational_report(self.service)
        self.assertNotIn("embedding", report_after_emb["auth_errors"])
        self.assertIn("summary", report_after_emb["auth_errors"])

        # 4) Reloading summary provider in AstrBot provider_manager auto-clears warning on report read.
        new_summary = SimpleNamespace(provider_config={"id": "sf-sum", "api_base": "https://api.siliconflow.cn/v1"})
        self.service.context = SimpleNamespace(provider_manager=SimpleNamespace(inst_map={"sf-sum": new_summary}))
        report_after_reload = await build_operational_report(self.service)
        self.assertEqual({}, report_after_reload["auth_errors"])
        self.assertFalse(any("鉴权失败" in w for w in report_after_reload["warnings"]))


if __name__ == "__main__":
    unittest.main()
