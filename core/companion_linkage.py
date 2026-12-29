"""private_companion v2 联动：向宿主注册外部记忆 provider。

private_companion 7.x（内部领域标识 ``private_companion.v2``）在宿主 Context 上挂
``_private_companion_memory_providers`` 注册表，第三方记忆插件通过
``companion.external-memory.v1`` 协议声明 read / write / summary 能力：

- 当本插件开启自身记忆注入（``memory_injection.enabled=True`` 且优先由本插件注入）时，
  注册 ``handles_model_memory=True``，让 V2 跳过前台私聊重复检索/重复注入，只保留单次召回；
  当本插件关闭注入时自动声明 ``handles_model_memory=False`` 退回由 V2 经 ``read`` 召回；
- 同时注册 ``write`` 回调，承接 V2 后台的日记/梦境/主动消息/共同体验持久化写入；
- 记忆面板的 summary 统计继续走 ``summary`` 回调。

v1 的 ``get_memory_companion_bridge()`` 兼容探测保持不变，两条路互不冲突。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import inspect
import json
import math
import re
import time
from typing import Any

from .astrbot_compat import logger
from .core_memory_guard import (
    compile_filter_patterns,
    enforce_block_char_limit,
    filter_core_memory_text,
    format_core_updated_date,
)
from .identity import session_target_id
from .injection import DEFAULT_CORE_MEMORY_CHARS, InjectionComposer
from .latency import (
    MAX_MEMORY_HOOK_BUDGET_SECONDS,
    MIN_MEMORY_HOOK_BUDGET_SECONDS,
    bounded_memory_hook_budget_seconds,
)
from .laya_turn_bundle import evaluate_shared_recall_bundle
from .memory_revision import current_memory
from .models import SearchResult, SessionContext

REGISTRY_ATTRIBUTE = "_private_companion_memory_providers"
PROVIDER_API_VERSION = "companion.external-memory.v1"
LINKED_MEMORY_SCOPE_SCHEMA = "companion.linked-memory-read.v1"
PROVIDER_ID = "memory_companion"
DISPLAY_NAME = "我会牢牢记住你"
SUMMARY_CATEGORIES = ("profile", "preference", "relationship", "private_conversation", "other")
_DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS = 3.0
_QUERY_SEARCH_TIMEOUT_SECONDS = _DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS
_FOREGROUND_LINKED_SEARCH_TIMEOUT_SECONDS = 1.5
_PROVIDER_MIN_TIMEOUT_SECONDS = 5.0
_PROVIDER_TIMEOUT_HEADROOM_SECONDS = 1.5
_PROVIDER_MAX_TIMEOUT_SECONDS = 10.0
_PLACEHOLDER_IDS = frozenset({"", "self", "bot", "bot_self", "unknown", "role", "none", "null"})
_SYNTHETIC_PROACTIVE_PREFIX = "private_companion_v2:proactive:"
_CORE_MEMORY_BUNDLE_ID = "core_memory_bundle"
_CORE_MEMORY_TAG_RE = re.compile(r"(?i)</?core_memory\b[^>]*>")


def _config_bool(config: Any, key: str, default: bool) -> bool:
    if config is None:
        return default
    fn = getattr(config, "bool", None)
    if callable(fn):
        try:
            return bool(fn(key, default))
        except Exception:
            return default
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter(key, default)
        except Exception:
            return default
        return default if value is None else bool(value)
    return default


def _config_int(config: Any, key: str, default: int, low: int, high: int) -> int:
    if config is None:
        return default
    fn = getattr(config, "int", None)
    if callable(fn):
        try:
            return max(low, min(high, int(fn(key, default))))
        except Exception:
            return default
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter(key, default)
        except Exception:
            return default
        return _int(value, default, low, high)
    return default


def _config_raw(config: Any, key: str, default: Any = "") -> Any:
    if config is None:
        return default
    sentinel = object()
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter(key, sentinel)
        except Exception:
            value = sentinel
        if value is not sentinel:
            return default if value is None else value
    if isinstance(config, Mapping) and "." in key:
        cur: Any = config
        for part in key.split("."):
            if not isinstance(cur, Mapping) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur
    return default


def _parse_positive_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


def _resolve_hook_budget_ceiling(config: Any) -> float:
    """Return the upper bound for linkage semantic/keyword search timeout.

    Honors an explicitly configured positive ``memory_injection.hook_request_budget_seconds``
    (or legacy top-level ``hook_request_budget_seconds``) clamped to ``[0.1, 8.0]``;
    when unset or ``<= 0`` (auto), falls back to ``MAX_MEMORY_HOOK_BUDGET_SECONDS``.
    """
    if config is None:
        return MAX_MEMORY_HOOK_BUDGET_SECONDS
    for key in (
        "memory_injection.hook_request_budget_seconds",
        "hook_request_budget_seconds",
    ):
        parsed = _parse_positive_finite_float(_config_raw(config, key, None))
        if parsed is not None:
            return bounded_memory_hook_budget_seconds(parsed)
    return MAX_MEMORY_HOOK_BUDGET_SECONDS


def _resolve_query_search_timeout_seconds(config: Any) -> float:
    """Resolve bounded timeout for external linkage semantic/keyword recall."""
    module_timeout = _parse_positive_finite_float(_QUERY_SEARCH_TIMEOUT_SECONDS)
    fallback = (
        module_timeout
        if module_timeout is not None
        else _DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS
    )
    configured = (
        _parse_positive_finite_float(
            _config_raw(config, "private_companion_bridge.linkage_search_timeout_seconds", None)
        )
        if config is not None
        else None
    )
    if configured is None or (
        abs(configured - _DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS) < 1e-9
        and abs(fallback - _DEFAULT_QUERY_SEARCH_TIMEOUT_SECONDS) >= 1e-9
    ):
        target = fallback
    else:
        target = configured
    ceiling = _resolve_hook_budget_ceiling(config)
    return max(MIN_MEMORY_HOOK_BUDGET_SECONDS, min(target, ceiling))


def _resolve_provider_timeout_seconds(config: Any) -> float:
    """Keep outer provider registration timeout above linkage search timeout with fallback headroom."""
    search_timeout = _resolve_query_search_timeout_seconds(config)
    return min(
        _PROVIDER_MAX_TIMEOUT_SECONDS,
        max(
            _PROVIDER_MIN_TIMEOUT_SECONDS,
            round(search_timeout + _PROVIDER_TIMEOUT_HEADROOM_SECONDS, 2),
        ),
    )


def _neutralize_core_tags(text: str) -> str:
    return _CORE_MEMORY_TAG_RE.sub(
        lambda match: match.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text,
    )


def _serialized_item_chars(item: Mapping[str, Any]) -> int:
    """Measure exact compact JSON length matching private_companion external_memory bounds."""
    return len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))


def _clean(value: Any, limit: int = 200) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _clean_real_name(value: Any, limit: int = 120) -> str:
    text = _clean(value, limit)
    if text.casefold() in {"unknown", "none", "null", "n/a"}:
        return ""
    return text


def _clean_bot_id(value: Any, platform: str = "") -> str:
    text = _clean(value, 120)
    if not text or text.casefold() in _PLACEHOLDER_IDS:
        return ""
    if platform and text.casefold() == platform.casefold():
        return ""
    return text


def _clean_entity_mapping(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    kind = _clean(value.get("kind"), 40)
    entity_id = _clean(value.get("id"), 120)
    name = _clean_real_name(value.get("name"), 120)
    role = _clean(value.get("role"), 80)
    if not kind and not entity_id:
        return None
    return {"kind": kind, "id": entity_id, "name": name, "role": role}


def _extract_write_context_fields(payload: Mapping[str, Any]) -> dict[str, str]:
    context = _request_context(payload)
    scope_doc = context.get("scope")
    scope_doc = scope_doc if isinstance(scope_doc, Mapping) else {}
    user_doc = context.get("user")
    user_doc = user_doc if isinstance(user_doc, Mapping) else {}
    role_doc = context.get("role")
    role_doc = role_doc if isinstance(role_doc, Mapping) else {}
    platform = _clean(scope_doc.get("platform"), 80)
    scope_kind = _clean(scope_doc.get("kind") or scope_doc.get("scope"), 40).lower()
    native_scope = _clean(
        scope_doc.get("native_scope_id")
        or scope_doc.get("target_id")
        or scope_doc.get("scope_id"),
        120,
    )
    if scope_kind == "group":
        group_id = native_scope
        user_id = _clean(user_doc.get("id"), 120)
    else:
        group_id = ""
        user_id = native_scope or _clean(user_doc.get("id"), 120)
    user_name = _clean_real_name(
        user_doc.get("name") or user_doc.get("display_name") or scope_doc.get("user_name"),
        120,
    )
    runtime_self_id = _clean_bot_id(scope_doc.get("runtime_self_id"), platform)
    scope_owner_bot_id = _clean_bot_id(scope_doc.get("owner_bot_id"), platform)
    account_id = _clean_bot_id(scope_doc.get("account_id"), platform)
    bot_id = _clean_bot_id(scope_doc.get("bot_id"), platform)
    persona_id = _clean(
        scope_doc.get("persona_id") or role_doc.get("persona_id") or context.get("persona_id"),
        96,
    )
    bot_name = _clean_real_name(
        scope_doc.get("bot_name") or role_doc.get("name") or context.get("bot_name"),
        120,
    )
    return {
        "platform": platform,
        "scope_kind": scope_kind,
        "session_id": _clean(scope_doc.get("session_id"), 200),
        "group_id": group_id,
        "user_id": user_id,
        "user_name": user_name,
        "runtime_self_id": runtime_self_id,
        "owner_bot_id": runtime_self_id or scope_owner_bot_id or account_id or bot_id,
        "bot_id": bot_id or account_id or runtime_self_id or scope_owner_bot_id,
        "persona_id": persona_id,
        "bot_name": bot_name,
    }


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, number))


def _request_context(request: Any) -> Mapping[str, Any]:
    if not isinstance(request, Mapping):
        return {}
    context = request.get("context")
    return context if isinstance(context, Mapping) else {}


def _request_identity(request: Any) -> tuple[str, str, str]:
    """从 V2 的 ``memory_context_document`` 里取出私聊身份。

    身份只认序列化文档里的原生标识，绝不从 query 字符串推断。
    """

    context = _request_context(request)
    scope = context.get("scope")
    scope = scope if isinstance(scope, Mapping) else {}
    user_id = _clean(
        scope.get("native_scope_id") or scope.get("target_id") or scope.get("scope_id"),
        120,
    )
    if not user_id:
        user = context.get("user")
        if isinstance(user, Mapping):
            user_id = _clean(user.get("id"), 120)
    platform = _clean(scope.get("platform"), 40)
    bot_id = _clean(scope.get("bot_id"), 120)
    return user_id, platform, bot_id


class CompanionMemoryLinkage:
    """向 private_companion 注册 read / summary provider，并在卸载时注销。"""

    _REGISTER_RETRY_SECONDS = 10.0
    _REGISTRY_CHECK_SECONDS = 30.0
    _FAST_RETRY_ATTEMPTS = 30
    _LOG_RETRY_ATTEMPTS = (1, 30)

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._registration_id = ""
        self._registry: Any = None
        self._unregister_attr = "unregister"
        self._task: asyncio.Task | None = None
        self._last_reason = ""
        self._bind_service_linkage()

    # -- 状态 ---------------------------------------------------------------

    @property
    def registered(self) -> bool:
        return bool(self._registration_id)

    @property
    def provider_id(self) -> str:
        return PROVIDER_ID

    @property
    def registration_id(self) -> str:
        return self._registration_id

    @property
    def _service(self) -> Any:
        return getattr(self.plugin, "service", None)

    def _bind_service_linkage(self) -> None:
        service = self._service
        if service is not None:
            try:
                setattr(service, "_companion_linkage", self)
            except Exception:
                pass

    def _handles_model_memory(self) -> bool:
        """MC 主动执行模型记忆注入时声明接管，避免 V2 前台重复召回与重复注入。"""
        config = getattr(self._service, "config", None)
        if config is None:
            return False
        if not config.bool("private_companion_bridge.enabled", True):
            return False
        if not config.bool("memory_injection.enabled", True):
            return False
        if not config.bool("private_companion_bridge.dedupe_prompt_context", True):
            return False
        return bool(config.bool("private_companion_bridge.prefer_memory_companion_memory", True))

    def _handles_group_people(self) -> bool:
        """MC 开启群成员/熟人工具与锚点时宣告接管，避免双装重复挂群查人工具与重复注入。"""
        config = getattr(self._service, "config", None)
        if config is None:
            return False
        if not config.bool("private_companion_bridge.enabled", True):
            return False
        if not config.bool("memory_tools.enable_people_tool", True):
            return False
        return bool(
            config.bool("memory_injection.enabled", True)
            or config.bool("persona_memory.group_regulars_enabled", True)
        )

    def status(self) -> dict[str, Any]:
        return {
            "registered": bool(self._registration_id),
            "provider_id": PROVIDER_ID if self._registration_id else "",
            "registry_present": self._registry is not None,
            "handles_model_memory": self._handles_model_memory() if self._registration_id else False,
            "handles_group_people": self._handles_group_people() if self._registration_id else False,
            "last_reason": getattr(self, "_last_reason", ""),
        }

    # -- 注册 / 注销 --------------------------------------------------------

    @staticmethod
    def _register_accepts_kwarg(register_fn: Any, kwarg_name: str) -> bool:
        import inspect

        try:
            sig = inspect.signature(register_fn)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
            if param.name == kwarg_name:
                return True
        return False

    def register(self) -> bool:
        """尝试注册。注册表不存在（private_companion 未加载）时返回 False。"""

        context = getattr(self.plugin, "context", None)
        if context is None:
            self.unregister()
            self._last_reason = "no_context"
            return False
        registry = getattr(context, REGISTRY_ATTRIBUTE, None)
        register = getattr(registry, "register", None)
        unregister_attr = "unregister"
        if not callable(register):
            ext_host = _discover_linked_scope_host(context)
            ext_register = getattr(ext_host, "register_memory_provider", None) if ext_host is not None else None
            if callable(ext_register):
                registry = ext_host
                register = ext_register
                unregister_attr = "unregister_memory_provider"
        if not callable(register):
            self.unregister()
            self._last_reason = "no_registry"
            return False
        if self._registration_id and self._registry is registry:
            return True
        if self._registration_id:
            # private_companion 重载会关闭旧 registry 并安装新实例。
            # 先清理旧 registration 与授权租约，再绑定当前实例。
            self.unregister()
        register_kwargs: dict[str, Any] = {
            "plugin": self.plugin,
            "read": self._read,
            "write": self._write,
            "summary": self._summary,
            "display_name": DISPLAY_NAME,
            "priority": 10,
            "handles_model_memory": self._handles_model_memory(),
            "timeout_seconds": _resolve_provider_timeout_seconds(getattr(self._service, "config", None)),
            "linked_memory_read": True,
        }
        if self._register_accepts_kwarg(register, "handles_group_people"):
            register_kwargs["handles_group_people"] = self._handles_group_people()
        try:
            registration_id = register(PROVIDER_ID, **register_kwargs)
        except Exception as exc:  # 旧宿主不支持范围授权时不注册，禁止降级为按裸用户 ID 召回
            self._last_reason = "register_exc: %s" % (exc,)
            logger.info("[MemoryCompanion] private_companion provider 注册失败: %s", exc)
            return False
        if not isinstance(registration_id, str) or not registration_id:
            self._last_reason = "invalid_registration_id"
            return False
        self._last_reason = ""
        self._registration_id = registration_id
        self._registry = registry
        self._unregister_attr = unregister_attr
        self._bind_service_linkage()
        logger.info(
            "[MemoryCompanion] 已向 private_companion 注册外部记忆 provider id=%s",
            PROVIDER_ID,
        )
        return True

    def unregister(self) -> None:
        registry, registration_id = self._registry, self._registration_id
        unregister_attr = getattr(self, "_unregister_attr", "unregister")
        self._registry = None
        self._registration_id = ""
        self._unregister_attr = "unregister"
        _clear_cached_linked_scope_leases(self._service)
        if registry is None or not registration_id:
            return
        try:
            unregister = getattr(registry, unregister_attr, None) or getattr(registry, "unregister", None)
            if callable(unregister):
                unregister(registration_id)
        except Exception as exc:
            logger.debug("[MemoryCompanion] private_companion provider 注销失败: %s", exc)

    def start(self) -> None:
        """同步注册，并持续协调宿主重载后的 provider registration。"""

        if self._task is not None and not self._task.done():
            return
        try:
            first_ok = self.register()
        except Exception as exc:  # 注册失败不阻断插件
            first_ok = False
            logger.info("[MemoryCompanion] companion linkage 首次注册异常: %s", exc)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            if not first_ok:
                logger.info("[MemoryCompanion] companion linkage 无事件循环，跳过重试: %s", exc)
            return
        self._task = loop.create_task(self._register_with_retry())
        logger.info("[MemoryCompanion] companion linkage 已启动后台注册协调")

    async def _register_with_retry(self) -> None:
        logger.info("[MemoryCompanion] companion linkage 注册协调任务启动")
        failed_attempts = 0
        while True:
            if self.register():
                failed_attempts = 0
                await asyncio.sleep(self._REGISTRY_CHECK_SECONDS)
                continue
            failed_attempts += 1
            if failed_attempts in self._LOG_RETRY_ATTEMPTS:
                logger.info(
                    "[MemoryCompanion] private_companion provider 注册重试 %s 次未成功: %s",
                    failed_attempts,
                    getattr(self, "_last_reason", "") or "unknown",
                )
            delay = (
                self._REGISTER_RETRY_SECONDS
                if failed_attempts < self._FAST_RETRY_ATTEMPTS
                else self._REGISTRY_CHECK_SECONDS
            )
            await asyncio.sleep(delay)

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self.unregister()

    # -- provider 回调 ------------------------------------------------------

    def _authorize_scope(self, request: Any) -> tuple[Any, Any, dict[str, Any]]:
        if not isinstance(request, Mapping):
            raise ValueError("memory_read_authorization_required")
        registry = self._registry
        if registry is None or registry is not getattr(self.plugin.context, REGISTRY_ATTRIBUTE, None):
            raise ValueError("memory_registry_changed")
        authorize = getattr(registry, "authorize_memory_read", None)
        if not callable(authorize):
            raise ValueError("scoped_memory_authorization_required")
        scope = authorize(request)
        config = getattr(self._service, "config", None)
        if config is None or not config.bool("private_companion_bridge.enabled", True):
            raise ValueError("bridge_disabled")
        return authorize, config, scope

    async def _search_authorized_candidate_ids(
        self,
        scope: Mapping[str, Any],
        query: str,
        *,
        limit: int,
    ) -> list[str]:
        """Run bounded semantic/keyword slot search per authorized private member."""
        search = getattr(self._service, "search_context_slots", None)
        if not callable(search):
            return []
        members = scope.get("members") if isinstance(scope, Mapping) else None
        persona_id = _clean(scope.get("persona_id") if isinstance(scope, Mapping) else "", 96)
        if not isinstance(members, (list, tuple)) or not persona_id:
            return []
        config = getattr(self._service, "config", None)
        deadline = time.monotonic() + _resolve_query_search_timeout_seconds(config)
        scored: dict[str, float] = {}
        seen_sessions: set[str] = set()
        per_member_top_k = max(limit, 8)
        for member in members[:8]:
            if not isinstance(member, Mapping):
                continue
            session_id = _clean(member.get("session_id"), 200)
            user_id = _clean(member.get("native_account_id"), 120)
            platform = _clean(member.get("platform"), 80)
            identity = member.get("memory_identity") if isinstance(member.get("memory_identity"), Mapping) else {}
            owner_bot_id = _clean(identity.get("owner_bot_id") or member.get("account_id") or member.get("bot_id"), 120)
            if not session_id or session_id in seen_sessions or not user_id or not owner_bot_id or owner_bot_id == "self":
                continue
            seen_sessions.add(session_id)
            remaining = deadline - time.monotonic()
            if remaining <= 0.08:
                break
            member_ctx = SessionContext(
                session_id=session_id,
                scope="private",
                platform=platform,
                user_id=user_id,
                bot_id=owner_bot_id,
                persona_id=persona_id,
                message_text=query,
                strict_session_only=True,
            )
            try:
                results, _blocked, _slot_map = await asyncio.wait_for(
                    search(query, member_ctx, per_member_top_k),
                    timeout=remaining,
                )
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, Exception) as exc:
                logger.debug("[MemoryCompanion] scoped query search skipped: %s", type(exc).__name__)
                continue
            for item in results or ():
                memory = getattr(item, "memory", None)
                memory_id = _clean(getattr(memory, "id", ""), 120)
                if not memory_id:
                    continue
                try:
                    score = float(getattr(item, "score", 0.0) or 0.0)
                except (TypeError, ValueError):
                    score = 0.0
                if memory_id not in scored or score > scored[memory_id]:
                    scored[memory_id] = score
        ranked = sorted(scored.items(), key=lambda pair: (-pair[1], pair[0]))
        return [memory_id for memory_id, _score in ranked[: min(32, max(limit * 2, 12))]]

    @staticmethod
    def _compose_query_records(
        *,
        core_records: list[Any],
        matched_records: list[Any],
        recent_records: list[Any],
        limit: int,
    ) -> list[Any]:
        """Balance core memories, query-relevant recalls, and recent private continuity."""
        if limit <= 0:
            return []
        selected: list[Any] = []
        seen: set[str] = set()

        def append_item(record: Any) -> bool:
            record_id = _clean(getattr(record, "id", ""), 120)
            if not record_id or record_id in seen or len(selected) >= limit:
                return False
            seen.add(record_id)
            selected.append(record)
            return True

        core_quota = min(2, max(1, limit // 4)) if limit >= 2 else 0
        for record in core_records[:core_quota]:
            append_item(record)

        matched_ids = {_clean(getattr(record, "id", ""), 120) for record in matched_records}
        recent_only = [
            record for record in recent_records
            if _clean(getattr(record, "id", ""), 120) not in seen
            and _clean(getattr(record, "id", ""), 120) not in matched_ids
        ]
        continuity_reserve = 0
        if recent_only:
            if limit >= 4:
                continuity_reserve = min(2, len(recent_only))
            elif limit >= 2:
                continuity_reserve = 1

        topic_cap = max(len(selected), limit - continuity_reserve)
        deferred_matched: list[Any] = []
        for record in matched_records:
            if len(selected) < topic_cap:
                append_item(record)
            else:
                deferred_matched.append(record)

        for record in recent_records:
            if len(selected) >= limit:
                break
            append_item(record)

        for record in deferred_matched:
            if len(selected) >= limit:
                break
            append_item(record)

        return selected

    @staticmethod
    def _build_core_memory_bundle_item(
        core_records: list[Any],
        *,
        provenance_map: Mapping[str, Mapping[str, Any]],
        config: Any,
        max_chars: int,
    ) -> tuple[dict[str, str] | None, int]:
        """Bundle active private core_memory blocks into 1 pinned <core_memory> item.

        Applies ``core_memory_guard`` (regex filtering, per-block char limit,
        total core char budget, optional updated date) and verifies the exact
        compact JSON item length fits within ``max_chars`` so downstream
        ``private_companion`` bounds never clip or drop the bundle.
        """
        if not core_records or max_chars <= 0:
            return None, 0
        if not _config_bool(config, "core_memory.enabled", True):
            return None, 0

        max_blocks = _config_int(config, "core_memory.max_blocks", 12, 1, 50)
        core_max_chars_cfg = _config_int(
            config,
            "core_memory.max_chars",
            DEFAULT_CORE_MEMORY_CHARS,
            0,
            5000,
        )
        core_char_budget = core_max_chars_cfg if core_max_chars_cfg > 0 else DEFAULT_CORE_MEMORY_CHARS
        max_block_chars = _config_int(config, "core_memory.max_block_chars", 0, 0, 4000)
        include_updated_date = _config_bool(config, "core_memory.include_updated_date", False)
        compiled_patterns = compile_filter_patterns(
            _config_raw(config, "core_memory.content_filter_patterns", "")
        )

        prepared: list[tuple[Any, str, str, str]] = []
        seen_ids: set[str] = set()
        for record in core_records:
            if len(prepared) >= max_blocks:
                break
            if getattr(record, "memory_type", "") != "core_memory":
                continue
            if _clean(getattr(record, "source_plugin", ""), 80) == "memory_companion_core_auto":
                continue
            record_id = _clean(getattr(record, "id", ""), 120)
            if not record_id or record_id in seen_ids:
                continue
            metadata = getattr(record, "metadata", None)
            metadata = metadata if isinstance(metadata, Mapping) else {}
            if metadata.get("core_enabled", True) is not True:
                continue
            if not current_memory(record):
                continue

            raw_content = InjectionComposer._redact_sensitive_text(getattr(record, "content", ""))
            if compiled_patterns:
                raw_content, _ = filter_core_memory_text(raw_content, compiled_patterns)
                if not raw_content:
                    continue
            if max_block_chars > 0:
                raw_content, _ = enforce_block_char_limit(raw_content, max_block_chars)
                if not raw_content:
                    continue
            raw_content = _neutralize_core_tags(raw_content).strip()
            if not raw_content:
                continue

            label = _neutralize_core_tags(
                _clean(metadata.get("core_label"), 80) or record_id
            ).strip() or record_id
            updated_suffix = ""
            if include_updated_date:
                updated_date = format_core_updated_date(
                    getattr(record, "updated_at", "") or getattr(record, "created_at", "")
                )
                if updated_date:
                    updated_suffix = f' (updated="{updated_date}")'
            seen_ids.add(record_id)
            prepared.append((record, label, updated_suffix, raw_content))

        if not prepared:
            return None, 0

        def _make_item(inc_records: list[Any], inc_lines: list[str]) -> tuple[dict[str, str], int]:
            primary = inc_records[0]
            primary_id = _clean(getattr(primary, "id", ""), 120)
            prov = provenance_map.get(primary_id, {})
            bundle_id = primary_id if len(inc_records) == 1 else _CORE_MEMORY_BUNDLE_ID
            occurred_at = max(
                (
                    _clean(
                        getattr(rec, "updated_at", "")
                        or getattr(rec, "occurred_at", "")
                        or getattr(rec, "created_at", ""),
                        40,
                    )
                    for rec in inc_records
                ),
                default="",
            )
            subject = getattr(primary, "subject", None)
            obj = getattr(primary, "object", None)
            fallback_user = (
                getattr(subject, "id", "")
                if getattr(subject, "kind", "") == "user"
                else getattr(obj, "id", "")
            )
            owner_bot = getattr(primary, "owner_bot_id", "")
            content = "\n".join(("<core_memory>", *inc_lines, "</core_memory>"))
            item = {
                "id": bundle_id,
                "content": content,
                "occurred_at": occurred_at,
                "source": "memory_companion",
                "source_session_id": _clean(getattr(primary, "session_id", ""), 200),
                "source_user_id": _clean(prov.get("user_id") or fallback_user, 120),
                "source_bot_id": _clean(prov.get("owner_bot_id", owner_bot), 120),
                "source_original_bot_id": _clean(owner_bot, 120),
            }
            return item, _serialized_item_chars(item)

        included_records: list[Any] = []
        included_lines: list[str] = []
        best_item: dict[str, str] | None = None
        best_size = 0

        for record, label, updated_suffix, raw_content in prepared:
            prefix = f"[{label}]{updated_suffix} "
            candidates: list[str] = [raw_content]
            if best_item is None:
                shell_item, shell_size = _make_item([record], [prefix])
                remaining_content = core_char_budget - len(shell_item["content"])
                remaining_json = max_chars - shell_size
            else:
                remaining_content = core_char_budget - len(best_item["content"]) - len(prefix) - 1
                remaining_json = max_chars - best_size - len(prefix) - 4
            dynamic_cap = min(remaining_content, remaining_json)
            if 24 <= dynamic_cap < len(raw_content):
                clamped, _ = enforce_block_char_limit(raw_content, dynamic_cap)
                if clamped and clamped not in candidates:
                    candidates.append(clamped)
            for clamp_limit in (480, 240, 120, 60, 32):
                if clamp_limit < len(raw_content):
                    clamped, _ = enforce_block_char_limit(raw_content, clamp_limit)
                    if clamped and clamped not in candidates:
                        candidates.append(clamped)

            for text in candidates:
                line = f"{prefix}{text}"
                candidate_item, candidate_size = _make_item(
                    [*included_records, record],
                    [*included_lines, line],
                )
                if (
                    len(candidate_item["content"]) <= core_char_budget
                    and candidate_size <= max_chars
                ):
                    included_records.append(record)
                    included_lines.append(line)
                    best_item = candidate_item
                    best_size = candidate_size
                    break

        return best_item, best_size

    async def _authorized_records(self, request, *, limit, query: str = ""):
        """Resolve opaque host authority; never trust member IDs supplied in JSON."""
        authorize, config, scope = self._authorize_scope(request)
        store = getattr(self._service, "store", None)
        reader = getattr(store, "read_authorized_linked_memories", None)
        if not callable(reader):
            raise ValueError("scoped_memory_reader_unavailable")
        if limit <= 0:
            raw = await reader(scope, limit=0)
            revision = await store.memory_revision()
            source_revision = await store.source_revision()
            if (str(raw.get("memory_revision")) != revision
                    or raw.get("source_revision") != source_revision):
                raise ValueError("memory_read_snapshot_changed")
            if not _config_bool(config, "private_companion_bridge.enabled", True):
                raise ValueError("bridge_disabled")
            if authorize(request) != scope:
                raise ValueError("memory_read_authorization_changed")
            return raw

        clean_query = _clean(query, 1000)
        core_enabled = _config_bool(config, "core_memory.enabled", True)
        core_block_limit = (
            _config_int(config, "core_memory.max_blocks", 12, 1, 50)
            if core_enabled
            else 0
        )
        matched_raw: dict[str, Any] | None = None
        by_ids_reader = getattr(store, "read_authorized_linked_memories_by_ids", None)
        if callable(by_ids_reader):
            candidate_ids = (
                await self._search_authorized_candidate_ids(scope, clean_query, limit=limit)
                if clean_query
                else []
            )
            if candidate_ids or core_block_limit > 0:
                matched_raw = await by_ids_reader(
                    scope,
                    candidate_ids,
                    include_core_limit=core_block_limit,
                )
        try:
            raw = await reader(scope, limit=limit, exclude_core=True)
        except TypeError:
            raw = await reader(scope, limit=limit)
        revision = await store.memory_revision()
        source_revision = await store.source_revision()
        if (str(raw.get("memory_revision")) != revision
                or raw.get("source_revision") != source_revision):
            raise ValueError("memory_read_snapshot_changed")
        if matched_raw is not None and (
            str(matched_raw.get("memory_revision")) != revision
            or matched_raw.get("source_revision") != source_revision
        ):
            raise ValueError("memory_read_snapshot_changed")
        if not _config_bool(config, "private_companion_bridge.enabled", True):
            raise ValueError("bridge_disabled")
        if authorize(request) != scope:
            raise ValueError("memory_read_authorization_changed")
        if matched_raw is None:
            raw_records = list(raw.get("records") or ())
            core_records = (
                [r for r in raw_records if getattr(r, "memory_type", "") == "core_memory"]
                if core_enabled
                else []
            )
            episodic_records = [
                r for r in raw_records if getattr(r, "memory_type", "") != "core_memory"
            ]
            return {
                **raw,
                "records": episodic_records,
                "matched_records": [],
                "recent_records": episodic_records,
                "core_records": core_records,
            }
        core_records = list(matched_raw.get("core_records") or ()) if core_enabled else []
        matched_episodic = [
            r for r in (matched_raw.get("records") or ())
            if getattr(r, "memory_type", "") != "core_memory"
        ]
        recent_episodic = [
            r for r in (raw.get("records") or ())
            if getattr(r, "memory_type", "") != "core_memory"
        ]
        composed = self._compose_query_records(
            core_records=[],
            matched_records=matched_episodic,
            recent_records=recent_episodic,
            limit=limit,
        )
        provenance = {**(raw.get("provenance") or {}), **(matched_raw.get("provenance") or {})}
        return {
            **raw,
            "records": composed,
            "matched_records": matched_episodic,
            "recent_records": recent_episodic,
            "core_records": core_records,
            "provenance": provenance,
        }

    async def _read(self, request: Any) -> dict[str, Any]:
        payload = request if isinstance(request, Mapping) else {}
        limit = _int(payload.get("limit"), 8, 1, 20)
        max_chars = _int(payload.get("max_chars"), 2400, 0, 20000)
        query = _clean(payload.get("query"), 1000)
        bundle_eval = evaluate_shared_recall_bundle(
            laya_turn_bundle=payload.get("laya_turn_bundle"),
            turn_intent_bundle=payload.get("turn_intent_bundle"),
            sources=(payload, _request_context(payload)),
            text=query,
            config=getattr(self._service, "config", None),
        )
        if bundle_eval.handled and not bundle_eval.allow:
            return {
                "items": [],
                "reason": bundle_eval.reason,
                "recall_need": "none",
                "source": bundle_eval.source,
            }
        if bundle_eval.handled and bundle_eval.recall_need == "light":
            limit = max(1, min(limit, max(2, int(round(limit * 0.6)))))
        try:
            raw = await self._authorized_records(request, limit=limit, query=query)
        except Exception as exc:
            logger.debug("[MemoryCompanion] scoped recall unavailable: %s", type(exc).__name__)
            return {"items": [], "reason": "memory_read_authorization_unavailable"}
        if not isinstance(raw, Mapping) or max_chars <= 0:
            if bundle_eval.handled:
                return {
                    "items": [],
                    "recall_need": bundle_eval.recall_need,
                    "source": bundle_eval.source,
                }
            return {"items": []}

        provenance_map = raw.get("provenance") if isinstance(raw.get("provenance"), Mapping) else {}
        items: list[dict[str, str]] = []
        used = 0

        core_records = raw.get("core_records")
        if isinstance(core_records, (list, tuple)) and core_records:
            bundle_item, bundle_size = self._build_core_memory_bundle_item(
                list(core_records),
                provenance_map=provenance_map,
                config=getattr(self._service, "config", None),
                max_chars=max_chars,
            )
            if bundle_item is not None and len(items) < limit:
                items.append(bundle_item)
                used += bundle_size

        episodic_limit = max(0, limit - len(items))
        if episodic_limit > 0:
            if "matched_records" in raw and "recent_records" in raw:
                records = self._compose_query_records(
                    core_records=[],
                    matched_records=list(raw.get("matched_records") or ()),
                    recent_records=list(raw.get("recent_records") or ()),
                    limit=episodic_limit,
                )
            else:
                raw_records = raw.get("records")
                records = list(raw_records)[:episodic_limit] if isinstance(raw_records, (list, tuple)) else []
        else:
            records = []

        for record in records:
            if len(items) >= limit:
                break
            content = _clean(getattr(record, "content", ""), 1200)
            if not content:
                continue
            provenance = provenance_map.get(record.id, {})
            item = {
                "id": _clean(record.id, 120),
                "content": content,
                "occurred_at": _clean(record.occurred_at or record.created_at, 40),
                "source": "memory_companion",
                "source_session_id": _clean(getattr(record, "session_id", ""), 200),
                "source_user_id": _clean(
                    provenance.get("user_id")
                    or (record.subject.id if record.subject.kind == "user" else record.object.id),
                    120,
                ),
                "source_bot_id": _clean(provenance.get("owner_bot_id", record.owner_bot_id), 120),
                "source_original_bot_id": _clean(record.owner_bot_id, 120),
            }
            item_size = _serialized_item_chars(item)
            if used + item_size > max_chars:
                continue
            used += item_size
            items.append(item)
        if bundle_eval.handled:
            return {
                "items": items,
                "recall_need": bundle_eval.recall_need,
                "source": bundle_eval.source,
            }
        return {"items": items}

    async def _write(self, request: Any) -> str:
        """承接 private_companion V2 后台写入（生活片段 / 主动消息 / 共同体验）。

        返回写入后的 ``memory_id`` 字符串（与 V2 ``AstrBotMemoryPush.push()`` 契约一致）；
        桥接关闭、桥接实例缺失或参数无效时返回空字符串。
        """
        config = getattr(self._service, "config", None)
        if config is None or not config.bool("private_companion_bridge.enabled", True):
            return ""
        bridge = getattr(self.plugin, "memory_companion", None)
        if bridge is None:
            return ""
        payload = request if isinstance(request, Mapping) else {}
        content = _clean(payload.get("content"), 4000)
        if not content:
            return ""
        kind = _clean(payload.get("kind"), 60).lower()
        memory_id = _clean(payload.get("memory_id"), 120)
        scope = _clean(payload.get("scope"), 40) or "unknown"
        session_id = _clean(payload.get("session_id"), 200)
        platform = _clean(payload.get("platform"), 80)
        occurred_at = _clean(payload.get("occurred_at"), 64)
        source_plugin = _clean(payload.get("source_plugin"), 80) or "astrbot_plugin_private_companion"
        raw_tags = payload.get("tags")
        tags = [_clean(tag, 80) for tag in raw_tags if isinstance(tag, str) and _clean(tag, 80)] if isinstance(raw_tags, (list, tuple)) else []
        raw_metadata = payload.get("metadata")
        metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}

        ctx_user_id, ctx_platform, ctx_bot_id = _request_identity(payload)
        ctx_fields = _extract_write_context_fields(payload)
        if not platform and (ctx_platform or ctx_fields["platform"]):
            platform = ctx_platform or ctx_fields["platform"]
        if not session_id and ctx_fields["session_id"]:
            session_id = ctx_fields["session_id"]

        explicit_runtime_self_id = (
            _clean_bot_id(payload.get("runtime_self_id"), platform)
            or _clean_bot_id(metadata.get("runtime_self_id"), platform)
            or ctx_fields["runtime_self_id"]
        )
        top_owner_bot_id = _clean_bot_id(payload.get("owner_bot_id"), platform)
        preferred_canonical = explicit_runtime_self_id or top_owner_bot_id
        resolved_owner_bot_id = (
            preferred_canonical
            or _clean_bot_id(metadata.get("owner_bot_id"), platform)
            or _clean_bot_id(metadata.get("bot_id"), platform)
            or ctx_fields["owner_bot_id"]
            or _clean_bot_id(ctx_bot_id, platform)
        )
        resolved_persona_id = _clean(
            payload.get("persona_id") or metadata.get("persona_id") or ctx_fields["persona_id"],
            96,
        )
        resolved_bot_name = _clean_real_name(
            payload.get("bot_name") or metadata.get("bot_name") or ctx_fields["bot_name"],
            120,
        )

        kwargs: dict[str, Any] = {
            "memory_id": memory_id,
            "source_plugin": source_plugin,
            "scope": scope,
            "session_id": session_id,
            "platform": platform,
            "tags": tags,
            "metadata": metadata,
        }
        if occurred_at:
            kwargs["occurred_at"] = occurred_at
        confidence = payload.get("confidence")
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            kwargs["confidence"] = float(confidence)
        importance = payload.get("importance")
        if isinstance(importance, (int, float)) and not isinstance(importance, bool):
            kwargs["importance"] = float(importance)

        try:
            if kind == "persona_life":
                writer = getattr(bridge, "record_persona_life", None)
                if not callable(writer):
                    return ""
                explicit_subject = _clean_entity_mapping(payload.get("subject"))
                if resolved_owner_bot_id:
                    if preferred_canonical:
                        prev_candidates = [
                            _clean(metadata.get("bot_id"), 120),
                            _clean(metadata.get("owner_bot_id"), 120),
                            _clean(explicit_subject.get("id"), 120)
                            if (explicit_subject and explicit_subject.get("kind") == "bot")
                            else "",
                        ]
                        prev_bot = next(
                            (tok for tok in prev_candidates if tok.startswith("bot-") and tok != resolved_owner_bot_id),
                            "",
                        )
                        if prev_bot:
                            metadata.setdefault("companion_original_bot_id", prev_bot)
                        metadata["owner_bot_id"] = resolved_owner_bot_id
                        metadata["bot_id"] = resolved_owner_bot_id
                    else:
                        if not _clean_bot_id(metadata.get("owner_bot_id"), platform):
                            metadata["owner_bot_id"] = resolved_owner_bot_id
                        if not _clean_bot_id(metadata.get("bot_id"), platform):
                            metadata["bot_id"] = resolved_owner_bot_id
                if resolved_persona_id:
                    metadata.setdefault("persona_id", resolved_persona_id)
                if explicit_subject:
                    if (
                        explicit_subject.get("kind") == "bot"
                        and resolved_owner_bot_id
                        and (
                            preferred_canonical
                            or not _clean_bot_id(explicit_subject.get("id"), platform)
                        )
                    ):
                        explicit_subject["id"] = resolved_owner_bot_id
                    kwargs["subject"] = explicit_subject
                elif resolved_owner_bot_id:
                    kwargs["subject"] = {
                        "kind": "bot",
                        "id": resolved_owner_bot_id,
                        "name": resolved_bot_name,
                        "role": "companion",
                    }
                result = await writer(content=content, **kwargs)
            elif kind == "proactive_message":
                writer = getattr(bridge, "record_proactive_message", None)
                if not callable(writer):
                    return ""
                raw_session_id = session_id
                synthetic_tail = ""
                if raw_session_id.casefold().startswith(_SYNTHETIC_PROACTIVE_PREFIX):
                    tail = raw_session_id.split(":", 2)[2].strip()
                    if tail.casefold() not in _PLACEHOLDER_IDS:
                        synthetic_tail = tail
                explicit_object = _clean_entity_mapping(payload.get("object"))
                explicit_subject = _clean_entity_mapping(payload.get("subject"))
                if scope == "unknown" and ctx_fields["scope_kind"] in {"private", "group"}:
                    scope = ctx_fields["scope_kind"]
                if synthetic_tail and scope == "unknown":
                    scope = "private"
                is_group_scope = (
                    scope == "group"
                    or ctx_fields["scope_kind"] == "group"
                    or (explicit_object is not None and explicit_object["kind"] == "group")
                )
                group_id = ""
                if is_group_scope:
                    scope = "group"
                    group_id = (
                        _clean(payload.get("group_id"), 120)
                        or _clean(metadata.get("group_id"), 120)
                        or (
                            explicit_object["id"]
                            if explicit_object and explicit_object["kind"] == "group"
                            else ""
                        )
                        or ctx_fields["group_id"]
                        or session_target_id(raw_session_id, "group")
                    )
                    if group_id.casefold() in _PLACEHOLDER_IDS:
                        group_id = ""
                    user_id = (
                        _clean(payload.get("user_id"), 120)
                        or _clean(metadata.get("user_id"), 120)
                        or (
                            explicit_object["id"]
                            if explicit_object and explicit_object["kind"] == "user"
                            else ""
                        )
                        or ctx_fields["user_id"]
                    )
                    if user_id.casefold() in _PLACEHOLDER_IDS or (group_id and user_id == group_id):
                        user_id = ""
                else:
                    user_id = (
                        _clean(payload.get("user_id"), 120)
                        or _clean(metadata.get("user_id"), 120)
                        or (
                            explicit_object["id"]
                            if explicit_object and explicit_object["kind"] == "user"
                            else ""
                        )
                        or ctx_user_id
                        or ctx_fields["user_id"]
                        or synthetic_tail
                        or session_target_id(raw_session_id, "private")
                    )
                    if user_id.casefold() in _PLACEHOLDER_IDS:
                        user_id = ""
                user_name = (
                    _clean_real_name(payload.get("user_name"), 120)
                    or _clean_real_name(metadata.get("user_name"), 120)
                    or (
                        explicit_object["name"]
                        if explicit_object and explicit_object["kind"] == "user"
                        else ""
                    )
                    or ctx_fields["user_name"]
                )
                if raw_session_id.casefold().startswith(_SYNTHETIC_PROACTIVE_PREFIX) and user_id and not is_group_scope:
                    scope = "private"
                    metadata.setdefault("synthetic_session_id", raw_session_id)
                    if platform:
                        session_id = f"{platform}:FriendMessage:{user_id}"
                kwargs["scope"] = scope
                kwargs["session_id"] = session_id
                if group_id:
                    kwargs["group_id"] = group_id
                    metadata["group_id"] = group_id
                if resolved_owner_bot_id:
                    if preferred_canonical:
                        prev_candidates = [
                            _clean(metadata.get("bot_id"), 120),
                            _clean(metadata.get("owner_bot_id"), 120),
                            _clean(explicit_subject.get("id"), 120)
                            if (explicit_subject and explicit_subject.get("kind") == "bot")
                            else "",
                        ]
                        prev_bot = next(
                            (tok for tok in prev_candidates if tok.startswith("bot-") and tok != resolved_owner_bot_id),
                            "",
                        )
                        if prev_bot:
                            metadata.setdefault("companion_original_bot_id", prev_bot)
                        metadata["owner_bot_id"] = resolved_owner_bot_id
                        metadata["bot_id"] = resolved_owner_bot_id
                    else:
                        if not _clean_bot_id(metadata.get("owner_bot_id"), platform):
                            metadata["owner_bot_id"] = resolved_owner_bot_id
                        if not _clean_bot_id(metadata.get("bot_id"), platform):
                            metadata["bot_id"] = resolved_owner_bot_id
                if resolved_persona_id:
                    metadata["persona_id"] = resolved_persona_id
                if user_id:
                    metadata["user_id"] = user_id
                elif is_group_scope and group_id and _clean(metadata.get("user_id"), 120) == group_id:
                    metadata.pop("user_id", None)
                if user_name:
                    metadata["user_name"] = user_name
                if resolved_bot_name:
                    metadata.setdefault("bot_name", resolved_bot_name)
                explicit_visibility = _clean(payload.get("visibility"), 40).lower()
                if explicit_visibility in {"private_pair", "bot_self", "group_public", "shareable"}:
                    kwargs["visibility"] = explicit_visibility
                elif scope == "private" and user_id:
                    kwargs["visibility"] = "private_pair"
                if explicit_subject:
                    if (
                        explicit_subject.get("kind") == "bot"
                        and resolved_owner_bot_id
                        and (
                            preferred_canonical
                            or not _clean_bot_id(explicit_subject.get("id"), platform)
                        )
                    ):
                        explicit_subject["id"] = resolved_owner_bot_id
                    kwargs["subject"] = explicit_subject
                elif resolved_owner_bot_id or resolved_bot_name:
                    kwargs["subject"] = {
                        "kind": "bot",
                        "id": resolved_owner_bot_id or "self",
                        "name": resolved_bot_name,
                        "role": "companion",
                    }
                if explicit_object:
                    if explicit_object["kind"] == "user" and not explicit_object["name"] and user_name:
                        explicit_object["name"] = user_name
                    kwargs["object"] = explicit_object
                elif scope == "group" and group_id:
                    kwargs["object"] = {
                        "kind": "group",
                        "id": group_id,
                        "name": "",
                        "role": "proactive_target",
                    }
                elif scope == "private" and user_id:
                    kwargs["object"] = {
                        "kind": "user",
                        "id": user_id,
                        "name": user_name,
                        "role": "proactive_target",
                    }
                result = await writer(content=content, **kwargs)
            elif kind == "shared_experience":
                writer = getattr(bridge, "record_event", None)
                if not callable(writer):
                    return ""
                memory_type = _clean(metadata.get("memory_type"), 60) or "shared_experience"
                meta_owner_clean = _clean_bot_id(metadata.get("owner_bot_id"), platform)
                raw_bot_id = _clean_bot_id(metadata.get("bot_id"), platform) or _clean_bot_id(ctx_bot_id, platform)
                if preferred_canonical:
                    subject_bot_id = preferred_canonical
                    prev_bot = next(
                        (
                            tok
                            for tok in (raw_bot_id, meta_owner_clean)
                            if tok.startswith("bot-") and tok != preferred_canonical
                        ),
                        "",
                    )
                    if prev_bot:
                        metadata.setdefault("companion_original_bot_id", prev_bot)
                    metadata["owner_bot_id"] = preferred_canonical
                    metadata["bot_id"] = preferred_canonical
                else:
                    subject_bot_id = raw_bot_id or meta_owner_clean or "self"
                    if not meta_owner_clean and subject_bot_id != "self":
                        metadata["owner_bot_id"] = subject_bot_id
                    if not _clean_bot_id(metadata.get("bot_id"), platform) and subject_bot_id != "self":
                        metadata["bot_id"] = subject_bot_id
                bot_name = _clean(metadata.get("bot_name"), 120)
                user_id = _clean(metadata.get("user_id"), 120) or ctx_user_id or session_id
                user_name = _clean(metadata.get("user_name"), 120)
                kwargs.update(
                    {
                        "memory_type": memory_type,
                        "scope": "private",
                        "visibility": "private_pair",
                        "sayability": "direct",
                        "reality_level": "bot_action",
                        "lifecycle": "stable_memory",
                        "review_status": "auto",
                        "subject": {
                            "kind": "bot",
                            "id": subject_bot_id,
                            "name": bot_name,
                            "role": "companion",
                        },
                    }
                )
                if user_id:
                    kwargs["object"] = {
                        "kind": "user",
                        "id": user_id,
                        "name": user_name,
                        "role": "shared_experience_partner",
                    }
                result = await writer(content=content, **kwargs)
            else:
                return ""
        except Exception as exc:
            logger.debug("[MemoryCompanion] companion write failed: %s", type(exc).__name__)
            return ""
        return result if isinstance(result, str) else ""

    async def _summary(self, request: Any) -> dict[str, Any]:
        try:
            raw = await self._authorized_records(request, limit=0)
            category = self._service._user_memory_category
            counts = {key: 0 for key in (*SUMMARY_CATEGORIES, "total")}
            for memory_type, count in raw["type_counts"].items():
                counts[category(memory_type)] += count
                counts["total"] += count
            return {"state": "ready", "ok": True, "counts": counts}
        except Exception as exc:
            logger.debug("[MemoryCompanion] scoped summary unavailable: %s", type(exc).__name__)
            return {"state": "unavailable", "ok": False, "reason": "memory_read_authorization_unavailable"}


_SAFE_DENIAL_REASONS = frozenset({
    "unregistered_provider",
    "caller_credential_required",
    "caller_credential_mismatch",
    "provider_inactive",
    "provider_permission_denied",
    "provider_revoked",
    "caller_mismatch",
    "lease_not_found",
    "lease_expired",
    "link_revoked",
    "persona_switched",
    "scope_changed",
    "revoked_or_changed",
    "host_stopped",
    "non_private_session",
    "session_unconfirmed",
    "session_mismatch",
    "account_instance_mismatch",
    "account_instance_unavailable",
    "account_instance_changed",
    "role_mismatch",
    "host_session_unverified",
    "scope_ambiguous",
    "access_denied",
})


def _extract_denial_reason(raw: Any, default: str = "") -> str:
    if isinstance(raw, Mapping):
        for key in ("reason", "error", "code"):
            candidate = _clean(raw.get(key), 80)
            if candidate in _SAFE_DENIAL_REASONS:
                return candidate
    return default


def _callable_accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _resolve_caller_credentials(service: Any) -> tuple[str, str, Any | None]:
    linkage = getattr(service, "_companion_linkage", None)
    if linkage is not None:
        provider_id = _clean(getattr(linkage, "provider_id", ""), 120) or PROVIDER_ID
        registration_id = _clean(getattr(linkage, "registration_id", ""), 160)
        return provider_id, registration_id, linkage
    return PROVIDER_ID, "", None


def _linked_scope_lease_cache(service: Any, *, create: bool = False) -> dict[str, dict[str, Any]] | None:
    if service is None:
        return None
    cache = getattr(service, "_linked_scope_leases", None)
    if isinstance(cache, dict):
        return cache
    if not create:
        return None
    cache = {}
    try:
        setattr(service, "_linked_scope_leases", cache)
    except Exception:
        return None
    return cache


def _remember_linked_scope_lease(service: Any, session_id: str, scope: Mapping[str, Any]) -> None:
    cache = _linked_scope_lease_cache(service, create=True)
    if cache is None or not session_id:
        return
    entry: dict[str, Any] = {
        "lease_id": _clean(scope.get("lease_id"), 160),
        "group_id": _clean(scope.get("group_id"), 120),
        "persona_id": _clean(scope.get("persona_id"), 96),
    }
    role_id = _clean(scope.get("role_id"), 120)
    if role_id:
        entry["role_id"] = role_id
    account_id = _clean(scope.get("account_id"), 120)
    if account_id:
        entry["account_id"] = account_id
    owner_bot_id = _clean(scope.get("owner_bot_id"), 120)
    if owner_bot_id:
        entry["owner_bot_id"] = owner_bot_id
    expires_at = _scope_expires_at(scope)
    if expires_at is not None:
        entry["expires_at"] = expires_at
    cache[session_id] = entry
    while len(cache) > 128:
        cache.pop(next(iter(cache)), None)


def _clear_cached_linked_scope_lease(service: Any, session_id: str) -> None:
    cache = _linked_scope_lease_cache(service, create=False)
    if cache is not None and session_id:
        cache.pop(session_id, None)


def _clear_cached_linked_scope_leases(service: Any) -> None:
    cache = _linked_scope_lease_cache(service, create=False)
    if cache is not None:
        cache.clear()


def get_cached_linked_scope_lease(service: Any, session_id: str) -> dict[str, Any] | None:
    """Return a shallow copy of the currently cached active linked lease metadata for ``session_id``."""
    cache = _linked_scope_lease_cache(service, create=False)
    if cache is None or not session_id:
        return None
    entry = cache.get(session_id)
    return dict(entry) if isinstance(entry, dict) else None


async def _invoke_acquire_linked_scope(
    host: Any,
    session_id: str,
    *,
    purpose: str,
    caller_provider_id: str,
    registration_id: str,
    account_id: str = "",
    role_id: str = "",
) -> Any:
    acquirer = getattr(host, "acquire_linked_memory_scope", None)
    if not callable(acquirer):
        return None
    kwargs: dict[str, Any] = {"purpose": purpose}
    if _callable_accepts_kwarg(acquirer, "caller_provider_id"):
        kwargs["caller_provider_id"] = caller_provider_id
    if _callable_accepts_kwarg(acquirer, "registration_id"):
        kwargs["registration_id"] = registration_id
    if account_id and _callable_accepts_kwarg(acquirer, "account_id"):
        kwargs["account_id"] = account_id
    if role_id and _callable_accepts_kwarg(acquirer, "role_id"):
        kwargs["role_id"] = role_id
    return await _maybe_await(acquirer(session_id, **kwargs))


async def _invoke_validate_linked_scope(
    host: Any,
    lease_id: str,
    *,
    caller_provider_id: str,
    registration_id: str,
    session_id: str = "",
    account_id: str = "",
    role_id: str = "",
) -> Any:
    validator = getattr(host, "validate_linked_memory_scope", None)
    if not callable(validator):
        return None
    kwargs: dict[str, Any] = {}
    if _callable_accepts_kwarg(validator, "caller_provider_id"):
        kwargs["caller_provider_id"] = caller_provider_id
    if _callable_accepts_kwarg(validator, "registration_id"):
        kwargs["registration_id"] = registration_id
    if session_id and _callable_accepts_kwarg(validator, "session_id"):
        kwargs["session_id"] = session_id
    if account_id and _callable_accepts_kwarg(validator, "account_id"):
        kwargs["account_id"] = account_id
    if role_id and _callable_accepts_kwarg(validator, "role_id"):
        kwargs["role_id"] = role_id
    return await _maybe_await(validator(lease_id, **kwargs))


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _discover_linked_scope_host(context: Any) -> Any | None:
    """Locate a pure-dict ``acquire_linked_memory_scope`` host on registry or extension_api."""
    if context is None:
        return None
    registry = getattr(context, REGISTRY_ATTRIBUTE, None)
    if callable(getattr(registry, "acquire_linked_memory_scope", None)):
        return registry
    get_stars = getattr(context, "get_all_stars", None)
    if callable(get_stars):
        try:
            stars = get_stars() or ()
        except Exception:
            stars = ()
        for star in stars:
            star_obj = getattr(star, "star_cls", None) or star
            ext_api = getattr(star_obj, "extension_api", None)
            if callable(getattr(ext_api, "acquire_linked_memory_scope", None)):
                return ext_api
    return None


def _scope_expires_at(scope: Mapping[str, Any]) -> float | None:
    raw = scope.get("expires_at")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val


def _scope_is_expired(scope: Mapping[str, Any], *, now: float | None = None) -> bool:
    expires_at = _scope_expires_at(scope)
    if expires_at is None:
        return False
    current = time.time() if now is None else now
    return current >= expires_at


def _normalize_linked_scope(
    raw: Any,
    *,
    current_session_id: str,
    expected_account_id: str = "",
    now: float | None = None,
) -> tuple[dict[str, Any], tuple[Any, ...]] | None:
    """Validate pure-dict ``companion.linked-memory-read.v1`` lease scope and compute fingerprint."""
    if not isinstance(raw, Mapping):
        return None
    if raw.get("schema") != LINKED_MEMORY_SCOPE_SCHEMA:
        return None
    if _scope_is_expired(raw, now=now):
        return None
    top_session_id = _clean(raw.get("session_id"), 200)
    if top_session_id and top_session_id != current_session_id:
        return None
    persona_id = _clean(raw.get("persona_id"), 96)
    reader_user_id = _clean(raw.get("reader_user_id"), 120)
    raw_members = raw.get("members")
    if not persona_id or not reader_user_id or not isinstance(raw_members, (list, tuple)):
        return None
    if not 1 <= len(raw_members) <= 16:
        return None

    normalized_members: list[dict[str, Any]] = []
    member_signatures: list[tuple[Any, ...]] = []
    current_session_members: list[dict[str, Any]] = []
    for item in raw_members:
        if not isinstance(item, Mapping):
            return None
        session_id = _clean(item.get("session_id"), 200)
        platform = _clean(item.get("platform"), 80)
        native_account_id = _clean(item.get("native_account_id"), 120)
        bot_id = _clean(item.get("bot_id"), 120)
        account_id = _clean(item.get("account_id"), 120)
        if (
            not session_id
            or not platform
            or not native_account_id
            or not bot_id
            or not account_id
            or not session_id.startswith(platform + ":")
        ):
            return None
        raw_since = item.get("since")
        since = _clean(raw_since, 80) if isinstance(raw_since, str) and raw_since.strip() else None
        raw_identity = item.get("memory_identity")
        identity_map = dict(raw_identity) if isinstance(raw_identity, Mapping) else {}
        owner_bot_id = _clean(
            identity_map.get("owner_bot_id") or account_id or bot_id, 120
        )
        platform_name = _clean(identity_map.get("platform_name"), 80)
        if not owner_bot_id or owner_bot_id == "self":
            return None
        clean_identity: dict[str, Any] = {"owner_bot_id": owner_bot_id}
        if platform_name:
            clean_identity["platform_name"] = platform_name
        clean_member: dict[str, Any] = {
            "session_id": session_id,
            "platform": platform,
            "native_account_id": native_account_id,
            "bot_id": bot_id,
            "account_id": account_id,
            "since": since,
            "memory_identity": clean_identity,
        }
        normalized_members.append(clean_member)
        member_signatures.append(
            (session_id, platform, native_account_id, bot_id, account_id, since or "", owner_bot_id, platform_name)
        )
        if session_id == current_session_id:
            current_session_members.append(clean_member)

    if not current_session_members:
        return None

    lease_id = _clean(raw.get("lease_id"), 160)
    group_id = _clean(raw.get("group_id"), 120)
    role_id = _clean(raw.get("role_id"), 120)
    top_account_id = _clean(raw.get("account_id"), 120)
    top_bot_id = _clean(raw.get("bot_id"), 120)
    top_owner_bot_id = _clean(raw.get("owner_bot_id"), 120)

    if top_account_id and not any(m["account_id"] == top_account_id for m in current_session_members):
        return None
    if top_bot_id and not any(m["bot_id"] == top_bot_id for m in current_session_members):
        return None
    if top_owner_bot_id and not any(
        m["memory_identity"]["owner_bot_id"] == top_owner_bot_id for m in current_session_members
    ):
        return None
    clean_expected_account = _clean(expected_account_id, 120)
    if clean_expected_account:
        top_ids = {x for x in (top_account_id, top_owner_bot_id, top_bot_id) if x}
        if top_ids and clean_expected_account not in top_ids:
            return None
        if not any(
            clean_expected_account
            in (m["account_id"], m["bot_id"], m["memory_identity"]["owner_bot_id"])
            for m in current_session_members
        ):
            return None

    acl_revision = raw.get("acl_revision")
    acl_rev_str = "" if acl_revision is None else str(acl_revision).strip()[:120]
    revision = raw.get("revision")
    rev_str = "" if revision is None else str(revision).strip()[:120]

    normalized_scope: dict[str, Any] = {
        "schema": LINKED_MEMORY_SCOPE_SCHEMA,
        "persona_id": persona_id,
        "reader_user_id": reader_user_id,
        "members": normalized_members,
    }
    if top_session_id:
        normalized_scope["session_id"] = top_session_id
    if lease_id:
        normalized_scope["lease_id"] = lease_id
    expires_at = _scope_expires_at(raw)
    if expires_at is not None:
        normalized_scope["expires_at"] = expires_at
    if acl_rev_str:
        normalized_scope["acl_revision"] = acl_revision
    if rev_str:
        normalized_scope["revision"] = revision
    if group_id:
        normalized_scope["group_id"] = group_id
    if role_id:
        normalized_scope["role_id"] = role_id
    if top_account_id:
        normalized_scope["account_id"] = top_account_id
    if top_bot_id:
        normalized_scope["bot_id"] = top_bot_id
    if top_owner_bot_id:
        normalized_scope["owner_bot_id"] = top_owner_bot_id

    fingerprint = (
        LINKED_MEMORY_SCOPE_SCHEMA,
        top_session_id or current_session_id,
        top_account_id,
        top_bot_id,
        top_owner_bot_id,
        persona_id,
        role_id,
        reader_user_id,
        acl_rev_str,
        rev_str,
        tuple(sorted(member_signatures)),
    )
    return normalized_scope, fingerprint


async def _search_sibling_candidate_ids(
    service: Any,
    members: list[dict[str, Any]],
    persona_id: str,
    query: str,
    *,
    limit: int,
    timeout_seconds: float = _FOREGROUND_LINKED_SEARCH_TIMEOUT_SECONDS,
) -> tuple[list[str], dict[str, float]]:
    """Run bounded strict-session semantic/keyword search across authorized sibling members."""
    search = getattr(service, "search_context_slots", None)
    if not callable(search) or not query or not persona_id:
        return [], {}
    deadline = time.monotonic() + max(0.2, float(timeout_seconds))
    scored: dict[str, float] = {}
    seen_sessions: set[str] = set()
    per_member_top_k = max(limit, 6)
    for member in members[:8]:
        session_id = _clean(member.get("session_id"), 200)
        user_id = _clean(member.get("native_account_id"), 120)
        platform = _clean(member.get("platform"), 80)
        identity = member.get("memory_identity") if isinstance(member.get("memory_identity"), Mapping) else {}
        owner_bot_id = _clean(identity.get("owner_bot_id") or member.get("account_id") or member.get("bot_id"), 120)
        if not session_id or session_id in seen_sessions or not user_id or not owner_bot_id or owner_bot_id == "self":
            continue
        seen_sessions.add(session_id)
        remaining = deadline - time.monotonic()
        if remaining <= 0.08:
            break
        member_ctx = SessionContext(
            session_id=session_id,
            scope="private",
            platform=platform,
            user_id=user_id,
            bot_id=owner_bot_id,
            persona_id=persona_id,
            message_text=query,
            strict_session_only=True,
        )
        try:
            results, _blocked, _slot_map = await asyncio.wait_for(
                search(query, member_ctx, per_member_top_k),
                timeout=remaining,
            )
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, Exception) as exc:
            logger.debug("[MemoryCompanion] foreground linked search skipped: %s", type(exc).__name__)
            continue
        for item in results or ():
            memory = getattr(item, "memory", None)
            memory_id = _clean(getattr(memory, "id", ""), 120)
            if not memory_id:
                continue
            try:
                score = float(getattr(item, "score", 0.0) or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            if memory_id not in scored or score > scored[memory_id]:
                scored[memory_id] = score
    ranked = sorted(scored.items(), key=lambda pair: (-pair[1], pair[0]))
    return [memory_id for memory_id, _score in ranked[: min(32, max(limit * 2, 12))]], scored


async def _revalidate_linked_scope(
    host: Any,
    session_id: str,
    scope: Mapping[str, Any],
    expected_fingerprint: tuple[Any, ...],
    *,
    purpose: str,
    caller_provider_id: str = PROVIDER_ID,
    registration_id: str = "",
    account_id: str = "",
    role_id: str = "",
    expected_account_id: str = "",
    linkage: Any = None,
) -> tuple[bool, str]:
    """Re-verify lease validity, caller registration, and scope fingerprint after async DB reads."""
    if linkage is not None:
        if not getattr(linkage, "registered", False):
            return False, "unregistered_provider"
        if registration_id and _clean(getattr(linkage, "registration_id", ""), 160) != registration_id:
            return False, "provider_revoked"
    if _scope_is_expired(scope):
        return False, "lease_expired"
    lease_id = _clean(scope.get("lease_id"), 160)
    validator = getattr(host, "validate_linked_memory_scope", None)
    try:
        if lease_id and callable(validator):
            rechecked = await _invoke_validate_linked_scope(
                host,
                lease_id,
                caller_provider_id=caller_provider_id,
                registration_id=registration_id,
                session_id=session_id,
                account_id=account_id,
                role_id=role_id,
            )
        else:
            acquirer = getattr(host, "acquire_linked_memory_scope", None)
            if not callable(acquirer):
                return False, "revoked_or_changed"
            rechecked = await _invoke_acquire_linked_scope(
                host,
                session_id,
                purpose=purpose,
                caller_provider_id=caller_provider_id,
                registration_id=registration_id,
                account_id=account_id,
                role_id=role_id,
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        err_code = _clean(str(exc), 80)
        return False, (err_code if err_code in _SAFE_DENIAL_REASONS else "revoked_or_changed")
    parsed = _normalize_linked_scope(
        rechecked,
        current_session_id=session_id,
        expected_account_id=expected_account_id,
    )
    if parsed is None:
        return False, _extract_denial_reason(rechecked, "revoked_or_changed")
    _scope_after, fp_after = parsed
    if fp_after != expected_fingerprint:
        if _scope_after.get("persona_id") != scope.get("persona_id") or _scope_after.get("role_id") != scope.get("role_id"):
            return False, "persona_switched"
        if (
            _scope_after.get("account_id") != scope.get("account_id")
            or _scope_after.get("owner_bot_id") != scope.get("owner_bot_id")
            or _scope_after.get("bot_id") != scope.get("bot_id")
        ):
            return False, "account_instance_changed"
        return False, "revoked_or_changed"
    return True, ""


@dataclass(frozen=True, slots=True)
class ForegroundLinkedLeaseVerification:
    """In-memory verification handle proving sibling memory IDs remain lease-authorized at publish time."""

    host: Any
    session_id: str
    purpose: str
    scope: dict[str, Any]
    sibling_auth: dict[str, Any]
    fingerprint: tuple[Any, ...]
    authorized_ids: frozenset[str]
    caller_provider_id: str = PROVIDER_ID
    registration_id: str = ""
    account_id: str = ""
    role_id: str = ""
    expected_account_id: str = ""
    linkage: Any = None
    service: Any = None

    async def revalidate(self, store: Any, config: Any, required_ids: set[str] | frozenset[str]) -> bool:
        if not required_ids:
            return True
        if not required_ids.issubset(self.authorized_ids):
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        if config is None or not config.bool("private_companion_bridge.enabled", True):
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        still_valid, _reason = await _revalidate_linked_scope(
            self.host,
            self.session_id,
            self.scope,
            self.fingerprint,
            purpose=self.purpose,
            caller_provider_id=self.caller_provider_id,
            registration_id=self.registration_id,
            account_id=self.account_id,
            role_id=self.role_id,
            expected_account_id=self.expected_account_id,
            linkage=self.linkage,
        )
        if not still_valid:
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        by_ids_reader = getattr(store, "read_authorized_linked_memories_by_ids", None)
        if not callable(by_ids_reader):
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        try:
            checked = await by_ids_reader(
                self.sibling_auth,
                sorted(required_ids),
                include_core_limit=0,
            )
            current_rev = await store.memory_revision()
            current_src_rev = await store.source_revision()
        except asyncio.CancelledError:
            raise
        except Exception:
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        if (
            str(checked.get("memory_revision")) != str(current_rev)
            or checked.get("source_revision") != current_src_rev
        ):
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        verified_ids = {
            _clean(getattr(rec, "id", ""), 120)
            for rec in (checked.get("records") or ())
            if _clean(getattr(rec, "id", ""), 120)
        }
        if not required_ids.issubset(verified_ids):
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        final_valid, _final_reason = await _revalidate_linked_scope(
            self.host,
            self.session_id,
            self.scope,
            self.fingerprint,
            purpose=self.purpose,
            caller_provider_id=self.caller_provider_id,
            registration_id=self.registration_id,
            account_id=self.account_id,
            role_id=self.role_id,
            expected_account_id=self.expected_account_id,
            linkage=self.linkage,
        )
        if not final_valid:
            _clear_cached_linked_scope_lease(self.service, self.session_id)
            return False
        return True


async def pull_foreground_linked_memories(
    service: Any,
    ctx: SessionContext,
    *,
    query: str,
    limit: int = 4,
    exclude_ids: set[str] | frozenset[str] = frozenset(),
    purpose: str = "recall",
) -> tuple[list[SearchResult], dict[str, Any]]:
    """Pull authorized sibling-account private memories on foreground ``on_llm_request``.

    Bridges the gap when ``handles_model_memory=True`` (where the companion host
    defers foreground memory injection to MemoryCompanion). Uses the pure-dict
    ``acquire_linked_memory_scope`` / ``validate_linked_memory_scope`` contract
    and revalidates both DB snapshot revisions and lease state after async I/O
    so revocations take effect immediately with zero stale leakage.
    """
    results, meta, _verification = await pull_foreground_linked_memories_with_verification(
        service,
        ctx,
        query=query,
        limit=limit,
        exclude_ids=exclude_ids,
        purpose=purpose,
    )
    return results, meta


async def pull_foreground_linked_memories_with_verification(
    service: Any,
    ctx: SessionContext,
    *,
    query: str,
    limit: int = 4,
    exclude_ids: set[str] | frozenset[str] = frozenset(),
    purpose: str = "recall",
) -> tuple[list[SearchResult], dict[str, Any], ForegroundLinkedLeaseVerification | None]:
    """Pull sibling private memories along with a publish-time lease verification handle."""
    if ctx.scope != "private" or not ctx.session_id or limit <= 0:
        return [], {}, None
    config = getattr(service, "config", None)
    if config is None:
        return [], {}, None
    if not config.bool("private_companion_bridge.enabled", True):
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        return [], {}, None
    if not config.bool("memory_injection.enabled", True):
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        return [], {}, None
    host = _discover_linked_scope_host(getattr(service, "context", None))
    if host is None:
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        return [], {}, None

    caller_provider_id, registration_id, linkage = _resolve_caller_credentials(service)
    if linkage is not None and not getattr(linkage, "registered", False):
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        return [], {"state": "unregistered_provider"}, None

    caller_account_id = _clean_bot_id(getattr(ctx, "bot_id", ""), getattr(ctx, "platform", ""))
    try:
        raw_scope = await _invoke_acquire_linked_scope(
            host,
            ctx.session_id,
            purpose=purpose,
            caller_provider_id=caller_provider_id,
            registration_id=registration_id,
            account_id=caller_account_id,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        logger.debug("[MemoryCompanion] acquire_linked_memory_scope failed: %s", type(exc).__name__)
        err_code = _clean(str(exc), 80)
        return [], ({"state": err_code} if err_code in _SAFE_DENIAL_REASONS else {}), None

    parsed = _normalize_linked_scope(
        raw_scope,
        current_session_id=ctx.session_id,
        expected_account_id=caller_account_id,
    )
    if parsed is None:
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        denial_reason = _extract_denial_reason(raw_scope, "")
        return [], ({"state": denial_reason} if denial_reason else {}), None
    scope, scope_fingerprint = parsed
    verified_account_id = _clean(scope.get("account_id") or scope.get("owner_bot_id") or caller_account_id, 120)
    verified_role_id = _clean(scope.get("role_id"), 120)
    sibling_members = [m for m in scope["members"] if m["session_id"] != ctx.session_id]
    if not sibling_members:
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        return [], {"state": "self_only", "member_count": 1}, None

    store = getattr(service, "store", None)
    reader = getattr(store, "read_authorized_linked_memories", None)
    if not callable(reader):
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        return [], {}, None

    sibling_auth = {**scope, "members": sibling_members}
    clean_query = _clean(query, 1000)
    safe_limit = max(1, min(12, int(limit)))
    score_by_id: dict[str, float] = {}
    matched_raw: dict[str, Any] | None = None
    try:
        by_ids_reader = getattr(store, "read_authorized_linked_memories_by_ids", None)
        if clean_query and callable(by_ids_reader):
            candidate_ids, score_by_id = await _search_sibling_candidate_ids(
                service,
                sibling_members,
                scope["persona_id"],
                clean_query,
                limit=safe_limit,
            )
            core_quota = min(2, max(1, safe_limit // 2))
            if candidate_ids or core_quota > 0:
                matched_raw = await by_ids_reader(
                    sibling_auth,
                    candidate_ids,
                    include_core_limit=core_quota,
                )
        recent_raw = await reader(sibling_auth, limit=safe_limit)
        revision = await store.memory_revision()
        source_revision = await store.source_revision()
        if (
            str(recent_raw.get("memory_revision")) != str(revision)
            or recent_raw.get("source_revision") != source_revision
        ):
            _clear_cached_linked_scope_lease(service, ctx.session_id)
            return [], {"state": "snapshot_changed"}, None
        if matched_raw is not None and (
            str(matched_raw.get("memory_revision")) != str(revision)
            or matched_raw.get("source_revision") != source_revision
        ):
            _clear_cached_linked_scope_lease(service, ctx.session_id)
            return [], {"state": "snapshot_changed"}, None
        if not config.bool("private_companion_bridge.enabled", True):
            _clear_cached_linked_scope_lease(service, ctx.session_id)
            return [], {"state": "bridge_disabled"}, None
        still_valid, revalidate_reason = await _revalidate_linked_scope(
            host,
            ctx.session_id,
            scope,
            scope_fingerprint,
            purpose=purpose,
            caller_provider_id=caller_provider_id,
            registration_id=registration_id,
            account_id=verified_account_id,
            role_id=verified_role_id,
            expected_account_id=caller_account_id,
            linkage=linkage,
        )
        if not still_valid:
            _clear_cached_linked_scope_lease(service, ctx.session_id)
            return [], {"state": revalidate_reason or "revoked_or_changed"}, None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _clear_cached_linked_scope_lease(service, ctx.session_id)
        logger.debug("[MemoryCompanion] foreground linked memory pull skipped: %s", type(exc).__name__)
        return [], {"state": "unavailable"}, None

    _remember_linked_scope_lease(service, ctx.session_id, scope)

    if matched_raw is not None:
        composed = CompanionMemoryLinkage._compose_query_records(
            core_records=list(matched_raw.get("core_records") or ()),
            matched_records=list(matched_raw.get("records") or ()),
            recent_records=list(recent_raw.get("records") or ()),
            limit=safe_limit + len(exclude_ids),
        )
    else:
        composed = list(recent_raw.get("records") or ())

    linked_results: list[SearchResult] = []
    seen = set(exclude_ids)
    for idx, record in enumerate(composed):
        record_id = _clean(getattr(record, "id", ""), 120)
        if not record_id or record_id in seen:
            continue
        seen.add(record_id)
        base_score = score_by_id.get(record_id)
        if base_score is None:
            base_score = max(1.2, 1.45 - idx * 0.05)
        linked_results.append(
            SearchResult(
                memory=record,
                score=float(base_score),
                reason="linked_account_scope",
            )
        )
        if len(linked_results) >= safe_limit:
            break

    meta = {
        "state": "active",
        "member_count": len(scope["members"]),
        "sibling_count": len(sibling_members),
        "added_count": len(linked_results),
        "group_id": scope.get("group_id", ""),
    }
    verification = (
        ForegroundLinkedLeaseVerification(
            host=host,
            session_id=ctx.session_id,
            purpose=purpose,
            scope=scope,
            sibling_auth=sibling_auth,
            fingerprint=scope_fingerprint,
            authorized_ids=frozenset(r.memory.id for r in linked_results),
            caller_provider_id=caller_provider_id,
            registration_id=registration_id,
            account_id=verified_account_id,
            role_id=verified_role_id,
            expected_account_id=caller_account_id,
            linkage=linkage,
            service=service,
        )
        if linked_results
        else None
    )
    return linked_results, meta, verification


__all__ = [
    "CompanionMemoryLinkage",
    "ForegroundLinkedLeaseVerification",
    "LINKED_MEMORY_SCOPE_SCHEMA",
    "PROVIDER_API_VERSION",
    "PROVIDER_ID",
    "REGISTRY_ATTRIBUTE",
    "get_cached_linked_scope_lease",
    "pull_foreground_linked_memories",
    "pull_foreground_linked_memories_with_verification",
]
