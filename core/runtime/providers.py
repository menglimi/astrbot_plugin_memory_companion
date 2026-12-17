"""Retrieval engine construction, host provider catalog/rerank/embedding resolution, source semantic indexing, embedding backfill, and LLM provider fallback attempts."""
from __future__ import annotations
import asyncio
import hashlib
import inspect
import json
import math
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from ..astrbot_compat import logger
from ..identity import maybe_await
from ..latency import (
    MAX_MODEL_CALL_TIMEOUT_MS,
    await_with_timeout,
    bounded_model_call_timeout_ms,
)
from ..models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    clean_text,
    memory_embedding_text,
    memory_embedding_text_hash,
    stable_fingerprint,
    utc_now,
)
from ..source_evidence import message_source_version
from ..source_query import source_visible
from ..source_semantic import (
    acknowledge_dirty as acknowledge_semantic_dirty,
    build_semantic_window,
    capture_semantic_fence,
    enqueue_semantic_source,
    expand_semantic_order_changes,
    find_active_generation,
    generation_status as source_semantic_generation_status,
    list_generations as list_source_semantic_generations,
    list_semantic_dirty,
    mark_generation_ready as mark_source_semantic_generation_ready,
    pack_semantic_vector,
    pause_generation as pause_source_semantic_generation,
    prune_semantic_documents,
    read_semantic_neighbors,
    read_semantic_source,
    register_generation as register_source_semantic_generation,
    resume_generation as resume_source_semantic_generation,
    retire_generation as retire_source_semantic_generation,
    scan_generation_sources,
    semantic_document_id,
    semantic_document_is_ready,
    split_source_fragments,
    store_semantic_document,
    validate_semantic_snapshot,
)


class ServiceProvidersMixin:
    """Retrieval engine construction, host provider catalog/rerank/embedding resolution, source semantic indexing, embedding backfill, and LLM provider fallback attempts."""

    def _retrieval_validation_engine(self, *, admin_read_all: bool = False) -> RetrievalEngine:
        from ..retrieval import RetrievalEngine
        return RetrievalEngine(
            self.store,
            self.visibility_policy(admin_read_all=admin_read_all),
            retrieval_mode="basic",
            embedding_enabled=False,
            knowledge_graph_enabled=False,
            private_topology_enabled=self._scope_feature_enabled("private", "topology"),
            group_topology_enabled=self._scope_feature_enabled("group", "topology"),
        )

    async def _retrieval_engine(self, ctx: SessionContext, *, admin_read_all: bool = False) -> RetrievalEngine:
        from ..retrieval import RetrievalEngine
        from ..vector_search import bounded_cache_bytes
        mode = clean_text(self.config.get("retrieval.mode", "auto"), 40).lower()
        if mode not in {"auto", "basic", "rerank"}:
            mode = "auto"
        # retrieval_advanced.vector_snapshot_cache_mb 由 performance_plan 统一融合档位默认、
        # 用户微调与 Anti-OOM 限幅，确保 schema 默认 512MB 或手填过大值在低内存机上严格受限。
        perf_plan = self.performance_plan()
        self.store.vector_snapshot_cache_bytes = bounded_cache_bytes(
            perf_plan.vector_snapshot_cache_mb
        )
        self._sync_store_vector_precision()
        provider = None
        provider_id = ""
        if mode != "basic":
            provider, provider_id = await self._resolve_rerank_provider(ctx, mode=mode)
        embedding_enabled = self.config.bool("retrieval.embedding_enabled", False)
        embedding_provider = None
        embedding_provider_id = clean_text(self.config.get("retrieval.embedding_provider_id", ""), 160)
        if embedding_enabled:
            embedding_provider, embedding_provider_id = await self._resolve_embedding_provider(ctx)
            if embedding_provider is not None and embedding_provider_id:
                self._schedule_embedding_backfill(embedding_provider, embedding_provider_id)
        return RetrievalEngine(
            self.store,
            self.visibility_policy(admin_read_all=admin_read_all),
            retrieval_mode=mode,
            rerank_provider=provider,
            rerank_provider_id=provider_id,
            rerank_candidate_multiplier=self.config.int("retrieval.rerank_candidate_multiplier", 5),
            rerank_candidate_limit=self.config.int("retrieval.rerank_candidate_limit", 32),
            rerank_timeout_ms=bounded_model_call_timeout_ms(
                self.config.int("retrieval.rerank_timeout_ms", MAX_MODEL_CALL_TIMEOUT_MS)
            ),
            rerank_circuit_breaker=self._configured_rerank_circuit_breaker(),
            embedding_circuit_breaker=self._configured_embedding_circuit_breaker(),
            latency_budget_ms=perf_plan.recall_latency_budget_ms,
            query_vector_cache_ttl_seconds=self.config.float(
                "retrieval_advanced.query_vector_cache_ttl_seconds", 30.0
            ),
            query_vector_cache=self._query_vector_cache,
            embedding_provider=embedding_provider,
            embedding_provider_id=embedding_provider_id,
            embedding_enabled=embedding_enabled,
            embedding_candidate_limit=self.config.int("retrieval.embedding_candidate_limit", 1200),
            embedding_top_k=self.config.int("retrieval.embedding_top_k", 32),
            embedding_score_threshold=self.config.float("retrieval.embedding_score_threshold", 0.34),
            embedding_weight=self.config.float("retrieval.embedding_weight", 0.55),
            embedding_timeout_ms=self._embedding_timeout_ms(),
            embedding_max_text_chars=self.config.int("retrieval.embedding_max_text_chars", 1200),
            current_window_candidate_limit=self.config.int("retrieval.current_window_candidate_limit", 600),
            keyword_fallback_min_fts_candidates=self.config.int(
                "retrieval.keyword_fallback_min_fts_candidates", 80
            ),
            knowledge_graph_enabled=self.config.bool("knowledge_graph.retrieval_expansion_enabled", True),
            knowledge_graph_expansion_limit=self.config.int("knowledge_graph.expansion_limit", 12),
            private_topology_enabled=self._scope_feature_enabled("private", "topology"),
            group_topology_enabled=self._scope_feature_enabled("group", "topology"),
            usage_recorder=self._record_token_usage,
            relax_keyword_min_hits=self.config.bool("retrieval_advanced.relax_keyword_min_hits", False),
            proactive_message_score_penalty=self.config.float(
                "retrieval_advanced.proactive_message_score_penalty", 1.0
            ),
            dedupe_content_ratio=self.config.float("retrieval_advanced.dedupe_content_ratio", 0.0),
            non_conversation_budget=self.config.int(
                "retrieval_advanced.non_conversation_budget", 2
            ),
            # R5/R6/R7：人工锚定默认关闭、scope 加分整体缩放、MMR 去冗余权重。
            # 三项都带安全默认值；老配置不写这些键时直接落到更克制的新默认。
            anchor_floor_enabled=self.config.bool(
                "retrieval_advanced.anchor_floor_enabled", False
            ),
            scope_bonus_scale=self.config.float(
                "retrieval_advanced.scope_bonus_scale", 0.2
            ),
            mmr_redundancy_weight=self.config.float(
                "retrieval_advanced.mmr_redundancy_weight", 0.35
            ),
            # 来源主次：priority 只能是 equal 或已注册来源名（引擎里再校验一次，
            # 非法值回落 equal），weights 是显式覆盖表，优先于 priority+weight。
            source_surface_priority=str(
                self.config.get("retrieval_advanced.source_surface_priority", "equal")
            ),
            source_surface_weight=self.config.float(
                "retrieval_advanced.source_surface_weight", 1.0
            ),
            source_surface_weights=self._source_surface_weights(),
            source_surface_names=self._source_surface_names(),
            multi_turn_window_enabled=self.config.bool(
                "retrieval.multi_turn_window_enabled", True
            ),
            csls_hubness_enabled=self.config.bool(
                "retrieval.csls_hubness_enabled", True
            ),
        )

    @staticmethod
    def _is_provider_session_alive(provider: Any) -> bool:
        """Return False for terminated/closed zombie providers left in AstrBot lists after reload."""
        if provider is None:
            return False
        if getattr(provider, "_terminated", False) is True or getattr(provider, "_closed", False) is True:
            return False
        sentinel = object()
        client = getattr(provider, "client", sentinel)
        if client is not sentinel:
            if getattr(client, "closed", None) is True:
                return False
            if client is None:
                # Lazy-init providers (e.g. NvidiaRerankProvider) keep client=None before first call
                # and expose _get_client() to construct the session on demand.
                if not callable(getattr(provider, "_get_client", None)):
                    return False
        for attr in ("session", "_session"):
            sess = getattr(provider, attr, sentinel)
            if sess is not sentinel and getattr(sess, "closed", None) is True:
                return False
        return True

    @staticmethod
    def _provider_model_names(provider: Any) -> tuple[str, ...]:
        """Collect candidate model names exposed by a provider instance or its config."""
        names: list[str] = []
        seen: set[str] = set()

        def _add(raw: Any) -> None:
            val = clean_text(raw, 200)
            if not val:
                return
            key = val.casefold()
            if key not in seen:
                seen.add(key)
                names.append(val)

        try:
            meta = provider.meta() if callable(getattr(provider, "meta", None)) else None
        except Exception:
            meta = None
        if isinstance(meta, dict):
            _add(meta.get("model"))
        elif meta is not None:
            _add(getattr(meta, "model", ""))

        for attr in ("model", "model_name", "rerank_model", "embedding_model"):
            _add(getattr(provider, attr, ""))

        cfg = getattr(provider, "provider_config", None)
        if isinstance(cfg, dict):
            for key in ("rerank_model", "embedding_model", "model", "model_name"):
                _add(cfg.get(key))
        elif cfg is not None:
            for attr in ("rerank_model", "embedding_model", "model", "model_name"):
                _add(getattr(cfg, attr, ""))
        return tuple(names)

    def _configured_provider_entries(self, *, kind: str) -> list[dict[str, Any]]:
        manager = getattr(self.context, "provider_manager", None) if self.context is not None else None
        if manager is None:
            return []
        raw_list = getattr(manager, "providers_config", None) or []
        merged_getter = getattr(manager, "get_merged_provider_config", None)
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        suffix = f"_{kind}"
        for entry in raw_list:
            cfg = entry
            if callable(merged_getter):
                try:
                    merged = merged_getter(entry)
                    if isinstance(merged, dict):
                        cfg = merged
                except Exception:
                    pass
            if not isinstance(cfg, dict):
                continue
            pid = clean_text(cfg.get("id"), 160)
            if not pid or pid in seen:
                continue
            ptype = clean_text(cfg.get("type"), 80).lower()
            ptask = clean_text(cfg.get("provider_type"), 80).lower()
            if ptask != kind and not ptype.endswith(suffix):
                continue
            seen.add(pid)
            rows.append(dict(cfg))
        return rows

    def _is_provider_disabled_in_config(self, provider_id: str, *, kind: str) -> bool:
        if not provider_id:
            return False
        target = provider_id.casefold()
        for cfg in self._configured_provider_entries(kind=kind):
            if clean_text(cfg.get("id"), 160).casefold() == target:
                return cfg.get("enable", True) is False
        return False

    async def _live_providers_catalog(
        self,
        *,
        kind: str,
        collect_zombies: list[str] | None = None,
    ) -> list[tuple[str, Any]]:
        """Discover live rerank/embedding providers with authoritative inst_map priority.

        AstrBot's ProviderManager.terminate_provider() removes reloaded/disabled providers
        from ``inst_map`` and closes their HTTP client, but may leave zombie references in
        ``rerank_provider_insts`` / ``embedding_provider_insts``. Scanning ``inst_map`` first
        and discarding instances absent from ``inst_map`` (or with closed/None eager clients)
        keeps resolution resilient across AstrBot 4.27–4.30+.
        """
        if self.context is None:
            return []
        predicate = (
            (lambda p: callable(getattr(p, "rerank", None)))
            if kind == "rerank"
            else self._is_embedding_provider
        )
        manager = getattr(self.context, "provider_manager", None)
        inst_map = getattr(manager, "inst_map", None) if manager is not None else None
        has_inst_map_dict = isinstance(inst_map, dict)
        has_non_empty_inst_map = has_inst_map_dict and len(inst_map) > 0
        live_inst_ids = {id(v) for v in inst_map.values()} if has_inst_map_dict else set()
        configured_entries = self._configured_provider_entries(kind=kind)
        disabled_ids = {
            clean_text(cfg.get("id"), 160).casefold()
            for cfg in configured_entries
            if cfg.get("enable", True) is False and clean_text(cfg.get("id"), 160)
        }

        catalog: list[tuple[str, Any]] = []
        seen_obj_ids: set[int] = set()

        def _try_add(provider: Any, *, explicit_id: str = "", from_inst_map: bool = False) -> None:
            if provider is None or not predicate(provider):
                return
            obj_id = id(provider)
            if obj_id in seen_obj_ids:
                return
            pid = clean_text(explicit_id, 160) or self._provider_runtime_id(provider, fallback_type=False)
            if not from_inst_map and has_non_empty_inst_map and obj_id not in live_inst_ids:
                if collect_zombies is not None:
                    collect_zombies.append(pid or "<stale>")
                return
            if pid and pid.casefold() in disabled_ids and not from_inst_map:
                if collect_zombies is not None:
                    collect_zombies.append(pid)
                return
            if not self._is_provider_session_alive(provider):
                if collect_zombies is not None:
                    collect_zombies.append(pid or "<terminated>")
                return
            seen_obj_ids.add(obj_id)
            catalog.append((pid or "<auto>", provider))

        # 1) Authoritative live registry: manager.inst_map
        if has_inst_map_dict:
            for map_id, provider in inst_map.items():
                _try_add(provider, explicit_id=str(map_id or ""), from_inst_map=True)

        # 2) Context getters (supports AstrBot versions exposing get_all_rerank_providers and test mocks)
        getters = (
            ("get_all_rerank_providers", "get_all_providers")
            if kind == "rerank"
            else ("get_all_embedding_providers", "get_all_providers")
        )
        for getter_name in getters:
            getter = getattr(self.context, getter_name, None)
            if not callable(getter):
                continue
            try:
                providers = await maybe_await(getter())
            except Exception as error:
                logger.warning(
                    "[MemoryCompanion] 扫描记忆 %s Provider 失败: getter=%s error=%s",
                    kind,
                    getter_name,
                    error,
                )
                continue
            for provider in providers or []:
                _try_add(provider)

        # 3) ProviderManager typed lists (filtered against inst_map & session liveness)
        list_attr = "rerank_provider_insts" if kind == "rerank" else "embedding_provider_insts"
        if manager is not None:
            for provider in getattr(manager, list_attr, None) or []:
                _try_add(provider)

        return catalog

    async def _resolve_rerank_provider(self, ctx: SessionContext, *, mode: str) -> tuple[Any, str]:
        normalized_mode = clean_text(mode, 32).lower() or "auto"
        if normalized_mode == "basic":
            return None, ""
        provider_id = clean_text(self.config.get("retrieval.rerank_provider_id", ""), 160)
        if provider_id:
            provider = await self._rerank_provider_by_id(provider_id)
            if provider is not None:
                return provider, provider_id

            # Safe unique model-name fallback when users paste the model name instead of Provider ID
            catalog = await self._live_providers_catalog(kind="rerank")
            target_cf = provider_id.casefold()
            model_matches = [
                (pid, prov)
                for pid, prov in catalog
                if any(name.casefold() == target_cf for name in self._provider_model_names(prov))
            ]
            if len(model_matches) == 1:
                matched_id, matched_provider = model_matches[0]
                warn_set = self.__dict__.setdefault("_rerank_provider_hinted", set())
                hint_key = f"model_fallback:{provider_id}->{matched_id}"
                if hint_key not in warn_set:
                    warn_set.add(hint_key)
                    logger.info(
                        "[MemoryCompanion] rerank_provider_id=%s 按模型名唯一匹配到存活 Provider id=%s，建议将配置改为正式 Provider ID",
                        provider_id,
                        matched_id,
                    )
                return matched_provider, matched_id

            if len(model_matches) >= 2:
                logger.warning(
                    "[MemoryCompanion] rerank_provider_id=%s 匹配到多个重排 Provider (%s)，拒绝猜测并降级本地检索: session=%s",
                    provider_id,
                    ", ".join(pid for pid, _ in model_matches),
                    ctx.session_id,
                )
                return None, provider_id

            logger.warning(
                "[MemoryCompanion] 记忆重排 Provider 不可用，自动降级本地检索: provider_id=%s session=%s",
                provider_id,
                ctx.session_id,
            )
            return None, provider_id

        if normalized_mode not in {"auto", "rerank"}:
            return None, ""
        provider, detected_id = await self._first_rerank_provider()
        return provider, detected_id

    def _provider_manager_inst_map(self) -> Mapping[str, Any] | None:
        if self.context is None:
            return None
        manager = getattr(self.context, "provider_manager", None)
        if manager is None:
            return None
        inst_map = getattr(manager, "inst_map", None)
        return inst_map if isinstance(inst_map, Mapping) else None

    async def _live_host_provider_entries(
        self,
        list_getters: tuple[str, ...],
        *,
        manager_list_attrs: tuple[str, ...] = (),
        supplemental_list_getters: tuple[str, ...] = (),
        include_inst_map: bool = True,
    ) -> tuple[bool, list[Any]]:
        """Query live provider lists from AstrBot context without invoking get_provider_by_id.

        Returns ``(catalog_available, providers)``. ``catalog_available`` is ``True``
        only when an authoritative source for the requested provider category exists
        (a dedicated ``context.get_all_*`` getter, ``context.provider_manager.<attr>``,
        or ``context.provider_manager.inst_map``). Supplemental getters such as
        chat-only ``get_all_providers()`` for rerank/embedding lookups are searched
        when present, but never mark the catalog authoritative so they cannot block
        ``get_*_by_id`` fallback on hosts without a rerank/embedding list getter.
        """
        if self.context is None:
            return False, []
        catalog_available = False
        collected: list[Any] = []
        seen: set[int] = set()

        def _append_provider(provider: Any) -> None:
            if provider is None:
                return
            marker = id(provider)
            if marker in seen:
                return
            seen.add(marker)
            collected.append(provider)

        for getter_name in list_getters:
            getter = getattr(self.context, getter_name, None)
            if not callable(getter):
                continue
            try:
                providers = await maybe_await(getter())
            except Exception as error:
                logger.debug(
                    "[MemoryCompanion] 扫描实时 Provider 列表失败: getter=%s error=%s",
                    getter_name,
                    error,
                )
                continue
            if providers is None:
                continue
            catalog_available = True
            for provider in providers:
                _append_provider(provider)

        manager = getattr(self.context, "provider_manager", None)
        if manager is not None:
            for attr_name in manager_list_attrs:
                attr_val = getattr(manager, attr_name, None)
                if isinstance(attr_val, (list, tuple, set, frozenset)):
                    catalog_available = True
                    for provider in attr_val:
                        _append_provider(provider)
            if include_inst_map:
                inst_map = self._provider_manager_inst_map()
                if inst_map is not None:
                    catalog_available = True
                    for provider in inst_map.values():
                        _append_provider(provider)

        for getter_name in supplemental_list_getters:
            getter = getattr(self.context, getter_name, None)
            if not callable(getter):
                continue
            try:
                providers = await maybe_await(getter())
            except Exception as error:
                logger.debug(
                    "[MemoryCompanion] 扫描补充 Provider 列表失败: getter=%s error=%s",
                    getter_name,
                    error,
                )
                continue
            if providers is None:
                continue
            for provider in providers:
                _append_provider(provider)

        return catalog_available, collected

    def _provider_matches_id(self, provider: Any, provider_id: str) -> bool:
        target = clean_text(provider_id, 160)
        if not target or provider is None:
            return False
        candidates: list[str] = []
        runtime_id = self._provider_runtime_id(provider, fallback_type=False)
        if runtime_id:
            candidates.append(runtime_id)
        try:
            meta = provider.meta() if callable(getattr(provider, "meta", None)) else None
        except Exception:
            meta = None
        if meta is not None:
            meta_id = clean_text(
                meta.get("id") if isinstance(meta, dict) else getattr(meta, "id", ""),
                160,
            )
            if meta_id:
                candidates.append(meta_id)
        provider_config = getattr(provider, "provider_config", None)
        if isinstance(provider_config, dict):
            cfg_id = clean_text(provider_config.get("id"), 160)
            if cfg_id:
                candidates.append(cfg_id)
        elif provider_config is not None:
            cfg_id = clean_text(getattr(provider_config, "id", ""), 160)
            if cfg_id:
                candidates.append(cfg_id)
        for attr in ("id", "provider_id", "name"):
            val = clean_text(getattr(provider, attr, ""), 160)
            if val:
                candidates.append(val)
        return target in candidates

    async def _safe_get_provider_by_id(
        self,
        provider_id: str,
        *,
        list_getters: tuple[str, ...],
        id_getters: tuple[str, ...],
        manager_list_attrs: tuple[str, ...] = (),
        supplemental_list_getters: tuple[str, ...] = (),
        predicate: Callable[[Any], bool] | None = None,
        log_label: str = "Provider",
    ) -> Any:
        target = clean_text(provider_id, 160)
        if not target or self.context is None:
            return None
        inst_map = self._provider_manager_inst_map()
        if inst_map is not None and target in inst_map:
            candidate = inst_map.get(target)
            if candidate is not None and (predicate is None or predicate(candidate)):
                return candidate
        catalog_available, live_providers = await self._live_host_provider_entries(
            list_getters,
            manager_list_attrs=manager_list_attrs,
            supplemental_list_getters=supplemental_list_getters,
            include_inst_map=True,
        )
        for provider in live_providers:
            if self._provider_matches_id(provider, target):
                if predicate is None or predicate(provider):
                    return provider
        if catalog_available:
            # Provider is absent from the authoritative live host catalog
            # (deleted or not yet loaded): skip context.get_provider_by_id()
            # to avoid AstrBot Core warning log spam.
            return None
        for getter_name in id_getters:
            getter = getattr(self.context, getter_name, None)
            if not callable(getter):
                continue
            try:
                provider = await maybe_await(getter(target))
            except Exception as error:
                logger.warning(
                    "[MemoryCompanion] 获取%s失败: getter=%s provider_id=%s error=%s",
                    log_label,
                    getter_name,
                    target,
                    error,
                )
                continue
            if provider is not None and (predicate is None or predicate(provider)):
                return provider
        return None

    def _detected_provider_id(self, provider: Any, inst_map: Mapping[str, Any] | None = None) -> str:
        direct_id = self._provider_runtime_id(provider, fallback_type=False)
        if direct_id:
            return direct_id
        if inst_map is not None:
            for pid, inst in inst_map.items():
                if inst is provider:
                    cleaned = clean_text(pid, 160)
                    if cleaned:
                        return cleaned
        return self._provider_runtime_id(provider) or "<auto>"

    @staticmethod
    def _is_rerank_provider(provider: Any) -> bool:
        return callable(getattr(provider, "rerank", None))

    def _has_authoritative_provider_catalog(
        self,
        list_getters: tuple[str, ...],
        manager_list_attrs: tuple[str, ...],
    ) -> bool:
        if self.context is None:
            return False
        if self._provider_manager_inst_map() is not None:
            return True
        for getter_name in list_getters:
            if callable(getattr(self.context, getter_name, None)):
                return True
        manager = getattr(self.context, "provider_manager", None)
        if manager is not None:
            for attr_name in manager_list_attrs:
                if isinstance(getattr(manager, attr_name, None), (list, tuple, set, frozenset)):
                    return True
        return False

    async def _rerank_provider_by_id(self, provider_id: str) -> Any:
        if self.context is None:
            return None
        target = clean_text(provider_id, 160)
        if not target:
            return None

        # 1) Authoritative inst_map direct lookup first (session-alive verified)
        inst_map = self._provider_manager_inst_map()
        if inst_map is not None:
            direct = inst_map.get(target)
            if (
                direct is not None
                and self._is_rerank_provider(direct)
                and self._is_provider_session_alive(direct)
            ):
                return direct

        # 2) Live catalog lookup (strictly excludes terminated/disabled reload zombies)
        target_cf = target.casefold()
        for pid, provider in await self._live_providers_catalog(kind="rerank"):
            if pid.casefold() == target_cf or self._provider_matches_id(provider, target):
                return provider

        # 3) Skip context.get_provider_by_id() when an authoritative catalog is present
        #    so missing/deleted IDs do not trigger AstrBot Core warning spam (#187).
        if self._has_authoritative_provider_catalog(
            ("get_all_rerank_providers",),
            ("rerank_provider_insts", "rerank_providers"),
        ):
            return None

        # 4) Legacy host fallback without live catalog getters
        for getter_name in ("get_rerank_provider_by_id", "get_provider_by_id"):
            getter = getattr(self.context, getter_name, None)
            if not callable(getter):
                continue
            try:
                provider = await maybe_await(getter(target))
            except Exception as error:
                logger.warning(
                    "[MemoryCompanion] 获取记忆重排 Provider 失败: getter=%s provider_id=%s error=%s",
                    getter_name,
                    target,
                    error,
                )
                continue
            if (
                provider is not None
                and self._is_rerank_provider(provider)
                and self._is_provider_session_alive(provider)
            ):
                return provider
        return None

    async def _first_rerank_provider(self) -> tuple[Any, str]:
        catalog = await self._live_providers_catalog(kind="rerank")
        if catalog:
            pid, provider = catalog[0]
            return provider, pid or "<auto>"
        return None, ""

    async def diagnose_rerank_provider_status(self) -> dict[str, Any]:
        """Classify Rerank Provider readiness for operations diagnostics and health endpoints."""
        mode = clean_text(self.config.get("retrieval.mode", "auto"), 32).lower() or "auto"
        configured_id = clean_text(self.config.get("retrieval.rerank_provider_id", ""), 160)
        effective_enabled = mode in {"auto", "rerank"}
        zombies: list[str] = []
        catalog = await self._live_providers_catalog(kind="rerank", collect_zombies=zombies)
        configured_rows = self._configured_provider_entries(kind="rerank")
        enabled_cfg_rows = [row for row in configured_rows if row.get("enable", True) is not False]

        if not effective_enabled:
            return {
                "mode": mode,
                "effective_enabled": False,
                "configured_provider_id": configured_id,
                "resolved_provider_id": "",
                "live_count": len(catalog),
                "zombie_count": len(zombies),
                "reason": "mode_basic",
            }

        if configured_id:
            direct = await self._rerank_provider_by_id(configured_id)
            if direct is not None:
                return {
                    "mode": mode,
                    "effective_enabled": True,
                    "configured_provider_id": configured_id,
                    "resolved_provider_id": self._provider_runtime_id(direct, fallback_type=False) or configured_id,
                    "live_count": len(catalog),
                    "zombie_count": len(zombies),
                    "reason": "ready",
                }
            target_cf = configured_id.casefold()
            model_matches = [
                (pid, prov)
                for pid, prov in catalog
                if any(name.casefold() == target_cf for name in self._provider_model_names(prov))
            ]
            if len(model_matches) == 1:
                return {
                    "mode": mode,
                    "effective_enabled": True,
                    "configured_provider_id": configured_id,
                    "resolved_provider_id": model_matches[0][0],
                    "live_count": len(catalog),
                    "zombie_count": len(zombies),
                    "reason": "ready_via_model_name",
                }
            if len(model_matches) >= 2:
                return {
                    "mode": mode,
                    "effective_enabled": True,
                    "configured_provider_id": configured_id,
                    "resolved_provider_id": "",
                    "live_count": len(catalog),
                    "zombie_count": len(zombies),
                    "reason": "rerank_model_ambiguous",
                }
            if self._is_provider_disabled_in_config(configured_id, kind="rerank"):
                reason = "rerank_disabled_in_astrbot"
            elif any(z.casefold() == target_cf for z in zombies):
                reason = "rerank_session_terminated"
            elif not catalog and not configured_rows:
                reason = "no_rerank_configured"
            else:
                reason = "rerank_id_not_found"
            return {
                "mode": mode,
                "effective_enabled": True,
                "configured_provider_id": configured_id,
                "resolved_provider_id": "",
                "live_count": len(catalog),
                "zombie_count": len(zombies),
                "reason": reason,
            }

        if catalog:
            return {
                "mode": mode,
                "effective_enabled": True,
                "configured_provider_id": "",
                "resolved_provider_id": catalog[0][0],
                "live_count": len(catalog),
                "zombie_count": len(zombies),
                "reason": "ready",
            }
        if zombies:
            reason = "rerank_session_terminated"
        elif configured_rows and not enabled_cfg_rows:
            reason = "rerank_disabled_in_astrbot"
        else:
            reason = "no_rerank_configured"
        return {
            "mode": mode,
            "effective_enabled": True,
            "configured_provider_id": "",
            "resolved_provider_id": "",
            "live_count": 0,
            "zombie_count": len(zombies),
            "reason": reason,
        }

    async def _resolve_embedding_provider(self, ctx: SessionContext) -> tuple[Any, str]:
        provider_id = clean_text(self.config.get("retrieval.embedding_provider_id", ""), 160)
        if provider_id:
            provider = await self._embedding_provider_by_id(provider_id)
            if provider is not None:
                return provider, provider_id
            warn_key = f"configured:{provider_id}"
            if warn_key not in self._embedding_provider_warned:
                self._embedding_provider_warned.add(warn_key)
                logger.warning(
                    "[MemoryCompanion] 记忆嵌入 Provider 不可用，向量召回暂时关闭: provider_id=%s session=%s",
                    provider_id,
                    ctx.session_id,
                )
            return None, provider_id

        provider, detected_id = await self._first_embedding_provider()
        if provider is None:
            warn_key = "auto:none"
            if warn_key not in self._embedding_provider_warned:
                self._embedding_provider_warned.add(warn_key)
                logger.warning("[MemoryCompanion] 未发现可用 Embedding Provider，向量召回暂时关闭")
        return provider, detected_id

    async def _embedding_provider_by_id(self, provider_id: str) -> Any:
        if self.context is None:
            return None
        target = clean_text(provider_id, 160)
        if not target:
            return None
        inst_map = self._provider_manager_inst_map()
        if inst_map is not None:
            direct = inst_map.get(target)
            if (
                direct is not None
                and self._is_embedding_provider(direct)
                and self._is_provider_session_alive(direct)
            ):
                return direct
        target_cf = target.casefold()
        for pid, provider in await self._live_providers_catalog(kind="embedding"):
            if pid.casefold() == target_cf or self._provider_matches_id(provider, target):
                return provider
        if self._has_authoritative_provider_catalog(
            ("get_all_embedding_providers",),
            ("embedding_provider_insts", "embedding_providers"),
        ):
            return None
        for getter_name in ("get_embedding_provider_by_id", "get_provider_by_id"):
            getter = getattr(self.context, getter_name, None)
            if not callable(getter):
                continue
            try:
                provider = await maybe_await(getter(target))
            except Exception as error:
                logger.warning(
                    "[MemoryCompanion] 获取记忆嵌入 Provider 失败: getter=%s provider_id=%s error=%s",
                    getter_name,
                    target,
                    error,
                )
                continue
            if (
                provider is not None
                and self._is_embedding_provider(provider)
                and self._is_provider_session_alive(provider)
            ):
                return provider
        return None

    async def _first_embedding_provider(self) -> tuple[Any, str]:
        catalog = await self._live_providers_catalog(kind="embedding")
        if catalog:
            pid, provider = catalog[0]
            return provider, pid or "<auto>"
        return None, ""

    @staticmethod
    def _is_embedding_provider(provider: Any) -> bool:
        return any(
            callable(getattr(provider, name, None))
            for name in ("get_embedding", "get_embeddings", "get_embeddings_batch")
        )

    def _provider_runtime_id(self, provider: Any, *, fallback_type: bool = True) -> str:
        try:
            meta = provider.meta() if callable(getattr(provider, "meta", None)) else None
        except Exception:
            meta = None
        if meta is not None:
            provider_id = clean_text(
                meta.get("id") if isinstance(meta, dict) else getattr(meta, "id", ""),
                160,
            )
            if provider_id:
                return provider_id
        provider_config = getattr(provider, "provider_config", None)
        if isinstance(provider_config, dict):
            provider_id = clean_text(provider_config.get("id"), 160)
            if provider_id:
                return provider_id
        elif provider_config is not None:
            provider_id = clean_text(getattr(provider_config, "id", ""), 160)
            if provider_id:
                return provider_id
        for attr in ("id", "provider_id", "name"):
            value = clean_text(getattr(provider, attr, ""), 160)
            if value:
                return value
        return clean_text(type(provider).__name__, 160) if fallback_type else ""

    def _schedule_memory_embedding(self, memory_id: str, record: MemoryRecord | None = None) -> None:
        if record is None or clean_text(record.memory_type, 80) != "core_memory":
            self.mark_core_distill_dirty(
                clean_text(getattr(record, "session_id", ""), 200) if record is not None else "",
                reason="memory_written",
            )
        if not self.config.bool("retrieval.embedding_enabled", False):
            return
        # Bot Personal archive rows are served by their dedicated bridge. The
        # display-reference text is not a normal memory document.
        if record is not None and clean_text(record.source_plugin, 120) == "bot_personal_bridge":
            return
        memory_id = clean_text(memory_id, 120)
        if not memory_id or memory_id in self._embedding_memory_inflight:
            return
        self._embedding_memory_inflight.add(memory_id)
        task = self._spawn_background(
            self._background_embed_memory(memory_id, record),
            label=f"embedding:{memory_id[:12]}",
        )
        if task is None:
            self._embedding_memory_inflight.discard(memory_id)

    def _schedule_embedding_backfill(self, provider: Any, provider_id: str) -> None:
        if not self.config.bool("retrieval.embedding_enabled", False):
            return
        if not self.config.bool("retrieval.embedding_backfill_enabled", True):
            return
        provider_id = clean_text(provider_id, 160)
        if not provider_id or provider is None:
            return
        key = provider_id
        if key in self._embedding_backfill_inflight:
            return
        interval = max(0, self.config.int("retrieval.embedding_backfill_interval_seconds", 300))
        now = time.monotonic()
        if interval > 0 and now - self._embedding_backfill_last_run.get(key, 0.0) < interval:
            return
        self._embedding_backfill_inflight.add(key)
        self._embedding_backfill_last_run[key] = now
        task = self._spawn_background(
            self._background_backfill_embeddings(provider, provider_id),
            label=f"embedding_backfill:{provider_id[:24]}",
        )
        if task is None:
            self._embedding_backfill_inflight.discard(key)

    def _source_semantic_build_configuration(
        self, ctx: SessionContext, provider_id: str,
    ) -> dict[str, Any] | None:
        if not self.config.bool("source_semantic.enabled", False):
            return None
        target_id = clean_text(ctx.current_target_id, 160)
        provider_id = clean_text(provider_id, 160)
        model_revision = clean_text(self.config.get("source_semantic.model_revision", ""), 160)
        dimensions = self.config.int("source_semantic.dimensions", 0)
        if (ctx.scope not in {"private", "group"} or not ctx.session_id or not target_id
                or not ctx.bot_id or not ctx.platform or not provider_id or not model_revision
                or dimensions < 1 or dimensions > 65536):
            return None
        target_chars = max(64, min(2000, self.config.int("source_semantic.fragment_target_chars", 600)))
        overlap_chars = max(0, min(target_chars - 1,
                                   self.config.int("source_semantic.fragment_overlap_chars", 80)))
        window_max_chars = max(target_chars, min(8000,
                                    self.config.int("source_semantic.window_max_chars", 1800)))
        processing_version = clean_text(
            self.config.get("source_semantic.processing_version", "source-redaction-v1"), 120,
        )
        if not processing_version:
            return None
        build_scope: dict[str, Any] = {
            "kind": "partition", "scope": ctx.scope, "session_id": ctx.session_id,
            "object_id": target_id, "owner_bot_id": ctx.bot_id, "platform": ctx.platform,
            "persona_id": ctx.persona_id,
        }
        return {
            "provider_id": provider_id,
            "model_revision": model_revision,
            "dimensions": dimensions,
            "distance_metric": "cosine",
            "query_encoding": "provider-default-v1",
            "document_encoding": "provider-default-v1",
            "processing_version": processing_version,
            "fragment_profile": f"unicode-codepoint-overlap-v1:{target_chars}:{overlap_chars}",
            "fragment_target_chars": target_chars,
            "fragment_overlap_chars": overlap_chars,
            "window_profile": f"adjacent-one-v1:{window_max_chars}",
            "window_max_chars": window_max_chars,
            "history_backfill": self.config.bool("source_semantic.history_backfill_enabled", False),
            "coverage_mode": (
                "session_history" if self.config.bool("source_semantic.history_backfill_enabled", False)
                else "incremental_only"
            ),
            "build_scope": build_scope,
        }

    @staticmethod
    def _source_semantic_config_hash(configuration: Mapping[str, Any]) -> str:
        raw = json.dumps(configuration, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _source_semantic_authorizer(self, ctx: SessionContext):
        def authorize(row: dict[str, Any], metadata: dict[str, Any]) -> bool:
            return (
                self.config.bool("memory_capture.reliable_sources_enabled", True)
                and self._scope_feature_enabled(ctx, "capture")
                and self._scope_feature_enabled(ctx, "recall")
                and source_visible(ctx, row, metadata)
            )
        return authorize

    def _project_semantic_source_text(self, text: str, row: dict[str, Any]) -> str:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if metadata.get("capture_profile") == "memory.source-capture.v1":
            projected = text
        else:
            projected = self.injection._redact_sensitive_text(text)
        if not projected:
            return ""
        if metadata.get("capture_profile") != "memory.source-capture.v1" and self._timeline_content_is_internal_placeholder(projected):
            return ""
        return projected

    def _source_semantic_transaction_sync(self, operation: Any, args: tuple[Any, ...]) -> Any:
        with self.store._lock, self.store._transaction_sync():
            return operation(self.store._conn, *args)

    async def _source_semantic_database(self, operation: Any, *args: Any) -> Any:
        return await self.store._run_recoverable_database_operation(
            self._source_semantic_transaction_sync, operation, args,
        )

    def _schedule_source_semantic_maintenance(self, ctx: SessionContext, source_id: str = "") -> None:
        # The bridge helper is also usable by small host/test stand-ins that
        # only provide ``store`` and the summary callback. Treat missing
        # lifecycle/config state as a disabled optional subsystem.
        if getattr(self, "_closing", False) or getattr(self, "_closed", False):
            return
        config = getattr(self, "config", None)
        scope_enabled = getattr(self, "_scope_feature_enabled", None)
        if (
            config is None
            or not config.bool("source_semantic.enabled", False)
            or not callable(scope_enabled)
            or not scope_enabled(ctx, "capture")
            or not scope_enabled(ctx, "recall")
        ):
            return
        provider_id = clean_text(self.config.get("source_semantic.provider_id", ""), 160)
        if self._source_semantic_build_configuration(ctx, provider_id) is None:
            self._source_semantic_status.update(state="disabled", last_error="configuration_incomplete")
            return
        context_key = stable_fingerprint(
            ctx.scope, ctx.session_id, ctx.current_target_id, ctx.bot_id, ctx.platform, ctx.persona_id,
        )
        if source_id:
            self._source_semantic_pending_sources.setdefault(context_key, set()).add(source_id)
        if context_key in self._source_semantic_inflight:
            return
        snapshot = self._snapshot_context(ctx)
        self._source_semantic_inflight.add(context_key)

        outcome = {"completed_cleanly": False}

        async def run_maintenance() -> bool | None:
            result = await self._run_source_semantic_maintenance(
                snapshot, clean_text(source_id, 160), context_key,
            )
            outcome["completed_cleanly"] = result is True
            return result

        task = self._spawn_background(
            run_maintenance(),
            label=f"source-semantic:{context_key[:16]}",
            defer_during_grace=True,
        )
        if task is None:
            self._source_semantic_inflight.discard(context_key)
            return

        def on_done(done_task: asyncio.Task[Any]) -> None:
            self._source_semantic_inflight.discard(context_key)
            if done_task.cancelled():
                return
            try:
                task_error = done_task.exception()
            except Exception:
                return
            if (task_error is None and outcome["completed_cleanly"]
                    and self._source_semantic_pending_sources.get(context_key)):
                self._schedule_source_semantic_maintenance(snapshot)

        task.add_done_callback(on_done)

    async def _run_source_semantic_maintenance(
        self, ctx: SessionContext, source_id: str, context_key: str,
    ) -> bool | None:
        generation = ""
        current_task = asyncio.current_task()
        if source_id:
            self._source_semantic_pending_sources.setdefault(context_key, set()).add(source_id)
        try:
            provider_id = clean_text(self.config.get("source_semantic.provider_id", ""), 160)
            provider = await self._embedding_provider_by_id(provider_id) if provider_id else None
            configuration = self._source_semantic_build_configuration(ctx, provider_id)
            if provider is None or configuration is None:
                self._source_semantic_status.update(state="degraded", last_error="provider_or_configuration_unavailable")
                return
            config_hash = self._source_semantic_config_hash(configuration)

            def get_or_create(conn):
                existing = find_active_generation(conn, config_hash)
                if existing is not None:
                    return existing, False
                generation_id = "ssg_" + secrets.token_hex(16)
                register_source_semantic_generation(
                    conn, generation_id, configuration, created_at=utc_now(),
                )
                created = find_active_generation(conn, config_hash)
                return created, True

            generation_row, _created = await self._source_semantic_database(get_or_create)
            if not generation_row:
                self._source_semantic_status.update(state="degraded", last_error="generation_unavailable")
                return
            generation = str(generation_row["generation"])
            self._source_semantic_tasks[generation] = current_task
            self._source_semantic_context_keys[generation] = context_key
            if generation_row["state"] == "paused":
                self._source_semantic_status.update(state="paused", last_generation=generation)
                return
            while True:
                pending_sources = tuple(sorted(self._source_semantic_pending_sources.get(context_key, set())))
                if not pending_sources:
                    break
                await self._source_semantic_database(
                    lambda conn, ids=pending_sources: [
                        enqueue_semantic_source(
                            conn, generation, pending_id,
                            authorize_source=self._source_semantic_authorizer(ctx),
                        )
                        for pending_id in ids
                    ]
                )
                remaining = self._source_semantic_pending_sources.get(context_key)
                if remaining is not None:
                    remaining.difference_update(pending_sources)
                    if not remaining:
                        self._source_semantic_pending_sources.pop(context_key, None)
            result = await self._run_source_semantic_batch(
                ctx, provider, provider_id, generation, configuration,
            )
            return not bool(result.get("last_error")) or bool(result.get("retryable_conflict"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._source_semantic_status.update(
                state="degraded", last_error=self._describe_exception(exc), last_generation=generation,
            )
            logger.warning(
                "[MemoryCompanion] 原文语义维护失败: generation=%s error=%s",
                generation, self._describe_exception(exc), exc_info=True,
            )
        finally:
            if generation and self._source_semantic_tasks.get(generation) is current_task:
                self._source_semantic_tasks.pop(generation, None)
                self._source_semantic_context_keys.pop(generation, None)
            if not self._source_semantic_pending_sources.get(context_key):
                self._source_semantic_pending_sources.pop(context_key, None)

    async def _run_source_semantic_batch(
        self,
        ctx: SessionContext,
        provider: Any,
        provider_id: str,
        generation: str,
        configuration: dict[str, Any],
    ) -> dict[str, Any]:
        authorize = self._source_semantic_authorizer(ctx)
        if self._source_semantic_build_configuration(ctx, provider_id) != configuration:
            self._source_semantic_status.update(
                state="degraded", last_error="configuration_changed", last_generation=generation,
            )
            return {"provider_calls": 0, "completed_sources": 0, "coverage_mode": configuration.get("coverage_mode", "")}
        source_limit = max(1, min(32, self.config.int("source_semantic.sources_per_run", 4)))
        call_limit = max(1, min(32, self.config.int("source_semantic.provider_calls_per_run", 8)))
        self._source_semantic_status.update(
            state="running", last_error="", last_generation=generation,
        )
        await self._source_semantic_database(
            lambda conn: expand_semantic_order_changes(conn, generation, limit=max(16, source_limit * 4))
        )
        before = await self._source_semantic_database(source_semantic_generation_status, generation)
        scan = {"done": before["scan_complete"], "scanned": 0}
        if configuration.get("history_backfill") is True and not before["scan_complete"]:
            scan = await self._source_semantic_database(
                lambda conn: scan_generation_sources(
                    conn, generation, limit=source_limit,
                    authorize_source=authorize, updated_at=utc_now(),
                )
            )
            scan = {"done": bool(scan["done"]), "scanned": len(scan["sources"])}
        dirty = await self._source_semantic_database(
            lambda conn: list_semantic_dirty(conn, generation, limit=source_limit)
        )
        provider_calls = 0
        completed_sources = 0
        last_error = ""
        retryable_conflict = False
        for item in dirty:
            source_id = str(item["source_id"])
            sequence = int(item["change_sequence"])
            if (item["operation"] == "delete" or not item["new_present"]
                    or not item["new_build_scope_matches"]):
                completed = await self._finish_source_semantic_source(
                    generation, source_id, sequence, (), expected_revision=None,
                )
                if completed:
                    completed_sources += 1
                continue
            try:
                result = await self._index_source_semantically(
                    ctx, provider, provider_id, generation, configuration,
                    source_id, sequence, call_limit - provider_calls,
                )
                provider_calls += int(result.get("provider_calls", 0))
                if result.get("complete"):
                    completed_sources += 1
                    continue
                last_error = str(result.get("error") or "batch_limit_reached")
                retryable_conflict = last_error.endswith("semantic_source_revision_changed")
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = self._describe_exception(exc)
                retryable_conflict = last_error.endswith("semantic_source_revision_changed")
                break
        try:
            await self._source_semantic_database(
                lambda conn: mark_source_semantic_generation_ready(
                    conn, generation, updated_at=utc_now(),
                )
            )
        except ValueError as exc:
            if str(exc) not in {"semantic_generation_not_building", "semantic_generation_not_found"}:
                last_error = str(exc)
        after = await self._source_semantic_database(source_semantic_generation_status, generation)
        self._source_semantic_status.update(
            state=after["state"], last_error=last_error,
            last_run_at=utc_now(), last_generation=generation,
            last_result={
                "scan_sources": scan.get("scanned", 0),
                "scan_complete": after["scan_complete"],
                "dirty_remaining": after["dirty_count"],
                "order_changes_remaining": after["order_change_count"],
                "ready_documents": after["ready_documents"],
                "provider_calls": provider_calls,
                "completed_sources": completed_sources,
                "coverage_mode": configuration.get("coverage_mode", ""),
                "last_error": last_error,
                "retryable_conflict": retryable_conflict,
            },
        )
        return dict(self._source_semantic_status["last_result"])

    async def _index_source_semantically(
        self,
        ctx: SessionContext,
        provider: Any,
        provider_id: str,
        generation: str,
        configuration: dict[str, Any],
        source_id: str,
        change_sequence: int,
        remaining_calls: int,
    ) -> dict[str, Any]:
        authorize = self._source_semantic_authorizer(ctx)
        project_text = self._project_semantic_source_text

        def read_bundle(conn):
            fence = capture_semantic_fence(conn, generation)
            raw = conn.execute("SELECT * FROM timeline WHERE id=?", (source_id,)).fetchone()
            if raw is None:
                return fence, None, []
            raw_dict = dict(raw)
            version = message_source_version(raw_dict)
            anchor = read_semantic_source(
                conn, generation, source_id, version,
                authorize_source=authorize, project_text=project_text,
            )
            neighbors = read_semantic_neighbors(
                conn, generation, anchor,
                authorize_source=authorize, project_text=project_text,
            )
            return fence, anchor, neighbors

        try:
            fence, anchor, neighbors = await self._source_semantic_database(read_bundle)
        except ValueError as exc:
            if str(exc) in {
                "semantic_source_unauthorized", "semantic_source_unavailable",
                "semantic_source_text_unavailable",
            }:
                completed = await self._finish_source_semantic_source(
                    generation, source_id, change_sequence, (), expected_revision=None,
                )
                return {"complete": completed, "provider_calls": 0}
            raise
        if anchor is None or not anchor["text"]:
            completed = await self._finish_source_semantic_source(
                generation, source_id, change_sequence, (),
                expected_revision=int(fence["source_revision"]),
            )
            return {"complete": completed, "provider_calls": 0}

        neighbors = [item for item in neighbors if item.get("text")]
        previous = None
        following = None
        if neighbors:
            anchor_position = self._source_semantic_position(anchor)
            for item in neighbors:
                if self._source_semantic_position(item) < anchor_position:
                    previous = item
                elif self._source_semantic_position(item) > anchor_position:
                    following = item
        fragments = split_source_fragments(
            anchor["text"],
            target_chars=int(configuration["fragment_target_chars"]),
            overlap_chars=int(configuration["fragment_overlap_chars"]),
        )
        keep_ids: list[str] = []
        provider_calls = 0
        for fragment in fragments:
            fragment_spec = {
                "view_kind": "fragment", "anchor_source_id": anchor["source_id"],
                "anchor_source_version": anchor["source_version"],
                "char_start": fragment["char_start"], "char_end": fragment["char_end"],
                "input_text": fragment["text"],
                "dependencies": [{
                    "source_id": anchor["source_id"], "source_version": anchor["source_version"],
                    "char_start": fragment["char_start"], "char_end": fragment["char_end"],
                    "role": "anchor",
                }],
            }
            specs = [fragment_spec]
            if previous is not None or following is not None:
                specs.append({
                    "view_kind": "window",
                    **build_semantic_window(
                        anchor, char_start=fragment["char_start"], char_end=fragment["char_end"],
                        previous=previous, following=following,
                        max_chars=int(configuration["window_max_chars"]),
                    ),
                })
            for spec in specs:
                document_id = semantic_document_id(
                    generation, spec["anchor_source_id"], spec["view_kind"],
                    spec["char_start"], spec["char_end"],
                )

                def candidate_ready(conn, current=spec):
                    validate_semantic_snapshot(
                        conn,
                        generation=generation,
                        expected_config_hash=fence["config_hash"],
                        source_change_sequence=int(fence["source_revision"]),
                        view_kind=current["view_kind"],
                        anchor_source_id=current["anchor_source_id"],
                        anchor_source_version=current["anchor_source_version"],
                        char_start=current["char_start"], char_end=current["char_end"],
                        input_text=current["input_text"], dependencies=current["dependencies"],
                        authorize_source=authorize, project_text=project_text,
                    )
                    return semantic_document_is_ready(
                        conn,
                        generation=generation, view_kind=current["view_kind"],
                        anchor_source_id=current["anchor_source_id"],
                        char_start=current["char_start"], char_end=current["char_end"],
                        input_text=current["input_text"], dependencies=current["dependencies"],
                    )

                if await self._source_semantic_database(candidate_ready):
                    keep_ids.append(document_id)
                    continue
                if provider_calls >= max(0, remaining_calls):
                    return {
                        "complete": False, "provider_calls": provider_calls,
                        "error": "provider_call_limit_reached",
                    }
                if self._source_semantic_build_configuration(ctx, provider_id) != configuration:
                    return {"complete": False, "provider_calls": provider_calls, "error": "configuration_changed"}
                await self._source_semantic_database(
                    lambda conn, current=spec: store_semantic_document(
                        conn,
                        generation=generation, view_kind=current["view_kind"],
                        anchor_source_id=current["anchor_source_id"],
                        anchor_source_version=current["anchor_source_version"],
                        char_start=current["char_start"], char_end=current["char_end"],
                        input_text=current["input_text"],
                        source_change_sequence=int(fence["source_revision"]),
                        dependencies=current["dependencies"],
                        expected_config_hash=fence["config_hash"],
                        authorize_source=authorize, project_text=project_text,
                        updated_at=utc_now(),
                    )
                )
                provider_calls += 1
                sem = await self._acquire_source_semantic_background_slot()
                try:
                    vector = await self._embed_text_with_provider(
                        provider, spec["input_text"], provider_id=provider_id,
                        usage_task="source_semantic_embedding", strict_input=True,
                        input_limit=int(configuration["window_max_chars"]),
                    )
                finally:
                    sem.release()
                if self._source_semantic_build_configuration(ctx, provider_id) != configuration:
                    return {"complete": False, "provider_calls": provider_calls, "error": "configuration_changed"}
                vector = self._normalize_embedding_vector(vector)
                if len(vector) != int(configuration["dimensions"]):
                    raise ValueError("semantic_vector_dimension_mismatch")
                packed = pack_semantic_vector(vector)
                await self._source_semantic_database(
                    lambda conn, current=spec, blob=packed: store_semantic_document(
                        conn,
                        generation=generation, view_kind=current["view_kind"],
                        anchor_source_id=current["anchor_source_id"],
                        anchor_source_version=current["anchor_source_version"],
                        char_start=current["char_start"], char_end=current["char_end"],
                        input_text=current["input_text"],
                        source_change_sequence=int(fence["source_revision"]),
                        dependencies=current["dependencies"],
                        expected_config_hash=fence["config_hash"],
                        authorize_source=authorize, project_text=project_text,
                        vector=blob, vector_dimension=len(vector), updated_at=utc_now(),
                    )
                )
                keep_ids.append(document_id)

        completed = await self._finish_source_semantic_source(
            generation, source_id, change_sequence, keep_ids,
            expected_revision=int(fence["source_revision"]),
        )
        return {"complete": completed, "provider_calls": provider_calls}

    async def _acquire_source_semantic_background_slot(self) -> asyncio.Semaphore:
        """Acquire a shared embedding slot while yielding to waiting queries."""
        while True:
            while self._source_semantic_query_waiters:
                await asyncio.sleep(0.01)
            sem = self._embedding_background_semaphore
            await sem.acquire()
            if not self._source_semantic_query_waiters and sem is self._embedding_background_semaphore:
                return sem
            sem.release()

    @staticmethod
    def _source_semantic_position(source: Mapping[str, Any]) -> tuple[float, str, str]:
        try:
            instant = float(source.get("source_sort_time"))
        except (TypeError, ValueError):
            parsed = datetime.fromisoformat(str(source.get("occurred_at", "")).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
            instant = (parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()
        return instant, str(source.get("created_at") or ""), str(source.get("source_id") or "")

    async def _finish_source_semantic_source(
        self,
        generation: str,
        source_id: str,
        change_sequence: int,
        keep_document_ids: tuple[str, ...] | list[str],
        *,
        expected_revision: int | None,
    ) -> bool:
        def finish(conn):
            row = conn.execute(
                "SELECT state FROM source_semantic_generations WHERE generation=?", (generation,)
            ).fetchone()
            if row is None or row["state"] not in {"building", "ready"}:
                return False
            if expected_revision is not None:
                revision = conn.execute(
                    "SELECT revision FROM source_semantic_revision WHERE singleton=1"
                ).fetchone()
                if revision is None or int(revision[0]) != expected_revision:
                    return False
            if not acknowledge_semantic_dirty(conn, generation, source_id, change_sequence):
                return False
            prune_semantic_documents(conn, generation, source_id, keep_document_ids)
            return True
        return bool(await self._source_semantic_database(finish))

    async def source_semantic_status(self, generation: str = "") -> dict[str, Any]:
        """Return maintenance state and bounded counts without source text or config secrets."""
        if generation:
            stored = await self._source_semantic_database(source_semantic_generation_status, generation)
        else:
            rows = await self._source_semantic_database(
                lambda conn: list_source_semantic_generations(conn)
            )
            if not rows:
                return dict(self._source_semantic_status)
            stored = await self._source_semantic_database(
                source_semantic_generation_status, str(rows[-1]["generation"]),
            )
        return {
            **{key: stored[key] for key in (
                "generation", "state", "base_sequence", "checkpoint_sequence", "source_revision",
                "scan_complete", "dirty_count", "order_change_count", "document_count",
                "ready_documents", "pending_documents", "stale_documents",
            )},
            "worker": dict(self._source_semantic_status),
        }

    async def pause_source_semantic(self, generation: str) -> bool:
        changed = await self._source_semantic_database(
            lambda conn: pause_source_semantic_generation(conn, generation, updated_at=utc_now())
        )
        task = self._source_semantic_tasks.get(generation)
        context_key = self._source_semantic_context_keys.get(generation, "")
        if changed and task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if context_key:
            self._source_semantic_inflight.discard(context_key)
        self._source_semantic_status.update(state="paused", last_generation=generation)
        return bool(changed)

    async def resume_source_semantic(self, generation: str) -> bool:
        rows = await self._source_semantic_database(
            lambda conn: [row for row in list_source_semantic_generations(conn)
                          if row["generation"] == generation]
        )
        if not rows or not self.config.bool("source_semantic.enabled", False):
            return False
        stored_config = json.loads(rows[0]["config_json"])
        scope = stored_config.get("build_scope", {})
        ctx = SessionContext(
            session_id=str(scope.get("session_id", "")), scope=str(scope.get("scope", "")),
            platform=str(scope.get("platform", "")), bot_id=str(scope.get("owner_bot_id", "")),
            persona_id=str(scope.get("persona_id", "")),
            user_id=str(scope.get("object_id", "")) if scope.get("scope") == "private" else str(scope.get("participant_user_id", "")),
            group_id=str(scope.get("object_id", "")) if scope.get("scope") == "group" else "",
        )
        current = self._source_semantic_build_configuration(
            ctx, clean_text(self.config.get("source_semantic.provider_id", ""), 160),
        )
        if not current or self._source_semantic_config_hash(current) != rows[0]["config_hash"]:
            return False
        state = rows[0]["state"]
        if state == "paused":
            resumed = await self._source_semantic_database(
                lambda conn: resume_source_semantic_generation(conn, generation, updated_at=utc_now())
            )
        else:
            resumed = state in {"building", "ready"}
        if not resumed:
            return False
        self._schedule_source_semantic_maintenance(ctx)
        return True

    async def retire_source_semantic(self, generation: str) -> bool:
        changed = await self._source_semantic_database(
            lambda conn: retire_source_semantic_generation(conn, generation, updated_at=utc_now())
        )
        task = self._source_semantic_tasks.get(generation)
        context_key = self._source_semantic_context_keys.get(generation, "")
        if changed and task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if context_key:
            self._source_semantic_inflight.discard(context_key)
        return bool(changed)

    async def _background_embed_memory(self, memory_id: str, record: MemoryRecord | None = None) -> None:
        try:
            ctx = self._context_from_memory_record(record) if record is not None else SessionContext()
            provider, provider_id = await self._resolve_embedding_provider(ctx)
            if provider is None or not provider_id:
                return
            current = await self.store.get_memory(memory_id)
            if current is None:
                return
            await self._embed_memory_record(provider, provider_id, current)
        finally:
            self._embedding_memory_inflight.discard(clean_text(memory_id, 120))

    async def _background_backfill_embeddings(self, provider: Any, provider_id: str) -> None:
        provider_id = clean_text(provider_id, 160)
        resolved_provider_id = provider_id or self._provider_runtime_id(provider) or "<auto>"
        self._sync_store_vector_precision()
        indexed = 0
        try:
            emb_breaker = self._configured_embedding_circuit_breaker()
            if emb_breaker.is_open(resolved_provider_id):
                logger.warning(
                    "[MemoryCompanion] 记忆向量后台补齐跳过: provider=%s reason=embedding_circuit_open",
                    provider_id,
                )
                return
            batch_size = max(
                1,
                min(200, self.config.int("retrieval.embedding_backfill_batch_size", 50)),
            )
            offset = self._embedding_backfill_offsets.get(provider_id, 0)
            records, next_offset, exhausted = await self.store.scan_memories_missing_embeddings(
                provider_id=provider_id,
                limit=batch_size,
                include_pending=self.config.bool("retrieval.embedding_index_pending", False),
                embedding_max_text_chars=self.config.int(
                    "retrieval.embedding_max_text_chars", 1200
                ),
                offset=offset,
            )
            completed_records = 0
            failed_count = 0
            first_failure_pos: int | None = None
            aborted_reason = ""
            last_error = ""
            for idx, record in enumerate(records):
                if emb_breaker.is_open(resolved_provider_id):
                    if first_failure_pos is None:
                        first_failure_pos = idx
                    aborted_reason = "embedding_circuit_open"
                    break
                try:
                    ok = await self._embed_memory_record(
                        provider,
                        provider_id,
                        record,
                        raise_on_error=True,
                        suppress_error_log=True,
                    )
                except Exception as error:
                    failed_count += 1
                    if first_failure_pos is None:
                        first_failure_pos = idx
                    last_error = self._describe_exception(error)
                    is_circuit_open = (
                        (isinstance(error, RuntimeError) and str(error) == "embedding_circuit_open")
                        or emb_breaker.is_open(resolved_provider_id)
                    )
                    is_timeout = isinstance(error, (asyncio.TimeoutError, TimeoutError))
                    if is_circuit_open or is_timeout:
                        aborted_reason = "embedding_circuit_open" if is_circuit_open else "timeout"
                        break
                    continue
                if ok:
                    indexed += 1
                    completed_records += 1
                else:
                    if emb_breaker.is_open(resolved_provider_id):
                        failed_count += 1
                        if first_failure_pos is None:
                            first_failure_pos = idx
                        aborted_reason = "embedding_circuit_open"
                        last_error = last_error or "invalid_embedding_vector"
                        break
                    completed_records += 1
            if not aborted_reason and failed_count == 0:
                self._embedding_backfill_offsets[provider_id] = 0 if exhausted else next_offset
            else:
                advance = first_failure_pos if first_failure_pos is not None else completed_records
                self._embedding_backfill_offsets[provider_id] = min(
                    next_offset,
                    max(0, offset + max(0, advance)),
                )
            if failed_count or aborted_reason:
                remaining = max(0, len(records) - completed_records)
                logger.warning(
                    "[MemoryCompanion] 记忆向量后台补齐中止/部分失败: provider=%s indexed=%s failed=%s remaining=%s reason=%s last_error=%s",
                    provider_id,
                    indexed,
                    failed_count,
                    remaining,
                    aborted_reason or "batch_errors",
                    last_error or aborted_reason or "unknown",
                )
            if indexed:
                logger.info(
                    "[MemoryCompanion] 已补齐记忆向量索引: provider=%s count=%s",
                    provider_id,
                    indexed,
                )
        finally:
            self._embedding_backfill_inflight.discard(provider_id)

    async def _embed_memory_record(
        self,
        provider: Any,
        provider_id: str,
        record: MemoryRecord,
        *,
        raise_on_error: bool = False,
        suppress_error_log: bool = False,
    ) -> bool:
        self._sync_store_vector_precision()
        if record.lifecycle == "archived":
            return False
        if record.review_status == "pending" and not self.config.bool("retrieval.embedding_index_pending", False):
            return False
        text = self._memory_embedding_text(record)
        text_hash = self._memory_embedding_text_hash(record)
        if not text or not text_hash:
            return False
        sem = await self._acquire_source_semantic_background_slot()
        try:
            try:
                vector = await self._embed_text_with_provider(provider, text, provider_id=provider_id)
                vector = self._normalize_embedding_vector(vector)
                if not vector:
                    return False
                from ..shadow_embedding import (
                    build_embedding_fingerprint,
                    compare_embedding_fingerprints,
                    extract_provider_model_name,
                    inspect_active_embedding_state_sync,
                    set_active_embedding_fingerprint_sync,
                )
                model_name = extract_provider_model_name(provider)
                live_fp = build_embedding_fingerprint(provider_id, model_name, len(vector))
                (
                    stored_fp,
                    active_vector_count,
                    observed_provider_ids,
                    observed_dims,
                ) = await self._run_store_sync(inspect_active_embedding_state_sync, self.store)
                fp_cmp = compare_embedding_fingerprints(
                    stored_fp,
                    live_fp,
                    active_vector_count=active_vector_count,
                    observed_provider_ids=observed_provider_ids,
                    observed_dims=observed_dims,
                )
                if fp_cmp.get("mismatch"):
                    stored_desc = (
                        stored_fp.normalized_key
                        if stored_fp is not None
                        else f"legacy({','.join(observed_provider_ids)}|{','.join(str(d) for d in observed_dims)})"
                    )
                    warn_key = f"fp_mismatch:{stored_desc}->{live_fp.normalized_key}"
                    if warn_key not in self._embedding_provider_warned:
                        self._embedding_provider_warned.add(warn_key)
                        logger.warning(
                            "[MemoryCompanion] 检测到 Embedding 模型指纹不一致（%s），已跳过实时写入以免污染活跃向量；请在维护面板执行影子索引重建: stored=%s live=%s",
                            fp_cmp.get("reason", "mismatch"),
                            stored_desc,
                            live_fp.normalized_key,
                        )
                    return False
                current = await self.store.get_memory(record.id)
                if current is None or self._memory_embedding_text_hash(current) != text_hash:
                    return False
                await self.store.upsert_memory_embedding(
                    memory_id=record.id,
                    provider_id=provider_id,
                    text_hash=text_hash,
                    vector=vector,
                )
                if stored_fp is None or (
                    (not stored_fp.model_name and live_fp.model_name)
                    or (stored_fp.dim == 0 and live_fp.dim > 0)
                ):
                    await self._run_store_sync(
                        set_active_embedding_fingerprint_sync,
                        self.store,
                        live_fp,
                    )
                return True
            except Exception as error:
                if not suppress_error_log:
                    logger.warning(
                        "[MemoryCompanion] 记忆向量索引失败: provider=%s memory=%s error=%s",
                        provider_id,
                        record.id,
                        self._describe_exception(error),
                    )
                if raise_on_error:
                    raise
                return False
        finally:
            sem.release()

    async def _embed_text_with_provider(
        self,
        provider: Any,
        text: str,
        *,
        provider_id: str = "",
        usage_task: str = "memory_embedding",
        strict_input: bool = False,
        input_limit: int = 0,
    ) -> list[float]:
        from ..retrieval import is_transient_provider_failure
        if strict_input:
            if (not isinstance(text, str) or not text or "\x00" in text
                    or len(text) > max(1, int(input_limit or 1))):
                raise ValueError("semantic_input_limit_or_shape_invalid")
        else:
            text = clean_text(text, max(200, self.config.int("retrieval.embedding_max_text_chars", 1200)))

        resolved_provider_id = provider_id or self._provider_runtime_id(provider) or "<auto>"
        query_cache_ttl = 0.0
        short_msg_cache_ttl = 0.0
        if not strict_input and text:
            from ..vector_search import (
                SHORT_MESSAGE_EMBEDDING_CACHE_DEFAULT_TTL_SECONDS,
                SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS,
                get_shared_query_embedding,
                get_short_message_embedding,
                put_shared_query_embedding,
                put_short_message_embedding,
            )

            short_msg_cache_ttl = max(
                0.0,
                self.config.float(
                    "retrieval_advanced.short_message_embedding_cache_ttl_seconds",
                    SHORT_MESSAGE_EMBEDDING_CACHE_DEFAULT_TTL_SECONDS,
                ),
            )
            if short_msg_cache_ttl > 0.0 and len(text) <= SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS:
                l1_vec = get_short_message_embedding(
                    provider, resolved_provider_id, text, ttl_seconds=short_msg_cache_ttl
                )
                if l1_vec:
                    return l1_vec
            if usage_task == "memory_embedding_query":
                query_cache_ttl = max(
                    0.0,
                    self.config.float("retrieval_advanced.query_vector_cache_ttl_seconds", 30.0),
                )
                if query_cache_ttl > 0.0:
                    cached_vec = get_shared_query_embedding(
                        provider, resolved_provider_id, text, query_cache_ttl
                    )
                    if cached_vec:
                        return cached_vec

        emb_breaker = self._configured_embedding_circuit_breaker() if not strict_input else None
        emb_is_probe = False
        emb_probe_settled = False
        if emb_breaker is not None:
            allowed, emb_is_probe = emb_breaker.allow_request(resolved_provider_id)
            if not allowed:
                raise RuntimeError("embedding_circuit_open")

        timeout_ms = self._embedding_timeout_ms()
        deadline = time.monotonic() + timeout_ms / 1000.0

        async def wait_result(method: Any, *args: Any, **kwargs: Any) -> Any:
            async def invoke() -> Any:
                is_async = inspect.iscoroutinefunction(method) or inspect.iscoroutinefunction(
                    getattr(method, "__call__", None)
                )
                if is_async:
                    result = method(*args, **kwargs)
                else:
                    result = await asyncio.to_thread(method, *args, **kwargs)
                if inspect.isawaitable(result):
                    return await result
                return result

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            return await await_with_timeout(invoke(), remaining)

        get_embedding = getattr(provider, "get_embedding", None)
        get_embeddings = getattr(provider, "get_embeddings", None)
        get_embeddings_batch = getattr(provider, "get_embeddings_batch", None)
        started = time.monotonic()
        payload: Any = None
        success = False
        error = ""
        called_provider = False
        def finalize_vector(raw_vec: list[float]) -> list[float]:
            nonlocal success, error, emb_probe_settled
            normalized_vec = self._normalize_embedding_vector(raw_vec)
            if not normalized_vec:
                success = False
                error = "invalid_embedding_vector"
                if emb_breaker is not None:
                    emb_breaker.record_failure(resolved_provider_id, is_probe=emb_is_probe)
                    emb_probe_settled = True
                return []
            success = True
            if emb_breaker is not None:
                emb_breaker.record_success(resolved_provider_id)
                emb_probe_settled = True
            if short_msg_cache_ttl > 0.0 and len(text) <= SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS:
                put_short_message_embedding(provider, resolved_provider_id, text, normalized_vec)
            if query_cache_ttl > 0.0:
                put_shared_query_embedding(provider, resolved_provider_id, text, normalized_vec)
                return normalized_vec
            return raw_vec

        try:
            if callable(get_embedding):
                called_provider = True
                payload = await wait_result(get_embedding, text)
                result_vec = (
                    self._coerce_single_embedding_response(payload)
                    if strict_input else self._coerce_embedding_vector(payload)
                )
                return finalize_vector(result_vec)

            if callable(get_embeddings):
                called_provider = True
                payload = await wait_result(get_embeddings, [text])
                result_vec = (
                    self._coerce_single_embedding_response(payload)
                    if strict_input else self._first_embedding_vector(payload)
                )
                return finalize_vector(result_vec)

            if callable(get_embeddings_batch):
                called_provider = True
                if strict_input:
                    payload = await wait_result(get_embeddings_batch, [text])
                else:
                    try:
                        payload = await wait_result(
                            get_embeddings_batch,
                            [text],
                            batch_size=1,
                            tasks_limit=1,
                            max_retries=1,
                        )
                    except TypeError:
                        payload = await wait_result(get_embeddings_batch, [text])
                result_vec = (
                    self._coerce_single_embedding_response(payload)
                    if strict_input else self._first_embedding_vector(payload)
                )
                return finalize_vector(result_vec)
            return []
        except asyncio.CancelledError as exc:
            error = self._describe_exception(exc)
            raise
        except Exception as exc:
            error = self._describe_exception(exc)
            if emb_breaker is not None and is_transient_provider_failure(exc):
                emb_breaker.record_failure(resolved_provider_id, is_probe=emb_is_probe)
                emb_probe_settled = True
            raise
        finally:
            if emb_breaker is not None and emb_is_probe and not emb_probe_settled:
                emb_breaker.release_probe(resolved_provider_id)
            if called_provider:
                self._record_token_usage(
                    task=usage_task,
                    provider_id=resolved_provider_id,
                    prompt=text,
                    completion="",
                    resp=payload,
                    success=success,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    error=error,
                )

    async def _embed_texts_batch_with_provider(
        self,
        provider: Any,
        texts: list[str],
        *,
        provider_id: str = "",
        usage_task: str = "memory_embedding",
    ) -> list[list[float]]:
        """Batch-embed texts with L1 short-message cache lookup and in-batch deduplication."""
        if not texts:
            return []
        from ..vector_search import (
            SHORT_MESSAGE_EMBEDDING_CACHE_DEFAULT_TTL_SECONDS,
            SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS,
            get_short_message_embedding,
            normalize_query_embedding_text,
            put_short_message_embedding,
        )

        max_text_chars = max(200, self.config.int("retrieval.embedding_max_text_chars", 1200))
        resolved_provider_id = provider_id or self._provider_runtime_id(provider) or "<auto>"
        short_ttl = max(
            0.0,
            self.config.float(
                "retrieval_advanced.short_message_embedding_cache_ttl_seconds",
                SHORT_MESSAGE_EMBEDDING_CACHE_DEFAULT_TTL_SECONDS,
            ),
        )
        cleaned_texts = [clean_text(t, max_text_chars) for t in texts]
        results: list[list[float]] = [[] for _ in cleaned_texts]
        miss_groups: dict[str, list[int]] = {}
        miss_order: list[tuple[str, str]] = []

        for idx, text in enumerate(cleaned_texts):
            if not text:
                continue
            if short_ttl > 0.0 and len(text) <= SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS:
                cached = get_short_message_embedding(
                    provider, resolved_provider_id, text, ttl_seconds=short_ttl
                )
                if cached:
                    results[idx] = cached
                    continue
            norm_key = normalize_query_embedding_text(text) or text
            if norm_key not in miss_groups:
                miss_groups[norm_key] = [idx]
                miss_order.append((norm_key, text))
            else:
                miss_groups[norm_key].append(idx)

        if not miss_order:
            return results

        unique_texts = [text for _, text in miss_order]
        batch_vectors: list[list[float]] | None = None
        get_embeddings = getattr(provider, "get_embeddings", None)
        get_embeddings_batch = getattr(provider, "get_embeddings_batch", None)
        if len(unique_texts) > 1 and (callable(get_embeddings) or callable(get_embeddings_batch)):
            timeout_ms = self._embedding_timeout_ms()
            started = time.monotonic()
            payload: Any = None
            success = False
            error = ""
            try:
                method = get_embeddings if callable(get_embeddings) else get_embeddings_batch
                is_async = inspect.iscoroutinefunction(method) or inspect.iscoroutinefunction(
                    getattr(method, "__call__", None)
                )
                if is_async:
                    res = method(unique_texts)
                    payload = await await_with_timeout(res, timeout_ms / 1000.0)
                else:
                    payload = await await_with_timeout(
                        asyncio.to_thread(method, unique_texts), timeout_ms / 1000.0
                    )
                if isinstance(payload, list) and len(payload) == len(unique_texts):
                    coerced = [self._normalize_embedding_vector(self._coerce_embedding_vector(v)) for v in payload]
                    if all(coerced):
                        batch_vectors = coerced
                        success = True
            except Exception as exc:
                error = self._describe_exception(exc)
                batch_vectors = None
            finally:
                self._record_token_usage(
                    task=usage_task,
                    provider_id=resolved_provider_id,
                    prompt="\n".join(unique_texts)[:4000],
                    completion="",
                    resp=payload,
                    success=success,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    error=error,
                )

        if batch_vectors is None:
            batch_vectors = []
            for text in unique_texts:
                vec = await self._embed_text_with_provider(
                    provider,
                    text,
                    provider_id=resolved_provider_id,
                    usage_task=usage_task,
                )
                batch_vectors.append(self._normalize_embedding_vector(vec) if vec else [])
        else:
            for (_norm_key, text), vec in zip(miss_order, batch_vectors):
                if vec and short_ttl > 0.0 and len(text) <= SHORT_MESSAGE_EMBEDDING_CACHE_MAX_CHARS:
                    put_short_message_embedding(provider, resolved_provider_id, text, vec)

        for (norm_key, _text), vec in zip(miss_order, batch_vectors):
            for idx in miss_groups[norm_key]:
                results[idx] = list(vec) if vec else []
        return results

    def _embedding_timeout_ms(self) -> int:
        return bounded_model_call_timeout_ms(
            self.config.int("retrieval.embedding_timeout_ms", MAX_MODEL_CALL_TIMEOUT_MS)
        )

    @staticmethod
    def _describe_exception(error: BaseException) -> str:
        message = str(error).strip()
        name = type(error).__name__
        return f"{name}: {message}" if message else name

    @staticmethod
    def _coerce_embedding_vector(value: Any) -> list[float]:
        if value is None:
            return []
        if isinstance(value, dict):
            for key in ("embedding", "vector"):
                if key in value:
                    vector = ServiceProvidersMixin._coerce_embedding_vector(value.get(key))
                    if vector:
                        return vector
            for key in ("data", "embeddings", "vectors"):
                if key in value:
                    vector = ServiceProvidersMixin._coerce_embedding_vector(value.get(key))
                    if vector:
                        return vector
            return []
        for attr in ("embedding", "vector", "data", "embeddings", "vectors"):
            if hasattr(value, attr):
                vector = ServiceProvidersMixin._coerce_embedding_vector(getattr(value, attr, None))
                if vector:
                    return vector
        if not isinstance(value, (list, tuple)):
            return []
        vector: list[float] = []
        for item in value:
            if isinstance(item, bool):
                return []
            try:
                numeric = float(item)
            except Exception:
                return ServiceProvidersMixin._coerce_embedding_vector(value[0]) if value and not vector else []
            if not math.isfinite(numeric):
                return []
            vector.append(numeric)
        return vector

    def _first_embedding_vector(self, payload: Any) -> list[float]:
        if payload is None:
            return []
        if isinstance(payload, Mapping):
            for key in ("embedding", "vector"):
                if key in payload:
                    return self._coerce_embedding_vector(payload.get(key))
            for key in ("data", "embeddings", "vectors"):
                if key in payload:
                    return self._first_embedding_vector(payload.get(key))
            return []
        for attr in ("embedding", "vector"):
            if hasattr(payload, attr):
                return self._coerce_embedding_vector(getattr(payload, attr, None))
        for attr in ("data", "embeddings", "vectors"):
            if hasattr(payload, attr):
                return self._first_embedding_vector(getattr(payload, attr, None))
        if isinstance(payload, (list, tuple)):
            if not payload:
                return []
            if all(
                not isinstance(item, (bool, list, tuple, Mapping))
                and not any(hasattr(item, a) for a in ("embedding", "vector", "data", "embeddings", "vectors"))
                for item in payload
            ):
                return self._coerce_embedding_vector(payload)
            if len(payload) != 1:
                logger.warning(
                    "[MemoryCompanion] Embedding 批量返回条数与单条请求不匹配: expected=1 actual=%s",
                    len(payload),
                )
                return []
            return self._first_embedding_vector(payload[0])
        return self._coerce_embedding_vector(payload)

    @classmethod
    def _coerce_single_embedding_response(cls, payload: Any) -> list[float]:
        if isinstance(payload, Mapping):
            for key in ("embedding", "vector"):
                if key in payload:
                    return cls._coerce_embedding_vector(payload.get(key))
            for key in ("data", "embeddings", "vectors"):
                if key in payload:
                    return cls._coerce_single_embedding_response(payload.get(key))
        for attr in ("embedding", "vector"):
            if hasattr(payload, attr):
                return cls._coerce_embedding_vector(getattr(payload, attr, None))
        for attr in ("data", "embeddings", "vectors"):
            if hasattr(payload, attr):
                return cls._coerce_single_embedding_response(getattr(payload, attr, None))
        if isinstance(payload, (list, tuple)):
            if payload and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in payload):
                return cls._coerce_embedding_vector(payload)
            if len(payload) != 1:
                raise ValueError("semantic_embedding_response_count_mismatch")
            return cls._coerce_single_embedding_response(payload[0])
        return cls._coerce_embedding_vector(payload)

    @staticmethod
    def _normalize_embedding_vector(vector: Any) -> list[float]:
        values = ServiceProvidersMixin._coerce_embedding_vector(vector)
        if not values or not all(math.isfinite(value) for value in values):
            return []
        norm = math.hypot(*values)
        if not math.isfinite(norm) or norm <= 0.0:
            return []
        normalized = [value / norm for value in values]
        if not all(math.isfinite(value) for value in normalized):
            return []
        return normalized

    def _memory_embedding_text(self, record: MemoryRecord) -> str:
        return memory_embedding_text(
            record,
            max_chars=max(200, self.config.int("retrieval.embedding_max_text_chars", 1200)),
        )

    def _memory_embedding_text_hash(self, record: MemoryRecord) -> str:
        return memory_embedding_text_hash(
            record,
            max_chars=max(200, self.config.int("retrieval.embedding_max_text_chars", 1200)),
        )

    @staticmethod
    def _context_from_memory_record(record: MemoryRecord | None) -> SessionContext:
        if record is None:
            return SessionContext()
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        return SessionContext(
            session_id=record.session_id,
            scope=record.scope,
            platform=record.platform,
            user_id=record.subject.id if record.subject.kind == "user" else "",
            user_name=record.subject.name if record.subject.kind == "user" else "",
            group_id=record.group_id,
            bot_id=clean_text(record.owner_bot_id or metadata.get("owner_bot_id"), 120),
            persona_id=clean_text(metadata.get("persona_id"), 96),
            subject_person_id=record.subject_person_id,
            identity_assurance=record.identity_assurance,
            message_id=record.message_id,
        )

    def _snapshot_context(self, ctx: SessionContext) -> SessionContext:
        return SessionContext(
            session_id=ctx.session_id,
            scope=ctx.scope,
            platform=ctx.platform,
            user_id=ctx.user_id,
            user_name=ctx.user_name,
            group_id=ctx.group_id,
            group_name=ctx.group_name,
            bot_id=ctx.bot_id,
            persona_id=ctx.persona_id,
            subject_person_id=ctx.subject_person_id,
            identity_assurance=ctx.identity_assurance,
            message_id=ctx.message_id,
            message_text=ctx.message_text,
            strict_session_only=ctx.strict_session_only,
            preferred_address=ctx.preferred_address,
            preferred_address_locked=ctx.preferred_address_locked,
        )

    def _bot_entity(self, ctx: SessionContext | None = None) -> EntityRef:
        bot_id = clean_text(getattr(ctx, "bot_id", "") if ctx else "", 120)
        return EntityRef.bot_self(bot_id=bot_id)

    def _bot_subject_id(self, ctx: SessionContext | None = None) -> str:
        return self._bot_entity(ctx).id

    async def _summary_provider_attempts(self, ctx: SessionContext) -> list[dict[str, Any]]:
        """Resolve summary providers with private/group-specific overrides.

        The original ``provider_id``/``fallback_provider_id`` pair remains a
        shared compatibility fallback.  A scene-specific pair takes
        precedence when configured, while the generic pair is still tried
        before falling back to the provider currently active for the session.
        This keeps existing installations working and lets private and group
        timelines use independent models.
        """
        scope = clean_text(getattr(ctx, "scope", ""), 40).lower()
        scene = "group" if scope == "group" else "private" if scope == "private" else ""
        if not scene:
            return await self._provider_attempts(
                ctx,
                prefix="memory_summary",
                provider_key="provider_id",
                fallback_provider_key="fallback_provider_id",
                include_current=True,
            )

        # Resolve scene-specific providers first, then preserve the legacy
        # generic pair as a second chance. The helper de-duplicates provider
        # IDs/objects so equal scene and generic settings are only called once.
        return await self._provider_attempts(
            ctx,
            prefix="memory_summary",
            provider_key=f"{scene}_provider_id",
            fallback_provider_key=f"{scene}_fallback_provider_id",
            include_current=True,
            compatibility_provider_key="provider_id",
            compatibility_fallback_provider_key="fallback_provider_id",
        )

    async def _provider_attempts(
        self,
        ctx: SessionContext,
        *,
        prefix: str,
        provider_key: str,
        fallback_provider_key: str,
        include_current: bool,
        compatibility_provider_key: str = "",
        compatibility_fallback_provider_key: str = "",
    ) -> list[dict[str, Any]]:
        attempts: list[dict[str, Any]] = []
        seen: set[str] = set()
        seen_provider_objects: set[int] = set()
        configured: list[tuple[str, str]] = []
        primary_id = clean_text(self.config.get(f"{prefix}.{provider_key}", ""), 120)
        fallback_id = clean_text(self.config.get(f"{prefix}.{fallback_provider_key}", ""), 120)
        compatibility_primary_id = clean_text(
            self.config.get(f"{prefix}.{compatibility_provider_key}", ""),
            120,
        ) if compatibility_provider_key else ""
        compatibility_fallback_id = clean_text(
            self.config.get(f"{prefix}.{compatibility_fallback_provider_key}", ""),
            120,
        ) if compatibility_fallback_provider_key else ""
        # Keep each scene's primary/fallback together, then use the legacy
        # generic pair. This makes a dedicated fallback meaningful while
        # preserving old configurations during gradual migration.
        if primary_id:
            configured.append(("primary" if not compatibility_provider_key else "scene_primary", primary_id))
        if fallback_id:
            configured.append(("fallback" if not compatibility_provider_key else "scene_fallback", fallback_id))
        if compatibility_primary_id:
            configured.append(("primary", compatibility_primary_id))
        if compatibility_fallback_id:
            configured.append(("fallback", compatibility_fallback_id))
        for source, provider_id in configured:
            if not provider_id:
                continue
            provider = await self._provider_by_id(provider_id, ctx, source)
            if provider is None:
                continue
            runtime_id = self._provider_runtime_id(provider, fallback_type=False)
            identity_ids = {item for item in (provider_id, runtime_id) if item}
            if id(provider) in seen_provider_objects or identity_ids.intersection(seen):
                continue
            seen.update(identity_ids)
            seen_provider_objects.add(id(provider))
            attempts.append(
                {
                    "source": source,
                    "provider_id": provider_id,
                    "provider": provider,
                }
            )

        if not include_current:
            return attempts
        current = await self._current_provider(ctx)
        if current is not None:
            current_id = self._provider_runtime_id(current, fallback_type=False)
            if id(current) not in seen_provider_objects and (not current_id or current_id not in seen):
                if current_id:
                    seen.add(current_id)
                seen_provider_objects.add(id(current))
                attempts.append(
                    {
                        "source": "current_session",
                        "provider_id": current_id,
                        "provider": current,
                    }
                )
        if not fallback_id and not compatibility_fallback_id:
            for host_fallback_id in self._host_fallback_provider_ids(ctx):
                if host_fallback_id in seen:
                    continue
                provider = await self._provider_by_id(host_fallback_id, ctx, "host_fallback")
                if provider is None:
                    continue
                runtime_id = self._provider_runtime_id(provider, fallback_type=False)
                identity_ids = {item for item in (host_fallback_id, runtime_id) if item}
                if id(provider) in seen_provider_objects or identity_ids.intersection(seen):
                    continue
                seen.update(identity_ids)
                seen_provider_objects.add(id(provider))
                attempts.append(
                    {
                        "source": "host_fallback",
                        "provider_id": host_fallback_id,
                        "provider": provider,
                    }
                )
        return attempts

    def _host_fallback_provider_ids(self, ctx: SessionContext, *, limit: int = 8) -> list[str]:
        """Read AstrBot's configured global chat fallback provider chain."""
        context = getattr(self, "context", None)
        getter = getattr(context, "get_config", None)
        if not callable(getter):
            return []
        cfg = None
        session_id = clean_text(getattr(ctx, "session_id", ""), 200)
        if session_id:
            try:
                cfg = getter(umo=session_id)
            except TypeError:
                cfg = None
            except Exception:
                cfg = None
        if cfg is None:
            try:
                cfg = getter()
            except Exception:
                return []
        if not isinstance(cfg, dict) and not hasattr(cfg, "get"):
            return []

        def _nested_get(root: Any, *keys: str) -> Any:
            cursor = root
            for key in keys:
                if cursor is None:
                    return None
                if isinstance(cursor, dict) or hasattr(cursor, "get"):
                    cursor = cursor.get(key)
                else:
                    cursor = getattr(cursor, key, None)
            return cursor

        candidate_lists = (
            _nested_get(cfg, "agent", "config", "model", "fallback_provider_ids"),
            _nested_get(cfg, "agent", "fallback_provider_ids"),
            _nested_get(cfg, "agent_runner", "config", "model", "fallback_provider_ids"),
            _nested_get(cfg, "agent_runner", "fallback_provider_ids"),
            _nested_get(cfg, "provider_settings", "fallback_provider_ids"),
            _nested_get(cfg, "provider_settings", "fallback_chat_providers"),
            _nested_get(cfg, "fallback_provider_ids"),
            _nested_get(cfg, "fallback_chat_providers"),
        )
        result: list[str] = []
        for raw_list in candidate_lists:
            if not isinstance(raw_list, (list, tuple)):
                continue
            for item in raw_list:
                provider_id = clean_text(item, 120)
                if provider_id and provider_id not in result:
                    result.append(provider_id)
                    if len(result) >= limit:
                        return result
            if result:
                return result
        return result

    async def _summary_provider(self, ctx: SessionContext) -> Any:
        attempts = await self._summary_provider_attempts(ctx)
        return attempts[0]["provider"] if attempts else None

    async def _provider_by_id(self, provider_id: str, ctx: SessionContext, source: str) -> Any:
        provider_id = clean_text(provider_id, 120)
        if not provider_id or self.context is None:
            return None
        provider = await self._safe_get_provider_by_id(
            provider_id,
            list_getters=("get_all_providers",),
            manager_list_attrs=("provider_insts", "providers"),
            id_getters=("get_provider_by_id",),
            log_label="总结模型提供商",
        )
        if provider is not None:
            return provider
        warned = getattr(self, "_summary_provider_warned", None)
        if not isinstance(warned, set):
            warned = set()
            self._summary_provider_warned = warned
        warn_key = f"{source}:{provider_id}"
        if warn_key not in warned:
            warned.add(warn_key)
            logger.warning(
                "[MemoryCompanion] 总结模型提供商不可用: source=%s provider_id=%s session=%s",
                source,
                provider_id,
                ctx.session_id,
            )
        return None

    async def _current_provider(self, ctx: SessionContext) -> Any:
        if self.context is None:
            return None
        provider_getter = getattr(self.context, "get_using_provider", None)
        if not callable(provider_getter):
            return None
        try:
            return await maybe_await(provider_getter(ctx.session_id))
        except Exception as exc:
            logger.warning("[MemoryCompanion] 获取当前会话 Provider 失败: session=%s error=%s", ctx.session_id, exc)
            return None
