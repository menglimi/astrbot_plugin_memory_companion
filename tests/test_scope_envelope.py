"""Contract tests for the default-deny ScopeEnvelope privacy foundation."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import unittest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
)
from astrbot_plugin_memory_companion.core.scope_envelope import (
    SENSITIVITY_RANK,
    ScopeDecision,
    ScopeEnvelope,
    can_dedup_merge,
    can_project_to_scope,
    can_traverse_graph_edge,
    extract_explicit_owner_bot_id,
    extract_specific_bot_ids,
    monotonic_sensitivity,
    normalize_owner_bot_id,
    normalize_persona_id,
    normalize_platform_family,
    normalize_scope,
    normalize_sensitivity,
    normalize_visibility,
)
from astrbot_plugin_memory_companion.core.visibility import (
    VisibilityPolicy,
    _platform_family,
    _specific_bot_ids,
)


def _private_env(**overrides) -> ScopeEnvelope:
    base = dict(
        owner_bot_id="bot-a",
        persona_id="persona-1",
        scope="private",
        platform_family="qq",
        group_id="",
        session_id="qq:FriendMessage:u1",
        strict_session_only=False,
        visibility_ceiling="private_pair",
    )
    base.update(overrides)
    return ScopeEnvelope(**base)


def _group_env(**overrides) -> ScopeEnvelope:
    base = dict(
        owner_bot_id="bot-a",
        persona_id="persona-1",
        scope="group",
        platform_family="qq",
        group_id="g1",
        session_id="qq:GroupMessage:g1",
        strict_session_only=False,
        visibility_ceiling="group_public",
    )
    base.update(overrides)
    return ScopeEnvelope(**base)


class NormalizationAndFactoryTests(unittest.TestCase):
    def test_normalize_platform_family_unifies_qq_aliases_only(self) -> None:
        for alias in ("qq", "QQ", "qqbot", "aiocqhttp", "onebot", "onebot_qq", "napcat", "go-cqhttp"):
            with self.subTest(alias=alias):
                self.assertEqual("qq", normalize_platform_family(alias))
                self.assertEqual("qq", _platform_family(alias))

        for distinct in ("telegram", "lark", "webchat", "discord", "slack"):
            with self.subTest(distinct=distinct):
                self.assertEqual(distinct, normalize_platform_family(distinct.upper()))

        for placeholder in ("", "   ", None, "unknown", "UNKNOWN", "default", True):
            with self.subTest(placeholder=placeholder):
                self.assertEqual("", normalize_platform_family(placeholder))

    def test_normalize_owner_bot_and_persona_reject_sentinels(self) -> None:
        for bad_bot in ("", "  ", None, "self", "SELF", "unknown", "none", "null"):
            self.assertEqual("", normalize_owner_bot_id(bad_bot, platform="qq"))
        self.assertEqual("", normalize_owner_bot_id("QQ", platform="qq"))
        self.assertEqual("", normalize_owner_bot_id("qq", platform="onebot_qq"))
        self.assertEqual("bot-1", normalize_owner_bot_id(" bot-1 ", platform="qq"))
        self.assertEqual("unknown_selfid", normalize_owner_bot_id("unknown_selfid", platform="qq"))
        self.assertEqual("bot", normalize_owner_bot_id("bot", platform="qq"))

        for bad_persona in ("", "  ", None, "[%None]", "[%none]", "none", "null", "unknown", "legacy"):
            self.assertEqual("", normalize_persona_id(bad_persona))
        self.assertEqual("default", normalize_persona_id("default"))
        self.assertEqual("persona-a", normalize_persona_id(" persona-a "))

    def test_normalize_scope_visibility_and_monotonic_sensitivity(self) -> None:
        self.assertEqual("private", normalize_scope("PRIVATE"))
        self.assertEqual("group", normalize_scope(" group "))
        for bad_scope in ("", "unknown", "global", "channel", None):
            self.assertEqual("", normalize_scope(bad_scope))

        for valid_vis in ("internal", "private_pair", "bot_self", "group_public", "shareable"):
            self.assertEqual(valid_vis, normalize_visibility(valid_vis.upper()))
        for bad_vis in ("", "public", "everyone", None):
            self.assertEqual("", normalize_visibility(bad_vis))

        self.assertEqual("restricted", normalize_sensitivity("top_secret"))
        self.assertEqual("private", normalize_sensitivity("", default="private"))
        self.assertEqual("restricted", normalize_sensitivity("", default="bogus"))

        levels = tuple(SENSITIVITY_RANK.keys())
        for left in levels:
            for right in levels:
                merged = monotonic_sensitivity(left, right)
                self.assertEqual(
                    max(SENSITIVITY_RANK[left], SENSITIVITY_RANK[right]),
                    SENSITIVITY_RANK[merged],
                )
        self.assertEqual("restricted", monotonic_sensitivity("public", "unknown_level"))

    def test_envelope_is_frozen_slotted_and_normalizes_in_place(self) -> None:
        env = ScopeEnvelope(
            owner_bot_id=" bot-1 ",
            persona_id=" p1 ",
            scope="PRIVATE",
            platform_family="OneBot_QQ",
            group_id="  ",
            session_id=" qq:FriendMessage:u1 ",
            strict_session_only=1,  # type: ignore[arg-type]
            visibility_ceiling="PRIVATE_PAIR",
        )
        self.assertEqual("bot-1", env.owner_bot_id)
        self.assertEqual("p1", env.persona_id)
        self.assertEqual("private", env.scope)
        self.assertEqual("qq", env.platform_family)
        self.assertEqual("", env.group_id)
        self.assertEqual("qq:FriendMessage:u1", env.session_id)
        self.assertIs(True, env.strict_session_only)
        self.assertEqual("private_pair", env.visibility_ceiling)
        self.assertFalse(hasattr(env, "__dict__"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            env.scope = "group"  # type: ignore[misc]

    def test_from_context_supports_session_context_mapping_and_fail_closed_none(self) -> None:
        ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="aiocqhttp",
            user_id="u1",
            group_id="g1",
            bot_id="bot-1",
            persona_id="persona-1",
            strict_session_only=True,
        )
        env = ScopeEnvelope.from_context(ctx)
        self.assertEqual("bot-1", env.owner_bot_id)
        self.assertEqual("persona-1", env.persona_id)
        self.assertEqual("group", env.scope)
        self.assertEqual("qq", env.platform_family)
        self.assertEqual("g1", env.group_id)
        self.assertEqual("qq:GroupMessage:g1", env.session_id)
        self.assertTrue(env.strict_session_only)
        self.assertEqual("group_public", env.visibility_ceiling)
        self.assertIs(env, ScopeEnvelope.from_context(env))

        # Private context strips stray group_id and defaults to private_pair ceiling
        priv = ScopeEnvelope.from_context(
            {
                "scope": "private",
                "platform": "napcat",
                "bot_id": "self",
                "owner_bot_id": "bot-1",
                "group_id": "stray-group",
                "session_id": "qq:FriendMessage:u1",
            }
        )
        self.assertEqual("bot-1", priv.owner_bot_id)
        self.assertEqual("", priv.group_id)
        self.assertEqual("private_pair", priv.visibility_ceiling)

        # Conflicting bot_id vs owner_bot_id fails closed
        conflict = ScopeEnvelope.from_context(
            {"scope": "private", "platform": "qq", "bot_id": "b1", "owner_bot_id": "b2"}
        )
        self.assertEqual("", conflict.owner_bot_id)
        self.assertTrue(conflict.has_attribution_conflict)
        self.assertEqual("", conflict.visibility_ceiling)

        # None / unknown context fails closed
        empty = ScopeEnvelope.from_context(None)
        self.assertEqual("", empty.owner_bot_id)
        self.assertEqual("", empty.scope)
        self.assertEqual("internal", empty.visibility_ceiling)
        self.assertFalse(empty.has_attribution_conflict)

    def test_from_record_supports_memory_record_sqlite_row_and_rejects_conflicts(self) -> None:
        record = MemoryRecord(
            id="m1",
            subject=EntityRef(kind="user", id="u1"),
            object=EntityRef.bot_self("bot-1"),
            scope="private",
            session_id="qq:FriendMessage:u1",
            platform="onebot_qq",
            visibility="private_pair",
            owner_bot_id="bot-1",
            metadata={"owner_bot_id": "bot-1", "persona_id": "p1"},
        )
        env = ScopeEnvelope.from_record(record)
        self.assertEqual("bot-1", env.owner_bot_id)
        self.assertEqual("p1", env.persona_id)
        self.assertEqual("private", env.scope)
        self.assertEqual("qq", env.platform_family)
        self.assertEqual("private_pair", env.visibility_ceiling)
        self.assertIs(env, ScopeEnvelope.from_record(env))

        # sqlite3.Row with JSON-encoded metadata works directly
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT 'group' AS scope, 'g9' AS group_id, 'qq:GroupMessage:g9' AS session_id,
                   'aiocqhttp' AS platform, 'group_public' AS visibility,
                   'bot-row' AS owner_bot_id,
                   ? AS metadata
            """,
            (json.dumps({"persona_id": "p-row", "strict_session_only": True}),),
        ).fetchone()
        conn.close()
        row_env = ScopeEnvelope.from_record(row)
        self.assertEqual("bot-row", row_env.owner_bot_id)
        self.assertEqual("p-row", row_env.persona_id)
        self.assertEqual("group", row_env.scope)
        self.assertEqual("g9", row_env.group_id)
        self.assertEqual("qq", row_env.platform_family)
        self.assertTrue(row_env.strict_session_only)
        self.assertEqual("group_public", row_env.visibility_ceiling)

        # Conflicting bot attributions fail closed
        conflicting_bot = MemoryRecord(
            scope="private",
            platform="qq",
            visibility="private_pair",
            owner_bot_id="bot-1",
            object=EntityRef.bot_self("bot-2"),
            metadata={"owner_bot_id": "bot-1"},
        )
        self.assertEqual(frozenset({"bot-1", "bot-2"}), extract_specific_bot_ids(conflicting_bot))
        conflict_bot_env = ScopeEnvelope.from_record(conflicting_bot)
        self.assertEqual("", conflict_bot_env.owner_bot_id)
        self.assertTrue(conflict_bot_env.has_attribution_conflict)
        self.assertEqual("", conflict_bot_env.visibility_ceiling)

        # Conflicting column vs metadata explicit owner fails closed
        conflicting_explicit = MemoryRecord(
            platform="qq",
            owner_bot_id="bot-1",
            metadata={"owner_bot_id": "bot-2"},
        )
        self.assertEqual("", extract_explicit_owner_bot_id(conflicting_explicit))
        self.assertTrue(ScopeEnvelope.from_record(conflicting_explicit).has_attribution_conflict)

        # Conflicting direct vs metadata persona fails closed
        conflicting_persona = {
            "owner_bot_id": "bot-1",
            "persona_id": "p1",
            "scope": "private",
            "platform": "qq",
            "visibility": "private_pair",
            "metadata": {"persona_id": "p2"},
        }
        bad_env = ScopeEnvelope.from_record(conflicting_persona)
        self.assertEqual("", bad_env.persona_id)
        self.assertEqual("", bad_env.visibility_ceiling)
        self.assertTrue(bad_env.has_attribution_conflict)

        # Conflicting direct vs metadata scope fails closed
        conflicting_scope = {
            "owner_bot_id": "bot-1",
            "persona_id": "p1",
            "scope": "private",
            "platform": "qq",
            "visibility": "private_pair",
            "metadata": {"scope": "group"},
        }
        bad_scope_env = ScopeEnvelope.from_record(conflicting_scope)
        self.assertEqual("", bad_scope_env.scope)
        self.assertEqual("", bad_scope_env.visibility_ceiling)
        self.assertTrue(bad_scope_env.has_attribution_conflict)
        self.assertFalse(env.has_attribution_conflict)
        self.assertFalse(row_env.has_attribution_conflict)


class BotAndPersonaIdentityTests(unittest.TestCase):
    def test_same_bot_and_persona_matrix(self) -> None:
        a = _private_env(owner_bot_id="bot-a", persona_id="p1")
        same = _private_env(owner_bot_id="bot-a", persona_id="p1")
        other_bot = _private_env(owner_bot_id="bot-b", persona_id="p1")
        other_persona = _private_env(owner_bot_id="bot-a", persona_id="p2")
        empty_persona = _private_env(owner_bot_id="bot-a", persona_id="")
        legacy_persona = _private_env(owner_bot_id="bot-a", persona_id="legacy")
        empty_bot = _private_env(owner_bot_id="", persona_id="p1")
        placeholder_bot = _private_env(owner_bot_id="self", persona_id="p1")

        self.assertTrue(a.is_same_bot_and_persona(same))
        self.assertFalse(a.is_same_bot_and_persona(other_bot))
        self.assertEqual("other_bot_owner", a.check_bot_and_persona(other_bot).reason)

        self.assertFalse(a.is_same_bot_and_persona(other_persona))
        self.assertEqual("persona_mismatch", a.check_bot_and_persona(other_persona).reason)

        # One-sided empty or legacy persona must fail closed (prevents persona bleed)
        self.assertFalse(a.is_same_bot_and_persona(empty_persona))
        self.assertFalse(empty_persona.is_same_bot_and_persona(a))
        self.assertFalse(a.is_same_bot_and_persona(legacy_persona))

        # Both default-empty persona allowed only for same concrete bot unless require_persona=True
        self.assertTrue(empty_persona.is_same_bot_and_persona(_private_env(owner_bot_id="bot-a", persona_id="")))
        self.assertFalse(
            empty_persona.is_same_bot_and_persona(
                _private_env(owner_bot_id="bot-a", persona_id=""),
                require_persona=True,
            )
        )

        # Empty / placeholder bot always fails closed, even against itself
        self.assertFalse(a.is_same_bot_and_persona(empty_bot))
        self.assertFalse(empty_bot.is_same_bot_and_persona(empty_bot))
        self.assertFalse(placeholder_bot.is_same_bot_and_persona(placeholder_bot))
        self.assertFalse(a.is_same_bot_and_persona(None))


class DedupMergeMatrixTests(unittest.TestCase):
    def test_private_and_group_never_merge_in_either_direction(self) -> None:
        priv = _private_env()
        grp = _group_env()

        d1 = can_dedup_merge(grp, priv)
        d2 = can_dedup_merge(priv, grp)
        self.assertFalse(d1)
        self.assertFalse(d2)
        self.assertEqual("scope_mismatch", d1.reason)
        self.assertEqual("scope_mismatch", d2.reason)

    def test_visibility_and_scope_coherence_guards(self) -> None:
        priv_pair = _private_env(visibility_ceiling="private_pair")
        priv_share = _private_env(visibility_ceiling="shareable")
        self.assertFalse(can_dedup_merge(priv_pair, priv_share))
        self.assertEqual("visibility_mismatch", can_dedup_merge(priv_pair, priv_share).reason)

        # Malformed scope/visibility combinations fail closed
        bad_priv_as_group = _private_env(visibility_ceiling="group_public")
        self.assertFalse(can_dedup_merge(bad_priv_as_group, bad_priv_as_group))
        self.assertEqual(
            "scope_visibility_inconsistent",
            can_dedup_merge(bad_priv_as_group, bad_priv_as_group).reason,
        )

        bad_priv_with_gid = _private_env(group_id="g1")
        self.assertFalse(can_dedup_merge(bad_priv_with_gid, bad_priv_with_gid))
        self.assertEqual(
            "private_group_id_forbidden",
            can_dedup_merge(bad_priv_with_gid, bad_priv_with_gid).reason,
        )

    def test_all_isolation_dimensions_must_align_for_merge(self) -> None:
        g1 = _group_env(group_id="g1", platform_family="qq")
        g1_alias = _group_env(group_id="g1", platform_family="onebot_qq")
        g2 = _group_env(group_id="g2", platform_family="qq")
        g_missing = _group_env(group_id="")
        tg = _group_env(group_id="g1", platform_family="telegram")
        no_plat = _group_env(group_id="g1", platform_family="")
        bot_b = _group_env(group_id="g1", owner_bot_id="bot-b")
        persona_2 = _group_env(group_id="g1", persona_id="persona-2")
        persona_empty = _group_env(group_id="g1", persona_id="")

        # Same group + QQ adapter alias aligns cleanly
        ok = can_dedup_merge(g1, g1_alias, existing_sensitivity="internal", incoming_sensitivity="private")
        self.assertTrue(ok)
        self.assertEqual("dedup_merge_allowed", ok.reason)
        self.assertEqual("private", ok.merged_sensitivity)

        # Every mismatch fails closed
        self.assertEqual((False, "group_mismatch"), can_dedup_merge(g1, g2).as_tuple())
        self.assertEqual((False, "group_id_missing"), can_dedup_merge(g_missing, g_missing).as_tuple())
        self.assertEqual((False, "platform_family_mismatch"), can_dedup_merge(g1, tg).as_tuple())
        self.assertEqual((False, "platform_family_missing"), can_dedup_merge(no_plat, no_plat).as_tuple())
        self.assertEqual((False, "other_bot_owner"), can_dedup_merge(g1, bot_b).as_tuple())
        self.assertEqual((False, "persona_mismatch"), can_dedup_merge(g1, persona_2).as_tuple())
        self.assertEqual((False, "persona_context_missing"), can_dedup_merge(g1, persona_empty).as_tuple())

    def test_merge_sensitivity_is_strictly_monotonic_non_decreasing(self) -> None:
        env = _private_env()
        self.assertEqual(
            "private",
            can_dedup_merge(env, env, existing_sensitivity="private", incoming_sensitivity="internal").merged_sensitivity,
        )
        self.assertEqual(
            "private",
            can_dedup_merge(env, env, existing_sensitivity="internal", incoming_sensitivity="private").merged_sensitivity,
        )
        self.assertEqual(
            "restricted",
            can_dedup_merge(env, env, existing_sensitivity="private", incoming_sensitivity="restricted").merged_sensitivity,
        )
        self.assertEqual(
            "restricted",
            can_dedup_merge(env, env, existing_sensitivity="restricted", incoming_sensitivity="public").merged_sensitivity,
        )

    def test_merge_blocks_non_active_zombies_strict_session_and_empty_envelopes(self) -> None:
        env_a = _private_env(session_id="qq:FriendMessage:u1")
        env_b = _private_env(session_id="qq:FriendMessage:u1-alt")
        for status in ("superseded", "archived", "expired", "deleted", "quarantined", ""):
            self.assertFalse(can_dedup_merge(env_a, env_a, existing_validity=status))
            self.assertFalse(can_dedup_merge(env_a, env_a, incoming_validity=status))

        strict_a = _private_env(session_id="qq:FriendMessage:u1", strict_session_only=True)
        self.assertTrue(can_dedup_merge(strict_a, env_a))
        self.assertEqual((False, "strict_session_mismatch"), can_dedup_merge(strict_a, env_b).as_tuple())
        self.assertEqual(
            (False, "strict_session_missing"),
            can_dedup_merge(_private_env(session_id="", strict_session_only=True), env_a).as_tuple(),
        )
        self.assertEqual((False, "envelope_missing"), can_dedup_merge(None, env_a).as_tuple())
        self.assertFalse(can_dedup_merge(ScopeEnvelope(), ScopeEnvelope()))


class ProjectionMatrixTests(unittest.TestCase):
    def test_group_target_blocks_private_pair_private_relations_and_sensitive_records(self) -> None:
        group_target = _group_env(group_id="g1")
        priv_rec = _private_env(visibility_ceiling="private_pair")
        shareable_rec = _private_env(visibility_ceiling="shareable")
        group_rec = _group_env(group_id="g1", visibility_ceiling="group_public")

        self.assertEqual(
            (False, "private_pair_not_allowed_in_group"),
            can_project_to_scope(priv_rec, group_target).as_tuple(),
        )
        self.assertEqual(
            (False, "group_blocks_private_relation"),
            can_project_to_scope(shareable_rec, group_target, is_private_relation=True).as_tuple(),
        )
        self.assertEqual(
            (False, "group_blocks_private_relation"),
            can_project_to_scope(group_rec, group_target, is_private_relation=True).as_tuple(),
        )
        self.assertEqual(
            (False, "group_blocks_private_sensitivity"),
            can_project_to_scope(shareable_rec, group_target, record_sensitivity="private").as_tuple(),
        )
        self.assertEqual(
            (False, "sensitivity_restricted"),
            can_project_to_scope(group_rec, group_target, record_sensitivity="restricted").as_tuple(),
        )
        # Non-sensitive same-bot/persona/platform group_public & shareable pass
        self.assertEqual(
            (True, "same_group"),
            can_project_to_scope(group_rec, group_target, record_sensitivity="internal").as_tuple(),
        )
        self.assertEqual(
            (True, "shareable"),
            can_project_to_scope(shareable_rec, group_target, record_sensitivity="internal").as_tuple(),
        )

    def test_multi_bot_and_multi_persona_shareable_isolation(self) -> None:
        bot_a_share = _private_env(owner_bot_id="bot-a", persona_id="p1", visibility_ceiling="shareable")
        bot_b_group = _group_env(owner_bot_id="bot-b", persona_id="p1")
        bot_b_priv = _private_env(owner_bot_id="bot-b", persona_id="p1")
        bot_a_p2 = _group_env(owner_bot_id="bot-a", persona_id="p2")
        bot_a_empty_p = _group_env(owner_bot_id="bot-a", persona_id="")
        bot_a_tg = _group_env(owner_bot_id="bot-a", persona_id="p1", platform_family="telegram")

        self.assertEqual((False, "other_bot_owner"), can_project_to_scope(bot_a_share, bot_b_group).as_tuple())
        self.assertEqual((False, "other_bot_owner"), can_project_to_scope(bot_a_share, bot_b_priv).as_tuple())
        self.assertEqual((False, "persona_mismatch"), can_project_to_scope(bot_a_share, bot_a_p2).as_tuple())
        self.assertEqual((False, "persona_context_missing"), can_project_to_scope(bot_a_share, bot_a_empty_p).as_tuple())
        self.assertEqual((False, "other_platform"), can_project_to_scope(bot_a_share, bot_a_tg).as_tuple())

    def test_private_group_and_strict_session_projection_rules(self) -> None:
        priv_u1 = _private_env(session_id="qq:FriendMessage:u1")
        priv_u1_alt = _private_env(session_id="qq:FriendMessage:u1-alt")
        priv_u1_strict = _private_env(session_id="qq:FriendMessage:u1", strict_session_only=True)
        group_g1 = _group_env(group_id="g1")
        group_g2 = _group_env(group_id="g2")

        self.assertEqual((True, "same_private_session"), can_project_to_scope(priv_u1, priv_u1).as_tuple())
        self.assertEqual((False, "other_private_pair"), can_project_to_scope(priv_u1, priv_u1_alt).as_tuple())
        self.assertEqual(
            (True, "same_private_person"),
            can_project_to_scope(priv_u1, priv_u1_alt, is_same_person=True).as_tuple(),
        )

        # Strict session blocks cross-session even for same_person, shareable, or explicit link
        self.assertEqual(
            (False, "strict_session_mismatch"),
            can_project_to_scope(priv_u1_alt, priv_u1_strict, is_same_person=True).as_tuple(),
        )
        self.assertEqual(
            (False, "strict_session_mismatch"),
            can_project_to_scope(
                _private_env(session_id="qq:FriendMessage:u1-alt", visibility_ceiling="shareable"),
                priv_u1_strict,
            ).as_tuple(),
        )
        self.assertEqual(
            (False, "strict_session_mismatch"),
            can_project_to_scope(
                _private_env(owner_bot_id="bot-b", platform_family="web", session_id="web:u1"),
                priv_u1_strict,
                explicit_person_linked=True,
            ).as_tuple(),
        )
        self.assertEqual(
            (True, "same_private_session"),
            can_project_to_scope(priv_u1, priv_u1_strict).as_tuple(),
        )

        # Group-to-group and group-to-private controls
        self.assertEqual((False, "other_group_public"), can_project_to_scope(group_g1, group_g2).as_tuple())
        self.assertEqual(
            (True, "same_person_other_group"),
            can_project_to_scope(
                group_g1, group_g2, allow_same_person_cross_group=True, is_same_person=True
            ).as_tuple(),
        )
        self.assertEqual((False, "group_public_blocked_in_private"), can_project_to_scope(group_g1, priv_u1).as_tuple())
        self.assertEqual(
            (True, "group_public_allowed_in_private"),
            can_project_to_scope(group_g1, priv_u1, allow_group_public_in_private=True).as_tuple(),
        )

    def test_explicit_person_link_and_visibility_ceiling_and_fail_closed(self) -> None:
        old_priv = _private_env(owner_bot_id="old-bot", platform_family="qq", persona_id="p1")
        new_priv = _private_env(
            owner_bot_id="new-bot",
            platform_family="web",
            persona_id="p1",
            session_id="web:FriendMessage:u2",
        )
        self.assertEqual(
            (True, "explicit_linked_person"),
            can_project_to_scope(old_priv, new_priv, explicit_person_linked=True).as_tuple(),
        )
        # Explicit link still enforces persona, non-empty bot, and never unlocks groups
        self.assertEqual(
            (False, "persona_mismatch"),
            can_project_to_scope(
                old_priv,
                _private_env(owner_bot_id="new-bot", platform_family="web", persona_id="p2"),
                explicit_person_linked=True,
            ).as_tuple(),
        )
        self.assertEqual(
            (False, "private_pair_not_allowed_in_group"),
            can_project_to_scope(old_priv, _group_env(owner_bot_id="new-bot"), explicit_person_linked=True).as_tuple(),
        )
        # Tightened target ceiling restricts output to shareable only
        shareable_only_target = _private_env(visibility_ceiling="shareable")
        self.assertEqual(
            (False, "exceeds_target_visibility_ceiling"),
            can_project_to_scope(_private_env(), shareable_only_target).as_tuple(),
        )
        self.assertEqual(
            (True, "shareable"),
            can_project_to_scope(
                _private_env(visibility_ceiling="shareable"), shareable_only_target
            ).as_tuple(),
        )
        # Closed/empty/invalid/internal/non-active fail closed
        self.assertEqual((False, "envelope_missing"), can_project_to_scope(None, new_priv).as_tuple())
        self.assertEqual(
            (False, "internal_visibility"),
            can_project_to_scope(_private_env(visibility_ceiling="internal"), _private_env()).as_tuple(),
        )
        self.assertEqual(
            (False, "target_visibility_closed"),
            can_project_to_scope(_group_env(), _group_env(visibility_ceiling="internal")).as_tuple(),
        )
        self.assertFalse(can_project_to_scope(_group_env(), _group_env(), record_validity="archived"))
        self.assertFalse(can_project_to_scope(ScopeEnvelope(), ScopeEnvelope()))


class GraphTraversalMatrixTests(unittest.TestCase):
    def test_group_one_hop_blocks_private_other_group_cross_bot_persona_and_zombie_edges(self) -> None:
        query_g1 = _group_env(group_id="g1")
        priv_edge = _private_env(visibility_ceiling="private_pair")
        bot_self_edge = _private_env(visibility_ceiling="bot_self")
        g1_edge = _group_env(group_id="g1", visibility_ceiling="group_public")
        g2_edge = _group_env(group_id="g2", visibility_ceiling="group_public")
        g2_share = _group_env(group_id="g2", visibility_ceiling="shareable")
        bot_b_edge = _group_env(owner_bot_id="bot-b", group_id="g1", visibility_ceiling="group_public")
        persona_2_edge = _group_env(persona_id="persona-2", group_id="g1", visibility_ceiling="group_public")
        tg_edge = _group_env(platform_family="telegram", group_id="g1", visibility_ceiling="group_public")

        self.assertEqual((True, "same_group_edge"), can_traverse_graph_edge(g1_edge, query_g1).as_tuple())
        self.assertEqual((False, "group_blocks_non_public_edge"), can_traverse_graph_edge(priv_edge, query_g1).as_tuple())
        self.assertEqual((False, "group_blocks_non_public_edge"), can_traverse_graph_edge(bot_self_edge, query_g1).as_tuple())
        self.assertEqual((False, "other_group_edge"), can_traverse_graph_edge(g2_edge, query_g1).as_tuple())
        self.assertEqual((False, "other_group_edge"), can_traverse_graph_edge(g2_share, query_g1).as_tuple())
        self.assertEqual((False, "other_bot_owner"), can_traverse_graph_edge(bot_b_edge, query_g1).as_tuple())
        self.assertEqual((False, "persona_mismatch"), can_traverse_graph_edge(persona_2_edge, query_g1).as_tuple())
        self.assertEqual((False, "other_platform"), can_traverse_graph_edge(tg_edge, query_g1).as_tuple())
        self.assertEqual(
            (False, "group_blocks_private_sensitivity"),
            can_traverse_graph_edge(g1_edge, query_g1, edge_sensitivity="private").as_tuple(),
        )
        self.assertEqual(
            (False, "source_validity:archived"),
            can_traverse_graph_edge(g1_edge, query_g1, source_validity="archived").as_tuple(),
        )

    def test_private_one_hop_and_strict_session_and_fail_closed(self) -> None:
        query_u1 = _private_env(session_id="qq:FriendMessage:u1")
        edge_u1 = _private_env(session_id="qq:FriendMessage:u1", visibility_ceiling="private_pair")
        edge_u2 = _private_env(session_id="qq:FriendMessage:u2", visibility_ceiling="private_pair")
        edge_g1 = _group_env(group_id="g1", visibility_ceiling="group_public")
        edge_share = _private_env(session_id="qq:FriendMessage:u2", visibility_ceiling="shareable")
        query_strict = _private_env(session_id="qq:FriendMessage:u1", strict_session_only=True)

        self.assertEqual((True, "same_private_session_edge"), can_traverse_graph_edge(edge_u1, query_u1).as_tuple())
        self.assertEqual((False, "other_private_session_edge"), can_traverse_graph_edge(edge_u2, query_u1).as_tuple())
        self.assertEqual((False, "group_public_blocked_in_private"), can_traverse_graph_edge(edge_g1, query_u1).as_tuple())
        self.assertEqual(
            (True, "group_public_edge_allowed_in_private"),
            can_traverse_graph_edge(edge_g1, query_u1, allow_group_public_in_private=True).as_tuple(),
        )
        self.assertEqual((True, "shareable_edge"), can_traverse_graph_edge(edge_share, query_u1).as_tuple())
        self.assertEqual(
            (False, "strict_session_mismatch"),
            can_traverse_graph_edge(edge_share, query_strict).as_tuple(),
        )
        self.assertFalse(can_traverse_graph_edge(None, query_u1))
        self.assertFalse(can_traverse_graph_edge(ScopeEnvelope(), ScopeEnvelope()))


class CacheKeyUniquenessTests(unittest.TestCase):
    def test_every_isolation_dimension_changes_cache_key_tuple(self) -> None:
        base = _group_env()
        base_key = base.cache_key_tuple()
        variants = [
            _group_env(owner_bot_id="bot-b"),
            _group_env(persona_id="persona-2"),
            _group_env(scope="private", group_id="", visibility_ceiling="private_pair"),
            _group_env(platform_family="telegram"),
            _group_env(group_id="g2"),
            _group_env(session_id="qq:GroupMessage:g1-alt"),
            _group_env(strict_session_only=True),
            _group_env(visibility_ceiling="shareable"),
        ]
        all_keys = {base_key}
        for variant in variants:
            vkey = variant.cache_key_tuple()
            self.assertNotEqual(base_key, vkey)
            all_keys.add(vkey)
        self.assertEqual(len(variants) + 1, len(all_keys))

        # strict_session_only is an explicit bool slot
        strict_key = _group_env(strict_session_only=True).cache_key_tuple()
        self.assertIs(False, base_key[6])
        self.assertIs(True, strict_key[6])

        # QQ adapter aliases canonicalize to the exact same cache key
        self.assertEqual(
            _group_env(platform_family="qq").cache_key_tuple(),
            _group_env(platform_family="onebot_qq").cache_key_tuple(),
        )
        self.assertEqual(
            _group_env(platform_family="aiocqhttp").cache_key_tuple(),
            _group_env(platform_family="napcat").cache_key_tuple(),
        )

        # cache_key_dict is JSON-serializable and preserves all 8 dimensions
        encoded = json.dumps(base.cache_key_dict(), sort_keys=True)
        decoded = json.loads(encoded)
        self.assertEqual(8, len(decoded))
        self.assertIs(False, decoded["strict_session_only"])


class VisibilityPolicyDelegationTests(unittest.TestCase):
    def test_visibility_policy_blocks_cross_bot_shareable_memories(self) -> None:
        policy = VisibilityPolicy()
        ctx_bot_a = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-a",
            persona_id="p1",
        )
        ctx_bot_b = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-b",
            persona_id="p1",
        )
        ctx_empty_bot = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="",
        )

        # Shareable memory with explicit owner_bot_id (column-only AND metadata)
        mem_col = MemoryRecord(
            id="share-col",
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:u1",
            visibility="shareable",
            owner_bot_id="bot-a",
        )
        mem_meta = MemoryRecord(
            id="share-meta",
            scope="group",
            group_id="g1",
            platform="onebot_qq",
            session_id="qq:GroupMessage:g1",
            visibility="shareable",
            metadata={"owner_bot_id": "bot-a"},
        )
        mem_unattributed = MemoryRecord(
            id="share-legacy",
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:u1",
            visibility="shareable",
        )

        self.assertEqual({"bot-a"}, _specific_bot_ids(mem_col))
        self.assertEqual((True, "shareable"), policy.is_visible(mem_col, ctx_bot_a))
        self.assertEqual((False, "other_bot_owner"), policy.is_visible(mem_col, ctx_bot_b))
        self.assertEqual((False, "owner_bot_context_missing"), policy.is_visible(mem_col, ctx_empty_bot))

        self.assertEqual((True, "shareable"), policy.is_visible(mem_meta, ctx_bot_a))
        self.assertEqual((False, "other_bot_owner"), policy.is_visible(mem_meta, ctx_bot_b))
        self.assertEqual((False, "owner_bot_context_missing"), policy.is_visible(mem_meta, ctx_empty_bot))

        # Unattributed legacy shareable rows stay backward compatible
        self.assertEqual((True, "shareable"), policy.is_visible(mem_unattributed, ctx_bot_b))
        self.assertEqual((True, "shareable"), policy.is_visible(mem_unattributed, ctx_empty_bot))

    def test_visibility_policy_envelope_helpers_match_scope_envelope_factories(self) -> None:
        ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="aiocqhttp",
            group_id="g1",
            bot_id="bot-a",
            persona_id="p1",
            strict_session_only=True,
        )
        rec = MemoryRecord(
            scope="group",
            group_id="g1",
            platform="onebot_qq",
            session_id="qq:GroupMessage:g1",
            visibility="group_public",
            owner_bot_id="bot-a",
            metadata={"persona_id": "p1"},
        )
        self.assertEqual(
            ScopeEnvelope.from_context(ctx),
            VisibilityPolicy.envelope_for_context(ctx),
        )
        self.assertEqual(
            ScopeEnvelope.from_record(rec),
            VisibilityPolicy.envelope_for_record(rec),
        )
        decision = can_project_to_scope(
            VisibilityPolicy.envelope_for_record(rec),
            VisibilityPolicy.envelope_for_context(ctx),
        )
        self.assertIsInstance(decision, ScopeDecision)
        self.assertTrue(decision)

    def test_attribution_conflict_fails_closed_at_every_guard_and_visibility_boundary(self) -> None:
        clean_priv = _private_env()
        conflict_priv = _private_env(has_attribution_conflict=True)
        conflict_group = _group_env(has_attribution_conflict=True)

        # Every ScopeEnvelope guard rejects conflict on either side as its first check
        self.assertEqual(
            (False, "attribution_conflict"),
            clean_priv.check_bot_and_persona(conflict_priv).as_tuple(),
        )
        self.assertEqual(
            (False, "attribution_conflict"),
            conflict_priv.check_bot_and_persona(clean_priv).as_tuple(),
        )
        self.assertFalse(clean_priv.is_same_bot_and_persona(conflict_priv))
        self.assertFalse(clean_priv.allows_memory(conflict_priv))
        self.assertFalse(conflict_priv.allows_memory(clean_priv))
        self.assertTrue(clean_priv.allows_memory(clean_priv))
        self.assertEqual(
            (False, "attribution_conflict"),
            can_dedup_merge(conflict_priv, clean_priv).as_tuple(),
        )
        self.assertEqual(
            (False, "attribution_conflict"),
            can_dedup_merge(clean_priv, conflict_priv).as_tuple(),
        )
        self.assertEqual(
            (False, "attribution_conflict"),
            can_project_to_scope(conflict_priv, clean_priv).as_tuple(),
        )
        self.assertEqual(
            (False, "attribution_conflict"),
            can_project_to_scope(clean_priv, conflict_priv).as_tuple(),
        )
        self.assertEqual(
            (False, "attribution_conflict"),
            can_traverse_graph_edge(conflict_group, _group_env()).as_tuple(),
        )
        self.assertEqual(
            (False, "attribution_conflict"),
            can_traverse_graph_edge(_group_env(), conflict_group).as_tuple(),
        )

        # VisibilityPolicy blocks conflicting bot/scope records and tightens explicit person links
        policy = VisibilityPolicy()
        person_id = "person_" + "a" * 24
        ctx = SessionContext(
            session_id="qq:FriendMessage:u1",
            scope="private",
            platform="qq",
            user_id="u1",
            bot_id="bot-a",
            persona_id="p1",
            subject_person_id=person_id,
            identity_assurance="explicit_linked",
        )
        conflict_rec = MemoryRecord(
            id="conflict-1",
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:u1",
            visibility="private_pair",
            owner_bot_id="bot-a",
            subject_person_id=person_id,
            identity_assurance="explicit_linked",
            metadata={"owner_bot_id": "bot-b", "persona_id": "p1"},
        )
        self.assertEqual((False, "attribution_conflict"), policy.is_visible(conflict_rec, ctx))
        self.assertFalse(policy.explicit_person_link_matches(conflict_rec, ctx))

        scope_conflict_rec = MemoryRecord(
            id="conflict-scope",
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:u1",
            visibility="private_pair",
            owner_bot_id="bot-a",
            metadata={"scope": "group", "persona_id": "p1"},
        )
        self.assertEqual((False, "attribution_conflict"), policy.is_visible(scope_conflict_rec, ctx))

        # explicit_person_link_matches enforces non-empty owner_bot_id and exact persona_id
        unattributed_linked = MemoryRecord(
            id="linked-no-bot",
            scope="private",
            platform="web",
            session_id="web:FriendMessage:u2",
            visibility="private_pair",
            subject_person_id=person_id,
            identity_assurance="explicit_linked",
            metadata={"persona_id": "p1"},
        )
        self.assertFalse(policy.explicit_person_link_matches(unattributed_linked, ctx))

        other_persona_linked = MemoryRecord(
            id="linked-other-persona",
            scope="private",
            platform="web",
            session_id="web:FriendMessage:u2",
            visibility="private_pair",
            owner_bot_id="bot-b",
            subject_person_id=person_id,
            identity_assurance="explicit_linked",
            metadata={"owner_bot_id": "bot-b", "persona_id": "p2"},
        )
        self.assertFalse(policy.explicit_person_link_matches(other_persona_linked, ctx))

        valid_linked = MemoryRecord(
            id="linked-valid",
            scope="private",
            platform="web",
            session_id="web:FriendMessage:u2",
            visibility="private_pair",
            owner_bot_id="bot-b",
            subject_person_id=person_id,
            identity_assurance="explicit_linked",
            metadata={"owner_bot_id": "bot-b", "persona_id": "p1"},
        )
        self.assertTrue(policy.explicit_person_link_matches(valid_linked, ctx))
        self.assertEqual((True, "explicit_linked_person"), policy.is_visible(valid_linked, ctx))


if __name__ == "__main__":
    unittest.main()
