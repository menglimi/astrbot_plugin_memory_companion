# -*- coding: utf-8 -*-
"""Regression tests for ScopeEnvelope reuse in visibility/vector/retrieval hot paths
and Win32 explicit sqlite_mmap_size_mb override preservation.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import (
    retrieval as retrieval_mod,
    scope_envelope as env_mod,
    store as store_mod,
    vector_search as vs_mod,
    visibility as vis_mod,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.performance_tuning import (
    SQLITE_SENTINELS,
    build_performance_config_updates,
    detect_host_hardware,
    resolve_performance_plan,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.scope_envelope import (
    ScopeEnvelope,
    extract_specific_bot_ids,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector
from astrbot_plugin_memory_companion.core.vector_search import (
    prewarm_vector_corpus_sync,
    search_embeddings_sync,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


class _CustomMapping(Mapping):
    def __init__(self, data: dict) -> None:
        self._data = dict(data)

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


def _make_memory(
    mem_id: str,
    *,
    scope: str = "private",
    platform: str = "aiocqhttp",
    session_id: str = "onebot_qq:FriendMessage:u1",
    group_id: str = "",
    owner_bot_id: str = "bot_a",
    subject_kind: str = "user",
    subject_id: str = "u1",
    object_kind: str = "bot",
    object_id: str = "bot_a",
    visibility: str = "private_pair",
    lifecycle: str = "stable_memory",
    review_status: str = "auto",
    sensitivity: str = "private",
    memory_type: str = "fact",
    subject_person_id: str = "",
    identity_assurance: str = "",
    metadata: dict | None = None,
    content: str = "sample fact",
) -> MemoryRecord:
    meta = {"owner_bot_id": owner_bot_id, "persona_id": "p1"} if owner_bot_id else {"persona_id": "p1"}
    if metadata is not None:
        meta = dict(metadata)
    return MemoryRecord(
        id=mem_id,
        memory_type=memory_type,
        scope=scope,
        platform=platform,
        session_id=session_id,
        group_id=group_id,
        owner_bot_id=owner_bot_id,
        subject=EntityRef(kind=subject_kind, id=subject_id, name=subject_id),
        object=EntityRef(kind=object_kind, id=object_id, name=object_id),
        lifecycle=lifecycle,
        review_status=review_status,
        visibility=visibility,
        sensitivity=sensitivity,
        subject_person_id=subject_person_id,
        identity_assurance=identity_assurance,
        content=content,
        metadata=meta,
        created_at="2026-12-01T10:00:00+00:00",
        updated_at="2026-12-01T10:00:00+00:00",
        occurred_at="2026-12-01T10:00:00+00:00",
    )


class VisibilityEnvelopeReuseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_scope_envelope_factories_match_post_init_across_input_types(self) -> None:
        person_id = "person_" + "a" * 24
        rec = _make_memory(
            "m-types",
            platform="  OneBot_QQ  ",
            owner_bot_id="  bot_a ",
            metadata={"persona_id": " p1 ", "bot_id": "bot_a", "strict_session_only": True},
            subject_person_id=person_id,
            identity_assurance="explicit_linked",
        )
        env_direct = ScopeEnvelope.from_record(rec)
        env_pair, strict_ids = ScopeEnvelope.from_record_with_bot_ids(rec)
        self.assertEqual(env_direct, env_pair)
        self.assertEqual(extract_specific_bot_ids(rec), strict_ids)
        # Re-running through __post_init__ must produce an identical ScopeEnvelope.
        env_rebuilt = ScopeEnvelope(
            owner_bot_id=env_direct.owner_bot_id,
            persona_id=env_direct.persona_id,
            scope=env_direct.scope,
            platform_family=env_direct.platform_family,
            group_id=env_direct.group_id,
            session_id=env_direct.session_id,
            strict_session_only=env_direct.strict_session_only,
            visibility_ceiling=env_direct.visibility_ceiling,
            has_attribution_conflict=env_direct.has_attribution_conflict,
            platform=env_direct.platform,
            user_id=env_direct.user_id,
        )
        self.assertEqual(env_rebuilt, env_direct)

        # Metadata-only bot_id: ScopeEnvelope.from_record attributes owner_bot_id while
        # strict extract_specific_bot_ids stays empty (must not conflate the two).
        meta_only = _make_memory(
            "m-meta-bot",
            owner_bot_id="",
            object_kind="user",
            object_id="u2",
            metadata={"bot_id": "bot_meta_only", "persona_id": "p1"},
        )
        env_meta, strict_meta = ScopeEnvelope.from_record_with_bot_ids(meta_only)
        self.assertEqual("bot_meta_only", env_meta.owner_bot_id)
        self.assertEqual(frozenset(), strict_meta)
        self.assertEqual(ScopeEnvelope.from_record(meta_only), env_meta)

        # Dict, custom Mapping, and sqlite3.Row must all resolve identically.
        row_dict = {
            "scope": "group",
            "platform": "aiocqhttp",
            "group_id": "g1",
            "session_id": "onebot_qq:GroupMessage:g1",
            "visibility": "group_public",
            "owner_bot_id": "bot_a",
            "subject_kind": "user",
            "subject_id": "u1",
            "metadata": '{"persona_id": "p1"}',
        }
        env_dict = ScopeEnvelope.from_record(row_dict)
        env_mapping = ScopeEnvelope.from_record(_CustomMapping(row_dict))
        conn = sqlite3.connect(":memory:")
        try:
            conn.row_factory = sqlite3.Row
            sql_row = conn.execute(
                "SELECT ? AS scope, ? AS platform, ? AS group_id, ? AS session_id, "
                "? AS visibility, ? AS owner_bot_id, ? AS subject_kind, ? AS subject_id, ? AS metadata",
                (
                    row_dict["scope"],
                    row_dict["platform"],
                    row_dict["group_id"],
                    row_dict["session_id"],
                    row_dict["visibility"],
                    row_dict["owner_bot_id"],
                    row_dict["subject_kind"],
                    row_dict["subject_id"],
                    row_dict["metadata"],
                ),
            ).fetchone()
            env_sql = ScopeEnvelope.from_row(sql_row)
        finally:
            conn.close()
        self.assertEqual(env_dict, env_mapping)
        self.assertEqual(env_dict, env_sql)
        self.assertEqual("qq", env_sql.platform_family)
        self.assertEqual("bot_a", env_sql.owner_bot_id)
        self.assertEqual("p1", env_sql.persona_id)

    def test_is_visible_equivalence_matrix_with_precomputed_envelopes(self) -> None:
        person_a = "person_" + "1" * 24
        person_b = "person_" + "2" * 24
        contexts = [
            SessionContext(
                session_id="onebot_qq:FriendMessage:u1",
                scope="private",
                platform="aiocqhttp",
                user_id="u1",
                bot_id="bot_a",
                persona_id="p1",
                subject_person_id=person_a,
                identity_assurance="explicit_linked",
            ),
            SessionContext(
                session_id="onebot_qq:FriendMessage:u2",
                scope="private",
                platform="feishu",
                user_id="u2",
                bot_id="bot_a",
                persona_id="p1",
                subject_person_id=person_a,
                identity_assurance="explicit_linked",
            ),
            SessionContext(
                session_id="onebot_qq:GroupMessage:g1",
                scope="group",
                platform="qq",
                user_id="u1",
                group_id="g1",
                bot_id="bot_a",
                persona_id="p1",
            ),
            SessionContext(
                session_id="onebot_qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                bot_id="bot_b",
                persona_id="p2",
                strict_session_only=True,
            ),
            SessionContext(
                session_id="onebot_qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                bot_id="",
                persona_id="",
            ),
        ]
        memories = [
            _make_memory("m1", visibility="private_pair"),
            _make_memory("m2", visibility="private_pair", subject_person_id=person_a, identity_assurance="explicit_linked"),
            _make_memory("m3", visibility="private_pair", subject_person_id=person_b, identity_assurance="explicit_linked"),
            _make_memory("m4", scope="group", group_id="g1", session_id="onebot_qq:GroupMessage:g1", visibility="group_public"),
            _make_memory("m5", scope="group", group_id="g2", session_id="onebot_qq:GroupMessage:g2", visibility="group_public", subject_id="u9"),
            _make_memory("m6", visibility="bot_self", subject_kind="bot", subject_id="bot_a", object_kind="user", object_id="u1"),
            _make_memory("m7", visibility="bot_self", scope="group", group_id="g1", session_id="onebot_qq:GroupMessage:g1", subject_kind="bot", subject_id="bot_a", object_kind="topic", object_id="t1", sensitivity="public"),
            _make_memory("m8", visibility="shareable", owner_bot_id="bot_a"),
            _make_memory("m9", visibility="shareable", owner_bot_id="", object_kind="topic", object_id="t1", metadata={}),
            _make_memory("m10", visibility="internal"),
            _make_memory("m11", lifecycle="archived"),
            _make_memory("m12", review_status="pending"),
            _make_memory("m13", lifecycle="raw_event"),
            # Attribution conflict: column vs metadata bot_id disagree
            _make_memory("m14", owner_bot_id="bot_a", metadata={"owner_bot_id": "bot_b", "persona_id": "p1"}),
            # Metadata-only bot_id (strict_bot_ids is empty while from_record.owner_bot_id is non-empty)
            _make_memory("m15", owner_bot_id="", object_kind="user", object_id="u1", metadata={"bot_id": "bot_a", "persona_id": "p1"}),
            # Legacy together_companion memory
            _make_memory("m16", session_id="together_companion:u1", visibility="private_pair", metadata={"bot_id": "bot_a", "owner_bot_id": "bot_a", "persona_id": "p1"}),
        ]

        policies = [
            VisibilityPolicy(),
            VisibilityPolicy(allow_group_public_in_private=True, allow_self_timeline_everywhere=False),
            VisibilityPolicy(hide_pending_review=False, include_raw_events=False),
            VisibilityPolicy(admin_read_all=True),
        ]

        for policy in policies:
            for ctx in contexts:
                ctx_env = ScopeEnvelope.from_context(ctx)
                for mem in memories:
                    rec_env, bot_ids = ScopeEnvelope.from_record_with_bot_ids(mem)
                    expected = policy.is_visible(mem, ctx)
                    actual_ctx_only = policy.is_visible(mem, ctx, ctx_env=ctx_env)
                    actual_full = policy.is_visible(
                        mem,
                        ctx,
                        ctx_env=ctx_env,
                        record_env=rec_env,
                        specific_bot_ids=bot_ids,
                    )
                    self.assertEqual(expected, actual_ctx_only, f"ctx_env mismatch on {mem.id}")
                    self.assertEqual(expected, actual_full, f"full precomp mismatch on {mem.id}")

    def test_is_visible_eliminates_duplicate_envelope_builds(self) -> None:
        policy = VisibilityPolicy()
        ctx = SessionContext(
            session_id="onebot_qq:FriendMessage:u1",
            scope="private",
            platform="aiocqhttp",
            user_id="u1",
            bot_id="bot_a",
            persona_id="p1",
        )
        memories = [_make_memory(f"m-{i}") for i in range(50)]

        # Even without caller precomputation, each is_visible parses the record and context once (not 3x).
        with (
            patch.object(
                ScopeEnvelope, "from_record_with_bot_ids", wraps=ScopeEnvelope.from_record_with_bot_ids
            ) as spy_rec,
            patch.object(ScopeEnvelope, "from_context", wraps=ScopeEnvelope.from_context) as spy_ctx,
            patch.object(vis_mod, "extract_specific_bot_ids", wraps=vis_mod.extract_specific_bot_ids) as spy_bots,
        ):
            for mem in memories:
                self.assertEqual((True, "same_private_session"), policy.is_visible(mem, ctx))
            self.assertEqual(50, spy_rec.call_count)
            self.assertEqual(50, spy_ctx.call_count)
            self.assertEqual(0, spy_bots.call_count)

        # With precomputed ctx_env (as in retrieval loops), from_context runs exactly once.
        with (
            patch.object(
                ScopeEnvelope, "from_record_with_bot_ids", wraps=ScopeEnvelope.from_record_with_bot_ids
            ) as spy_rec,
            patch.object(ScopeEnvelope, "from_context", wraps=ScopeEnvelope.from_context) as spy_ctx,
        ):
            ctx_env = ScopeEnvelope.from_context(ctx)
            for mem in memories:
                self.assertEqual((True, "same_private_session"), policy.is_visible(mem, ctx, ctx_env=ctx_env))
            self.assertEqual(50, spy_rec.call_count)
            self.assertEqual(1, spy_ctx.call_count)

    async def test_vector_corpus_caches_record_envelope_and_invalidates_on_delta(self) -> None:
        store = MemoryStore(self.tmp_dir / "vec_env.db")
        store.initialize()
        try:
            m_a = _make_memory("m-a", session_id="onebot_qq:FriendMessage:u1", subject_id="u1", content="alpha fact").ensure_defaults()
            m_b = _make_memory("m-b", session_id="onebot_qq:FriendMessage:u2", subject_id="u2", content="beta fact").ensure_defaults()
            m_other_bot = _make_memory("m-c", owner_bot_id="bot_b", object_id="bot_b", metadata={"owner_bot_id": "bot_b", "persona_id": "p1"}, content="other bot").ensure_defaults()
            with store._lock, store._conn:
                for rec, vec in ((m_a, [1.0, 0.0]), (m_b, [1.0, 0.0]), (m_other_bot, [1.0, 0.0])):
                    store._insert_memory_sync(rec, _commit=False)
                    store._conn.execute(
                        "INSERT OR REPLACE INTO memory_embeddings"
                        "(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (
                            rec.id,
                            "emb",
                            memory_embedding_text_hash(rec),
                            len(vec),
                            _pack_embedding_vector(vec),
                            rec.created_at,
                            rec.updated_at,
                        ),
                    )

            warm = prewarm_vector_corpus_sync(store, provider_id="emb", dimension=2)
            self.assertTrue(warm["warmed"])
            corpus = next(iter(store._vector_corpus_cache.values()))
            self.assertEqual(3, len(corpus.entries))

            policy = VisibilityPolicy()
            engine = RetrievalEngine(store=store, policy=policy)
            ctx_u1 = SessionContext(
                session_id="onebot_qq:FriendMessage:u1",
                scope="private",
                platform="aiocqhttp",
                user_id="u1",
                bot_id="bot_a",
                persona_id="p1",
            )
            ctx_u2 = SessionContext(
                session_id="onebot_qq:FriendMessage:u2",
                scope="private",
                platform="aiocqhttp",
                user_id="u2",
                bot_id="bot_a",
                persona_id="p1",
            )
            acl = engine._empty_acl_state()
            rev = await store.memory_revision()
            now_ts = datetime.now(timezone.utc).timestamp()

            def _make_eligible(ctx: SessionContext):
                c_env = ScopeEnvelope.from_context(ctx)

                def _el(memory: MemoryRecord, *, record_env=None, specific_bot_ids=None) -> bool:
                    vis, blk = engine._search_visibility_reason(
                        memory,
                        ctx,
                        acl,
                        ctx_env=c_env,
                        record_env=record_env,
                        specific_bot_ids=specific_bot_ids,
                    )
                    return bool(vis and not blk)

                _el._accepts_precomputed_envelope = True  # type: ignore[attr-defined]
                return _el

            # First selection miss populates CorpusEntry.record_env & specific_bot_ids once per row
            # (3 corpus entries) plus 1 post-materialization check on the winning row ("m-a").
            with patch.object(
                ScopeEnvelope, "from_record_with_bot_ids", wraps=ScopeEnvelope.from_record_with_bot_ids
            ) as spy_rec:
                res1, _scores1, _diag1 = search_embeddings_sync(
                    store,
                    provider_id="emb",
                    query=[1.0, 0.0],
                    expected_revision=rev,
                    authorization_key=("u1", "bot_a", "p1"),
                    eligible=_make_eligible(ctx_u1),
                    include_pending=False,
                    top_k=5,
                    threshold=0.0,
                    batch_size=256,
                    max_text_chars=1200,
                    cancelled=threading.Event(),
                    selection_time=now_ts,
                )
                self.assertEqual(["m-a"], [m.id for m in res1])
                self.assertEqual(4, spy_rec.call_count)

            # Second selection miss (different user authorization_key) reuses all 3 cached corpus
            # entry envelopes (0 corpus rebuilds + 1 post-materialization check on winning "m-b").
            with patch.object(
                ScopeEnvelope, "from_record_with_bot_ids", wraps=ScopeEnvelope.from_record_with_bot_ids
            ) as spy_rec:
                res2, _scores2, _diag2 = search_embeddings_sync(
                    store,
                    provider_id="emb",
                    query=[1.0, 0.0],
                    expected_revision=rev,
                    authorization_key=("u2", "bot_a", "p1"),
                    eligible=_make_eligible(ctx_u2),
                    include_pending=False,
                    top_k=5,
                    threshold=0.0,
                    batch_size=256,
                    max_text_chars=1200,
                    cancelled=threading.Event(),
                    selection_time=now_ts,
                )
                self.assertEqual(["m-b"], [m.id for m in res2])
                self.assertEqual(1, spy_rec.call_count)

            # Mutating m-a to internal via store delta sync must invalidate its cached entry immediately.
            with store._lock, store._conn:
                store._conn.execute("UPDATE memories SET visibility='internal' WHERE id=?", ("m-a",))
            rev2 = await store.memory_revision()
            res3, _scores3, _diag3 = search_embeddings_sync(
                store,
                provider_id="emb",
                query=[1.0, 0.0],
                expected_revision=rev2,
                authorization_key=("u1", "bot_a", "p1"),
                eligible=_make_eligible(ctx_u1),
                include_pending=False,
                top_k=5,
                threshold=0.0,
                batch_size=256,
                max_text_chars=1200,
                cancelled=threading.Event(),
                selection_time=now_ts,
            )
            self.assertEqual([], [m.id for m in res3])
        finally:
            store.close()

    async def test_retrieval_filter_and_rank_precompute_context_envelope_once(self) -> None:
        store = MemoryStore(self.tmp_dir / "ret_env.db")
        store.initialize()
        try:
            policy = VisibilityPolicy()
            engine = RetrievalEngine(store=store, policy=policy)
            ctx = SessionContext(
                session_id="onebot_qq:FriendMessage:u1",
                scope="private",
                platform="aiocqhttp",
                user_id="u1",
                bot_id="bot_a",
                persona_id="p1",
            )
            candidates = [_make_memory(f"cand-{i}", content=f"coffee note {i}").ensure_defaults() for i in range(30)]
            candidates.append(
                _make_memory(
                    "cand-other-bot",
                    owner_bot_id="bot_b",
                    object_id="bot_b",
                    metadata={"owner_bot_id": "bot_b", "persona_id": "p1"},
                ).ensure_defaults()
            )

            with patch.object(ScopeEnvelope, "from_context", wraps=ScopeEnvelope.from_context) as spy_ctx:
                vis, blocked = await engine.filter_visible_candidates(candidates, ctx)
                self.assertEqual(30, len(vis))
                self.assertEqual(1, len(blocked))
                self.assertEqual("other_bot_owner", blocked[0]["reason"])
                self.assertEqual(1, spy_ctx.call_count)

            with patch.object(ScopeEnvelope, "from_context", wraps=ScopeEnvelope.from_context) as spy_ctx:
                results, _blocked_rank, _info = engine._rank_candidates_sync(
                    "coffee",
                    ctx,
                    ["coffee"],
                    [],
                    candidates,
                    [],
                    [],
                    [],
                    [],
                    [],
                    {},
                    engine._empty_acl_state(),
                    None,
                    True,
                )
                self.assertGreater(len(results), 0)
                self.assertEqual(1, spy_ctx.call_count)
        finally:
            store.close()


class Win32ExplicitMmapOverrideTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_win32_explicit_mmap_matching_tier_default_stays_in_overrides_and_applies(self) -> None:
        cases = [
            ("turbo", 16384, 8, 512),
            ("turbo", 32768, 16, 1024),
            ("balanced", 16384, 8, 256),
        ]
        for profile, ram_mb, cpus, expected_mb in cases:
            with self.subTest(profile=profile, ram_mb=ram_mb, expected_mb=expected_mb):
                hw = detect_host_hardware(host_memory_mb=ram_mb, cpu_count=cpus, is_32bit=False)
                plan_default = resolve_performance_plan(
                    {"performance": {"profile": profile}},
                    hardware=hw,
                )
                self.assertEqual(expected_mb, plan_default.tier_defaults["performance.sqlite_mmap_size_mb"])
                self.assertNotIn("performance.sqlite_mmap_size_mb", plan_default.overrides)

                plan_explicit = resolve_performance_plan(
                    {"performance": {"profile": profile, "sqlite_mmap_size_mb": expected_mb}},
                    hardware=hw,
                )
                self.assertEqual(expected_mb, plan_explicit.sqlite_mmap_size_mb)
                self.assertEqual(expected_mb, plan_explicit.overrides.get("performance.sqlite_mmap_size_mb"))

                with patch.object(store_mod.sys, "platform", "win32"):
                    db_default = MemoryStore(
                        self.tmp_dir / f"def_{profile}_{ram_mb}.db",
                        performance_plan=plan_default,
                    )
                    db_default.initialize()
                    try:
                        self.assertEqual(0, db_default._conn.execute("PRAGMA mmap_size").fetchone()[0])
                    finally:
                        db_default.close()

                    db_explicit = MemoryStore(
                        self.tmp_dir / f"exp_{profile}_{ram_mb}.db",
                        performance_plan=plan_explicit,
                    )
                    db_explicit.initialize()
                    try:
                        expected_bytes = expected_mb * 1024 * 1024
                        self.assertEqual(expected_bytes, db_explicit._conn.execute("PRAGMA mmap_size").fetchone()[0])
                        rconn, _ = db_explicit._read_connection_for_bundle()
                        self.assertEqual(expected_bytes, rconn.execute("PRAGMA mmap_size").fetchone()[0])
                        pconn = db_explicit._acquire_pooled_read_conn_sync()
                        try:
                            self.assertEqual(expected_bytes, pconn.execute("PRAGMA mmap_size").fetchone()[0])
                        finally:
                            db_explicit._release_pooled_read_conn_sync(pconn)

                        report = db_explicit.apply_performance_plan(plan_explicit)
                        self.assertEqual(expected_mb, report["mmap_size_mb"])

                        report_back = db_explicit.apply_performance_plan(plan_default)
                        self.assertEqual(0, report_back["mmap_size_mb"])
                        self.assertEqual(0, db_explicit._conn.execute("PRAGMA mmap_size").fetchone()[0])
                    finally:
                        db_explicit.close()

    def test_build_performance_config_updates_preserves_and_resets_explicit_mmap_equal_to_tier(self) -> None:
        hw_16g = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        updated, plan = build_performance_config_updates(
            {},
            profile="turbo",
            overrides={"performance.sqlite_mmap_size_mb": 512},
            hardware=hw_16g,
        )
        self.assertEqual(512, updated["performance"]["sqlite_mmap_size_mb"])
        self.assertEqual(512, plan.overrides.get("performance.sqlite_mmap_size_mb"))
        self.assertEqual(512, plan.sqlite_mmap_size_mb)

        # Re-resolving persisted config keeps explicit mmap active.
        reloaded = resolve_performance_plan(updated, hardware=hw_16g)
        self.assertEqual(512, reloaded.overrides.get("performance.sqlite_mmap_size_mb"))

        # Saving another unrelated override with preserve_overrides=True keeps explicit mmap intact.
        updated2, plan2 = build_performance_config_updates(
            updated,
            overrides={"performance.sqlite_cache_size_mb": 32},
            preserve_overrides=True,
            hardware=hw_16g,
        )
        self.assertEqual(512, updated2["performance"]["sqlite_mmap_size_mb"])
        self.assertEqual(512, plan2.overrides.get("performance.sqlite_mmap_size_mb"))
        self.assertEqual(32, plan2.overrides.get("performance.sqlite_cache_size_mb"))

        # Resetting via sentinel (-1) or None clears the override and restores Win32 default 0.
        updated_reset, plan_reset = build_performance_config_updates(
            updated2,
            overrides={"performance.sqlite_mmap_size_mb": -1},
            preserve_overrides=True,
            hardware=hw_16g,
        )
        self.assertEqual(
            SQLITE_SENTINELS["performance.sqlite_mmap_size_mb"],
            updated_reset["performance"]["sqlite_mmap_size_mb"],
        )
        self.assertNotIn("performance.sqlite_mmap_size_mb", plan_reset.overrides)
        with patch.object(store_mod.sys, "platform", "win32"):
            store = MemoryStore(self.tmp_dir / "reset_mmap.db", performance_plan=plan_reset)
            store.initialize()
            try:
                self.assertEqual(0, store._conn.execute("PRAGMA mmap_size").fetchone()[0])
            finally:
                store.close()

        # Eco tier with explicit 0 does not create a spurious override.
        plan_eco_zero = resolve_performance_plan(
            {"performance": {"profile": "eco", "sqlite_mmap_size_mb": 0}},
            hardware=hw_16g,
        )
        self.assertEqual(0, plan_eco_zero.sqlite_mmap_size_mb)
        self.assertNotIn("performance.sqlite_mmap_size_mb", plan_eco_zero.overrides)


if __name__ == "__main__":
    unittest.main()
