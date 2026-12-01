from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from .package_bootstrap import bootstrap_package

ROOT = bootstrap_package()
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore


class Provider:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        result = self.responses.pop(0)
        if isinstance(result, BaseException):
            raise result
        return SimpleNamespace(completion_text=json.dumps(result, ensure_ascii=False) if isinstance(result, dict) else result)


class SummaryBatchRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {'startup': {'background_grace_seconds': 60}, 'memory_summary': {
            'min_events': 1, 'trigger_event_count': 1, 'max_events_per_summary': 1,
            'max_retries': 3, 'retry_backoff_seconds': 0, 'max_calls_per_session_hour': 6,
            # 单次请求的 SDK 重试次数：2.6.0 起可配置（R14），这里钉住 1 保持旧回归语义。
            'request_max_retries': 1,
        }}
        self.service = MemoryCompanionService(context=None, config=self.config, plugin_root=ROOT, data_dir=Path(self.temp.name))
        self.addCleanup(self.service.close)
        self.service._schedule_memory_embedding = lambda *args: None
        self.ctx = SessionContext(session_id='qq:FriendMessage:u1', scope='private', platform='qq', user_id='u1', bot_id='b1')

    async def event(self, content='小王和我聊了今天喝的无糖拿铁，觉得味道不错。', *, ctx=None):
        ctx = ctx or self.ctx
        return await self.service.store.add_timeline_event(
            event_type='user_message', session_id=ctx.session_id, scope=ctx.scope,
            subject_id=ctx.user_id, object_id=ctx.bot_id, content=content, metadata={'sender_name': '小王'},
            occurred_at='2026-09-15T01:00:00+00:00',
        )

    def payload(self, event_id):
        return {'outcome': 'memory', 'summary': '我和小王聊了无糖拿铁，觉得味道不错。',
                'summary_refs': [event_id], 'key_facts': [], 'importance': .5}

    def use(self, *providers):
        async def attempts(*args, **kwargs):
            return [{'provider': p, 'provider_id': str(i), 'source': 'primary'} for i, p in enumerate(providers)]
        self.service._summary_provider_attempts = attempts

    def batches(self):
        return [dict(r) for r in self.service.store._conn.execute('SELECT * FROM summary_batches ORDER BY created_at,id')]

    async def persisted_batch(self, *, scope, session_id, batch_metadata, events):
        event_ids = []
        for index, event in enumerate(events):
            event_ids.append(await self.service.store.add_timeline_event(
                event_type='user_message',
                session_id=session_id,
                scope=scope,
                subject_id=event.get('subject_id', ''),
                object_id=event['object_id'],
                content=f'恢复校验测试事件 {index}',
                metadata=event.get('metadata', {}),
            ))
        timeline = await self.service.store.get_timeline_by_ids(event_ids)
        batch_id = await self.service.store.create_summary_batch(
            session_id,
            scope,
            [timeline[event_id] for event_id in event_ids],
            metadata=batch_metadata,
        )
        return await self.service.store.get_summary_batch(batch_id)

    async def test_new_summary_batch_persists_current_persona_id(self):
        ctx = SessionContext(
            session_id=self.ctx.session_id, scope='private', platform='qq',
            user_id='u1', bot_id='b1', persona_id='persona-1',
        )
        event_id = await self.event(ctx=ctx)
        provider = Provider([self.payload(event_id)])
        self.use(provider)

        self.assertTrue(await self.service.maybe_summarize_session(ctx))

        batch = self.batches()[0]
        self.assertEqual('persona-1', json.loads(batch['metadata'])['persona_id'])

    async def test_recovery_quarantines_missing_persona_and_keeps_event_owned(self):
        self.config['memory_summary'].update({
            'recovery_startup_delay_seconds': 0,
            'recovery_sessions_per_round': 1,
        })
        self.service._background_grace_seconds = 0
        incomplete_identity = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'participant_user_id': 'u1',
        }
        batch = await self.persisted_batch(
            scope='private',
            session_id=self.ctx.session_id,
            batch_metadata=incomplete_identity,
            events=[{
                'subject_id': 'u1',
                'object_id': 'u1',
                'metadata': incomplete_identity,
            }],
        )

        self.service._ensure_summary_recovery_dispatcher()

        async def wait_for_quarantine():
            deadline = asyncio.get_running_loop().time() + 2
            while asyncio.get_running_loop().time() < deadline:
                current = await self.service.store.get_summary_batch(batch['id'])
                if current['state'] == 'quarantined':
                    return current
                await asyncio.sleep(0.01)
            self.fail('recovery dispatcher did not quarantine the identity-incomplete batch')

        quarantined = await wait_for_quarantine()
        self.assertTrue(quarantined['last_error'].startswith('recovery_identity_quarantined:persona_missing'))
        event_ids = [row[0] for row in self.service.store._conn.execute(
            'SELECT event_id FROM summary_batch_events WHERE batch_id=?', (batch['id'],)
        )]
        self.assertEqual(1, len(event_ids))
        event = (await self.service.store.get_timeline_by_ids(event_ids))[event_ids[0]]
        self.assertFalse(event['summarized_at'])

    async def test_cron_identity_missing_is_deferred_instead_of_quarantined(self):
        self.config['memory_summary'].update({
            'recovery_startup_delay_seconds': 0,
            'recovery_sessions_per_round': 1,
            'recovery_identity_retry_seconds': 3600,
        })
        self.service._background_grace_seconds = 0
        cron_identity = {
            'platform': 'cron',
            'bot_id': 'astrbot',
            'owner_bot_id': 'astrbot',
            'participant_user_id': 'u1',
        }
        batch = await self.persisted_batch(
            scope='private',
            session_id=self.ctx.session_id,
            batch_metadata=cron_identity,
            events=[{
                'subject_id': 'u1',
                'object_id': 'u1',
                'metadata': cron_identity,
            }],
        )

        self.service._ensure_summary_recovery_dispatcher()

        async def wait_for_deferral():
            deadline = asyncio.get_running_loop().time() + 2
            while asyncio.get_running_loop().time() < deadline:
                current = await self.service.store.get_summary_batch(batch['id'])
                if (current['last_error'] or '').startswith('recovery_identity_skipped:'):
                    return current
                await asyncio.sleep(0.01)
            self.fail('cron identity-incomplete batch was not deferred for verification')

        deferred = await wait_for_deferral()
        self.assertNotEqual('quarantined', deferred['state'])
        self.assertTrue(deferred['last_error'].endswith('platform_missing'))
        event_ids = [row[0] for row in self.service.store._conn.execute(
            'SELECT event_id FROM summary_batch_events WHERE batch_id=?', (batch['id'],)
        )]
        self.assertEqual(1, len(event_ids))

    async def test_cron_transport_does_not_mask_real_identity_conflict(self):
        self.config['memory_summary'].update({
            'recovery_startup_delay_seconds': 0,
            'recovery_sessions_per_round': 1,
        })
        self.service._background_grace_seconds = 0
        cron_identity = {
            'platform': 'cron',
            'bot_id': 'astrbot',
            'owner_bot_id': 'astrbot',
            'persona_id': 'persona-a',
            'participant_user_id': 'u1',
        }
        batch = await self.persisted_batch(
            scope='private',
            session_id=self.ctx.session_id,
            batch_metadata=cron_identity,
            events=[{
                'subject_id': 'u1',
                'object_id': 'b1',
                'metadata': {
                    'platform': 'qq',
                    'bot_id': 'b1',
                    'persona_id': 'persona-b',
                    'user_id': 'u1',
                },
            }],
        )

        self.service._ensure_summary_recovery_dispatcher()

        async def wait_for_quarantine():
            deadline = asyncio.get_running_loop().time() + 2
            while asyncio.get_running_loop().time() < deadline:
                current = await self.service.store.get_summary_batch(batch['id'])
                if current['state'] == 'quarantined':
                    return current
                await asyncio.sleep(0.01)
            self.fail('real identity conflict was not quarantined')

        quarantined = await wait_for_quarantine()
        self.assertTrue(quarantined['last_error'].startswith('recovery_identity_quarantined:'))
        self.assertIn('conflict', quarantined['last_error'])

    def test_cron_recovery_requires_platform_and_bot_from_same_source(self):
        session_id = "qq:FriendMessage:u1"
        scope = "private"
        event = {
            "session_id": session_id, "scope": scope, "event_type": "user_message",
            "subject_id": "u1", "object_id": "u1",
        }
        batch_metadata = {"platform": "cron", "bot_id": "astrbot", "persona_id": "p1", "user_id": "u1"}
        events = [
            {**event, "metadata": {"platform": "qq"}},
            {**event, "metadata": {"bot_id": "b1"}},
        ]
        context, reason = self.service._summary_context_from_sources(
            session_id, scope, batch_metadata, events,
        )
        self.assertIsNone(context)
        self.assertEqual("cron_target_identity_missing", reason)

    def test_identity_retry_delay_and_cron_detection_are_bounded(self):
        self.config['memory_summary']['recovery_identity_retry_seconds'] = 30
        self.assertEqual(60, self.service._summary_identity_retry_delay_seconds(60))
        self.config['memory_summary']['recovery_identity_retry_seconds'] = 10 ** 9
        self.assertEqual(7 * 86400, self.service._summary_identity_retry_delay_seconds(5))
        self.assertTrue(self.service._summary_sources_look_like_cron([
            {'platform': 'cron', 'bot_id': 'astrbot', 'owner_bot_id': 'astrbot'},
        ]))
        self.assertFalse(self.service._summary_sources_look_like_cron([
            {'platform': 'qq', 'bot_id': 'b1'},
        ]))

    async def test_one_bad_batch_does_not_block_new_messages_or_get_retried(self):
        old = await self.event()
        bad = Provider(['bad json', 'bad json', 'bad json'])
        self.use(bad)
        self.assertEqual('', await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(3, len(bad.calls))
        self.assertIn('invalid JSON', bad.calls[1]['prompt'])
        self.assertIn('bad json', bad.calls[1]['prompt'])
        self.assertEqual('quarantined', self.batches()[0]['state'])
        for _ in range(3):
            await self.service.maybe_summarize_session(self.ctx)
        self.assertEqual(3, len(bad.calls))
        new = await self.event()
        good = Provider([self.payload(new)])
        self.use(good)
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))
        records = await self.service.store.get_timeline_by_ids([old, new])
        self.assertFalse(records[old]['summarized_at'])
        self.assertTrue(records[new]['summarized_at'])
        self.assertEqual({'completed', 'quarantined'}, {b['state'] for b in self.batches()})

    async def test_valid_conversation_without_stable_facts_is_saved(self):
        event_id = await self.event()
        provider = Provider([self.payload(event_id)])
        self.use(provider)
        memory_id = await self.service.maybe_summarize_session(self.ctx)
        self.assertTrue(memory_id)
        self.assertEqual(1, len(provider.calls))
        row = self.service.store._conn.execute('SELECT visibility,review_status FROM memories WHERE id=?', (memory_id,)).fetchone()
        self.assertEqual(('private_pair', 'auto'), tuple(row))

    async def test_unsupported_fact_is_corrected_with_body(self):
        event_id = await self.event()
        bad = self.payload(event_id)
        bad.update(summary='小王每天都喝三杯无糖拿铁。', key_facts=[{'fact': '小王每天喝三杯拿铁', 'refs': ['nonexistent']}])
        provider = Provider([bad, self.payload(event_id)])
        self.use(provider)
        memory_id = await self.service.maybe_summarize_session(self.ctx)
        self.assertTrue(memory_id)
        prompt = provider.calls[1]['prompt']
        self.assertIn('同步', prompt)
        row = self.service.store._conn.execute('SELECT content FROM memories WHERE id=?', (memory_id,)).fetchone()
        self.assertNotIn('三杯', row[0])
        self.assertEqual(1, self.batches()[0]['repair_used'])

    async def test_weak_summary_body_is_saved_for_review_and_keeps_source(self):
        event_id = await self.event()
        weak = self.payload(event_id)
        weak['summary'] = '这次讨论了一项完全不同的旅行计划，安排十分具体。'
        provider = Provider([weak])
        self.use(provider)

        memory_id = await self.service.maybe_summarize_session(self.ctx)

        self.assertTrue(memory_id)
        record = await self.service.store.get_memory(memory_id)
        self.assertEqual('short_term_candidate', record.lifecycle)
        self.assertEqual('pending', record.review_status)
        self.assertIn('词面对应较弱', record.metadata['quality_warnings'][0])
        timeline = (await self.service.store.get_timeline_by_ids([event_id]))[event_id]
        self.assertFalse(timeline['summarized_at'])

    async def test_multiple_repair_attempts_use_the_configured_batch_budget(self):
        event_id = await self.event()
        invalid = self.payload(event_id)
        invalid['summary_refs'] = ['missing-event']
        provider = Provider([invalid, invalid, self.payload(event_id)])
        self.use(provider)

        memory_id = await self.service.maybe_summarize_session(self.ctx)

        self.assertTrue(memory_id)
        self.assertEqual(3, len(provider.calls))
        self.assertIn('summary_refs 含本批次不存在的 event_id', provider.calls[1]['prompt'])
        self.assertIn('summary_refs 含本批次不存在的 event_id', provider.calls[2]['prompt'])
        self.assertEqual('completed', self.batches()[0]['state'])

    async def test_no_memory_is_completed_without_fabricating_summary_or_deleting_raw(self):
        event_id = await self.event('嗯嗯')
        provider = Provider([{'outcome': 'no_memory', 'summary': '', 'summary_refs': [event_id],
                             'key_facts': [], 'no_memory_reason': '只有重复确认，无新增信息'}])
        self.use(provider)
        for _ in range(3):
            self.assertEqual('', await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(1, len(provider.calls))
        self.assertEqual('no_memory', self.batches()[0]['state'])
        self.assertTrue(await self.service.store.get_timeline_by_ids([event_id]))
        self.assertEqual(0, self.service.store._conn.execute('SELECT COUNT(*) FROM memories').fetchone()[0])
        self.assertEqual(1, (await self.service.store.summary_progress())['no_memory_batches'])

    async def test_retries_and_fallbacks_share_persistent_batch_budget(self):
        await self.event()
        p1, p2 = (
            Provider([RuntimeError('400 Invalid request parameter')] * 5),
            Provider([RuntimeError('400 Invalid request parameter')] * 5),
        )
        self.use(p1, p2)
        for _ in range(5):
            await self.service.maybe_summarize_session(self.ctx)
            batch = self.batches()[0]
            self.assertEqual('', batch['lease_token'])
            self.assertIsNone(batch['lease_expires_at'])
        self.assertEqual(3, len(p1.calls) + len(p2.calls))
        self.assertTrue(all(c['request_max_retries'] == 1 for c in p1.calls + p2.calls))
        store = self.service.store
        db_path = store.db_path
        store.close()
        replacement = MemoryStore(db_path)
        replacement.initialize()
        self.service.store = replacement
        await self.service.maybe_summarize_session(self.ctx)
        self.assertEqual(3, len(p1.calls) + len(p2.calls))
        self.assertEqual('quarantined', self.batches()[0]['state'])

    async def test_request_failure_waits_for_backoff_and_recovers_without_repair(self):
        self.config['memory_summary']['retry_backoff_seconds'] = 60
        event_id = await self.event()
        error = RuntimeError('400 Invalid request parameter')
        error.response = SimpleNamespace(status_code=400)
        provider = Provider([error, self.payload(event_id)])
        self.use(provider)

        self.assertEqual('', await self.service.maybe_summarize_session(self.ctx))

        batch = self.batches()[0]
        self.assertEqual(1, len(provider.calls))
        self.assertEqual(1, batch['automatic_calls'])
        self.assertEqual('retry_pending', batch['state'])
        self.assertEqual(0, batch['repair_used'])
        self.assertIn('400 Invalid request parameter', batch['last_error'])
        self.assertFalse(batch['last_error'].startswith('repair:'))
        self.assertGreater(datetime.fromisoformat(batch['next_retry_at']), datetime.now(timezone.utc))
        self.assertFalse((await self.service.store.get_timeline_by_ids([event_id]))[event_id]['summarized_at'])
        self.assertEqual('', await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(1, len(provider.calls))

        self.service.store._conn.execute(
            "UPDATE summary_batches SET next_retry_at=? WHERE id=?",
            ('2000-01-01T00:00:00+00:00', batch['id']),
        )
        self.service.store._conn.commit()
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(2, len(provider.calls))
        self.assertNotIn('validation_errors', provider.calls[1]['prompt'])
        self.assertEqual('completed', self.batches()[0]['state'])

    async def test_request_failure_uses_fallback_without_repeating_the_failed_provider(self):
        self.config['memory_summary']['retry_backoff_seconds'] = 60
        event_id = await self.event()
        primary = Provider([RuntimeError('400 Invalid request parameter')])
        fallback = Provider([self.payload(event_id)])
        self.use(primary, fallback)

        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))

        self.assertEqual(1, len(primary.calls))
        self.assertEqual(1, len(fallback.calls))
        self.assertNotIn('validation_errors', fallback.calls[0]['prompt'])
        self.assertEqual(2, self.batches()[0]['automatic_calls'])
        self.assertEqual(0, self.batches()[0]['repair_used'])
        self.assertEqual('completed', self.batches()[0]['state'])

    async def test_request_failures_keep_the_batch_budget_across_rounds(self):
        event_id = await self.event()
        provider = Provider([RuntimeError('400 Invalid request parameter')] * 3)
        self.use(provider)

        for calls in range(1, 4):
            self.assertEqual('', await self.service.maybe_summarize_session(self.ctx))
            self.assertEqual(calls, len(provider.calls))
            batch = self.batches()[0]
            self.assertEqual(calls, batch['automatic_calls'])
            self.assertEqual('quarantined' if calls == 3 else 'retry_pending', batch['state'])
        self.assertEqual('', await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(3, len(provider.calls))
        self.assertFalse((await self.service.store.get_timeline_by_ids([event_id]))[event_id]['summarized_at'])
        self.assertEqual([event_id], [row['id'] for row in await self.service.store.summary_batch_rows(batch['id'])])

    async def test_fallback_keeps_validation_feedback_after_a_repair_request_fails(self):
        event_id = await self.event()
        invalid = self.payload(event_id)
        invalid['summary_refs'] = ['missing-event']
        primary = Provider([invalid, RuntimeError('400 Invalid request parameter')])
        fallback = Provider([self.payload(event_id)])
        self.use(primary, fallback)

        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))

        self.assertEqual(2, len(primary.calls))
        self.assertEqual(1, len(fallback.calls))
        self.assertIn('summary_refs 含本批次不存在的 event_id', fallback.calls[0]['prompt'])
        self.assertNotIn('Invalid request parameter', fallback.calls[0]['prompt'])
        self.assertEqual('completed', self.batches()[0]['state'])

    async def test_request_failure_after_a_repair_keeps_the_reviewable_body(self):
        self.config['memory_summary']['max_retries'] = 2
        event_id = await self.event()
        invalid = self.payload(event_id)
        invalid['summary_refs'] = ['missing-event']
        provider = Provider([invalid, TimeoutError('503 Service Unavailable')])
        self.use(provider)

        memory_id = await self.service.maybe_summarize_session(self.ctx)

        self.assertTrue(memory_id)
        record = await self.service.store.get_memory(memory_id)
        self.assertEqual('short_term_candidate', record.lifecycle)
        self.assertEqual('pending', record.review_status)
        self.assertEqual(2, len(provider.calls))
        self.assertEqual('completed', self.batches()[0]['state'])

    async def test_non_transient_failure_waits_for_backoff_then_resumes(self):
        self.config["memory_summary"]["retry_backoff_seconds"] = 60
        event_id = await self.event()
        provider = Provider(["not json at all", self.payload(event_id)])
        self.use(provider)
        started = datetime.now(timezone.utc)

        self.assertEqual("", await self.service.maybe_summarize_session(self.ctx))

        batch = self.batches()[0]
        self.assertEqual(1, len(provider.calls))
        self.assertEqual(("retry_pending", 1, "", None),
                         (batch["state"], batch["automatic_calls"], batch["lease_token"], batch["lease_expires_at"]))
        self.assertTrue(batch["last_error"].startswith("repair:"))
        self.assertGreaterEqual(datetime.fromisoformat(batch["next_retry_at"]), started + timedelta(seconds=59))
        self.assertFalse((await self.service.store.get_timeline_by_ids([event_id]))[event_id]["summarized_at"])
        self.assertEqual("", await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(1, len(provider.calls))

        with self.service.store._lock, self.service.store._transaction_sync():
            self.service.store._conn.execute(
                "UPDATE summary_batches SET next_retry_at=? WHERE id=?",
                ((started - timedelta(seconds=1)).isoformat(timespec="seconds"), batch["id"]),
            )
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(2, len(provider.calls))
        self.assertIn("validation_errors", provider.calls[1]["prompt"])
        self.assertEqual(("completed", 2), (self.batches()[0]["state"], self.batches()[0]["automatic_calls"]))

    async def test_non_transient_backoff_grows_until_batch_budget_is_exhausted(self):
        self.config["memory_summary"]["retry_backoff_seconds"] = 60
        event_id = await self.event()
        provider = Provider(["not json at all"] * 3)
        self.use(provider)

        for expected_calls in range(1, 4):
            started = datetime.now(timezone.utc)
            self.assertEqual("", await self.service.maybe_summarize_session(self.ctx))
            batch = self.batches()[0]
            self.assertEqual(expected_calls, len(provider.calls))
            self.assertEqual(expected_calls, batch["automatic_calls"])
            self.assertEqual(("", None), (batch["lease_token"], batch["lease_expires_at"]))
            self.assertTrue(batch["last_error"].startswith("repair:"))
            if expected_calls > 1:
                self.assertIn("validation_errors", provider.calls[expected_calls - 1]["prompt"])
            if expected_calls < 3:
                self.assertEqual("retry_pending", batch["state"])
                self.assertGreaterEqual(
                    datetime.fromisoformat(batch["next_retry_at"]),
                    started + timedelta(seconds=60 * 2 ** (expected_calls - 1) - 1),
                )
                with self.service.store._lock, self.service.store._transaction_sync():
                    self.service.store._conn.execute(
                        "UPDATE summary_batches SET next_retry_at=? WHERE id=?",
                        ((started - timedelta(seconds=1)).isoformat(timespec="seconds"), batch["id"]),
                    )

        self.assertEqual("quarantined", self.batches()[0]["state"])
        self.assertFalse((await self.service.store.get_timeline_by_ids([event_id]))[event_id]["summarized_at"])
        self.assertEqual(0, self.service.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

    async def test_zero_backoff_keeps_immediate_provider_retry(self):
        event_id = await self.event()
        provider = Provider(["not json at all", self.payload(event_id)])
        self.use(provider)

        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))

        self.assertEqual(2, len(provider.calls))
        self.assertIn("validation_errors", provider.calls[1]["prompt"])
        self.assertEqual(2, self.batches()[0]["automatic_calls"])

    async def test_manual_retry_is_bounded_without_automatic_backoff(self):
        self.config["memory_summary"]["retry_backoff_seconds"] = 60
        event_id = await self.event()
        provider = Provider(["not json at all", self.payload(event_id)])
        self.use(provider)

        self.assertTrue(await self.service.maybe_summarize_session(self.ctx, force=True))

        self.assertEqual(2, len(provider.calls))
        self.assertIn("validation_errors", provider.calls[1]["prompt"])
        self.assertEqual(0, self.batches()[0]["automatic_calls"])

    async def test_request_max_retries_is_configurable(self):
        """R14：单次请求重试次数不再是写死的 1，而是读 memory_summary.request_max_retries。"""
        self.config['memory_summary']['request_max_retries'] = 4
        service = MemoryCompanionService(
            context=None, config=self.config, plugin_root=ROOT, data_dir=Path(self.temp.name) / 'retry',
        )
        self.addCleanup(service.close)
        self.assertEqual(4, service.summarizer.request_max_retries)

    async def test_hourly_budget_spans_batches_but_not_sessions(self):
        self.config['memory_summary']['max_calls_per_session_hour'] = 1
        first = await self.event()
        p = Provider([self.payload(first)])
        self.use(p)
        await self.service.maybe_summarize_session(self.ctx)
        await self.event()
        await self.service.maybe_summarize_session(self.ctx)
        self.assertEqual(1, len(p.calls))
        other = SessionContext(session_id='qq:FriendMessage:u2', scope='private', platform='qq', user_id='u2', bot_id='b1')
        event_id = await self.event(ctx=other)
        p.responses.append(self.payload(event_id))
        self.assertTrue(await self.service.maybe_summarize_session(other))
        self.assertEqual(2, len(p.calls))

    async def test_legacy_quarantine_migrates_once_and_new_work_goes_first(self):
        old = await self.event()
        await self.service.store.record_summary_failure(session_id=self.ctx.session_id, scope=self.ctx.scope,
            start_timeline_id=old, end_timeline_id=old, error='evidence_gate_rejected',
            metadata={'state': 'evidence_quarantine', 'candidate_memory_id': 'legacy-candidate', 'cooldown_seconds': 0})
        new = await self.event()
        p = Provider([self.payload(new), self.payload(old)])
        self.use(p)
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))
        self.assertIn(new, p.calls[0]['prompt'])
        self.assertNotIn(old, p.calls[0]['prompt'])
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))
        self.assertIn('纠正', p.calls[1]['prompt'])
        self.assertIsNone(await self.service.store.get_summary_failure(self.ctx.session_id))
        self.assertEqual(2, len(self.batches()))
        await self.service.maybe_summarize_session(self.ctx)
        self.assertEqual(2, len(p.calls))

    async def test_repair_reservations_share_the_persisted_call_budget(self):
        event_id = await self.event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        batch_id = await self.service.store.create_summary_batch(self.ctx.session_id, self.ctx.scope, rows)
        self.assertTrue(await self.service.store.reserve_summary_call(batch_id, max_calls=3, hourly_limit=6, repair=True))
        self.assertTrue(await self.service.store.reserve_summary_call(batch_id, max_calls=3, hourly_limit=6, repair=True))
        self.assertTrue(await self.service.store.reserve_summary_call(batch_id, max_calls=3, hourly_limit=6, repair=True))
        self.assertFalse(await self.service.store.reserve_summary_call(batch_id, max_calls=3, hourly_limit=6, repair=True))
        batch = await self.service.store.get_summary_batch(batch_id)
        self.assertEqual(3, batch['automatic_calls'])
        self.assertEqual('quarantined', batch['state'])

    async def test_unverifiable_citations_keep_the_batch_as_a_reviewable_candidate(self):
        """A summary the gate distrusts must not be thrown away, nor freeze the window."""
        event_id = await self.event()
        # Unsupported every round: the body never matches the cited messages.
        bad = self.payload(event_id)
        bad.update(summary='小王养了三只仓鼠，每天早上都要喂。')
        provider = Provider([bad, bad, bad])
        self.use(provider)
        memory_id = await self.service.maybe_summarize_session(self.ctx)
        self.assertTrue(memory_id)
        row = self.service.store._conn.execute(
            'SELECT lifecycle,review_status FROM memories WHERE id=?', (memory_id,)
        ).fetchone()
        self.assertEqual(('short_term_candidate', 'pending'), tuple(row))
        self.assertEqual('completed', self.batches()[0]['state'])
        # The events were represented, so the window is not stuck behind them.
        self.assertTrue((await self.service.store.get_timeline_by_ids([event_id]))[event_id]['summarized_at'])

    async def test_completion_releases_unconsumed_events(self):
        ids = [await self.event(), await self.event()]
        rows = list((await self.service.store.get_timeline_by_ids(ids)).values())
        batch_id = await self.service.store.create_summary_batch(self.ctx.session_id, self.ctx.scope, rows)
        await self.service.store.finish_summary_batch(batch_id, ids[:1], no_memory=True)
        window = await self.service.store.unsummarized_timeline_window(session_id=self.ctx.session_id, exclude_assigned=True)
        self.assertEqual([ids[1]], [r['id'] for r in window['rows']])

    async def test_expired_pending_candidates_are_archived_but_pinned_items_remain(self):
        now = datetime.now(timezone.utc)
        old_at = (now - timedelta(days=60)).isoformat(timespec='seconds')
        cutoff = (now - timedelta(days=30)).isoformat(timespec='seconds')
        for memory_id, durability in (('candidate-old', 'short'), ('candidate-pinned', 'pinned')):
            await self.service.store.insert_memory(MemoryRecord(
                id=memory_id,
                memory_type='conversation_summary',
                subject=EntityRef(kind='user', id='u1', name='小王'),
                object=EntityRef.bot_self('b1'),
                scope='private',
                session_id=self.ctx.session_id,
                platform='qq',
                visibility='private_pair',
                lifecycle='short_term_candidate',
                review_status='pending',
                durability=durability,
                content=f'待人工确认的摘要内容 {memory_id}。',
                created_at=old_at,
                metadata={'owner_bot_id': 'b1'},
            ))

        archived = await self.service.store.archive_expired_pending_candidates(cutoff)

        self.assertEqual(1, archived)
        expired = await self.service.store.get_memory('candidate-old')
        pinned = await self.service.store.get_memory('candidate-pinned')
        self.assertEqual(('archived', 'expired'), (expired.lifecycle, expired.review_status))
        self.assertEqual(('short_term_candidate', 'pending'), (pinned.lifecycle, pinned.review_status))
        self.assertEqual(['candidate-pinned'], [row['memory_id'] for row in await self.service.store.list_review_queue()])

    async def test_manual_repair_does_not_reset_automatic_budget(self):
        event_id = await self.event()
        p = Provider(['bad json', 'bad json', 'bad json', self.payload(event_id)])
        self.use(p)
        self.assertEqual('', await self.service.maybe_summarize_session(self.ctx))
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx, force=True))
        self.assertEqual(3, self.batches()[0]['automatic_calls'])
        self.assertEqual(4, len(p.calls))

    async def test_invalid_no_memory_cannot_consume_unchecked_events(self):
        event_id = await self.event()
        result = {'outcome': 'no_memory', 'summary_refs': [], 'no_memory_reason': '无内容', 'key_facts': []}
        p = Provider([result, result])
        self.use(p)
        await self.service.maybe_summarize_session(self.ctx)
        self.assertEqual('quarantined', self.batches()[0]['state'])
        self.assertFalse((await self.service.store.get_timeline_by_ids([event_id]))[event_id]['summarized_at'])

    async def test_completion_rolls_back_memory_and_progress_together(self):
        event_id = await self.event()
        p = Provider([self.payload(event_id)])
        self.use(p)
        original = self.service.store._mark_timeline_summarized_sync
        def fail(*args, **kwargs):
            raise RuntimeError('injected commit failure')
        self.service.store._mark_timeline_summarized_sync = fail
        with self.assertRaisesRegex(RuntimeError, 'injected commit failure'):
            await self.service.maybe_summarize_session(self.ctx)
        self.service.store._mark_timeline_summarized_sync = original
        self.assertEqual(0, self.service.store._conn.execute('SELECT COUNT(*) FROM memories').fetchone()[0])
        self.assertNotEqual('completed', self.batches()[0]['state'])

    async def test_clear_removes_work_queue_and_source_links(self):
        event_id = await self.event()
        p = Provider(['bad json', 'bad json'])
        self.use(p)
        await self.service.maybe_summarize_session(self.ctx)
        self.assertEqual(1, len(self.batches()))
        await self.service.store.clear_all_memory_data()
        for table in ['summary_batches', 'summary_batch_events', 'summary_batch_calls', 'timeline']:
            self.assertEqual(0, self.service.store._conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])

    async def test_budget_recovers_after_hour_without_resetting_batch_count(self):
        self.config['memory_summary']['max_calls_per_session_hour'] = 1
        first = await self.event()
        p = Provider([self.payload(first)])
        self.use(p)
        await self.service.maybe_summarize_session(self.ctx)
        second = await self.event()
        await self.service.maybe_summarize_session(self.ctx)
        self.service.store._conn.execute("UPDATE summary_batch_calls SET attempted_at='2000-01-01T00:00:00+00:00'")
        self.service.store._conn.commit()
        p.responses.append(self.payload(second))
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual([1, 1], [b['automatic_calls'] for b in self.batches()])

    async def test_recovery_context_accepts_napcat_alias_and_still_rejects_another_platform(self):
        identity = {'platform': 'napcat', 'owner_bot_id': 'b1', 'persona_id': 'persona-1',
                    'participant_user_id': 'u1'}
        batch = await self.persisted_batch(
            scope='private', session_id='napcat:FriendMessage:u1', batch_metadata=identity,
            events=[{'subject_id': 'u1', 'object_id': 'u1',
                     'metadata': {**identity, 'platform': 'aiocqhttp'}}],
        )
        context, reason = await self.service._summary_recovery_context(batch)
        self.assertEqual(reason, '')
        self.assertEqual(context.platform, 'aiocqhttp')
        self.assertEqual(context.session_id, 'napcat:FriendMessage:u1')
        persisted = await self.service.store.summary_batch_context(batch['id'])
        persisted['events'][0]['metadata']['platform'] = 'telegram'
        context, reason = self.service._summary_context_from_sources(
            batch['session_id'], 'private', identity, persisted['events'],
        )
        self.assertIsNone(context)
        self.assertEqual(reason, 'platform_conflict')

    async def test_already_summarized_due_batch_can_finish_without_acquiring_a_lease(self):
        batch = await self.persisted_batch(
            scope='private', session_id=self.ctx.session_id, batch_metadata={},
            events=[{'subject_id': 'u1', 'object_id': 'u1'}],
        )
        store = self.service.store
        self.assertFalse(await store.finish_already_summarized_batch(batch['id']))
        store._conn.execute("UPDATE timeline SET summarized_at='2026-12-01T00:00:00+00:00'")
        store._conn.commit()
        self.assertTrue(await store.finish_already_summarized_batch(batch['id']))
        self.assertEqual((await store.get_summary_batch(batch['id']))['state'], 'completed')

    async def test_recovery_context_checks_every_private_event_target(self):
        identity = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'persona_id': 'persona-1',
            'participant_user_id': 'u1',
        }
        batch = await self.persisted_batch(
            scope='private',
            session_id='qq:FriendMessage:u1',
            batch_metadata=identity,
            events=[
                {'subject_id': 'u1', 'object_id': 'other-user', 'metadata': identity},
                {'subject_id': 'u1', 'object_id': 'u1', 'metadata': identity},
            ],
        )

        context, reason = await self.service._summary_recovery_context(batch)

        self.assertIsNone(context)
        self.assertEqual('private_target_mismatch', reason)

    async def test_recovery_context_checks_private_user_message_subject(self):
        identity = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'persona_id': 'persona-1',
            'participant_user_id': 'u1',
        }
        batch = await self.persisted_batch(
            scope='private',
            session_id='qq:FriendMessage:u1',
            batch_metadata=identity,
            events=[
                {'subject_id': 'other-user', 'object_id': 'u1', 'metadata': identity},
            ],
        )

        context, reason = await self.service._summary_recovery_context(batch)

        self.assertIsNone(context)
        self.assertEqual('private_subject_mismatch', reason)

    async def test_recovery_defer_does_not_overwrite_newer_lease_or_completion(self):
        identity = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'persona_id': 'persona-1',
            'participant_user_id': 'u1',
        }
        batch = await self.persisted_batch(
            scope='private',
            session_id='qq:FriendMessage:u1',
            batch_metadata=identity,
            events=[{'subject_id': 'u1', 'object_id': 'u1', 'metadata': identity}],
        )

        self.assertTrue(await self.service.store.reserve_summary_call(
            batch['id'], max_calls=3, hourly_limit=6, lease_seconds=3600,
        ))
        self.assertFalse(await self.service.store.defer_summary_batch(
            batch['id'], 'stale recovery result', delay=0, only_if_due=True,
        ))
        leased = await self.service.store.get_summary_batch(batch['id'])
        self.assertEqual('retry_pending', leased['state'])
        self.assertEqual('', leased['last_error'])

        completed_event = await self.event()
        completed_rows = await self.service.store.get_timeline_by_ids([completed_event])
        completed_batch_id = await self.service.store.create_summary_batch(
            self.ctx.session_id,
            self.ctx.scope,
            [completed_rows[completed_event]],
        )
        await self.service.store.finish_summary_batch(
            completed_batch_id, [completed_event], no_memory=True,
        )
        self.assertFalse(await self.service.store.defer_summary_batch(
            completed_batch_id, 'stale recovery result', delay=0, only_if_due=True,
        ))
        completed = await self.service.store.get_summary_batch(completed_batch_id)
        self.assertEqual('no_memory', completed['state'])

    async def test_active_summary_lease_allows_owner_to_complete_batch(self):
        event_id = await self.event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        batch_id = await self.service.store.create_summary_batch(
            self.ctx.session_id, self.ctx.scope, rows,
        )
        owner = 'summary-worker'
        self.assertTrue(await self.service.store.reserve_summary_call(
            batch_id, max_calls=3, hourly_limit=6, lease_token=owner,
        ))

        await self.service.store.finish_summary_batch(
            batch_id, [event_id], no_memory=True, lease_token=owner,
        )

        batch = await self.service.store.get_summary_batch(batch_id)
        self.assertEqual('no_memory', batch['state'])
        self.assertEqual('', batch['lease_token'])
        self.assertIsNone(batch['lease_expires_at'])

    async def test_stale_summary_worker_cannot_defer_or_complete_after_lease_expiry(self):
        identity = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'persona_id': 'persona-1',
            'participant_user_id': 'u1',
        }
        batch = await self.persisted_batch(
            scope='private',
            session_id='qq:FriendMessage:u1',
            batch_metadata=identity,
            events=[{'subject_id': 'u1', 'object_id': 'u1', 'metadata': identity}],
        )
        owner = 'stale-worker'
        self.assertTrue(await self.service.store.reserve_summary_call(
            batch['id'], max_calls=3, hourly_limit=6,
            lease_seconds=3600, lease_token=owner,
        ))
        with self.service.store._lock, self.service.store._transaction_sync():
            self.service.store._conn.execute(
                "UPDATE summary_batches SET lease_expires_at=? WHERE id=?",
                ('2000-01-01T00:00:00+00:00', batch['id']),
            )

        self.assertFalse(await self.service.store.defer_summary_batch(
            batch['id'], 'stale recovery result', delay=0, lease_token=owner,
        ))
        rows = await self.service.store.summary_batch_rows(batch['id'])
        with self.assertRaisesRegex(RuntimeError, 'lease ownership changed'):
            await self.service.store.finish_summary_batch(
                batch['id'], [row['id'] for row in rows],
                no_memory=True, lease_token=owner,
            )
        current = await self.service.store.get_summary_batch(batch['id'])
        self.assertEqual('retry_pending', current['state'])
        self.assertEqual(owner, current['lease_token'])

    async def test_group_recovery_accepts_multiple_members_without_member_context(self):
        batch_identity = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'persona_id': 'persona-1',
            'source_group_id': 'g1',
            'participant_user_id': 'member-a',
        }
        second_event = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'persona_id': 'persona-1',
            'source_group_id': 'g1',
            'user_id': 'member-c',
            'participant_user_id': 'member-b',
        }
        batch = await self.persisted_batch(
            scope='group',
            session_id='qq:GroupMessage:g1',
            batch_metadata=batch_identity,
            events=[
                {'subject_id': 'member-a', 'object_id': 'g1', 'metadata': batch_identity},
                {'subject_id': 'member-b', 'object_id': 'g1', 'metadata': second_event},
            ],
        )

        context, reason = await self.service._summary_recovery_context(batch)

        self.assertEqual('', reason)
        self.assertIsNotNone(context)
        self.assertEqual('g1', context.group_id)
        self.assertEqual('qq', context.platform)
        self.assertEqual('b1', context.bot_id)
        self.assertEqual('', context.user_id)
        self.assertEqual('', context.user_name)

    async def test_group_recovery_rejects_mismatched_event_group_target(self):
        identity = {
            'platform': 'qq',
            'owner_bot_id': 'b1',
            'persona_id': 'persona-1',
            'source_group_id': 'g1',
        }
        batch = await self.persisted_batch(
            scope='group',
            session_id='qq:GroupMessage:g1',
            batch_metadata=identity,
            events=[
                {'subject_id': 'member-a', 'object_id': 'g1', 'metadata': {**identity, 'participant_user_id': 'member-a'}},
                {'subject_id': 'member-b', 'object_id': 'g2', 'metadata': {**identity, 'participant_user_id': 'member-b'}},
            ],
        )

        context, reason = await self.service._summary_recovery_context(batch)

        self.assertIsNone(context)
        self.assertEqual('group_target_mismatch', reason)

    async def test_database_initialization_starts_single_recovery_dispatcher_and_reports_shutdown(self):
        self.config['memory_summary'].update({
            'recovery_startup_delay_seconds': 3600,
        })
        self.service._background_grace_seconds = 0

        self.assertTrue(await self.service.initialize_database())
        dispatcher = self.service._summary_recovery_task
        self.assertIsNotNone(dispatcher)
        self.assertTrue(await self.service.initialize_database())

        self.assertIs(self.service._summary_recovery_task, dispatcher)
        self.assertEqual(1, sum(
            task.get_name() == 'memory_companion:summary_recovery_dispatcher'
            for task in self.service._background_tasks
        ))

        await self.service.aclose()
        evidence = self.service.shutdown_evidence()
        self.assertTrue(dispatcher.done())
        self.assertEqual('stopped', evidence['summary_recovery_dispatcher']['state'])
        self.assertFalse(evidence['summary_recovery_dispatcher']['running'])

    async def test_capture_disabled_batch_is_deferred_while_other_session_is_scheduled(self):
        self.config['memory_summary'].update({
            'recovery_startup_delay_seconds': 0,
            'recovery_sessions_per_round': 2,
            'recovery_disabled_retry_seconds': 3600,
        })
        self.service._background_grace_seconds = 0
        disabled_identity = {
            'platform': 'qq', 'owner_bot_id': 'b1', 'persona_id': 'persona-1',
            'participant_user_id': 'u-disabled',
        }
        enabled_identity = {
            'platform': 'qq', 'owner_bot_id': 'b1', 'persona_id': 'persona-1',
            'participant_user_id': 'u-enabled',
        }
        disabled_batch = await self.persisted_batch(
            scope='private', session_id='qq:FriendMessage:u-disabled',
            batch_metadata=disabled_identity,
            events=[{'subject_id': 'u-disabled', 'object_id': 'u-disabled', 'metadata': disabled_identity}],
        )
        enabled_batch = await self.persisted_batch(
            scope='private', session_id='qq:FriendMessage:u-enabled',
            batch_metadata=enabled_identity,
            events=[{'subject_id': 'u-enabled', 'object_id': 'u-enabled', 'metadata': enabled_identity}],
        )
        original_scope_enabled = self.service._scope_feature_enabled

        def scope_enabled(scope_or_ctx, feature):
            if getattr(scope_or_ctx, 'session_id', '') == 'qq:FriendMessage:u-disabled' and feature == 'capture':
                return False
            return original_scope_enabled(scope_or_ctx, feature)

        scheduled = asyncio.Event()
        scheduled_sessions = []

        async def record_schedule(ctx, batch_id):
            scheduled_sessions.append((ctx.session_id, batch_id))
            scheduled.set()

        self.service._scope_feature_enabled = scope_enabled
        self.service._background_recover_summary_batch = record_schedule
        self.service._ensure_summary_recovery_dispatcher()
        await asyncio.wait_for(scheduled.wait(), timeout=2)

        async def wait_until_disabled_batch_is_deferred():
            deadline = asyncio.get_running_loop().time() + 2
            while asyncio.get_running_loop().time() < deadline:
                batch = await self.service.store.get_summary_batch(disabled_batch['id'])
                if batch['last_error'] == 'recovery_capture_disabled':
                    return batch
                await asyncio.sleep(0.01)
            self.fail('recovery dispatcher did not defer the capture-disabled batch')

        deferred = await wait_until_disabled_batch_is_deferred()
        self.assertEqual('recovery_capture_disabled', deferred['last_error'])
        self.assertGreater(deferred['next_retry_at'], datetime.now(timezone.utc).isoformat(timespec='seconds'))
        self.assertEqual([('qq:FriendMessage:u-enabled', enabled_batch['id'])], scheduled_sessions)

    async def test_summary_lease_allows_same_worker_fallback_but_blocks_other_worker(self):
        event_id = await self.event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        batch_id = await self.service.store.create_summary_batch(
            self.ctx.session_id, self.ctx.scope, rows
        )

        self.assertTrue(await self.service.store.reserve_summary_call(
            batch_id, max_calls=3, hourly_limit=6, lease_token='worker-a',
        ))
        await self.service.store.defer_summary_batch(
            batch_id, 'temporary provider failure', delay=3600,
            lease_token='worker-a',
        )

        self.assertFalse(await self.service.store.reserve_summary_call(
            batch_id, max_calls=3, hourly_limit=6, lease_token='worker-b',
        ))
        self.assertTrue(await self.service.store.reserve_summary_call(
            batch_id, max_calls=3, hourly_limit=6, repair=True,
            lease_token='worker-a',
        ))
        batch = await self.service.store.get_summary_batch(batch_id)
        self.assertEqual(2, batch['automatic_calls'])

    async def recovery_event(self, user_id='u-quiet', *, platform='qq', bot_id='b1'):
        identity = {'platform': platform, 'owner_bot_id': bot_id, 'persona_id': 'persona-1',
                    'participant_user_id': user_id}
        event_id = await self.service.store.add_timeline_event(
            event_type='user_message', session_id=f'qq:FriendMessage:{user_id}', scope='private',
            subject_id=user_id, object_id=user_id,
            content='小王和我聊了今天喝的无糖拿铁，觉得味道不错。', metadata=identity,
        )
        return event_id

    async def test_quiet_unbatched_originals_recover_without_fresh_messages(self):
        event_id = await self.recovery_event()
        provider = Provider([self.payload(event_id)])
        self.use(provider)
        self.config['memory_summary']['recovery_startup_delay_seconds'] = 0
        self.service._background_grace_seconds = 0
        self.service._ensure_summary_recovery_dispatcher()
        deadline = asyncio.get_running_loop().time() + 2
        while asyncio.get_running_loop().time() < deadline:
            batches = self.batches()
            if batches and batches[0]['state'] == 'completed':
                break
            await asyncio.sleep(.01)
        self.assertEqual(1, len(provider.calls))
        self.assertEqual('completed', self.batches()[0]['state'])
        self.assertEqual('qq:FriendMessage:u-quiet', self.batches()[0]['session_id'])
        self.assertEqual('', self.batches()[0]['lease_token'])
        await self.service.aclose()

    async def test_cron_events_do_not_enter_chat_capture(self):
        event = SimpleNamespace(
            unified_msg_origin='qq:FriendMessage:u1',
            message_str='定时任务：检查天气',
            get_platform_name=lambda: 'cron',
            get_self_id=lambda: 'astrbot',
        )
        request = SimpleNamespace(system_prompt='')
        response = SimpleNamespace(role='assistant', completion_text='定时任务执行结果')
        with patch.object(self.service.identity, 'resolve_event_context', new_callable=AsyncMock) as resolve:
            await self.service.handle_llm_request(event, request)
            await self.service.handle_group_message(event)
            await self.service.handle_llm_response(event, response)
            resolve.assert_not_awaited()

    async def test_quiet_recovery_includes_cron_originals_with_a_verified_owner(self):
        first = await self.recovery_event()
        cron_event = await self.recovery_event(platform='cron', bot_id='astrbot')
        payload = self.payload(first)
        payload['summary_refs'].append(cron_event)
        provider = Provider([payload])
        self.use(provider)
        self.config['memory_summary'].update(
            min_events=2, trigger_event_count=2, max_events_per_summary=2,
            recovery_startup_delay_seconds=0,
        )
        self.service._background_grace_seconds = 0
        self.service._ensure_summary_recovery_dispatcher()
        deadline = asyncio.get_running_loop().time() + 2
        while asyncio.get_running_loop().time() < deadline:
            if self.batches() and self.batches()[0]['state'] == 'completed':
                break
            await asyncio.sleep(.01)
        self.assertEqual(1, len(provider.calls))
        self.assertIn(first, provider.calls[0]['prompt'])
        self.assertIn(cron_event, provider.calls[0]['prompt'])
        batch = self.batches()[0]
        self.assertEqual('completed', batch['state'])
        self.assertEqual('b1', json.loads(batch['metadata'])['owner_bot_id'])
        original = (await self.service.store.get_timeline_by_ids([cron_event]))[cron_event]
        self.assertEqual('astrbot', original['bot_id'])
        self.assertTrue(original['summarized_at'])
        await self.service.aclose()

    async def test_cron_labels_do_not_override_real_owner_or_target_conflicts(self):
        real = await self.recovery_event()
        cron_event = await self.recovery_event(platform='cron', bot_id='astrbot')
        other_bot = await self.recovery_event(bot_id='b2')
        timeline = await self.service.store.get_timeline_by_ids([real, cron_event, other_bot])
        with self.subTest(reason='cron_only'):
            context, reason = self.service._summary_context_from_sources(
                'qq:FriendMessage:u-quiet', 'private', {}, [timeline[cron_event]],
            )
            self.assertIsNone(context)
            self.assertEqual('platform_missing', reason)
        with self.subTest(reason='real_bot_conflict'):
            context, reason = self.service._summary_context_from_sources(
                'qq:FriendMessage:u-quiet', 'private', {}, list(timeline.values()),
            )
            self.assertIsNone(context)
            self.assertEqual('bot_conflict', reason)
        with self.subTest(reason='wrong_cron_target'):
            context, reason = self.service._summary_context_from_sources(
                'qq:FriendMessage:u-quiet', 'private', {},
                [timeline[real], {**timeline[cron_event], 'object_id': 'other-user'}],
            )
            self.assertIsNone(context)
            self.assertEqual('private_target_mismatch', reason)

    async def test_unassigned_identity_backoff_allows_due_batches_and_other_sessions(self):
        session_id = 'qq:FriendMessage:u-conflict'
        await self.recovery_event('u-conflict', platform='cron', bot_id='astrbot')
        self.config['memory_summary'].update(
            recovery_startup_delay_seconds=0, recovery_sessions_per_round=2,
        )
        self.service._background_grace_seconds = 0
        scheduled = AsyncMock()
        self.service._background_recover_summary_batch = scheduled
        next_window = AsyncMock(wraps=self.service.store.unsummarized_timeline_window)
        old_batch = ''

        async def next_poll(_seconds):
            nonlocal old_batch
            if old_batch:
                raise asyncio.CancelledError
            active_event = await self.recovery_event('u-conflict')
            rows = list((await self.service.store.get_timeline_by_ids([active_event])).values())
            old_batch = await self.service.store.create_summary_batch(session_id, 'private', rows)
            await self.recovery_event('u-other')

        with patch.object(self.service.store, 'unsummarized_timeline_window', next_window):
            with patch('astrbot_plugin_memory_companion.core.service.asyncio.sleep', new=next_poll):
                with self.assertRaises(asyncio.CancelledError):
                    await self.service._summary_recovery_loop()
        await asyncio.gather(*self.service._summary_workers.values())
        reads = [call.kwargs['session_id'] for call in next_window.await_args_list]
        self.assertEqual(1, reads.count(session_id))
        work = {(call.args[0].session_id, call.args[1]) for call in scheduled.await_args_list}
        self.assertEqual({(session_id, old_batch), ('qq:FriendMessage:u-other', '')}, work)

    async def test_recovery_session_ring_includes_unbatched_and_old_batches(self):
        await self.recovery_event('u-a')
        await self.recovery_event('u-b')
        first = await self.service.store.summary_recovery_sessions(limit=1)
        second = await self.service.store.summary_recovery_sessions(
            limit=1, after_session_id=first[0]['session_id'])
        third = await self.service.store.summary_recovery_sessions(
            limit=1, after_session_id=second[0]['session_id'])
        self.assertNotEqual(first[0]['session_id'], second[0]['session_id'])
        self.assertEqual(first, third)
        self.assertEqual([], await self.service.store.summary_recovery_sessions(
            exclude_session_ids={first[0]['session_id'], second[0]['session_id']}))

    async def test_sustained_new_messages_and_old_batches_both_progress(self):
        old = await self.event()
        rows = list((await self.service.store.get_timeline_by_ids([old])).values())
        old_batch = await self.service.store.create_summary_batch(self.ctx.session_id, self.ctx.scope, rows)
        fresh = await self.event()
        provider = Provider([self.payload(fresh), self.payload(old)])
        self.use(provider)
        await self.service.maybe_summarize_session(self.ctx)
        newer = await self.event()
        await self.service.maybe_summarize_session(self.ctx)
        self.assertIn(fresh, provider.calls[0]['prompt'])
        self.assertIn(old, provider.calls[1]['prompt'])
        self.assertNotIn(newer, provider.calls[1]['prompt'])
        self.assertEqual('completed', (await self.service.store.get_summary_batch(old_batch))['state'])
        provider.responses.append(self.payload(newer))
        await self.service.maybe_summarize_session(self.ctx)
        self.assertIn(newer, provider.calls[2]['prompt'])

    async def test_budget_and_busy_slot_do_not_assign_new_originals(self):
        first = await self.event()
        self.config['memory_summary']['max_calls_per_session_hour'] = 1
        provider = Provider([self.payload(first)])
        self.use(provider)
        await self.service.maybe_summarize_session(self.ctx)
        second = await self.event()
        await self.service.maybe_summarize_session(self.ctx)
        self.assertEqual(1, len(self.batches()))
        self.assertIsNone(self.service.store._conn.execute(
            'SELECT 1 FROM summary_batch_events WHERE event_id=?', (second,)).fetchone())
        self.config['memory_summary']['max_calls_per_session_hour'] = 6
        await self.service._summary_call_semaphore.acquire()
        try:
            await self.service.maybe_summarize_session(self.ctx)
            self.assertEqual(1, len(self.batches()))
        finally:
            self.service._summary_call_semaphore.release()

    async def test_unlimited_budget_releases_old_budget_deferrals(self):
        event_id = await self.event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        batch_id = await self.service.store.create_summary_batch(self.ctx.session_id, self.ctx.scope, rows)
        self.assertTrue(await self.service.store.reserve_summary_call(batch_id, max_calls=3, hourly_limit=1))
        await self.service.store.defer_summary_batch(batch_id, 'temporary', delay=0)
        self.assertFalse(await self.service.store.reserve_summary_call(batch_id, max_calls=3, hourly_limit=1))
        self.assertIsNone(await self.service.store.next_summary_batch(self.ctx.session_id))
        self.config['memory_summary']['max_calls_per_session_hour'] = 0
        provider = Provider([self.payload(event_id)])
        self.use(provider)
        self.assertTrue(await self.service.maybe_summarize_session(self.ctx))
        self.assertEqual(1, len(provider.calls))
        self.assertEqual('completed', (await self.service.store.get_summary_batch(batch_id))['state'])

    async def test_unlimited_preserves_error_cooldown_and_batch_limit(self):
        event_id = await self.event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        batch_id = await self.service.store.create_summary_batch(self.ctx.session_id, self.ctx.scope, rows)
        self.assertTrue(await self.service.store.reserve_summary_call(batch_id, max_calls=1, hourly_limit=0))
        await self.service.store.defer_summary_batch(batch_id, 'temporary', delay=600)
        await self.service.store.release_summary_budget_deferrals()
        self.assertIsNone(await self.service.store.next_summary_batch(self.ctx.session_id))
        self.assertFalse(await self.service.store.reserve_summary_call(batch_id, max_calls=1, hourly_limit=0))

    async def test_disabled_automatic_summary_leaves_quiet_originals_unassigned(self):
        await self.recovery_event()
        self.config['memory_summary'].update(enabled=False, recovery_startup_delay_seconds=0)
        self.service._background_grace_seconds = 0
        self.service._ensure_summary_recovery_dispatcher()
        await asyncio.sleep(.03)
        self.assertEqual('paused', self.service._summary_recovery_status['state'])
        self.assertEqual([], self.batches())
        await self.service.aclose()

    async def test_blank_summary_provider_uses_restored_session_provider(self):
        event_id = await self.recovery_event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        ctx, reason = self.service._summary_context_from_sources(
            'qq:FriendMessage:u-quiet', 'private', {}, rows)
        self.assertEqual('', reason)
        provider = Provider([])
        requested_sessions = []
        def current_provider(session_id):
            requested_sessions.append(session_id)
            return provider
        self.service.context = SimpleNamespace(get_using_provider=current_provider)
        attempts = await self.service._summary_provider_attempts(ctx)
        self.assertEqual(['qq:FriendMessage:u-quiet'], requested_sessions)
        self.assertEqual(1, len(attempts))
        self.assertIs(provider, attempts[0]['provider'])
        self.assertEqual('current_session', attempts[0]['source'])

    async def test_lease_schema_upgrade_preserves_queue_and_is_repeatable(self):
        event_id = await self.event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        batch_id = await self.service.store.create_summary_batch(self.ctx.session_id, self.ctx.scope, rows)
        store = self.service.store
        with store._lock:
            store._conn.execute('ALTER TABLE summary_batches DROP COLUMN lease_token')
            store._conn.execute('ALTER TABLE summary_batches DROP COLUMN lease_expires_at')
            store._conn.commit()
            store._migrate_summary_batch_retry_state_sync()
            store._migrate_summary_batch_retry_state_sync()
            self.assertEqual('ok', store._conn.execute('PRAGMA integrity_check').fetchone()[0])
            self.assertEqual([], store._conn.execute('PRAGMA foreign_key_check').fetchall())
        batch = await store.get_summary_batch(batch_id)
        self.assertEqual('pending', batch['state'])
        self.assertEqual('', batch['lease_token'])
        self.assertIsNone(batch['lease_expires_at'])
        self.assertEqual([event_id], [row['id'] for row in await store.summary_batch_rows(batch_id)])

    async def test_restart_recovers_old_batch_without_duplicate_event_ownership(self):
        event_id = await self.recovery_event()
        rows = list((await self.service.store.get_timeline_by_ids([event_id])).values())
        batch_id = await self.service.store.create_summary_batch('qq:FriendMessage:u-quiet', 'private', rows)
        await self.service.aclose()
        self.config['memory_summary']['recovery_startup_delay_seconds'] = 0
        self.service = MemoryCompanionService(
            context=None, config=self.config, plugin_root=ROOT, data_dir=Path(self.temp.name))
        self.addCleanup(self.service.close)
        self.service._background_grace_seconds = 0
        self.service._schedule_memory_embedding = lambda *args: None
        provider = Provider([self.payload(event_id)])
        self.use(provider)
        await self.service.initialize_database()
        deadline = asyncio.get_running_loop().time() + 2
        while asyncio.get_running_loop().time() < deadline:
            batch = await self.service.store.get_summary_batch(batch_id)
            if batch['state'] == 'completed':
                break
            await asyncio.sleep(.01)
        self.assertEqual('completed', batch['state'])
        self.assertEqual(1, len(provider.calls))
        self.assertEqual(1, len(self.batches()))
        self.assertEqual(1, self.service.store._conn.execute(
            'SELECT COUNT(*) FROM summary_batch_events WHERE event_id=?', (event_id,)).fetchone()[0])
        self.assertEqual([], self.service.store._conn.execute('PRAGMA foreign_key_check').fetchall())
        await self.service.aclose()
        self.assertFalse(self.service.shutdown_evidence()['summary_recovery_dispatcher']['running'])
