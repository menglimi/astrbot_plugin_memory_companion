"""Default-deny strongly typed privacy scope contract.

This module is intentionally pure and free of store/service dependencies so
every read, write, deduplication, projection, graph-expansion, and caching
boundary can enforce the exact same isolation semantics.

Every decision primitive fails closed when required ownership, scope, platform,
group, session, or visibility dimensions are missing, unknown, or conflicting.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


ACTIVE_VALIDITY_STATUS: str = "active"
ACTIVE_VALIDITY_STATUSES: frozenset[str] = frozenset({ACTIVE_VALIDITY_STATUS})
NON_RETRIEVABLE_VALIDITY_STATUSES: frozenset[str] = frozenset(
    {"superseded", "expired", "archived", "deleted", "quarantined"}
)
VALID_SCOPES: frozenset[str] = frozenset({"private", "group"})
VISIBILITY_LEVELS: frozenset[str] = frozenset(
    {"internal", "private_pair", "bot_self", "group_public", "shareable"}
)
GROUP_PUBLIC_VISIBILITIES: frozenset[str] = frozenset({"group_public", "shareable"})
PRIVATE_ONLY_VISIBILITIES: frozenset[str] = frozenset({"private_pair", "internal"})
SENSITIVITY_RANK: dict[str, int] = {
    "public": 0,
    "internal": 1,
    "private": 2,
    "restricted": 3,
}
_RANK_TO_SENSITIVITY: dict[int, str] = {
    rank: name for name, rank in SENSITIVITY_RANK.items()
}

_PLACEHOLDER_PLATFORMS: frozenset[str] = frozenset({"", "unknown", "default"})
_QQ_PLATFORM_ALIASES: frozenset[str] = frozenset(
    {"qq", "qqbot", "aiocqhttp", "onebot", "onebot_qq", "napcat", "go-cqhttp"}
)
QQ_PLATFORM_ALIASES: frozenset[str] = _QQ_PLATFORM_ALIASES
_PLACEHOLDER_BOT_IDS: frozenset[str] = frozenset(
    {"", "self", "unknown", "none", "null"}
)
_V2_DERIVED_HASH_RE = re.compile(r"^bot-[0-9a-f]{32}$", re.IGNORECASE)
_V2_SOURCE_PLUGIN_CF = "astrbot_plugin_private_companion"
_PLACEHOLDER_PERSONA_IDS: frozenset[str] = frozenset(
    {"", "[%none]", "none", "null", "unknown", "legacy"}
)
PRIVATE_ONLY_PROFILE_KEYS: frozenset[str] = frozenset(
    {
        "relation_label",
        "relation_address",
        "relation_note",
        "relation",
        "residence",
        "health",
        "boundary",
        "commitment",
        "birthday",
        "blood_type",
        "zodiac",
        "schedule",
        "dietary_restriction",
        "occupation",
        "education",
        "preference",
        "dislike",
        "habit",
    }
)
# Strict group-card whitelist for un-scoped global identities.profile:
# empty by design so no private identity profile dimension can ever leak into a group card.
GROUP_CARD_ALLOWED_PROFILE_KEYS: frozenset[str] = frozenset()
_MISSING = object()


def _clean_token(value: Any, limit: int = 160) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = value if type(value) is str else str(value)
    if not text:
        return ""
    text = text.strip()
    if len(text) > limit:
        return text[:limit]
    return text


def _read_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    obj_type = type(obj)
    if obj_type is dict:
        return obj.get(key, default)
    if getattr(obj_type, "__getitem__", None) is None:
        return getattr(obj, key, default)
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
    if type(raw) is dict:
        return raw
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


def _platform_family_from_casefold(raw_platform_cf: str) -> str:
    if raw_platform_cf in _PLACEHOLDER_PLATFORMS:
        return ""
    if raw_platform_cf in _QQ_PLATFORM_ALIASES:
        return "qq"
    return raw_platform_cf


def _normalize_owner_bot_id_with_platform(
    value: Any,
    raw_platform_cf: str,
    platform_family: str,
) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    bot_id = _clean_token(value, 160)
    if not bot_id:
        return ""
    lowered = bot_id.casefold()
    if lowered in _PLACEHOLDER_BOT_IDS:
        return ""
    if raw_platform_cf == "webchat" and lowered == "webchat":
        return bot_id
    if raw_platform_cf and lowered == raw_platform_cf:
        return ""
    if platform_family and lowered == platform_family:
        return ""
    return bot_id


def normalize_platform_family(value: Any) -> str:
    """Normalize adapter/product names without merging unrelated platforms.

    Placeholders (``""``, ``"unknown"``, ``"default"``) return ``""`` so
    fail-closed callers can reject unattributed platforms explicitly.
    """
    return _platform_family_from_casefold(_clean_token(value, 80).casefold())


def normalize_owner_bot_id(value: Any, platform: Any = None) -> str:
    """Normalize a concrete bot owner id; reject placeholders and platform echoes."""
    if value is None or value == "" or isinstance(value, bool):
        return ""
    bot_id = _clean_token(value, 160)
    if not bot_id:
        return ""
    lowered = bot_id.casefold()
    if lowered in _PLACEHOLDER_BOT_IDS:
        return ""
    raw_platform = _clean_token(platform, 80).casefold()
    if raw_platform == "webchat" and lowered == "webchat":
        return bot_id
    if raw_platform and lowered == raw_platform:
        return ""
    family = _platform_family_from_casefold(raw_platform) if raw_platform else ""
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


def max_sensitivity(*values: Any, default: str = "internal") -> str:
    """Monotonic sensitivity upgrade across any number of inputs."""
    best_rank = -1
    for raw in values:
        if raw is None or _clean_token(raw, 24) == "":
            continue
        normalized = normalize_sensitivity(raw, default="restricted")
        rank = SENSITIVITY_RANK.get(normalized, SENSITIVITY_RANK["restricted"])
        if rank > best_rank:
            best_rank = rank
    if best_rank < 0:
        return normalize_sensitivity(default, default="internal")
    return _RANK_TO_SENSITIVITY[best_rank]


def _parse_utc_moment(value: Any) -> datetime | None:
    text = _clean_token(value, 96)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_active_validity(
    validity_status: Any,
    lifecycle: Any = "",
    valid_to: Any = "",
    *,
    now: datetime | None = None,
) -> bool:
    """Return True iff the row is active, non-archived, and not past ``valid_to``."""
    if _clean_token(lifecycle, 40).casefold() == "archived":
        return False
    raw_status = _clean_token(validity_status, 32).casefold()
    status = raw_status or ACTIVE_VALIDITY_STATUS
    if status != ACTIVE_VALIDITY_STATUS:
        return False
    end_at = _parse_utc_moment(valid_to)
    if end_at is not None:
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if current >= end_at:
            return False
    return True


def extract_record_persona_id(record_or_meta: Any) -> str:
    """Extract normalized persona_id from a record, row, or metadata mapping."""
    if record_or_meta is None:
        return ""
    if isinstance(record_or_meta, Mapping):
        if "persona_id" in record_or_meta and not isinstance(
            record_or_meta.get("persona_id"), Mapping
        ):
            direct = normalize_persona_id(record_or_meta.get("persona_id"))
            if direct:
                return direct
        if "metadata" in record_or_meta:
            return normalize_persona_id(
                _extract_metadata(record_or_meta).get("persona_id")
            )
        return ""
    direct = normalize_persona_id(_read_field(record_or_meta, "persona_id", ""))
    if direct:
        return direct
    return normalize_persona_id(_extract_metadata(record_or_meta).get("persona_id"))


def extract_record_bot_ids(memory: Any) -> set[str]:
    """Compatibility alias returning a mutable set of concrete bot owner ids."""
    return set(extract_specific_bot_ids(memory))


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


def _is_harmless_v2_derived_meta_bot_id(
    meta_bot_id: str,
    sole_real_bot: str,
    *,
    raw_platform_cf: str = "",
    session_id: str = "",
    source_plugin_cf: str = "",
    v2_derived_hint: str = "",
    source_derived_hint: str = "",
    platform_instance_cf: str = "",
) -> bool:
    """Return True iff ``meta_bot_id`` is a harmless V2 derived alias of ``sole_real_bot``.

    Strictly fail-closed: NEVER exempts two distinct real bots (e.g. ``11111`` vs ``22222``
    or ``11111`` vs ``bot-22222``).
    """
    if not meta_bot_id or not sole_real_bot or meta_bot_id == sole_real_bot:
        return False
    low = meta_bot_id.casefold()
    if not low.startswith("bot-"):
        return False
    sole_cf = sole_real_bot.casefold()
    if _V2_DERIVED_HASH_RE.fullmatch(sole_real_bot):
        return False
    if not sole_cf.startswith("bot-") and low == f"bot-{sole_cf}":
        return True
    suffix = low[4:]
    sole_num = sole_cf[4:] if sole_cf.startswith("bot-") else sole_cf
    if suffix.isdigit() and sole_num.isdigit() and suffix != sole_num:
        return False
    if v2_derived_hint and low == v2_derived_hint.casefold():
        return True
    if source_derived_hint and low == source_derived_hint.casefold():
        return True
    if source_plugin_cf == _V2_SOURCE_PLUGIN_CF:
        if _V2_DERIVED_HASH_RE.fullmatch(meta_bot_id):
            return True
        if raw_platform_cf and low == f"bot-{raw_platform_cf}":
            return True
        if platform_instance_cf and low == f"bot-{platform_instance_cf}":
            return True
        if ":" in session_id:
            head = session_id.split(":", 1)[0].strip().casefold()
            if head and low == f"bot-{head}":
                return True
    return False


def _record_v2_derived_hints(record: Any, metadata: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    session_id = (
        _clean_token(_read_field(record, "session_id", ""), 200)
        or (_clean_token(metadata.get("session_id"), 200) if metadata else "")
    )
    source_plugin_cf = (
        _clean_token(_read_field(record, "source_plugin", ""), 80)
        or (_clean_token(metadata.get("source_plugin"), 80) if metadata else "")
    ).casefold()
    v2_derived_hint = (
        _clean_token(metadata.get("v2_derived_bot_id"), 160)
        or _clean_token(metadata.get("companion_original_bot_id"), 160)
        if metadata
        else ""
    )
    source_derived_hint = _clean_token(metadata.get("source_derived_bot_id"), 160) if metadata else ""
    platform_instance_cf = _clean_token(metadata.get("platform_instance_id"), 80).casefold() if metadata else ""
    return session_id, source_plugin_cf, v2_derived_hint, source_derived_hint, platform_instance_cf


def _extract_specific_bot_ids_parsed(
    record: Any,
    metadata: Mapping[str, Any],
    raw_platform_cf: str,
    platform_family: str,
    *,
    include_metadata_bot_id: bool = False,
) -> frozenset[str]:
    strict_ids: set[str] = set()

    def _add(target: set[str], raw: Any) -> None:
        cleaned = _normalize_owner_bot_id_with_platform(raw, raw_platform_cf, platform_family)
        if cleaned:
            target.add(cleaned)

    _add(strict_ids, _read_field(record, "owner_bot_id", ""))
    if metadata:
        _add(strict_ids, metadata.get("owner_bot_id"))

    subject = _read_field(record, "subject", None)
    if subject is not None and _clean_token(getattr(subject, "kind", ""), 32).casefold() == "bot":
        _add(strict_ids, getattr(subject, "id", ""))
    obj_entity = _read_field(record, "object", None)
    if obj_entity is not None and _clean_token(getattr(obj_entity, "kind", ""), 32).casefold() == "bot":
        _add(strict_ids, getattr(obj_entity, "id", ""))

    subj_kind = _read_field(record, "subject_kind", "")
    if subj_kind and _clean_token(subj_kind, 32).casefold() == "bot":
        _add(strict_ids, _read_field(record, "subject_id", ""))
    obj_kind = _read_field(record, "object_kind", "")
    if obj_kind and _clean_token(obj_kind, 32).casefold() == "bot":
        _add(strict_ids, _read_field(record, "object_id", ""))

    if not include_metadata_bot_id:
        return frozenset(strict_ids) if strict_ids else frozenset()

    full_ids = set(strict_ids)
    sole_real = next(iter(strict_ids)) if len(strict_ids) == 1 else ""
    session_id, source_plugin_cf, v2_derived_hint, source_derived_hint, platform_instance_cf = (
        _record_v2_derived_hints(record, metadata)
    )
    for raw in (
        metadata.get("bot_id") if metadata else None,
        _read_field(record, "bot_id", ""),
    ):
        cleaned = _normalize_owner_bot_id_with_platform(raw, raw_platform_cf, platform_family)
        if not cleaned:
            continue
        if sole_real and _is_harmless_v2_derived_meta_bot_id(
            cleaned,
            sole_real,
            raw_platform_cf=raw_platform_cf,
            session_id=session_id,
            source_plugin_cf=source_plugin_cf,
            v2_derived_hint=v2_derived_hint,
            source_derived_hint=source_derived_hint,
            platform_instance_cf=platform_instance_cf,
        ):
            continue
        full_ids.add(cleaned)
    return frozenset(full_ids) if full_ids else frozenset()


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
    raw_platform_cf = raw_platform.casefold() if raw_platform else ""
    platform_family = _platform_family_from_casefold(raw_platform_cf) if raw_platform_cf else ""
    return _extract_specific_bot_ids_parsed(
        record,
        metadata,
        raw_platform_cf,
        platform_family,
        include_metadata_bot_id=include_metadata_bot_id,
    )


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
    platform: str = ""
    user_id: str = ""

    def __post_init__(self) -> None:
        raw_platform = _clean_token(self.platform or self.platform_family, 80)
        norm_platform = normalize_platform_family(self.platform_family or raw_platform)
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
        object.__setattr__(self, "platform", raw_platform)
        object.__setattr__(self, "user_id", _clean_token(self.user_id, 120))

    @classmethod
    def _from_normalized(
        cls,
        *,
        owner_bot_id: str,
        persona_id: str,
        scope: str,
        platform_family: str,
        group_id: str,
        session_id: str,
        strict_session_only: bool,
        visibility_ceiling: str,
        has_attribution_conflict: bool,
        platform: str,
        user_id: str,
    ) -> ScopeEnvelope:
        """Fast internal constructor when every field is already canonicalized."""
        inst = object.__new__(cls)
        object.__setattr__(inst, "owner_bot_id", owner_bot_id)
        object.__setattr__(inst, "persona_id", persona_id)
        object.__setattr__(inst, "scope", scope)
        object.__setattr__(inst, "platform_family", platform_family)
        object.__setattr__(inst, "group_id", group_id)
        object.__setattr__(inst, "session_id", session_id)
        object.__setattr__(inst, "strict_session_only", strict_session_only)
        object.__setattr__(inst, "visibility_ceiling", visibility_ceiling)
        object.__setattr__(inst, "has_attribution_conflict", has_attribution_conflict)
        object.__setattr__(inst, "platform", platform)
        object.__setattr__(inst, "user_id", user_id)
        return inst

    @property
    def visibility(self) -> str:
        return self.visibility_ceiling

    @property
    def is_group(self) -> bool:
        return self.scope == "group"

    @property
    def is_private(self) -> bool:
        return self.scope == "private"

    @classmethod
    def from_fields(
        cls,
        *,
        owner_bot_id: Any = "",
        persona_id: Any = "",
        scope: Any = "",
        visibility: Any = _MISSING,
        visibility_ceiling: Any = None,
        platform: Any = "",
        platform_family: Any = "",
        group_id: Any = "",
        session_id: Any = "",
        user_id: Any = "",
        strict_session_only: bool = False,
        has_attribution_conflict: bool = False,
    ) -> ScopeEnvelope:
        """Build a normalized ScopeEnvelope from explicit keyword fields."""
        clean_platform = _clean_token(platform, 80)
        clean_family = _clean_token(platform_family, 80) or clean_platform
        clean_scope = normalize_scope(scope)
        clean_group = _clean_token(group_id, 160) if clean_scope != "private" else ""
        if has_attribution_conflict:
            ceiling = ""
        elif visibility_ceiling is not None:
            ceiling = normalize_visibility(visibility_ceiling)
        elif visibility is not _MISSING:
            ceiling = normalize_visibility(visibility)
        elif clean_scope == "private":
            ceiling = "private_pair"
        elif clean_scope == "group":
            ceiling = "group_public"
        else:
            ceiling = ""
        return cls(
            owner_bot_id=owner_bot_id,
            persona_id=persona_id,
            scope=clean_scope,
            platform_family=clean_family,
            group_id=clean_group,
            session_id=session_id,
            strict_session_only=bool(strict_session_only),
            visibility_ceiling=ceiling,
            has_attribution_conflict=bool(has_attribution_conflict),
            platform=clean_platform,
            user_id=user_id,
        )

    @classmethod
    def from_context(
        cls,
        ctx: Any,
        *,
        visibility_ceiling: str | None = None,
        owner_bot_id: Any = None,
        visibility: Any = None,
    ) -> ScopeEnvelope:
        """Build a normalized ScopeEnvelope from a ``SessionContext`` or mapping."""
        eff_ceiling = visibility_ceiling if visibility_ceiling is not None else visibility
        if ctx is None:
            return cls(
                owner_bot_id=owner_bot_id or "",
                visibility_ceiling=eff_ceiling if eff_ceiling is not None else "internal",
            )
        if isinstance(ctx, cls):
            override_bot = (
                normalize_owner_bot_id(owner_bot_id, platform=ctx.platform or ctx.platform_family)
                if owner_bot_id is not None and _clean_token(owner_bot_id, 160)
                else ""
            )
            if eff_ceiling is None and not override_bot:
                return ctx
            return cls(
                owner_bot_id=override_bot or ctx.owner_bot_id,
                persona_id=ctx.persona_id,
                scope=ctx.scope,
                platform_family=ctx.platform_family,
                group_id=ctx.group_id,
                session_id=ctx.session_id,
                strict_session_only=ctx.strict_session_only,
                visibility_ceiling=(
                    ctx.visibility_ceiling if eff_ceiling is None else eff_ceiling
                ),
                has_attribution_conflict=ctx.has_attribution_conflict,
                platform=ctx.platform,
                user_id=ctx.user_id,
            )
        raw_platform = (
            _clean_token(_read_field(ctx, "platform", ""), 80)
            or _clean_token(_read_field(ctx, "platform_family", ""), 80)
        )
        raw_platform_cf = raw_platform.casefold() if raw_platform else ""
        platform_family = _platform_family_from_casefold(raw_platform_cf) if raw_platform_cf else ""
        bot_from_ctx = _normalize_owner_bot_id_with_platform(
            _read_field(ctx, "bot_id", ""), raw_platform_cf, platform_family
        )
        bot_from_owner = _normalize_owner_bot_id_with_platform(
            _read_field(ctx, "owner_bot_id", ""), raw_platform_cf, platform_family
        )
        override_bot = (
            _normalize_owner_bot_id_with_platform(owner_bot_id, raw_platform_cf, platform_family)
            if owner_bot_id is not None and _clean_token(owner_bot_id, 160)
            else ""
        )
        bot_conflict = bool(
            not override_bot
            and bot_from_ctx
            and bot_from_owner
            and bot_from_ctx != bot_from_owner
        )
        resolved_bot = "" if bot_conflict else (override_bot or bot_from_ctx or bot_from_owner)
        explicit_conflict = bool(_read_field(ctx, "has_attribution_conflict", False))
        has_conflict = bool(explicit_conflict or bot_conflict)
        scope = normalize_scope(_read_field(ctx, "scope", ""))
        group_id = _clean_token(_read_field(ctx, "group_id", ""), 160) if scope == "group" else ""
        if has_conflict:
            ceiling = ""
        elif eff_ceiling is not None:
            ceiling = normalize_visibility(eff_ceiling)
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
        return cls._from_normalized(
            owner_bot_id=resolved_bot,
            persona_id=normalize_persona_id(_read_field(ctx, "persona_id", "")),
            scope=scope,
            platform_family=platform_family,
            group_id=group_id,
            session_id=_clean_token(_read_field(ctx, "session_id", ""), 200),
            strict_session_only=bool(_read_field(ctx, "strict_session_only", False)),
            visibility_ceiling=ceiling,
            has_attribution_conflict=has_conflict,
            platform=raw_platform,
            user_id=_clean_token(_read_field(ctx, "user_id", ""), 120),
        )

    @classmethod
    def from_record_with_bot_ids(
        cls,
        record: Any,
        *,
        visibility_ceiling: str | None = None,
        strict_session_only: bool | None = None,
    ) -> tuple[ScopeEnvelope, frozenset[str]]:
        """Build a ``ScopeEnvelope`` and strict ``extract_specific_bot_ids(record)`` in one pass.

        Returns ``(envelope, strict_bot_ids)`` where ``strict_bot_ids`` matches
        ``extract_specific_bot_ids(record, include_metadata_bot_id=False)`` and
        ``envelope`` matches ``ScopeEnvelope.from_record(record, ...)``.
        """
        if record is None:
            return cls(visibility_ceiling="internal"), frozenset()
        if isinstance(record, cls):
            env = cls.from_record(
                record,
                visibility_ceiling=visibility_ceiling,
                strict_session_only=strict_session_only,
            )
            return env, extract_specific_bot_ids(record, include_metadata_bot_id=False)
        metadata = _extract_metadata(record)
        raw_platform = _extract_raw_platform(record, metadata)
        raw_platform_cf = raw_platform.casefold() if raw_platform else ""
        platform_family = _platform_family_from_casefold(raw_platform_cf) if raw_platform_cf else ""
        strict_bot_ids = _extract_specific_bot_ids_parsed(
            record,
            metadata,
            raw_platform_cf,
            platform_family,
            include_metadata_bot_id=False,
        )
        all_bot_ids: frozenset[str] = strict_bot_ids
        extra_meta = (
            _normalize_owner_bot_id_with_platform(
                metadata.get("bot_id"), raw_platform_cf, platform_family
            )
            if metadata
            else ""
        )
        extra_attr = _normalize_owner_bot_id_with_platform(
            _read_field(record, "bot_id", ""), raw_platform_cf, platform_family
        )
        if (extra_meta and extra_meta not in strict_bot_ids) or (
            extra_attr and extra_attr not in strict_bot_ids
        ):
            merged = set(strict_bot_ids)
            sole_real = next(iter(strict_bot_ids)) if len(strict_bot_ids) == 1 else ""
            rec_sid, rec_plugin_cf, v2_hint, src_hint, inst_cf = _record_v2_derived_hints(
                record, metadata
            )
            for candidate in (extra_meta, extra_attr):
                if not candidate:
                    continue
                if sole_real and _is_harmless_v2_derived_meta_bot_id(
                    candidate,
                    sole_real,
                    raw_platform_cf=raw_platform_cf,
                    session_id=rec_sid,
                    source_plugin_cf=rec_plugin_cf,
                    v2_derived_hint=v2_hint,
                    source_derived_hint=src_hint,
                    platform_instance_cf=inst_cf,
                ):
                    continue
                merged.add(candidate)
            all_bot_ids = frozenset(merged)
        bot_conflict = len(all_bot_ids) > 1
        owner_bot_id = next(iter(all_bot_ids)) if len(all_bot_ids) == 1 else ""

        direct_persona = normalize_persona_id(_read_field(record, "persona_id", ""))
        meta_persona = normalize_persona_id(metadata.get("persona_id")) if metadata else ""
        persona_conflict = bool(
            direct_persona and meta_persona and direct_persona != meta_persona
        )
        persona_id = "" if persona_conflict else (direct_persona or meta_persona)

        direct_scope = normalize_scope(_read_field(record, "scope", ""))
        meta_scope = normalize_scope(metadata.get("scope", "")) if metadata else ""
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
            or (_clean_token(metadata.get("group_id"), 160) if metadata else "")
        )
        session_id = (
            _clean_token(_read_field(record, "session_id", ""), 200)
            or (_clean_token(metadata.get("session_id"), 200) if metadata else "")
        )
        subject = _read_field(record, "subject", None)
        if subject is not None and _clean_token(getattr(subject, "kind", ""), 32).casefold() == "user":
            user_id = _clean_token(getattr(subject, "id", ""), 120)
        elif _clean_token(_read_field(record, "subject_kind", ""), 32).casefold() == "user":
            user_id = _clean_token(_read_field(record, "subject_id", ""), 120)
        else:
            user_id = _clean_token(_read_field(record, "user_id", ""), 120)
        if strict_session_only is not None:
            strict_flag = bool(strict_session_only)
        else:
            raw_strict = _read_field(record, "strict_session_only", None)
            if raw_strict is None and metadata:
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
                or (_clean_token(metadata.get("visibility"), 32) if metadata else "")
                or (_clean_token(metadata.get("visibility_ceiling"), 32) if metadata else "")
            )
            ceiling = normalize_visibility(raw_vis)

        return (
            cls._from_normalized(
                owner_bot_id=owner_bot_id,
                persona_id=persona_id,
                scope=scope,
                platform_family=platform_family,
                group_id=group_id,
                session_id=session_id,
                strict_session_only=strict_flag,
                visibility_ceiling=ceiling,
                has_attribution_conflict=has_conflict,
                platform=raw_platform,
                user_id=user_id,
            ),
            strict_bot_ids,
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

        Conflicting bot, persona, or scope attributions fail closed rather than
        picking an arbitrary side.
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
                platform=record.platform,
                user_id=record.user_id,
            )
        env, _ = cls.from_record_with_bot_ids(
            record,
            visibility_ceiling=visibility_ceiling,
            strict_session_only=strict_session_only,
        )
        return env

    @classmethod
    def from_row(cls, row: Any) -> ScopeEnvelope:
        """Build a ScopeEnvelope from a sqlite3.Row or mapping via ``from_record``."""
        return cls.from_record(row)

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

    def dedup_domain_key(
        self,
    ) -> tuple[str, str, str, str, str, str, bool, str]:
        """Hard isolation key for dedup/merge."""
        return (
            self.scope,
            self.visibility_ceiling,
            self.group_id,
            self.platform_family,
            self.owner_bot_id,
            self.persona_id,
            self.strict_session_only,
            self.session_id if self.strict_session_only else "",
        )

    def can_dedup_merge_with(self, other: ScopeEnvelope | None) -> bool:
        """Fail-closed dedup compatibility delegated to ``can_dedup_merge``."""
        if self.has_attribution_conflict:
            return False
        return can_dedup_merge(other, self).allowed

    def persona_matches(
        self,
        row_persona_id: Any,
        *,
        exact: bool = False,
        allow_legacy_empty: bool = False,
    ) -> bool:
        """Check whether ``row_persona_id`` aligns with ``self.persona_id``."""
        if self.has_attribution_conflict:
            return False
        target = normalize_persona_id(row_persona_id)
        current = self.persona_id
        if exact:
            return target == current
        if target:
            if not current:
                return False
            return target == current
        if not current:
            return True
        return bool(allow_legacy_empty)

    def bot_owner_allows(
        self,
        specific_bot_ids: Iterable[str] | str,
        *,
        row_platform: Any = "",
        allow_unattributed: bool = False,
    ) -> tuple[bool, str]:
        """Verify bot ownership against ``self.owner_bot_id`` (fail-closed default)."""
        if self.has_attribution_conflict:
            return False, "attribution_conflict"
        raw_platform_cf = _clean_token(row_platform, 80).casefold()
        platform_family = _platform_family_from_casefold(raw_platform_cf) if raw_platform_cf else ""
        if isinstance(specific_bot_ids, str):
            normalized = _normalize_owner_bot_id_with_platform(
                specific_bot_ids, raw_platform_cf, platform_family
            )
            bot_ids = {normalized} if normalized else set()
        elif not specific_bot_ids:
            bot_ids = set()
        else:
            bot_ids = {
                normalized
                for item in specific_bot_ids
                if (
                    normalized := _normalize_owner_bot_id_with_platform(
                        item, raw_platform_cf, platform_family
                    )
                )
            }
        if len(bot_ids) > 1:
            return False, "attribution_conflict"
        if not bot_ids:
            if allow_unattributed:
                return True, "no_specific_bot_owner"
            return False, "ambiguous_bot_owner"
        if not self.owner_bot_id:
            return False, "owner_bot_context_missing"
        if self.owner_bot_id in bot_ids:
            return True, "same_bot_owner"
        return False, "other_bot_owner"

    def relation_bucket_tuple(self) -> tuple[str, str, str, str]:
        """Unique bucket ``(bot_id, persona_id, scope, group_id)`` for relationship fields."""
        return (
            self.owner_bot_id,
            self.persona_id,
            self.scope,
            self.group_id if self.is_group else "",
        )

    def relation_bucket_key(self) -> str:
        return "|".join(self.relation_bucket_tuple())

    def allows_group_card_memory_row(self, row: Mapping[str, Any]) -> bool:
        """Defense-in-depth whitelist for memories rendered inside a group person card."""
        if self.has_attribution_conflict:
            return False
        if not isinstance(row, Mapping):
            return False
        row_env = ScopeEnvelope.from_row(row)
        if row_env.has_attribution_conflict:
            return False
        if not self.is_group:
            return True
        row_scope = normalize_scope(row.get("scope"))
        row_vis = normalize_visibility(row.get("visibility"))
        row_sensitivity = _clean_token(row.get("sensitivity"), 32).casefold()
        if row_sensitivity == "restricted":
            return False
        if row_vis:
            if row_vis not in GROUP_PUBLIC_VISIBILITIES:
                return False
        elif row_scope == "private":
            return False
        if row_scope == "private" and row_vis != "shareable":
            return False
        return True

    def allows_knowledge_node(
        self,
        node: ScopeEnvelope,
        *,
        allow_group_public_in_private: bool = False,
        allow_shared_seed: bool = False,
    ) -> bool:
        """Fail-closed graph node visibility unified onto ``can_traverse_graph_edge()``."""
        if not isinstance(node, ScopeEnvelope):
            return False
        if self.has_attribution_conflict or node.has_attribution_conflict:
            return False
        if node.visibility_ceiling == "internal":
            return False

        is_pure_unscoped = (
            not node.scope
            and not node.visibility_ceiling
            and not node.owner_bot_id
            and not node.persona_id
            and not node.group_id
            and not node.session_id
        )
        if allow_shared_seed and is_pure_unscoped:
            if self.strict_session_only and not self.session_id:
                return False
            return True

        if (
            not self.scope
            and not self.owner_bot_id
            and not self.persona_id
            and not self.group_id
            and not self.session_id
            and not self.strict_session_only
        ):
            if (
                node.scope == "private"
                or node.visibility_ceiling in PRIVATE_ONLY_VISIBILITIES
                or node.owner_bot_id
                or node.persona_id
            ):
                return False
            return True

        return can_traverse_graph_edge(
            node,
            self,
            edge_sensitivity="internal",
            source_validity="active",
            allow_group_public_in_private=allow_group_public_in_private,
            require_platform=bool(self.platform_family and node.platform_family),
        ).allowed

    def allows_knowledge_edge(
        self,
        edge: ScopeEnvelope,
        neighbor: ScopeEnvelope,
        *,
        source_memory_id: str = "",
        source_memory_env: ScopeEnvelope | None = None,
        source_memory_present: bool = False,
        source_memory_active: bool = True,
        source_memory_sensitivity: str = "",
        allow_group_public_in_private: bool = False,
    ) -> bool:
        """Hard 1-hop visibility check over edge + neighbor + source memory,
        unified onto ``can_traverse_graph_edge()`` semantics."""
        if not isinstance(edge, ScopeEnvelope) or not isinstance(
            neighbor, ScopeEnvelope
        ):
            return False
        if (
            self.has_attribution_conflict
            or edge.has_attribution_conflict
            or neighbor.has_attribution_conflict
            or (
                source_memory_env is not None
                and source_memory_env.has_attribution_conflict
            )
        ):
            return False

        has_source_memory = bool(_clean_token(source_memory_id, 120))
        effective_sens = (
            _clean_token(source_memory_sensitivity, 32).casefold() or "internal"
        )
        if has_source_memory:
            if not source_memory_present or not source_memory_active:
                return False
            if normalize_sensitivity(effective_sens) == "restricted":
                return False
            if source_memory_env is not None:
                if not can_traverse_graph_edge(
                    source_memory_env,
                    self,
                    edge_sensitivity=effective_sens,
                    source_validity="active",
                    allow_group_public_in_private=allow_group_public_in_private,
                    require_platform=bool(
                        self.platform_family and source_memory_env.platform_family
                    ),
                ).allowed:
                    return False

        if (
            not self.scope
            and not self.owner_bot_id
            and not self.persona_id
            and not self.group_id
            and not self.session_id
            and not self.strict_session_only
        ):
            if (
                edge.scope == "private"
                or edge.visibility_ceiling in PRIVATE_ONLY_VISIBILITIES
                or edge.owner_bot_id
                or edge.persona_id
            ):
                return False
            return self.allows_knowledge_node(
                neighbor,
                allow_group_public_in_private=allow_group_public_in_private,
                allow_shared_seed=False,
            )

        if not can_traverse_graph_edge(
            edge,
            self,
            edge_sensitivity=effective_sens if has_source_memory else "internal",
            source_validity="active",
            allow_group_public_in_private=allow_group_public_in_private,
            require_platform=bool(self.platform_family and edge.platform_family),
        ).allowed:
            return False

        return self.allows_knowledge_node(
            neighbor,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_shared_seed=False,
        )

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
    require_platform: bool = True,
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

    if require_platform:
        if not edge_env.platform_family or not query_env.platform_family:
            return ScopeDecision(False, "platform_family_missing")
        if edge_env.platform_family != query_env.platform_family:
            return ScopeDecision(False, "other_platform")
    elif (
        edge_env.platform_family
        and query_env.platform_family
        and edge_env.platform_family != query_env.platform_family
    ):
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
    "ACTIVE_VALIDITY_STATUS",
    "ACTIVE_VALIDITY_STATUSES",
    "GROUP_CARD_ALLOWED_PROFILE_KEYS",
    "GROUP_PUBLIC_VISIBILITIES",
    "NON_RETRIEVABLE_VALIDITY_STATUSES",
    "PRIVATE_ONLY_PROFILE_KEYS",
    "PRIVATE_ONLY_VISIBILITIES",
    "QQ_PLATFORM_ALIASES",
    "SENSITIVITY_RANK",
    "VALID_SCOPES",
    "VISIBILITY_LEVELS",
    "ScopeDecision",
    "ScopeEnvelope",
    "can_dedup_merge",
    "can_project_to_scope",
    "can_traverse_graph_edge",
    "extract_explicit_owner_bot_id",
    "extract_record_bot_ids",
    "extract_record_persona_id",
    "extract_specific_bot_ids",
    "is_active_validity",
    "max_sensitivity",
    "monotonic_sensitivity",
    "normalize_owner_bot_id",
    "normalize_persona_id",
    "normalize_platform_family",
    "normalize_scope",
    "normalize_sensitivity",
    "normalize_visibility",
]
