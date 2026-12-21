"""Aggregate recovery waits without dispatching work or exposing source data."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from .models import clean_text, json_loads, utc_now


WAIT_LABELS = {
    'runnable': '可以尝试整理',
    'hourly_budget': '等待每小时额度',
    'daily_budget': '已达每日总结安全上限',
    'circuit_open': '模型接口熔断冷却中',
    'running': '正在整理',
    'retry': '等待错误重试',
    'identity': '来源身份缺失或冲突',
    'paused': '已暂停或仅允许指定批次试跑',
    'disabled': '自动总结已关闭',
    'capture_disabled': '此范围未开启记忆记录',
    'global_slot': '等待其他会话整理完成',
    'session_busy': '等待本会话当前任务完成',
    'call_limit': '本批调用次数已用完，等待隔离处理',
}

BLOCK_REASON_LABELS = {
    'platform_missing': '缺少平台标识',
    'platform_conflict': '平台标识冲突',
    'platform_synthetic': '合成或定时任务平台',
    'bot_missing': '缺少机器人标识',
    'bot_conflict': '机器人标识冲突',
    'bot_unstable': '使用占位机器人标识（如 self）',
    'persona_missing': '缺少人格标识',
    'persona_conflict': '人格标识冲突',
    'user_missing': '缺少私聊对象标识',
    'user_conflict': '私聊对象标识冲突',
    'group_missing': '缺少群号标识',
    'group_conflict': '群号标识冲突',
    'event_bot_mismatch': '事件与批次机器人标识不一致',
    'event_bot_unstable': '事件包含占位机器人标识',
    'event_platform_mismatch': '事件平台标识不一致',
    'event_persona_mismatch': '事件人格标识不一致',
    'event_user_mismatch': '事件用户标识不一致',
    'private_group_identity_conflict': '私聊窗口混入群聊标识',
    'private_target_mismatch': '私聊对象标识不一致',
    'private_subject_mismatch': '私聊发送者标识不一致',
    'group_target_mismatch': '群聊目标标识不一致',
    'cron_target_identity_missing': '缺少定时任务目标身份',
    'source_identity_invalid': '来源范围无效',
}

_NON_ACTIVE_WAIT_REASONS = frozenset({'running', 'identity', 'capture_disabled'})
_UNSTABLE_BOT_IDS = frozenset({'self', 'bot', 'bot_self', 'unknown'})


def _window_token(session_id: str, scope: str) -> str:
    """Return a deterministic opaque token for an unbatched window without PII."""
    raw = f"{clean_text(scope, 40).lower()}:{clean_text(session_id, 200)}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def _age_seconds(timestamp_str: str, now: datetime) -> int:
    if not timestamp_str:
        return 0
    try:
        parsed = datetime.fromisoformat(timestamp_str)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0, int((now - parsed).total_seconds()))


class SummaryStatusMethods:
    def _candidate_orphan_reconciliation(
        self,
        session: str,
        scope: str,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Infer a safe in-window reconciliation target if the window itself carries one unique real identity."""
        if scope not in {'private', 'group'} or not rows:
            return None
        parsed_meta = [
            json_loads(row.get('metadata'), {}) if isinstance(row.get('metadata'), str)
            else (dict(row.get('metadata')) if isinstance(row.get('metadata'), dict) else {})
            for row in rows
        ]
        platforms = {
            clean_text(meta.get('platform'), 80)
            for meta in parsed_meta
            if clean_text(meta.get('platform'), 80)
        }
        platforms.discard('cron')
        if platforms == {'onebot_qq', 'aiocqhttp'}:
            platforms = {'aiocqhttp'}
        if len(platforms) != 1:
            return None
        target_platform = next(iter(platforms))

        real_bots: set[str] = set()
        for row, meta in zip(rows, parsed_meta):
            for raw_bot in (row.get('bot_id'), meta.get('bot_id'), meta.get('owner_bot_id')):
                val = clean_text(raw_bot, 120)
                if val and val.casefold() not in _UNSTABLE_BOT_IDS and val.casefold() != 'astrbot':
                    real_bots.add(val)
        if len(real_bots) != 1:
            return None
        target_bot_id = next(iter(real_bots))

        personas = {
            clean_text(meta.get('persona_id'), 96)
            for meta in parsed_meta
            if clean_text(meta.get('persona_id'), 96)
        }
        if len(personas) != 1:
            return None
        target_persona_id = next(iter(personas))

        group_ids = {
            clean_text(meta.get(key), 120)
            for meta in parsed_meta
            for key in ('group_id', 'source_group_id')
            if clean_text(meta.get(key), 120)
        }
        target_group_id = next(iter(group_ids)) if len(group_ids) == 1 else ''
        if scope == 'group' and not target_group_id:
            return None

        user_ids = {
            clean_text(meta.get(key), 120)
            for meta in parsed_meta
            for key in ('user_id', 'participant_user_id')
            if clean_text(meta.get(key), 120)
        }
        target_user_id = next(iter(user_ids)) if len(user_ids) == 1 else ''
        if scope == 'private' and not target_user_id:
            return None

        simulated_rows: list[dict[str, Any]] = []
        updates: list[tuple[str, str, dict[str, Any]]] = []
        for row, meta in zip(rows, parsed_meta):
            next_meta = dict(meta)
            next_meta['platform'] = target_platform
            next_meta['bot_id'] = target_bot_id
            next_meta['owner_bot_id'] = target_bot_id
            next_meta['persona_id'] = target_persona_id
            if scope == 'group' and target_group_id:
                next_meta.setdefault('group_id', target_group_id)
                next_meta['source_group_id'] = target_group_id
            elif scope == 'private' and target_user_id:
                next_meta.setdefault('user_id', target_user_id)
            next_row = dict(row)
            next_row['bot_id'] = target_bot_id
            if scope == 'group' and target_group_id:
                next_row['object_id'] = target_group_id
            next_row['metadata'] = next_meta
            simulated_rows.append(next_row)
            updates.append((
                clean_text(row.get('id'), 160),
                clean_text(row.get('bot_id'), 120),
                row.get('metadata'),
                target_bot_id,
                next_meta,
            ))

        context, _reason = self._summary_context_from_sources(session, scope, {}, simulated_rows)
        if context is None:
            return None
        return {
            'platform': target_platform,
            'bot_id': target_bot_id,
            'persona_id': target_persona_id,
            'updates': updates,
            'object_id': target_group_id if scope == 'group' else '',
        }

    async def summary_recovery_status(self) -> dict[str, Any]:
        """Only database reads and existing in-memory state are consulted.

        Runnable means source/admission/budget/queue ready. Provider resolution
        remains the dispatcher's job; a status read never contacts a model.
        """
        snapshot = await self.store.summary_status_snapshot(
            max_events=self.config.int('memory_summary.max_events_per_summary', 40),
        )
        now = datetime.now(timezone.utc)
        timestamp = utc_now()
        enabled = self.config.bool('memory_summary.enabled', True)
        configured_hourly = self.config.int('memory_summary.max_calls_per_session_hour', 24)
        hourly = 0 if configured_hourly == 0 else max(1, configured_hourly)
        max_calls = max(1, self.config.int('memory_summary.max_retries', 3))
        circuit_snapshot = self._summary_circuit_breaker_snapshot()
        daily_budget = self._summary_daily_budget_status()
        high_error_advisory = self._summary_high_error_rate_advisory(
            circuit_snapshot=circuit_snapshot,
        )
        gate = self._summary_admission
        waits = {key: 0 for key in WAIT_LABELS}
        oldest = ''
        oldest_blocked = ''
        busy_sessions = {
            session for session, task in self._summary_workers.items() if task is not None and not task.done()
        } | {session for session, lock in self._summary_locks.items() if lock.locked()}

        def admission_reason(context):
            if not enabled:
                return 'disabled'
            if not gate.normal:
                return 'paused'
            if not self._scope_feature_enabled(context, 'capture'):
                return 'capture_disabled'
            if daily_budget['exceeded']:
                return 'daily_budget'
            if circuit_snapshot['open']:
                return 'circuit_open'
            if hourly > 0 and snapshot['budgets'].get(context.session_id, 0) >= hourly:
                return 'hourly_budget'
            if context.session_id in busy_sessions:
                return 'session_busy'
            if self._summary_call_semaphore.locked():
                return 'global_slot'
            return 'runnable'

        for batch in snapshot['batches']:
            context, _ = self._summary_context_from_sources(
                batch['session_id'], batch['scope'], json_loads(batch['metadata'], {}),
                snapshot['sources'][batch['id']],
            )
            lease_active = bool(batch['lease_token'] and batch['lease_expires_at'] and batch['lease_expires_at'] > timestamp)
            if context is None:
                reason = 'identity'
            elif lease_active or (gate.current_batch == batch['id'] and gate.owner is not None):
                reason = 'running'
            elif not enabled or not gate.normal:
                reason = 'disabled' if not enabled else 'paused'
            elif batch['automatic_calls'] >= max_calls:
                reason = 'call_limit'
            elif daily_budget['exceeded']:
                reason = 'daily_budget'
            elif circuit_snapshot['open']:
                reason = 'circuit_open'
            elif hourly > 0 and snapshot['budgets'].get(context.session_id, 0) >= hourly:
                reason = 'hourly_budget'
            elif not batch['due'] and not (
                hourly == 0 and batch['retry_reason'] == self.store.BUDGET_RETRY_REASON
            ):
                if batch['retry_reason'] == self.store.BUDGET_RETRY_REASON:
                    reason = 'hourly_budget'
                elif batch['retry_reason'] == self.store.CIRCUIT_OPEN_RETRY_REASON:
                    reason = 'circuit_open'
                else:
                    reason = 'retry'
            else:
                reason = admission_reason(context)
            waits[reason] += 1
            if reason not in _NON_ACTIVE_WAIT_REASONS:
                if not oldest or batch['created_at'] < oldest:
                    oldest = batch['created_at']
            elif reason in {'identity', 'capture_disabled'}:
                if not oldest_blocked or batch['created_at'] < oldest_blocked:
                    oldest_blocked = batch['created_at']

        originals = {'events': 0, 'eligible_events': 0, 'eligible_windows': 0,
                     'identity_blocked_events': 0, 'capture_blocked_events': 0,
                     'below_threshold_events': 0, 'waits': {key: 0 for key in WAIT_LABELS}}
        blocked_windows: list[dict[str, Any]] = []
        for (session, scope), window in snapshot['originals'].items():
            originals['events'] += window['total']
            if not self._summary_window_ready(
                window,
                force=False,
                allow_aged_backlog=self.config.bool('memory_summary.auto_drain_enabled', True),
            ):
                originals['below_threshold_events'] += window['total']
                continue
            context, context_reason = self._summary_context_from_sources(session, scope, {}, window['rows'])
            first = window['rows'][0]['created_at']
            if context is None:
                reason = 'identity'
                originals['identity_blocked_events'] += len(window['rows'])
                if not oldest_blocked or first < oldest_blocked:
                    oldest_blocked = first
                detail_code = clean_text(context_reason, 64) or 'source_identity_invalid'
                reconcilable = self._candidate_orphan_reconciliation(session, scope, window['rows']) is not None
                blocked_windows.append({
                    'window_token': _window_token(session, scope),
                    'scope': clean_text(scope, 40) or 'unknown',
                    'event_count': int(window['total']),
                    'age_seconds': _age_seconds(first, now),
                    'reason': 'identity',
                    'detail_code': detail_code,
                    'detail_label': BLOCK_REASON_LABELS.get(detail_code, WAIT_LABELS['identity']),
                    'reconcilable': reconcilable,
                })
            elif not self._scope_feature_enabled(context, 'capture'):
                reason = 'capture_disabled'
                originals['capture_blocked_events'] += len(window['rows'])
                if not oldest_blocked or first < oldest_blocked:
                    oldest_blocked = first
            else:
                # Validate only the next bounded window, never its unread tail.
                originals['eligible_events'] += len(window['rows'])
                originals['eligible_windows'] += 1
                reason = admission_reason(context)
                if not oldest or first < oldest:
                    oldest = first
            originals['waits'][reason] += 1

        blocked_windows.sort(key=lambda item: (-item['age_seconds'], item['window_token']))
        oldest_seconds = _age_seconds(oldest, now)
        oldest_blocked_seconds = _age_seconds(oldest_blocked, now)
        counts = snapshot['counts']
        memories = snapshot['memories']
        effective_state = (
            'circuit_open'
            if circuit_snapshot['open']
            else 'daily_budget_reached'
            if daily_budget['exceeded']
            else self._summary_recovery_status['state']
        )
        status_diagnostics: dict[str, Any] = {
            'summary_circuit_breaker': circuit_snapshot,
            'summary_daily_budget': daily_budget,
        }
        if high_error_advisory is not None:
            status_diagnostics['high_error_rate_advisory'] = high_error_advisory
        return {
            'observed_at': timestamp,
            'state': effective_state,
            'admission': gate.state['mode'],
            'summary_enabled': enabled,
            'recovery_enabled': self.config.bool('memory_summary.recovery_enabled', True),
            'dispatcher_state': effective_state,
            'circuit_breaker': circuit_snapshot,
            'daily_budget': daily_budget,
            'diagnostics': status_diagnostics,
            'pending_batches': len(snapshot['batches']),
            'waits': waits,
            'wait_labels': WAIT_LABELS,
            'oldest_wait_seconds': oldest_seconds,
            'oldest_blocked_seconds': oldest_blocked_seconds,
            'blocked_windows': blocked_windows[:50],
            'unbatched': originals,
            'progress': {
                'raw_events': snapshot['raw_events'],
                'completed_batches': counts.get('completed', 0),
                'no_memory_batches': counts.get('no_memory', 0),
                'quarantined_batches': counts.get('quarantined', 0),
                'adopted_memories': memories.get('adopted', 0),
                'review_candidates': memories.get('pending', 0),
            },
            'limits': {
                'calls_per_session_hour': hourly,
                'global_concurrency': max(1, self.config.int('memory_summary.max_concurrent_calls', 1)),
                'daily_max_calls': daily_budget['daily_max_calls'],
                'daily_max_tokens': daily_budget['daily_max_tokens'],
            },
        }

    async def preview_summary_orphan_windows(self) -> dict[str, Any]:
        """Read-only preview of unbatched windows blocked by missing or conflicting source identity."""
        snapshot = await self.store.summary_status_snapshot(
            max_events=self.config.int('memory_summary.max_events_per_summary', 40),
            include_all_unbatched_rows=True,
        )
        now = datetime.now(timezone.utc)
        allow_aged = self.config.bool('memory_summary.auto_drain_enabled', True)
        windows: list[dict[str, Any]] = []
        total_events = 0
        reconcilable_count = 0
        for (session, scope), window in snapshot['originals'].items():
            rows = window.get('rows') or []
            if not rows:
                continue
            context, context_reason = self._summary_context_from_sources(session, scope, {}, rows)
            if context is not None:
                continue
            ready = self._summary_window_ready(window, force=False, allow_aged_backlog=allow_aged)
            detail_code = clean_text(context_reason, 64) or 'source_identity_invalid'
            reconcilable = self._candidate_orphan_reconciliation(session, scope, rows) is not None
            if reconcilable:
                reconcilable_count += 1
            count = int(window.get('total') or len(rows))
            total_events += count
            windows.append({
                'window_token': _window_token(session, scope),
                'scope': clean_text(scope, 40) or 'unknown',
                'event_count': count,
                'age_seconds': _age_seconds(rows[0].get('created_at', ''), now),
                'ready': bool(ready),
                'detail_code': detail_code,
                'detail_label': BLOCK_REASON_LABELS.get(detail_code, WAIT_LABELS['identity']),
                'reconcilable': reconcilable,
                'archivable': bool(ready),
            })
        windows.sort(key=lambda item: (-int(item['ready']), -item['age_seconds'], item['window_token']))
        return {
            'observed_at': utc_now(),
            'total_windows': len(windows),
            'ready_windows': sum(1 for item in windows if item['ready']),
            'total_events': total_events,
            'reconcilable_windows': sum(
                1 for item in windows if item['ready'] and item['reconcilable']
            ),
            'archivable_windows': sum(1 for item in windows if item['archivable']),
            'windows': windows[:100],
        }

    async def resolve_summary_orphan_windows(
        self,
        *,
        action: str,
        window_tokens: list[str] | None = None,
        all_windows: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Safely archive or reconcile identity-blocked unbatched windows without deleting chat logs."""
        normalized_action = clean_text(action, 24).lower()
        if normalized_action not in {'archive', 'reconcile'}:
            raise ValueError('action 必须为 archive（归档跳过）或 reconcile（修复可合并身份）')
        selected_tokens = {
            clean_text(token, 32)
            for token in (window_tokens or [])
            if clean_text(token, 32)
        }
        if not all_windows and not selected_tokens:
            raise ValueError('请指定 window_tokens 或传入 all=true')

        snapshot = await self.store.summary_status_snapshot(
            max_events=max(40, self.config.int('memory_summary.max_events_per_summary', 40)),
            include_all_unbatched_rows=True,
        )
        matched_windows: list[dict[str, Any]] = []
        archive_targets: list[dict[str, Any]] = []
        reconcile_plans: list[dict[str, Any]] = []
        skipped_not_reconcilable = 0
        skipped_not_ready = 0
        allow_aged = self.config.bool('memory_summary.auto_drain_enabled', True)

        for (session, scope), window in snapshot['originals'].items():
            rows = window.get('rows') or []
            if not rows:
                continue
            context, context_reason = self._summary_context_from_sources(session, scope, {}, rows)
            if context is not None:
                continue
            token = _window_token(session, scope)
            if not all_windows and token not in selected_tokens:
                continue
            ready = self._summary_window_ready(
                window,
                force=False,
                allow_aged_backlog=allow_aged,
            )
            if not ready:
                skipped_not_ready += 1
                continue
            detail_code = clean_text(context_reason, 64) or 'source_identity_invalid'
            if normalized_action == 'reconcile':
                plan = self._candidate_orphan_reconciliation(session, scope, rows)
                if plan is None:
                    skipped_not_reconcilable += 1
                    continue
                reconcile_plans.append({
                    'window_token': token,
                    'session_id': session,
                    'scope': scope,
                    'updates': plan['updates'],
                    'object_id': plan['object_id'],
                })
                matched_windows.append({
                    'window_token': token,
                    'scope': scope,
                    'event_count': int(window.get('total') or len(rows)),
                    'detail_code': detail_code,
                    'planned_action': 'reconcile',
                })
            else:
                archive_targets.append({
                    'window_token': token,
                    'session_id': session,
                    'scope': scope,
                    'rows': rows,
                })
                matched_windows.append({
                    'window_token': token,
                    'scope': scope,
                    'event_count': int(window.get('total') or len(rows)),
                    'detail_code': detail_code,
                    'planned_action': 'archive',
                })

        if dry_run:
            return {
                'ok': True,
                'dry_run': True,
                'action': normalized_action,
                'matched_windows': len(matched_windows),
                'matched_events': sum(item['event_count'] for item in matched_windows),
                'skipped_not_reconcilable': skipped_not_reconcilable,
                'skipped_not_ready': skipped_not_ready,
                'windows': matched_windows,
            }

        affected_events = 0
        resolved_windows = 0
        if normalized_action == 'archive' and archive_targets:
            marker = f'skipped:orphan_identity:{utc_now()}'
            affected_by_window = await self.store.archive_unbatched_orphan_windows(
                archive_targets,
                marker=marker,
            )
            affected_events = sum(affected_by_window.values())
            resolved_windows = len(affected_by_window)
        elif normalized_action == 'reconcile' and reconcile_plans:
            affected_by_window = await self.store.reconcile_unbatched_orphan_rows(reconcile_plans)
            affected_events = sum(affected_by_window.values())
            resolved_windows = len(affected_by_window)

        return {
            'ok': True,
            'dry_run': False,
            'action': normalized_action,
            'resolved_windows': resolved_windows,
            'affected_events': affected_events,
            'skipped_not_reconcilable': skipped_not_reconcilable,
            'skipped_not_ready': skipped_not_ready,
            'windows': matched_windows,
        }
