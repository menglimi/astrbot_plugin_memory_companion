"""Core memory blocks, KV-cache frozen core memory & group regulars prefix snapshots, tail deltas, and static request/tool contracts."""
from __future__ import annotations
import asyncio
import hashlib
import inspect
import math
import threading
import time
from collections import OrderedDict
from copy import copy
from dataclasses import replace
from datetime import datetime
from typing import Any, Mapping, Sequence
from ..astrbot_compat import append_temp_text, logger, remove_marked_text, remove_temp_text
from ..core_memory_guard import (
    enforce_block_char_limit,
    filter_core_memory_text,
    is_valid_time_order,
    normalize_core_valid_time,
    normalize_llm_management_mode,
    pattern_fingerprint,
)
from ..identity import (
    event_looks_like_command,
    is_synthetic_wakeup_event,
    normalize_session_context_fields,
)
from ..injection import (
    CORE_MEMORY_PREFIX_FOOTER,
    CORE_MEMORY_PREFIX_HEADER,
    DEFAULT_CORE_MEMORY_CHARS,
    MEMORY_CONTEXT_RULES_FOOTER,
    MEMORY_CONTEXT_RULES_HEADER,
)
from ..local_time import local_tz
from ..memory_revision import memory_ref
from ..models import EntityRef, MemoryRecord, SessionContext, clean_text
from ..query_session import offer_query_tool, source_range_batch_offered
from ..source_surface import (
    aggregate_source_surface,
    parse_surface_weights,
    source_surface_rules,
    surface_specs,
)
from ..time_intent import parse_time_intent
from ..visibility import _platform_family
from .common import (
    GROUP_REGULARS_PREFIX_FOOTER,
    GROUP_REGULARS_PREFIX_HEADER,
    _CORE_MEMORY_TOOL_CONTRACT,
    _CORE_MEMORY_TOOL_CONTRACT_FOOTER,
    _CORE_MEMORY_TOOL_CONTRACT_HEADER,
    _CORE_MEMORY_TOOL_CONTRACT_PROACTIVE,
    _FrozenCoreMemorySnapshot,
    _FrozenGroupRegularsSnapshot,
    _RECALL_GUIDANCE_FOOTER,
    _RECALL_GUIDANCE_HEADER,
    _RECONSTRUCTION_CONTRACT_FOOTER,
    _RECONSTRUCTION_CONTRACT_HEADER,
    _RECONSTRUCTION_DYNAMIC_FOOTER,
    _RECONSTRUCTION_DYNAMIC_HEADER,
    _RECONSTRUCTION_GUIDANCE_FOOTER,
    _RECONSTRUCTION_GUIDANCE_HEADER,
    _RECONSTRUCTION_STATIC_GUIDANCE,
    _RECONSTRUCTION_TOOL_NAMES,
    _REMEMBER_TOOL_CONTRACT,
    _REMEMBER_TOOL_CONTRACT_FOOTER,
    _REMEMBER_TOOL_CONTRACT_HEADER,
    _recall_static_guidance,
    sanitize_group_prompt_token,
)


class ServicePrefixFreezeMixin:
    """Core memory blocks, KV-cache frozen core memory & group regulars prefix snapshots, tail deltas, and static request/tool contracts."""

    async def core_memories_for_context(
        self,
        ctx: SessionContext,
        *,
        limit: int | None = None,
    ) -> list[MemoryRecord]:
        """Return visible always-in-context blocks without similarity scoring."""
        if not self.config.bool("core_memory.enabled", True):
            return []
        ctx = self._normalized_session_context(ctx)
        result_limit = max(
            1,
            int(limit) if limit is not None else self.config.int("core_memory.max_blocks", 12),
        )
        candidates = await self.store.list_core_memories(
            limit=max(20, result_limit, self.config.int("core_memory.scan_limit", 200))
        )
        policy = self.visibility_policy()
        automatic = [record for record in candidates if record.source_plugin == "memory_companion_core_auto"]
        source_ids = [
            ref.get("id", "")
            for record in automatic
            for ref in (record.metadata or {}).get("core_source_refs", [])
            if isinstance(ref, dict)
        ]
        sources: dict[str, MemoryRecord] = {}
        for start in range(0, len(source_ids), 400):
            sources.update(await self.store.get_memories_by_ids(source_ids[start:start + 400]))
        visible_sources: set[str] = set()
        if sources:
            engine = self._retrieval_validation_engine()
            source_results, _ = await engine.filter_visible_candidates(
                list(sources.values()), ctx, reason="automatic_core_source",
            )
            visible_sources = {item.memory.id for item in source_results}
        visible: list[MemoryRecord] = []
        for record in candidates:
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            if metadata.get("core_enabled", True) is not True:
                continue
            persona_id = clean_text(metadata.get("persona_id"), 120)
            if persona_id and persona_id != clean_text(ctx.persona_id, 120):
                continue
            core_scope = clean_text(metadata.get("core_scope"), 24).lower()
            target_id = clean_text(metadata.get("target_id"), 160)
            if core_scope == "private" and target_id and target_id != clean_text(ctx.user_id, 160):
                continue
            if core_scope == "group" and target_id and target_id != clean_text(ctx.group_id, 160):
                continue
            if record.source_plugin == "memory_companion_core_auto":
                owner = self._core_distill_block_owner(record)
                refs = metadata.get("core_source_refs", [])
                if (
                    not isinstance(refs, list) or not refs
                    or (core_scope in {"private", "group"} and ctx.scope != core_scope)
                    or not owner[3] or owner[3] != _platform_family(ctx.platform)
                ):
                    continue
                current_sources = []
                for ref in refs:
                    source = sources.get(ref.get("id", "")) if isinstance(ref, dict) else None
                    if (
                        source is None or source.id not in visible_sources
                        or self._core_distill_source_owner(source) != owner
                        or memory_ref(source) != ref
                    ):
                        break
                    current_sources.append(source)
                else:
                    if record.content == "；".join(self._core_distill_line(source) for source in current_sources):
                        allowed, _reason = policy.is_visible(record, ctx)
                        if allowed:
                            visible.append(record)
                    if len(visible) >= result_limit:
                        break
                continue
            allowed, _reason = policy.is_visible(record, ctx)
            if not allowed:
                continue
            visible.append(record)
            if len(visible) >= result_limit:
                break
        return visible

    async def list_core_memory_blocks(self, *, include_expired: bool = False) -> list[MemoryRecord]:
        if include_expired:
            try:
                return await self.store.list_core_memories(limit=1000, include_expired=True)
            except TypeError:
                return await self.store.list_core_memories(limit=1000)
        return await self.store.list_core_memories(limit=1000)

    def _config_text(self, key: str, default: str = "") -> Any:
        """Read a dotted string config value, tolerating partial doubles.

        Production configs expose ``get``; a few tests build a stand-in that
        only implements the typed accessors (``bool``/``int``/``float``). In
        that case fall back to the default instead of raising.
        """
        getter = getattr(self.config, "get", None)
        return getter(key, default) if callable(getter) else default

    def _source_surface_rules(self) -> dict[str, dict[str, str]]:
        """Registry from ``memory_capture.source_surfaces`` as helper kwargs.

        Empty or unparsable configuration yields the built-in set, so the
        default behaviour is byte-for-byte the one from before registration
        existed. The parsed maps are memoised on the raw value: re-parsing the
        same JSON for every captured message would be pure waste.
        """
        raw = self._config_text("memory_capture.source_surfaces", "")
        cached = getattr(self, "_source_surface_rules_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == raw:
            return cached[1]
        prefixes, platforms = source_surface_rules(raw)
        rules = {"known_prefixes": prefixes, "known_platforms": platforms}
        self._source_surface_rules_cache = (raw, rules)
        return rules

    def _source_surface_names(self) -> tuple[str, ...]:
        """Registered surface names: built-ins plus configured entries.

        Used for two things: validating ``source_surface_priority`` (it may only
        name a registered surface) and deciding that an undeclared-but-valid
        label stays neutral. Memoised on the raw config value, like the rules.
        """
        raw = self._config_text("memory_capture.source_surfaces", "")
        cached = getattr(self, "_source_surface_names_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == raw:
            return cached[1]
        names = tuple(spec.name for spec in surface_specs(raw))
        self._source_surface_names_cache = (raw, names)
        return names

    def _source_surface_weights(self) -> dict[str, float]:
        """Explicit per-surface multipliers from ``retrieval_advanced.source_surface_weights``.

        The scoring side asks for this map once per recall; an empty map means
        "no explicit weights", which is the default and never discounts a row.
        """
        return parse_surface_weights(
            self._config_text("retrieval_advanced.source_surface_weights", "")
        )

    async def _core_source_surface_metadata(self, refs: Any) -> dict[str, Any]:
        """Derive source_surface for a distilled core memory from its source refs.

        ``refs`` are the ``memory_ref(record)`` dicts stored in
        ``metadata["core_source_refs"]``. Only their ids are used: the referenced
        records are re-read once and their own source_surface is summarised with the
        same rules as summary records, so a core memory distilled from Minecraft chat
        stays markable after the timeline rows are long gone. Lookup failures are
        non-fatal - the core memory is still saved, just without the mark.
        """
        ids: list[str] = []
        for ref in refs or ():
            raw = ref.get("id") if isinstance(ref, Mapping) else ref
            rid = clean_text(raw, 120)
            if rid and rid not in ids:
                ids.append(rid)
        if not ids:
            return {}
        try:
            records = await self.store.get_memories_by_ids(ids[:400])
        except Exception:
            logger.debug("core source surface lookup failed", exc_info=True)
            return {}
        rows = [
            {
                "id": memory_id,
                "message_id": record.message_id,
                "platform": record.platform,
                "metadata": record.metadata,
            }
            for memory_id, record in (records or {}).items()
        ]
        return aggregate_source_surface(rows, **self._source_surface_rules())

    async def save_core_memory_block(self, payload: dict[str, Any], *, auto_distilled: bool = False) -> dict[str, Any]:
        label = clean_text(payload.get("label"), 80)
        content = clean_text(payload.get("content"), 4000)
        if not label:
            return {"ok": False, "code": "missing_label"}
        if not content:
            return {"ok": False, "code": "missing_content"}

        block_enabled = bool(payload.get("enabled", True))
        cfg = getattr(self, "config", None)
        cfg_get = getattr(cfg, "get", None)
        cfg_int = getattr(cfg, "int", None)
        filter_patterns = cfg_get("core_memory.content_filter_patterns", "") if callable(cfg_get) else ""
        filtered = False
        max_block_chars = 0
        original_chars = len(content)
        truncated = False
        # Preserve exact source-joined content for auto_distilled blocks so
        # core_memories_for_context provenance equality and idempotency stay
        # intact (render-time still enforces both filter_patterns and max_block_chars).
        # Also allow disabling an existing block whose content matches a filter pattern.
        if not auto_distilled and block_enabled:
            if filter_patterns:
                content, filtered = filter_core_memory_text(content, filter_patterns)
                if not content:
                    return {"ok": False, "code": "content_filtered_empty"}

            if callable(cfg_int):
                try:
                    max_block_chars = max(0, int(cfg_int("core_memory.max_block_chars", 0)))
                except (TypeError, ValueError):
                    max_block_chars = 0
            elif callable(cfg_get):
                try:
                    max_block_chars = max(0, int(cfg_get("core_memory.max_block_chars", 0) or 0))
                except (TypeError, ValueError):
                    max_block_chars = 0
            original_chars = len(content)
            if max_block_chars > 0:
                content, truncated = enforce_block_char_limit(content, max_block_chars)

        valid_from, valid_from_ok = normalize_core_valid_time(payload.get("valid_from"), is_end=False)
        if not valid_from_ok:
            return {"ok": False, "code": "invalid_valid_from"}
        raw_valid_to = payload.get("valid_to")
        if raw_valid_to in (None, ""):
            raw_valid_to = payload.get("expires_at")
        valid_to, valid_to_ok = normalize_core_valid_time(raw_valid_to, is_end=True)
        if not valid_to_ok:
            return {"ok": False, "code": "invalid_valid_to"}
        if not is_valid_time_order(valid_from, valid_to):
            return {"ok": False, "code": "invalid_validity_window"}

        core_scope = clean_text(payload.get("scope"), 24).lower() or "global"
        if core_scope not in {"global", "private", "group"}:
            return {"ok": False, "code": "invalid_scope"}
        target_id = clean_text(payload.get("target_id"), 160)
        if core_scope in {"private", "group"} and not target_id:
            return {"ok": False, "code": "missing_target_id"}
        core_kind = clean_text(payload.get("kind"), 32).lower() or "fact"
        if core_kind not in {"rule", "boundary", "preference", "profile", "fact", "state"}:
            return {"ok": False, "code": "invalid_kind"}
        try:
            priority = max(0, min(100, int(payload.get("priority", 50))))
        except (TypeError, ValueError):
            return {"ok": False, "code": "invalid_priority"}

        bot_id = clean_text(payload.get("bot_id"), 120) or "self"
        persona_id = clean_text(payload.get("persona_id"), 120)
        platform = clean_text(payload.get("platform"), 80)
        session_id = clean_text(payload.get("session_id"), 220)
        memory_id = clean_text(payload.get("id"), 120)
        if not memory_id:
            memory_id = self.stable_id(
                "core_memory",
                core_scope,
                target_id,
                bot_id,
                persona_id,
                label.casefold(),
            )
        try:
            existing_blocks = await self.store.list_core_memories(limit=1000, include_expired=True)
        except TypeError:
            existing_blocks = await self.store.list_core_memories(limit=1000)
        for existing in existing_blocks:
            if existing.id == memory_id:
                continue
            existing_metadata = existing.metadata if isinstance(existing.metadata, dict) else {}
            same_key = (
                clean_text(existing_metadata.get("core_label"), 80).casefold() == label.casefold()
                and clean_text(existing_metadata.get("core_scope"), 24).lower() == core_scope
                and clean_text(existing_metadata.get("target_id"), 160) == target_id
                and clean_text(existing_metadata.get("owner_bot_id"), 120) == bot_id
                and clean_text(existing_metadata.get("persona_id"), 120) == persona_id
            )
            if same_key:
                return {"ok": False, "code": "label_conflict", "id": existing.id}

        if core_scope == "private":
            subject = EntityRef(kind="user", id=target_id, name=clean_text(payload.get("target_name"), 80), role="user")
            object_ref = EntityRef.bot_self(bot_id)
            record_scope = "private"
            visibility = "private_pair"
            group_id = ""
        elif core_scope == "group":
            subject = EntityRef(kind="group", id=target_id, name=clean_text(payload.get("target_name"), 80), role="group")
            object_ref = EntityRef.bot_self(bot_id)
            record_scope = "group"
            visibility = "group_public"
            group_id = target_id
        else:
            subject = EntityRef.bot_self(bot_id)
            object_ref = EntityRef.bot_self(bot_id)
            record_scope = "global"
            visibility = "bot_self"
            group_id = ""

        managed_by = clean_text(payload.get("managed_by"), 48) or "memory_panel"
        metadata = {
            "core_memory": True,
            "core_label": label,
            "core_kind": core_kind,
            "core_scope": core_scope,
            "core_priority": priority,
            "core_enabled": bool(payload.get("enabled", True)),
            "target_id": target_id,
            "persona_id": persona_id,
            "owner_bot_id": bot_id,
            "managed_by": managed_by,
        }
        if auto_distilled:
            metadata["managed_by"] = "auto_distillation"
            source_refs = list(payload.get("core_source_refs") or [])
            metadata["core_source_refs"] = source_refs
            metadata.update(await self._core_source_surface_metadata(source_refs))
        record = MemoryRecord(
            id=memory_id,
            memory_type="core_memory",
            subject=subject,
            object=object_ref,
            scope=record_scope,
            session_id=session_id,
            platform=platform,
            group_id=group_id,
            visibility=visibility,
            sayability="indirect",
            reality_level="explicit_user_statement",
            lifecycle="stable_memory",
            content=content,
            evidence="由记忆管理端确认的核心记忆块",
            confidence=1.0,
            importance=max(0.5, priority / 100.0),
            owner_bot_id=bot_id,
            validity_status="active",
            valid_from=valid_from,
            valid_to=valid_to,
            # S7：不再把 priority 同时写进 salience（旧实现两个字段同源等值，
            # 生命周期打分里 importance 与 salience 会各加一次，等于同一个信号
            # 被双计）。salience 交给默认值/使用侧自然累积，priority 只由
            # importance 承载。
            durability="pinned",
            sensitivity="private" if core_scope != "global" else "internal",
            review_status="manual",
            tags=["core_memory", core_kind, f"core:{label}"],
            metadata=metadata,
            source_plugin="memory_companion_core_auto" if auto_distilled else "memory_companion_core",
        )
        expected_revision: int | None = None
        if payload.get("expected_revision") is not None:
            try:
                expected_revision = max(0, int(payload.get("expected_revision")))
            except (TypeError, ValueError):
                return {"ok": False, "code": "invalid_expected_revision"}
        elif not payload.get("id"):
            expected_revision = 0
        saved = await self.store.save_core_memory(
            record,
            expected_revision=expected_revision,
        )
        if isinstance(saved, dict) and saved.get("ok"):
            bump = getattr(self, "_bump_core_memory_mutation_seq", None)
            if callable(bump):
                bump()
            if truncated:
                saved = dict(saved)
                saved["truncated"] = True
                saved["original_chars"] = original_chars
                saved["max_block_chars"] = max_block_chars
            if filtered:
                saved = dict(saved)
                saved["filtered"] = True
        return saved

    async def delete_core_memory_block(self, memory_id: str) -> dict[str, Any]:
        memory_id = clean_text(memory_id, 120)
        record = await self.store.get_memory(memory_id)
        if record is None:
            return {"ok": False, "code": "not_found"}
        if record.memory_type != "core_memory":
            return {"ok": False, "code": "memory_type_conflict"}
        # Explicit deletion hard-invalidates matching frozen Layer-2 snapshots via
        # store.delete_memory -> _on_store_core_memory_mutation so erased secrets
        # never linger in system_prompt on the next turn.
        deleted = bool(await self.store.delete_memory(memory_id))
        if deleted:
            bump = getattr(self, "_bump_core_memory_mutation_seq", None)
            if callable(bump):
                bump()
        return {"ok": deleted}

    @staticmethod
    def _active_request_tool_names(req: Any) -> set[str] | None:
        request_tools = getattr(getattr(req, "func_tool", None), "tools", None)
        if not isinstance(request_tools, (list, tuple)):
            return None
        return {
            getattr(tool, "name", "")
            for tool in request_tools
            if getattr(tool, "active", True)
        }

    @staticmethod
    def _mark_request_static_prefix_applied(req: Any, applied: bool) -> None:
        try:
            setattr(req, "_memory_companion_static_prefix_applied", bool(applied))
        except (AttributeError, TypeError):
            pass

    @staticmethod
    def _call_event_sync(event: Any, name: str) -> str:
        func = getattr(event, name, None)
        if not callable(func) or inspect.iscoroutinefunction(func):
            return ""
        try:
            value = func()
        except Exception:
            return ""
        if inspect.isawaitable(value):
            close = getattr(value, "close", None)
            if callable(close):
                close()
            return ""
        return "" if value is None else str(value)

    def _fallback_session_context_sync(self, event: Any) -> SessionContext:
        session_id = clean_text(getattr(event, "unified_msg_origin", "") or "", 200)
        platform = self._call_event_sync(event, "get_platform_name")
        group_id = self._call_event_sync(event, "get_group_id")
        user_id = self._call_event_sync(event, "get_sender_id")
        bot_id = self._call_event_sync(event, "get_self_id")
        if not bot_id:
            try:
                bot_id = self._resolve_default_bot_id(event)
            except Exception:
                bot_id = ""
        persona_id = clean_text(
            getattr(event, "private_companion_persona_id", "")
            or getattr(event, "persona_id", ""),
            96,
        )
        message_id = ""
        identity = getattr(self, "identity", None)
        msg_id_getter = getattr(identity, "_message_id", None)
        if callable(msg_id_getter):
            try:
                message_id = clean_text(msg_id_getter(event), 120)
            except Exception:
                message_id = ""
        normalized = normalize_session_context_fields(
            session_id=session_id,
            scope="group" if group_id else "",
            platform=platform,
            user_id=user_id,
            group_id=group_id,
        )
        scope = normalized["scope"]
        resolved_platform = normalized["platform"]
        resolved_user_id = normalized["user_id"]
        resolved_group_id = normalized["group_id"]
        resolved_session_id = normalized["session_id"]
        if scope == "unknown" and resolved_user_id:
            scope = "private"
        if not resolved_session_id:
            if scope == "group" and resolved_group_id:
                resolved_session_id = f"{resolved_platform or 'unknown'}:GroupMessage:{resolved_group_id}"
            elif resolved_user_id:
                resolved_session_id = f"{resolved_platform or 'unknown'}:FriendMessage:{resolved_user_id}"
        final = normalize_session_context_fields(
            session_id=resolved_session_id,
            scope=scope,
            platform=resolved_platform,
            user_id=resolved_user_id,
            group_id=resolved_group_id,
        )
        return SessionContext(
            session_id=final["session_id"],
            scope=final["scope"],
            platform=final["platform"],
            user_id=final["user_id"],
            group_id=final["group_id"],
            bot_id=clean_text(bot_id, 120),
            persona_id=persona_id,
            message_id=message_id,
        )

    def _core_memory_freeze_idle_seconds(self) -> float:
        configured = self.config.float(
            "core_memory.session_freeze_idle_seconds",
            float(getattr(self, "_FROZEN_CORE_MEMORY_IDLE_SECONDS", 1800.0)),
        )
        return max(60.0, float(configured)) if configured > 0 else 1800.0

    @staticmethod
    def _current_local_date_str() -> str:
        return datetime.now(local_tz()).date().isoformat()

    def _core_memory_render_options(self, ctx: SessionContext | None = None) -> dict[str, Any]:
        configured_mode = normalize_llm_management_mode(
            self._config_text("core_memory.llm_management_mode", "explicit_only")
        )
        scope = clean_text(getattr(ctx, "scope", ""), 24).lower() if ctx is not None else ""
        effective_mode = (
            "proactive"
            if configured_mode == "proactive" and scope == "private"
            else "explicit_only"
        )
        return {
            "llm_management_mode": effective_mode,
            "include_updated_date": self.config.bool("core_memory.include_updated_date", False),
            "content_filter_patterns": self._config_text("core_memory.content_filter_patterns", ""),
            "max_block_chars": max(0, self.config.int("core_memory.max_block_chars", 0)),
        }

    def _frozen_core_memory_key(self, ctx: SessionContext, *, max_chars: int) -> tuple[Any, ...]:
        policy = self.visibility_policy()
        render_opts = self._core_memory_render_options(ctx)
        return (
            clean_text(getattr(ctx, "session_id", ""), 200),
            clean_text(getattr(ctx, "scope", ""), 40),
            clean_text(getattr(ctx, "current_target_id", ""), 120),
            clean_text(getattr(ctx, "bot_id", ""), 120),
            clean_text(getattr(ctx, "platform", ""), 40),
            clean_text(getattr(ctx, "persona_id", ""), 96),
            int(max_chars),
            bool(getattr(ctx, "strict_session_only", False)),
            clean_text(getattr(ctx, "user_id", ""), 160),
            clean_text(getattr(ctx, "subject_person_id", ""), 80),
            clean_text(getattr(ctx, "identity_assurance", ""), 40),
            policy.allow_self_timeline_everywhere,
            policy.allow_group_public_in_private,
            policy.hide_pending_review,
            policy.include_raw_events,
            policy.enable_acl_rules,
            self.config.int("core_memory.max_blocks", 12),
            render_opts["llm_management_mode"],
            render_opts["include_updated_date"],
            render_opts["max_block_chars"],
            pattern_fingerprint(render_opts["content_filter_patterns"]),
        )

    def _frozen_core_lock(self) -> threading.RLock:
        lock = getattr(self, "_frozen_core_memory_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._frozen_core_memory_lock = lock
        return lock

    def _remember_frozen_core_persona(self, session_id: str, persona_id: str) -> None:
        if not session_id or not persona_id:
            return
        sessions = self._frozen_core_session_personas
        seen = sessions.setdefault(session_id, set())
        if len(seen) < 2:
            seen.add(persona_id)
        sessions.move_to_end(session_id)
        max_entries = max(16, int(self._FROZEN_CORE_MEMORY_MAX))
        if len(sessions) > max_entries:
            expired_session, _ = sessions.popitem(last=False)
            for key in list(self._frozen_core_memory_cache):
                if key[0] == expired_session:
                    self._frozen_core_memory_cache.pop(key)

    def _memory_change_counter(self) -> int | None:
        counter = getattr(getattr(self, "store", None), "_mem_rev_counter", None)
        return counter if isinstance(counter, int) else None

    def _has_multiple_host_personas(self) -> bool:
        persona_manager = getattr(getattr(self, "context", None), "persona_manager", None)
        if persona_manager is None:
            return False
        for attr in ("personas", "personas_v3"):
            collection = getattr(persona_manager, attr, None)
            if isinstance(collection, (list, tuple, set, dict)) and len(collection) > 1:
                return True
        return False

    def _window_reset_wall_ts_for_session(self, session_id: str) -> float:
        boundaries = getattr(self, "_window_reset_boundaries", None)
        if not isinstance(boundaries, dict):
            return 0.0
        entry = boundaries.get(clean_text(session_id, 200))
        if isinstance(entry, tuple) and len(entry) >= 2:
            try:
                return float(entry[1])
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def _on_store_core_memory_mutation(self, *, reason: str = "", memory_id: str = "") -> None:
        norm_reason = clean_text(reason, 80)
        norm_mid = clean_text(memory_id, 120)
        if norm_reason == "save_core_memory":
            bump = getattr(self, "_bump_core_memory_mutation_seq", None)
            if callable(bump):
                bump()
            if not norm_mid:
                return
        invalidate = getattr(self, "_invalidate_frozen_core_memory_cache", None)
        if not callable(invalidate):
            return
        if norm_mid:
            invalidate(memory_id=norm_mid)
        else:
            invalidate()

    @staticmethod
    def _core_memory_fingerprints(
        core_memories: list[MemoryRecord],
    ) -> tuple[tuple[str, str, str], ...]:
        out: list[tuple[str, str, str]] = []
        for record in core_memories or []:
            mid = clean_text(getattr(record, "id", ""), 120)
            if not mid:
                continue
            meta = getattr(record, "metadata", None)
            label = clean_text(meta.get("core_label") if isinstance(meta, dict) else "", 120) or mid
            content = clean_text(getattr(record, "content", ""), 2000)
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
            out.append((mid, label, digest))
        return tuple(out)

    @classmethod
    def _compose_core_memory_tail_delta(
        cls,
        frozen_snapshot: _FrozenCoreMemorySnapshot,
        live_core_memories: list[MemoryRecord],
        *,
        max_chars: int = 600,
        content_filter_patterns: Any = None,
        max_block_chars: int = 0,
    ) -> tuple[str, list[MemoryRecord]]:
        """Surface additions to the frozen prefix with their current memory references."""
        frozen = {
            mid: (label, digest) for mid, label, digest in frozen_snapshot.core_fingerprints
        }
        records_by_id = {record.id: record for record in live_core_memories}
        lines: list[str] = []
        changed: list[MemoryRecord] = []
        remaining = max_chars
        for mid, label, digest in cls._core_memory_fingerprints(live_core_memories):
            previous = frozen.get(mid)
            if previous == (label, digest):
                continue
            if remaining <= 32:
                break
            record = records_by_id[mid]
            raw_content = clean_text(record.content, 400)
            if content_filter_patterns:
                raw_content, _ = filter_core_memory_text(raw_content, content_filter_patterns)
                if not raw_content:
                    continue
            if max_block_chars > 0:
                raw_content, _ = enforce_block_char_limit(raw_content, max_block_chars)
                if not raw_content:
                    continue
            tag = "新增" if previous is None else "更新"
            line = f"- [{tag}] {label}：{raw_content}"
            if len(line) > remaining:
                line = line[:remaining - 1].rstrip() + "…"
            lines.append(line)
            changed.append(record)
            remaining -= len(line) + 1
        return "\n".join(lines), changed

    def _invalidate_frozen_core_memory_cache(
        self,
        *,
        session_id: str = "",
        memory_id: str = "",
    ) -> None:
        with self._frozen_core_lock():
            self._frozen_core_generation = getattr(self, "_frozen_core_generation", 0) + 1
            cache = getattr(self, "_frozen_core_memory_cache", None)
            reg_cache = getattr(self, "_frozen_group_regulars_cache", None)
            if not isinstance(cache, OrderedDict):
                if isinstance(reg_cache, OrderedDict):
                    if session_id:
                        norm_sid = clean_text(session_id, 200)
                        for key in [k for k in list(reg_cache.keys()) if k[0] == norm_sid]:
                            reg_cache.pop(key, None)
                    elif not memory_id:
                        reg_cache.clear()
                return
            session_personas = getattr(self, "_frozen_core_session_personas", None)
            if session_id:
                norm_sid = clean_text(session_id, 200)
                for key in [k for k in list(cache.keys()) if k[0] == norm_sid]:
                    cache.pop(key, None)
                if isinstance(reg_cache, OrderedDict):
                    for key in [k for k in list(reg_cache.keys()) if k[0] == norm_sid]:
                        reg_cache.pop(key, None)
                if isinstance(session_personas, dict):
                    session_personas.pop(norm_sid, None)
                return
            if memory_id:
                norm_mid = clean_text(memory_id, 120)
                for key, snap in list(cache.items()):
                    if norm_mid in snap.core_ids:
                        cache.pop(key, None)
                return
            cache.clear()
            if isinstance(reg_cache, OrderedDict):
                reg_cache.clear()
            if isinstance(session_personas, dict):
                session_personas.clear()

    def _get_frozen_core_memory_snapshot(
        self,
        ctx: SessionContext,
        *,
        max_chars: int,
        touch: bool = True,
        now_mono: float | None = None,
        local_date: str | None = None,
        allow_fallback_persona: bool = False,
        allow_idle_stale: bool = False,
    ) -> _FrozenCoreMemorySnapshot | None:
        if not self.config.bool("core_memory.enabled", True):
            return None
        key = self._frozen_core_memory_key(ctx, max_chars=max_chars)
        today_str = local_date or self._current_local_date_str()
        with self._frozen_core_lock():
            cache = getattr(self, "_frozen_core_memory_cache", None)
            if not isinstance(cache, OrderedDict):
                return None
            if not isinstance(getattr(self, "_frozen_core_session_personas", None), OrderedDict):
                self._frozen_core_session_personas = OrderedDict()
            self._remember_frozen_core_persona(key[0], key[5])
            session_personas = self._frozen_core_session_personas
            snap = cache.get(key)
            matched_key = key
            if snap is None and allow_fallback_persona and key[0] and not key[5]:
                # Sync timeout fallback runs before async persona resolution.
                # Strictly forbid cross-Bot or cross-Persona reuse when bot_id is
                # unknown/empty or when multiple personas exist in this session/host.
                bot_id_known = bool(
                    key[3]
                    and key[3].casefold() not in {"self", "bot", "bot_self", "unknown", "default"}
                )
                seen_personas = session_personas.get(key[0], set())
                if (
                    bot_id_known
                    and len(seen_personas) <= 1
                    and not self._has_multiple_host_personas()
                ):
                    cached_personas_for_session = {
                        cand_key[5]
                        for cand_key in list(cache.keys())
                        if len(cand_key) >= 8
                        and cand_key[0] == key[0]
                        and cand_key[3] == key[3]
                        and cand_key[5]
                    }
                    if len(cached_personas_for_session) <= 1:
                        matches = [
                            (cand_key, cand_snap)
                            for cand_key, cand_snap in list(cache.items())
                            if cand_key[5] and cand_key[:5] == key[:5] and cand_key[6:] == key[6:]
                        ]
                        if len(matches) == 1:
                            matched_key, snap = matches[0]
            if snap is None:
                return None
            current_reset_ts = self._window_reset_wall_ts_for_session(matched_key[0])
            if abs(snap.window_reset_wall_ts - current_reset_ts) > 1e-6:
                cache.pop(matched_key, None)
                return None
            if snap.frozen_local_date and snap.frozen_local_date != today_str:
                cache.pop(matched_key, None)
                return None
            now = time.monotonic() if now_mono is None else float(now_mono)
            if (
                time.time() >= snap.expires_at
                or (
                    snap.source_revision is not None
                    and snap.source_revision != self._memory_change_counter()
                )
            ):
                cache.pop(matched_key, None)
                return None
            idle_limit = self._core_memory_freeze_idle_seconds()
            if now - snap.last_active_at >= idle_limit:
                # Idle expiry is a soft refresh boundary, not a privacy/validity invalidation.
                # Retain the entry until a refreshed snapshot overwrites it so an early
                # hook-budget timeout before SQLite refresh still preserves Layer 2 without
                # extending last_active_at.
                if allow_idle_stale:
                    return snap
                return None
            if touch:
                updated = replace(snap, last_active_at=now)
                cache[matched_key] = updated
                cache.move_to_end(matched_key)
                return updated
            return snap

    def _store_frozen_core_memory_snapshot(
        self,
        ctx: SessionContext,
        *,
        max_chars: int,
        prefix_text: str,
        core_ids: list[str],
        core_refs: list[dict[str, str]],
        core_memories: list[MemoryRecord] | None = None,
        now_mono: float | None = None,
        local_date: str | None = None,
        expires_at: float = math.inf,
        source_revision: int | None = None,
        expected_generation: int | None = None,
    ) -> _FrozenCoreMemorySnapshot | None:
        key = self._frozen_core_memory_key(ctx, max_chars=max_chars)
        now = time.monotonic() if now_mono is None else float(now_mono)
        today_str = local_date or self._current_local_date_str()
        with self._frozen_core_lock():
            if expected_generation is not None and expected_generation != self._frozen_core_generation:
                return None
            seq = int(getattr(self, "_core_memory_mutation_seq", 0))
            snap = _FrozenCoreMemorySnapshot(
                prefix_text=str(prefix_text or ""),
                core_ids=tuple(clean_text(mid, 120) for mid in core_ids if clean_text(mid, 120)),
                core_refs=tuple(dict(ref) for ref in core_refs if isinstance(ref, dict)),
                core_fingerprints=self._core_memory_fingerprints(core_memories or []),
                frozen_at=now,
                last_active_at=now,
                frozen_local_date=today_str,
                window_reset_wall_ts=self._window_reset_wall_ts_for_session(key[0]),
                mutation_seq_seen=seq,
                expires_at=expires_at,
                source_revision=source_revision,
            )
            cache = getattr(self, "_frozen_core_memory_cache", None)
            if not isinstance(cache, OrderedDict):
                cache = OrderedDict()
                self._frozen_core_memory_cache = cache
            if not isinstance(getattr(self, "_frozen_core_session_personas", None), OrderedDict):
                self._frozen_core_session_personas = OrderedDict()
            self._remember_frozen_core_persona(key[0], key[5])
            cache[key] = snap
            cache.move_to_end(key)
            max_entries = max(16, int(getattr(self, "_FROZEN_CORE_MEMORY_MAX", 512)))
            while len(cache) > max_entries:
                cache.popitem(last=False)
        return snap

    def ensure_request_prefix_contracts_on_fallback(self, event: Any, req: Any) -> None:
        """Keep static tool contracts, session-frozen Layer 2 core memory, and hot person card."""
        if bool(getattr(event, "private_companion_req036_denied", False)):
            return
        if self._private_companion_internal_generation_event(event) or is_synthetic_wakeup_event(event):
            return
        if self._event_platform_name_sync(event) == "cron":
            return
        resolved = getattr(req, "_memory_companion_fallback_context", None)
        if resolved is not None and resolved[0] == id(event):
            ctx = resolved[1]
        else:
            try:
                ctx = self._fallback_session_context_sync(event)
                if not ctx.persona_id:
                    req_persona = clean_text(
                        getattr(getattr(req, "conversation", None), "persona_id", ""),
                        96,
                    )
                    if req_persona and req_persona != "[%None]":
                        ctx = replace(ctx, persona_id=req_persona)
            except Exception:
                self._apply_core_memory_prefix_text(req, "")
                logger.debug("[MemoryCompanion] fallback context unavailable", exc_info=True)
                return
        if clean_text(getattr(ctx, "platform", ""), 80).casefold() == "cron":
            return
        if not getattr(req, "_memory_companion_static_prefix_applied", False):
            try:
                try:
                    req._memory_companion_fallback_context = (id(event), ctx)
                except (AttributeError, TypeError):
                    pass
                self._prune_disallowed_scope_tools(req, ctx)
                self._apply_remember_tool_contract(req)
                self._apply_core_memory_tool_contract(req)
                self._apply_memory_context_static_contract(req)
                self._apply_static_recall_contract(req, ctx, event=event)
                self._mark_request_static_prefix_applied(req, True)
            except Exception:
                logger.debug(
                    "[MemoryCompanion] fallback static prefix projection skipped due to error",
                    exc_info=True,
                )
        if (
            not self.config.bool("memory_injection.enabled", True)
            or self._p5_gate_enabled("memory_recall")
            or is_synthetic_wakeup_event(event, platform_name=ctx.platform)
            or event_looks_like_command(event, ctx.message_text)
            or not self._scope_feature_enabled(ctx, "recall")
        ):
            self._apply_core_memory_prefix_text(req, "")
            self._apply_group_regulars_prefix_text(req, "")
            return
        # Reuse the session-frozen Layer 2 <core_memory> snapshot in 0ms without touching
        # SQLite so hook-budget timeouts never strip Layer 2 or bust KV-Cache.
        core_memory_max_chars = self.config.int("core_memory.max_chars", DEFAULT_CORE_MEMORY_CHARS)
        frozen_core = self._get_frozen_core_memory_snapshot(
            ctx,
            max_chars=core_memory_max_chars,
            touch=True,
            allow_fallback_persona=True,
            allow_idle_stale=True,
        )
        if frozen_core is not None and frozen_core.prefix_text:
            self._apply_core_memory_prefix_text(req, frozen_core.prefix_text)
        else:
            self._apply_core_memory_prefix_text(req, "")
        frozen_regulars = self._get_frozen_group_regulars_snapshot(
            ctx,
            touch=True,
            allow_fallback_persona=True,
        )
        if frozen_regulars is not None and frozen_regulars.prefix_text:
            self._apply_group_regulars_prefix_text(req, frozen_regulars.prefix_text)
        else:
            self._apply_group_regulars_prefix_text(req, "")
        try:
            self._append_cached_person_card_on_fallback(ctx, req)
        except Exception:
            logger.debug("[MemoryCompanion] cached person-card fallback skipped", exc_info=True)

    def _apply_memory_context_static_contract(self, req: Any) -> None:
        current = getattr(req, "system_prompt", "") or ""
        if not isinstance(current, str):
            current = str(current)
        current = remove_marked_text(
            current,
            MEMORY_CONTEXT_RULES_HEADER,
            MEMORY_CONTEXT_RULES_FOOTER,
        )
        if not self.config.bool("memory_injection.enabled", True):
            req.system_prompt = current
            return
        injection = getattr(self, "injection", None)
        build_rules = getattr(injection, "build_static_context_rules", None)
        if not callable(build_rules):
            req.system_prompt = current
            return
        rules = build_rules()
        req.system_prompt = f"{current}\n\n{rules}" if current else rules

    @staticmethod
    def _apply_core_memory_prefix_text(req: Any, prefix_text: str) -> None:
        current = getattr(req, "system_prompt", "") or ""
        if not isinstance(current, str):
            current = str(current)
        current = remove_marked_text(
            current,
            CORE_MEMORY_PREFIX_HEADER,
            CORE_MEMORY_PREFIX_FOOTER,
        )
        if prefix_text:
            req.system_prompt = f"{current}\n\n{prefix_text}" if current else prefix_text
        else:
            req.system_prompt = current

    @staticmethod
    def _apply_group_regulars_prefix_text(req: Any, prefix_text: str) -> None:
        current = getattr(req, "system_prompt", "") or ""
        if not isinstance(current, str):
            current = str(current)
        current = remove_marked_text(
            current,
            GROUP_REGULARS_PREFIX_HEADER,
            GROUP_REGULARS_PREFIX_FOOTER,
        )
        if prefix_text:
            req.system_prompt = f"{current}\n\n{prefix_text}" if current else prefix_text
        else:
            req.system_prompt = current

    def _group_regulars_settings(self) -> tuple[bool, int, int]:
        enabled = bool(self.config.bool("persona_memory.group_regulars_enabled", True))
        limit = max(1, min(25, int(self.config.int("persona_memory.group_regulars_limit", 12) or 12)))
        max_chars = max(
            120,
            min(1200, int(self.config.int("persona_memory.group_regulars_max_chars", 480) or 480)),
        )
        return enabled, limit, max_chars

    def _frozen_group_regulars_key(
        self,
        ctx: SessionContext,
        *,
        limit: int,
        max_chars: int,
    ) -> tuple[Any, ...]:
        from ..scope_envelope import normalize_platform_family

        norm_ctx = self._normalized_session_context(ctx)
        # Deliberately excludes ctx.user_id so every speaker in the same group on
        # the same local day receives the exact byte-identical KV-Cache prefix.
        return (
            clean_text(norm_ctx.session_id, 200),
            clean_text(norm_ctx.group_id, 120),
            self._bot_subject_id(norm_ctx),
            normalize_platform_family(norm_ctx.platform),
            clean_text(norm_ctx.persona_id, 96),
            int(limit),
            int(max_chars),
        )

    def _get_frozen_group_regulars_snapshot(
        self,
        ctx: SessionContext,
        *,
        touch: bool = True,
        now_mono: float | None = None,
        local_date: str | None = None,
        allow_fallback_persona: bool = False,
    ) -> _FrozenGroupRegularsSnapshot | None:
        enabled, limit, max_chars = self._group_regulars_settings()
        norm_ctx = self._normalized_session_context(ctx)
        if not enabled or norm_ctx.scope != "group" or not norm_ctx.group_id:
            return None
        key = self._frozen_group_regulars_key(norm_ctx, limit=limit, max_chars=max_chars)
        today_str = local_date or self._current_local_date_str()
        with self._frozen_core_lock():
            cache = getattr(self, "_frozen_group_regulars_cache", None)
            if not isinstance(cache, OrderedDict):
                return None
            matched_key = key
            snap = cache.get(key)
            if snap is None and allow_fallback_persona and key[0] and not key[4]:
                matches = [
                    (cand_key, cand_snap)
                    for cand_key, cand_snap in list(cache.items())
                    if cand_key[4] and cand_key[:4] == key[:4] and cand_key[5:] == key[5:]
                ]
                if len(matches) == 1:
                    matched_key, snap = matches[0]
            if snap is None:
                return None
            current_reset_ts = self._window_reset_wall_ts_for_session(matched_key[0])
            if abs(snap.window_reset_wall_ts - current_reset_ts) > 1e-6:
                cache.pop(matched_key, None)
                return None
            if snap.frozen_local_date and snap.frozen_local_date != today_str:
                cache.pop(matched_key, None)
                return None
            now = time.monotonic() if now_mono is None else float(now_mono)
            if touch:
                updated = replace(snap, last_active_at=now)
                cache[matched_key] = updated
                cache.move_to_end(matched_key)
                return updated
            return snap

    def _store_frozen_group_regulars_snapshot(
        self,
        ctx: SessionContext,
        *,
        limit: int,
        max_chars: int,
        prefix_text: str,
        user_ids: Sequence[str],
        now_mono: float | None = None,
        local_date: str | None = None,
        expected_generation: int | None = None,
    ) -> _FrozenGroupRegularsSnapshot | None:
        key = self._frozen_group_regulars_key(ctx, limit=limit, max_chars=max_chars)
        now = time.monotonic() if now_mono is None else float(now_mono)
        today_str = local_date or self._current_local_date_str()
        with self._frozen_core_lock():
            if expected_generation is not None and expected_generation != self._frozen_core_generation:
                return None
            snap = _FrozenGroupRegularsSnapshot(
                prefix_text=str(prefix_text or ""),
                user_ids=tuple(clean_text(uid, 120) for uid in user_ids if clean_text(uid, 120)),
                frozen_at=now,
                last_active_at=now,
                window_reset_wall_ts=self._window_reset_wall_ts_for_session(key[0]),
                frozen_local_date=today_str,
            )
            cache = getattr(self, "_frozen_group_regulars_cache", None)
            if not isinstance(cache, OrderedDict):
                cache = OrderedDict()
                self._frozen_group_regulars_cache = cache
            cache[key] = snap
            cache.move_to_end(key)
            max_entries = max(16, int(getattr(self, "_FROZEN_CORE_MEMORY_MAX", 512)))
            while len(cache) > max_entries:
                cache.popitem(last=False)
        return snap

    async def _read_optional_cep_group_person_clues(
        self,
        group_id: str,
        user_ids: Sequence[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fail-Open pure-dict read of optional group-public person clues via CEP registry."""
        clean_gid = clean_text(group_id, 120)
        if not clean_gid:
            return {}
        context = getattr(self, "context", None)
        registry = getattr(context, "_private_companion_memory_providers", None) if context is not None else None
        reader = getattr(registry, "read_group_person_clues", None) if registry is not None else None
        if not callable(reader):
            return {}
        uid_list = [clean_text(u, 120) for u in (user_ids or ()) if clean_text(u, 120)] or None
        try:
            raw = reader(clean_gid, uid_list)
            if inspect.isawaitable(raw):
                raw = await asyncio.wait_for(raw, timeout=1.5)
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        sanitized: dict[str, dict[str, Any]] = {}
        allowed_keys = {
            "admin_nickname",
            "platform_nickname",
            "group_card",
            "known_names",
            "recent_renames",
            "group_active_days",
        }
        for uid, entry in raw.items():
            clean_uid = clean_text(uid, 120)
            if not clean_uid or not isinstance(entry, dict):
                continue
            filtered = {k: v for k, v in entry.items() if k in allowed_keys}
            if filtered:
                sanitized[clean_uid] = filtered
        return sanitized

    @classmethod
    def _compose_group_regulars_prefix(
        cls,
        items: Sequence[dict[str, Any]],
        *,
        max_chars: int = 480,
        clues_by_uid: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, list[str]]:
        """Compose a zero-counter, injection-safe Layer-2 <group_regulars> block."""
        if not items:
            return "", []
        budget = max(120, min(1200, int(max_chars or 480)))
        intro = "本群常见熟人（按本群共同记忆与常驻印象，不含私聊关系，仅作自然认知参考，勿机械背名单）："
        footer_hint = "（查群人数、群主管理、其他群友或某人详情可调用 memory_companion_people）"
        overhead = (
            len(GROUP_REGULARS_PREFIX_HEADER)
            + 1
            + len(intro)
            + 1
            + len(footer_hint)
            + 1
            + len(GROUP_REGULARS_PREFIX_FOOTER)
        )
        if overhead + 12 >= budget:
            intro = "本群常见熟人（仅本群公开印象）："
            footer_hint = "（详情用 memory_companion_people）"
            overhead = (
                len(GROUP_REGULARS_PREFIX_HEADER)
                + 1
                + len(intro)
                + 1
                + len(footer_hint)
                + 1
                + len(GROUP_REGULARS_PREFIX_FOOTER)
            )
        clues = clues_by_uid if isinstance(clues_by_uid, dict) else {}
        lines: list[str] = []
        included_uids: list[str] = []
        used = overhead
        for item in items:
            uid = clean_text(item.get("user_id"), 120)
            if not uid:
                continue
            clue = clues.get(uid) if isinstance(clues.get(uid), dict) else {}
            primary_raw = (
                item.get("group_card")
                or clue.get("group_card")
                or item.get("display_name")
                or clue.get("platform_nickname")
                or uid
            )
            primary = sanitize_group_prompt_token(primary_raw, limit=32)
            if not primary:
                primary = sanitize_group_prompt_token(uid, limit=32)
            alias_candidates: list[str] = []
            for raw_alias in (
                clue.get("admin_nickname"),
                item.get("platform_nickname"),
                clue.get("platform_nickname"),
                *(item.get("aliases") or ()),
                *(clue.get("known_names") or ()),
            ):
                cleaned = sanitize_group_prompt_token(raw_alias, limit=24)
                if cleaned and cleaned.casefold() != primary.casefold() and cleaned not in alias_candidates:
                    alias_candidates.append(cleaned)
                if len(alias_candidates) >= 1:
                    break
            fam_label = sanitize_group_prompt_token(item.get("familiarity_label") or "熟人", limit=12)
            recent_status = sanitize_group_prompt_token(item.get("recent_status") or "常驻", limit=12)
            tag = f"{fam_label}·{recent_status}" if recent_status else fam_label
            if alias_candidates:
                line = f"- {primary}｜也叫：{alias_candidates[0]}（{tag}）"
            else:
                line = f"- {primary}（{tag}）"
            cost = len(line) + 1
            if used + cost > budget:
                # Try dropping alias if line barely exceeds remaining budget.
                short_line = f"- {primary}（{tag}）"
                short_cost = len(short_line) + 1
                if used + short_cost <= budget:
                    line = short_line
                    cost = short_cost
                else:
                    break
            lines.append(line)
            included_uids.append(uid)
            used += cost
        if not lines:
            return "", []
        body = "\n".join(
            [
                GROUP_REGULARS_PREFIX_HEADER,
                intro,
                *lines,
                footer_hint,
                GROUP_REGULARS_PREFIX_FOOTER,
            ]
        )
        if len(body) > budget:
            # Hard defensive clamp should never trigger because of exact accounting above.
            while lines and len(body) > budget:
                lines.pop()
                included_uids.pop()
                body = "\n".join(
                    [
                        GROUP_REGULARS_PREFIX_HEADER,
                        intro,
                        *lines,
                        footer_hint,
                        GROUP_REGULARS_PREFIX_FOOTER,
                    ]
                )
            if not lines:
                return "", []
        return body, included_uids

    async def _publish_group_regulars_prefix(
        self,
        ctx: SessionContext,
        req: Any,
        *,
        freeze_generation: int | None = None,
    ) -> tuple[bool, int]:
        """Publish daily-frozen Layer-2 <group_regulars> in group chats (0ms on cache hit)."""
        enabled, limit, max_chars = self._group_regulars_settings()
        norm_ctx = self._normalized_session_context(ctx)
        if not enabled or norm_ctx.scope != "group" or not norm_ctx.group_id:
            self._apply_group_regulars_prefix_text(req, "")
            return False, 0
        cached = self._get_frozen_group_regulars_snapshot(norm_ctx, touch=True)
        if cached is not None:
            self._apply_group_regulars_prefix_text(req, cached.prefix_text)
            return bool(cached.prefix_text), len(cached.prefix_text)
        try:
            bot_id = self._bot_subject_id(norm_ctx)
            listing = await self.store.list_group_people(
                bot_id=bot_id,
                group_id=norm_ctx.group_id,
                platform=norm_ctx.platform,
                session_id=norm_ctx.session_id,
                exclude_user_ids=(bot_id,) if bot_id else (),
                limit=limit,
                offset=0,
                sort="familiarity",
            )
            items = list(listing.get("items") or [])
        except Exception:
            logger.debug("[MemoryCompanion] list_group_people failed for Layer-2 regulars", exc_info=True)
            self._apply_group_regulars_prefix_text(req, "")
            return False, 0
        if not items:
            self._store_frozen_group_regulars_snapshot(
                norm_ctx,
                limit=limit,
                max_chars=max_chars,
                prefix_text="",
                user_ids=(),
                expected_generation=freeze_generation,
            )
            self._apply_group_regulars_prefix_text(req, "")
            return False, 0
        uids = [clean_text(it.get("user_id"), 120) for it in items if clean_text(it.get("user_id"), 120)]
        clues = await self._read_optional_cep_group_person_clues(norm_ctx.group_id, uids)
        prefix_text, included_uids = self._compose_group_regulars_prefix(
            items,
            max_chars=max_chars,
            clues_by_uid=clues,
        )
        self._store_frozen_group_regulars_snapshot(
            norm_ctx,
            limit=limit,
            max_chars=max_chars,
            prefix_text=prefix_text,
            user_ids=included_uids,
            expected_generation=freeze_generation,
        )
        self._apply_group_regulars_prefix_text(req, prefix_text)
        return bool(prefix_text), len(prefix_text)

    async def _publish_core_memory_prefix(
        self,
        ctx: SessionContext,
        req: Any,
        core_memories: list[MemoryRecord],
        core_memory_max_chars: int,
        *,
        preloaded_core_revision: str = "",
        frozen_snapshot: _FrozenCoreMemorySnapshot | None = None,
        freeze_generation: int | None = None,
    ) -> tuple[list[str], list[dict[str, str]], bool, int]:
        """Validate and hoist session-frozen <core_memory> blocks into Layer 2 system_prompt."""
        with self._frozen_core_lock():
            if frozen_snapshot is not None:
                frozen_snapshot = self._get_frozen_core_memory_snapshot(
                    ctx, max_chars=core_memory_max_chars, touch=False
                )
                prefix = frozen_snapshot.prefix_text if frozen_snapshot is not None else ""
                self._apply_core_memory_prefix_text(req, prefix)
                if not prefix or frozen_snapshot is None:
                    return [], [], False, 0
                return (
                    list(frozen_snapshot.core_ids),
                    [dict(ref) for ref in frozen_snapshot.core_refs],
                    True,
                    len(prefix),
                )
        if not core_memories:
            self._store_frozen_core_memory_snapshot(
                ctx,
                max_chars=core_memory_max_chars,
                prefix_text="",
                core_ids=[],
                core_refs=[],
                core_memories=[],
                expected_generation=freeze_generation,
            )
            self._apply_core_memory_prefix_text(req, "")
            return [], [], False, 0
        render_opts = self._core_memory_render_options(ctx)
        prefix_text, core_ids, core_refs = self.injection.compose_core_memory_prefix(
            core_memories,
            max_chars=core_memory_max_chars,
            llm_management_mode=render_opts["llm_management_mode"],
            include_updated_date=render_opts["include_updated_date"],
            content_filter_patterns=render_opts["content_filter_patterns"],
            max_block_chars=render_opts["max_block_chars"],
        )
        if not prefix_text or not core_refs:
            self._store_frozen_core_memory_snapshot(
                ctx,
                max_chars=core_memory_max_chars,
                prefix_text="",
                core_ids=[],
                core_refs=[],
                core_memories=[],
                expected_generation=freeze_generation,
            )
            self._apply_core_memory_prefix_text(req, "")
            return [], [], False, 0
        # Automatic blocks depend on other rows. A changed source must go through
        # normal visibility and provenance validation before it can be reused.
        selected_ids = set(core_ids)
        selected = [record for record in core_memories if record.id in selected_ids]
        source_ids = {
            source_id
            for record in selected
            if record.source_plugin == "memory_companion_core_auto"
            for ref in (record.metadata or {}).get("core_source_refs", [])
            if isinstance(ref, dict) and (source_id := clean_text(ref.get("id"), 120))
        }
        source_revision = self._memory_change_counter() if source_ids else None
        if source_ids:
            sources = await self.store.get_memories_by_ids(sorted(source_ids))
            if set(sources) != source_ids:
                return [], [], False, 0
            selected.extend(sources.values())
        expires_at = min(
            (
                dt.timestamp()
                for record in selected
                for value in (record.valid_to, (record.metadata or {}).get("expires_at"))
                if (dt := self._parse_iso(value)) is not None
            ),
            default=math.inf,
        )
        current, _ = await self._validate_reply_memory_refs(
            ctx,
            core_refs,
            {},
            preloaded_core_memories=core_memories if preloaded_core_revision else None,
            preloaded_core_revision=preloaded_core_revision,
        )
        if not current:
            logger.info(
                "[MemoryCompanion] 核心记忆依据已变化或不可用，本轮跳过核心记忆前缀注入: session=%s",
                ctx.session_id,
            )
            return [], [], False, 0
        with self._frozen_core_lock():
            if (
                time.time() >= expires_at
                or (source_revision is not None and source_revision != self._memory_change_counter())
            ):
                return [], [], False, 0
            snapshot = self._store_frozen_core_memory_snapshot(
                ctx,
                max_chars=core_memory_max_chars,
                prefix_text=prefix_text,
                core_ids=core_ids,
                core_refs=core_refs,
                core_memories=core_memories,
                expires_at=expires_at,
                source_revision=source_revision,
                expected_generation=freeze_generation,
            )
            if snapshot is None:
                return [], [], False, 0
            self._apply_core_memory_prefix_text(req, prefix_text)
        return core_ids, core_refs, True, len(prefix_text)

    def _reconcile_early_core_memory_prefix(
        self,
        ctx: SessionContext,
        req: Any,
        *,
        core_memory_max_chars: int,
        core_published: bool,
    ) -> tuple[list[str], list[dict[str, str]], bool, int]:
        """Re-verify early-published Layer 2 prefix against current hard-validity and re-freeze state."""
        if not core_published:
            return [], [], False, 0
        still_valid = self._get_frozen_core_memory_snapshot(
            ctx,
            max_chars=core_memory_max_chars,
            touch=False,
            allow_fallback_persona=False,
            allow_idle_stale=True,
        )
        if still_valid is None or not still_valid.prefix_text:
            self._apply_core_memory_prefix_text(req, "")
            return [], [], False, 0
        self._apply_core_memory_prefix_text(req, still_valid.prefix_text)
        return (
            list(still_valid.core_ids),
            [dict(ref) for ref in still_valid.core_refs],
            True,
            len(still_valid.prefix_text),
        )

    def _prune_disallowed_scope_tools(self, req: Any, ctx: SessionContext) -> None:
        """Deterministically omit scope-disallowed tools (e.g. remember in group) per scope.

        Cloning ``req.func_tool`` avoids mutating the host's shared toolset while
        keeping tool schemas byte-for-byte stable across every turn in the same scope.
        """
        toolset = getattr(req, "func_tool", None)
        tools = getattr(toolset, "tools", None)
        if not isinstance(tools, list) or not tools:
            return
        normalized_ctx = self._normalized_session_context(ctx)
        scope = clean_text(getattr(normalized_ctx, "scope", ""), 40).lower()
        is_group = scope == "group" or (
            not scope and bool(clean_text(getattr(normalized_ctx, "group_id", ""), 120))
        )
        drop_names: set[str] = set()
        if is_group and not self.config.bool("memory_tools.allow_group_remember", False):
            drop_names.add("memory_companion_remember")
        if not is_group or not self.config.bool("memory_tools.enable_people_tool", True):
            drop_names.add("memory_companion_people")
        if not self.config.bool("retrieval.fuzzy_correction_enabled", True):
            drop_names.add("memory_companion_correct")
        if not drop_names:
            return
        if not any(getattr(tool, "name", "") in drop_names for tool in tools):
            return
        clone = copy(toolset)
        clone.tools = [tool for tool in tools if getattr(tool, "name", "") not in drop_names]
        req.func_tool = clone

    @staticmethod
    def _apply_remember_tool_contract(req: Any) -> None:
        current = getattr(req, "system_prompt", "") or ""
        if not isinstance(current, str):
            current = str(current)
        current = remove_marked_text(
            current,
            _REMEMBER_TOOL_CONTRACT_HEADER,
            _REMEMBER_TOOL_CONTRACT_FOOTER,
        )
        names = ServicePrefixFreezeMixin._active_request_tool_names(req)
        if names is not None and "memory_companion_remember" not in names:
            req.system_prompt = current
            return
        req.system_prompt = f"{current}\n\n{_REMEMBER_TOOL_CONTRACT}" if current else _REMEMBER_TOOL_CONTRACT

    def _apply_core_memory_tool_contract(self, req: Any, ctx: SessionContext | None = None) -> None:
        current = getattr(req, "system_prompt", "") or ""
        if not isinstance(current, str):
            current = str(current)
        current = remove_marked_text(
            current,
            _CORE_MEMORY_TOOL_CONTRACT_HEADER,
            _CORE_MEMORY_TOOL_CONTRACT_FOOTER,
        )
        names = self._active_request_tool_names(req)
        if not self.config.bool("core_memory.llm_management_enabled", True) or (
            names is not None and "memory_companion_core_memory" not in names
        ):
            req.system_prompt = current
            return
        resolved_ctx = ctx
        if resolved_ctx is None:
            fallback = getattr(req, "_memory_companion_fallback_context", None)
            if isinstance(fallback, tuple) and len(fallback) >= 2:
                resolved_ctx = fallback[1]
        configured_mode = normalize_llm_management_mode(
            self._config_text("core_memory.llm_management_mode", "explicit_only")
        )
        scope = clean_text(getattr(resolved_ctx, "scope", ""), 24).lower() if resolved_ctx is not None else ""
        use_proactive = configured_mode == "proactive" and scope == "private"
        contract = _CORE_MEMORY_TOOL_CONTRACT_PROACTIVE if use_proactive else _CORE_MEMORY_TOOL_CONTRACT
        req.system_prompt = f"{current}\n\n{contract}" if current else contract

    def _recall_tools_available_for_request(self, ctx: SessionContext, req: Any = None) -> bool:
        """Return True when active recall or source-query tools can verify memory on this turn."""
        if not self._scope_feature_enabled(ctx, "recall"):
            return False
        recall_enabled = self.config.bool("memory_tools.enable_recall_tool", True)
        sources_enabled = self._memory_reconstruction_enabled(ctx)
        if not recall_enabled and not sources_enabled:
            return False
        if req is None:
            return True
        names = self._active_request_tool_names(req)
        if names is None:
            return True
        available: set[str] = set()
        if recall_enabled:
            available.add("memory_companion_recall")
        if sources_enabled:
            available.update(
                name for name in _RECONSTRUCTION_TOOL_NAMES if name != "memory_companion_recall"
            )
        return bool(names.intersection(available))

    def _remaining_reconstruction_steps(self, event: Any, ctx: SessionContext) -> int:
        if not self._memory_reconstruction_enabled(ctx):
            return 0
        max_steps = self._reconstruction_max_steps()
        key = self._reconstruction_budget_key(event, ctx)
        state = self._reconstruction_states.get(key)
        used = int(state.get("steps") or 0) if isinstance(state, dict) else 0
        return max(0, max_steps - used)

    def _apply_static_recall_contract(
        self,
        req: Any,
        ctx: SessionContext,
        *,
        event: Any = None,
    ) -> None:
        """Apply compact query-tool projection and ONE invariant static recall contract.

        This intentionally ignores per-message keywords so req.system_prompt and
        req.func_tool stay byte-for-byte stable across consecutive turns for
        implicit KV prefix caching.
        """
        current = getattr(req, "system_prompt", "") or ""
        if not isinstance(current, str):
            current = str(current)
        current = remove_marked_text(
            current,
            _RECONSTRUCTION_CONTRACT_HEADER,
            _RECONSTRUCTION_CONTRACT_FOOTER,
        )
        current = remove_marked_text(
            current,
            _RECONSTRUCTION_GUIDANCE_HEADER,
            _RECONSTRUCTION_GUIDANCE_FOOTER,
        )
        current = remove_marked_text(current, _RECALL_GUIDANCE_HEADER, _RECALL_GUIDANCE_FOOTER)
        offer_query_tool(self, req, ctx, event)
        names = self._active_request_tool_names(req)
        has_query_tools = names is None or bool(names.intersection(_RECONSTRUCTION_TOOL_NAMES))
        if self._memory_reconstruction_enabled(ctx) and has_query_tools:
            recall_guidance = _recall_static_guidance(
                range_batch_enabled=source_range_batch_offered(self, ctx, event),
            )
            hoisted = f"{recall_guidance}\n\n{_RECONSTRUCTION_STATIC_GUIDANCE}"
            req.system_prompt = f"{current}\n\n{hoisted}" if current else hoisted
        else:
            req.system_prompt = current

    def _apply_reconstruction_turn_hint(
        self,
        req: Any,
        ctx: SessionContext,
        *,
        event: Any = None,
    ) -> None:
        """Attach per-turn dynamic recall guidance and retrieval counts at the prompt tail."""
        remove_temp_text(req, _RECONSTRUCTION_DYNAMIC_HEADER, _RECONSTRUCTION_DYNAMIC_FOOTER)
        names = self._active_request_tool_names(req)
        if not self._should_offer_memory_reconstruction(ctx):
            if self._memory_reconstruction_enabled(ctx) and names and names.intersection(_RECONSTRUCTION_TOOL_NAMES):
                logger.info(
                    "[MemoryCompanion] recall guidance offered: turn=%s request_tools_at_memory_hook=%s",
                    self._reconstruction_budget_key(event, ctx),
                    ",".join(sorted(names.intersection(_RECONSTRUCTION_TOOL_NAMES))),
                )
            return

        injection_state = self._memory_companion_injection_payload(req)
        if not injection_state:
            injection_state = self._memory_companion_injection_payload(event)
        selected_ids = injection_state.get("selected_memory_ids") if isinstance(injection_state, dict) else []
        selected_count = len(selected_ids) if isinstance(selected_ids, list) else 0
        injected_ids = injection_state.get("injected_memory_ids") if isinstance(injection_state, dict) else None
        injected_label = str(len(injected_ids)) if isinstance(injected_ids, list) else "未确认"
        max_steps = self._reconstruction_max_steps()
        dynamic_line = (
            f"本轮正常检索已选出 {selected_count} 条候选，实际注入条数：{injected_label}；"
            f"导航最多 {max_steps} 步，这是资源上限而不是目标步数。候选数不代表本轮看到了这些证据，注入成功也不表示它们回答了当前问题；无关条目可以忽略。"
        )
        dynamic_text = "\n".join(
            (
                _RECONSTRUCTION_DYNAMIC_HEADER,
                dynamic_line,
                _RECONSTRUCTION_DYNAMIC_FOOTER,
            )
        )
        if not append_temp_text(req, dynamic_text):
            try:
                prompt = str(getattr(req, "prompt", "") or "")
                req.prompt = f"{prompt}\n\n{dynamic_text}" if prompt else dynamic_text
            except (AttributeError, TypeError):
                pass
        # This observes the request at this hook; later host/provider filters
        # can still change it. Never infer tool availability from global active.
        tool_state = "uninspected"
        if names is not None:
            tool_state = ",".join(name for name in _RECONSTRUCTION_TOOL_NAMES if name in names) or "none"
        logger.info(
            "[MemoryCompanion] reconstruction offered: turn=%s request_tools_at_memory_hook=%s selected=%s injected=%s",
            self._reconstruction_budget_key(event, ctx), tool_state, selected_count, injected_label,
        )

    def _apply_reconstruction_contract(
        self,
        req: Any,
        ctx: SessionContext,
        *,
        event: Any = None,
    ) -> None:
        self._apply_static_recall_contract(req, ctx, event=event)
        self._apply_reconstruction_turn_hint(req, ctx, event=event)

    def _memory_reconstruction_enabled(self, ctx: SessionContext) -> bool:
        if not self._scope_feature_enabled(ctx, "recall"):
            return False
        if not self.config.bool("memory_reconstruction.enabled", True):
            return False
        if not self.config.bool("memory_tools.enable_reconstruction_tool", True):
            return False
        return True

    def _should_offer_memory_reconstruction(self, ctx: SessionContext) -> bool:
        if not self._memory_reconstruction_enabled(ctx):
            return False
        text = clean_text(ctx.message_text, 1200)
        if not text:
            return False
        time_intent = parse_time_intent(text)
        # Pure calendar syntax dates (e.g. "9月8日", "9月7日到13日") use the
        # lightweight Recall-Guidance contract so the LLM can call
        # memory_companion_sources directly without forcing reconstruction state.
        time_triggers_reconstruction = bool(
            time_intent.active and time_intent.decision_source != "calendar_syntax"
        )
        return bool(
            time_triggers_reconstruction
            or self._message_requests_temporal_aggregate(text)
            or self._message_is_contextual_memory_request(text)
            or self._message_requests_personalized_context(text)
            or self._message_is_shared_routine_invocation(text)
        )

    def _reconstruction_max_steps(self) -> int:
        return max(1, min(8, self.config.int("memory_reconstruction.max_steps", 3)))

    def _reconstruction_per_step_limit(self, requested: int = 0) -> int:
        configured = max(1, min(12, self.config.int("memory_reconstruction.per_step_limit", 6)))
        try:
            requested_value = int(requested or 0)
        except (TypeError, ValueError):
            requested_value = 0
        if requested_value <= 0:
            return configured
        return max(1, min(configured, requested_value))

    def _reconstruction_scan_limit(self) -> int:
        return max(12, min(200, self.config.int("memory_reconstruction.candidate_scan_limit", 96)))
