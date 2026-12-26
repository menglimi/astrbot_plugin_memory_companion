"""Pure-WebChat native owner identity & smart window tiering helpers.

Preserves AstrBot WebChatAdapter's genuine native ``self_id == "webchat"`` on
``platform == "webchat"`` while leaving every other platform's anti-echo guards
unchanged, and applies zero-clutter tiering to ``webchat!`` memory windows:

- Multi-platform users (who already have non-WebChat real chat windows such as
  QQ / WeChat / Telegram): unbound throwaway ``webchat!`` sessions stay hidden
  as ``webchat_ephemeral`` (``is_system=True``), while explicitly bound or
  ACL-authorized ``webchat!`` targets are promoted cleanly.
- Pure-WebChat users (zero non-WebChat real chat windows): active non-empty
  ``webchat!`` windows are promoted to first-class ``private`` windows
  (``is_system=False``) with clean ``WebChat · {username}`` display titles.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from .models import clean_text

COMPANION_SOURCE_PLUGINS: frozenset[str] = frozenset(
    {"astrbot_plugin_private_companion", "private_companion", "PrivateCompanion"}
)
_PRIVATE_COMPANION_ROOT = "astrbot_plugin_private_companion"
_PRIVATE_COMPANION_NAMES = frozenset({"PrivateCompanion", "private_companion"})
_LEGACY_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
)
_CONFIG_BOUND_KEYS: tuple[str, ...] = (
    "scope_control.webchat_bound_targets",
    "scope_control.promoted_webchat_windows",
    "private_companion_bridge.bound_webchat_targets",
)


def is_native_webchat_owner_bot(owner_bot_id: Any, platform: Any = "") -> bool:
    """Return True iff ``owner_bot_id`` is WebChatAdapter's native ``webchat`` self_id."""
    if clean_text(owner_bot_id, 160).casefold() != "webchat":
        return False
    return clean_text(platform, 80).casefold() == "webchat"


def is_webchat_window_identity(scope: str, target_id: str, session_id: str = "") -> bool:
    """Return True iff the window belongs to AstrBot WebChat (excluding raw legacy UUIDs)."""
    if clean_text(scope, 40).lower() != "private":
        return False
    tid_lower = clean_text(target_id, 160).lower()
    sess_lower = clean_text(session_id, 200).lower()
    if not tid_lower and not sess_lower:
        return False
    synthetic_prefixes = (
        "bot_personal:",
        "private_companion:",
        "private_companion_v2:",
        "together_companion:",
    )
    if (
        tid_lower.startswith(synthetic_prefixes)
        or sess_lower.startswith(synthetic_prefixes)
        or "live2d" in sess_lower
    ):
        return False
    return (
        "webchat!" in tid_lower
        or tid_lower.startswith("webchat:")
        or sess_lower.startswith("webchat:")
        or "webchat!" in sess_lower
    )


def parse_webchat_target(target_id: str, session_id: str = "") -> tuple[str, str]:
    """Extract ``(username, conversation_id)`` from a WebChat target_id or session_id."""
    for raw in (target_id, session_id):
        text = clean_text(raw, 200)
        if not text:
            continue
        idx = text.lower().find("webchat!")
        if idx >= 0:
            tail = text[idx + len("webchat!") :]
            parts = tail.split("!")
            user_part = parts[0].strip() if len(parts) >= 1 else ""
            cid_part = parts[1].strip() if len(parts) >= 2 else ""
            if user_part:
                return user_part, cid_part
    tid = clean_text(target_id, 160)
    if tid and not tid.lower().startswith("webchat:"):
        return tid, ""
    return "", ""


def classify_window_category(
    scope: str,
    target_id: str,
    session_id: str = "",
    *,
    bot_personal_only: bool = False,
    promote_webchat: bool = False,
) -> tuple[str, bool]:
    """Classify a memory bucket into a user-facing window category and system flag.

    Returns ``(window_category, is_system)`` where ``window_category`` is one of:
    ``group``, ``private``, ``bot_personal_archive``, ``companion_bridge``,
    ``webchat_ephemeral``.
    """
    scope_clean = clean_text(scope, 40).lower()
    if scope_clean == "group":
        return "group", False
    tid = clean_text(target_id, 160)
    tid_lower = tid.lower()
    sess_lower = clean_text(session_id, 200).lower()
    if (
        bot_personal_only
        or tid_lower.startswith("bot_personal:")
        or sess_lower.startswith("bot_personal:")
    ):
        return "bot_personal_archive", True
    if (
        tid_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:"))
        or sess_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:"))
        or "live2d" in sess_lower
    ):
        return "companion_bridge", True
    if is_webchat_window_identity(scope_clean, tid, sess_lower):
        if promote_webchat:
            return "private", False
        return "webchat_ephemeral", True
    if bool(_LEGACY_UUID_RE.fullmatch(tid)):
        return "webchat_ephemeral", True
    return "private", False


def friendly_window_display_name(
    scope: str,
    target_id: str,
    *,
    target_name: str = "",
    label: str = "",
    window_category: str = "",
    session_id: str = "",
    known_user_names: Mapping[str, str] | None = None,
    clean_name_fn: Callable[[Any], str] | None = None,
    disambiguate_webchat: bool = False,
) -> str:
    """Build a clean, human-readable title for any real or synthetic window."""
    tid = clean_text(target_id, 160)
    names = known_user_names or {}
    cleaner = clean_name_fn if callable(clean_name_fn) else (lambda v: clean_text(v, 120))
    category = clean_text(window_category, 40) or classify_window_category(scope, tid, session_id)[0]
    is_promoted_webchat = category == "private" and is_webchat_window_identity(scope, tid, session_id)

    if is_promoted_webchat:
        user_part, cid_part = parse_webchat_target(tid, session_id)
        cleaned_label = cleaner(label)
        if cleaned_label and cleaned_label != tid and not cleaned_label.lower().startswith(("webchat!", "webchat:")):
            if user_part and cleaned_label != user_part:
                return cleaned_label
        cleaned_target = cleaner(target_name)
        if cleaned_target and (
            cleaned_target == tid or cleaned_target.lower().startswith(("webchat!", "webchat:"))
        ):
            cleaned_target = ""
        display_user = cleaned_target or names.get(user_part) or user_part
        if display_user:
            if display_user.startswith("WebChat · "):
                return display_user
            if disambiguate_webchat and cid_part:
                return f"WebChat · {display_user} ({cid_part[:6]})"
            return f"WebChat · {display_user}"
        return f"WebChat · {tid[:8]}" if tid else "WebChat"

    for candidate in (label, target_name):
        cleaned = cleaner(candidate)
        if cleaned and cleaned != tid:
            return cleaned
    if category == "bot_personal_archive":
        digest = tid.split(":", 1)[1] if ":" in tid else tid
        short = digest[:4] if len(digest) >= 4 else digest
        return f"Bot 自我日程归档 #{short}" if short else "Bot 自我日程归档"
    if category == "companion_bridge":
        lower = tid.lower()
        if lower.startswith("private_companion_v2:proactive:"):
            uid = tid.split(":", 2)[2].strip()
            owner_name = names.get(uid) or uid
            return f"主动陪伴通道 · {owner_name}" if owner_name else "主动陪伴通道"
        if lower.startswith("together_companion:"):
            uid = tid.split(":", 1)[1].strip()
            owner_name = names.get(uid) or uid
            return f"共同陪伴通道 · {owner_name}" if owner_name else "共同陪伴通道"
        if lower.startswith(("private_companion:", "private_companion_v2:")):
            tail = tid.split(":", 1)[1].strip()
            return f"陪伴联动通道 · {tail}" if tail else "陪伴联动通道"
        return f"外部联动通道 · {tid[:12]}" if tid else "外部联动通道"
    if category == "webchat_ephemeral":
        if "webchat!" in tid.lower():
            parts = tid.split("!")
            user_part = parts[1].strip() if len(parts) >= 2 else ""
            sess_part = parts[2].strip()[:6] if len(parts) >= 3 else ""
            if user_part and sess_part:
                return f"网页对话 · {user_part} ({sess_part})"
            if user_part:
                return f"网页对话 · {user_part}"
        return f"网页临时会话 · {tid[:8]}" if tid else "网页临时会话"
    return tid or "未命名窗口"


def has_external_real_windows(buckets: Sequence[Mapping[str, Any]]) -> bool:
    """Return True iff ``buckets`` contains at least one non-system, non-WebChat real chat window."""
    for bucket in buckets:
        scope = clean_text(bucket.get("scope"), 40).lower()
        tid = clean_text(bucket.get("target_id") or bucket.get("id"), 160)
        if scope not in {"private", "group"} or not tid:
            continue
        sess = clean_text(bucket.get("sample_session_id"), 200)
        bot_personal_only = bool(bucket.get("is_bot_personal_only"))
        _cat, is_sys = classify_window_category(
            scope,
            tid,
            sess,
            bot_personal_only=bot_personal_only,
            promote_webchat=False,
        )
        if not is_sys:
            return True
    return False


def normalize_explicit_webchat_targets(
    targets: Iterable[Any] | None,
) -> tuple[frozenset[str], frozenset[str]]:
    """Split explicit WebChat target tokens into ``(exact_ids, user_prefixes)`` (casefolded)."""
    exact_ids: set[str] = set()
    user_prefixes: set[str] = set()
    if not targets:
        return frozenset(), frozenset()
    for raw in targets:
        token = clean_text(raw, 200)
        if not token:
            continue
        lowered = token.casefold()
        if lowered.startswith("webchat:"):
            rest = token.split(":", 1)[1].strip()
            if ":" not in rest and "!" not in rest and rest:
                user_prefixes.add(rest.casefold())
                exact_ids.add(lowered)
                continue
        if lowered.startswith("webchat!"):
            parts = token.split("!")
            if len(parts) == 2 and parts[1].strip():
                user_prefixes.add(parts[1].strip().casefold())
                exact_ids.add(lowered)
                continue
        exact_ids.add(lowered)
    return frozenset(exact_ids), frozenset(user_prefixes)


def is_webchat_target_explicitly_bound(
    target_id: str,
    session_id: str = "",
    *,
    exact_ids: frozenset[str] = frozenset(),
    user_prefixes: frozenset[str] = frozenset(),
    companion_bound_count: int = 0,
) -> bool:
    """Return True iff a specific WebChat window is explicitly bound or ACL-authorized."""
    if int(companion_bound_count or 0) > 0:
        return True
    tid_cf = clean_text(target_id, 160).casefold()
    sess_cf = clean_text(session_id, 200).casefold()
    if tid_cf and tid_cf in exact_ids:
        return True
    if sess_cf and sess_cf in exact_ids:
        return True
    if user_prefixes:
        username, _cid = parse_webchat_target(target_id, session_id)
        if username and username.casefold() in user_prefixes:
            return True
    return False


def read_acl_webchat_overrides_sync(
    conn: sqlite3.Connection,
) -> tuple[frozenset[str], frozenset[str]]:
    """Read explicit WebChat ACL policies and enabled allow rules from SQLite."""
    allowed: set[str] = set()
    disabled: set[str] = set()
    try:
        pol_rows = conn.execute(
            """
            SELECT window_id, capture_enabled, recall_enabled
            FROM memory_acl_policies
            WHERE window_scope='private'
              AND (lower(window_id) LIKE '%webchat!%' OR lower(window_id) LIKE 'webchat:%')
            """
        ).fetchall()
        for row in pol_rows:
            wid = clean_text(row[0], 160)
            if not wid:
                continue
            cap = row[1]
            rec = row[2]
            if cap == 0 and rec == 0:
                disabled.add(wid.casefold())
            else:
                allowed.add(wid.casefold())
    except sqlite3.OperationalError:
        pass
    try:
        rule_rows = conn.execute(
            """
            SELECT owner_scope, owner_id, reader_scope, reader_id
            FROM memory_acl_rules
            WHERE enabled=1 AND effect='allow'
              AND (
                  (owner_scope='private' AND (lower(owner_id) LIKE '%webchat!%' OR lower(owner_id) LIKE 'webchat:%'))
                  OR
                  (reader_scope='private' AND (lower(reader_id) LIKE '%webchat!%' OR lower(reader_id) LIKE 'webchat:%'))
              )
            """
        ).fetchall()
        for row in rule_rows:
            for sc, wid in ((row[0], row[1]), (row[2], row[3])):
                if clean_text(sc, 40).lower() == "private":
                    clean_wid = clean_text(wid, 160)
                    if clean_wid and is_webchat_window_identity("private", clean_wid):
                        allowed.add(clean_wid.casefold())
    except sqlite3.OperationalError:
        pass
    return frozenset(allowed), frozenset(disabled)


def _iter_target_tokens(raw: Any) -> Iterable[str]:
    if isinstance(raw, str):
        for piece in re.split(r"[\r\n,;]+", raw):
            cleaned = clean_text(piece, 200)
            if cleaned:
                yield cleaned
        return
    if isinstance(raw, (list, tuple, set, frozenset)):
        for item in raw:
            cleaned = clean_text(item, 200)
            if cleaned:
                yield cleaned


def collect_configured_webchat_targets(
    config: Any = None,
    plugin: Any = None,
) -> frozenset[str]:
    """Collect explicitly bound WebChat targets from plugin config or live companion plugin."""
    found: set[str] = set()
    getter = getattr(config, "get", None)
    if callable(getter):
        for key in _CONFIG_BOUND_KEYS:
            try:
                raw_val = getter(key, None)
            except Exception:
                raw_val = None
            for token in _iter_target_tokens(raw_val):
                found.add(token)

    context = getattr(plugin, "context", None)
    get_stars = getattr(context, "get_all_stars", None)
    if callable(get_stars):
        try:
            stars = get_stars() or ()
        except Exception:
            stars = ()
        for metadata in stars:
            if getattr(metadata, "activated", True) is not True:
                continue
            root = clean_text(getattr(metadata, "root_dir_name", ""), 120)
            name = clean_text(getattr(metadata, "name", ""), 120)
            if root != _PRIVATE_COMPANION_ROOT and name not in _PRIVATE_COMPANION_NAMES:
                continue
            star_cls = getattr(metadata, "star_cls", None)
            if star_cls is None:
                continue
            _extract_live_companion_webchat_targets(star_cls, found)
    return frozenset(found)


def _extract_live_companion_webchat_targets(star_cls: Any, found: set[str]) -> None:
    """Best-effort read-only discovery of active WebChat targets on private_companion."""
    try:
        star_cfg = getattr(star_cls, "config", None)
        if isinstance(star_cfg, Mapping):
            mh = star_cfg.get("multi_host")
            targets = mh.get("targets") if isinstance(mh, Mapping) else None
            if isinstance(targets, (list, tuple)):
                for item in targets:
                    if not isinstance(item, Mapping):
                        continue
                    plat = clean_text(
                        item.get("platform_id") or item.get("platform") or item.get("platform_family"),
                        80,
                    ).casefold()
                    if plat != "webchat":
                        continue
                    pid = clean_text(item.get("participant_id") or item.get("user_id"), 120)
                    sid = clean_text(item.get("session_id"), 200)
                    if sid:
                        found.add(sid)
                    if pid and pid != "*":
                        found.add(f"webchat:{pid}")
    except Exception:
        pass
    try:
        staging = getattr(star_cls, "staging", None)
        mh_getter = getattr(staging, "_multi_host", None)
        settings = mh_getter() if callable(mh_getter) else None
        targets = getattr(settings, "targets", None)
        if isinstance(targets, (list, tuple)):
            for target in targets:
                plat = clean_text(
                    getattr(target, "platform_id", "") or getattr(target, "platform", ""),
                    80,
                ).casefold()
                if plat != "webchat":
                    continue
                pid = clean_text(getattr(target, "participant_id", ""), 120)
                sid = clean_text(getattr(target, "session_id", ""), 200)
                if sid:
                    found.add(sid)
                if pid and pid != "*":
                    found.add(f"webchat:{pid}")
    except Exception:
        pass


def apply_webchat_window_tiering(
    buckets: list[dict[str, Any]],
    *,
    explicit_webchat_targets: Iterable[Any] | None = None,
    acl_allowed_webchat_ids: frozenset[str] = frozenset(),
    acl_disabled_webchat_ids: frozenset[str] = frozenset(),
    known_user_names: Mapping[str, str] | None = None,
    clean_name_fn: Callable[[Any], str] | None = None,
) -> list[dict[str, Any]]:
    """Apply smart Pure-WebChat vs Multi-Platform tiering onto cloned memory buckets."""
    external_exists = has_external_real_windows(buckets)
    cfg_exact, cfg_prefixes = normalize_explicit_webchat_targets(explicit_webchat_targets)
    acl_exact, acl_prefixes = normalize_explicit_webchat_targets(acl_allowed_webchat_ids)
    exact_ids = cfg_exact | acl_exact
    user_prefixes = cfg_prefixes | acl_prefixes

    decisions: list[tuple[int, bool, bool, str]] = []
    promoted_user_counts: dict[str, int] = {}

    for idx, bucket in enumerate(buckets):
        companion_cnt = int(bucket.pop("companion_bound_count", 0) or 0)
        scope = clean_text(bucket.get("scope"), 40).lower()
        tid = clean_text(bucket.get("target_id"), 160)
        sess = clean_text(bucket.get("sample_session_id"), 200)
        if bool(bucket.get("is_bot_personal_only")) or not is_webchat_window_identity(scope, tid, sess):
            continue
        tid_cf = tid.casefold()
        explicit_from_cfg_or_companion = is_webchat_target_explicitly_bound(
            tid,
            sess,
            exact_ids=cfg_exact,
            user_prefixes=cfg_prefixes,
            companion_bound_count=companion_cnt,
        )
        explicit_from_acl = (
            tid_cf not in acl_disabled_webchat_ids
            and is_webchat_target_explicitly_bound(
                tid,
                sess,
                exact_ids=acl_exact,
                user_prefixes=acl_prefixes,
            )
        )
        explicit_bound = explicit_from_cfg_or_companion or explicit_from_acl
        is_active = int(bucket.get("memory_count") or 0) > 0
        if external_exists:
            promote = explicit_bound
        else:
            promote = explicit_bound or (is_active and tid_cf not in acl_disabled_webchat_ids)
        username, _cid = parse_webchat_target(tid, sess)
        user_cf = username.casefold()
        if promote and user_cf:
            promoted_user_counts[user_cf] = promoted_user_counts.get(user_cf, 0) + 1
        decisions.append((idx, promote, explicit_bound, user_cf))

    for idx, promote, explicit_bound, user_cf in decisions:
        bucket = buckets[idx]
        scope = clean_text(bucket.get("scope"), 40).lower()
        tid = clean_text(bucket.get("target_id"), 160)
        sess = clean_text(bucket.get("sample_session_id"), 200)
        category, is_system = classify_window_category(
            scope,
            tid,
            sess,
            bot_personal_only=bool(bucket.get("is_bot_personal_only")),
            promote_webchat=promote,
        )
        bucket["window_category"] = category
        bucket["is_system"] = is_system
        if explicit_bound:
            bucket["webchat_bound"] = True
        else:
            bucket.pop("webchat_bound", None)
        bucket["display_name"] = friendly_window_display_name(
            scope,
            tid,
            target_name=clean_text(bucket.get("target_name"), 120),
            label=clean_text(bucket.get("label"), 120),
            window_category=category,
            session_id=sess,
            known_user_names=known_user_names,
            clean_name_fn=clean_name_fn,
            disambiguate_webchat=bool(promote and user_cf and promoted_user_counts.get(user_cf, 0) > 1),
        )
    return buckets


def finalize_bucket_tiering_sync(
    conn: sqlite3.Connection,
    buckets: list[dict[str, Any]],
    *,
    limit: int | None,
    explicit_webchat_targets: Iterable[Any] | None = None,
    clean_name_fn: Callable[[Any], str] | None = None,
) -> list[dict[str, Any]]:
    """Apply fresh ACL/companion WebChat tiering to cloned buckets before applying ``limit``."""
    has_webchat = any(
        not bool(b.get("is_bot_personal_only"))
        and is_webchat_window_identity(
            clean_text(b.get("scope"), 40),
            clean_text(b.get("target_id"), 160),
            clean_text(b.get("sample_session_id"), 200),
        )
        for b in buckets
    )
    if has_webchat:
        acl_allowed, acl_disabled = read_acl_webchat_overrides_sync(conn)
        known_user_names = {
            clean_text(b.get("target_id"), 160): clean_text(b.get("target_name"), 120)
            for b in buckets
            if clean_text(b.get("scope"), 40) == "private"
            and clean_text(b.get("target_id"), 160)
            and clean_text(b.get("target_name"), 120)
            and clean_text(b.get("target_name"), 120) != clean_text(b.get("target_id"), 160)
        }
        apply_webchat_window_tiering(
            buckets,
            explicit_webchat_targets=explicit_webchat_targets,
            acl_allowed_webchat_ids=acl_allowed,
            acl_disabled_webchat_ids=acl_disabled,
            known_user_names=known_user_names,
            clean_name_fn=clean_name_fn,
        )
    else:
        for b in buckets:
            b.pop("companion_bound_count", None)
    return buckets[: max(1, int(limit))] if limit is not None else buckets


def should_promote_referenced_webchat_window(
    scope: str,
    target_id: str,
    *,
    policies: Sequence[Mapping[str, Any]] = (),
    rules: Sequence[Mapping[str, Any]] = (),
    explicit_webchat_targets: Iterable[Any] | None = None,
) -> bool:
    """Return True iff a 0-memory referenced WebChat window has an explicit allow/policy/binding."""
    if not is_webchat_window_identity(scope, target_id):
        return False
    tid_cf = clean_text(target_id, 160).casefold()
    exact_ids, user_prefixes = normalize_explicit_webchat_targets(explicit_webchat_targets)
    if is_webchat_target_explicitly_bound(target_id, exact_ids=exact_ids, user_prefixes=user_prefixes):
        return True
    disabled = False
    for pol in policies:
        if (
            clean_text(pol.get("window_scope"), 40).lower() == "private"
            and clean_text(pol.get("window_id"), 160).casefold() == tid_cf
        ):
            if pol.get("capture_enabled") is False and pol.get("recall_enabled") is False:
                disabled = True
            else:
                return True
    if disabled:
        return False
    for rule in rules:
        if not bool(rule.get("enabled", True)) or clean_text(rule.get("effect"), 20).lower() != "allow":
            continue
        if (
            clean_text(rule.get("owner_scope"), 40).lower() == "private"
            and clean_text(rule.get("owner_id"), 160).casefold() == tid_cf
        ) or (
            clean_text(rule.get("reader_scope"), 40).lower() == "private"
            and clean_text(rule.get("reader_id"), 160).casefold() == tid_cf
        ):
            return True
    return False

