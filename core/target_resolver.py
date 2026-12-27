"""ACL-first target-person resolution and sub-pool filtering for recall.

Security invariant (Authorize-Before-Resolve):
    Never query or disclose whether an arbitrary person exists in the store
    before computing the current session's authorized readable scope/subject
    set from ``VisibilityPolicy`` and ``acl_state``. Unauthorized and
    nonexistent targets must collapse into the same fail-closed result
    (``no_authorized_target``) so cross-session probing cannot detect hidden
    contacts.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from .identity import canonical_user_id, session_target_id
from .models import MemoryRecord, SessionContext, clean_text
from .visibility import VisibilityPolicy

TARGET_SCOPES = frozenset({"auto", "private", "group"})
# Pure numeric date/time pattern (zero hardcoded Chinese NLP scaffold lists).
# lexicon-guard: allow(A_CALENDAR, reason="Pure numeric date/clock stripping")
_NUMERIC_DATE_RE = re.compile(r"(?:20\d{2}[-/年]\d{1,2}(?:[-/月]\d{1,2}[日号]?)?|\d{1,2}月\d{1,2}[日号]|\d{1,2}:\d{2})")
_PUNCT_SPACE_RE = re.compile(r"[\s,，。！？!?.、:：;；\"'“”‘’()（）\[\]【】~—\-]+")
_USER_ID_METADATA_KEYS = (
    "participant_user_id",
    "speaker_id",
    "user_id",
)
_USER_LIST_METADATA_KEYS = (
    "participant_user_ids",
    "participants",
    "speaker_ids",
    "user_ids",
)
_STRUCTURED_USER_LIST_KEYS = (
    "participant_user_ids",
    "speaker_ids",
    "user_ids",
)


def normalize_target_scope(raw: Any) -> str:
    """Validate and normalize ``target_scope`` (defaulting blank/None to ``auto``)."""
    if raw is None:
        return "auto"
    if not isinstance(raw, str):
        raise ValueError("target_scope 必须是 auto、private 或 group")
    value = clean_text(raw, 20).lower()
    if not value:
        return "auto"
    if value not in TARGET_SCOPES:
        raise ValueError("target_scope 必须是 auto、private 或 group")
    return value


@dataclass(frozen=True)
class TargetRecallFilter:
    """Authorized target-person / target-group sub-pool predicate applied inside retrieval."""

    user_id: str = ""
    display_name: str = ""
    scope: str = "auto"
    allow_private: bool = False
    allow_group: bool = False
    allowed_group_ids: tuple[str, ...] = ()
    allow_all_groups: bool = False
    denied_group_ids: tuple[str, ...] = ()
    explicit_private_acl: bool = False
    match_tier: str = ""
    raw_query_target: str = ""
    aliases: tuple[str, ...] = ()
    linked_memory_ids: frozenset[str] = frozenset()
    other_linked_memory_ids: frozenset[str] = frozenset()
    target_group_id: str = ""
    target_group_name: str = ""
    explicit_group_acl: bool = False

    def is_open_ended_query(self, query: str, *, open_ended: bool | None = None) -> bool:
        """Return True when ``query`` asks broadly about the target without a specific topic.

        Prefers explicit structured ``open_ended`` when supplied by tool callers;
        otherwise uses a zero-wordlist structural check (target name + aliases + group +
        numeric dates + punctuation stripped -> very short remainder indicates open-ended query).
        """
        if open_ended is not None:
            return bool(open_ended)
        remainder = clean_text(query, 240).casefold()
        if not remainder:
            return True
        raw_tokens = [
            clean_text(self.raw_query_target, 120).casefold(),
            clean_text(self.display_name, 80).casefold(),
            clean_text(self.user_id, 120).casefold(),
            clean_text(self.target_group_name, 80).casefold(),
            clean_text(self.target_group_id, 120).casefold(),
        ]
        for alias in self.aliases:
            cleaned_alias = clean_text(alias, 80).casefold()
            if len(cleaned_alias) >= 2:
                raw_tokens.append(cleaned_alias)
        tokens = sorted(
            {tok for tok in raw_tokens if tok},
            key=len,
            reverse=True,
        )
        for token in tokens:
            remainder = remainder.replace(token, " ")
        from .time_intent import parse_time_intent

        time_match = parse_time_intent(query)
        matched_span = clean_text(getattr(time_match, "label", ""), 80).casefold()
        if matched_span:
            remainder = remainder.replace(matched_span, " ")
        remainder = _NUMERIC_DATE_RE.sub(" ", remainder)
        remainder = _PUNCT_SPACE_RE.sub("", remainder)
        if len(remainder) <= 4:
            return True
        return len(remainder) <= 6 and remainder.endswith(("什么", "啥"))

    def cache_key_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "scope": self.scope,
            "allow_private": self.allow_private,
            "allow_group": self.allow_group,
            "allowed_group_ids": list(self.allowed_group_ids),
            "allow_all_groups": self.allow_all_groups,
            "denied_group_ids": list(self.denied_group_ids),
            "target_group_id": self.target_group_id,
            "aliases": list(self.aliases[:8]),
            "linked_count": len(self.linked_memory_ids),
        }

    def store_query_spec(self, limit: int = 600) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "display_name": self.display_name,
            "aliases": list(self.aliases),
            "scope": self.scope,
            "allow_private": self.allow_private,
            "allow_group": self.allow_group,
            "allowed_group_ids": list(self.allowed_group_ids),
            "allow_all_groups": self.allow_all_groups,
            "denied_group_ids": list(self.denied_group_ids),
            "target_group_id": self.target_group_id,
            "limit": max(1, int(limit or 600)),
        }

    def matches_memory(self, memory: MemoryRecord) -> bool:
        """Return True only when ``memory`` belongs to the resolved target within requested scope."""
        mem_scope = clean_text(getattr(memory, "scope", ""), 40).casefold()
        mem_vis = clean_text(getattr(memory, "visibility", ""), 40).casefold()
        is_private = mem_scope == "private" or mem_vis == "private_pair"
        is_group = (mem_scope == "group" or mem_vis == "group_public") and not is_private
        if not is_private and not is_group:
            return False

        if self.target_group_id and not is_group:
            return False
        if self.scope == "private" and not is_private:
            return False
        if self.scope == "group" and not is_group:
            return False
        if is_private and not self.allow_private:
            return False
        if is_group and not self.allow_group:
            return False

        target_uid = self.user_id
        target_canon = canonical_user_id(target_uid) if target_uid else ""

        def _uid_match(raw_id: Any) -> bool:
            if not target_uid:
                return False
            cand = clean_text(raw_id, 160)
            if not cand or cand == "self":
                return False
            return cand == target_uid or (
                bool(target_canon) and canonical_user_id(cand) == target_canon
            )

        if is_private:
            if not target_uid:
                return False
            subject = getattr(memory, "subject", None)
            obj = getattr(memory, "object", None)
            if getattr(subject, "kind", "") == "user" and _uid_match(getattr(subject, "id", "")):
                return True
            if getattr(obj, "kind", "") == "user" and _uid_match(getattr(obj, "id", "")):
                return True
            session_uid = session_target_id(clean_text(getattr(memory, "session_id", ""), 200), "private")
            if _uid_match(session_uid):
                return True
            metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
            return _uid_match(metadata.get("participant_user_id"))

        # Group memory branch: verify group authorization + optional group lock + target involvement.
        group_id = clean_text(getattr(memory, "group_id", ""), 160)
        if not group_id:
            obj = getattr(memory, "object", None)
            if getattr(obj, "kind", "") == "group":
                group_id = clean_text(getattr(obj, "id", ""), 160)
        if not group_id:
            group_id = session_target_id(clean_text(getattr(memory, "session_id", ""), 200), "group")
        if self.target_group_id:
            if not group_id or group_id != self.target_group_id:
                return False
        if group_id:
            if group_id in self.denied_group_ids:
                return False
            if not self.allow_all_groups and group_id not in self.allowed_group_ids:
                return False
        if not target_uid:
            return bool(self.target_group_id and group_id == self.target_group_id)

        mem_id = clean_text(getattr(memory, "id", ""), 120)
        if mem_id and self.linked_memory_ids and mem_id in self.linked_memory_ids:
            return True

        subject = getattr(memory, "subject", None)
        obj = getattr(memory, "object", None)
        if getattr(subject, "kind", "") == "user" and _uid_match(getattr(subject, "id", "")):
            return True
        if getattr(obj, "kind", "") == "user" and _uid_match(getattr(obj, "id", "")):
            return True
        metadata = memory.metadata if isinstance(memory.metadata, dict) else {}
        for key in _USER_ID_METADATA_KEYS:
            if _uid_match(metadata.get(key)):
                return True
        for key in _USER_LIST_METADATA_KEYS:
            items = metadata.get(key)
            if isinstance(items, (list, tuple, set)) and any(_uid_match(item) for item in items):
                return True

        mem_type = clean_text(getattr(memory, "memory_type", ""), 60)
        has_structured_participants = bool(
            (mem_id and self.other_linked_memory_ids and mem_id in self.other_linked_memory_ids)
            or any(
                clean_text(metadata.get(k), 160) not in {"", "self", "unknown"}
                for k in _USER_ID_METADATA_KEYS
            )
            or any(
                isinstance(metadata.get(k), (list, tuple, set))
                and any(clean_text(item, 160) not in {"", "self", "unknown"} for item in metadata.get(k))
                for k in _STRUCTURED_USER_LIST_KEYS
            )
        )

        # Authorized group self_action records that predate direct person-link writes
        # inherit linkage from their verified parent group summary (exact or :segN).
        if mem_type == "self_action" and not has_structured_participants and self.linked_memory_ids:
            src_summary_id = clean_text(metadata.get("source_summary_id"), 120)
            if src_summary_id:
                if src_summary_id in self.linked_memory_ids:
                    return True
                seg_prefix = src_summary_id + ":"
                if any(lid.startswith(seg_prefix) for lid in self.linked_memory_ids):
                    return True

        # Group-level conversation summaries store subject=bot/group; allow a literal
        # display-name or known-alias mention match ONLY on legacy unlinked summaries
        # that carry neither structured participant IDs nor memory_person_links rows.
        if mem_type == "conversation_summary" and not has_structured_participants:
            content_fold = clean_text(getattr(memory, "content", ""), 4000).casefold()
            if content_fold:
                for name in (self.display_name, *self.aliases):
                    cleaned_name = clean_text(name, 80).casefold()
                    if len(cleaned_name) >= 2 and cleaned_name in content_fold:
                        return True
        return False


@dataclass(frozen=True)
class TargetResolution:
    """Outcome of ACL-first target-person resolution."""

    status: str  # "unfiltered" | "resolved" | "no_authorized_target" | "ambiguous"
    target: TargetRecallFilter | None = None
    ambiguous_targets: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class GroupResolution:
    """Outcome of ACL-first target-group resolution."""

    status: str  # "unfiltered" | "resolved" | "unauthorized_cross_group" | "ambiguous" | "scope_conflict"
    group_id: str = ""
    display_name: str = ""
    match_tier: str = ""
    explicit_group_acl: bool = False
    ambiguous_groups: tuple[dict[str, Any], ...] = ()


def _acl_policy_mode(policies: dict[Any, Any], window: tuple[str, str], field: str) -> str:
    policy = policies.get(window)
    if isinstance(policy, dict):
        raw = clean_text(policy.get(field), 20).lower()
        return "blacklist" if raw == "blacklist" else "whitelist"
    return "blacklist" if window[0] == "group" else "whitelist"


def _compute_authorized_scope_sets(
    ctx: SessionContext,
    policy: VisibilityPolicy,
    acl_state: dict[str, Any],
) -> dict[str, Any]:
    """Derive exact authorized private users and group windows for ``ctx``."""
    reader_scope = clean_text(ctx.scope, 40).lower()
    reader_user = clean_text(ctx.user_id, 160)
    reader_group = clean_text(ctx.group_id, 160)
    reader = (
        ("group", reader_group or clean_text(ctx.session_id, 160))
        if reader_scope == "group"
        else ("private", reader_user or clean_text(ctx.session_id, 160))
        if reader_scope == "private"
        else None
    )

    disabled_scopes = set(acl_state.get("disabled_scopes") or ())
    allow_pairs = set(acl_state.get("allow") or ())
    deny_pairs = set(acl_state.get("deny") or ())
    policies = acl_state.get("policies") if isinstance(acl_state.get("policies"), dict) else {}

    private_users: dict[str, bool] = {}  # user_id -> explicit_private_acl
    allowed_groups: set[str] = set()
    explicit_allowed_groups: set[str] = set()
    denied_groups: set[str] = set()
    allow_all_groups = False
    allow_all_groups_for_full_read = False

    if reader is None:
        return {
            "private_users": private_users,
            "allowed_groups": allowed_groups,
            "explicit_allowed_groups": explicit_allowed_groups,
            "denied_groups": denied_groups,
            "allow_all_groups": allow_all_groups,
            "allow_all_groups_for_full_read": allow_all_groups_for_full_read,
        }

    acl_enabled = bool(policy.enable_acl_rules)
    private_topology_on = "private" not in disabled_scopes
    group_topology_on = "group" not in disabled_scopes

    if reader_scope == "private" and reader_user:
        private_users[reader_user] = False
        if acl_enabled and private_topology_on:
            for o_scope, o_id, r_scope, r_id in allow_pairs:
                if (
                    o_scope == "private"
                    and r_scope == "private"
                    and r_id == reader_user
                    and o_id
                    and (o_scope, o_id, r_scope, r_id) not in deny_pairs
                ):
                    private_users[o_id] = True
            reader_read_mode = _acl_policy_mode(policies, reader, "read_mode")
            if reader_read_mode == "blacklist":
                for win, win_policy in policies.items():
                    if (
                        isinstance(win, tuple)
                        and len(win) == 2
                        and win[0] == "private"
                        and win[1]
                        and win[1] != reader_user
                        and isinstance(win_policy, dict)
                        and clean_text(win_policy.get("share_mode"), 20).lower() == "blacklist"
                        and ("private", win[1], "private", reader_user) not in deny_pairs
                    ):
                        private_users.setdefault(win[1], False)

        # Group visibility in private chat:
        if acl_enabled and private_topology_on and group_topology_on:
            for o_scope, o_id, r_scope, r_id in deny_pairs:
                if o_scope == "group" and r_scope == "private" and r_id == reader_user and o_id:
                    denied_groups.add(o_id)
            for o_scope, o_id, r_scope, r_id in allow_pairs:
                if (
                    o_scope == "group"
                    and r_scope == "private"
                    and r_id == reader_user
                    and o_id
                    and o_id not in denied_groups
                ):
                    allowed_groups.add(o_id)
            if (
                not policy.allow_group_public_in_private
                and _acl_policy_mode(policies, reader, "read_mode") == "blacklist"
            ):
                allow_all_groups = True
                for win, win_policy in policies.items():
                    if (
                        isinstance(win, tuple)
                        and len(win) == 2
                        and win[0] == "group"
                        and win[1]
                        and isinstance(win_policy, dict)
                        and clean_text(win_policy.get("share_mode"), 20).lower() == "whitelist"
                        and ("group", win[1], "private", reader_user) not in allow_pairs
                    ):
                        denied_groups.add(win[1])
        if policy.allow_group_public_in_private:
            allow_all_groups = True
        explicit_allowed_groups = set(allowed_groups)
        allow_all_groups_for_full_read = allow_all_groups

    elif reader_scope == "group" and reader_group:
        allowed_groups.add(reader_group)
        explicit_allowed_groups.add(reader_group)
        # In group chat, private memories of OTHER users are never exposed by
        # the group actor guard; only the current speaker's own private pool may
        # be visible when explicitly allowed via private:speaker -> group:current.
        if (
            acl_enabled
            and private_topology_on
            and group_topology_on
            and reader_user
            and ("private", reader_user, "group", reader_group) in allow_pairs
            and ("private", reader_user, "group", reader_group) not in deny_pairs
        ):
            private_users[reader_user] = True

        if acl_enabled and group_topology_on:
            for o_scope, o_id, r_scope, r_id in deny_pairs:
                if o_scope == "group" and r_scope == "group" and r_id == reader_group and o_id:
                    denied_groups.add(o_id)
            for o_scope, o_id, r_scope, r_id in allow_pairs:
                if (
                    o_scope == "group"
                    and r_scope == "group"
                    and r_id == reader_group
                    and o_id
                    and o_id not in denied_groups
                ):
                    allowed_groups.add(o_id)
                    explicit_allowed_groups.add(o_id)
            if _acl_policy_mode(policies, reader, "read_mode") == "blacklist":
                allow_all_groups = True
                for win, win_policy in policies.items():
                    if (
                        isinstance(win, tuple)
                        and len(win) == 2
                        and win[0] == "group"
                        and win[1]
                        and win[1] != reader_group
                        and isinstance(win_policy, dict)
                        and clean_text(win_policy.get("share_mode"), 20).lower() == "whitelist"
                        and ("group", win[1], "group", reader_group) not in allow_pairs
                    ):
                        denied_groups.add(win[1])

    if not group_topology_on:
        # Cross-group topology disabled: private chat still honors direct
        # allow_group_public_in_private? No — when group topology is off,
        # _acl_deny_reason blocks group -> private cross-window reads.
        if reader_scope == "private":
            allowed_groups.clear()
            explicit_allowed_groups.clear()
            allow_all_groups = False
            allow_all_groups_for_full_read = False
        elif reader_scope == "group":
            allowed_groups = {reader_group} if reader_group else set()
            explicit_allowed_groups = {reader_group} if reader_group else set()
            allow_all_groups = False
            allow_all_groups_for_full_read = False

    return {
        "private_users": private_users,
        "allowed_groups": allowed_groups,
        "explicit_allowed_groups": explicit_allowed_groups,
        "denied_groups": denied_groups,
        "allow_all_groups": allow_all_groups,
        "allow_all_groups_for_full_read": allow_all_groups_for_full_read,
    }


def _match_candidate_tier(needle: str, candidate: dict[str, Any]) -> int:
    """Return 1..4 for match strength (1 strongest), or 0 for no match."""
    uid = clean_text(candidate.get("user_id"), 160)
    needle_fold = needle.casefold()
    needle_canon = canonical_user_id(needle)
    if uid and (uid == needle or (needle_canon and canonical_user_id(uid) == needle_canon)):
        return 1

    display_name = clean_text(candidate.get("display_name"), 80)
    address = clean_text(candidate.get("relation_address"), 60)
    if (display_name and display_name.casefold() == needle_fold) or (
        address and address.casefold() == needle_fold
    ):
        return 2

    aliases = [
        clean_text(item, 80)
        for item in (candidate.get("aliases") or ())
        if clean_text(item, 80)
    ]
    subject_names = [
        clean_text(item, 80)
        for item in (candidate.get("subject_names") or ())
        if clean_text(item, 80)
    ]
    for alt in (*aliases, *subject_names):
        if alt.casefold() == needle_fold:
            return 3

    if len(needle_fold) >= 2:
        for text in (display_name, address, *aliases, *subject_names):
            if text and needle_fold in text.casefold():
                return 4
    return 0


def _match_group_tier(needle: str, candidate: dict[str, Any]) -> int:
    """Return 1..4 for authorized group match strength (1 strongest), or 0 for no match."""
    gid = clean_text(candidate.get("group_id"), 160)
    needle_fold = needle.casefold()
    if gid and gid.casefold() == needle_fold:
        return 1
    display_name = clean_text(candidate.get("display_name"), 120)
    if display_name and display_name.casefold() == needle_fold:
        return 2
    aliases = [
        clean_text(item, 120)
        for item in (candidate.get("aliases") or ())
        if clean_text(item, 120)
    ]
    for alt in aliases:
        if alt.casefold() == needle_fold:
            return 3
    if len(needle_fold) >= 2:
        for text in (display_name, *aliases):
            if text and needle_fold in text.casefold():
                return 4
    return 0


async def resolve_authorized_target_group(
    store: Any,
    policy: VisibilityPolicy,
    acl_state: dict[str, Any],
    ctx: SessionContext,
    target_group: str,
    target_scope: str = "auto",
) -> GroupResolution:
    """Resolve ``target_group`` strictly inside the caller's authorized group set.

    Security invariant (Authorize-Before-Resolve):
        Only groups explicitly authorized for full cross-group reading (current
        group + explicit ALLOW in group chat; authorized groups in private chat)
        are ever queried. Unauthorized and nonexistent groups collapse into the
        same fail-closed ``unauthorized_cross_group`` verdict.
    """
    needle = clean_text(target_group, 120)
    scope = normalize_target_scope(target_scope)
    if not needle:
        return GroupResolution(status="unfiltered")
    if scope == "private":
        return GroupResolution(status="scope_conflict")

    auth = _compute_authorized_scope_sets(ctx, policy, acl_state)
    full_groups: set[str] = set(auth.get("explicit_allowed_groups") or ())
    allow_all_full: bool = bool(auth.get("allow_all_groups_for_full_read", False))
    denied_groups: set[str] = set(auth.get("denied_groups") or ())
    if not allow_all_full and not full_groups:
        return GroupResolution(status="unauthorized_cross_group")

    candidates: list[dict[str, Any]] = []
    lister = getattr(store, "list_authorized_target_groups", None)
    if callable(lister):
        candidates = await lister(
            allowed_group_ids=sorted(full_groups),
            allow_all_groups=allow_all_full,
            denied_group_ids=sorted(denied_groups),
            bot_id=clean_text(ctx.bot_id, 120),
            platform=clean_text(ctx.platform, 80),
        )
    # Always ensure current group is representable even if it has zero historical rows yet.
    cur_gid = clean_text(ctx.group_id, 160)
    if (
        clean_text(ctx.scope, 40).lower() == "group"
        and cur_gid
        and cur_gid not in denied_groups
        and (allow_all_full or cur_gid in full_groups)
        and not any(clean_text(c.get("group_id"), 160) == cur_gid for c in candidates)
    ):
        cur_gname = clean_text(getattr(ctx, "group_name", ""), 120)
        candidates.append(
            {
                "group_id": cur_gid,
                "display_name": cur_gname,
                "aliases": [cur_gname] if cur_gname else [],
            }
        )

    if not candidates:
        return GroupResolution(status="unauthorized_cross_group")

    scored: list[tuple[int, dict[str, Any]]] = []
    for cand in candidates:
        gid = clean_text(cand.get("group_id"), 160)
        if not gid or gid in denied_groups:
            continue
        if not allow_all_full and gid not in full_groups:
            continue
        tier = _match_group_tier(needle, cand)
        if tier > 0:
            scored.append((tier, cand))

    if not scored:
        return GroupResolution(status="unauthorized_cross_group")

    best_tier = min(tier for tier, _ in scored)
    best_matches = [cand for tier, cand in scored if tier == best_tier]
    if len(best_matches) > 1:
        ambiguous = tuple(
            {
                "group_id": clean_text(cand.get("group_id"), 160),
                "display_name": clean_text(cand.get("display_name"), 120)
                or clean_text(cand.get("group_id"), 160),
            }
            for cand in best_matches[:6]
        )
        return GroupResolution(status="ambiguous", ambiguous_groups=ambiguous)

    chosen = best_matches[0]
    chosen_gid = clean_text(chosen.get("group_id"), 160)
    chosen_name = clean_text(chosen.get("display_name"), 120) or chosen_gid
    tier_labels = {1: "group_id", 2: "display_name", 3: "alias", 4: "substring"}
    is_explicit_cross = bool(
        clean_text(ctx.scope, 40).lower() == "group"
        and chosen_gid
        and chosen_gid != cur_gid
        and chosen_gid in full_groups
    )
    return GroupResolution(
        status="resolved",
        group_id=chosen_gid,
        display_name=chosen_name,
        match_tier=tier_labels.get(best_tier, ""),
        explicit_group_acl=is_explicit_cross,
    )


async def resolve_authorized_target_person(
    store: Any,
    policy: VisibilityPolicy,
    acl_state: dict[str, Any],
    ctx: SessionContext,
    target_person: str,
    target_scope: str = "auto",
    *,
    target_group_id: str = "",
    target_group_name: str = "",
    explicit_group_acl: bool = False,
) -> TargetResolution:
    """Resolve ``target_person`` strictly inside the caller's ACL-authorized pool."""
    needle = clean_text(target_person, 120)
    scope = normalize_target_scope(target_scope)
    pinned_group_id = clean_text(target_group_id, 160)
    pinned_group_name = clean_text(target_group_name, 120)
    if not needle:
        return TargetResolution(status="unfiltered")

    auth = _compute_authorized_scope_sets(ctx, policy, acl_state)
    private_users: dict[str, bool] = auth["private_users"]
    reader_scope = clean_text(ctx.scope, 40).lower()
    reader_user = clean_text(ctx.user_id, 160)
    denied_groups: set[str] = set(auth["denied_groups"])

    if pinned_group_id:
        scope = "group"
        allowed_groups: set[str] = {pinned_group_id}
        allow_all_groups = False
        candidate_private_ids: list[str] = []
    else:
        # In group chat, third-party members are ONLY authorized inside the current
        # group and explicitly ALLOW-ed groups (never implicit blacklist-default peers).
        if reader_scope == "group":
            allowed_groups = set(auth.get("explicit_allowed_groups") or ())
            allow_all_groups = False
        else:
            allowed_groups = set(auth["allowed_groups"])
            allow_all_groups = bool(auth["allow_all_groups"])
        candidate_private_ids = sorted(private_users.keys()) if scope != "group" else []

    include_group_users = scope != "private" and (allow_all_groups or bool(allowed_groups))
    if not candidate_private_ids and not include_group_users:
        return TargetResolution(status="no_authorized_target")

    lister_kwargs: dict[str, Any] = {
        "private_user_ids": candidate_private_ids,
        "allowed_group_ids": sorted(allowed_groups),
        "allow_all_groups": allow_all_groups,
        "denied_group_ids": sorted(denied_groups),
        "include_group_users": include_group_users,
        "bot_id": clean_text(ctx.bot_id, 120),
        "platform": clean_text(ctx.platform, 80),
    }
    candidates = await store.list_authorized_target_identities(**lister_kwargs)
    # In group chat without an explicit target_group lock, ensure the current speaker
    # themselves stays resolvable for same_person_other_group solo facts even if they
    # have no rows in the current group yet.
    if (
        reader_scope == "group"
        and not pinned_group_id
        and reader_user
        and scope != "private"
        and not any(clean_text(c.get("user_id"), 160) == reader_user for c in candidates)
    ):
        self_name = clean_text(getattr(ctx, "user_name", ""), 80)
        candidates = [
            *candidates,
            {
                "user_id": reader_user,
                "display_name": self_name,
                "relation_address": "",
                "aliases": [self_name] if self_name else [],
                "subject_names": [],
                "has_private": reader_user in private_users,
                "has_group": True,
            },
        ]
    if not candidates:
        return TargetResolution(status="no_authorized_target")

    scored: list[tuple[int, dict[str, Any]]] = []
    for cand in candidates:
        uid = clean_text(cand.get("user_id"), 160)
        if not uid:
            continue
        can_private = uid in private_users and not pinned_group_id
        can_group = bool(cand.get("has_group")) and include_group_users
        if scope == "private" and not can_private:
            continue
        if scope == "group" and not can_group:
            continue
        if scope == "auto" and not (can_private or can_group):
            continue
        tier = _match_candidate_tier(needle, cand)
        if tier > 0:
            scored.append((tier, cand))

    if not scored:
        return TargetResolution(status="no_authorized_target")

    best_tier = min(tier for tier, _ in scored)
    best_matches = [cand for tier, cand in scored if tier == best_tier]

    if len(best_matches) > 1:
        ambiguous: list[dict[str, Any]] = []
        for cand in best_matches[:6]:
            uid = clean_text(cand.get("user_id"), 160)
            scopes: list[str] = []
            if uid in private_users and scope != "group" and not pinned_group_id:
                scopes.append("private")
            if bool(cand.get("has_group")) and include_group_users:
                scopes.append("group")
            label = (
                clean_text(cand.get("display_name"), 80)
                or clean_text(cand.get("relation_address"), 60)
                or "已授权对象"
            )
            entry: dict[str, Any] = {"display_name": label, "scopes": scopes}
            address = clean_text(cand.get("relation_address"), 60)
            if address and address != label:
                entry["address"] = address
            ambiguous.append(entry)
        return TargetResolution(status="ambiguous", ambiguous_targets=tuple(ambiguous))

    chosen = best_matches[0]
    chosen_uid = clean_text(chosen.get("user_id"), 160)
    chosen_name = (
        clean_text(chosen.get("display_name"), 80)
        or clean_text(chosen.get("relation_address"), 60)
        or chosen_uid
    )
    can_private = chosen_uid in private_users and scope != "group" and not pinned_group_id
    can_group = bool(chosen.get("has_group")) and include_group_users

    # For the speaker asking about themselves in group chat (without a pinned group),
    # allow solo cross-group facts in non-denied blacklist groups (same_person_other_group).
    filter_allow_all_groups = allow_all_groups
    if (
        reader_scope == "group"
        and not pinned_group_id
        and reader_user
        and chosen_uid == reader_user
        and bool(auth.get("allow_all_groups", False))
    ):
        filter_allow_all_groups = True

    alias_pool: list[str] = []
    for raw_alias in (
        chosen.get("relation_address"),
        *(chosen.get("aliases") or ()),
        *(chosen.get("subject_names") or ()),
    ):
        cleaned = clean_text(raw_alias, 80)
        if cleaned and cleaned != chosen_name and cleaned not in alias_pool:
            alias_pool.append(cleaned)

    linked_memory_ids: frozenset[str] = frozenset()
    other_linked_memory_ids: frozenset[str] = frozenset()
    link_loader = getattr(store, "list_target_person_linked_memory_ids", None)
    if can_group and callable(link_loader):
        try:
            linked_memory_ids = frozenset(
                await link_loader(
                    user_id=chosen_uid,
                    allowed_group_ids=sorted(allowed_groups),
                    allow_all_groups=filter_allow_all_groups,
                    denied_group_ids=sorted(denied_groups),
                    target_group_id=pinned_group_id,
                    bot_id=clean_text(ctx.bot_id, 120),
                )
            )
        except Exception:
            linked_memory_ids = frozenset()
    any_link_loader = getattr(store, "list_group_any_person_linked_memory_ids", None)
    if can_group and callable(any_link_loader):
        try:
            any_linked = frozenset(
                await any_link_loader(
                    allowed_group_ids=sorted(allowed_groups),
                    allow_all_groups=filter_allow_all_groups,
                    denied_group_ids=sorted(denied_groups),
                    target_group_id=pinned_group_id,
                    bot_id=clean_text(ctx.bot_id, 120),
                )
            )
            other_linked_memory_ids = any_linked - linked_memory_ids
        except Exception:
            other_linked_memory_ids = frozenset()

    tier_labels = {1: "user_id", 2: "display_name", 3: "alias", 4: "substring"}
    return TargetResolution(
        status="resolved",
        target=TargetRecallFilter(
            user_id=chosen_uid,
            display_name=chosen_name,
            scope=scope,
            allow_private=can_private,
            allow_group=can_group,
            allowed_group_ids=tuple(sorted(allowed_groups)),
            allow_all_groups=filter_allow_all_groups,
            denied_group_ids=tuple(sorted(denied_groups)),
            explicit_private_acl=bool(private_users.get(chosen_uid, False)),
            match_tier=tier_labels.get(best_tier, ""),
            raw_query_target=needle,
            aliases=tuple(alias_pool[:16]),
            linked_memory_ids=linked_memory_ids,
            other_linked_memory_ids=other_linked_memory_ids,
            target_group_id=pinned_group_id,
            target_group_name=pinned_group_name,
            explicit_group_acl=bool(
                explicit_group_acl
                or (
                    reader_scope == "group"
                    and len(auth.get("explicit_allowed_groups") or ()) > 1
                )
            ),
        ),
    )
