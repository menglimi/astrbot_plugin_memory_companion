from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

bootstrap_package()

identity_mod = importlib.import_module("astrbot_plugin_memory_companion.core.identity")
models_mod = importlib.import_module("astrbot_plugin_memory_companion.core.models")
person_card_mod = importlib.import_module("astrbot_plugin_memory_companion.core.person_card")
scope_mod = importlib.import_module("astrbot_plugin_memory_companion.core.scope_envelope")
store_mod = importlib.import_module("astrbot_plugin_memory_companion.core.store")

MemoryStore = store_mod.MemoryStore
EntityRef = models_mod.EntityRef
ScopeEnvelope = scope_mod.ScopeEnvelope
build_person_card = person_card_mod.build_person_card
render_person_card = person_card_mod.render_person_card
json_dumps = models_mod.json_dumps
utc_now = models_mod.utc_now


def _enable_alias_map(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mapping: dict[str, str], enabled: bool = True) -> None:
    cfg_path = tmp_path / "plugin_config.json"
    alias_path = tmp_path / "identity_alias.json"
    cfg_path.write_text(
        json.dumps({"identity": {"merge_platform_accounts": enabled}}, ensure_ascii=False),
        encoding="utf-8",
    )
    alias_path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(identity_mod, "_identity_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(identity_mod, "_identity_alias_path", lambda: str(alias_path))
    identity_mod.clear_identity_cache()


def _insert_memory(
    store: MemoryStore,
    *,
    mid: str,
    subject_id: str,
    platform: str,
    owner_bot_id: str,
    session_id: str,
    occurred_at: str,
    content: str,
    persona_id: str = "persona_a",
    scope: str = "private",
    visibility: str = "private_pair",
    group_id: str = "",
) -> None:
    with store._lock:
        store._conn.execute(
            """
            INSERT INTO memories(
                id, memory_type, scope, visibility, sayability, reality_level,
                content, subject_kind, subject_id, subject_name, subject_role,
                object_kind, object_id, object_name, object_role,
                session_id, group_id, platform, owner_bot_id,
                source_plugin, lifecycle, review_status, occurred_at, created_at, updated_at, metadata
            ) VALUES (
                ?, 'episodic', ?, ?, 'direct', 'observed',
                ?, 'user', ?, '用户甲', 'speaker',
                'bot', ?, '助手', 'listener',
                ?, ?, ?, ?,
                'astrbot_plugin_memory_companion', 'stable_memory', 'auto', ?, ?, ?, ?
            )
            """,
            (
                mid,
                scope,
                visibility,
                content,
                subject_id,
                owner_bot_id,
                session_id,
                group_id,
                platform,
                owner_bot_id,
                occurred_at,
                occurred_at,
                occurred_at,
                json_dumps({"persona_id": persona_id, "owner_bot_id": owner_bot_id}),
            ),
        )
        store._conn.commit()


def test_identity_alias_group_respects_merge_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable_alias_map(monkeypatch, tmp_path, {"tg_200": "qq_100", "feishu_300": "qq_100"}, enabled=False)
    assert identity_mod.identity_alias_group("tg_200") == ("tg_200", ("tg_200",))

    _enable_alias_map(monkeypatch, tmp_path, {"tg_200": "qq_100", "feishu_300": "qq_100"}, enabled=True)
    canon, group = identity_mod.identity_alias_group("tg_200")
    assert canon == "qq_100"
    assert set(group) == {"tg_200", "qq_100", "feishu_300"}
    # Reverse lookup from canonical ID also returns the full confirmed group!
    canon2, group2 = identity_mod.identity_alias_group("qq_100")
    assert canon2 == "qq_100"
    assert set(group2) == {"tg_200", "qq_100", "feishu_300"}


@pytest.mark.asyncio
async def test_private_snapshot_weight_and_earliest_first_seen_survive_qq_to_telegram_migration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_alias_map(monkeypatch, tmp_path, {"tg_200": "qq_100"}, enabled=True)
    store = MemoryStore(tmp_path / "issue_308.db")
    store.initialize()
    now = utc_now()

    with store._lock:
        # QQ main identity + persona-scoped relation + strong manual weight (100)
        store._conn.execute(
            """
            INSERT INTO identities(
                id, platform, entity_kind, entity_id, display_name, aliases, profile,
                confidence, created_at, updated_at
            ) VALUES ('id_qq_100', 'aiocqhttp', 'user', 'qq_100', '用户甲', ?, ?, 0.95, ?, ?)
            """,
            (
                json_dumps(["甲甲"]),
                json_dumps({"relation_label": "恋人", "relation_address": "阿甲", "city": "上海"}),
                now,
                now,
            ),
        )
        store._conn.execute(
            """
            INSERT INTO identity_relations(
                platform, entity_kind, entity_id, owner_bot_id, persona_id, scope, group_id,
                relation_label, relation_address, relation_note, relation_source, relation_seen_at, updated_at
            ) VALUES ('aiocqhttp', 'user', 'qq_100', 'qq_bot_1', 'persona_a', 'private', '', '恋人', '阿甲', '最亲近的人', 'user', ?, ?)
            """,
            (now, now),
        )
        store._conn.execute(
            """
            INSERT INTO person_weights(
                bot_id, user_id, platform, weight, correction, source, components, updated_at
            ) VALUES ('qq_bot_1', 'qq_100', 'qq', 100, 0, 'manual', ?, ?)
            """,
            (json_dumps({"base": 85, "memory_count": 48}), now),
        )
        # Telegram new empty shell identity + low auto weight
        store._conn.execute(
            """
            INSERT INTO identities(
                id, platform, entity_kind, entity_id, display_name, aliases, profile,
                confidence, created_at, updated_at
            ) VALUES ('id_tg_200', 'telegram', 'user', 'tg_200', '', '[]', '{}', 0.2, ?, ?)
            """,
            (now, now),
        )
        store._conn.commit()

    # Old QQ memory from 2025-06-10 + new Telegram migration memory on 2026-12-08
    _insert_memory(
        store,
        mid="m_qq_old",
        subject_id="qq_100",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_1",
        session_id="aiocqhttp:FriendMessage:qq_100",
        occurred_at="2025-06-10T09:00:00+00:00",
        content="第一次在 QQ 聊天认识彼此",
        persona_id="persona_a",
    )
    _insert_memory(
        store,
        mid="m_tg_new",
        subject_id="tg_200",
        platform="telegram",
        owner_bot_id="tg_bot_main",
        session_id="telegram:FriendMessage:tg_200",
        occurred_at="2026-12-08T12:00:00+00:00",
        content="搬家到 Telegram 继续聊天",
        persona_id="persona_a",
    )

    tg_env = ScopeEnvelope.from_fields(
        owner_bot_id="tg_bot_main",
        persona_id="persona_a",
        scope="private",
        platform="telegram",
        session_id="telegram:FriendMessage:tg_200",
        user_id="tg_200",
    )

    # 1) _person_snapshot_sync enriches identity + computes earliest_first_seen across QQ & TG
    snap = await store.person_snapshot(
        user_id="tg_200",
        platform="telegram",
        bot_id="tg_bot_main",
        limit=16,
        scope="private",
        persona_id="persona_a",
        session_id="telegram:FriendMessage:tg_200",
        envelope=tg_env,
    )
    assert snap["identity"] is not None
    assert snap["identity"]["display_name"] == "用户甲"
    assert snap["earliest_first_seen"] == "2025-06-10"

    # 2) identity_relation falls back across confirmed aliases in private chat (same persona!)
    rel = await store.identity_relation(
        platform="telegram",
        entity=EntityRef(kind="user", id="tg_200", name=""),
        envelope=tg_env,
    )
    assert rel.get("relation_label") == "恋人"
    assert rel.get("relation_address") == "阿甲"

    # 3) person_weight carries confirmed QQ weight (100) into Telegram instead of downgrading
    w = await store.person_weight(
        user_id="tg_200",
        platform="telegram",
        bot_id="tg_bot_main",
        persona_id="persona_a",
    )
    assert w["weight"] == 100

    # 4) build_person_card renders earliest acquaintance date (2025-06-10), NOT migration date (2026-12-08)!
    card = build_person_card(
        user_id="tg_200",
        user_name="",
        platform="telegram",
        bot_id="tg_bot_main",
        scope="private",
        envelope=tg_env,
        identity=snap["identity"],
        memories=snap["memories"],
        preferred_address=rel.get("relation_address", ""),
        relationship_label=rel.get("relation_label", ""),
        memory_total=snap["total"],
        earliest_first_seen=snap["earliest_first_seen"],
    )
    assert card["first_seen"] == "2025-06-10"
    rendered = render_person_card(card)
    assert "第一次说话 2025-06-10" in rendered
    assert "第一次说话 2026-12-08" not in rendered

    # 5) Group chat NEVER leaks cross-platform private relation or earliest private first_seen!
    grp_env = ScopeEnvelope.from_fields(
        owner_bot_id="tg_bot_main",
        persona_id="persona_a",
        scope="group",
        platform="telegram",
        group_id="g_pub",
        session_id="telegram:GroupMessage:g_pub",
        user_id="tg_200",
    )
    grp_rel = await store.identity_relation(
        platform="telegram",
        entity=EntityRef(kind="user", id="tg_200", name="路人甲"),
        envelope=grp_env,
    )
    assert grp_rel == {}
    grp_card = build_person_card(
        user_id="tg_200",
        user_name="路人甲",
        platform="telegram",
        bot_id="tg_bot_main",
        scope="group",
        envelope=grp_env,
        identity=snap["identity"],
        memories=[],
        earliest_first_seen="2025-06-10",
    )
    assert grp_card["first_seen"] == ""

    # 6) Also verify auto-weight row carry-over without manual override (separate alias pair)
    _enable_alias_map(monkeypatch, tmp_path, {"tg_201": "qq_101"}, enabled=True)
    with store._lock:
        store._conn.execute(
            """
            INSERT INTO person_weights(
                bot_id, user_id, platform, weight, correction, source, components, updated_at
            ) VALUES ('tg_bot_main', 'qq_101', 'qq', 85, 0, 'auto', ?, ?)
            """,
            (json_dumps({"base": 85, "memory_count": 48}), now),
        )
        store._conn.commit()
    w_auto = await store.person_weight(
        user_id="tg_201",
        platform="telegram",
        bot_id="tg_bot_main",
        persona_id="other_persona",
    )
    assert w_auto["weight"] == 85
    store.close()


@pytest.mark.asyncio
async def test_revocable_private_card_link_and_earliest_first_seen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_alias_map(monkeypatch, tmp_path, {"tg_old": "qq_main"}, enabled=True)
    store = MemoryStore(tmp_path / "card_link.db")
    store.initialize()
    now = utc_now()
    with store._lock:
        store._conn.execute(
            """
            INSERT INTO identities(id, platform, entity_kind, entity_id, display_name, aliases, profile, confidence, created_at, updated_at)
            VALUES ('src_id', 'telegram', 'user', 'tg_old', '', '[]', '{}', 0.3, ?, ?),
                   ('dst_id', 'aiocqhttp', 'user', 'qq_main', '主号昵称', '[]', ?, 0.9, ?, ?)
            """,
            (now, now, json_dumps({"relation_label": "挚友", "relation_address": "阿明"}), now, now),
        )
        store._conn.execute(
            """
            INSERT INTO person_weights(bot_id, user_id, platform, weight, correction, source, components, updated_at)
            VALUES ('bot_shared', 'qq_main', 'qq', 92, 0, 'auto', ?, ?)
            """,
            (json_dumps({"base": 92, "memory_count": 20}), now),
        )
        store._conn.commit()
    _insert_memory(
        store,
        mid="m_main_early",
        subject_id="qq_main",
        platform="aiocqhttp",
        owner_bot_id="bot_shared",
        session_id="aiocqhttp:FriendMessage:qq_main",
        occurred_at="2024-11-01T08:00:00+00:00",
        content="很早以前就认识了",
        persona_id="persona_a",
    )

    res = await store.set_private_card_link(
        user_id="tg_old", source_id="src_id", target_id="dst_id", bot_id="bot_shared", action="link"
    )
    assert res["changed"] is True
    env = ScopeEnvelope.from_fields(
        owner_bot_id="bot_shared", persona_id="persona_a", scope="private",
        platform="telegram", session_id="telegram:FriendMessage:tg_old", user_id="tg_old",
    )
    snap = await store.person_snapshot(
        user_id="tg_old", platform="telegram", bot_id="bot_shared",
        limit=10, scope="private", persona_id="persona_a",
        session_id="telegram:FriendMessage:tg_old", envelope=env,
    )
    assert snap["uses_private_card"] is True
    assert snap["identity"]["display_name"] == "主号昵称"
    assert snap["earliest_first_seen"] == "2024-11-01"

    unlink_res = await store.set_private_card_link(
        user_id="tg_old", source_id="src_id", target_id="dst_id", bot_id="bot_shared", action="unlink"
    )
    assert unlink_res["changed"] is True
    store.close()


@pytest.mark.asyncio
async def test_multi_bot_and_unauthorized_group_isolation_across_cross_platform_helpers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_alias_map(monkeypatch, tmp_path, {"tg_500": "qq_500"}, enabled=True)
    store = MemoryStore(tmp_path / "isolation_308.db")
    store.initialize()
    now = utc_now()

    with store._lock:
        # Bot A on QQ has manual weight 95 and a private relation (both persona_a and empty persona)
        store._conn.execute(
            """
            INSERT INTO person_weights(bot_id, user_id, platform, weight, correction, source, components, updated_at)
            VALUES ('qq_bot_a', 'qq_500', 'qq', 95, 0, 'manual', ?, ?)
            """,
            (json_dumps({"base": 95, "memory_count": 30}), now),
        )
        store._conn.execute(
            """
            INSERT INTO identity_relations(
                platform, entity_kind, entity_id, owner_bot_id, persona_id, scope, group_id,
                relation_label, relation_address, relation_note, relation_source, relation_seen_at, updated_at
            ) VALUES
                ('aiocqhttp', 'user', 'qq_500', 'qq_bot_a', 'persona_a', 'private', '', '恋人', '阿甲', '', 'user', ?, ?),
                ('aiocqhttp', 'user', 'qq_500', 'qq_bot_a', '', 'private', '', '恋人', '阿甲', '', 'user', ?, ?)
            """,
            (now, now, now, now),
        )
        store._conn.commit()

    # Unauthorized group_public (2023-01-01) & bot_self (2022-01-01) & Bot A empty-persona private (2024-02-01)
    _insert_memory(
        store,
        mid="m_unauth_grp",
        subject_id="qq_500",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_a",
        session_id="aiocqhttp:GroupMessage:g_secret",
        occurred_at="2023-01-01T00:00:00+00:00",
        content="未授权群聊记录",
        persona_id="persona_a",
        scope="group",
        visibility="group_public",
        group_id="g_secret",
    )
    _insert_memory(
        store,
        mid="m_bot_self",
        subject_id="qq_500",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_a",
        session_id="aiocqhttp:FriendMessage:qq_500",
        occurred_at="2022-01-01T00:00:00+00:00",
        content="内部自用记忆",
        persona_id="persona_a",
        scope="private",
        visibility="bot_self",
    )
    _insert_memory(
        store,
        mid="m_valid_priv",
        subject_id="qq_500",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_a",
        session_id="aiocqhttp:FriendMessage:qq_500",
        occurred_at="2025-05-01T00:00:00+00:00",
        content="私聊正常记忆",
        persona_id="persona_a",
        scope="private",
        visibility="private_pair",
    )
    _insert_memory(
        store,
        mid="m_bot_a_legacy",
        subject_id="qq_500",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_a",
        session_id="aiocqhttp:FriendMessage:qq_500",
        occurred_at="2024-02-01T00:00:00+00:00",
        content="无 persona 的 Bot A 私聊记忆",
        persona_id="",
        scope="private",
        visibility="private_pair",
    )

    # 1) Same-platform Bot B MUST NOT inherit Bot A's person_weight
    w_bot_b_same_plat = await store.person_weight(
        user_id="qq_500", platform="qq", bot_id="qq_bot_b", persona_id="persona_a"
    )
    assert w_bot_b_same_plat["weight"] == 0

    # 2) Cross-platform Bot B with DIFFERENT persona MUST NOT inherit Bot A's person_weight
    w_bot_b_other_persona = await store.person_weight(
        user_id="tg_500", platform="telegram", bot_id="tg_bot_b", persona_id="persona_b"
    )
    assert w_bot_b_other_persona["weight"] == 0

    # 3) Empty-persona Bot B MUST NOT inherit Bot A's private identity_relation or earliest_first_seen
    bot_b_empty_env = ScopeEnvelope.from_fields(
        owner_bot_id="qq_bot_b", persona_id="", scope="private",
        platform="aiocqhttp", session_id="aiocqhttp:FriendMessage:qq_500", user_id="qq_500",
    )
    rel_bot_b = await store.identity_relation(
        platform="aiocqhttp", entity=EntityRef(kind="user", id="qq_500", name=""), envelope=bot_b_empty_env
    )
    assert rel_bot_b == {}
    snap_bot_b = await store.person_snapshot(
        user_id="qq_500", platform="aiocqhttp", bot_id="qq_bot_b", limit=10,
        scope="private", persona_id="", session_id="aiocqhttp:FriendMessage:qq_500",
        allow_group_public_in_private=False, envelope=bot_b_empty_env,
    )
    assert snap_bot_b["earliest_first_seen"] == ""

    # 4) Private snapshot with allow_group_public_in_private=False ignores unauthorized group & bot_self dates!
    tg_env = ScopeEnvelope.from_fields(
        owner_bot_id="tg_bot_a", persona_id="persona_a", scope="private",
        platform="telegram", session_id="telegram:FriendMessage:tg_500", user_id="tg_500",
    )
    snap_strict = await store.person_snapshot(
        user_id="tg_500", platform="telegram", bot_id="tg_bot_a", limit=10,
        scope="private", persona_id="persona_a", session_id="telegram:FriendMessage:tg_500",
        allow_group_public_in_private=False, envelope=tg_env,
    )
    assert snap_strict["earliest_first_seen"] == "2025-05-01"

    # 5) Even with include_legacy_persona=True and non-empty persona_id, legacy persona_id='' rows
    #    belonging to an unrelated bot on another platform MUST NOT bleed earliest_first_seen.
    snap_with_legacy = await store.person_snapshot(
        user_id="tg_500", platform="telegram", bot_id="tg_bot_a", limit=10,
        scope="private", persona_id="persona_a", session_id="telegram:FriendMessage:tg_500",
        allow_group_public_in_private=False, include_legacy_persona=True, envelope=tg_env,
    )
    assert snap_with_legacy["earliest_first_seen"] == "2025-05-01"
    store.close()


@pytest.mark.asyncio
async def test_tool_person_weight_forwards_persona_id_for_cross_platform_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from astrbot_plugin_memory_companion.core.models import SessionContext
    from astrbot_plugin_memory_companion.core.service import MemoryCompanionService

    _enable_alias_map(monkeypatch, tmp_path, {"tg_700": "qq_700"}, enabled=True)
    svc = MemoryCompanionService(
        context=None,
        config={"startup": {"background_grace_seconds": 0}},
        plugin_root=Path(__file__).resolve().parent.parent,
        data_dir=tmp_path / "pw_svc",
    )
    try:
        await svc.store.set_person_weight(user_id="qq_700", weight=78, platform="qq", bot_id="qq_bot_7")
        _insert_memory(
            svc.store,
            mid="m_p7_link",
            subject_id="qq_700",
            platform="aiocqhttp",
            owner_bot_id="qq_bot_7",
            session_id="aiocqhttp:FriendMessage:qq_700",
            occurred_at="2025-06-01T00:00:00+00:00",
            content="QQ 端同人设熟悉度记录",
            persona_id="persona_shared",
        )
        tg_ctx = SessionContext(
            session_id="telegram:FriendMessage:tg_700",
            scope="private",
            platform="telegram",
            user_id="tg_700",
            bot_id="tg_bot_7",
            persona_id="persona_shared",
        )
        svc.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=tg_ctx))
        res = await svc.tool_person_weight(SimpleNamespace(unified_msg_origin=tg_ctx.session_id), action="get")
        assert res["ok"] is True
        assert res["weight"] == 78
    finally:
        await svc.aclose()


@pytest.mark.asyncio
async def test_malformed_json_metadata_and_cross_bot_legacy_persona_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_alias_map(monkeypatch, tmp_path, {"tg_600": "qq_600"}, enabled=True)
    store = MemoryStore(tmp_path / "malformed_legacy_308.db")
    store.initialize()
    now = utc_now()

    with store._lock:
        # Insert malformed non-JSON metadata row FIRST so SQLite scans it before valid rows.
        store._conn.execute(
            """
            INSERT INTO memories(
                id, memory_type, scope, visibility, sayability, reality_level,
                content, subject_kind, subject_id, subject_name, subject_role,
                object_kind, object_id, object_name, object_role,
                session_id, group_id, platform, owner_bot_id,
                source_plugin, lifecycle, review_status, occurred_at, created_at, updated_at, metadata
            ) VALUES (
                'm_qq_malformed', 'episodic', 'private', 'private_pair', 'direct', 'observed',
                '损坏元数据旧记忆', 'user', 'qq_600', '用户丙', 'speaker',
                'bot', 'qq_bot_6', '助手', 'listener',
                'aiocqhttp:FriendMessage:qq_600', '', 'aiocqhttp', 'qq_bot_6',
                'astrbot_plugin_memory_companion', 'stable_memory', 'auto',
                '2021-01-01T00:00:00+00:00', '2021-01-01T00:00:00+00:00', '2021-01-01T00:00:00+00:00',
                'not-valid-json{'
            )
            """
        )
        # Cross-bot manual weight (no identity_relations row -> _bot_has_persona_link_for_aliases must scan memories).
        store._conn.execute(
            """
            INSERT INTO person_weights(bot_id, user_id, platform, weight, correction, source, components, updated_at)
            VALUES ('qq_bot_6', 'qq_600', 'qq', 91, 0, 'manual', ?, ?)
            """,
            (json_dumps({"base": 91, "memory_count": 20}), now),
        )
        store._conn.commit()

    # Another bot's persona_id='legacy' row on QQ (2023-03-01) must NOT leak to tg_bot_6 even with include_legacy_persona=True.
    _insert_memory(
        store,
        mid="m_qq_legacy_str",
        subject_id="qq_600",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_6",
        session_id="aiocqhttp:FriendMessage:qq_600",
        occurred_at="2023-03-01T00:00:00+00:00",
        content="其他 Bot 的 legacy 人格旧记忆",
        persona_id="legacy",
    )
    # Valid same-persona cross-platform memory on QQ (2025-07-01).
    _insert_memory(
        store,
        mid="m_qq_persona_a",
        subject_id="qq_600",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_6",
        session_id="aiocqhttp:FriendMessage:qq_600",
        occurred_at="2025-07-01T00:00:00+00:00",
        content="同人设有效跨端记忆",
        persona_id="persona_a",
    )

    tg_env = ScopeEnvelope.from_fields(
        owner_bot_id="tg_bot_6",
        persona_id="persona_a",
        scope="private",
        platform="telegram",
        session_id="telegram:FriendMessage:tg_600",
        user_id="tg_600",
    )

    # 1) include_legacy_persona=True survives malformed JSON metadata AND blocks cross-bot 'legacy' date leak.
    snap_inc = await store.person_snapshot(
        user_id="tg_600",
        platform="telegram",
        bot_id="tg_bot_6",
        limit=10,
        scope="private",
        persona_id="persona_a",
        session_id="telegram:FriendMessage:tg_600",
        include_legacy_persona=True,
        envelope=tg_env,
    )
    assert snap_inc["earliest_first_seen"] == "2025-07-01"

    # 2) include_legacy_persona=False also survives malformed JSON metadata cleanly.
    snap_exc = await store.person_snapshot(
        user_id="tg_600",
        platform="telegram",
        bot_id="tg_bot_6",
        limit=10,
        scope="private",
        persona_id="persona_a",
        session_id="telegram:FriendMessage:tg_600",
        include_legacy_persona=False,
        envelope=tg_env,
    )
    assert snap_exc["earliest_first_seen"] == "2025-07-01"

    # 3) _bot_has_persona_link_for_aliases safely ignores malformed JSON rows and preserves valid persona weight link.
    w = await store.person_weight(
        user_id="tg_600",
        platform="telegram",
        bot_id="tg_bot_6",
        persona_id="persona_a",
    )
    assert w["weight"] == 91

    # 4) Own bot's own 'legacy' row IS included when include_legacy_persona=True (and excluded when False).
    _insert_memory(
        store,
        mid="m_tg_own_legacy",
        subject_id="tg_600",
        platform="telegram",
        owner_bot_id="tg_bot_6",
        session_id="telegram:FriendMessage:tg_600",
        occurred_at="2024-04-01T00:00:00+00:00",
        content="本 Bot 自己的 legacy 记忆",
        persona_id="legacy",
    )
    snap_own_legacy = await store.person_snapshot(
        user_id="tg_600",
        platform="telegram",
        bot_id="tg_bot_6",
        limit=10,
        scope="private",
        persona_id="persona_a",
        session_id="telegram:FriendMessage:tg_600",
        include_legacy_persona=True,
        envelope=tg_env,
    )
    assert snap_own_legacy["earliest_first_seen"] == "2024-04-01"
    store.close()


@pytest.mark.asyncio
async def test_strict_session_only_blocks_cross_platform_identity_earliest_and_relation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable_alias_map(monkeypatch, tmp_path, {"tg_800": "qq_800"}, enabled=True)
    store = MemoryStore(tmp_path / "strict_session_308.db")
    store.initialize()
    now = utc_now()

    with store._lock:
        store._conn.execute(
            """
            INSERT INTO identities(
                id, platform, entity_kind, entity_id, display_name, aliases, profile,
                confidence, created_at, updated_at
            ) VALUES
                ('id_qq_800', 'aiocqhttp', 'user', 'qq_800', '跨端主昵称', ?, ?, 0.95, ?, ?),
                ('id_tg_800', 'telegram', 'user', 'tg_800', '', '[]', '{}', 0.2, ?, ?)
            """,
            (
                json_dumps(["阿八"]),
                json_dumps({"relation_label": "挚友", "relation_address": "阿八"}),
                now,
                now,
                now,
                now,
            ),
        )
        store._conn.execute(
            """
            INSERT INTO identity_relations(
                platform, entity_kind, entity_id, owner_bot_id, persona_id, scope, group_id,
                relation_label, relation_address, relation_note, relation_source, relation_seen_at, updated_at
            ) VALUES
                ('aiocqhttp', 'user', 'qq_800', 'qq_bot_8', 'persona_a', 'private', '', '挚友', '阿八', '跨端关系', 'user', ?, ?),
                ('aiocqhttp', 'user', 'qq_800', 'tg_bot_8', '', 'private', '', '旧挚友', '旧阿八', '', 'user', ?, ?)
            """,
            (now, now, now, now),
        )
        store._conn.execute(
            """
            INSERT INTO person_weights(bot_id, user_id, platform, weight, correction, source, components, updated_at)
            VALUES ('tg_bot_8', 'qq_800', 'qq', 92, 0, 'auto', ?, ?)
            """,
            (json_dumps({"base": 92, "memory_count": 20}), now),
        )
        store._conn.commit()

    await store.set_private_card_link(
        user_id="tg_800", source_id="id_tg_800", target_id="id_qq_800", bot_id="tg_bot_8", action="link"
    )

    _insert_memory(
        store,
        mid="m_qq_800_old",
        subject_id="qq_800",
        platform="aiocqhttp",
        owner_bot_id="qq_bot_8",
        session_id="aiocqhttp:FriendMessage:qq_800",
        occurred_at="2024-01-15T00:00:00+00:00",
        content="QQ 端早期记忆",
        persona_id="persona_a",
    )
    _insert_memory(
        store,
        mid="m_tg_800_other_session",
        subject_id="tg_800",
        platform="telegram",
        owner_bot_id="tg_bot_8",
        session_id="telegram:FriendMessage:tg_800_other",
        occurred_at="2025-02-20T00:00:00+00:00",
        content="另一个 TG 会话的记忆",
        persona_id="persona_a",
    )
    _insert_memory(
        store,
        mid="m_tg_800_strict_session",
        subject_id="tg_800",
        platform="telegram",
        owner_bot_id="tg_bot_8",
        session_id="telegram:FriendMessage:tg_800",
        occurred_at="2026-12-20T00:00:00+00:00",
        content="当前严格隔离会话记忆",
        persona_id="persona_a",
    )

    strict_env = ScopeEnvelope.from_fields(
        owner_bot_id="tg_bot_8",
        persona_id="persona_a",
        scope="private",
        platform="telegram",
        session_id="telegram:FriendMessage:tg_800",
        user_id="tg_800",
        strict_session_only=True,
    )
    snap_strict = await store.person_snapshot(
        user_id="tg_800",
        platform="telegram",
        bot_id="tg_bot_8",
        limit=16,
        scope="private",
        persona_id="persona_a",
        session_id="telegram:FriendMessage:tg_800",
        strict_session_only=True,
        envelope=strict_env,
    )
    assert snap_strict["uses_private_card"] is False
    assert snap_strict["identity"] is not None
    assert snap_strict["identity"]["display_name"] == ""
    assert snap_strict["total"] == 1
    assert [m["id"] for m in snap_strict["memories"]] == ["m_tg_800_strict_session"]
    assert snap_strict["earliest_first_seen"] == "2026-12-20"

    rel_strict = await store.identity_relation(
        platform="telegram",
        entity=EntityRef(kind="user", id="tg_800", name=""),
        envelope=strict_env,
    )
    assert rel_strict == {}

    strict_empty_persona_env = ScopeEnvelope.from_fields(
        owner_bot_id="tg_bot_8",
        persona_id="",
        scope="private",
        platform="telegram",
        session_id="telegram:FriendMessage:tg_800",
        user_id="tg_800",
        strict_session_only=True,
    )
    rel_strict_empty = await store.identity_relation(
        platform="telegram",
        entity=EntityRef(kind="user", id="tg_800", name=""),
        envelope=strict_empty_persona_env,
    )
    assert rel_strict_empty == {}

    # Control: when strict_session_only=False, private card link, earliest_first_seen & alias relation work.
    open_env = ScopeEnvelope.from_fields(
        owner_bot_id="tg_bot_8",
        persona_id="persona_a",
        scope="private",
        platform="telegram",
        session_id="telegram:FriendMessage:tg_800",
        user_id="tg_800",
        strict_session_only=False,
    )
    snap_open = await store.person_snapshot(
        user_id="tg_800",
        platform="telegram",
        bot_id="tg_bot_8",
        limit=16,
        scope="private",
        persona_id="persona_a",
        session_id="telegram:FriendMessage:tg_800",
        strict_session_only=False,
        envelope=open_env,
    )
    assert snap_open["uses_private_card"] is True
    assert snap_open["identity"]["display_name"] == "跨端主昵称"
    assert snap_open["earliest_first_seen"] == "2024-01-15"
    rel_open = await store.identity_relation(
        platform="telegram",
        entity=EntityRef(kind="user", id="tg_800", name=""),
        envelope=open_env,
    )
    assert rel_open.get("relation_label") == "挚友"
    assert rel_open.get("relation_address") == "阿八"
    store.close()
