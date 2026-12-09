from __future__ import annotations

import importlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET", headers={})
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

config_mod = importlib.import_module("astrbot_plugin_memory_companion.core.config")
external_api_mod = importlib.import_module("astrbot_plugin_memory_companion.core.external_api")
models_mod = importlib.import_module("astrbot_plugin_memory_companion.core.models")
operations_mod = importlib.import_module("astrbot_plugin_memory_companion.core.operations")
page_api_mod = importlib.import_module("astrbot_plugin_memory_companion.page_api")
service_mod = importlib.import_module("astrbot_plugin_memory_companion.core.service")

ConfigView = config_mod.ConfigView
SessionContext = models_mod.SessionContext
MemoryCompanionService = service_mod.MemoryCompanionService
PluginPageApi = page_api_mod.PluginPageApi


class _FakeClient:
    def __init__(self, *, closed: bool = False) -> None:
        self.closed = closed


class _FakeVllmRerankProvider:
    def __init__(self, pid: str, model: str, *, client: object = "LIVE") -> None:
        self.id = pid
        self.model = model
        self.provider_config = {"id": pid, "type": "vllm_rerank", "rerank_model": model}
        self.client = _FakeClient() if client == "LIVE" else client

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id=self.id, type="vllm_rerank", model=self.model)

    async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
        if self.client is None or getattr(self.client, "closed", False):
            raise RuntimeError("Rerank provider session is terminated")
        return [{"index": 0, "score": 0.99}]


class _FakeLazyNvidiaRerankProvider:
    """Simulates NvidiaRerankProvider: client=None at init, lazily built via _get_client()."""

    def __init__(self, pid: str, model: str) -> None:
        self.id = pid
        self.model = model
        self.provider_config = {"id": pid, "type": "nvidia_rerank", "rerank_model": model}
        self.client = None

    def _get_client(self) -> _FakeClient:
        if self.client is None:
            self.client = _FakeClient(closed=False)
        return self.client

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id=self.id, type="nvidia_rerank", model=self.model)

    async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
        _ = self._get_client()
        return [{"index": 0, "score": 0.95}]


class _FakeEmbeddingProvider:
    def __init__(self, pid: str, model: str, *, client: object = "LIVE") -> None:
        self.id = pid
        self.model = model
        self.provider_config = {"id": pid, "type": "openai_embedding", "embedding_model": model}
        self.client = _FakeClient() if client == "LIVE" else client

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id=self.id, type="openai_embedding", model=self.model)

    async def get_embedding(self, text: str) -> list[float]:
        if self.client is None or getattr(self.client, "closed", False):
            raise RuntimeError("Embedding provider session is terminated")
        return [0.1, 0.2]


def _make_service(raw_cfg: dict, context: object) -> MemoryCompanionService:
    svc = MemoryCompanionService.__new__(MemoryCompanionService)
    svc.config = ConfigView(raw_cfg)
    svc.context = context
    svc._embedding_provider_warned = set()
    svc._rerank_provider_hinted = set()
    return svc


def _ctx() -> SessionContext:
    return SessionContext(
        session_id="default:FriendMessage:u1",
        scope="private",
        platform="aiocqhttp",
        user_id="u1",
        bot_id="b1",
    )


@pytest.mark.asyncio
async def test_auto_and_rerank_empty_id_discover_live_provider_without_context_rerank_getter() -> None:
    """AstrBot 4.29/4.30 lacks Context.get_all_rerank_providers(); inst_map discovery must succeed."""
    live = _FakeVllmRerankProvider("vllm_rerank", "BAAI/bge-reranker-v2-m3")
    manager = SimpleNamespace(
        inst_map={"vllm_rerank": live},
        rerank_provider_insts=[live],
        providers_config=[{"id": "vllm_rerank", "type": "vllm_rerank", "enable": True}],
    )
    context = SimpleNamespace(
        provider_manager=manager,
        get_all_providers=lambda: [],
        get_provider_by_id=lambda pid: manager.inst_map.get(pid),
    )

    for mode in ("auto", "rerank"):
        svc = _make_service({"retrieval": {"mode": mode, "rerank_provider_id": ""}}, context)
        provider, pid = await svc._resolve_rerank_provider(_ctx(), mode=mode)
        assert provider is live
        assert pid == "vllm_rerank"

    # basic mode never resolves rerank
    svc_basic = _make_service({"retrieval": {"mode": "basic", "rerank_provider_id": ""}}, context)
    provider_b, pid_b = await svc_basic._resolve_rerank_provider(_ctx(), mode="basic")
    assert provider_b is None
    assert pid_b == ""


@pytest.mark.asyncio
async def test_reload_zombie_in_rerank_and_embedding_lists_is_skipped_in_favor_of_inst_map() -> None:
    """Simulates AstrBot 4.30 reload: terminated zombie stays at [0], live instance is in inst_map."""
    zombie_rr = _FakeVllmRerankProvider("vllm_rerank", "BAAI/bge-reranker-v2-m3", client=None)
    live_rr = _FakeVllmRerankProvider("vllm_rerank", "BAAI/bge-reranker-v2-m3", client="LIVE")
    zombie_emb = _FakeEmbeddingProvider("emb_1", "text-embedding-3-small", client=None)
    live_emb = _FakeEmbeddingProvider("emb_1", "text-embedding-3-small", client="LIVE")

    manager = SimpleNamespace(
        inst_map={"vllm_rerank": live_rr, "emb_1": live_emb},
        rerank_provider_insts=[zombie_rr, live_rr],
        embedding_provider_insts=[zombie_emb, live_emb],
        providers_config=[
            {"id": "vllm_rerank", "type": "vllm_rerank", "enable": True},
            {"id": "emb_1", "type": "openai_embedding", "enable": True},
        ],
    )
    context = SimpleNamespace(
        provider_manager=manager,
        get_all_providers=lambda: [],
        get_all_embedding_providers=lambda: manager.embedding_provider_insts,
        get_provider_by_id=lambda pid: manager.inst_map.get(pid),
    )
    svc = _make_service({"retrieval": {"mode": "auto", "rerank_provider_id": ""}}, context)

    for _ in range(20):
        provider, pid = await svc._resolve_rerank_provider(_ctx(), mode="auto")
        assert provider is live_rr
        assert pid == "vllm_rerank"
        out = await provider.rerank("hello", ["doc1"])
        assert out[0]["score"] == 0.99

    emb_provider, emb_id = await svc._resolve_embedding_provider(_ctx())
    assert emb_provider is live_emb
    assert emb_id == "emb_1"

    # Disabling provider removes it from inst_map; zombie in rerank_provider_insts must NOT be resurrected
    manager.inst_map.pop("vllm_rerank")
    manager.providers_config[0]["enable"] = False
    disabled_prov, _ = await svc._resolve_rerank_provider(_ctx(), mode="auto")
    assert disabled_prov is None

    # Panel dropdown must match runtime catalog and filter out zombies
    api = PluginPageApi.__new__(PluginPageApi)
    api.plugin = SimpleNamespace(context=context, service=svc)
    opts = await api._rerank_provider_options()
    # Configured entry stays listed as 未启用, no duplicate live zombie added
    ids = [o["id"] for o in opts]
    assert ids == ["", "vllm_rerank"]
    assert "未启用" in opts[1]["label"]


@pytest.mark.asyncio
async def test_lazy_nvidia_rerank_provider_is_never_misclassified_as_dead() -> None:
    lazy = _FakeLazyNvidiaRerankProvider("nvidia_rr", "nv-rerank-qa-mistral-4b:1")
    manager = SimpleNamespace(
        inst_map={"nvidia_rr": lazy},
        rerank_provider_insts=[lazy],
        providers_config=[{"id": "nvidia_rr", "type": "nvidia_rerank", "enable": True}],
    )
    context = SimpleNamespace(provider_manager=manager, get_all_providers=lambda: [])
    svc = _make_service({"retrieval": {"mode": "auto", "rerank_provider_id": ""}}, context)

    assert MemoryCompanionService._is_provider_session_alive(lazy) is True
    provider, pid = await svc._resolve_rerank_provider(_ctx(), mode="auto")
    assert provider is lazy
    assert pid == "nvidia_rr"


@pytest.mark.asyncio
async def test_model_name_unique_fallback_and_ambiguous_fail_closed() -> None:
    p1 = _FakeVllmRerankProvider("siliconflow_rr", "BAAI/bge-reranker-v2-m3")
    manager = SimpleNamespace(
        inst_map={"siliconflow_rr": p1},
        rerank_provider_insts=[p1],
        providers_config=[{"id": "siliconflow_rr", "type": "vllm_rerank", "enable": True}],
    )
    context = SimpleNamespace(provider_manager=manager, get_all_providers=lambda: [])
    svc = _make_service(
        {"retrieval": {"mode": "auto", "rerank_provider_id": "BAAI/bge-reranker-v2-m3"}},
        context,
    )
    provider, pid = await svc._resolve_rerank_provider(_ctx(), mode="auto")
    assert provider is p1
    assert pid == "siliconflow_rr"

    # Two providers sharing the same model name -> fail-closed
    p2 = _FakeVllmRerankProvider("backup_rr", "BAAI/bge-reranker-v2-m3")
    manager.inst_map["backup_rr"] = p2
    manager.rerank_provider_insts.append(p2)
    provider_amb, pid_amb = await svc._resolve_rerank_provider(_ctx(), mode="auto")
    assert provider_amb is None
    assert pid_amb == "BAAI/bge-reranker-v2-m3"
    diag = await svc.diagnose_rerank_provider_status()
    assert diag["reason"] == "rerank_model_ambiguous"


@pytest.mark.asyncio
async def test_external_health_and_operations_diagnostics_reflect_rerank_state() -> None:
    zombie = _FakeVllmRerankProvider("vllm_rr", "bge-rerank", client=None)
    manager = SimpleNamespace(
        inst_map={},
        rerank_provider_insts=[zombie],
        providers_config=[{"id": "vllm_rr", "type": "vllm_rerank", "enable": True}],
    )
    context = SimpleNamespace(provider_manager=manager, get_all_providers=lambda: [])

    # External health must derive rerank_enabled from retrieval.mode
    svc_auto = _make_service({"retrieval": {"mode": "auto", "rerank_provider_id": "vllm_rr"}}, context)
    svc_auto.store = SimpleNamespace(_conn=object())
    snap_auto = external_api_mod._provider_health_snapshot(svc_auto)
    assert snap_auto["rerank_enabled"] is True
    assert snap_auto["rerank_mode"] == "auto"
    assert snap_auto["rerank_provider_configured"] is True

    svc_basic = _make_service({"retrieval": {"mode": "basic", "rerank_provider_id": ""}}, context)
    svc_basic.store = SimpleNamespace(_conn=object())
    snap_basic = external_api_mod._provider_health_snapshot(svc_basic)
    assert snap_basic["rerank_enabled"] is False
    assert snap_basic["rerank_mode"] == "basic"

    # Operations diagnostics distinguishes terminated zombie session
    diag = await svc_auto.diagnose_rerank_provider_status()
    assert diag["reason"] == "rerank_session_terminated"
    assert diag["zombie_count"] == 1

    # Disabled in AstrBot
    manager.providers_config[0]["enable"] = False
    diag_disabled = await svc_auto.diagnose_rerank_provider_status()
    assert diag_disabled["reason"] == "rerank_disabled_in_astrbot"
