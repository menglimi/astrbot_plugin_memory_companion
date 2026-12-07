"""Default-deny strongly typed privacy scope contract.

This module is intentionally pure and free of store/service dependencies so
every read, write, deduplication, projection, graph-expansion, and caching
boundary can enforce the exact same isolation semantics.

Every decision primitive fails closed when required ownership, scope, platform,
group, session, or visibility dimensions are missing, unknown, or conflicting.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


VALID_SCOPES: frozenset[str] = frozenset({"private", "group"})
VISIBILITY_LEVELS: frozenset[str] = frozenset(
    {"internal", "private_pair", "bot_self", "group_public", "shareable"}
)
SENSITIVITY_RANK: dict[str, int] = {
    "public": 0,
    "internal": 1,
    "private": 2,
    "restricted": 3,
}
ACTIVE_VALIDITY_STATUSES: frozenset[str] = frozenset({"active"})

_PLACEHOLDER_PLATFORMS: frozenset[str] = frozenset({"", "unknown", "default"})
_QQ_PLATFORM_ALIASES: frozenset[str] = frozenset(
    {"qq", "qqbot", "aiocqhttp", "onebot", "onebot_qq", "napcat", "go-cqhttp"}
)
_PLACEHOLDER_BOT_IDS: frozenset[str] = frozenset(
    {"", "self", "unknown", "none", "null"}
)
_PLACEHOLDER_PERSONA_IDS: frozenset[str] = frozenset(
    {"", "[%none]", "none", "null", "unknown", "legacy"}
)
_MISSING = object()


def _clean_token(value: Any, limit: int = 160) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = value if type(value) is str else str(value)
    text = text.strip()
    if len(text) > limit:
        return text[:limit]
    return text


def _read_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    val = getattr(obj, key, _MISSING)
    if val is not _MISSING:
        return val
    try:
        return obj[key]
    except (IndexError, KeyError, TypeError):
        return default


def _extract_metadata(record: Any) -> Mapping[str, Any]:
    raw = _read_field(record, "metadata", None)
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text or text == "{}":
            return {}
        try:
            parsed = json.loads(text)
        except Exception:
            return {}
        if isinstance(parsed, Mapping):
            return parsed
    return {}


def normalize_platform_family(value: Any) -> str:
    """Normalize adapter/product names without merging unrelated platforms.

    Placeholders (``""``, ``"unknown"``, ``"default"``) return ``""`` so
    fail-closed callers can reject unattributed platforms explicitly.
    """
    platform = _clean_token(value, 80).casefold()
    if platform in _PLACEHOLDER_PLATFORMS:
        return ""
    if platform in _QQ_PLATFORM_ALIASES:
        return "qq"
    return platform


def normalize_owner_bot_id(value: Any, *, platform: Any = None) -> str:
    """Normalize a concrete bot owner id; reject placeholders and platform echoes."""
    bot_id = _clean_token(value, 160)
    lowered = bot_id.casefold()
    if lowered in _PLACEHOLDER_BOT_IDS:
        return ""
    raw_platform = _clean_token(platform, 80).casefold()
    if raw_platform and lowered == raw_platform:
        return ""
    family = normalize_platform_family(raw_platform) if raw_platform else ""
    if family and lowered == family:
        return ""
    return bot_id


def normalize_persona_id(value: Any) -> str:
    """Normalize a persona id; clear empty and legacy/null sentinels."""
    persona_id = _clean_token(value, 120)
    if persona_id.casefold() in _PLACEHOLDER_PERSONA_IDS:
        return ""
    return persona_id


def normalize_scope(value: Any) -> str:
    """Normalize a scope value; unknown scopes collapse to ``""`` (fail-closed)."""
    scope = _clean_token(value, 32).casefold()
    return scope if scope in VALID_SCOPES else ""


def normalize_visibility(value: Any) -> str:
    """Normalize a visibility level; unknown values collapse to ``""`` (fail-closed)."""
    visibility = _clean_token(value, 32).casefold()
    return visibility if visibility in VISIBILITY_LEVELS else ""


def normalize_sensitivity(value: Any, *, default: str = "private") -> str:
    """Normalize sensitivity level; unknown non-empty values fail closed to ``restricted``."""
    fallback = default if default in SENSITIVITY_RANK else "restricted"
    text = _clean_token(value, 32).casefold()
    if not text:
        return fallback
    return text if text in SENSITIVITY_RANK else "restricted"


def monotonic_sensitivity(existing: Any, incoming: Any) -> str:
    """Return the stricter sensitivity level so merges never downgrade privacy."""
    left = normalize_sensitivity(existing)
    right = normalize_sensitivity(incoming)
    return left if SENSITIVITY_RANK[left] >= SENSITIVITY_RANK[right] else right


def _normalize_validity(value: Any) -> str:
    return _clean_token(value, 32).casefold()


def _extract_raw_platform(record: Any, metadata: Mapping[str, Any]) -> str:
    return (
        _clean_token(_read_field(record, "platform", ""), 80)
        or _clean_token(_read_field(record, "platform_family", ""), 80)
        or _clean_token(metadata.get("platform"), 80)
        or _clean_token(metadata.get("platform_family"), 80)
    )


def extract_explicit_owner_bot_id(record: Any) -> str:
    """Extract unambiguous explicit ``owner_bot_id`` from column or metadata.

    Returns ``""`` if unattributed or if column and metadata disagree.
    """
    if record is None:
        return ""
    metadata = _extract_metadata(record)
    raw_platform = _extract_raw_platform(record, metadata)
    col_owner = normalize_owner_bot_id(
        _read_field(record, "owner_bot_id", ""),
        platform=raw_platform,
    )
    meta_owner = normalize_owner_bot_id(
        metadata.get("owner_bot_id"),
        platform=raw_platform,
    )
    if col_owner and meta_owner and col_owner != meta_owner:
        return ""
    return col_owner or meta_owner


def extract_specific_bot_ids(
    record: Any,
    *,
    include_metadata_bot_id: bool = False,
) -> frozenset[str]:
    """Return all concrete bot instance ids explicitly attributed to ``record``.

    An empty frozenset means unattributed; placeholders (``self``, ``unknown``,
    ``none``, ``null``) and platform-name echoes are excluded.
    """
    if record is None:
        return frozenset()
    metadata = _extract_metadata(record)
    raw_platform = _extract_raw_platform(record, metadata)
    candidates: list[Any] = [
        _read_field(record, "owner_bot_id", ""),
        metadata.get("owner_bot_id"),
    ]
    if include_metadata_bot_id:
        candidates.append(metadata.get("bot_id"))
        candidates.append(_read_field(record, "bot_id", ""))

    for attr_name in ("subject", "object"):
        entity = _read_field(record, attr_name, None)
        if entity is not None and _clean_token(getattr(entity, "kind", ""), 32).casefold() == "bot":
            candidates.append(getattr(entity, "id", ""))

    for kind_key, id_key in (("subject_kind", "subject_id"), ("object_kind", "object_id")):
        if _clean_token(_read_field(record, kind_key, ""), 32).casefold() == "bot":
            candidates.append(_read_field(record, id_key, ""))

    bot_ids: set[str] = set()
    for raw in candidates:
        cleaned = normalize_owner_bot_id(raw, platform=raw_platform)
        if cleaned:
            bot_ids.add(cleaned)
    return frozenset(bot_ids)


@dataclass(frozen=True, slots=True)
class ScopeDecision:
    """Immutable allow/deny verdict emitted by ScopeEnvelope guards."""

    allowed: bool
    reason: str
    merged_sensitivity: str = ""

    def __bool__(self) -> bool:
        return self.allowed

    def as_tuple(self) -> tuple[bool, str]:
        return (self.allowed, self.reason)


@dataclass(frozen=True, slots=True)
class ScopeEnvelope:
    """Immutable, default-deny privacy scope contract for all memory boundaries."""

    owner_bot_id: str = ""
    persona_id: str = ""
    scope: str = ""
    platform_family: str = ""
    group_id: str = ""
    session_id: str = ""
    strict_session_only: bool = False
    visibility_ceiling: str = "internal"
    has_attribution_conflict: bool = False

    def __post_init__(self) -> None:
        raw_platform = _clean_token(self.platform_family, 80)
        norm_platform = normalize_platform_family(raw_platform)
        norm_bot = normalize_owner_bot_id(
            self.owner_bot_id,
            platform=raw_platform or norm_platform,
        )
        object.__setattr__(self, "owner_bot_id", norm_bot)
        object.__setattr__(self, "persona_id", normalize_persona_id(self.persona_id))
        object.__setattr__(self, "scope", normalize_scope(self.scope))
        object.__setattr__(self, "platform_family", norm_platform)
        object.__setattr__(self, "group_id", _clean_token(self.group_id, 160))
        object.__setattr__(self, "session_id", _clean_token(self.session_id, 200))
        object.__setattr__(self, "strict_session_only", bool(self.strict_session_only))
        object.__setattr__(
            self,
            "visibility_ceiling",
            normalize_visibility(self.visibility_ceiling),
        )
        object.__setattr__(
            self,
            "has_attribution_conflict",
            bool(self.has_attribution_conflict),
        )

    @classmethod
    def from_context(
        cls,
        ctx: Any,
        *,
        visibility_ceiling: str | None = None,
    ) -> ScopeEnvelope:
        """Build a normalized ScopeEnvelope from a ``SessionContext`` or mapping."""
        if ctx is None:
            return cls(visibility_ceiling="internal")
        if isinstance(ctx, cls):
            if visibility_ceiling is None:
                return ctx
            return cls(
                owner_bot_id=ctx.owner_bot_id,
                persona_id=ctx.persona_id,
                scope=ctx.scope,
                platform_family=ctx.platform_family,
                group_id=ctx.group_id,
                session_id=ctx.session_id,
                strict_session_only=ctx.strict_session_only,
                visibility_ceiling=visibility_ceiling,
                has_attribution_conflict=ctx.has_attribution_conflict,
            )
        raw_platform = (
            _clean_token(_read_field(ctx, "platform", ""), 80)
            or _clean_token(_read_field(ctx, "platform_family", ""), 80)
        )
        bot_from_ctx = normalize_owner_bot_id(
            _read_field(ctx, "bot_id", ""), platform=raw_platform
        )
        bot_from_owner = normalize_owner_bot_id(
            _read_field(ctx, "owner_bot_id", ""), platform=raw_platform
        )
        bot_conflict = bool(
            bot_from_ctx and bot_from_owner and bot_from_ctx != bot_from_owner
        )
        owner_bot_id = "" if bot_conflict else (bot_from_ctx or bot_from_owner)
        explicit_conflict = bool(_read_field(ctx, "has_attribution_conflict", False))
        has_conflict = bool(explicit_conflict or bot_conflict)
        scope = normalize_scope(_read_field(ctx, "scope", ""))
        group_id = _clean_token(_read_field(ctx, "group_id", ""), 160) if scope == "group" else ""
        if has_conflict:
            ceiling = ""
        elif visibility_ceiling is not None:
            ceiling = normalize_visibility(visibility_ceiling)
        else:
            explicit_ceiling = _clean_token(_read_field(ctx, "visibility_ceiling", ""), 32)
            if explicit_ceiling:
                ceiling = normalize_visibility(explicit_ceiling)
            elif scope == "private":
                ceiling = "private_pair"
            elif scope == "group":
                ceiling = "group_public"
            else:
                ceiling = "internal"
        return cls(
            owner_bot_id=owner_bot_id,
            persona_id=_read_field(ctx, "persona_id", ""),
            scope=scope,
            platform_family=raw_platform,
            group_id=group_id,
            session_id=_read_field(ctx, "session_id", ""),
            strict_session_only=bool(_read_field(ctx, "strict_session_only", False)),
            visibility_ceiling=ceiling,
            has_attribution_conflict=has_conflict,
        )

    @classmethod
    def from_record(
        cls,
        record: Any,
        *,
        visibility_ceiling: str | None = None,
        strict_session_only: bool | None = None,
    ) -> ScopeEnvelope:
        """Build a normalized ScopeEnvelope from a ``MemoryRecord``, dict, or DB row.

        Conflicting bot or persona attributions fail closed rather than picking
        an arbitrary side.
        """
        if record is None:
            return cls(visibility_ceiling="internal")
        if isinstance(record, cls):
            if visibility_ceiling is None and strict_session_only is None:
                return record
            return cls(
                owner_bot_id=record.owner_bot_id,
                persona_id=record.persona_id,
                scope=record.scope,
                platform_family=record.platform_family,
                group_id=record.group_id,
                session_id=record.session_id,
                strict_session_only=(
                    record.strict_session_only
                    if strict_session_only is None
                    else bool(strict_session_only)
                ),
                visibility_ceiling=(
                    record.visibility_ceiling
                    if visibility_ceiling is None
                    else visibility_ceiling
                ),
                has_attribution_conflict=record.has_attribution_conflict,
            )
        metadata = _extract_metadata(record)
        raw_platform = _extract_raw_platform(record, metadata)
        bot_ids = extract_specific_bot_ids(record, include_metadata_bot_id=True)
        bot_conflict = len(bot_ids) > 1
        owner_bot_id = next(iter(bot_ids)) if len(bot_ids) == 1 else ""

        direct_persona = normalize_persona_id(_read_field(record, "persona_id", ""))
        meta_persona = normalize_persona_id(metadata.get("persona_id"))
        persona_conflict = bool(
            direct_persona and meta_persona and direct_persona != meta_persona
        )
        persona_id = "" if persona_conflict else (direct_persona or meta_persona)

        direct_scope = normalize_scope(_read_field(record, "scope", ""))
        meta_scope = normalize_scope(metadata.get("scope", ""))
        scope_conflict = bool(
            direct_scope and meta_scope and direct_scope != meta_scope
        )
        scope = "" if scope_conflict else (direct_scope or meta_scope)

        explicit_conflict = bool(_read_field(record, "has_attribution_conflict", False))
        has_conflict = bool(
            explicit_conflict or bot_conflict or persona_conflict or scope_conflict
        )

        group_id = (
            _clean_token(_read_field(record, "group_id", ""), 160)
            or _clean_token(metadata.get("group_id"), 160)
        )
        session_id = (
            _clean_token(_read_field(record, "session_id", ""), 200)
            or _clean_token(metadata.get("session_id"), 200)
        )
        if strict_session_only is not None:
            strict_flag = bool(strict_session_only)
        else:
            raw_strict = _read_field(record, "strict_session_only", None)
            if raw_strict is None:
                raw_strict = metadata.get("strict_session_only", False)
            strict_flag = bool(raw_strict)

        if has_conflict:
            ceiling = ""
        elif visibility_ceiling is not None:
            ceiling = normalize_visibility(visibility_ceiling)
        else:
            raw_vis = (
                _clean_token(_read_field(record, "visibility", ""), 32)
                or _clean_token(_read_field(record, "visibility_ceiling", ""), 32)
                or _clean_token(metadata.get("visibility"), 32)
                or _clean_token(metadata.get("visibility_ceiling"), 32)
            )
            ceiling = normalize_visibility(raw_vis)

        return cls(
            owner_bot_id=owner_bot_id,
            persona_id=persona_id,
            scope=scope,
            platform_family=raw_platform,
            group_id=group_id,
            session_id=session_id,
            strict_session_only=strict_flag,
            visibility_ceiling=ceiling,
            has_attribution_conflict=has_conflict,
        )

    def check_bot_and_persona(
        self,
        other: ScopeEnvelope | None,
        *,
        require_persona: bool = False,
    ) -> ScopeDecision:
        """Fail-closed bot and persona identity check with a structured reason."""
        if not isinstance(other, ScopeEnvelope):
            return ScopeDecision(False, "envelope_missing")
        if self.has_attribution_conflict or other.has_attribution_conflict:
            return ScopeDecision(False, "attribution_conflict")
        if not self.owner_bot_id or not other.owner_bot_id:
            return ScopeDecision(False, "owner_bot_missing")
        if self.owner_bot_id != other.owner_bot_id:
            return ScopeDecision(False, "other_bot_owner")
        if require_persona and (not self.persona_id or not other.persona_id):
            return ScopeDecision(False, "persona_missing")
        if self.persona_id != other.persona_id:
            if self.persona_id and not other.persona_id:
                return ScopeDecision(False, "persona_context_missing")
            if not self.persona_id and other.persona_id:
                return ScopeDecision(False, "persona_record_missing")
            return ScopeDecision(False, "persona_mismatch")
        return ScopeDecision(True, "same_bot_and_persona")

    def is_same_bot_and_persona(
        self,
        other: ScopeEnvelope | None,
        *,
        require_persona: bool = False,
    ) -> bool:
        """Return True only when bot ownership and persona strictly align."""
        return self.check_bot_and_persona(
            other, require_persona=require_persona
        ).allowed

    def allows_memory(
        self,
        record: Any,
        *,
        record_sensitivity: str | None = None,
        record_validity: str | None = None,
        allow_group_public_in_private: bool = False,
        allow_bot_self_everywhere: bool = True,
        allow_same_person_cross_group: bool = False,
        is_same_person: bool = False,
        explicit_person_linked: bool = False,
        is_private_relation: bool = False,
        require_persona: bool = False,
    ) -> bool:
        """Fail-closed check whether ``record`` may be projected into ``self``."""
        if self.has_attribution_conflict:
            return False
        record_env = (
            record if isinstance(record, ScopeEnvelope) else ScopeEnvelope.from_record(record)
        )
        if record_env.has_attribution_conflict:
            return False
        sensitivity = (
            record_sensitivity
            if record_sensitivity is not None
            else _clean_token(_read_field(record, "sensitivity", "internal"), 32) or "internal"
        )
        validity = (
            record_validity
            if record_validity is not None
            else _clean_token(_read_field(record, "validity_status", "active"), 32) or "active"
        )
        return can_project_to_scope(
            record_env,
            self,
            record_sensitivity=sensitivity,
            record_validity=validity,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_bot_self_everywhere=allow_bot_self_everywhere,
            allow_same_person_cross_group=allow_same_person_cross_group,
            is_same_person=is_same_person,
            explicit_person_linked=explicit_person_linked,
            is_private_relation=is_private_relation,
            require_persona=require_persona,
        ).allowed

    def cache_key_tuple(self) -> tuple[str, str, str, str, str, str, bool, str]:
        """Deterministic hashable cache key covering every isolation dimension."""
        return (
            self.owner_bot_id,
            self.persona_id,
            self.scope,
            self.platform_family,
            self.group_id,
            self.session_id,
            self.strict_session_only,
            self.visibility_ceiling,
        )

    def cache_key_dict(self) -> dict[str, Any]:
        """JSON-serializable dict mirror of ``cache_key_tuple``."""
        return {
            "owner_bot_id": self.owner_bot_id,
            "persona_id": self.persona_id,
            "scope": self.scope,
            "platform_family": self.platform_family,
            "group_id": self.group_id,
            "session_id": self.session_id,
            "strict_session_only": self.strict_session_only,
            "visibility_ceiling": self.visibility_ceiling,
        }


def _check_strict_session(
    left: ScopeEnvelope,
    right: ScopeEnvelope,
) -> ScopeDecision | None:
    if left.strict_session_only or right.strict_session_only:
        if not left.session_id or not right.session_id:
            return ScopeDecision(False, "strict_session_missing")
        if left.session_id != right.session_id:
            return ScopeDecision(False, "strict_session_mismatch")
    return None


def _check_target_ceiling(
    record_vis: str,
    target_ceiling: str,
    *,
    target_scope: str,
) -> ScopeDecision | None:
    if target_ceiling not in VISIBILITY_LEVELS or target_ceiling == "internal":
        return ScopeDecision(False, "target_visibility_closed")
    if target_ceiling == "shareable":
        if record_vis != "shareable":
            return ScopeDecision(False, "exceeds_target_visibility_ceiling")
        return None
    if target_ceiling == "bot_self":
        if record_vis not in {"bot_self", "shareable"}:
            return ScopeDecision(False, "exceeds_target_visibility_ceiling")
        return None
    if target_ceiling == "group_public":
        allowed = {"group_public", "shareable", "bot_self"} if target_scope == "group" else {"group_public", "shareable"}
        if record_vis not in allowed:
            return ScopeDecision(False, "exceeds_target_visibility_ceiling")
        return None
    if target_ceiling == "private_pair":
        if record_vis not in {"private_pair", "shareable", "bot_self", "group_public"}:
            return ScopeDecision(False, "exceeds_target_visibility_ceiling")
        return None
    return ScopeDecision(False, "target_visibility_closed")


def can_dedup_merge(
    existing_env: ScopeEnvelope | None,
    incoming_env: ScopeEnvelope | None,
    *,
    existing_sensitivity: str = "private",
    incoming_sensitivity: str = "private",
    existing_validity: str = "active",
    incoming_validity: str = "active",
    require_persona: bool = False,
) -> ScopeDecision:
    """Decide whether an incoming memory may safely merge into an existing row.

    Enforces:
    - Both sides must be valid, active envelopes (never reuse archived/superseded rows).
    - Exact alignment on bot, persona, scope, visibility, group (for groups), and
      platform family (strictly forbidding ``private_pair`` <-> ``group_public`` merges).
    - Strict session alignment when either envelope enables ``strict_session_only``.
    - Monotonic non-decreasing sensitivity returned in ``decision.merged_sensitivity``.
    """
    if not isinstance(existing_env, ScopeEnvelope) or not isinstance(
        incoming_env, ScopeEnvelope
    ):
        return ScopeDecision(False, "envelope_missing")
    if existing_env.has_attribution_conflict or incoming_env.has_attribution_conflict:
        return ScopeDecision(False, "attribution_conflict")

    norm_existing_validity = _normalize_validity(existing_validity)
    if norm_existing_validity not in ACTIVE_VALIDITY_STATUSES:
        return ScopeDecision(
            False, f"existing_validity:{norm_existing_validity or 'empty'}"
        )
    norm_incoming_validity = _normalize_validity(incoming_validity)
    if norm_incoming_validity not in ACTIVE_VALIDITY_STATUSES:
        return ScopeDecision(
            False, f"incoming_validity:{norm_incoming_validity or 'empty'}"
        )

    bp = existing_env.check_bot_and_persona(
        incoming_env, require_persona=require_persona
    )
    if not bp.allowed:
        return bp

    if existing_env.scope not in VALID_SCOPES or incoming_env.scope not in VALID_SCOPES:
        return ScopeDecision(False, "invalid_scope")
    if existing_env.scope != incoming_env.scope:
        return ScopeDecision(False, "scope_mismatch")

    existing_vis = existing_env.visibility_ceiling
    incoming_vis = incoming_env.visibility_ceiling
    if existing_vis not in VISIBILITY_LEVELS or incoming_vis not in VISIBILITY_LEVELS:
        return ScopeDecision(False, "invalid_visibility")
    if existing_vis != incoming_vis:
        return ScopeDecision(False, "visibility_mismatch")
    if (existing_env.scope == "private" and existing_vis == "group_public") or (
        existing_env.scope == "group" and existing_vis == "private_pair"
    ):
        return ScopeDecision(False, "scope_visibility_inconsistent")

    if existing_env.scope == "group":
        if not existing_env.group_id or not incoming_env.group_id:
            return ScopeDecision(False, "group_id_missing")
        if existing_env.group_id != incoming_env.group_id:
            return ScopeDecision(False, "group_mismatch")
    else:
        if existing_env.group_id or incoming_env.group_id:
            return ScopeDecision(False, "private_group_id_forbidden")

    if not existing_env.platform_family or not incoming_env.platform_family:
        return ScopeDecision(False, "platform_family_missing")
    if existing_env.platform_family != incoming_env.platform_family:
        return ScopeDecision(False, "platform_family_mismatch")

    strict_err = _check_strict_session(existing_env, incoming_env)
    if strict_err is not None:
        return strict_err

    merged_sens = monotonic_sensitivity(existing_sensitivity, incoming_sensitivity)
    return ScopeDecision(True, "dedup_merge_allowed", merged_sensitivity=merged_sens)


def can_project_to_scope(
    record_env: ScopeEnvelope | None,
    target_env: ScopeEnvelope | None,
    *,
    record_sensitivity: str = "internal",
    record_validity: str = "active",
    allow_group_public_in_private: bool = False,
    allow_bot_self_everywhere: bool = True,
    allow_same_person_cross_group: bool = False,
    is_same_person: bool = False,
    explicit_person_linked: bool = False,
    is_private_relation: bool = False,
    require_persona: bool = False,
) -> ScopeDecision:
    """Decide whether a record may be projected into ``target_env``.

    Enforces:
    - Default-deny on missing/invalid envelopes, non-active validity, ``restricted``
      sensitivity, or ``internal``/closed visibility.
    - Group targets unconditionally block ``private_pair``, private relation/profile
      fields (``is_private_relation=True``), ``private``/``restricted`` sensitivity,
      and cross-bot/cross-persona/cross-platform ``shareable`` leakage.
    - Strict session isolation overrides all cross-window/linked allowances.
    """
    if not isinstance(record_env, ScopeEnvelope) or not isinstance(
        target_env, ScopeEnvelope
    ):
        return ScopeDecision(False, "envelope_missing")
    if record_env.has_attribution_conflict or target_env.has_attribution_conflict:
        return ScopeDecision(False, "attribution_conflict")

    norm_validity = _normalize_validity(record_validity)
    if norm_validity not in ACTIVE_VALIDITY_STATUSES:
        return ScopeDecision(False, f"validity:{norm_validity or 'empty'}")

    sens = normalize_sensitivity(record_sensitivity)
    if sens == "restricted":
        return ScopeDecision(False, "sensitivity_restricted")

    if target_env.scope not in VALID_SCOPES:
        return ScopeDecision(False, "target_scope_invalid")
    if target_env.scope == "group" and not target_env.group_id:
        return ScopeDecision(False, "target_group_id_missing")

    record_vis = record_env.visibility_ceiling
    if record_vis not in VISIBILITY_LEVELS:
        return ScopeDecision(False, "record_visibility_invalid")
    if record_vis == "internal":
        return ScopeDecision(False, "internal_visibility")

    strict_err = _check_strict_session(record_env, target_env)
    if strict_err is not None:
        return strict_err

    if target_env.scope == "group":
        if record_vis == "private_pair":
            return ScopeDecision(False, "private_pair_not_allowed_in_group")
        if is_private_relation:
            return ScopeDecision(False, "group_blocks_private_relation")
        if sens == "private":
            return ScopeDecision(False, "group_blocks_private_sensitivity")

    ceiling_err = _check_target_ceiling(
        record_vis,
        target_env.visibility_ceiling,
        target_scope=target_env.scope,
    )
    if ceiling_err is not None:
        return ceiling_err

    verified_private_link = bool(
        explicit_person_linked
        and record_vis == "private_pair"
        and record_env.scope == "private"
        and target_env.scope == "private"
    )
    if verified_private_link:
        # Even explicit person links require concrete bot attribution and
        # identical persona boundaries; only cross-bot/cross-platform checks relax.
        if not record_env.owner_bot_id or not target_env.owner_bot_id:
            return ScopeDecision(False, "owner_bot_missing")
        if require_persona and (not record_env.persona_id or not target_env.persona_id):
            return ScopeDecision(False, "persona_missing")
        if record_env.persona_id != target_env.persona_id:
            if record_env.persona_id and not target_env.persona_id:
                return ScopeDecision(False, "persona_context_missing")
            if not record_env.persona_id and target_env.persona_id:
                return ScopeDecision(False, "persona_record_missing")
            return ScopeDecision(False, "persona_mismatch")
        return ScopeDecision(True, "explicit_linked_person")

    bp = record_env.check_bot_and_persona(
        target_env, require_persona=require_persona
    )
    if not bp.allowed:
        return bp

    if not record_env.platform_family or not target_env.platform_family:
        return ScopeDecision(False, "platform_family_missing")
    if record_env.platform_family != target_env.platform_family:
        return ScopeDecision(False, "other_platform")

    if record_vis == "shareable":
        return ScopeDecision(True, "shareable")

    if record_vis == "bot_self":
        if not allow_bot_self_everywhere:
            return ScopeDecision(False, "bot_self_disabled")
        return ScopeDecision(True, "bot_self")

    if record_vis == "private_pair":
        if target_env.scope != "private":
            return ScopeDecision(False, "private_pair_not_allowed_in_group")
        if record_env.scope != "private":
            return ScopeDecision(False, "private_pair_requires_private_record")
        if (
            record_env.session_id
            and target_env.session_id
            and record_env.session_id == target_env.session_id
        ):
            return ScopeDecision(True, "same_private_session")
        if is_same_person:
            return ScopeDecision(True, "same_private_person")
        return ScopeDecision(False, "other_private_pair")

    if record_vis == "group_public":
        if record_env.scope != "group" or not record_env.group_id:
            return ScopeDecision(False, "group_public_missing_group_id")
        if target_env.scope == "group":
            if record_env.group_id == target_env.group_id:
                return ScopeDecision(True, "same_group")
            if allow_same_person_cross_group and is_same_person:
                return ScopeDecision(True, "same_person_other_group")
            return ScopeDecision(False, "other_group_public")
        if allow_group_public_in_private:
            return ScopeDecision(True, "group_public_allowed_in_private")
        return ScopeDecision(False, "group_public_blocked_in_private")

    return ScopeDecision(False, f"unknown_visibility:{record_vis}")


def can_traverse_graph_edge(
    edge_env: ScopeEnvelope | None,
    query_env: ScopeEnvelope | None,
    *,
    edge_sensitivity: str = "internal",
    source_validity: str = "active",
    allow_group_public_in_private: bool = False,
    require_persona: bool = False,
) -> ScopeDecision:
    """Hard scope/bot/persona/visibility gate for 1-hop knowledge-graph expansion.

    Prevents private entities, archived/deleted zombie edges, foreign-group edges,
    cross-bot edges, and cross-persona edges from leaking into graph query terms.
    """
    if not isinstance(edge_env, ScopeEnvelope) or not isinstance(
        query_env, ScopeEnvelope
    ):
        return ScopeDecision(False, "envelope_missing")
    if edge_env.has_attribution_conflict or query_env.has_attribution_conflict:
        return ScopeDecision(False, "attribution_conflict")

    norm_validity = _normalize_validity(source_validity)
    if norm_validity not in ACTIVE_VALIDITY_STATUSES:
        return ScopeDecision(False, f"source_validity:{norm_validity or 'empty'}")

    sens = normalize_sensitivity(edge_sensitivity)
    if sens == "restricted":
        return ScopeDecision(False, "sensitivity_restricted")

    if edge_env.scope not in VALID_SCOPES or query_env.scope not in VALID_SCOPES:
        return ScopeDecision(False, "invalid_scope")

    if query_env.scope == "group":
        if not query_env.group_id:
            return ScopeDecision(False, "query_group_id_missing")
        if sens == "private":
            return ScopeDecision(False, "group_blocks_private_sensitivity")

    edge_vis = edge_env.visibility_ceiling
    if edge_vis not in VISIBILITY_LEVELS or edge_vis == "internal":
        return ScopeDecision(False, "edge_visibility_denied")

    query_vis = query_env.visibility_ceiling
    if query_vis not in VISIBILITY_LEVELS or query_vis == "internal":
        return ScopeDecision(False, "query_visibility_closed")

    bp = edge_env.check_bot_and_persona(
        query_env, require_persona=require_persona
    )
    if not bp.allowed:
        return bp

    if not edge_env.platform_family or not query_env.platform_family:
        return ScopeDecision(False, "platform_family_missing")
    if edge_env.platform_family != query_env.platform_family:
        return ScopeDecision(False, "other_platform")

    strict_err = _check_strict_session(edge_env, query_env)
    if strict_err is not None:
        return strict_err

    if query_env.scope == "group" and edge_vis in {"private_pair", "bot_self"}:
        return ScopeDecision(False, "group_blocks_non_public_edge")

    if query_vis == "shareable" and edge_vis != "shareable":
        return ScopeDecision(False, "exceeds_query_visibility_ceiling")
    if query_vis == "bot_self" and edge_vis not in {"bot_self", "shareable"}:
        return ScopeDecision(False, "exceeds_query_visibility_ceiling")
    if query_vis == "group_public" and edge_vis not in {"group_public", "shareable"}:
        return ScopeDecision(False, "exceeds_query_visibility_ceiling")

    if query_env.scope == "group":
        if edge_vis == "group_public":
            if edge_env.scope != "group" or not edge_env.group_id:
                return ScopeDecision(False, "edge_group_id_missing")
            if edge_env.group_id != query_env.group_id:
                return ScopeDecision(False, "other_group_edge")
            return ScopeDecision(True, "same_group_edge")
        if edge_vis == "shareable":
            if edge_env.scope == "group":
                if not edge_env.group_id:
                    return ScopeDecision(False, "edge_group_id_missing")
                if edge_env.group_id != query_env.group_id:
                    return ScopeDecision(False, "other_group_edge")
            return ScopeDecision(True, "shareable_edge")
        return ScopeDecision(False, "group_blocks_non_public_edge")

    # query_env.scope == "private"
    if edge_vis == "private_pair":
        if edge_env.scope != "private":
            return ScopeDecision(False, "private_edge_requires_private_scope")
        if not edge_env.session_id or not query_env.session_id:
            return ScopeDecision(False, "private_session_id_missing")
        if edge_env.session_id != query_env.session_id:
            return ScopeDecision(False, "other_private_session_edge")
        return ScopeDecision(True, "same_private_session_edge")

    if edge_vis == "group_public":
        if edge_env.scope != "group" or not edge_env.group_id:
            return ScopeDecision(False, "edge_group_id_missing")
        if not allow_group_public_in_private:
            return ScopeDecision(False, "group_public_blocked_in_private")
        return ScopeDecision(True, "group_public_edge_allowed_in_private")

    if edge_vis == "bot_self":
        return ScopeDecision(True, "bot_self_edge")

    if edge_vis == "shareable":
        return ScopeDecision(True, "shareable_edge")

    return ScopeDecision(False, f"unknown_visibility:{edge_vis}")


__all__ = [
    "ACTIVE_VALIDITY_STATUSES",
    "SENSITIVITY_RANK",
    "VALID_SCOPES",
    "VISIBILITY_LEVELS",
    "ScopeDecision",
    "ScopeEnvelope",
    "can_dedup_merge",
    "can_project_to_scope",
    "can_traverse_graph_edge",
    "extract_explicit_owner_bot_id",
    "extract_specific_bot_ids",
    "monotonic_sensitivity",
    "normalize_owner_bot_id",
    "normalize_persona_id",
    "normalize_platform_family",
    "normalize_scope",
    "normalize_sensitivity",
    "normalize_visibility",
]
