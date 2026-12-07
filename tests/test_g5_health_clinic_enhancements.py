from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sqlite3
import threading
import time

import pytest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

clinic_mod = importlib.import_module("astrbot_plugin_memory_companion.core.health_clinic")
models_mod = importlib.import_module("astrbot_plugin_memory_companion.core.models")
store_mod = importlib.import_module("astrbot_plugin_memory_companion.core.store")

MemoryStore = store_mod.MemoryStore
PROBE_ONEBOT_ALIAS_CONFLICT = clinic_mod.PROBE_ONEBOT_ALIAS_CONFLICT
PROBE_EMPTY_TEXT_FTS_DRIFT = clinic_mod.PROBE_EMPTY_TEXT_FTS_DRIFT
apply_health_clinic_fix = clinic_mod.apply_health_clinic_fix
preview_health_clinic_fix = clinic_mod.preview_health_clinic_fix
run_health_clinic_scan = clinic_mod.run_health_clinic_scan
json_dumps = models_mod.json_dumps
json_loads = models_mod.json_loads
utc_now = models_mod.utc_now


@pytest.mark.asyncio
async def test_probe1_diagnoses_and_losslessly_repairs_430_synthetic_astrbot_pollution(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path / "clinic_synth.db")
    store.initialize()
    try:
        sid = "default:FriendMessage:u10"
        now = utc_now()
        with store._lock:
            # 1) Normal chat row with real bot_id
            store._conn.execute(
                """
                INSERT INTO timeline(
                    id, event_type, session_id, scope, subject_id, object_id, bot_id, content,
                    occurred_at, created_at, summarized_at, metadata
                ) VALUES('t_real', 'user_message', ?, 'private', 'u10', 'u10', 'bot_real_1', '晚上一起打游戏', ?, ?, '', ?)
                """,
                (sid, now, now, json_dumps({"platform": "aiocqhttp", "bot_id": "bot_real_1", "owner_bot_id": "bot_real_1", "persona_id": "p1", "user_id": "u10"})),
            )
            # 2) Pure cron template row polluted by AstrBot 4.30 AgentWakeupEvent (bot_id='astrbot')
            store._conn.execute(
                """
                INSERT INTO timeline(
                    id, event_type, session_id, scope, subject_id, object_id, bot_id, content,
                    occurred_at, created_at, summarized_at, metadata
                ) VALUES('t_cron', 'user_message', ?, 'private', 'u10', 'u10', 'astrbot', '<system_reminder>\n# CRON JOB CONTEXT\nping', ?, ?, '', ?)
                """,
                (sid, now, now, json_dumps({"platform": "aiocqhttp", "bot_id": "astrbot", "owner_bot_id": "astrbot", "persona_id": "p1", "user_id": "u10"})),
            )
            # 3) Legacy empty/placeholder bot_id valid chat row
            store._conn.execute(
                """
                INSERT INTO timeline(
                    id, event_type, session_id, scope, subject_id, object_id, bot_id, content,
                    occurred_at, created_at, summarized_at, metadata
                ) VALUES('t_legacy', 'user_message', ?, 'private', 'u10', 'u10', '', '那我九点上线', ?, ?, '', ?)
                """,
                (sid, now, now, json_dumps({"platform": "aiocqhttp", "bot_id": "", "owner_bot_id": "", "persona_id": "p1", "user_id": "u10"})),
            )
            # 4) Persisted bot_conflict failure row
            store._conn.execute(
                """
                INSERT INTO summary_failures(session_id, scope, start_timeline_id, end_timeline_id, retry_count, last_error, metadata, created_at, updated_at)
                VALUES(?, 'private', 't_real', 't_legacy', 3, 'bot_conflict', '{}', ?, ?)
                """,
                (sid, now, now),
            )
            store._conn.commit()

        scan = await run_health_clinic_scan(store)
        probe1 = next(p for p in scan["probes"] if p["probe_id"] == PROBE_ONEBOT_ALIAS_CONFLICT)
        assert probe1["healthy"] is False
        assert probe1["affected_count"] == 1
        assert "synthetic_bot_pollution" in probe1["sample_items"][0]["conflict_kinds"]

        preview = await preview_health_clinic_fix(store, PROBE_ONEBOT_ALIAS_CONFLICT)
        assert preview["already_healthy"] is False
        assert preview["counts"]["sessions"] == 1

        res1 = await apply_health_clinic_fix(store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        assert res1["ok"] is True
        assert res1["already_healthy"] is False
        assert res1["backup"] is not None
        assert res1["details"]["cron_rows_discarded"] == 1
        assert res1["details"]["bot_rows_updated"] == 1
        assert res1["details"]["failures_cleared"] == 1

        # Verify lossless DB state: cron row preserved with checkpoint_discarded_at, legacy row normalized
        with store._lock:
            cron_row = store._conn.execute(
                "SELECT bot_id, checkpoint_discarded_at FROM timeline WHERE id='t_cron'"
            ).fetchone()
            assert cron_row is not None
            assert cron_row["checkpoint_discarded_at"] != ""

            legacy_row = store._conn.execute(
                "SELECT bot_id, metadata FROM timeline WHERE id='t_legacy'"
            ).fetchone()
            assert legacy_row["bot_id"] == "bot_real_1"
            legacy_meta = json_loads(legacy_row["metadata"], {})
            assert legacy_meta["bot_id"] == "bot_real_1"
            assert legacy_meta["owner_bot_id"] == "bot_real_1"

        # 2nd execution MUST be strictly idempotent (zero backup, zero writes)
        res2 = await apply_health_clinic_fix(store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        assert res2["ok"] is True
        assert res2["already_healthy"] is True
        assert res2["affected"] == 0
        assert res2["backup"] is None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_probe1_splits_multi_real_bot_window_without_cross_bot_merging(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "clinic_multibot.db")
    store.initialize()
    try:
        sid = "default:FriendMessage:u20"
        now = utc_now()
        with store._lock:
            for tid, bid, content in (
                ("t_a1", "bot_alpha", "旧号聊天 A1"),
                ("t_a2", "bot_alpha", "旧号聊天 A2"),
                ("t_b1", "bot_beta", "新号聊天 B1"),
                ("t_b2", "bot_beta", "新号聊天 B2"),
            ):
                store._conn.execute(
                    """
                    INSERT INTO timeline(
                        id, event_type, session_id, scope, subject_id, object_id, bot_id, content,
                        occurred_at, created_at, summarized_at, metadata
                    ) VALUES(?, 'user_message', ?, 'private', 'u20', 'u20', ?, ?, ?, ?, '', ?)
                    """,
                    (
                        tid,
                        sid,
                        bid,
                        content,
                        now,
                        now,
                        json_dumps({"platform": "aiocqhttp", "bot_id": bid, "owner_bot_id": bid, "persona_id": "p1", "user_id": "u20"}),
                    ),
                )
            store._conn.commit()

        scan = await run_health_clinic_scan(store)
        probe1 = next(p for p in scan["probes"] if p["probe_id"] == PROBE_ONEBOT_ALIAS_CONFLICT)
        assert probe1["healthy"] is False
        assert "multi_real_bot_split" in probe1["sample_items"][0]["conflict_kinds"]

        res1 = await apply_health_clinic_fix(store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        assert res1["ok"] is True
        assert res1["already_healthy"] is False
        assert res1["details"]["multi_bot_batches_created"] == 2

        # Strict privacy invariant: ZERO cross-bot bot_id rewriting!
        with store._lock:
            bot_map = {
                r["id"]: r["bot_id"]
                for r in store._conn.execute("SELECT id, bot_id FROM timeline").fetchall()
            }
            assert bot_map == {
                "t_a1": "bot_alpha",
                "t_a2": "bot_alpha",
                "t_b1": "bot_beta",
                "t_b2": "bot_beta",
            }
            batches = store._conn.execute(
                "SELECT id, state, metadata FROM summary_batches WHERE session_id = ?", (sid,)
            ).fetchall()
            assert len(batches) == 2
            batch_bots = {json_loads(b["metadata"], {})["bot_id"] for b in batches}
            assert batch_bots == {"bot_alpha", "bot_beta"}

        # Idempotent 2nd run
        res2 = await apply_health_clinic_fix(store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
        assert res2["ok"] is True
        assert res2["already_healthy"] is True
        assert res2["backup"] is None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_probe3_repairs_legacy_sqlite_lt_343_contentless_fts5_without_delete_crash(
    tmp_path: Path,
) -> None:
    """Traditional content='' FTS5 (without contentless_delete=1) forbids DELETE; clinic must rebuild safely."""
    store = MemoryStore(tmp_path / "clinic_legacy_fts.db")
    store.initialize()
    try:
        now = utc_now()
        with store._lock:
            # Replace memory_fts with SQLite < 3.43 style contentless FTS5 (no contentless_delete=1)
            store._conn.execute("DROP TABLE IF EXISTS memory_fts")
            store._conn.execute(
                "CREATE VIRTUAL TABLE memory_fts USING fts5(search_text, content='', tokenize='unicode61')"
            )
            # Insert 1 valid memory + 1 empty/punctuation-only memory
            store._conn.execute(
                """
                INSERT INTO memories(
                    id, memory_type, subject_kind, subject_id, subject_name,
                    scope, session_id, platform, visibility, lifecycle, validity_status,
                    content, evidence, owner_bot_id, source_plugin, metadata,
                    created_at, updated_at, occurred_at
                ) VALUES
                ('m_ok', 'fact', 'user', 'u1', 'u1', 'private', 's1', 'aiocqhttp', 'private', 'active', 'active', '喜欢喝拿铁', '', 'b1', 'memory_companion', '{}', ?, ?, ?),
                ('m_empty', 'fact', 'user', 'u1', 'u1', 'private', 's1', 'aiocqhttp', 'private', 'active', 'active', '   ...  ', '', 'b1', 'memory_companion', '{}', ?, ?, ?)
                """,
                (now, now, now, now, now, now),
            )
            rows = store._conn.execute("SELECT rowid, id FROM memories").fetchall()
            r_map = {r["id"]: int(r["rowid"]) for r in rows}
            # Populate FTS including orphan rowid 99999 and the empty memory rowid
            store._conn.execute("INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)", (r_map["m_ok"], "喜欢喝拿铁"))
            store._conn.execute("INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)", (r_map["m_empty"], "..."))
            store._conn.execute("INSERT INTO memory_fts(rowid, search_text) VALUES(99999, 'orphan ghost')")
            store._conn.commit()

        # Verify raw DELETE would indeed fail on this legacy FTS table
        with store._lock:
            with pytest.raises(sqlite3.OperationalError):
                store._conn.execute("DELETE FROM memory_fts WHERE rowid = 99999")

        res = await apply_health_clinic_fix(store, None, PROBE_EMPTY_TEXT_FTS_DRIFT)
        assert res["ok"] is True
        assert res["already_healthy"] is False
        assert res["details"]["empty_memories_removed"] == 1
        assert res["details"]["orphan_fts_removed"] >= 1
        assert res["details"]["fts_table_recreated"] is True

        # Post-repair scan must be 100% healthy
        scan_after = await run_health_clinic_scan(store)
        probe3 = next(p for p in scan_after["probes"] if p["probe_id"] == PROBE_EMPTY_TEXT_FTS_DRIFT)
        assert probe3["healthy"] is True
    finally:
        store.close()


@pytest.mark.asyncio
async def test_apply_health_clinic_fix_does_not_block_event_loop_on_store_lock(tmp_path: Path) -> None:
    """Holding store._lock in a worker thread must not stall the asyncio event loop during cache invalidation."""
    store = MemoryStore(tmp_path / "clinic_nonblock.db")
    store.initialize()
    try:
        sid = "default:FriendMessage:u30"
        now = utc_now()
        with store._lock:
            store._conn.execute(
                """
                INSERT INTO timeline(
                    id, event_type, session_id, scope, subject_id, object_id, bot_id, content,
                    occurred_at, created_at, summarized_at, metadata
                ) VALUES
                ('t1', 'user_message', ?, 'private', 'u30', 'u30', 'b1', '你好', ?, ?, '', ?),
                ('t2', 'user_message', ?, 'private', 'u30', 'u30', 'b1', '在吗', ?, ?, '', ?)
                """,
                (
                    sid, now, now, json_dumps({"platform": "onebot_qq", "bot_id": "b1", "owner_bot_id": "b1"}),
                    sid, now, now, json_dumps({"platform": "aiocqhttp", "bot_id": "b1", "owner_bot_id": "b1"}),
                ),
            )
            store._conn.commit()

        # Wrap _invalidate_caches_after_repair so it acquires store._lock while a thread holds it briefly
        orig_invalidate = clinic_mod._invalidate_caches_after_repair
        holder_ready = threading.Event()
        release_holder = threading.Event()

        def lock_holder():
            with store._lock:
                holder_ready.set()
                release_holder.wait(timeout=0.35)

        def slow_invalidate(s, svc, pid):
            t = threading.Thread(target=lock_holder, daemon=True)
            t.start()
            holder_ready.wait(timeout=1.0)
            try:
                with s._lock:
                    return orig_invalidate(s, svc, pid)
            finally:
                release_holder.set()
                t.join(timeout=1.0)

        max_jitter_ms = 0.0
        stop_hb = False

        async def heartbeat():
            nonlocal max_jitter_ms
            while not stop_hb:
                t0 = time.perf_counter()
                await asyncio.sleep(0.01)
                dt = (time.perf_counter() - t0 - 0.01) * 1000.0
                if dt > max_jitter_ms:
                    max_jitter_ms = dt

        clinic_mod._invalidate_caches_after_repair = slow_invalidate
        try:
            hb_task = asyncio.create_task(heartbeat())
            try:
                res = await apply_health_clinic_fix(store, None, PROBE_ONEBOT_ALIAS_CONFLICT)
                assert res["ok"] is True
            finally:
                stop_hb = True
                await hb_task
        finally:
            clinic_mod._invalidate_caches_after_repair = orig_invalidate

        # 350ms lock hold ran off-loop; event loop jitter must remain tiny (< 100ms, never ~350ms)
        assert max_jitter_ms < 100.0, f"Event loop blocked! max_jitter_ms={max_jitter_ms:.1f}ms"
    finally:
        store.close()
