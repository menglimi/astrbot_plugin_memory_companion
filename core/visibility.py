from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .identity import canonical_user_id, identity_merge_enabled, session_target_id
from .models import MemoryRecord, SessionContext, normalize_explicit_person_binding
from .scope_envelope import (
    ScopeDecision as ScopeDecision,
    ScopeEnvelope as ScopeEnvelope,
    can_dedup_merge as can_dedup_merge,
    can_project_to_scope as can_project_to_scope,
    can_traverse_graph_edge as can_traverse_graph_edge,
    extract_explicit_owner_bot_id,
    extract_specific_bot_ids,
    normalize_platform_family as normalize_platform_family,
)


def _clean_id(value: str | None) -> str:
    return (value or "").strip()


def _specific_bot_ids(memory: MemoryRecord) -> set[str]:
    """Bot instances this row is explicitly attributed to.

    Delegates to ``core.scope_envelope.extract_specific_bot_ids`` so bot
    attribution semantics stay identical across visibility and scope guards.
    """
    return set(extract_specific_bot_ids(memory))


_QQ_PLATFORM_FAMILY_ALIASES: tuple[str, ...] = (
    "qq", "qqbot", "aiocqhttp", "onebot", "onebot_qq", "napcat", "go-cqhttp",
)
_EMPTY_PLATFORM_ALIASES: tuple[str, ...] = ("", "unknown", "default")


def _platform_family(value: str | None) -> str:
    """Normalize adapter/product names without merging unrelated platforms."""
    return normalize_platform_family(value)


def _platform_family_sql_values(value: str | None) -> tuple[str, ...]:
    """Return concrete SQL ``platform`` values matching ``value`` or its family/wildcard."""
    raw = _clean_id(value)
    family = _platform_family(raw)
    candidates: list[str] = list(_EMPTY_PLATFORM_ALIASES)
    if raw:
        candidates.append(raw)
        lowered = raw.casefold()
        if lowered != raw:
            candidates.append(lowered)
    if family == "qq":
        candidates.extend(_QQ_PLATFORM_FAMILY_ALIASES)
    elif family:
        candidates.append(family)
    return tuple(dict.fromkeys(candidates))


def visibility_prefilter_sql(
    scope: str | None,
    group_id: str | None,
    *,
    allow_group_public_in_private: bool = False,
    person_id: str | None = "",
) -> tuple[str, list[Any]]:
    # SQL prefilter for the visibility branch of VisibilityPolicy.is_visible.
    # Only the visibility column is covered here: callers keep their own
    # guards for archived / pending / raw-event columns, because those
    # columns differ between the memories table and the API surfaces.
    # The rule is the same one is_visible applies: group_public reaches a
    # private reader only when allow_group_public_in_private is on.  Keeping
    # the predicate here stops the person card and the recall path from
    # drifting apart again (L14).
    current_scope = _clean_id(scope).casefold()
    current_group = _clean_id(group_id)
    if current_scope == "private":
        allowed = ["private_pair", "shareable"]
        if allow_group_public_in_private:
            allowed.append("group_public")
        marks = ", ".join(f"'{value}'" for value in allowed)
        return f"COALESCE(visibility, '') IN ({marks})", []
    if current_scope == "group" and current_group:
        person = _clean_id(person_id)
        if person:
            # 同一个人：他在别的群公开说过的事，在这个群也能想起来。
            return (
                "("
                "COALESCE(visibility, '') = 'shareable' OR ("
                "COALESCE(visibility, '') = 'group_public' AND ("
                "group_id=? OR subject_id=? OR object_id=?"
                ")))",
                [current_group, person, person],
            )
        return (
            "("
            "COALESCE(visibility, '') = 'shareable' OR ("
            "COALESCE(visibility, '') = 'group_public' AND group_id=?"
            "))",
            [current_group],
        )
    # Group scope without a group id (or an unknown scope): shareable only.
    return "COALESCE(visibility, '') = 'shareable'", []


class VisibilityPolicy:
    def __init__(
        self,
        *,
        allow_self_timeline_everywhere: bool = True,
        allow_group_public_in_private: bool = False,
        hide_pending_review: bool = True,
        include_raw_events: bool = True,
        enable_acl_rules: bool = True,
        admin_read_all: bool = False,
    ):
        self.allow_self_timeline_everywhere = allow_self_timeline_everywhere
        self.allow_group_public_in_private = allow_group_public_in_private
        self.hide_pending_review = hide_pending_review
        self.include_raw_events = include_raw_events
        self.enable_acl_rules = enable_acl_rules
        self.admin_read_all = admin_read_all

    def is_visible(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        *,
        ctx_env: ScopeEnvelope | None = None,
        record_env: ScopeEnvelope | None = None,
        specific_bot_ids: frozenset[str] | set[str] | None = None,
    ) -> tuple[bool, str]:
        if memory.lifecycle == "archived":
            return False, "archived"
        if self.hide_pending_review and memory.review_status == "pending":
            return False, "pending_review"
        if not self.include_raw_events and memory.lifecycle == "raw_event":
            return False, "raw_event_disabled"
        if memory.visibility == "internal":
            return False, "internal"
        if ctx.strict_session_only:
            if not ctx.session_id:
                return False, "strict_session_missing"
            if not memory.session_id or memory.session_id != ctx.session_id:
                return False, "strict_session_mismatch"
        if self.admin_read_all:
            return True, "admin_search"
        if record_env is None and specific_bot_ids is None:
            record_env, specific_bot_ids = ScopeEnvelope.from_record_with_bot_ids(memory)
        elif record_env is None:
            record_env = ScopeEnvelope.from_record(memory)
        if ctx_env is None:
            ctx_env = ScopeEnvelope.from_context(ctx)
        if record_env.has_attribution_conflict or ctx_env.has_attribution_conflict:
            return False, "attribution_conflict"
        if not self.platform_identity_allows(
            memory,
            ctx,
            record_env=record_env,
            ctx_env=ctx_env,
        ):
            return False, "other_platform"
        if self.is_legacy_together_memory(memory):
            if not self.legacy_together_private_match(memory, ctx):
                return False, "other_legacy_together_session"
            if memory.visibility == "bot_self" and not self.allow_self_timeline_everywhere:
                return False, "bot_self"
            return True, "legacy_together_private_session"
        if memory.source_plugin == "astrbot_plugin_map_companion" and (
            not record_env.owner_bot_id
            or not record_env.persona_id
            or record_env.owner_bot_id != ctx_env.owner_bot_id
            or not memory.session_id
            or memory.session_id != ctx.session_id
        ):
            return False, "map_scope_unverified"
        # Enforce persona boundary before explicit_person_link_matches and all visibility branches.
        if record_env.persona_id:
            if not ctx_env.persona_id:
                return False, "persona_context_missing"
            if record_env.persona_id != ctx_env.persona_id:
                return False, "persona_mismatch"
        if memory.visibility == "private_pair":
            if (
                record_env.owner_bot_id
                and ctx_env.owner_bot_id
                and record_env.persona_id == ctx_env.persona_id
                and self.explicit_person_link_matches(
                    memory,
                    ctx,
                    record_env=record_env,
                    ctx_env=ctx_env,
                )
            ):
                return True, "explicit_linked_person"
        # Bot ownership is a unified hard precondition for all visibilities (including shareable).
        owner_ok, owner_reason = self._bot_owner_visible(
            memory,
            ctx,
            record_env=record_env,
            ctx_env=ctx_env,
            specific_bot_ids=specific_bot_ids,
        )
        if not owner_ok and not (
            memory.visibility == "shareable"
            and owner_reason == "owner_bot_context_missing"
            and not extract_explicit_owner_bot_id(memory)
        ):
            return False, owner_reason
        if memory.visibility == "bot_self":
            if not self.allow_self_timeline_everywhere:
                return False, "bot_self"
            return self._bot_self_privacy_visible(memory, ctx)
        if memory.visibility == "shareable":
            return True, "shareable"
        if memory.visibility == "private_pair":
            if memory.subject_person_id and ctx.subject_person_id:
                memory_person_id, _memory_assurance = normalize_explicit_person_binding(
                    memory.subject_person_id,
                    memory.identity_assurance,
                )
                context_person_id, _context_assurance = normalize_explicit_person_binding(
                    ctx.subject_person_id,
                    ctx.identity_assurance,
                )
                if memory_person_id and context_person_id and memory_person_id != context_person_id:
                    return False, "other_person"
            if ctx.scope != "private":
                return False, "private_pair_not_current_private"
            if memory.scope == "private" and memory.session_id and memory.session_id == ctx.session_id:
                return True, "same_private_session"
            # 同一个人优先于平台判断：QQ 与飞书归一后，
            # 记忆不该因为 platform 字段不同而互相不可见。
            memory_platform = _platform_family(memory.platform)
            current_platform = _platform_family(ctx.platform)
            ids = {memory.subject.id, memory.object.id}
            if ctx.user_id and ctx.user_id in ids:
                if memory_platform and current_platform:
                    return True, "same_private_user"
                return True, "same_private_user_legacy_platform"
            if ctx.user_id and session_target_id(memory.session_id, "private") == ctx.user_id:
                return True, "same_private_session_target"
            return False, "other_private_pair"
        if memory.visibility == "group_public":
            if ctx.scope == "group" and memory.group_id and memory.group_id == ctx.group_id:
                return True, "same_group"
            if ctx.scope == "group":
                if self.is_cross_window_sensitive(memory):
                    return False, "cross_window_sensitive"
                if self.solo_group_speaker_matches(memory, ctx):
                    return True, "same_person_other_group"
            if ctx.scope == "private" and self.allow_group_public_in_private:
                if self.is_cross_window_sensitive(memory):
                    return False, "cross_window_sensitive"
                return True, "group_public_allowed_in_private"
            return False, "other_group_public"
        return False, f"unknown_visibility:{memory.visibility}"

    _BOT_SELF_PLACEHOLDER_IDS = frozenset(
        {"", "self", "bot", "bot_self", "unknown", "role", "none", "null"}
    )
    _BOT_SELF_GLOBAL_PRIVATE_SESSIONS = frozenset(
        {"private_companion:daily_outfit"}
    )

    @classmethod
    def _clean_real_user_id(cls, value: Any) -> str:
        cleaned = _clean_id(value if isinstance(value, str) else str(value or ""))
        if cleaned.casefold() in cls._BOT_SELF_PLACEHOLDER_IDS:
            return ""
        return cleaned

    @classmethod
    def _clean_human_participant_id(
        cls,
        value: Any,
        *,
        bot_ids: set[str] | frozenset[str] = frozenset(),
        group_id: str = "",
    ) -> str:
        cleaned = cls._clean_real_user_id(value)
        if not cleaned:
            return ""
        folded = cleaned.casefold()
        if group_id and folded == group_id.casefold():
            return ""
        if any(folded == bid.casefold() for bid in bot_ids if bid):
            return ""
        return cleaned

    @classmethod
    def public_group_participants(cls, memory: MemoryRecord) -> set[str]:
        """Extract real human participant user IDs for a group memory.

        Distinguishes Bot-self and group container entities from human speakers
        so group summaries and Bot+speaker interactions retain participant
        identity without misclassifying the bot itself as a third-party user.
        """
        bot_ids = _specific_bot_ids(memory)
        group_id = _clean_id(getattr(memory, "group_id", ""))
        participants: set[str] = set()

        def _add(raw: Any) -> None:
            uid = cls._clean_human_participant_id(raw, bot_ids=bot_ids, group_id=group_id)
            if uid:
                participants.add(uid)

        for entity in (getattr(memory, "subject", None), getattr(memory, "object", None)):
            if entity is None:
                continue
            kind = _clean_id(getattr(entity, "kind", "")).casefold()
            if kind in {"bot", "group", "system"}:
                continue
            _add(getattr(entity, "id", ""))

        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        _add(metadata.get("participant_user_id"))
        _add(metadata.get("user_id"))
        raw_ids = metadata.get("participant_user_ids")
        if isinstance(raw_ids, (list, tuple, set)):
            for item in raw_ids:
                _add(item)
        return participants

    @classmethod
    def public_speakers(cls, memory: MemoryRecord) -> set[str]:
        """Extract solo-eligible human speakers (excluding multi-speaker conversation summaries)."""
        if _clean_id(getattr(memory, "memory_type", "")).casefold() == "conversation_summary":
            return set()
        return cls.public_group_participants(memory)

    @classmethod
    def solo_group_speaker_matches(
        cls,
        memory: MemoryRecord,
        ctx: SessionContext,
    ) -> bool:
        """Return True iff ``memory`` is a non-summary group memory solely about ``ctx.user_id``."""
        bot_ids = set(_specific_bot_ids(memory))
        ctx_bot = _clean_id(getattr(ctx, "bot_id", ""))
        if ctx_bot and ctx_bot.casefold() not in cls._BOT_SELF_PLACEHOLDER_IDS:
            bot_ids.add(ctx_bot)
        speaker = cls._clean_human_participant_id(
            getattr(ctx, "user_id", ""),
            bot_ids=bot_ids,
            group_id=_clean_id(getattr(memory, "group_id", "")),
        )
        if not speaker:
            return False
        speakers = cls.public_speakers(memory)
        if not speakers:
            return False
        if identity_merge_enabled():
            canon_speaker = canonical_user_id(speaker)
            canon_speakers = {canonical_user_id(pid) or pid for pid in speakers}
            return bool(canon_speaker) and canon_speakers == {canon_speaker}
        return speakers == {speaker}

    @classmethod
    def speaker_participated_in_group_memory(
        cls,
        memory: MemoryRecord,
        ctx: SessionContext,
    ) -> bool:
        """Return True when the current speaker directly participated in ``memory``."""
        bot_ids = set(_specific_bot_ids(memory))
        ctx_bot = _clean_id(getattr(ctx, "bot_id", ""))
        if ctx_bot and ctx_bot.casefold() not in cls._BOT_SELF_PLACEHOLDER_IDS:
            bot_ids.add(ctx_bot)
        speaker = cls._clean_human_participant_id(
            getattr(ctx, "user_id", ""),
            bot_ids=bot_ids,
            group_id=_clean_id(getattr(memory, "group_id", "")),
        )
        if not speaker:
            return False
        participants = cls.public_group_participants(memory)
        if speaker in participants:
            return True
        if identity_merge_enabled():
            canon_speaker = canonical_user_id(speaker)
            if canon_speaker and any(
                canonical_user_id(pid) == canon_speaker for pid in participants
            ):
                return True
        return False

    @staticmethod
    def is_cross_window_sensitive(
        memory: MemoryRecord,
        *,
        strict_group_private: bool = False,
    ) -> bool:
        """Return True when sensitivity metadata forbids cross-window recall."""
        sens = _clean_id(getattr(memory, "sensitivity", "")).casefold()
        if sens == "restricted":
            return True
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        llm_sens = _clean_id(metadata.get("llm_sensitivity")).casefold()
        meta_sens = _clean_id(metadata.get("sensitivity")).casefold()
        if llm_sens in {"private", "restricted"} or meta_sens in {"private", "restricted"}:
            return True
        if strict_group_private and memory.visibility == "group_public" and sens == "private":
            return True
        return False

    def _bot_self_privacy_visible(self, memory: MemoryRecord, ctx: SessionContext) -> tuple[bool, str]:
        """Defense-in-depth for ``visibility == 'bot_self'`` records.

        Private-scoped, private-sensitivity, or user-targeted ``bot_self`` rows
        must never bypass isolation via ``allow_self_timeline_everywhere`` into
        group chats or another user's private conversation.
        """
        mem_scope = _clean_id(memory.scope).casefold()
        mem_sensitivity = _clean_id(getattr(memory, "sensitivity", "")).casefold()
        obj_user_id = (
            self._clean_real_user_id(getattr(memory.object, "id", ""))
            if _clean_id(getattr(memory.object, "kind", "")).casefold() == "user"
            else ""
        )
        subj_user_id = (
            self._clean_real_user_id(getattr(memory.subject, "id", ""))
            if _clean_id(getattr(memory.subject, "kind", "")).casefold() == "user"
            else ""
        )
        meta = memory.metadata if isinstance(memory.metadata, dict) else {}
        meta_user_id = self._clean_real_user_id(
            meta.get("user_id") or meta.get("participant_user_id")
        )
        session_user_id = self._clean_real_user_id(
            session_target_id(memory.session_id, "private")
        )
        bound_user_ids = {
            uid for uid in (obj_user_id, subj_user_id, meta_user_id, session_user_id) if uid
        }
        is_private_record = (
            mem_scope == "private"
            or mem_sensitivity in {"private", "restricted"}
            or bool(obj_user_id)
            or bool(subj_user_id)
            or bool(bound_user_ids)
        )
        if not is_private_record:
            return True, "bot_self"

        ctx_scope = _clean_id(ctx.scope).casefold()
        if ctx_scope == "group":
            if (
                mem_scope == "group"
                and not bound_user_ids
                and mem_sensitivity != "restricted"
                and _clean_id(memory.group_id)
                and _clean_id(memory.group_id) == _clean_id(ctx.group_id)
            ):
                return True, "bot_self"
            return False, "bot_self_private_not_allowed_in_group"

        if ctx_scope != "private":
            return False, "bot_self_private_not_current_private"

        memory_person_id, _ = normalize_explicit_person_binding(
            memory.subject_person_id,
            memory.identity_assurance,
        )
        context_person_id, _ = normalize_explicit_person_binding(
            ctx.subject_person_id,
            ctx.identity_assurance,
        )
        if memory_person_id and context_person_id and memory_person_id != context_person_id:
            return False, "other_person"

        ctx_user_id = self._clean_real_user_id(ctx.user_id)
        if bound_user_ids:
            if ctx_user_id and ctx_user_id in bound_user_ids:
                return True, "bot_self"
            if not ctx_user_id and memory.session_id and memory.session_id == ctx.session_id:
                return True, "bot_self"
            return False, "bot_self_other_private_pair"

        if mem_scope == "private":
            if memory.session_id and memory.session_id == ctx.session_id:
                return True, "bot_self"
            return False, "bot_self_other_private_session"

        if mem_sensitivity in {"private", "restricted"}:
            if memory.session_id and memory.session_id == ctx.session_id:
                return True, "bot_self"
            if (
                mem_sensitivity == "private"
                and _clean_id(memory.session_id) in self._BOT_SELF_GLOBAL_PRIVATE_SESSIONS
            ):
                return True, "bot_self"
            return False, "bot_self_private_sensitivity_blocked"

        return True, "bot_self"

    @staticmethod
    def explicit_person_link_matches(
        memory: MemoryRecord,
        ctx: SessionContext,
        *,
        record_env: ScopeEnvelope | None = None,
        ctx_env: ScopeEnvelope | None = None,
    ) -> bool:
        if memory.visibility != "private_pair" or memory.scope != "private" or ctx.scope != "private":
            return False
        if not memory.subject_person_id or not ctx.subject_person_id:
            return False
        memory_person_id, memory_assurance = normalize_explicit_person_binding(
            memory.subject_person_id,
            memory.identity_assurance,
        )
        if not memory_person_id or memory_assurance != "explicit_linked":
            return False
        context_person_id, context_assurance = normalize_explicit_person_binding(
            ctx.subject_person_id,
            ctx.identity_assurance,
        )
        if memory_person_id != context_person_id or context_assurance != "explicit_linked":
            return False
        if record_env is None:
            record_env = ScopeEnvelope.from_record(memory)
        if ctx_env is None:
            ctx_env = ScopeEnvelope.from_context(ctx)
        if record_env.has_attribution_conflict or ctx_env.has_attribution_conflict:
            return False
        if not record_env.owner_bot_id or not ctx_env.owner_bot_id:
            return False
        if record_env.persona_id != ctx_env.persona_id:
            return False
        return True

    @staticmethod
    def same_private_window(memory: MemoryRecord, ctx: SessionContext) -> bool:
        """Whether an un-attributed legacy row belongs to the reader's window.

        A matching ``session_id`` is strong ownership evidence, but the string is
        copied verbatim from the host adapter: a migrated row can keep an old
        window string while its ``platform`` column names a different adapter.
        Accepting the bare match therefore let a row from another platform answer
        for this one.

        This narrower form only covers the documented compatibility case: the row
        keeps no bot attribution at all, so it cannot be attributed to another bot
        either, and prefilter-era imports did store a stale platform next to a live
        window. A row that names its bot is not covered — there the platform column
        is provenance, and a contradiction is a real contradiction.
        """
        if not memory.session_id or memory.session_id != ctx.session_id:
            return False
        if memory.scope != "private" or ctx.scope != "private":
            return False
        if memory.visibility != "private_pair":
            # shareable / group_public rows are cross-reader by construction and
            # must not borrow an identity from the window text.
            return False
        return not _specific_bot_ids(memory)

    @staticmethod
    def is_legacy_together_memory(memory: MemoryRecord) -> bool:
        return _clean_id(getattr(memory, "session_id", "")).startswith("together_companion:")

    @classmethod
    def legacy_together_private_match(cls, memory: MemoryRecord, ctx: SessionContext) -> bool:
        """Strictly bind legacy together_companion:<user_id> memories to the same bot and private user."""
        if not cls.is_legacy_together_memory(memory):
            return False
        if ctx.scope != "private" or getattr(ctx, "strict_session_only", False):
            return False
        if memory.scope != "private":
            return False
        if memory.visibility not in {"private_pair", "bot_self", "shareable"}:
            return False
        user_id = _clean_id(ctx.user_id)
        bot_id = _clean_id(ctx.bot_id)
        if not user_id or not bot_id or bot_id == "self":
            return False
        if _clean_id(memory.session_id) != f"together_companion:{user_id}":
            return False
        for entity in (memory.subject, memory.object):
            if getattr(entity, "kind", "") == "user":
                entity_id = _clean_id(getattr(entity, "id", ""))
                if entity_id and entity_id != user_id:
                    return False
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        participant_user_id = _clean_id(metadata.get("participant_user_id"))
        if participant_user_id and participant_user_id != user_id:
            return False
        meta_bot_id = _clean_id(metadata.get("bot_id"))
        if meta_bot_id and meta_bot_id != "self" and meta_bot_id != bot_id:
            return False
        bot_ids = set(_specific_bot_ids(memory))
        platform_id = _clean_id(getattr(memory, "platform", ""))
        col_owner = _clean_id(getattr(memory, "owner_bot_id", ""))
        if col_owner and platform_id and col_owner.casefold() == platform_id.casefold():
            col_owner = ""
        if col_owner and col_owner != "self":
            bot_ids.add(col_owner)
        if meta_bot_id and meta_bot_id != "self":
            bot_ids.add(meta_bot_id)
        if bot_ids != {bot_id}:
            return False
        mem_platform = platform_id.casefold()
        ctx_platform = _clean_id(getattr(ctx, "platform", "")).casefold()
        if mem_platform not in {"", "unknown", "default", "together_companion", ctx_platform}:
            if _platform_family(mem_platform) != _platform_family(ctx_platform):
                return False
        persona_id = _clean_id(metadata.get("persona_id"))
        if persona_id not in {"", "legacy", _clean_id(ctx.persona_id)}:
            return False
        memory_person_id, _ = normalize_explicit_person_binding(
            memory.subject_person_id,
            memory.identity_assurance,
        )
        context_person_id, _ = normalize_explicit_person_binding(
            ctx.subject_person_id,
            ctx.identity_assurance,
        )
        if memory_person_id and context_person_id and memory_person_id != context_person_id:
            return False
        return True

    def platform_identity_allows(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        *,
        record_env: ScopeEnvelope | None = None,
        ctx_env: ScopeEnvelope | None = None,
    ) -> bool:
        """Whether a platform difference is backed by explicit identity evidence.

        Every platform gate in the plugin asks this one question, so the answer
        cannot drift between the retrieval filter and the policy again. A
        difference is accepted only when it is *proven* to be the same person:

        * the platform columns agree, or one side is a placeholder
          (``default``/empty/unknown) that names no platform at all;
        * the row carries the same explicit person binding as the reader; or
        * account merging is on and the two *different* session targets
          canonicalize to the same person. Two identical ids prove nothing — that
          is the window talking, not an identity merge; or
        * the row is an un-attributed legacy row in the reader's own window
          (see ``same_private_window``).
        """
        if self.is_legacy_together_memory(memory):
            return self.legacy_together_private_match(memory, ctx)
        self_platform = _platform_family(getattr(memory, "platform", ""))
        current_platform = _platform_family(getattr(ctx, "platform", ""))
        if not self_platform or not current_platform or self_platform == current_platform:
            return True
        if self.explicit_person_link_matches(
            memory,
            ctx,
            record_env=record_env,
            ctx_env=ctx_env,
        ):
            return True
        if self.same_private_window(memory, ctx):
            return True
        if memory.scope != "private" or ctx.scope != "private" or not identity_merge_enabled():
            return False
        reader = canonical_user_id(_clean_id(ctx.user_id))
        memory_target = session_target_id(memory.session_id, "private")
        current_target = session_target_id(ctx.session_id, "private")
        if not reader or not memory_target or not current_target:
            return False
        return bool(
            memory_target != current_target
            and canonical_user_id(memory_target) == reader == canonical_user_id(current_target)
        )

    @staticmethod
    def envelope_for_context(
        ctx: SessionContext,
        *,
        visibility_ceiling: str | None = None,
    ) -> ScopeEnvelope:
        """Build a canonical ScopeEnvelope from a ``SessionContext``."""
        return ScopeEnvelope.from_context(ctx, visibility_ceiling=visibility_ceiling)

    @staticmethod
    def envelope_for_record(
        memory: MemoryRecord,
        *,
        visibility_ceiling: str | None = None,
    ) -> ScopeEnvelope:
        """Build a canonical ScopeEnvelope from a ``MemoryRecord``."""
        return ScopeEnvelope.from_record(memory, visibility_ceiling=visibility_ceiling)

    def _bot_owner_visible(
        self,
        memory: MemoryRecord,
        ctx: SessionContext,
        *,
        record_env: ScopeEnvelope | None = None,
        ctx_env: ScopeEnvelope | None = None,
        specific_bot_ids: frozenset[str] | set[str] | None = None,
    ) -> tuple[bool, str]:
        """Keep bot-owned memories strictly isolated to their owning bot across all visibilities."""
        if record_env is None and specific_bot_ids is None:
            record_env, specific_bot_ids = ScopeEnvelope.from_record_with_bot_ids(memory)
        elif record_env is None:
            record_env = ScopeEnvelope.from_record(memory)
        if ctx_env is None:
            ctx_env = ScopeEnvelope.from_context(ctx)
        if record_env.has_attribution_conflict or ctx_env.has_attribution_conflict:
            return False, "attribution_conflict"
        if specific_bot_ids is None:
            specific_bot_ids = extract_specific_bot_ids(memory)
        if len(specific_bot_ids) > 1:
            return False, "attribution_conflict"
        allow_unattributed = not (
            self._is_legacy_group_conversation_summary(memory) and bool(_clean_id(ctx.bot_id))
        )
        return ctx_env.bot_owner_allows(
            specific_bot_ids,
            row_platform=memory.platform,
            allow_unattributed=allow_unattributed,
        )

    @staticmethod
    def _is_legacy_group_conversation_summary(memory: MemoryRecord) -> bool:
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        if memory.memory_type != "conversation_summary":
            return False
        if memory.scope != "group" and memory.visibility != "group_public":
            return False
        owner_bot_id = _clean_id(metadata.get("owner_bot_id"))
        platform_id = _clean_id(memory.platform)
        if owner_bot_id and not (
            platform_id and owner_bot_id.casefold() == platform_id.casefold()
        ):
            return False
        return _clean_id(metadata.get("summarizer")) == "companion_memory_schema_v1" or _clean_id(
            metadata.get("summary_schema_version")
        ) == "companion_memory_v1"

# ---------------------------------------------------------------------------
# H6 / P3：写入范围的统一判定
#
# 这两个判定函数只做「能不能写」这一件事，不碰存储、不碰消息、不碰事件对象：
#   * can_remember_in_scope：显式 remember 这条记忆能不能落在当前会话范围；
#   * can_change_person_weight：当前这句话有没有资格改「这个人有多重」。
# 调用方（service.py / main.py）把结果翻成自己的错误码即可；判定本身可单测。
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeWriteDecision:
    """A reusable allow/deny verdict for a scoped write.

    visibility is the exact value the caller should persist when allowed;
    durability is the ceiling the caller must not exceed (normal or pinned).
    Denied decisions keep the safe internal default.
    """

    allowed: bool
    code: str
    reason: str
    visibility: str = "internal"
    durability: str = "normal"

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "visibility": self.visibility,
            "durability": self.durability,
        }


def _config_bool(config: Any, dotted_key: str, default: bool = False) -> bool:
    """Read config.bool without importing the caller's config class."""
    if config is None:
        return default
    reader = getattr(config, "bool", None)
    if callable(reader):
        try:
            return bool(reader(dotted_key, default))
        except TypeError:
            try:
                return bool(reader(dotted_key))
            except Exception:
                return default
        except Exception:
            return default
    if isinstance(config, Mapping):
        current: Any = config
        for part in dotted_key.split("."):
            if not isinstance(current, Mapping) or part not in current:
                return default
            current = current[part]
        return bool(current)
    return default


def resolve_group_admin(event: Any) -> bool:
    """Best-effort admin check for an AstrBot event (never trusts message text).

    AstrBot exposes AstrMessageEvent.is_admin() (implemented as
    role == "admin"), while tests and future adapters may expose a boolean
    attribute or role.  Anything else is treated as a normal member.
    """
    if event is None:
        return False
    admin = getattr(event, "is_admin", None)
    if callable(admin):
        try:
            if bool(admin()):
                return True
        except Exception:
            pass
    elif isinstance(admin, bool) and admin:
        return True
    for attr in ("is_group_admin", "group_admin", "admin"):
        value = getattr(event, attr, None)
        if isinstance(value, bool) and value:
            return True
    role = str(getattr(event, "role", "") or "").strip().casefold()
    return role in {"admin", "administrator", "owner", "群主", "管理员"}


def can_remember_in_scope(
    ctx: SessionContext,
    config: Any = None,
    *,
    event: Any = None,
    is_group_admin: bool | None = None,
) -> ScopeWriteDecision:
    """P3: decide whether this sender may persist an explicit memory here.

    Rules:
      * private chat: the speaker may remember their own private memory;
      * group chat: disabled unless memory_tools.allow_group_remember is on,
        and even then only a group admin may write group_public memories;
      * every other scope: refuse rather than guess.

    is_group_admin overrides event inspection.  Callers should pass the
    current AstrBot event so the decision uses the platform's own admin bit.
    """
    scope = _clean_id(getattr(ctx, "scope", "")).casefold()
    user_id = _clean_id(getattr(ctx, "user_id", ""))
    if scope == "private":
        if not user_id:
            return ScopeWriteDecision(False, "user_required", "私聊也缺发言人身份，先不写。")
        return ScopeWriteDecision(
            True,
            "private_remember_allowed",
            "私聊里可以记，默认只给这一对一关系看。",
            visibility="private_pair",
            durability="normal",
        )
    if scope != "group":
        return ScopeWriteDecision(
            False,
            "remember_scope_unsupported",
            "只支持私聊或群聊会话；不认识的场景宁可不写。",
        )
    if not _config_bool(config, "memory_tools.allow_group_remember", False):
        return ScopeWriteDecision(
            False,
            "group_remember_disabled",
            "群聊里默认不主动记；要记请私聊，或由管理员显式开启。",
        )
    admin = is_group_admin
    if admin is None:
        admin = resolve_group_admin(event)
    if not admin:
        return ScopeWriteDecision(
            False,
            "group_remember_requires_admin",
            "群聊里只有管理员能让 Bot 写群可见记忆；普通成员请私聊。",
        )
    if not _clean_id(getattr(ctx, "group_id", "")):
        return ScopeWriteDecision(False, "group_id_required", "群聊缺群标识，先不写。")
    return ScopeWriteDecision(
        True,
        "group_admin_remember_allowed",
        "管理员显式开启后，允许写群可见记忆；仍不许 pinned。",
        visibility="group_public",
        durability="normal",
    )


_WEIGHT_ADJUSTMENT_ACTIONS = frozenset({"boost", "demote", "forget", "none"})


def parse_structured_weight_adjustment(value: Any) -> dict[str, str] | None:
    """Parse an optional LLM-produced ``weight_adjustment`` object.

    Returns ``None`` when no valid structured verdict was supplied so callers
    can distinguish an authoritative LLM ``{"action": "none"}`` verdict from
    an absent verdict.
    """
    if value is None:
        return None
    if isinstance(value, Mapping):
        raw_action = value.get("action")
        raw_target = value.get("target")
        raw_reason = value.get("reason")
    else:
        raw_action = getattr(value, "action", None)
        raw_target = getattr(value, "target", None)
        raw_reason = getattr(value, "reason", None)
    if not isinstance(raw_action, str):
        return None
    action = raw_action.strip().casefold()
    if action not in _WEIGHT_ADJUSTMENT_ACTIONS:
        return None
    return {
        "action": action,
        "target": str(raw_target or "").strip()[:120] if action != "none" else "",
        "reason": str(raw_reason or "").strip()[:160] if action != "none" else "",
    }


def message_requests_weight_change(
    text: str = "",
    *,
    weight_adjustment: Any = None,
    rules_only: bool = False,
) -> bool:
    """Schema-first check for an explicit relationship-weight adjustment request.

    Requires an authoritative structured ``weight_adjustment`` verdict
    (``boost`` / ``demote`` / ``forget``) produced by the summarizer LLM or
    explicit caller confirmation; never guesses from Chinese phrase tables.
    """
    _ = text
    if rules_only:
        return False
    structured = parse_structured_weight_adjustment(weight_adjustment)
    if structured is None:
        return False
    return structured["action"] in {"boost", "demote", "forget"}


def can_change_person_weight(
    ctx: SessionContext,
    config: Any = None,
    *,
    action: str = "set",
    target_weight: int | float | None = None,
    current_weight: int | float | None = None,
    user_request_confirmed: bool | None = None,
    weight_adjustment: Any = None,
    rules_only: bool = False,
) -> ScopeWriteDecision:
    """H6: decide whether this tool call may change the speaker's weight.

    Rules:
      * reads are always allowed when the feature is enabled;
      * every mutation requires explicit structured evidence
        (``user_request_confirmed=True`` or an authoritative LLM
        ``weight_adjustment`` matching the requested direction), so the model
        cannot silently rewrite person weight on its own;
      * in groups, weight may never be raised or reset; only a lowering backed
        by explicit evidence is accepted.
    """
    if not _config_bool(config, "persona_memory.weight_enabled", True):
        return ScopeWriteDecision(False, "person_weight_disabled", "分量功能没开，先不动。")
    normalized = _clean_id(action).casefold() or "get"
    if normalized in {"get", "check", "read", "查看"}:
        return ScopeWriteDecision(
            True,
            "person_weight_read_allowed",
            "只读查看，不涉及改写。",
        )
    if normalized not in {"set", "reset", "correct", "改", "纠正", "重置"}:
        return ScopeWriteDecision(False, "unknown_action", "不认识的分量动作，拒绝。")

    structured_wa = (
        None if rules_only else parse_structured_weight_adjustment(weight_adjustment)
    )
    requested = user_request_confirmed
    if requested is None:
        if structured_wa is not None:
            wa_action = structured_wa["action"]
            if wa_action == "none":
                requested = False
            elif normalized in {"reset", "重置"}:
                requested = wa_action in {"demote", "forget"}
            elif target_weight is not None and current_weight is not None:
                try:
                    t_num = int(round(float(target_weight)))
                    c_num = int(round(float(current_weight)))
                except (TypeError, ValueError):
                    requested = wa_action in {"boost", "demote", "forget"}
                else:
                    if t_num > c_num:
                        requested = wa_action == "boost"
                    elif t_num < c_num:
                        requested = wa_action in {"demote", "forget"}
                    else:
                        requested = wa_action in {"boost", "demote", "forget"}
            else:
                requested = wa_action in {"boost", "demote", "forget"}
        else:
            requested = False
    in_group = _clean_id(getattr(ctx, "scope", "")).casefold() == "group"

    if normalized in {"reset", "重置"}:
        if in_group:
            return ScopeWriteDecision(
                False,
                "person_weight_reset_requires_private",
                "群里不能重置分量；要重置请回私聊说。",
            )
        if not requested:
            return ScopeWriteDecision(
                False,
                "person_weight_requires_user_request",
                "分量只有用户本人明确纠正才能动，模型不能自己改。",
            )
        return ScopeWriteDecision(True, "person_weight_reset_allowed", "用户明确要求重置，允许。")

    if target_weight is None:
        return ScopeWriteDecision(False, "weight_required", "要改分量就得给目标值。")
    try:
        target = int(round(float(target_weight)))
    except (TypeError, ValueError):
        return ScopeWriteDecision(False, "invalid_weight", "分量必须是数字。")
    if target < 0 or target > 100:
        return ScopeWriteDecision(False, "invalid_weight", "分量必须在 0 到 100 之间。")

    if in_group:
        try:
            current = int(round(float(current_weight or 0)))
        except (TypeError, ValueError):
            current = 0
        if target >= current:
            return ScopeWriteDecision(
                False,
                "person_weight_raise_requires_private",
                "群里不能把自己抬重；抬升请回私聊说。",
            )
        if not requested:
            return ScopeWriteDecision(
                False,
                "person_weight_requires_user_request",
                "群里也只能按用户本人的原话往回收，模型不能自己改。",
            )
        return ScopeWriteDecision(
            True,
            "person_weight_group_lower_allowed",
            "用户明确要求收一收，群里允许把分量降下来。",
        )

    if not requested:
        return ScopeWriteDecision(
            False,
            "person_weight_requires_user_request",
            "分量只有用户本人明确纠正才能动，模型不能自己改。",
        )
    return ScopeWriteDecision(True, "person_weight_set_allowed", "用户明确纠正，允许改分量。")
