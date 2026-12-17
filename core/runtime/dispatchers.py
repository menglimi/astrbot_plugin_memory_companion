"""Background dispatch loops (portrait, ACL reconcile, WAL checkpoint, lifecycle maintenance, core distill, summary drain, consolidator), token usage, and async persistence/weight queues."""
from __future__ import annotations
import asyncio
import hashlib
import json
import math
import time
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable
from ..astrbot_compat import logger
from ..identity import canonical_user_id, normalize_session_context_fields, session_target_id
from ..json_persistence import BackgroundJsonWriter, plain_json_copy
from ..latency import detach_memory_hook_budget
from ..local_time import local_tz
from ..memory_lifecycle import open_loop_expired
from ..memory_revision import current_memory, memory_ref
from ..models import (
    MemoryRecord,
    SessionContext,
    clean_text,
    is_memory_placeholder,
    json_dumps,
    json_loads,
    utc_now,
)
from ..visibility import _platform_family


class ServiceDispatchersMixin:
    """Background dispatch loops (portrait, ACL reconcile, WAL checkpoint, lifecycle maintenance, core distill, summary drain, consolidator), token usage, and async persistence/weight queues."""

    async def read_unified_profile_portrait(self, request: dict[str, Any], *, limit: int = 8) -> dict[str, Any]:
        """Read a pre-authorized low-sensitivity summary through the Bridge."""
        return await self.portraits.read_summary(request, limit=limit)

    async def unified_profile_portrait_status(self, person_id: str) -> dict[str, Any]:
        """Expose synchronization state without returning portrait facts."""
        return await self.portraits.status(person_id)

    async def run_unified_profile_portrait_batch(self, person_id: str, *, run_day: str = "") -> dict[str, Any]:
        return await self.portraits.run_daily_batch(person_id, run_day=run_day)

    def _portrait_window_hours(self) -> tuple[int, int]:
        start = max(0, min(23, self.config.int("portrait.update_window_start_hour", 3)))
        end = max(1, min(24, self.config.int("portrait.update_window_end_hour", 5)))
        if end <= start:
            start, end = 3, 5
        return start, end

    def _portrait_seconds_until_window(self, now: datetime | None = None) -> float:
        local_now = (now or datetime.now(local_tz())).astimezone(local_tz())
        start, end = self._portrait_window_hours()
        if start <= local_now.hour < end:
            return 0.0
        candidate = local_now.replace(hour=start, minute=0, second=0, microsecond=0)
        if local_now.hour >= end:
            candidate += timedelta(days=1)
        return max(1.0, (candidate - local_now).total_seconds())

    def _ensure_portrait_daily_dispatcher(self) -> None:
        """Start one retained scheduler after the first eligible observation."""
        if self._closing or self._closed or not self.config.bool("portrait.daily_dispatch_enabled", True):
            return
        if self._portrait_dispatch_task is not None and not self._portrait_dispatch_task.done():
            return
        task = self._spawn_background(self._portrait_daily_dispatch_loop(), label="portrait-daily-dispatch")
        self._portrait_dispatch_task = task
        if task is not None:
            self._portrait_dispatch_status["state"] = "scheduled"

    def _ensure_acl_projection_reconcile_loop(self) -> None:
        """Start one retained reconciler for the in-process projections.

        The synchronous ACL read must stay free of database I/O, so the
        projection is refreshed in a worker thread: it compares the stored
        revision and rebuilds — plus broadcasts cache invalidation — only when
        data actually changed.
        """
        if self._closing or self._closed:
            return
        if self._acl_reconcile_task is not None and not self._acl_reconcile_task.done():
            return
        task = self._spawn_background(
            self._acl_projection_reconcile_loop(),
            label="acl-projection-reconcile",
        )
        self._acl_reconcile_task = task
        if task is not None:
            self._acl_reconcile_status["state"] = "scheduled"

    @staticmethod
    def _is_maintenance_barrier_error(exc: BaseException | None) -> bool:
        """Return True when *exc* (or its cause chain) is a routine DB maintenance barrier."""
        current: BaseException | None = exc
        seen: set[int] = set()
        for _ in range(6):
            if current is None or id(current) in seen:
                break
            seen.add(id(current))
            if "maintenance barrier active" in str(current).lower():
                return True
            current = current.__cause__ or current.__context__
        return False

    def _clear_maintenance_barrier_backoff(self, task_label: str) -> None:
        state = getattr(self, "_barrier_backoff_log_state", None)
        if isinstance(state, dict):
            state.pop(task_label, None)

    def _log_maintenance_barrier_backoff(
        self,
        task_label: str,
        exc: BaseException,
        *,
        detail: str = "",
    ) -> None:
        """Downgrade routine maintenance-barrier backoff logs to DEBUG (rate-limited INFO if prolonged)."""
        now = time.monotonic()
        state = getattr(self, "_barrier_backoff_log_state", None)
        if not isinstance(state, dict):
            state = {}
            self._barrier_backoff_log_state = state
        first_seen, last_info = state.get(task_label, (now, None))
        elapsed = max(0.0, now - first_seen)
        suffix = f" ({detail})" if detail else ""
        desc = self._describe_exception(exc)
        info_delay = float(getattr(self, "_MAINTENANCE_BARRIER_INFO_DELAY_SECONDS", 60.0))
        info_interval = float(getattr(self, "_MAINTENANCE_BARRIER_INFO_INTERVAL_SECONDS", 60.0))
        if elapsed >= info_delay and (last_info is None or (now - last_info) >= info_interval):
            state[task_label] = (first_seen, now)
            logger.info(
                "[MemoryCompanion] %s 等待维护屏障释放已持续 %.0fs%s，继续安静退避: %s",
                task_label,
                elapsed,
                suffix,
                desc,
            )
            return
        if task_label not in state:
            state[task_label] = (first_seen, last_info)
        logger.debug(
            "[MemoryCompanion] %s 遇维护屏障，安静退避等待下轮%s: %s",
            task_label,
            suffix,
            desc,
        )

    async def _acl_projection_reconcile_loop(self) -> None:
        interval_seconds = float(self._ACL_RECONCILE_INTERVAL_SECONDS)
        await asyncio.sleep(max(5.0, interval_seconds / 4))
        while not self._closing and not self._closed:
            try:
                self._acl_reconcile_status["state"] = "running"
                result = await self._run_store_sync(self.store.reconcile_caches_sync)
                self._clear_maintenance_barrier_backoff("ACL 投影对账")
                self._acl_reconcile_status.update(
                    {
                        "state": "scheduled",
                        "last_error": "",
                        "last_completed_at": utc_now(),
                        "last_revision": str(result.get("revision", "")),
                        "last_changed": bool(result.get("changed")),
                    }
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._is_maintenance_barrier_error(exc):
                    self._acl_reconcile_status.update(
                        {
                            "state": "scheduled",
                            "last_error": "",
                        }
                    )
                    self._log_maintenance_barrier_backoff("ACL 投影对账", exc)
                else:
                    self._clear_maintenance_barrier_backoff("ACL 投影对账")
                    self._acl_reconcile_status.update(
                        {
                            "state": "degraded",
                            "last_error": self._describe_exception(exc),
                            "last_completed_at": utc_now(),
                        }
                    )
                    logger.warning("[MemoryCompanion] ACL 投影对账失败: %s", exc, exc_info=True)
            await asyncio.sleep(interval_seconds)

    def _ensure_wal_checkpoint_loop(self) -> None:
        """Start one retained, low-frequency WAL truncation task.

        The dedicated candidate-load read connection can keep the passive
        auto-checkpoint from ever truncating the ``-wal`` file, so it grows to
        its high-water mark (a 146MB WAL was observed). This task periodically
        runs a best-effort ``wal_checkpoint(TRUNCATE)`` when the WAL exceeds a
        threshold, bounding its size without touching the request path.
        """
        if self._closing or self._closed:
            return
        if not self.config.bool("maintenance.wal_checkpoint_enabled", True):
            return
        if self._wal_checkpoint_task is not None and not self._wal_checkpoint_task.done():
            return
        task = self._spawn_background(
            self._wal_checkpoint_loop(),
            label="wal-checkpoint",
        )
        self._wal_checkpoint_task = task
        if task is not None:
            self._wal_checkpoint_status["state"] = "scheduled"

    async def _wal_checkpoint_loop(self) -> None:
        interval_seconds = max(
            60,
            self.config.int("maintenance.wal_checkpoint_interval_seconds", 1800),
        )
        await asyncio.sleep(max(30, interval_seconds // 6))
        while (
            not self._closing
            and not self._closed
            and self.config.bool("maintenance.wal_checkpoint_enabled", True)
        ):
            min_wal_bytes = max(
                1024 * 1024,
                self.performance_plan().wal_checkpoint_min_bytes,
            )
            try:
                self._wal_checkpoint_status["state"] = "running"
                result = await self.store.wal_checkpoint_truncate(min_wal_bytes=min_wal_bytes)
                self._clear_maintenance_barrier_backoff("WAL checkpoint")
                self._wal_checkpoint_status.update(
                    {
                        "state": "scheduled",
                        "last_error": "",
                        "last_completed_at": utc_now(),
                        "last_result": result,
                    }
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._is_maintenance_barrier_error(exc):
                    self._wal_checkpoint_status.update(
                        {
                            "state": "scheduled",
                            "last_error": "",
                        }
                    )
                    self._log_maintenance_barrier_backoff("WAL checkpoint", exc)
                else:
                    self._clear_maintenance_barrier_backoff("WAL checkpoint")
                    self._wal_checkpoint_status.update(
                        {
                            "state": "degraded",
                            "last_error": self._describe_exception(exc),
                            "last_completed_at": utc_now(),
                        }
                    )
                    logger.warning("[MemoryCompanion] WAL checkpoint 任务失败: %s", exc, exc_info=True)
            await asyncio.sleep(interval_seconds)

    def _ensure_lifecycle_maintenance_dispatcher(self) -> None:
        """Start one retained, low-frequency natural-forgetting scheduler."""
        if self._closing or self._closed or not self.config.bool("maintenance.auto_schedule_enabled", True):
            return
        if self._maintenance_dispatch_task is not None and not self._maintenance_dispatch_task.done():
            return
        task = self._spawn_background(
            self._lifecycle_maintenance_dispatch_loop(),
            label="lifecycle-maintenance",
        )
        self._maintenance_dispatch_task = task
        if task is not None:
            self._maintenance_dispatch_status["state"] = "scheduled"

    @staticmethod
    def _core_distill_line(record: Any) -> str:
        return clean_text(record.content, 120)

    @staticmethod
    def _core_distill_owner(record: MemoryRecord) -> tuple[str, str, str, str, str, str] | None:
        """Identify the original visibility boundary before promoting a fact."""
        scope = clean_text(record.scope, 24).lower()
        visibility = clean_text(record.visibility, 40).lower()
        allowed = {
            "global": {"bot_self"},
            "private": {"private_pair", "bot_self"},
            "group": {"group_public", "bot_self"},
        }
        if visibility not in allowed.get(scope, set()):
            return None
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        bot_id = clean_text(record.owner_bot_id, 120)
        metadata_bot_id = clean_text(metadata.get("owner_bot_id"), 120)
        platform = _platform_family(record.platform)
        if (
            not bot_id or bot_id == "self" or not platform or bot_id.casefold() == platform
            or (metadata_bot_id and metadata_bot_id != bot_id)
        ):
            return None
        if len(platform) > 80:
            return None
        if scope == "private":
            # A memory's subject may be a third person mentioned in this chat.
            # Only the session itself identifies the private window's owner.
            target_id = canonical_user_id(session_target_id(record.session_id, "private"))
            if not target_id:
                return None
        elif scope == "group":
            target_id = clean_text(record.group_id, 160)
            session_target = session_target_id(record.session_id, "group")
            if not target_id or (session_target and session_target != target_id):
                return None
        else:
            target_id = ""
        persona_id = clean_text(metadata.get("persona_id"), 120)
        session_id = clean_text(record.session_id, 220)
        return scope, target_id, bot_id, platform, persona_id, session_id

    @classmethod
    def _core_distill_source_owner(cls, record: MemoryRecord) -> tuple[str, str, str, str, str, str] | None:
        from ..retrieval import RetrievalEngine
        if (
            record.memory_type == "core_memory"
            or record.lifecycle not in {"stable_memory", "working_memory", ""}
            or record.review_status in {"pending", "rejected"}
            or record.sensitivity == "restricted"
            or not current_memory(record)
            or open_loop_expired(record)
            or is_memory_placeholder(record)
            or not RetrievalEngine._profile_retrieval_decision(record)[0]
        ):
            return None
        return cls._core_distill_owner(record)

    @staticmethod
    def _core_distill_block_owner(block: MemoryRecord) -> tuple[str, str, str, str, str, str]:
        metadata = block.metadata if isinstance(block.metadata, dict) else {}
        return (
            clean_text(metadata.get("core_scope"), 24).lower(),
            clean_text(metadata.get("target_id"), 160),
            clean_text(metadata.get("owner_bot_id"), 120),
            _platform_family(block.platform),
            clean_text(metadata.get("persona_id"), 120),
            clean_text(block.session_id, 220),
        )

    def mark_core_distill_dirty(self, session_id: str = "", *, reason: str = "") -> None:
        """Mark core-memory auto-distillation queue dirty on real memory write events."""
        token = clean_text(session_id, 200) or "*"
        lock = getattr(self, "_core_distill_dirty_lock", None)
        queue = getattr(self, "_core_distill_dirty_queue", None)
        if lock is None or queue is None:
            return
        with lock:
            queue.add(token)

    def _bump_core_memory_mutation_seq(self) -> int:
        with self._frozen_core_lock():
            self._core_memory_mutation_seq = int(getattr(self, "_core_memory_mutation_seq", 0)) + 1
            return self._core_memory_mutation_seq

    async def auto_distill_core_memory(self, *, only_if_dirty: bool = False) -> dict[str, Any]:
        """按原始可见边界将长期记忆沉淀为核心块，不改写手工块。

        后台周期任务传入 ``only_if_dirty=True`` 时走事件脏队列 + revision 检查：
        无新记忆写入时 0ms 跳过，彻底杜绝每 10 分钟空跑扫描与打破缓存。
        """
        if only_if_dirty:
            lock = getattr(self, "_core_distill_dirty_lock", None)
            queue = getattr(self, "_core_distill_dirty_queue", None)
            has_dirty = False
            if lock is not None and queue is not None:
                with lock:
                    has_dirty = bool(queue)
            if not has_dirty:
                try:
                    current_rev = await self.store.memory_revision()
                except Exception:
                    current_rev = ""
                last_rev = getattr(self, "_core_distill_last_revision", "")
                startup_rev = getattr(self, "_core_distill_startup_revision", "")
                if current_rev and (
                    (last_rev and current_rev == last_rev)
                    or (not last_rev and current_rev in {"0", startup_rev})
                ):
                    if not last_rev:
                        self._core_distill_last_revision = current_rev
                    return {
                        "ok": True,
                        "code": "skipped_clean_idle",
                        "created": 0,
                        "updated": 0,
                        "removed": 0,
                    }
        async with self._core_distill_lock:
            lock = getattr(self, "_core_distill_dirty_lock", None)
            queue = getattr(self, "_core_distill_dirty_queue", None)
            if lock is not None and queue is not None:
                with lock:
                    queue.clear()
            task = asyncio.create_task(self._auto_distill_core_memory_locked())
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                # A cancelled database await may still be writing in its worker
                # thread. Keep the lock until this run has actually finished.
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not task.cancelled():
                    task.exception()
                raise
            try:
                self._core_distill_last_revision = await self.store.memory_revision()
            except Exception:
                pass
            if isinstance(result, dict) and (
                int(result.get("created", 0) or 0)
                or int(result.get("updated", 0) or 0)
                or int(result.get("removed", 0) or 0)
            ):
                bump = getattr(self, "_bump_core_memory_mutation_seq", None)
                if callable(bump):
                    bump()
            return result

    async def _auto_distill_core_memory_locked(self) -> dict[str, Any]:
        if not self.config.bool("core_memory.enabled", True):
            return {"ok": True, "code": "core_memory_disabled"}
        if not self.config.bool("core_memory.auto_distill_enabled", True):
            return {"ok": True, "code": "auto_distill_disabled"}
        max_blocks = max(1, self.config.int("core_memory.auto_distill_max_blocks", 3))
        existing = await self.list_core_memory_blocks()
        min_salience = self.config.float("core_memory.auto_distill_min_salience", 0.45)
        try:
            memories = await self.store.list_memories(limit=1200, include_pending=False)
        except Exception as exc:
            return {"ok": False, "code": "list_failed", "error": self._describe_exception(exc)}
        buckets: dict[tuple[str, str, str, str, str, str], list[MemoryRecord]] = defaultdict(list)
        for record in memories:
            owner = self._core_distill_source_owner(record)
            if owner is None:
                continue
            try:
                score = float(record.salience or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            if score < min_salience:
                continue
            buckets[owner].append(record)
        automatic_blocks = [block for block in existing if block.source_plugin == "memory_companion_core_auto"]
        automatic = {
            self._core_distill_block_owner(block): block
            for block in automatic_blocks
        }
        source_ids = [
            ref.get("id", "")
            for block in automatic.values()
            for ref in (block.metadata or {}).get("core_source_refs", [])
            if isinstance(ref, dict)
        ]
        previous_sources: dict[str, MemoryRecord] = {}
        for start in range(0, len(source_ids), 400):
            previous_sources.update(await self.store.get_memories_by_ids(source_ids[start:start + 400]))
        created = 0
        updated = 0
        removed = 0
        scope_order = {"global": 0, "private": 1, "group": 2}
        for owner in sorted(set(buckets) | set(automatic), key=lambda key: (scope_order.get(key[0], 3), key[1:])):
            scope, target_id, bot_id, platform, persona_id, session_id = owner
            if scope not in scope_order or not bot_id or not platform:
                continue
            matching = automatic.get(owner)
            rows = sorted(buckets.get(owner, []), key=lambda item: float(item.salience or 0.0), reverse=True)
            if matching is None and len(rows) < 2:
                continue
            selected: list[MemoryRecord] = []
            seen: set[str] = set()
            old_refs = (matching.metadata or {}).get("core_source_refs", []) if matching else []
            old_sources = [previous_sources.get(ref.get("id", "")) for ref in old_refs if isinstance(ref, dict)]
            for record in old_sources + rows[:6]:
                if record is None or self._core_distill_source_owner(record) != owner:
                    continue
                fact = self._core_distill_line(record)
                if not fact or fact.casefold() in seen:
                    continue
                seen.add(fact.casefold())
                selected.append(record)
            selected = selected[-20:]
            if not selected:
                if matching is not None:
                    result = await self.store.delete_automatic_core_memory(
                        matching.id, expected_revision=(matching.metadata or {}).get("core_revision", 0)
                    )
                    removed += int(result.get("ok", False))
                continue
            platform_label = platform if len(platform) <= 40 else platform[:30] + "-" + hashlib.sha256(platform.encode()).hexdigest()[:12]
            label = "长期记忆·" + {"global": "整体", "private": "私聊", "group": "群聊"}[scope] + "·" + platform_label
            if session_id:
                label += "·" + hashlib.sha256(session_id.encode()).hexdigest()[:12]
            payload = {
                "label": label,
                "content": "；".join(self._core_distill_line(record) for record in selected),
                "scope": scope,
                "target_id": target_id,
                "kind": "fact",
                "priority": 60,
                "bot_id": bot_id,
                "platform": platform,
                "persona_id": persona_id,
                "session_id": session_id,
                "core_source_refs": [memory_ref(record) for record in selected],
            }
            if matching is not None:
                if payload["content"] == matching.content and payload["core_source_refs"] == old_refs:
                    continue
                payload["id"] = matching.id
                payload["expected_revision"] = matching.metadata.get("core_revision", 0)
            elif len(automatic_blocks) + created - removed >= max_blocks:
                continue
            result = await self.save_core_memory_block(payload, auto_distilled=True)
            if result.get("ok"):
                if matching is None:
                    created += 1
                else:
                    updated += 1
                logger.info(
                    "[MemoryCompanion] 自动沉淀核心记忆块: %s%s",
                    label,
                    "（合并更新）" if payload.get("id") else "",
                )
        return {"ok": True, "code": "distilled", "created": created, "updated": updated, "removed": removed, "blocks": len(existing) + created - removed}

    async def _lifecycle_maintenance_dispatch_loop(self) -> None:
        startup_delay = max(
            5,
            self.config.int("maintenance.auto_startup_delay_seconds", 300),
        )
        interval_hours = max(
            1,
            self.config.int("maintenance.auto_interval_hours", 24),
        )
        await asyncio.sleep(startup_delay)
        while (
            not self._closing
            and not self._closed
            and self.config.bool("maintenance.auto_schedule_enabled", True)
        ):
            try:
                self._maintenance_dispatch_status["state"] = "running"
                result = await self.sleep_maintenance(reason="scheduled_natural_forgetting")
                try:
                    await self.auto_distill_core_memory(only_if_dirty=True)
                except Exception as exc:
                    if self._is_maintenance_barrier_error(exc):
                        self._log_maintenance_barrier_backoff("核心记忆自动沉淀", exc)
                    else:
                        logger.warning("[MemoryCompanion] 核心记忆自动沉淀失败: %s", exc)
                try:
                    await self.recover_transient_quarantined_batches()
                except Exception as exc:
                    if self._is_maintenance_barrier_error(exc):
                        self._log_maintenance_barrier_backoff("自动解冻瞬时错误隔离批次", exc)
                    else:
                        logger.warning("[MemoryCompanion] 自动解冻瞬时错误隔离批次失败: %s", exc)
                quarantine_days = self.config.int("memory_summary.quarantine_auto_retry_days", 7)
                if quarantine_days > 0:
                    await self.store.reap_stale_quarantined_batches(
                        older_than_days=quarantine_days,
                        limit=max(1, self.config.int("memory_summary.quarantine_auto_retry_limit", 50)),
                    )
                try:
                    await self.maybe_run_daily_backup()
                except Exception as exc:
                    if self._is_maintenance_barrier_error(exc):
                        self._log_maintenance_barrier_backoff("每日自动滚动备份", exc)
                    else:
                        logger.warning("[MemoryCompanion] 每日自动滚动备份失败: %s", exc)
                self._clear_maintenance_barrier_backoff("自动自然遗忘维护")
                self._maintenance_dispatch_status.update(
                    {
                        "state": "scheduled",
                        "last_error": "",
                        "last_completed_at": clean_text(result.get("ran_at"), 80),
                    }
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._is_maintenance_barrier_error(exc):
                    self._maintenance_dispatch_status.update(
                        {
                            "state": "scheduled",
                            "last_error": "",
                        }
                    )
                    self._log_maintenance_barrier_backoff("自动自然遗忘维护", exc)
                else:
                    self._clear_maintenance_barrier_backoff("自动自然遗忘维护")
                    self._maintenance_dispatch_status.update(
                        {
                            "state": "degraded",
                            "last_error": self._describe_exception(exc),
                            "last_completed_at": utc_now(),
                        }
                    )
                    logger.warning("[MemoryCompanion] 自动自然遗忘维护失败: %s", exc, exc_info=True)
            await asyncio.sleep(interval_hours * 3600)

    def _ensure_summary_drain_dispatcher(self) -> None:
        """Start the retained backlog drain: raw timeline -> memory, oldest first."""
        if self._closing or self._closed or not self.config.bool("memory_summary.auto_drain_enabled", True):
            return
        if self._summary_drain_task is not None and not self._summary_drain_task.done():
            return
        task = self._spawn_background(
            self._summary_drain_dispatch_loop(),
            label="summary-drain",
            defer_during_grace=True,
        )
        self._summary_drain_task = task
        if task is not None:
            self._summary_drain_status["state"] = "scheduled"

    async def _summary_drain_dispatch_loop(self) -> None:
        startup_delay = max(10, self.config.int("memory_summary.auto_drain_startup_delay_seconds", 120))
        await asyncio.sleep(startup_delay)
        orphan_cleaned = False
        while not self._closing and not self._closed and self.config.bool("memory_summary.auto_drain_enabled", True):
            try:
                if not orphan_cleaned:
                    try:
                        retired = await self.store.close_orphan_retry_batches()
                        if retired:
                            logger.info("[MemoryCompanion] 清理无原文的排队批次: %s 条", retired)
                        self._clear_maintenance_barrier_backoff("清理无原文批次")
                        orphan_cleaned = True
                    except Exception as exc:
                        if self._is_maintenance_barrier_error(exc):
                            self._log_maintenance_barrier_backoff("清理无原文批次", exc)
                        else:
                            self._clear_maintenance_barrier_backoff("清理无原文批次")
                            logger.warning("[MemoryCompanion] 清理无原文批次失败: %s", exc)
                            orphan_cleaned = True
                try:
                    distilled = await self.auto_distill_core_memory(only_if_dirty=True)
                    self._clear_maintenance_barrier_backoff("核心记忆自动沉淀")
                    if distilled and distilled.get("created"):
                        logger.info(
                            "[MemoryCompanion] 核心记忆自动沉淀: %s 块", distilled.get("created")
                        )
                except Exception as exc:
                    if self._is_maintenance_barrier_error(exc):
                        self._log_maintenance_barrier_backoff("核心记忆自动沉淀", exc)
                    else:
                        self._clear_maintenance_barrier_backoff("核心记忆自动沉淀")
                        logger.warning("[MemoryCompanion] 核心记忆自动沉淀失败: %s", exc)
                per_round = max(1, self.config.int("memory_summary.auto_drain_sessions_per_round", 5))
                sessions = await self.store.list_summary_backlog_sessions(limit=per_round)
                self._summary_drain_status.update(
                    {"state": "running", "last_result": "backlog=%d" % len(sessions), "last_error": ""}
                )
                barrier_hit = False
                for item in sessions:
                    if self._closing or self._closed:
                        break
                    session_id = clean_text(item.get("session_id"), 200)
                    if not session_id:
                        continue
                    ctx = await self._enrich_backlog_summary_context(
                        session_id=session_id,
                        scope=clean_text(item.get("scope"), 40),
                        bot_id=clean_text(item.get("bot_id"), 120),
                    )
                    if ctx is None:
                        continue
                    try:
                        memory_id = await self.maybe_summarize_session(ctx, allow_aged_backlog=True)
                        self._clear_maintenance_barrier_backoff("自动消化")
                        if memory_id:
                            logger.info(
                                "[MemoryCompanion] 自动消化完成: session=%s memory=%s", session_id, memory_id
                            )
                        else:
                            logger.debug(
                                "[MemoryCompanion] 自动消化跳过: session=%s",
                                session_id,
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if self._is_maintenance_barrier_error(exc):
                            barrier_hit = True
                            self._log_maintenance_barrier_backoff(
                                "自动消化", exc, detail=f"session={session_id}"
                            )
                            break
                        self._clear_maintenance_barrier_backoff("自动消化")
                        logger.warning(
                            "[MemoryCompanion] 自动消化失败: session=%s error=%s",
                            session_id,
                            self._describe_exception(exc),
                        )
                    await asyncio.sleep(2)
                if not barrier_hit:
                    self._clear_maintenance_barrier_backoff("自动消化循环")
                self._summary_drain_status.update(
                    {"state": "scheduled", "last_completed_at": utc_now()}
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._is_maintenance_barrier_error(exc):
                    self._summary_drain_status.update({"state": "scheduled", "last_error": ""})
                    self._log_maintenance_barrier_backoff("自动消化循环", exc)
                else:
                    self._clear_maintenance_barrier_backoff("自动消化循环")
                    self._summary_drain_status.update(
                        {"state": "degraded", "last_error": self._describe_exception(exc)}
                    )
                    logger.warning("[MemoryCompanion] 自动消化循环异常: %s", exc, exc_info=True)
            await asyncio.sleep(
                max(60, self.config.int("memory_summary.auto_drain_interval_minutes", 10) * 60)
            )

    @staticmethod
    def _is_synthetic_non_chat_session(session_id: str, scope: str = "") -> bool:
        sid = clean_text(session_id, 200).casefold()
        sc = clean_text(scope, 40).lower()
        if sid.startswith(("private_companion:", "private_companion_v2:", "together_companion:")):
            return True
        if sc and sc not in {"private", "group"}:
            return True
        return False

    async def _enrich_backlog_summary_context(
        self,
        *,
        session_id: str,
        scope: str = "",
        bot_id: str = "",
    ) -> SessionContext | None:
        """Build a fully populated SessionContext for background backlog summarization."""
        sid = clean_text(session_id, 200)
        if not sid or self._is_synthetic_non_chat_session(sid, scope):
            return None
        normalized = normalize_session_context_fields(session_id=sid, scope=scope)
        resolved_scope = clean_text(normalized.get("scope"), 40).lower()
        if resolved_scope not in {"private", "group"}:
            return None
        platform = clean_text(normalized.get("platform"), 80)
        user_id = clean_text(normalized.get("user_id"), 120)
        group_id = clean_text(normalized.get("group_id"), 120)
        resolved_bot_id = clean_text(bot_id, 120)
        if resolved_bot_id.casefold() in {"self", "bot", "bot_self", "unknown"}:
            resolved_bot_id = ""
        persona_id = ""
        user_name = ""
        group_name = ""

        placeholders = {"", "self", "bot", "bot_self", "unknown", "none", "null"}
        try:
            window = await self.store.unsummarized_timeline_window(
                session_id=sid,
                scope=resolved_scope,
                limit=12,
                exclude_assigned=True,
                bot_id=resolved_bot_id,
            )
            rows = list((window or {}).get("rows") or [])
        except Exception:
            rows = []

        for row in reversed(rows):
            if not isinstance(row, dict):
                continue
            meta = row.get("metadata")
            if isinstance(meta, str):
                meta = json_loads(meta, {})
            if not isinstance(meta, dict):
                meta = {}
            if not platform:
                cand_plat = clean_text(meta.get("platform"), 80)
                if cand_plat and cand_plat.casefold() not in {"cron", "unknown", "private_companion", "private_companion_v2"}:
                    platform = cand_plat
            if not resolved_bot_id:
                for key in ("bot_id", "owner_bot_id"):
                    cand_bot = clean_text(meta.get(key), 120)
                    if cand_bot and cand_bot.casefold() not in placeholders:
                        resolved_bot_id = cand_bot
                        break
                if not resolved_bot_id:
                    row_bot = clean_text(row.get("bot_id"), 120)
                    if row_bot and row_bot.casefold() not in placeholders:
                        resolved_bot_id = row_bot
            if not persona_id:
                cand_persona = clean_text(meta.get("persona_id"), 120)
                if cand_persona and cand_persona.casefold() not in placeholders:
                    persona_id = cand_persona
            if resolved_scope == "private":
                if not user_id:
                    for cand in (
                        meta.get("user_id"),
                        meta.get("participant_user_id"),
                        row.get("object_id"),
                        row.get("subject_id"),
                    ):
                        cleaned = clean_text(cand, 120)
                        if cleaned and cleaned.casefold() not in placeholders and cleaned != resolved_bot_id:
                            user_id = cleaned
                            break
                if not user_name:
                    cand_name = clean_text(meta.get("user_name") or meta.get("sender_name"), 80)
                    if cand_name and cand_name.casefold() not in placeholders and cand_name != user_id:
                        user_name = cand_name
            else:
                if not group_id:
                    for cand in (meta.get("group_id"), meta.get("source_group_id")):
                        cleaned = clean_text(cand, 120)
                        if cleaned and cleaned.casefold() not in placeholders:
                            group_id = cleaned
                            break
                if not group_name:
                    cand_gname = clean_text(meta.get("group_name"), 80)
                    if cand_gname and cand_gname.casefold() not in placeholders:
                        group_name = cand_gname

        if resolved_scope == "private" and user_id:
            relation_address = ""
            try:
                relation_address = await self.store.resolve_identity_relation_address(
                    user_id, platform=platform
                )
            except Exception:
                relation_address = ""
            if relation_address:
                user_name = relation_address
            elif not user_name:
                try:
                    user_name = await self.store.resolve_identity_display_name(
                        "user", user_id, platform=platform
                    )
                except Exception:
                    user_name = ""
        elif resolved_scope == "group" and group_id and not group_name:
            try:
                group_name = await self.store.resolve_identity_display_name(
                    "group", group_id, platform=platform
                )
            except Exception:
                group_name = ""

        return SessionContext(
            session_id=sid,
            scope=resolved_scope,
            platform=platform,
            user_id=user_id,
            group_id=group_id,
            user_name=user_name,
            group_name=group_name,
            bot_id=resolved_bot_id,
            persona_id=persona_id,
        )

    async def _portrait_daily_dispatch_loop(self) -> None:
        """Run only in the configured daily window, never on a message path."""
        while not self._closing and not self._closed and self.config.bool("portrait.daily_dispatch_enabled", True):
            try:
                delay = self._portrait_seconds_until_window()
                if delay > 0:
                    await asyncio.sleep(delay)
                if self._closing or self._closed:
                    break
                await self.run_due_portrait_batches(force_window=True)
                # One bounded retry window supports the configured second
                # attempt without turning evidence capture into LLM work.
                await asyncio.sleep(15 * 60)
                if self._portrait_seconds_until_window() == 0:
                    await self.run_due_portrait_batches(force_window=True)
                # Do not repeatedly re-enter the same window after the two
                # bounded attempts.  The next pass begins on the next local
                # calendar day.
                next_start = (datetime.now(local_tz()) + timedelta(days=1)).replace(
                    hour=self._portrait_window_hours()[0], minute=0, second=0, microsecond=0
                )
                await asyncio.sleep(max(60.0, (next_start - datetime.now(local_tz())).total_seconds()))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._portrait_dispatch_status.update({
                    "state": "degraded",
                    "last_result": clean_text(exc, 160) or "bridge_degraded",
                    "last_completed_at": utc_now(),
                })
                await asyncio.sleep(15 * 60)

    async def run_due_portrait_batches(self, *, force_window: bool = False) -> dict[str, Any]:
        now = datetime.now(local_tz())
        if not force_window and self._portrait_seconds_until_window(now) > 0:
            return {"ok": True, "code": "portrait_window_closed", "processed": 0, "results": []}
        run_day = now.date().isoformat()
        people = await self.store.list_pending_portrait_people(limit=500)
        results: list[dict[str, Any]] = []
        for person_id in people:
            result = await self.portraits.run_daily_batch(person_id, run_day=run_day)
            results.append({"person_id": person_id, "code": clean_text(result.get("code"), 80), "ok": bool(result.get("ok"))})
        code = "profile_exact" if any(item["ok"] for item in results) else "portrait_insufficient_evidence"
        self._portrait_dispatch_status.update({
            "state": "ready",
            "last_run_day": run_day,
            "last_result": code,
            "last_completed_at": utc_now(),
        })
        return {"ok": True, "code": code, "processed": len(results), "results": results}

    def _core_consolidator_seconds_until_window(self, now: datetime | None = None) -> float:
        local_now = (now or datetime.now(local_tz())).astimezone(local_tz())
        window_hour = max(0, min(23, self.config.int("core_memory.consolidator_window_hour", 4)))
        if local_now.hour == window_hour:
            return 0.0
        candidate = local_now.replace(hour=window_hour, minute=0, second=0, microsecond=0)
        if local_now.hour > window_hour:
            candidate += timedelta(days=1)
        return max(1.0, (candidate - local_now).total_seconds())

    def _ensure_core_consolidator_dispatcher(self) -> None:
        """Start the optional background core-memory consolidator when explicitly enabled."""
        cfg = getattr(self, "config", None)
        bool_getter = getattr(cfg, "bool", None)
        if (
            getattr(self, "_closing", False)
            or getattr(self, "_closed", False)
            or not callable(bool_getter)
            or not bool_getter("core_memory.consolidator_enabled", False)
        ):
            return
        task = getattr(self, "_core_consolidator_task", None)
        if task is not None and not task.done():
            return
        spawn = getattr(self, "_spawn_background", None)
        if not callable(spawn):
            return
        task = spawn(
            self._core_consolidator_dispatch_loop(),
            label="core-memory-consolidator",
            defer_during_grace=True,
        )
        self._core_consolidator_task = task
        if task is not None:
            status = getattr(self, "_core_consolidator_status", None)
            if isinstance(status, dict):
                status["state"] = "scheduled"

    async def run_core_memory_consolidator(
        self,
        *,
        dry_run: bool = False,
        force: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run one serialized core-memory consolidation check/pass."""
        from ..core_memory_consolidator import consolidate_core_memories
        lock = getattr(self, "_core_consolidator_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._core_consolidator_lock = lock
        async with lock:
            result = await consolidate_core_memories(
                self,
                dry_run=dry_run,
                force=force,
                now=now,
            )
            status = getattr(self, "_core_consolidator_status", None)
            if isinstance(status, dict) and not dry_run:
                status.update(
                    {
                        "state": "ready" if result.get("ok") else "degraded",
                        "last_run_day": clean_text(result.get("last_daily_evolution_date"), 24),
                        "last_msg_at": clean_text(result.get("last_consolidated_msg_at"), 80),
                        "last_result": clean_text(result.get("code"), 80),
                        "last_completed_at": utc_now(),
                    }
                )
            return result

    async def _core_consolidator_dispatch_loop(self) -> None:
        """Dedicated daily-window / incremental-interval loop (never tied to 2-min summary drain)."""
        await asyncio.sleep(60.0)
        while (
            not self._closing
            and not self._closed
            and self.config.bool("core_memory.consolidator_enabled", False)
        ):
            try:
                interval_minutes = max(
                    0,
                    min(1440, self.config.int("core_memory.consolidator_interval_minutes", 0)),
                )
                if interval_minutes > 0:
                    await self.run_core_memory_consolidator()
                    await asyncio.sleep(max(60.0, float(interval_minutes * 60)))
                else:
                    delay = self._core_consolidator_seconds_until_window()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    if self._closing or self._closed:
                        break
                    if not self.config.bool("core_memory.consolidator_enabled", False):
                        break
                    run_day = datetime.now(local_tz()).date()
                    await self.run_core_memory_consolidator()
                    window_hour = max(
                        0, min(23, self.config.int("core_memory.consolidator_window_hour", 4))
                    )
                    next_day = run_day + timedelta(days=1)
                    next_start = datetime(
                        next_day.year,
                        next_day.month,
                        next_day.day,
                        window_hour,
                        0,
                        0,
                        tzinfo=local_tz(),
                    )
                    await asyncio.sleep(
                        max(60.0, (next_start - datetime.now(local_tz())).total_seconds())
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                status = getattr(self, "_core_consolidator_status", None)
                if isinstance(status, dict):
                    status.update(
                        {
                            "state": "degraded",
                            "last_result": clean_text(exc, 160) or "consolidator_error",
                            "last_completed_at": utc_now(),
                        }
                    )
                logger.warning("[MemoryCompanion] 核心记忆后台整理循环异常: %s", exc)
                await asyncio.sleep(15 * 60)

    def _load_token_usage(self) -> dict[str, Any]:
        try:
            if not self.token_usage_path.exists():
                return {}
            payload = json.loads(self.token_usage_path.read_text(encoding="utf-8"))
            return self._normalize_token_usage(payload) if isinstance(payload, dict) else {}
        except Exception as exc:
            logger.warning("[MemoryCompanion] Token 统计读取失败，已从空统计开始: %s", exc)
            return {}

    def _save_token_usage(self, *, force: bool = False) -> None:
        """Persist the token statistics without blocking the event loop.

        The document reaches roughly megabytes, so ``json.dumps(indent=2)`` alone
        costs tens of milliseconds. Updates during the throttle interval still
        mark the writer dirty so shutdown flushes them; otherwise updates are
        coalesced into a background write and ``force`` publishes synchronously.
        """
        if force:
            self._token_usage_writer.flush()
            return
        self._token_usage_writer.mark_dirty()
        now_ts = time.time()
        if now_ts - self._token_usage_last_save_at < self._TOKEN_USAGE_SAVE_INTERVAL_SECONDS:
            return
        self._token_usage_last_save_at = now_ts
        self._token_usage_writer.request()

    def _token_usage_snapshot(self) -> Any:
        usage = self._token_usage if isinstance(self._token_usage, dict) else {}
        return plain_json_copy(usage)

    @property
    def _token_usage_writer(self) -> BackgroundJsonWriter:
        writer = self.__dict__.get("_token_usage_writer_instance")
        if writer is None:
            writer = BackgroundJsonWriter(
                path=lambda: self.token_usage_path,
                snapshot=self._token_usage_snapshot,
                serialise=lambda document: json.dumps(document, ensure_ascii=False, separators=(",", ":")),
                spawn=lambda coro: self._spawn_persistence_task(coro, label="token-usage-save"),
                label="Token 统计",
            )
            self._token_usage_writer_instance = writer
        return writer

    @property
    def _relationship_phase_writer(self) -> BackgroundJsonWriter:
        writer = self.__dict__.get("_relationship_phase_writer_instance")
        if writer is None:
            writer = BackgroundJsonWriter(
                path=lambda: self._RELATIONSHIP_PHASE_FILE,
                snapshot=self._relationship_phase_snapshot,
                serialise=json_dumps,
                spawn=lambda coro: self._spawn_persistence_task(coro, label="relationship-phase-save"),
                label="关系阶段状态",
            )
            self._relationship_phase_writer_instance = writer
        return writer

    def token_usage_summary(self) -> dict[str, Any]:
        usage = self._token_usage if isinstance(self._token_usage, dict) else {}
        payload = self._normalize_token_usage(json_loads(json_dumps(usage), {}))
        if not isinstance(payload, dict):
            payload = {}
        diagnostics: dict[str, Any] = {}
        by_task = payload.get("by_task") if isinstance(payload.get("by_task"), dict) else {}
        summary_stats = by_task.get("memory_summary") if isinstance(by_task.get("memory_summary"), dict) else {}
        repair_stats = (
            by_task.get("memory_summary_repair")
            if isinstance(by_task.get("memory_summary_repair"), dict)
            else {}
        )
        summary_calls = max(0, self._safe_int(summary_stats.get("calls"))) + max(
            0, self._safe_int(repair_stats.get("calls"))
        )
        summary_out = max(0, self._safe_int(summary_stats.get("output_tokens"))) + max(
            0, self._safe_int(repair_stats.get("output_tokens"))
        )
        avg_summary_out = round(summary_out / summary_calls, 1) if summary_calls > 0 else 0.0
        current_thinking_mode = self._summary_thinking_mode()
        diagnostics["summary_avg_output_tokens"] = avg_summary_out
        diagnostics["summary_thinking_mode"] = current_thinking_mode
        if summary_calls >= 3 and avg_summary_out >= 4000.0 and current_thinking_mode == "inherit":
            diagnostics["summary_output_advisory"] = {
                "code": "high_summary_output_tokens",
                "avg_output_tokens": avg_summary_out,
                "threshold": 4000,
                "calls": summary_calls,
                "current_thinking_mode": current_thinking_mode,
                "tip": (
                    f"记忆总结近期平均输出 {avg_summary_out:.0f} Token/次（高于 4000），"
                    "通常是因为所选总结模型默认开启高强度思考链。当前保持你的 inherit 设置不变；"
                    "如需节省后台输出开销，可在配置中按需选择 memory_summary.thinking_mode = smart / low / minimal。"
                ),
            }
        payload.update(
            {
                "token_usage_schema_version": 2,
                "available": True,
                "display_name": "我会牢牢记住你",
                "plugin_name": "astrbot_plugin_memory_companion",
                "counted_in_private_companion_budget": False,
                "diagnostics": diagnostics,
                "note": "仅展示记忆插件自身模型调用；已确认 Token 来自 Provider 用量，估算 Token 只用于标记无用量返回或失败请求，不计入陪伴插件每日 Token 限额。",
            }
        )
        return payload

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _estimate_token_count(text: str) -> int:
        raw = str(text or "")
        if not raw:
            return 0
        ascii_chars = sum(1 for ch in raw if ord(ch) < 128)
        non_ascii_chars = max(0, len(raw) - ascii_chars)
        return max(1, int(ascii_chars / 4.0 + non_ascii_chars / 1.6))

    @classmethod
    def _prune_token_usage_by_hour(cls, payload: dict[str, Any]) -> int:
        by_hour = payload.get("by_hour")
        if not isinstance(by_hour, dict):
            return 0
        excess = len(by_hour) - cls._TOKEN_USAGE_MAX_HOUR_BUCKETS
        if excess <= 0:
            return 0
        keep_keys = set(sorted(str(k) for k in by_hour.keys())[-cls._TOKEN_USAGE_MAX_HOUR_BUCKETS :])
        removed = 0
        for key in list(by_hour.keys()):
            if str(key) not in keep_keys:
                by_hour.pop(key, None)
                removed += 1
        return removed

    @classmethod
    def _normalize_token_usage(cls, payload: Any) -> dict[str, Any]:
        """Add separated reported/estimated counters to legacy statistics."""
        if not isinstance(payload, dict):
            return {}

        def visit(value: Any) -> None:
            if not isinstance(value, dict):
                return
            if "calls" in value:
                total = max(0, cls._safe_int(value.get("total_tokens")))
                estimated = max(0, cls._safe_int(value.get("estimated_tokens")))
                reported = cls._safe_int(value.get("reported_tokens"), -1)
                if reported < 0:
                    reported = max(0, total - estimated)
                else:
                    reported = max(0, reported)
                if "estimated_tokens" not in value:
                    estimated = max(0, total - reported)
                value["total_tokens"] = total
                value["reported_tokens"] = reported
                value["estimated_tokens"] = estimated
                value.setdefault("estimated_calls", 0)
            for child in value.values():
                visit(child)

        visit(payload)
        cls._prune_token_usage_by_hour(payload)
        payload.setdefault("token_usage_schema_version", 2)
        return payload

    @staticmethod
    def _usage_raw_value(usage: Any, key: str) -> Any:
        current = usage
        if not current:
            return None
        for part in str(key or "").split("."):
            if not part:
                return None
            if isinstance(current, dict):
                current = current.get(part)
            else:
                current = getattr(current, part, None)
            if current is None:
                return None
        return current

    @classmethod
    def _usage_value(cls, usage: Any, *keys: str) -> int:
        if not usage:
            return 0
        for key in keys:
            try:
                parsed = int(cls._usage_raw_value(usage, key))
            except (TypeError, ValueError):
                parsed = 0
            if parsed > 0:
                return parsed
        return 0

    def _extract_token_usage(self, resp: Any, prompt: str, completion: str) -> dict[str, Any]:
        candidates = [
            getattr(resp, "usage", None),
            getattr(resp, "token_usage", None),
            getattr(resp, "raw_usage", None),
        ]
        raw_completion = getattr(resp, "raw_completion", None)
        if raw_completion is not None:
            candidates.append(getattr(raw_completion, "usage", None))
        raw_response = getattr(resp, "raw_response", None)
        if isinstance(raw_response, dict):
            candidates.extend([raw_response.get("usage"), raw_response.get("token_usage")])
        usage = next((item for item in candidates if item), None)
        prompt_tokens = self._usage_value(usage, "prompt_tokens", "input_tokens", "prompt", "input")
        completion_tokens = self._usage_value(usage, "completion_tokens", "output_tokens", "completion", "output")
        total_tokens = self._usage_value(usage, "total_tokens", "total")
        cache_read_tokens = self._usage_value(
            usage,
            "input_cached",
            "prompt_tokens_details.cached_tokens",
            "input_tokens_details.cached_tokens",
            "input_token_details.cached_tokens",
            "input_token_details.cache_read",
            "cache_read_input_tokens",
            "cache_read_tokens",
            "prompt_cache_hit_tokens",
        )
        cache_write_tokens = self._usage_value(
            usage,
            "cache_creation_input_tokens",
            "cache_creation_tokens",
            "cache_write_input_tokens",
            "cache_write_tokens",
            "prompt_cache_creation_tokens",
        )
        cached_tokens = self._usage_value(
            usage,
            "input_cached",
            "cached_tokens",
            "prompt_cached_tokens",
            "input_cached_tokens",
            "prompt_tokens_details.cached_tokens",
            "input_tokens_details.cached_tokens",
            "input_token_details.cached_tokens",
        )
        if cached_tokens <= 0:
            cached_tokens = cache_read_tokens
        reported_prompt_tokens = max(0, prompt_tokens)
        reported_completion_tokens = max(0, completion_tokens)
        reported_tokens = 0
        estimated_tokens = 0
        if total_tokens <= 0:
            prompt_estimated = reported_prompt_tokens <= 0
            completion_estimated = reported_completion_tokens <= 0
            if prompt_estimated:
                prompt_tokens = self._estimate_token_count(prompt)
            if completion_estimated:
                completion_tokens = self._estimate_token_count(completion)
            total_tokens = prompt_tokens + completion_tokens
            reported_tokens = reported_prompt_tokens + reported_completion_tokens
            estimated_tokens = max(0, total_tokens - reported_tokens)
        else:
            reported_tokens = total_tokens if usage else 0
            estimated_tokens = 0 if usage else total_tokens
        estimated = estimated_tokens > 0
        usage_source = (
            "mixed"
            if reported_tokens > 0 and estimated_tokens > 0
            else "provider"
            if reported_tokens > 0
            else "estimated"
        )
        return {
            "prompt_tokens": max(0, prompt_tokens),
            "completion_tokens": max(0, completion_tokens),
            "total_tokens": max(0, total_tokens),
            "reported_tokens": max(0, reported_tokens),
            "estimated_tokens": max(0, estimated_tokens),
            "cached_tokens": max(0, cached_tokens),
            "cache_read_tokens": max(0, cache_read_tokens),
            "cache_write_tokens": max(0, cache_write_tokens),
            "estimated": bool(estimated),
            "usage_source": usage_source,
        }

    def _record_token_usage(
        self,
        *,
        task: str,
        provider_id: str,
        prompt: str = "",
        completion: str = "",
        resp: Any = None,
        success: bool = True,
        elapsed_ms: int = 0,
        error: str = "",
    ) -> None:
        usage = self._extract_token_usage(resp, prompt, completion)
        now_dt = datetime.now(local_tz())
        now_ts = time.time()
        day = now_dt.strftime("%Y-%m-%d")
        hour = now_dt.strftime("%Y-%m-%dT%H:00")
        store = self._token_usage if isinstance(self._token_usage, dict) else {}
        self._token_usage = store
        totals = store.setdefault("totals", {})
        by_provider = store.setdefault("by_provider", {})
        by_task = store.setdefault("by_task", {})
        by_day = store.setdefault("by_day", {})
        by_day_provider = store.setdefault("by_day_provider", {})
        by_day_task = store.setdefault("by_day_task", {})
        by_hour = store.setdefault("by_hour", {})
        recent = store.setdefault("recent", [])
        if not isinstance(recent, list):
            recent = []
            store["recent"] = recent
        provider_key = clean_text(provider_id, 160) or "(default)"
        task_key = clean_text(task, 60) or "other"

        def bump(bucket: dict[str, Any]) -> None:
            bucket["calls"] = self._safe_int(bucket.get("calls")) + 1
            bucket["success"] = self._safe_int(bucket.get("success")) + (1 if success else 0)
            bucket["errors"] = self._safe_int(bucket.get("errors")) + (0 if success else 1)
            bucket["prompt_tokens"] = self._safe_int(bucket.get("prompt_tokens")) + usage["prompt_tokens"]
            bucket["completion_tokens"] = self._safe_int(bucket.get("completion_tokens")) + usage["completion_tokens"]
            bucket["total_tokens"] = self._safe_int(bucket.get("total_tokens")) + usage["total_tokens"]
            bucket["reported_tokens"] = self._safe_int(bucket.get("reported_tokens")) + usage["reported_tokens"]
            bucket["cached_tokens"] = self._safe_int(bucket.get("cached_tokens")) + usage["cached_tokens"]
            bucket["cache_read_tokens"] = self._safe_int(bucket.get("cache_read_tokens")) + usage["cache_read_tokens"]
            bucket["cache_write_tokens"] = self._safe_int(bucket.get("cache_write_tokens")) + usage["cache_write_tokens"]
            bucket["estimated_tokens"] = self._safe_int(bucket.get("estimated_tokens")) + usage["estimated_tokens"]
            bucket["estimated_calls"] = self._safe_int(bucket.get("estimated_calls")) + (
                1 if usage["estimated"] else 0
            )
            bucket["elapsed_ms"] = self._safe_int(bucket.get("elapsed_ms")) + max(0, int(elapsed_ms or 0))
            bucket["last_ts"] = now_ts

        for target in (
            totals,
            by_provider.setdefault(provider_key, {}),
            by_task.setdefault(task_key, {}),
            by_day.setdefault(day, {}),
            by_day_provider.setdefault(day, {}).setdefault(provider_key, {}),
            by_day_task.setdefault(day, {}).setdefault(task_key, {}),
            by_hour.setdefault(hour, {}),
        ):
            if isinstance(target, dict):
                bump(target)

        recent.append(
            {
                "ts": now_ts,
                "time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "provider": provider_key,
                "task": task_key,
                "success": bool(success),
                "prompt_tokens": usage["prompt_tokens"],
                "completion_tokens": usage["completion_tokens"],
                "total_tokens": usage["total_tokens"],
                "reported_tokens": usage["reported_tokens"],
                "estimated_tokens": usage["estimated_tokens"],
                "usage_source": usage["usage_source"],
                "cached_tokens": usage["cached_tokens"],
                "cache_read_tokens": usage["cache_read_tokens"],
                "cache_write_tokens": usage["cache_write_tokens"],
                "estimated": usage["estimated"],
                "elapsed_ms": max(0, int(elapsed_ms or 0)),
                "prompt_chars": len(str(prompt or "")),
                "completion_chars": len(str(completion or "")),
                "error": clean_text(error, 160),
            }
        )
        del recent[:-240]
        self._prune_token_usage_by_hour(store)
        store["updated_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        self._save_token_usage()

    def _spawn_persistence_task(
        self,
        coro: Any,
        *,
        label: str,
    ) -> asyncio.Task[Any] | None:
        """Spawn an off-loop JSON persistence drain task regardless of startup grace."""
        if getattr(self, "_closing", False) or getattr(self, "_closed", False):
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        try:
            with detach_memory_hook_budget():
                task = loop.create_task(coro, name=f"memory_companion:{label}")
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        tasks = getattr(self, "_background_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            self._background_tasks = tasks
        tasks.add(task)

        def _done(done_task: asyncio.Task[Any]) -> None:
            tasks.discard(done_task)
            if done_task.cancelled():
                return
            try:
                exc = done_task.exception()
            except Exception as error:
                logger.warning(
                    "[MemoryCompanion] 持久化任务状态读取失败: %s error=%s",
                    label,
                    error,
                )
                return
            if exc:
                logger.warning(
                    "[MemoryCompanion] 持久化任务异常: %s error=%s",
                    label,
                    exc,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

        task.add_done_callback(_done)
        return task

    def _spawn_background(
        self,
        coro: Any,
        *,
        label: str,
        defer_during_grace: bool = False,
    ) -> asyncio.Task[Any] | None:
        deferred_pending_coro: Any = None
        if self._closing or self._closed:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        # 启动宽限期屏障：核心迁移窗口内不真正创建后台任务，避免并发 DB 风暴。
        if self._background_grace_seconds > 0:
            elapsed = time.monotonic() - self._service_created_at
            if elapsed < self._background_grace_seconds:
                delay = self._background_grace_seconds - elapsed
                if not defer_during_grace:
                    close = getattr(coro, "close", None)
                    if callable(close):
                        close()
                    logger.debug(
                        "[MemoryCompanion] 启动宽限期内暂缓后台任务 %s (%.0fs/%.0fs)",
                        label,
                        elapsed,
                        self._background_grace_seconds,
                    )
                    return None

                pending_coro = coro
                deferred_pending_coro = pending_coro

                async def _deferred_background() -> None:
                    try:
                        await asyncio.sleep(delay)
                        await pending_coro
                    except asyncio.CancelledError:
                        close = getattr(pending_coro, "close", None)
                        if callable(close):
                            close()
                        raise

                coro = _deferred_background()
        try:
            with detach_memory_hook_budget():
                task = asyncio.create_task(coro, name=f"memory_companion:{label}")
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            close_pending = getattr(deferred_pending_coro, "close", None)
            if callable(close_pending):
                close_pending()
            logger.warning("[MemoryCompanion] 无运行事件循环，后台任务未启动: %s", label)
            return None
        self._background_tasks.add(task)

        def _done(done_task: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(done_task)
            if done_task.cancelled():
                close_pending = getattr(deferred_pending_coro, "close", None)
                if callable(close_pending):
                    close_pending()
                return
            try:
                exc = done_task.exception()
            except Exception as error:
                logger.warning("[MemoryCompanion] 读取后台任务状态失败: %s error=%s", label, error)
                return
            if exc:
                logger.warning(
                    "[MemoryCompanion] 后台任务异常: %s error=%s",
                    label,
                    exc,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

        task.add_done_callback(_done)
        return task

    def _configured_rerank_circuit_breaker(self) -> RerankCircuitBreaker:
        from ..retrieval import RerankCircuitBreaker
        threshold = self.config.int("retrieval_advanced.rerank_failure_cooldown_threshold", 2)
        if threshold < 0:
            threshold = 2
        cooldown_raw = self.config.float("retrieval_advanced.rerank_failure_cooldown_seconds", 30.0)
        if not math.isfinite(cooldown_raw) or cooldown_raw <= 0.0:
            cooldown = 30.0
        else:
            cooldown = max(5.0, min(600.0, cooldown_raw))
        max_cooldown = max(cooldown, 120.0)
        breaker = self.__dict__.get("_rerank_circuit_breaker")
        if not isinstance(breaker, RerankCircuitBreaker):
            breaker = RerankCircuitBreaker(
                failure_threshold=threshold,
                cooldown_seconds=cooldown,
                max_cooldown_seconds=max_cooldown,
            )
            self._rerank_circuit_breaker = breaker
        else:
            breaker.configure(
                failure_threshold=threshold,
                cooldown_seconds=cooldown,
                max_cooldown_seconds=max_cooldown,
            )
        return breaker

    def _configured_embedding_circuit_breaker(self) -> RerankCircuitBreaker:
        from ..retrieval import RerankCircuitBreaker
        threshold = self.config.int("retrieval_advanced.embedding_failure_cooldown_threshold", 2)
        if threshold < 0:
            threshold = 2
        cooldown_raw = self.config.float("retrieval_advanced.embedding_failure_cooldown_seconds", 30.0)
        if not math.isfinite(cooldown_raw) or cooldown_raw <= 0.0:
            cooldown = 30.0
        else:
            cooldown = max(5.0, min(600.0, cooldown_raw))
        max_cooldown = max(cooldown, 120.0)
        breaker = self.__dict__.get("_embedding_circuit_breaker")
        if not isinstance(breaker, RerankCircuitBreaker):
            breaker = RerankCircuitBreaker(
                failure_threshold=threshold,
                cooldown_seconds=cooldown,
                max_cooldown_seconds=max_cooldown,
            )
            self._embedding_circuit_breaker = breaker
        else:
            breaker.configure(
                failure_threshold=threshold,
                cooldown_seconds=cooldown,
                max_cooldown_seconds=max_cooldown,
            )
        return breaker

    def schedule_startup_vector_warmup(self, *, settle_seconds: float | None = None) -> bool:
        """Schedule background vector corpus warmup right after initialization without API calls."""
        from ..vector_search import bounded_cache_bytes
        if getattr(self, "_closing", False) or getattr(self, "_closed", False):
            return False
        if not self.config.bool("retrieval.embedding_enabled", False):
            return False
        perf_plan = self.performance_plan()
        if not perf_plan.startup_vector_warmup_enabled:
            return False
        self.store.vector_snapshot_cache_bytes = bounded_cache_bytes(
            perf_plan.vector_snapshot_cache_mb
        )
        self._sync_store_vector_precision()
        if settle_seconds is None:
            grace = max(0, int(getattr(self, "_background_grace_seconds", 0) or 0))
            if grace > 0:
                created_at = float(getattr(self, "_service_created_at", 0.0) or 0.0)
                elapsed = max(0.0, time.monotonic() - created_at) if created_at > 0 else 0.0
                resolved_settle = max(0.5, grace - elapsed)
            else:
                resolved_settle = 0.5
        else:
            resolved_settle = max(0.0, float(settle_seconds))
        provider_id = clean_text(self.config.get("retrieval.embedding_provider_id", ""), 160)
        include_pending = not self.config.bool("visibility.hide_pending_review", True)
        max_text_chars = max(200, int(self.config.int("retrieval.embedding_max_text_chars", 1200) or 1200))
        batch_size = max(1, int(self.config.int("retrieval.embedding_candidate_limit", 1200) or 1200))
        scheduler = getattr(self.store, "schedule_startup_vector_corpus_warmup", None)
        if not callable(scheduler):
            return False
        return bool(
            scheduler(
                provider_id=provider_id,
                include_pending=include_pending,
                batch_size=batch_size,
                max_text_chars=max_text_chars,
                settle_seconds=resolved_settle,
            )
        )

    def _enqueue_hook_persistence(
        self,
        coro: Any,
        *,
        label: str = "hook-persist",
    ) -> asyncio.Task[Any] | None:
        """Run non-prompt post-injection SQLite writes asynchronously and track for flush."""
        if getattr(self, "_closing", False) or getattr(self, "_closed", False):
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(coro, name=f"memory_companion:{label}")
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        tasks = self.__dict__.get("_hook_persistence_tasks")
        if not isinstance(tasks, set):
            tasks = set()
            self._hook_persistence_tasks = tasks
        tasks.add(task)

        def _done(done_task: asyncio.Task[Any]) -> None:
            tasks.discard(done_task)
            if done_task.cancelled():
                return
            try:
                exc = done_task.exception()
            except Exception as error:
                logger.warning("[MemoryCompanion] 钩子后置持久化状态读取失败: %s error=%s", label, error)
                return
            if exc:
                logger.warning("[MemoryCompanion] 钩子后置持久化异常: %s error=%s", label, exc)

        task.add_done_callback(_done)
        return task

    async def flush_hook_persistence(self) -> None:
        """Wait for all queued post-injection SQLite persistence tasks to finish."""
        while True:
            tasks = self.__dict__.get("_hook_persistence_tasks")
            if not isinstance(tasks, set) or not tasks:
                return
            pending = [t for t in list(tasks) if not t.done()]
            if not pending:
                tasks.clear()
                return
            await asyncio.gather(*pending, return_exceptions=True)

    async def _persist_post_injection_bookkeeping(
        self,
        emotion_events: list[dict[str, Any]],
        injection_log_kwargs: dict[str, Any] | None,
    ) -> None:
        for emotion_event in emotion_events:
            try:
                await self.store.upsert_emotion_event(emotion_event)
            except Exception as exc:
                logger.warning("[MemoryCompanion] 钩子后置情绪事件持久化异常: error=%s", exc)
        if injection_log_kwargs is not None:
            await self.store.add_injection_log(**injection_log_kwargs)

    def _ensure_person_weight_refresh_state(self) -> OrderedDict[tuple[str, str, str], float]:
        pending = self.__dict__.get("_person_weight_refresh_pending")
        if not isinstance(pending, OrderedDict):
            pending = OrderedDict()
            self._person_weight_refresh_pending = pending
        if not isinstance(self.__dict__.get("_person_weight_refresh_last_at"), dict):
            self._person_weight_refresh_last_at = {}
        if "_person_weight_refresh_task" not in self.__dict__:
            self._person_weight_refresh_task = None
        if "_person_weight_refresh_wakeup" not in self.__dict__:
            self._person_weight_refresh_wakeup = None
        if "_person_weight_refresh_flush_requested" not in self.__dict__:
            self._person_weight_refresh_flush_requested = False
        if "_person_weight_refresh_total_refreshed" not in self.__dict__:
            self._person_weight_refresh_total_refreshed = 0
        if "_person_weight_refresh_debounce_seconds" not in self.__dict__:
            self._person_weight_refresh_debounce_seconds = 0.25
        if "_person_weight_refresh_min_interval_seconds" not in self.__dict__:
            self._person_weight_refresh_min_interval_seconds = 5.0
        return pending

    def _collect_summary_person_weight_keys(
        self,
        ctx: SessionContext,
        record: MemoryRecord | None,
        rows: list[dict[str, Any]] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> list[tuple[str, str, str]]:
        owner_bot_id = clean_text(
            (getattr(record, "owner_bot_id", "") if record is not None else "")
            or self._bot_subject_id(ctx),
            120,
        )
        platform = clean_text(
            (getattr(record, "platform", "") if record is not None else "")
            or getattr(ctx, "platform", ""),
            40,
        )
        bot_cf = owner_bot_id.casefold()
        keys: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str, str]] = set()

        def _add(raw_uid: Any) -> None:
            uid = clean_text(raw_uid, 120)
            if not uid or uid.casefold() == "self" or (bot_cf and uid.casefold() == bot_cf):
                return
            key = (owner_bot_id, platform, uid)
            if key not in seen:
                seen.add(key)
                keys.append(key)

        if record is not None and getattr(record, "subject", None) is not None:
            if clean_text(getattr(record.subject, "kind", ""), 24).lower() == "user":
                _add(getattr(record.subject, "id", ""))
            meta = record.metadata if isinstance(record.metadata, dict) else {}
            raw_participants = meta.get("participant_user_ids")
            if isinstance(raw_participants, (list, tuple, set)):
                for participant_id in raw_participants:
                    _add(participant_id)
            raw_facts = meta.get("key_facts_with_refs")
            if isinstance(raw_facts, list):
                for item in raw_facts:
                    if not isinstance(item, dict):
                        continue
                    subject_ids = item.get("subject_ids")
                    if isinstance(subject_ids, (list, tuple, set)):
                        for sid in subject_ids:
                            _add(sid)

        for row in rows or ():
            if not isinstance(row, dict):
                continue
            if clean_text(row.get("event_type"), 40).lower() == "bot_response":
                continue
            _add(row.get("subject_id"))

        if isinstance(payload, dict):
            raw_payload_participants = payload.get("participant_user_ids")
            if isinstance(raw_payload_participants, (list, tuple, set)):
                for participant_id in raw_payload_participants:
                    _add(participant_id)
        return keys

    def _schedule_person_weight_refresh(
        self,
        keys: Iterable[tuple[str, str, str]],
    ) -> bool:
        """按批次去重防抖异步刷新人物分量，不阻塞主链路也不造成写放大。"""
        if getattr(self, "_closing", False) or getattr(self, "_closed", False):
            return False
        if not self.config.bool("persona_memory.weight_enabled", True):
            return False
        pending = self._ensure_person_weight_refresh_state()
        now = time.monotonic()
        added = False
        added_new = False
        for item in keys or ():
            if not isinstance(item, (tuple, list)) or len(item) != 3:
                continue
            bot_id = clean_text(item[0], 120)
            platform = clean_text(item[1], 40)
            user_id = clean_text(item[2], 120)
            if not user_id or user_id.casefold() == "self":
                continue
            key = (bot_id, platform, user_id)
            if key not in pending:
                pending[key] = now
                added_new = True
            added = True
            while len(pending) > 1024:
                pending.popitem(last=False)
        if not added or not pending:
            return False
        if added_new:
            wakeup = self._person_weight_refresh_wakeup
            if isinstance(wakeup, asyncio.Event):
                wakeup.set()
        task = self._person_weight_refresh_task
        if task is not None and not task.done():
            return True
        try:
            loop = asyncio.get_running_loop()
            with detach_memory_hook_budget():
                self._person_weight_refresh_wakeup = asyncio.Event()
                self._person_weight_refresh_task = loop.create_task(
                    self._run_person_weight_refresh_worker(),
                    name="memory_companion:person-weight-refresh",
                )
        except RuntimeError:
            return False
        return True

    async def _run_person_weight_refresh_worker(self) -> None:
        current_task = asyncio.current_task()
        pending = self._ensure_person_weight_refresh_state()
        try:
            while (
                not getattr(self, "_closing", False)
                and not getattr(self, "_closed", False)
                and not getattr(self.store, "_closed", False)
            ):
                if not pending:
                    break
                flush_now = bool(getattr(self, "_person_weight_refresh_flush_requested", False))
                debounce = 0.0 if flush_now else max(
                    0.0,
                    float(getattr(self, "_person_weight_refresh_debounce_seconds", 0.25) or 0.0),
                )
                min_interval = 0.0 if flush_now else max(
                    0.0,
                    float(getattr(self, "_person_weight_refresh_min_interval_seconds", 5.0) or 0.0),
                )
                now = time.monotonic()
                due_keys: list[tuple[str, str, str]] = []
                next_wait: float | None = None
                last_at_map = self._person_weight_refresh_last_at
                for key, queued_at in list(pending.items()):
                    debounce_remaining = debounce - (now - queued_at)
                    last_run = last_at_map.get(key)
                    throttle_remaining = (
                        min_interval - (now - last_run)
                        if last_run is not None and min_interval > 0.0
                        else 0.0
                    )
                    wait = max(debounce_remaining, throttle_remaining)
                    if wait <= 0.0:
                        due_keys.append(key)
                        if len(due_keys) >= 64:
                            break
                    elif next_wait is None or wait < next_wait:
                        next_wait = wait
                if not due_keys:
                    wakeup = self._person_weight_refresh_wakeup
                    sleep_for = max(0.01, next_wait if next_wait is not None else 0.05)
                    if isinstance(wakeup, asyncio.Event):
                        wakeup.clear()
                        try:
                            await asyncio.wait_for(wakeup.wait(), timeout=sleep_for)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await asyncio.sleep(sleep_for)
                    continue
                for key in due_keys:
                    pending.pop(key, None)
                try:
                    refreshed = await self.store.refresh_person_weights_for_keys(
                        due_keys,
                        max_age_seconds=0,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if (
                        getattr(self, "_closing", False)
                        or getattr(self, "_closed", False)
                        or getattr(self.store, "_closed", False)
                    ):
                        break
                    logger.warning(
                        "[MemoryCompanion] 人物分量增量刷新失败，已跳过本批: count=%s error=%s",
                        len(due_keys),
                        self._describe_exception(exc),
                    )
                    continue
                finished_at = time.monotonic()
                for key in due_keys:
                    last_at_map[key] = finished_at
                if len(last_at_map) > 2048:
                    oldest_keys = sorted(last_at_map.items(), key=lambda item: item[1])[:512]
                    for old_key, _ in oldest_keys:
                        last_at_map.pop(old_key, None)
                if refreshed:
                    self._person_weight_refresh_total_refreshed += int(refreshed)
                    self._invalidate_person_card_cache()
        finally:
            if self._person_weight_refresh_task is current_task:
                self._person_weight_refresh_task = None
                self._person_weight_refresh_flush_requested = False

    async def flush_person_weight_refreshes(self) -> int:
        """立即排空待刷新的增量人物分量队列（测试与显式收口使用）。"""
        pending = self._ensure_person_weight_refresh_state()
        before = int(self._person_weight_refresh_total_refreshed or 0)
        task = self._person_weight_refresh_task
        if task is not None and not task.done():
            self._person_weight_refresh_flush_requested = True
            wakeup = self._person_weight_refresh_wakeup
            if isinstance(wakeup, asyncio.Event):
                wakeup.set()
            await asyncio.gather(task, return_exceptions=True)
        if pending and not getattr(self, "_closed", False) and not getattr(self.store, "_closed", False):
            due_keys = list(pending.keys())
            pending.clear()
            refreshed = await self.store.refresh_person_weights_for_keys(
                due_keys,
                max_age_seconds=0,
            )
            finished_at = time.monotonic()
            for key in due_keys:
                self._person_weight_refresh_last_at[key] = finished_at
            if refreshed:
                self._person_weight_refresh_total_refreshed += int(refreshed)
                self._invalidate_person_card_cache()
        return int(self._person_weight_refresh_total_refreshed or 0) - before

    def _cancel_person_weight_refresh_task(self) -> asyncio.Task[Any] | None:
        task = self.__dict__.get("_person_weight_refresh_task")
        self._person_weight_refresh_task = None
        self._person_weight_refresh_flush_requested = False
        pending = self.__dict__.get("_person_weight_refresh_pending")
        if isinstance(pending, OrderedDict):
            pending.clear()
        if isinstance(task, asyncio.Task) and not task.done():
            task.cancel()
            return task
        return None
