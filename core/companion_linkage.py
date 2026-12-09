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
import json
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
from .laya_turn_bundle import evaluate_shared_recall_bundle
from .memory_revision import current_memory
from .models import SessionContext

REGISTRY_ATTRIBUTE = "_private_companion_memory_providers"
PROVIDER_API_VERSION = "companion.external-memory.v1"
PROVIDER_ID = "memory_companion"
DISPLAY_NAME = "我会牢牢记住你"
SUMMARY_CATEGORIES = ("profile", "preference", "relationship", "private_conversation", "other")
_QUERY_SEARCH_TIMEOUT_SECONDS = 3.0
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
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter(key, default)
        except Exception:
            return default
        return default if value is None else value
    return default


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
        "owner_bot_id": account_id or bot_id,
        "bot_id": bot_id or account_id,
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

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._registration_id = ""
        self._registry: Any = None
        self._task: asyncio.Task | None = None
        self._last_reason = ""

    # -- 状态 ---------------------------------------------------------------

    @property
    def registered(self) -> bool:
        return bool(self._registration_id)

    @property
    def _service(self) -> Any:
        return getattr(self.plugin, "service", None)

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

    def status(self) -> dict[str, Any]:
        return {
            "registered": bool(self._registration_id),
            "provider_id": PROVIDER_ID if self._registration_id else "",
            "registry_present": self._registry is not None,
            "handles_model_memory": self._handles_model_memory() if self._registration_id else False,
            "last_reason": getattr(self, "_last_reason", ""),
        }

    # -- 注册 / 注销 --------------------------------------------------------

    def register(self) -> bool:
        """尝试注册。注册表不存在（private_companion 未加载）时返回 False。"""

        if self._registration_id:
            return True
        context = getattr(self.plugin, "context", None)
        if context is None:
            self._last_reason = "no_context"
            return False
        registry = getattr(context, REGISTRY_ATTRIBUTE, None)
        register = getattr(registry, "register", None)
        if not callable(register):
            self._last_reason = "no_registry"
            return False
        try:
            registration_id = register(
                PROVIDER_ID,
                plugin=self.plugin,
                read=self._read,
                write=self._write,
                summary=self._summary,
                display_name=DISPLAY_NAME,
                priority=10,
                handles_model_memory=self._handles_model_memory(),
                timeout_seconds=5.0,
                linked_memory_read=True,
            )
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
        logger.info(
            "[MemoryCompanion] 已向 private_companion 注册外部记忆 provider id=%s",
            PROVIDER_ID,
        )
        return True

    def unregister(self) -> None:
        registry, registration_id = self._registry, self._registration_id
        self._registry = None
        self._registration_id = ""
        if registry is None or not registration_id:
            return
        try:
            unregister = getattr(registry, "unregister", None)
            if callable(unregister):
                unregister(registration_id)
        except Exception as exc:
            logger.debug("[MemoryCompanion] private_companion provider 注销失败: %s", exc)

    def start(self) -> None:
        """先同步注册一次，失败再挂后台重试（private_companion 可能晚加载）。"""

        if self._task is not None and not self._task.done():
            return
        try:
            first_ok = self.register()
        except Exception as exc:  # 注册失败不阻断插件
            first_ok = False
            logger.info("[MemoryCompanion] companion linkage 首次注册异常: %s", exc)
        if first_ok:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            logger.info("[MemoryCompanion] companion linkage 无事件循环，跳过重试: %s", exc)
            return
        self._task = loop.create_task(self._register_with_retry())
        logger.info("[MemoryCompanion] companion linkage 已排队后台重试注册")

    async def _register_with_retry(self) -> None:
        logger.info("[MemoryCompanion] companion linkage 重试任务启动")
        for attempt in range(30):
            if self.register():
                return
            if attempt in (0, 29):
                logger.info(
                    "[MemoryCompanion] private_companion provider 注册重试 %s/30 未成功: %s",
                    attempt + 1,
                    getattr(self, "_last_reason", "") or "unknown",
                )
            await asyncio.sleep(10.0)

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
        deadline = time.monotonic() + _QUERY_SEARCH_TIMEOUT_SECONDS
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

        resolved_owner_bot_id = (
            _clean_bot_id(payload.get("owner_bot_id"), platform)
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
                if resolved_owner_bot_id:
                    metadata.setdefault("owner_bot_id", resolved_owner_bot_id)
                    metadata.setdefault("bot_id", resolved_owner_bot_id)
                if resolved_persona_id:
                    metadata.setdefault("persona_id", resolved_persona_id)
                explicit_subject = _clean_entity_mapping(payload.get("subject"))
                if explicit_subject:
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
                    metadata["owner_bot_id"] = resolved_owner_bot_id
                    metadata.setdefault("bot_id", resolved_owner_bot_id)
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
                    if not _clean_bot_id(explicit_subject.get("id"), platform) and resolved_owner_bot_id:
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
                owner_bot_id = _clean(metadata.get("owner_bot_id"), 120)
                raw_bot_id = _clean(metadata.get("bot_id"), 120) or ctx_bot_id
                platform_norm = platform.casefold()
                if raw_bot_id and raw_bot_id.casefold() != platform_norm:
                    subject_bot_id = raw_bot_id
                else:
                    subject_bot_id = owner_bot_id or "self"
                if not owner_bot_id and subject_bot_id != "self":
                    metadata["owner_bot_id"] = subject_bot_id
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


__all__ = ["CompanionMemoryLinkage", "PROVIDER_ID", "PROVIDER_API_VERSION", "REGISTRY_ATTRIBUTE"]
