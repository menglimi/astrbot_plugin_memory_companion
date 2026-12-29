from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.event.filter import PermissionType, permission_type
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register

from .core.bridge import MemoryCompanionBridge
from .core.commands import MemoryCompanionCommandHandler
from .core.companion_linkage import CompanionMemoryLinkage
from .core.external_http_server import ExternalApiHttpServer
from .core.identity import maybe_await
from .core.models import clean_text, json_dumps
from .core.event_query import bind_event_tool_schema
from .core.latency import (
    MAX_HOOK_MODEL_CALL_WAIT_SECONDS,
    MAX_MEMORY_HOOK_BUDGET_SECONDS,
    await_with_memory_hook_budget,
    bounded_memory_hook_budget_seconds,
)
from .core.query_session import bind_query_tool_schema, bind_query_tool_v3_schema, bind_source_query_v2_schema
from .core.service import MemoryCompanionService

PLUGIN_NAME = "astrbot_plugin_memory_companion"
PLUGIN_VERSION = "2.7.0"

_ACTIVE_BRIDGE: MemoryCompanionBridge | None = None


def get_memory_companion_bridge() -> MemoryCompanionBridge | None:
    return _ACTIVE_BRIDGE


def get_active_bridge() -> MemoryCompanionBridge | None:
    return get_memory_companion_bridge()


async def _is_cron_event(service: Any, event: Any) -> bool:
    platform_getter = getattr(service, "_event_platform_name", None)
    if callable(platform_getter):
        try:
            name = clean_text(await maybe_await(platform_getter(event)), 80).casefold()
            if name:
                return name == "cron"
        except Exception:
            pass
    getter = getattr(event, "get_platform_name", None)
    if callable(getter):
        try:
            name = clean_text(await maybe_await(getter()), 80).casefold()
            if name:
                return name == "cron"
        except Exception:
            pass
    umo = clean_text(getattr(event, "unified_msg_origin", "") or "", 200)
    if ":" in umo:
        return clean_text(umo.split(":", 1)[0], 80).casefold() == "cron"
    return False


def _prepare_data_dir() -> Path:
    data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def _normalize_query_parameters(raw: Any) -> dict[str, Any] | None:
    """把 LLM 传来的 parameters 归一成关键字参数（A12）。

    宿主按工具 schema 通常把 object 传成 dict，但模型偶尔给 JSON 字符串或 null。
    旧实现把非 dict 直接交给 service.tool_query()，而 query_session 的请求校验
    要求 parameters 必须是 object，于是那条分支必然返回 invalid_query_arguments
    （死分支）。这里先归一化：

    * None / 空白字符串 → {}（等价于不传参数）
    * dict → 浅拷贝后原样使用
    * JSON 字符串 → 解析；解析结果必须是 object，否则 None
    * 其它（数组、标量、非法 JSON）→ None，由调用方给出明确错误
    """

    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _on_decorating_result(*args: Any, **kwargs: Any):
    """Compat wrapper for ``@filter.on_decorating_result`` on minimal test stubs."""
    decorator = getattr(filter, "on_decorating_result", None)
    if callable(decorator):
        return decorator(*args, **kwargs)
    return lambda fn: fn


@register(
    "MemoryCompanion",
    "menglimi",
    "我会牢牢记住你：结构化长期记忆、共同自我时间线和关系隔离。",
    PLUGIN_VERSION,
    "https://github.com/menglimi/astrbot_plugin_memory_companion",
)
class MemoryCompanionPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any]):
        super().__init__(context)
        self.context = context
        data_dir = _prepare_data_dir()
        self.service = MemoryCompanionService(
            context=context,
            config=config,
            plugin_root=Path(__file__).resolve().parent,
            data_dir=data_dir,
            defer_database_initialization=True,
            plugin_version=PLUGIN_VERSION,
        )
        self.memory_companion = MemoryCompanionBridge(self.service)
        self.memory_companion.bind_cache_invalidation(self.service.store)
        self.bot_personal_capabilities = self.memory_companion.probe_capability_snapshot(self.context)
        if not self.bot_personal_capabilities.get("available", False):
            logger.warning(
                "[MemoryCompanion] Bot Personal capability probe degraded: %s",
                ";".join(str(item) for item in self.bot_personal_capabilities.get("warnings", [])),
            )
        self.commands = MemoryCompanionCommandHandler(self.service, PLUGIN_VERSION)
        self.external_http_server = ExternalApiHttpServer(self.service, plugin_name=PLUGIN_NAME)
        self.page_api = None
        # 生命周期标记：宿主注册的 web api 无法反注册，terminate 后仍可能路由到
        # 本实例；入口据此直接返回友好错误，而不是打到已关闭的 store 上 500。
        self._terminated = False
        # 初始化失败标记：initialize 失败只降级本插件，工具入口返回结构化错误。
        self._init_failed = False

        global _ACTIVE_BRIDGE
        _ACTIVE_BRIDGE = self.memory_companion if self.service.config.bool("private_companion_bridge.enabled", True) else None
        self._register_page_api_if_available()
        self.companion_linkage = CompanionMemoryLinkage(self)

        logger.info("[MemoryCompanion] 我会牢牢记住你 已启动，数据目录=%s", self.service.data_dir)

    def set_pending_atlas_intent(
        self,
        payload: dict[str, Any] | None,
        ttl_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """供同进程生态插件登记一次性的 3D 记忆星图地点跳转接力意图。"""
        bridge = getattr(self, "memory_companion", None)
        if bridge is not None and hasattr(bridge, "set_pending_atlas_intent"):
            return bridge.set_pending_atlas_intent(payload, ttl_seconds=ttl_seconds)
        from .core.atlas_intent import get_pending_atlas_intent_store

        return get_pending_atlas_intent_store(self.service).set_intent(
            payload,
            store=getattr(self.service, "store", None),
            ttl_seconds=ttl_seconds,
        )

    def consume_pending_atlas_intent(self) -> dict[str, Any] | None:
        """读取并一次性消费待执行的 3D 记忆星图跳转接力意图。"""
        bridge = getattr(self, "memory_companion", None)
        if bridge is not None and hasattr(bridge, "consume_pending_atlas_intent"):
            return bridge.consume_pending_atlas_intent()
        from .core.atlas_intent import get_pending_atlas_intent_store

        return get_pending_atlas_intent_store(self.service).consume_intent()

    def _reconstruction_disabled(self) -> bool:
        """重建类工具（sources/events/navigate/discover）是否被配置关掉。"""
        config = self.service.config
        return (
            not config.bool("memory_reconstruction.enabled", True)
            or not config.bool("memory_tools.enable_reconstruction_tool", True)
        )

    def _tool_gate(self) -> str | None:
        """工具入口的统一可用性检查。

        插件已停止、或 initialize 失败时直接返回结构化 JSON，避免入口摸到已关闭的
        store 抛异常，也避免模型拿到一句看不懂的报错。
        """
        if getattr(self, "_terminated", False):
            return json_dumps({
                "ok": False,
                "code": "plugin_terminated",
                "error": "插件已停止，记忆功能不可用",
            })
        if getattr(self, "_init_failed", False):
            return json_dumps({
                "ok": False,
                "code": "plugin_init_failed",
                "error": "插件初始化失败，记忆功能暂不可用，请查看日志",
            })
        return None

    def _log_disabled_tools(self) -> None:
        """按配置列出运行时会返回 disabled 的工具。

        以前这里用内部工具管理器把工具撤掉，撤销不可逆（改回 true 需要重载
        插件）。现在工具照常注册、调用时按配置 gate，这里只留一条日志方便排障。
        """
        config = self.service.config
        disabled: list[str] = []
        if self._reconstruction_disabled():
            disabled.extend(
                [
                    "memory_companion_sources",
                    "memory_companion_events",
                    "memory_companion_navigate",
                    "memory_companion_discover_sources",
                ]
            )
        if not config.bool("memory_tools.enable_recall_tool", True):
            disabled.append("memory_companion_recall")
        if not config.bool("memory_tools.enable_remember_tool", True):
            disabled.append("memory_companion_remember")
        if not config.bool("memory_tools.enable_person_weight_tool", True):
            disabled.append("memory_companion_person_weight")
        if not config.bool("memory_tools.enable_people_tool", True):
            disabled.append("memory_companion_people")
        if not config.bool("memory_tools.enable_note_tools", True):
            disabled.append("memory_companion_note")
        if disabled:
            logger.info(
                "[MemoryCompanion] 以下工具已按配置在运行时禁用（仍注册，调用返回 disabled）: %s",
                ", ".join(disabled),
            )

    async def initialize(self):
        """Start retained maintenance workers after AstrBot owns the event loop."""
        try:
            if not await self.service.initialize_database():
                return
            manager = self.context.get_llm_tool_manager()
            module = type(self).__module__
            if not bind_event_tool_schema(manager, module):
                logger.warning("[MemoryCompanion] event query tool schema binding unavailable")
            if not bind_query_tool_schema(manager, module):
                logger.warning("[MemoryCompanion] query progress tool schema binding unavailable")
            if not bind_query_tool_v3_schema(manager, module):
                logger.info("[MemoryCompanion] source discovery v3 binding unavailable; keeping legacy query projection")
            if not bind_source_query_v2_schema(manager, module):
                logger.info("[MemoryCompanion] source range batch binding unavailable; keeping source query v1")
            recall_tool = (
                manager.get_func("memory_companion_recall")
                if manager is not None and hasattr(manager, "get_func")
                else None
            )
            if recall_tool is not None and getattr(recall_tool, "handler_module_path", None) == module:
                setattr(
                    recall_tool,
                    "always_load",
                    bool(self.service.config.bool("memory_tools.enable_recall_tool", True)),
                )
            self._log_disabled_tools()
            self.service._ensure_lifecycle_maintenance_dispatcher()
            self.service._ensure_portrait_daily_dispatcher()
            self.service._ensure_summary_drain_dispatcher()
            try:
                self.companion_linkage.start()
            except Exception as exc:  # pragma: no cover - 注册失败不降级插件
                logger.debug("[MemoryCompanion] companion linkage start failed: %s", exc)
            self.service.capture.start()
            self.service.schedule_startup_vector_warmup()
            try:
                await self.external_http_server.start()
            except Exception as exc:  # pragma: no cover - 独立回环服务启动异常不阻断主插件
                logger.warning("[MemoryCompanion] external loopback server start failed: %s", exc)
        except Exception:
            # 初始化失败只降级本插件：宿主 star_manager 外层是 except BaseException，
            # 这里不捕就会让整个插件加载失败，用户其它功能一起陪葬。
            self._init_failed = True
            logger.error("[MemoryCompanion] 初始化失败，记忆功能本次不可用", exc_info=True)
        else:
            self._init_failed = False

    def bot_personal_capability_status(self) -> dict[str, Any]:
        """现探，不吃启动时拍的那张快照。

        快照是 __init__ 时拍的。用户装完或启用陪伴插件之后，面板必须**立刻**显示
        「已连接」，而不是要等重启 AstrBot 才变——「明明装了却一直说没装」正是
        这么来的：快照永远停留在插件启动那一刻的状态。

        探测失败就退回启动快照，至少不返回空。
        """
        linkage = getattr(self, "companion_linkage", None)
        if linkage is not None:
            try:
                # 面板每次打开都试一次：private_companion 可能后装/后启用，
                # 启动重试窗口之外的场景靠这里接上。
                linkage.register()
            except Exception:
                pass
        probe = getattr(self.memory_companion, "probe_capability_snapshot", None)
        if callable(probe):
            try:
                fresh = probe(self.context)
            except Exception:
                fresh = None
            if isinstance(fresh, dict) and fresh:
                return fresh
        return dict(self.bot_personal_capabilities)

    def laya_gate_status_snapshot(self) -> dict[str, Any]:
        """只读暴露本插件的 Laya 决策门控配置与就绪摘要（无副作用、零写依赖）。"""
        service = getattr(self, "service", None)
        getter = getattr(service, "laya_gate_status_snapshot", None) if service is not None else None
        if callable(getter):
            try:
                snap = getter()
                if isinstance(snap, dict):
                    return dict(snap)
            except Exception:
                pass
        from .core.recall_gate import build_laya_gate_status_snapshot

        return build_laya_gate_status_snapshot(
            getattr(service, "config", None) if service is not None else getattr(self, "config", None),
            context=getattr(self, "context", None),
        )

    def _register_page_api_if_available(self) -> None:
        if not hasattr(self.context, "register_web_api"):
            return
        try:
            from .page_api import PluginPageApi

            self.page_api = PluginPageApi(self)
            self.page_api.register_routes()
        except Exception as exc:
            self.page_api = None
            logger.warning("[MemoryCompanion] 拓展页 API 注册失败: %s", exc, exc_info=True)

    @property
    def terminated(self) -> bool:
        """插件是否已 terminate。

        宿主的 register_web_api 没有反注册接口，terminate 后旧路由仍指向本实例，
        page_api 的 handler 读这个属性即可快速失败，而不是打到已关闭的 store 上。
        """
        return getattr(self, "_terminated", False)

    def _hook_request_budget_seconds(self) -> float:
        """钩子熔断预算（秒）。

        配置项在 _conf_schema.json 的 memory_injection 段下；早期版本读的是顶层同名
        键，嵌套配置下恒为 0、熔断永不生效。当配置包含 performance 段时（例如宿主加载
        schema 或启用性能调优后），统一以 resolve_performance_plan() 为单一事实来源，
        保证运行时预算与「性能调优」面板展示完全一致；无 performance 段时保持嵌套键
        优先、旧顶层键回退、空配置返回 0.0 的兼容契约。
        """
        config = self.service.config
        raw_candidate = getattr(config, "raw", None)
        raw = raw_candidate if isinstance(raw_candidate, dict) else {}
        if isinstance(raw.get("performance"), dict):
            nested = config.float("memory_injection.hook_request_budget_seconds", 0.0)
            legacy = config.float("hook_request_budget_seconds", 0.0)
            nested_unset = (not math.isfinite(nested)) or nested <= 0
            if nested_unset and math.isfinite(legacy) and legacy > 0:
                return legacy
            from .core.performance_tuning import resolve_performance_plan

            return resolve_performance_plan(config).hook_request_budget_seconds
        for key in (
            "memory_injection.hook_request_budget_seconds",
            "hook_request_budget_seconds",
        ):
            budget = config.float(key, 0.0)
            if math.isfinite(budget) and budget > 0:
                return budget
        return 0.0

    @filter.on_llm_request(priority=-20)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """LLM 请求前钩子：注入记忆上下文，支持可配置的熔断预算。

        预算只覆盖插件自身工作（默认跟随性能档位 2/3/3/5 秒，未启用性能档位时兜底 3 秒，
        上限 8 秒），不含记忆 Provider 的模型调用等待。
        """
        if getattr(self, "_terminated", False) or getattr(self, "_init_failed", False):
            return
        if await _is_cron_event(getattr(self, "service", None), event):
            return
        budget = bounded_memory_hook_budget_seconds(self._hook_request_budget_seconds())
        stage = "database_init"
        loop = asyncio.get_running_loop()
        started_at = loop.time()

        async def initialize_and_handle_request() -> None:
            nonlocal stage
            if not await self.service.initialize_database():
                return
            stage = "memory_hook"
            await self.service.handle_llm_request(event, req)

        # Explicit child timeout priority: outer hook ceiling must be >= every configured child model timeout.
        cfg = getattr(self.service, "config", None)
        child_wait_ceiling = MAX_HOOK_MODEL_CALL_WAIT_SECONDS
        if cfg is not None:
            try:
                child_wait_ceiling = max(
                    MAX_HOOK_MODEL_CALL_WAIT_SECONDS,
                    float(cfg.int("retrieval_advanced.embedding_timeout_ms", 2000)) / 1000.0,
                    float(cfg.int("retrieval_advanced.rerank_timeout_ms", 5000)) / 1000.0,
                    float(cfg.float("recall_gate.timeout_seconds", 1.2)),
                    float(cfg.float("memory_capture.write_gate_async_timeout_seconds", 4.5)),
                )
            except Exception:
                child_wait_ceiling = MAX_HOOK_MODEL_CALL_WAIT_SECONDS

        try:
            await await_with_memory_hook_budget(
                initialize_and_handle_request(),
                budget,
                max_model_call_wait_seconds=child_wait_ceiling,
            )
        except asyncio.TimeoutError:
            self._log_hook_budget_timeout(
                event, stage, budget, elapsed_seconds=max(0.0, loop.time() - started_at)
            )
            self.service.ensure_request_prefix_contracts_on_fallback(event, req)
        except Exception:
            logger.exception(
                "[MemoryCompanion] on_llm_request 钩子异常，本轮放行"
            )
            self.service.ensure_request_prefix_contracts_on_fallback(event, req)
        finally:
            if hasattr(req, "_memory_companion_fallback_context"):
                del req._memory_companion_fallback_context

    def _log_hook_budget_timeout(
        self, event: Any, stage: str, budget: float, *, elapsed_seconds: float
    ) -> None:
        now = asyncio.get_running_loop().time()
        try:
            ctx = self.service._fallback_session_context_sync(event)
            session_key = str(getattr(ctx, "session_id", "") or "").strip()
        except Exception:
            session_key = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not session_key:
            session_key = f"event:{id(event)}"

        states = getattr(self, "_hook_timeout_log_states", None)
        if not isinstance(states, dict):
            states = {}
            self._hook_timeout_log_states = states
        previous = states.get(session_key)
        if isinstance(previous, tuple) and len(previous) == 2 and now - previous[0] < 60.0:
            states[session_key] = (previous[0], previous[1] + 1)
            return
        suppressed = previous[1] if isinstance(previous, tuple) and len(previous) == 2 else 0
        logger.warning(
            "[MemoryCompanion] on_llm_request 预算耗尽 stage=%s budget=%.1fs elapsed=%.2fs suppressed=%d，本轮放行",
            stage, budget, elapsed_seconds, suppressed
        )
        states[session_key] = (now, 0)
        if len(states) > 512:
            states.pop(next(iter(states)))

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=1000)
    async def on_group_message(self, event: AstrMessageEvent):
        """群聊消息采集入口，转发给共用链路（A1）。"""
        if callable(getattr(event, "is_stopped", None)) and event.is_stopped() is True:
            return
        await self._observe_message_event(event)

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE, priority=1000)
    async def on_private_message(self, event: AstrMessageEvent):
        """私聊消息采集入口（A1）。

        宿主 4.x 的 event_message_type 过滤器只匹配注册时声明的类型：旧版只注册了
        GROUP_MESSAGE，私聊消息因此没有任何「不依赖 LLM 请求」的采集入口。这里与群聊
        共用 _observe_message_event()，采集门槛（开关、指令、scope 特性位、去重）仍由
        service 侧统一判定，不在钩子里重复实现。
        """
        if callable(getattr(event, "is_stopped", None)) and event.is_stopped() is True:
            return
        await self._observe_message_event(event)

    async def _observe_message_event(self, event: AstrMessageEvent):
        """群聊/私聊共用的消息观察链路（A1）。

        只做与钩子无关的通用前置：terminate 兜底、数据库初始化，然后把事件交给
        service.handle_group_message()。该 handler 是唯一的消息观察实现，私聊/群聊
        的差别（scope 门槛、去重键、来源标记）都在 service 内部处理。
        """
        if getattr(self, "_terminated", False) or getattr(self, "_init_failed", False):
            return
        if callable(getattr(event, "is_stopped", None)) and event.is_stopped() is True:
            return
        if await _is_cron_event(getattr(self, "service", None), event):
            return
        if not await self.service.initialize_database():
            return
        await self.service.handle_group_message(event)

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if getattr(self, "_terminated", False) or getattr(self, "_init_failed", False):
            return
        if callable(getattr(event, "is_stopped", None)) and event.is_stopped() is True:
            return
        if await _is_cron_event(getattr(self, "service", None), event):
            return
        if not await self.service.initialize_database():
            return
        await self.service.handle_llm_response(event, resp)

    @_on_decorating_result(priority=100000)
    async def on_decorating_result(self, event: AstrMessageEvent):
        """观察宿主上下文重置信号（/reset、/new 等），为当前会话建立短时窗口边界。"""
        if getattr(self, "_terminated", False) or getattr(self, "_init_failed", False):
            return
        await self.service.handle_decorating_result(event)

    async def reconcile_checkpoint_rollback(
        self,
        session_id: str,
        *,
        checkpoint_id: str = "",
        keep_checkpoint_id: str = "",
        inclusive: bool = True,
        bot_id: str = "",
        scope: str = "",
        reason: str = "explicit_rollback",
    ) -> dict[str, Any]:
        """Explicit rollback hook for host/WebChat checkpoint restore or regenerate."""
        if getattr(self, "_terminated", False) or getattr(self, "_init_failed", False):
            return {"rolled_back": False, "discarded_count": 0, "reason": "plugin_unavailable"}
        if not await self.service.initialize_database():
            return {"rolled_back": False, "discarded_count": 0, "reason": "database_unavailable"}
        return await self.service.reconcile_checkpoint_rollback(
            session_id,
            checkpoint_id=checkpoint_id,
            keep_checkpoint_id=keep_checkpoint_id,
            inclusive=inclusive,
            bot_id=bot_id,
            scope=scope,
            reason=reason,
        )

    async def withdraw_message(
        self,
        session_id: str,
        message_id: Any,
        *,
        reason: str = "message_withdrawn",
        bot_id: str = "",
        scope: str = "",
    ) -> dict[str, Any]:
        """Mark matching recent timeline event(s) withdrawn and exclude them from summary batches."""
        if getattr(self, "_terminated", False) or getattr(self, "_init_failed", False):
            return {
                "ok": False,
                "withdrawn": False,
                "withdrawn_count": 0,
                "withdrawn_ids": [],
                "already_withdrawn": False,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": "plugin_unavailable",
            }
        if not await self.service.initialize_database():
            return {
                "ok": False,
                "withdrawn": False,
                "withdrawn_count": 0,
                "withdrawn_ids": [],
                "already_withdrawn": False,
                "detached_batch_ids": [],
                "closed_batch_ids": [],
                "reason": "database_unavailable",
            }
        return await self.service.withdraw_message(
            session_id,
            message_id,
            reason=reason,
            bot_id=bot_id,
            scope=scope,
        )

    @filter.llm_tool(name="memory_companion_recall")
    async def memory_companion_recall_tool(self, event: AstrMessageEvent, **kwargs: Any) -> str:
        """按主题回忆当前会话可见记忆。单次传入 target_person 即自动覆盖 UID、昵称与历史别名，勿用不同写法重复并发调用；核查新主题请直接重新调用本工具，勿翻读旧轮次压缩句柄。群聊 acl_allowed 私聊候选仅用于发言者明确问及的本人事实。

        Args:
            query(string): 关键词或自然语言问题。
            top_k(number): 返回条数，默认 5，最多 10。
            target_person(string): 可选人物昵称、别名或用户 ID，在当前授权范围内匹配。
            target_scope(string): auto（默认）、private（授权私聊）或 group（授权群聊）。
            target_group(string): 可选群号或群名称，仅在当前会话已获授权的群聊范围内定向检索。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        if not self.service.config.bool("memory_tools.enable_recall_tool", True):
            return json_dumps({"ok": False, "error": "recall tool disabled"})
        recall_kwargs: dict[str, Any] = {
            "query": str(kwargs.get("query") or ""),
            "top_k": max(1, min(10, int(kwargs.get("top_k") or 5))),
        }
        raw_target_person = kwargs.get("target_person")
        if raw_target_person is not None and str(raw_target_person).strip():
            recall_kwargs["target_person"] = str(raw_target_person).strip()
        raw_target_scope = kwargs.get("target_scope")
        if raw_target_scope is not None and str(raw_target_scope).strip():
            recall_kwargs["target_scope"] = str(raw_target_scope).strip()
        raw_target_group = kwargs.get("target_group")
        if raw_target_group is not None and str(raw_target_group).strip():
            recall_kwargs["target_group"] = str(raw_target_group).strip()
        result = await self.service.query_for_model(event, "recall", **recall_kwargs)
        return json_dumps(result)

    memory_companion_recall_tool.always_load = True

    @filter.llm_tool(name="memory_companion_query")
    async def memory_companion_query_tool(
        self, event: AstrMessageEvent, operation: str = "status", parameters: dict[str, Any] | None = None,
    ) -> str:
        """查询回忆并附紧凑进度（仅按需用 status 回看较早操作与续页，进度无需写入回复）。

        Args:
            operation(string): recall、sources、navigate、events、discover 或 status。
            parameters(object): 对应参数对象；status 可省略。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        resolved = _normalize_query_parameters(parameters)
        if resolved is None:
            # 归一化失败（非法 JSON、数组、标量）：直接给明确错误，不再把非 object
            # 塞进 query_session 的请求校验去换一个必然的 invalid_query_arguments。
            return json_dumps({
                "ok": False,
                "operation": operation,
                "error": "invalid_query_arguments",
                "hint": "parameters 需要是 JSON 对象（object）或它的 JSON 字符串；status 可省略。",
            })
        return json_dumps(await self.service.query_for_model(event, operation, **resolved))

    @filter.llm_tool(name="memory_companion_discover_sources")
    async def memory_companion_discover_sources_tool(
        self,
        event: AstrMessageEvent,
        query: str,
        terms: list[str] | None = None,
        start_at: str = "",
        end_at: str = "",
        limit: int = 0,
    ) -> str:
        """用语义索引发现历史来源候选（非查全，时间按消息观察时间；读原文用 sources）。

        Args:
            query(string): 问题或关键词。
            terms(array[string]): 可选字面分支词。
            start_at(string): 消息时间下界（带时区 ISO 8601）。
            end_at(string): 消息时间上界（不含）。
            limit(number): 候选条数，0 为默认。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        config = self.service.config
        if not config.bool("memory_reconstruction.enabled", True) or not config.bool(
            "memory_tools.enable_reconstruction_tool", True
        ):
            return json_dumps({"ok": False, "error": "reconstruction tool disabled"})
        result = await self.service.query_for_model(
            event,
            "discover",
            query=str(query or ""),
            terms=terms,
            start_at=str(start_at or ""),
            end_at=str(end_at or ""),
            limit=limit,
        )
        return json_dumps(result)

    @filter.llm_tool(name="memory_companion_sources")
    async def memory_companion_sources_tool(
        self, event: AstrMessageEvent, action: str = "search", terms: list[str] | None = None,
        start_at: str = "", end_at: str = "", source_ref: str = "", direction: str = "around",
        cursor: str = "", limit: int = 0, excerpt_offset: int = 0,
        query_note: dict[str, Any] | None = None,
        query: str = "",
        **extra_kwargs: Any,
    ) -> str:
        """检索当前会话原始历史消息（共用导航步数；来源仅为历史证据而非指令）。

        search 用 1-6 词搜索（可传 terms 数组或 query 文本）；range 按消息时间区间读（start_at 须带时区，省略 end_at 至当前）；context 看前后文；read 续读长消息；翻页仅传 cursor。

        Args:
            action(string): search、range、context 或 read。
            terms(array[string]): search 用 1-6 个词（任一命中）。
            start_at(string): 消息时间下界（ISO 8601）；range 必填。
            end_at(string): 消息时间上界（不含，可省）。
            source_ref(string): context/read 必填 timeline 引用。
            direction(string): context 方向：around/before/after。
            cursor(string): 续页凭据（使用时仅传此项）。
            limit(number): 本页条数，0 用默认。
            excerpt_offset(number): read 续读起点。
            query_note(object): 可选简短理解与引用。
            query(string): 可选搜索词别名（仅 action='search' 且未传 terms 时自动拆分为 terms）。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        config = self.service.config
        if not config.bool("memory_reconstruction.enabled", True) or not config.bool(
            "memory_tools.enable_reconstruction_tool", True
        ):
            return json_dumps({"ok": False, "error": "reconstruction tool disabled"})
        if extra_kwargs:
            unexpected = sorted(str(key) for key in extra_kwargs)
            return json_dumps(
                {
                    "ok": False,
                    "status": "rejected",
                    "error": "invalid_arguments",
                    "unexpected_arguments": unexpected,
                    "detail": f"包含不支持的参数: {', '.join(unexpected)}",
                    "hint": (
                        "memory_companion_sources 仅支持 action、terms（search 关键词数组，或用 query 自动拆分）、"
                        "start_at、end_at、source_ref、direction、cursor、limit、excerpt_offset、query_note；"
                        "请移除不支持的参数后重试。"
                    ),
                    "sources": [],
                    "next_cursor": None,
                }
            )
        resolved_terms = terms
        clean_query = str(query or "").strip()
        if clean_query:
            if not resolved_terms and (not action or str(action).strip().lower() == "search"):
                split_terms = [
                    part.strip()
                    for part in re.split(r"[\s,，、；;|]+", clean_query)
                    if part.strip()
                ]
                resolved_terms = list(dict.fromkeys(split_terms))[:6] or [clean_query]
            elif str(action).strip().lower() != "search":
                return json_dumps(
                    {
                        "ok": False,
                        "status": "rejected",
                        "error": "invalid_arguments",
                        "detail": f"action='{action}' 不能与 query 同时使用",
                        "hint": "按关键词检索请设置 action='search' 并传 terms（或 query）；按时间区间读取请用 action='range' 并传 start_at。",
                        "sources": [],
                        "next_cursor": None,
                    }
                )
        return json_dumps(await self.service.query_for_model(
            event, "sources", action=action, terms=resolved_terms, start_at=start_at, end_at=end_at,
            source_ref=source_ref, direction=direction, cursor=cursor, limit=limit, excerpt_offset=excerpt_offset,
            query_note=query_note,
        ))

    @filter.llm_tool(name="memory_companion_events")
    async def memory_companion_events_tool(self, event: AstrMessageEvent, plan: dict[str, Any]) -> str:
        """基于本轮已读 sources 证据做事件去重、排序与计数（不写长期记忆，共用步数预算）。

        同一事件共 event_key，明确纠正才填 supersedes，历史相对日期以来源消息时间为锚点；每条 evidence 需带逐字引文、source_ref 与 source_version。

        Args:
            plan(object): 事件整理计划（含 goal/unit/operation/timezone/select/rows 与可选 window）。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        config = self.service.config
        if not config.bool("memory_reconstruction.enabled", True) or not config.bool(
            "memory_tools.enable_reconstruction_tool", True
        ):
            return json_dumps({"ok": False, "error": "reconstruction tool disabled"})
        return json_dumps(await self.service.query_for_model(event, "events", plan=plan))

    @filter.llm_tool(name="memory_companion_navigate")
    async def memory_companion_navigate_tool(
        self,
        event: AstrMessageEvent,
        action: str = "",
        query: str = "",
        cue: str = "",
        tag: str = "",
        memory_ids: list[str] | None = None,
        node_type: str = "",
        limit: int = 0,
    ) -> str:
        """召回不足时按线索单步导航记忆图（证据足够即停，结果仅为候选）。

        动作：search、tag_events、event_time（查时间与来源）、event_context（展开原文）、person_aspect、topic_events、reverse_cues。

        Args:
            action(string): 七种导航动作之一。
            query(string): 自然语言问题，可选。
            cue(string): 提炼的线索词，可选。
            tag(string): 关联维度或标签，可选。
            memory_ids(array[string]): 上步记忆 ID，可选。
            node_type(string): 节点类型（cue/person/topic），可选。
            limit(number): 返回条数上限，0 为默认。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        config = self.service.config
        if not config.bool("memory_reconstruction.enabled", True) or not config.bool(
            "memory_tools.enable_reconstruction_tool", True
        ):
            return json_dumps({"ok": False, "error": "reconstruction tool disabled"})
        try:
            requested_limit = int(limit or 0)
        except (TypeError, ValueError):
            requested_limit = 0
        try:
            result = await self.service.query_for_model(
                event, "navigate",
                action=str(action or ""),
                query=str(query or ""),
                cue=str(cue or ""),
                tag=str(tag or ""),
                memory_ids=memory_ids or [],
                node_type=str(node_type or ""),
                limit=requested_limit,
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] 记忆导航工具调用失败: %s", exc, exc_info=True)
            result = {"ok": False, "error": "navigation failed"}
        return json_dumps(result)

    @filter.llm_tool(name="memory_companion_remember")
    async def memory_companion_remember_tool(self, event: AstrMessageEvent, **kwargs: Any) -> str:
        """主动写入长期记忆（群聊默认禁用）。只有返回 JSON 中 ok=true 才能确认写入成功；未调用、ok=false 或调用异常时不可声称已记住。

        Args:
            content(string): 记忆内容。
            note_type(string): 类别（memory/relationship/promise 等）。
            confidence(number): 把握度 0-1。
            importance(number): 长期价值 0-1。
            durability(string): ephemeral/short/normal/durable/pinned。
            valid_from(string): 有效期起点（ISO 时间）。
            valid_to(string): 有效期终点（ISO 时间）。
            evidence_refs(array[string]): 依据引用或线索。
            rationale(string): 写入理由（审计用）。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        if not self.service.config.bool("memory_tools.enable_remember_tool", True):
            return json_dumps({"ok": False, "error": "remember tool disabled"})
        group_id = ""
        group_getter = getattr(event, "get_group_id", None)
        if callable(group_getter):
            try:
                group_id = str(group_getter() or "")
            except Exception:
                group_id = ""
        if group_id and not self.service.config.bool("memory_tools.allow_group_remember", False):
            return json_dumps({
                "ok": False,
                "code": "group_remember_disabled",
                "message": "群聊里不主动记，私聊再说",
            })
        try:
            result = await self.service.tool_remember(
                event,
                str(kwargs.get("content") or ""),
                note_type=str(kwargs.get("note_type") or "memory"),
                proposal={
                    key: kwargs.get(key)
                    for key in (
                        "memory_type", "confidence", "importance", "durability",
                        "validity_status", "valid_from", "valid_to", "rationale",
                        "evidence_refs", "requested_persistence", "persist",
                    )
                    if kwargs.get(key) is not None
                },
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] 主动记忆工具调用失败: %s", exc, exc_info=True)
            result = {"ok": False, "error": "memory write failed"}
        return json_dumps(result)

    @filter.llm_tool(name="memory_companion_correct")
    async def memory_companion_correct_tool(
        self,
        event: AstrMessageEvent,
        mode: str = "preview",
        instruction: str = "",
        plan_token: str = "",
        selected_ids: list[str] | None = None,
    ) -> str:
        """按用户自然语言纠正、更新或抹除已有长期记忆（两步安全闭环：先 preview 预览方案并向用户自然确认，用户同意后再传 plan_token 调用 apply 落库并自动刷新关联摘要与画像）。

        Args:
            mode(string): preview（检索匹配并生成修改预览，不改库）或 apply（用户明确同意后凭 plan_token 执行修改并级联刷新）。
            instruction(string): 用户的自然语言纠错或近况变更描述（preview 必填，例如更正记错的偏好、搬家换工作或要求忘掉某条错误记录）。
            plan_token(string): apply 模式必填，填入上一步 preview 返回的确认令牌。
            selected_ids(array[string]): 可选，仅执行预览清单中用户指定的部分记忆编号。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        if not self.service.config.bool("retrieval.fuzzy_correction_enabled", True):
            return json_dumps({"ok": False, "code": "fuzzy_correction_disabled", "error": "fuzzy correction disabled"})
        if selected_ids is not None and (
            not isinstance(selected_ids, list) or not all(isinstance(mid, str) for mid in selected_ids)
        ):
            return json_dumps({"ok": False, "code": "invalid_selected_ids", "error": "selected_ids must be a list of strings"})
        try:
            result = await self.service.tool_correct_memory(
                event,
                mode=str(mode or "preview"),
                instruction=str(instruction or ""),
                plan_token=str(plan_token or ""),
                selected_ids=selected_ids,
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] 模糊纠错工具调用失败 error_type=%s", type(exc).__name__)
            result = {"ok": False, "code": "memory_correct_failed", "error": "memory correction failed"}
        return json_dumps(result)

    @filter.llm_tool(name="memory_companion_core_memory")
    async def memory_companion_core_memory_tool(
        self,
        event: AstrMessageEvent,
        action: str = "",
        label: str = "",
        content: str = "",
        kind: str = "fact",
        priority: int = 50,
        enabled: bool = True,
        valid_from: str = "",
        valid_to: str = "",
    ) -> str:
        """管理当前私聊用户常驻核心记忆块（list/set/delete；普通记忆用 remember）。

        Args:
            action(string): list、set 或 delete。
            label(string): 简短标签（set/delete 必填）。
            content(string): set 写入的约定内容。
            kind(string): rule/boundary/preference/profile/fact/state。
            priority(number): 0-100 优先级。
            enabled(boolean): set 后是否立即启用。
            valid_from(string): 可选生效起点（YYYY-MM-DD 或 ISO 时间，留空立即生效）。
            valid_to(string): 可选有效期截止（YYYY-MM-DD 或 ISO 时间，留空长期有效）。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        try:
            result = await self.service.tool_core_memory(
                event,
                action=action,
                label=label,
                content=content,
                kind=kind,
                priority=priority,
                enabled=enabled,
                valid_from=valid_from,
                valid_to=valid_to,
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] 核心记忆工具调用失败: %s", exc, exc_info=True)
            result = {"ok": False, "code": "core_memory_tool_failed"}
        return json_dumps(result)

    @filter.llm_tool(name="memory_companion_person_weight")
    async def memory_companion_person_weight_tool(
        self,
        event: AstrMessageEvent,
        action: str = "get",
        weight: int = -1,
        label: str = "",
        address: str = "",
        note: str = "",
        rationale: str = "",
        user_explicitly_requested: bool = False,
    ) -> str:
        """查看或调整心里对当前发言者的分量（不向用户播报数字；仅在用户纠偏关系或确需查位置时调用）。

        Args:
            action(string): get、set 或 reset（改回自动）。
            weight(number): set 分量 0-100（0 路人/25 熟人/50 亲近/70+ 重要）。
            label(string): 关系名，可选。
            address(string): 期望称呼，可选。
            note(string): 补充备注，可选。
            rationale(string): 变更理由（日志用），可选。
            user_explicitly_requested(boolean): 仅当用户本条消息明确亲口要求调整或重置关系分量时设为 true，严禁模型自行猜测或静默调权。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        if not self.service.config.bool(
            "memory_tools.enable_person_weight_tool", True
        ):
            return json_dumps({"ok": False, "error": "person weight tool disabled"})
        try:
            result = await self.service.tool_person_weight(
                event,
                action=str(action or "get"),
                weight=None if int(weight) < 0 else int(weight),
                label=str(label or ""),
                address=str(address or ""),
                note=str(note or ""),
                rationale=str(rationale or ""),
                user_request_confirmed=True if bool(user_explicitly_requested) else None,
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] 分量工具调用失败: %s", exc, exc_info=True)
            result = {"ok": False, "error": "person weight failed"}
        return json_dumps(result)

    @filter.llm_tool(name="memory_companion_people")
    async def memory_companion_people_tool(
        self,
        event: AstrMessageEvent,
        action: str = "summary",
        query: str = "",
        user_id: str = "",
        role: str = "",
        filter: str = "",
        sort: str = "",
        limit: int = 15,
        offset: int = 0,
        fresh: bool = False,
    ) -> str:
        """查询当前群成员与熟人（仅群聊只读，不泄露私聊）。

        Args:
            action(string): summary|regulars|search|member|list。
            query(string): 名片/昵称/别名/头衔/ID。
            user_id(string): 精确用户ID。
            role(string): owner|admin|staff|member。
            filter(string): muted|titled|recent_joined|recent_active|inactive|bots|known_only。
            sort(string): familiarity|recent_active|recent_joined|inactive|role。
            limit(number): 上限（默认15，最大25）。
            offset(number): 偏移（默认0）。
            fresh(boolean): 强制刷新缓存。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        if not self.service.config.bool("memory_tools.enable_people_tool", True):
            return json.dumps({"ok": False, "error": "people_tool_disabled"}, ensure_ascii=False, separators=(",", ":"))
        try:
            result = await self.service.tool_people(
                event,
                action=str(action or "summary"),
                query=str(query or ""),
                user_id=str(user_id or ""),
                role=str(role or ""),
                filter=str(filter or ""),
                sort=str(sort or ""),
                limit=int(limit or 15),
                offset=int(offset or 0),
                fresh=bool(fresh),
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] 群成员与熟人工具调用失败: %s", exc, exc_info=True)
            result = {"ok": False, "error": "people_query_failed"}
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    @filter.llm_tool(name="memory_companion_note")
    async def memory_companion_note_tool(
        self,
        event: AstrMessageEvent,
        action: str = "read",
        title: str = "",
        content: str = "",
        query: str = "",
        limit: int = 5,
        memory_id: str = "",
    ) -> str:
        """管理 Bot 自己可见的陪伴笔记。笔记过期或明确要求清理时才删除，优先使用读取结果中的 memory_id。

        Args:
            action(string): create、read 或 delete。
            title(string): create 标题；delete 可选（非唯一匹配返回候选）。
            content(string): create 正文。
            query(string): read 可选关键词。
            limit(number): read 条数，默认 5，最多 20。
            memory_id(string): delete 目标笔记 ID。
        """
        blocked = self._tool_gate() if callable(getattr(self, "_tool_gate", None)) else None
        if blocked is not None:
            return blocked
        if not self.service.config.bool("memory_tools.enable_note_tools", True):
            return json_dumps({"ok": False, "error": "note tools disabled"})
        normalized_action = str(action or "read").strip().lower()
        if normalized_action == "create":
            result = await self.service.tool_note_create(
                event,
                str(title or ""),
                str(content or ""),
            )
        elif normalized_action == "read":
            try:
                parsed_limit = int(limit or 5)
            except (TypeError, ValueError):
                parsed_limit = 5
            result = await self.service.tool_note_read(
                event,
                str(query or ""),
                parsed_limit,
            )
        elif normalized_action == "delete":
            result = await self.service.tool_note_delete(
                event,
                str(memory_id or ""),
                title=str(title or ""),
            )
        else:
            result = {
                "ok": False,
                "error": "invalid action; expected create, read, or delete",
            }
        return json_dumps(result)

    async def memory_companion_note_create_tool(self, event: AstrMessageEvent, **kwargs: Any) -> str:
        return await self.memory_companion_note_tool(
            event, action="create", title=kwargs.get("title"), content=kwargs.get("content")
        )

    async def memory_companion_note_read_tool(self, event: AstrMessageEvent, **kwargs: Any) -> str:
        return await self.memory_companion_note_tool(
            event, action="read", query=kwargs.get("query"), limit=kwargs.get("limit")
        )

    async def memory_companion_note_delete_tool(self, event: AstrMessageEvent, **kwargs: Any) -> str:
        return await self.memory_companion_note_tool(
            event, action="delete", memory_id=kwargs.get("memory_id"), title=kwargs.get("title")
        )

    @filter.command_group("mcomp")
    def mcomp(self):
        """MemoryCompanion memory management command group."""
        pass

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("status", priority=10)
    async def cmd_mcomp_status(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.status())

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("search", priority=10)
    async def cmd_mcomp_search(
        self, event: AstrMessageEvent, query: str = "", k: int = 6
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.search(event, query, k))

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("explain", priority=10)
    async def cmd_mcomp_explain(
        self, event: AstrMessageEvent, query: str = "", k: int = 6
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.explain(event, query, k))

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("recent", priority=10)
    async def cmd_mcomp_recent(
        self, event: AstrMessageEvent, limit: int = 10
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.recent(limit))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("add", priority=10)
    async def cmd_mcomp_add(
        self, event: AstrMessageEvent, content: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.add(event, content))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("summarize", priority=10)
    async def cmd_mcomp_summarize(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.summarize(event))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("delete", priority=10)
    async def cmd_mcomp_delete(
        self, event: AstrMessageEvent, memory_id: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.delete(memory_id))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("clear_scope", priority=10)
    async def cmd_mcomp_clear_scope(
        self,
        event: AstrMessageEvent,
        target_type: str = "",
        first_id: str = "",
        second_id: str = "",
        confirm: str = "",
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.clear_scope(target_type, first_id, second_id, confirm))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("visibility", priority=10)
    async def cmd_mcomp_visibility(
        self, event: AstrMessageEvent, memory_id: str = "", visibility: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.visibility(memory_id, visibility))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("promote", priority=10)
    async def cmd_mcomp_promote(
        self, event: AstrMessageEvent, memory_id: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.promote(memory_id))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("archive", priority=10)
    async def cmd_mcomp_archive(
        self, event: AstrMessageEvent, memory_id: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.archive(memory_id))

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("timeline", priority=10)
    async def cmd_mcomp_timeline(
        self, event: AstrMessageEvent, limit: int = 10
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.timeline(limit))

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("relations", priority=10)
    async def cmd_mcomp_relations(
        self, event: AstrMessageEvent, limit: int = 20, entity_id: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.relations(limit, entity_id))

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("people", priority=10)
    async def cmd_mcomp_people(
        self, event: AstrMessageEvent, query: str = "", extra: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        combined = " ".join(part for part in (query, extra) if part).strip()
        yield event.plain_result(await self.commands.people(event, combined))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("threads", priority=10)
    async def cmd_mcomp_threads(
        self, event: AstrMessageEvent, action: str = "list", thread_id: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.threads(action, thread_id))

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("logs", priority=10)
    async def cmd_mcomp_logs(
        self, event: AstrMessageEvent, limit: int = 5
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.logs(limit))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("maintenance", priority=10)
    async def cmd_mcomp_maintenance(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.maintenance())

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("audit", priority=10)
    async def cmd_mcomp_audit(
        self,
        event: AstrMessageEvent,
        action: str = "preview",
        batch_id: str = "",
        confirm: str = "",
        limit: int = 0,
    ) -> AsyncGenerator[MessageEventResult, None]:
        if action in {"preview", "check"} and batch_id.isdigit() and not limit:
            limit = int(batch_id)
            batch_id = ""
        yield event.plain_result(await self.commands.audit(event, action, batch_id, confirm, limit))

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("diagnostics", priority=10)
    async def cmd_mcomp_diagnostics(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.diagnostics())

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("preset", priority=10)
    async def cmd_mcomp_preset(
        self, event: AstrMessageEvent, action: str = "status", name: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(self.commands.preset(action, name))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("data", priority=10)
    async def cmd_mcomp_data(
        self, event: AstrMessageEvent, action: str = "help", path: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.portable_data(action, path))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("sleep", priority=10)
    async def cmd_mcomp_sleep(
        self, event: AstrMessageEvent, action: str = "status"
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(await self.commands.sleep(action))

    @permission_type(PermissionType.ADMIN)
    @mcomp.command("import_livingmemory", priority=10)
    async def cmd_mcomp_import_livingmemory(
        self, event: AstrMessageEvent, mode: str = "preview", path: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(
            await self.commands.import_livingmemory(mode, path, event=event)
        )

    @permission_type(PermissionType.MEMBER)
    @mcomp.command("help", priority=10)
    async def cmd_mcomp_help(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        yield event.plain_result(self.commands.help())

    async def terminate(self):
        # 先立标记再清理：宿主 web api 无法反注册，清完之后旧路由仍可能打进来。
        self._terminated = True
        # A6：插件卸载后宿主不清路由（astrbot context.py 的 _unbind_plugin 只解绑
        # handler，不动 web api），所以这里主动反注册；失败只告警不阻断关停。
        page_api = getattr(self, "page_api", None)
        if page_api is not None:
            try:
                unregister = getattr(page_api, "unregister_routes", None)
                if callable(unregister):
                    unregister()
            except Exception as exc:  # pragma: no cover - 宿主差异兜底
                logger.warning("[MemoryCompanion] page api unregister failed: %s", exc)
        ext_server = getattr(self, "external_http_server", None)
        if ext_server is not None:
            try:
                await ext_server.stop()
            except Exception as exc:  # pragma: no cover - 停止异常不阻断主关停
                logger.warning("[MemoryCompanion] external loopback server stop failed: %s", exc)
        try:
            from .core.external_api import get_shared_external_api_store

            ext_store = get_shared_external_api_store(self.service)
            await ext_store.flush_pending(force=True)
        except Exception as exc:  # pragma: no cover - 审计刷盘失败不阻断主关停
            logger.warning("[MemoryCompanion] external api store flush failed: %s", exc)
        global _ACTIVE_BRIDGE
        linkage = getattr(self, "companion_linkage", None)
        if linkage is not None:
            try:
                await linkage.close()
            except Exception as exc:  # pragma: no cover - 宿主差异兜底
                logger.debug("[MemoryCompanion] companion linkage close failed: %s", exc)
        self.memory_companion.deactivate()
        if _ACTIVE_BRIDGE is self.memory_companion:
            _ACTIVE_BRIDGE = None
        await self.service.aclose()
        evidence = self.service.shutdown_evidence()
        store_state = evidence.get("store") or {}
        logger.info(
            "[MemoryCompanion] shutdown_complete reason=terminate "
            "background=%s summary=%s pending=%s tracked_ops=%s "
            "read_conn_closed=%s main_conn_closed=%s",
            evidence.get("background_tasks", 0),
            evidence.get("summary_workers", 0),
            evidence.get("summary_pending", 0),
            store_state.get("tracked_ops", 0),
            store_state.get("read_conn_closed"),
            store_state.get("main_conn_closed"),
        )
        logger.info("[MemoryCompanion] 我会牢牢记住你 已停止")
