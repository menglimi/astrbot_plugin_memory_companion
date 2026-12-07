from __future__ import annotations

import asyncio
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from .importance import ImportanceEvaluator
from .models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    clean_text,
    is_valid_person_id,
    new_id,
    normalize_explicit_person_binding,
)
from .store import MemoryStore


CONTENT_COLUMNS = (
    "text",
    "content",
    "summary",
    "memory",
    "canonical_summary",
    "persona_summary",
    "page_content",
)
SESSION_COLUMNS = (
    "source_session_id",
    "session_id",
    "session",
    "origin",
    "unified_msg_origin",
)
PERSONA_COLUMNS = ("persona_id", "persona", "bot_id")
TIME_COLUMNS = ("created_at", "updated_at", "timestamp", "time", "last_accessed")
IMPORT_TABLE_PRIORITY = {
    "documents": 0,
}
DERIVED_TABLES = {"memory_atoms", "graph_entries", "messages"}
SKIP_TABLES = {
    "db_version",
    "migration_status",
    "memory_write_ops",
    "graph_edges",
    "graph_nodes",
    "graph_entry_nodes",
}
KNOWN_CANONICAL_PLATFORMS = frozenset(
    {
        "qq",
        "qqbot",
        "aiocqhttp",
        "onebot",
        "onebot_qq",
        "napcat",
        "go-cqhttp",
        "telegram",
        "discord",
        "feishu",
        "lark",
        "wechat",
        "wecom",
        "dingtalk",
        "kook",
        "slack",
        "webchat",
        "web",
        "line",
        "whatsapp",
        "matrix",
        "twitch",
        "bilibili",
    }
)
SYNTHETIC_PLATFORMS = frozenset(
    {
        "",
        "livingmemory",
        "default",
        "unknown",
        "global",
        "system",
        "local",
        "none",
        "null",
    }
)
_PLACEHOLDER_IDS = frozenset(
    {
        "",
        "unknown",
        "global",
        "none",
        "null",
        "self",
        "bot",
        "bot_self",
        "default",
    }
)
_PRIVATE_SCOPE_ALIASES = frozenset({"private", "private_pair", "friend", "direct", "dm"})
_GROUP_SCOPE_ALIASES = frozenset({"group", "group_public", "channel"})


@contextlib.contextmanager
def open_external_sqlite(path: Path) -> Iterator[sqlite3.Connection]:
    """Open an external SQLite database read-only and guarantee handle closure."""
    resolved = Path(path).resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    with contextlib.closing(conn):
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA mmap_size = 0")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA query_only = 1")
        yield conn


def invalidate_store_caches(store: Any, *, reason: str) -> None:
    """Invalidate vector/bucket/light/registered/Layer-2 caches after bulk mutations."""
    invalidate_vec = getattr(store, "invalidate_vector_caches_sync", None)
    if callable(invalidate_vec):
        invalidate_vec()
    else:
        vec_lock = getattr(store, "_vector_search_lock", None)
        if vec_lock is not None:
            with vec_lock:
                vec_cache = getattr(store, "_vector_search_cache", None)
                if isinstance(vec_cache, dict):
                    vec_cache.clear()
                corpus_cache = getattr(store, "_vector_corpus_cache", None)
                if isinstance(corpus_cache, dict):
                    corpus_cache.clear()
                if hasattr(store, "_vector_cache_sync_sig"):
                    store._vector_cache_sync_sig = None
                store._vector_cache_epoch = int(getattr(store, "_vector_cache_epoch", 0) or 0) + 1
        else:
            if hasattr(store, "_vector_cache_sync_sig"):
                store._vector_cache_sync_sig = None
            store._vector_cache_epoch = int(getattr(store, "_vector_cache_epoch", 0) or 0) + 1
    buckets_lock = getattr(store, "_buckets_cache_lock", None)
    if buckets_lock is not None:
        with buckets_lock:
            buckets_cache = getattr(store, "_buckets_cache", None)
            if isinstance(buckets_cache, dict):
                buckets_cache.clear()
    light_lock = getattr(store, "_record_light_cache_lock", None)
    light_cache = store.__dict__.get("_record_light_cache") if hasattr(store, "__dict__") else None
    if light_cache is not None and light_lock is not None:
        with light_lock:
            light_cache.clear()
    emb_cache = getattr(store, "_embedding_candidate_cache", None)
    if isinstance(emb_cache, dict):
        emb_cache.clear()
    if hasattr(store, "_embedding_candidate_cache_revision"):
        store._embedding_candidate_cache_revision = ""
    invalidate = getattr(store, "invalidate_registered_caches", None)
    if callable(invalidate):
        invalidate(reason=reason)
    notify_core = getattr(store, "_notify_core_memory_mutation_sync", None)
    if callable(notify_core):
        try:
            notify_core(reason=reason)
        except TypeError:
            notify_core()


def canonicalize_import_platform(raw_platform: Any) -> tuple[str, str]:
    """Normalize an imported platform token without causing cross-instance isolation.

    Returns ``(canonical_platform, source_platform_hint)``:
    - Known standard platforms stay lowercase (e.g. ``telegram``, ``aiocqhttp``).
    - Synthetic tokens (``livingmemory``, ``global``, ``unknown``) clear to ``""``.
    - Custom adapter instance IDs clear to ``""`` for auto-parsed legacy rows
      while preserving the original token in ``source_platform_hint``.
    """
    raw = clean_text(raw_platform, 80)
    if not raw:
        return "", ""
    lowered = raw.casefold()
    if lowered in SYNTHETIC_PLATFORMS:
        return "", "" if lowered in {"", "unknown", "default", "none", "null"} else raw
    if lowered in KNOWN_CANONICAL_PLATFORMS:
        return lowered, ""
    return "", raw


def _normalize_target_platform(raw_platform: Any) -> str:
    """Normalize an explicit BindingTarget platform (keeps real custom adapter names)."""
    raw = clean_text(raw_platform, 80)
    if not raw:
        return ""
    lowered = raw.casefold()
    if lowered in SYNTHETIC_PLATFORMS:
        return ""
    if lowered in KNOWN_CANONICAL_PLATFORMS:
        return lowered
    return raw


def _parse_single_session_string(raw_session: str) -> tuple[str, str, str]:
    """Parse one session/UMO string into ``(scope, target_id, raw_platform)``."""
    normalized = clean_text(raw_session, 200)
    if not normalized:
        return "unknown", "", ""
    lowered = normalized.lower()

    if lowered in {"global", "livingmemory:global"} or lowered.startswith("livingmemory:global:"):
        return "global", "", "livingmemory"
    if lowered.startswith("livingmemory:user:"):
        rest = normalized[len("livingmemory:user:") :].strip(":")
        if not rest:
            return "unknown", "", "livingmemory"
        if ":" in rest:
            plat, uid = rest.split(":", 1)
            return "private", clean_text(uid.rsplit(":", 1)[-1], 120), clean_text(plat, 80)
        return "private", clean_text(rest, 120), ""
    if lowered.startswith("livingmemory:group:"):
        rest = normalized[len("livingmemory:group:") :].strip(":")
        if not rest:
            return "unknown", "", "livingmemory"
        if ":" in rest:
            plat, gid = rest.split(":", 1)
            return "group", clean_text(gid.rsplit(":", 1)[-1], 120), clean_text(plat, 80)
        return "group", clean_text(rest, 120), ""

    prefix_platform = clean_text(normalized.split(":", 1)[0], 80) if ":" in normalized else ""
    for marker in (":groupmessage:", ":group:"):
        index = lowered.rfind(marker)
        if index >= 0:
            tail = normalized[index + len(marker) :].strip(":")
            if ":" in tail:
                sub_plat, gid = tail.rsplit(":", 1)
                eff_plat = clean_text(sub_plat, 80) if prefix_platform.lower() == "livingmemory" else prefix_platform
                return "group", clean_text(gid, 120), eff_plat
            return "group", clean_text(tail, 120), prefix_platform
    for marker in (":friendmessage:", ":privatemessage:", ":friend:", ":private:", ":user:"):
        index = lowered.rfind(marker)
        if index >= 0:
            tail = normalized[index + len(marker) :].strip(":")
            if ":" in tail:
                sub_plat, uid = tail.rsplit(":", 1)
                eff_plat = clean_text(sub_plat, 80) if prefix_platform.lower() == "livingmemory" else prefix_platform
                return "private", clean_text(uid, 120), eff_plat
            return "private", clean_text(tail, 120), prefix_platform
    return "unknown", "", prefix_platform


@dataclass(frozen=True)
class LivingMemorySessionInfo:
    scope: str
    target: str
    session_id: str
    raw_platform: str
    canonical_platform: str
    source_platform_hint: str
    original_scope: str
    origin_kind: str
    original_session_id: str

    @property
    def is_orphan_or_global(self) -> bool:
        return self.scope in {"unknown", "global", ""} or not self.target


def parse_livingmemory_session(
    candidate_sessions: list[str] | tuple[str, ...],
    *,
    metadata: dict[str, Any] | None = None,
    row_scope: Any = "",
    row_group_id: Any = "",
    row_user_id: Any = "",
) -> LivingMemorySessionInfo:
    """Resolve scope, target ID, canonical platform, and origin provenance."""
    meta = metadata if isinstance(metadata, dict) else {}
    cleaned_candidates: list[str] = []
    for cand in candidate_sessions:
        text = clean_text(cand, 200)
        if text and text not in cleaned_candidates:
            cleaned_candidates.append(text)

    ordered = [c for c in cleaned_candidates if not c.lower().startswith("livingmemory:")] + [
        c for c in cleaned_candidates if c.lower().startswith("livingmemory:")
    ]
    concrete_session = next((c for c in ordered if not c.lower().startswith("livingmemory:")), "")
    original_session_id = cleaned_candidates[0] if cleaned_candidates else ""

    scope = "unknown"
    target = ""
    raw_platform = ""
    saw_global = False

    for cand in ordered:
        parsed_scope, parsed_target, parsed_plat = _parse_single_session_string(cand)
        if parsed_scope == "global":
            saw_global = True
        if scope == "unknown" and parsed_scope in {"private", "group"} and parsed_target:
            scope = parsed_scope
            target = parsed_target
        if not raw_platform and parsed_plat and parsed_plat.casefold() != "livingmemory":
            raw_platform = parsed_plat
        if scope in {"private", "group"} and target and raw_platform:
            break

    meta_scope = clean_text(
        row_scope or meta.get("scope") or meta.get("conversation_scope") or meta.get("memory_scope"),
        40,
    ).lower()
    if meta_scope == "global" or bool(meta.get("is_global")):
        saw_global = True

    if scope == "unknown":
        meta_group = clean_text(meta.get("group_id") or row_group_id, 120)
        meta_user = clean_text(
            meta.get("user_id") or meta.get("sender_id") or row_user_id,
            120,
        )
        if meta_group.casefold() in _PLACEHOLDER_IDS:
            meta_group = ""
        if meta_user.casefold() in _PLACEHOLDER_IDS:
            meta_user = ""
        if meta_scope == "group" and meta_group:
            scope, target = "group", meta_group
        elif meta_scope in {"private", "private_pair"} and meta_user:
            scope, target = "private", meta_user
        elif meta_group:
            scope, target = "group", meta_group
        elif meta_user:
            scope, target = "private", meta_user
        elif saw_global:
            scope = "global"

    if not raw_platform:
        raw_platform = clean_text(meta.get("platform") or meta.get("adapter"), 80)

    canonical_platform, source_platform_hint = canonicalize_import_platform(raw_platform)
    session_id = concrete_session or (original_session_id if scope in {"private", "group"} else "")
    if scope == "global":
        original_scope = "global"
        origin_kind = "livingmemory_global"
    elif scope == "unknown" or not target:
        original_scope = "global" if saw_global else "unknown"
        origin_kind = "livingmemory_global" if saw_global else "livingmemory_orphan"
    else:
        original_scope = scope
        origin_kind = f"livingmemory_{scope}"

    return LivingMemorySessionInfo(
        scope=scope,
        target=target,
        session_id=session_id,
        raw_platform=raw_platform,
        canonical_platform=canonical_platform,
        source_platform_hint=source_platform_hint,
        original_scope=original_scope,
        origin_kind=origin_kind,
        original_session_id=original_session_id,
    )


@dataclass(frozen=True)
class BindingTarget:
    """Explicit ownership target for binding LivingMemory global/orphan memories.

    Only ``global`` / ``unknown`` / unowned rows are bound to this target.
    Memories that already carry another concrete user or group scope remain
    untouched to guarantee strict cross-user and cross-group isolation.
    """

    scope: str = "private"
    visibility: str = ""
    user_id: str = ""
    identity_id: str = ""
    user_name: str = ""
    group_id: str = ""
    owner_bot_id: str = ""
    persona_id: str = ""
    session_id: str = ""
    platform: str = ""
    subject_person_id: str = ""
    identity_assurance: str = ""

    def normalized(self) -> "BindingTarget":
        raw_scope = clean_text(self.scope, 40).lower() or "private"
        if raw_scope in _PRIVATE_SCOPE_ALIASES:
            norm_scope = "private"
        elif raw_scope in _GROUP_SCOPE_ALIASES:
            norm_scope = "group"
        else:
            raise ValueError("归属作用域仅支持私聊（private / private_pair）或群聊（group）")

        norm_session = clean_text(self.session_id, 200)
        parsed_scope = ""
        parsed_target = ""
        parsed_platform = ""
        if norm_session:
            parsed_scope, parsed_target, parsed_platform = _parse_single_session_string(norm_session)
            if parsed_scope in {"private", "group"} and parsed_scope != norm_scope:
                raise ValueError("所选会话 ID 的作用域与目标作用域不一致，请重新选择目标窗口")

        norm_platform = _normalize_target_platform(self.platform or parsed_platform)
        norm_identity_id = clean_text(self.identity_id, 120)
        norm_user_id = clean_text(self.user_id, 120)
        norm_group_id = clean_text(self.group_id, 120)
        norm_user_name = clean_text(self.user_name, 80)

        norm_person_id = clean_text(self.subject_person_id, 80)
        norm_assurance = clean_text(self.identity_assurance, 40)
        if not norm_person_id and is_valid_person_id(norm_identity_id):
            norm_person_id = norm_identity_id
            norm_assurance = norm_assurance or "explicit_linked"
        if norm_person_id and not norm_assurance:
            norm_assurance = "explicit_linked"
        norm_person_id, norm_assurance = normalize_explicit_person_binding(norm_person_id, norm_assurance)

        if norm_scope == "private":
            if not norm_user_id and parsed_scope == "private" and parsed_target:
                norm_user_id = parsed_target
            if not norm_user_id and norm_identity_id and not is_valid_person_id(norm_identity_id):
                # Support passing either raw user_id or identities.id ("platform:user:<uid>")
                if ":user:" in norm_identity_id:
                    id_prefix, id_tail = norm_identity_id.rsplit(":user:", 1)
                    norm_user_id = clean_text(id_tail, 120)
                    if not norm_platform:
                        norm_platform = _normalize_target_platform(id_prefix)
                else:
                    norm_user_id = norm_identity_id
            if norm_user_id.casefold() in _PLACEHOLDER_IDS:
                norm_user_id = ""
            if not norm_user_id and not norm_session and not norm_person_id:
                raise ValueError("请先选择一个具体的目标私聊身份、用户 ID 或会话 ID，才能认领孤儿记忆")
            if not norm_session and norm_platform and norm_user_id:
                norm_session = f"{norm_platform}:FriendMessage:{norm_user_id}"
            norm_group_id = ""
        else:
            if not norm_group_id and parsed_scope == "group" and parsed_target:
                norm_group_id = parsed_target
            if norm_group_id.casefold() in _PLACEHOLDER_IDS:
                norm_group_id = ""
            if not norm_group_id:
                raise ValueError("绑定到群聊作用域时必须提供有效的群号（group_id）")
            if not norm_session and norm_platform and norm_group_id:
                norm_session = f"{norm_platform}:GroupMessage:{norm_group_id}"
            norm_user_id = ""
            norm_person_id = ""
            norm_assurance = ""

        raw_vis = clean_text(self.visibility, 40).lower()
        if not raw_vis:
            norm_vis = "private_pair" if norm_scope == "private" else "group_public"
        elif norm_scope == "private" and raw_vis in {"private", "private_pair"}:
            norm_vis = "private_pair"
        elif norm_scope == "group" and raw_vis in {"group", "group_public"}:
            norm_vis = "group_public"
        elif raw_vis == "shareable":
            norm_vis = "shareable"
        else:
            raise ValueError("目标可见性不合法：私聊仅支持 private_pair，群聊仅支持 group_public")

        norm_owner_bot = clean_text(self.owner_bot_id, 120)
        if norm_owner_bot.casefold() in _PLACEHOLDER_IDS or (
            norm_platform and norm_owner_bot.casefold() == norm_platform.casefold()
        ):
            norm_owner_bot = ""

        norm_persona = clean_text(self.persona_id, 96)
        if norm_persona.casefold() in {"none", "null", "[%none]"}:
            norm_persona = ""

        return BindingTarget(
            scope=norm_scope,
            visibility=norm_vis,
            user_id=norm_user_id,
            identity_id=norm_identity_id or norm_user_id,
            user_name=norm_user_name,
            group_id=norm_group_id,
            owner_bot_id=norm_owner_bot,
            persona_id=norm_persona,
            session_id=norm_session,
            platform=norm_platform,
            subject_person_id=norm_person_id,
            identity_assurance=norm_assurance,
        )

    @classmethod
    def from_session_context(cls, ctx: SessionContext | Any) -> "BindingTarget":
        if ctx is None:
            raise ValueError("无法识别当前聊天窗口：请直接在目标私聊窗口中发送命令，或手动指定目标身份")
        scope = clean_text(getattr(ctx, "scope", ""), 40).lower()
        if scope not in {"private", "group"}:
            raise ValueError("当前窗口不是有效的私聊或群聊，无法使用 --bind-current 自动绑定")
        return cls(
            scope=scope,
            visibility="private_pair" if scope == "private" else "group_public",
            user_id=clean_text(getattr(ctx, "user_id", ""), 120),
            identity_id=clean_text(getattr(ctx, "user_id", ""), 120),
            user_name=clean_text(getattr(ctx, "user_name", ""), 80),
            group_id=clean_text(getattr(ctx, "group_id", ""), 120),
            owner_bot_id=clean_text(getattr(ctx, "bot_id", ""), 120),
            persona_id=clean_text(getattr(ctx, "persona_id", ""), 96),
            session_id=clean_text(getattr(ctx, "session_id", ""), 200),
            platform=clean_text(getattr(ctx, "platform", ""), 80),
            subject_person_id=clean_text(getattr(ctx, "subject_person_id", ""), 80),
            identity_assurance=clean_text(getattr(ctx, "identity_assurance", ""), 40),
        ).normalized()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | "BindingTarget" | None) -> "BindingTarget | None":
        if raw is None:
            return None
        if isinstance(raw, cls):
            return raw.normalized()
        if not isinstance(raw, Mapping):
            raise ValueError("归属目标参数格式不正确，请重新选择目标私聊窗口")
        keys_present = any(
            clean_text(raw.get(k), 200)
            for k in (
                "user_id",
                "target_user_id",
                "target_id",
                "identity_id",
                "group_id",
                "session_id",
                "target_session_id",
                "subject_person_id",
            )
        )
        if not keys_present:
            return None
        scope = clean_text(raw.get("scope") or raw.get("target_scope"), 40) or "private"
        user_id = clean_text(raw.get("user_id") or raw.get("target_user_id"), 120)
        group_id = clean_text(raw.get("group_id") or raw.get("target_group_id"), 120)
        target_id = clean_text(raw.get("target_id"), 120)
        if scope.lower() in _GROUP_SCOPE_ALIASES:
            group_id = group_id or target_id
        else:
            user_id = user_id or target_id
        return cls(
            scope=scope,
            visibility=clean_text(raw.get("visibility") or raw.get("target_visibility"), 40),
            user_id=user_id,
            identity_id=clean_text(raw.get("identity_id") or raw.get("target_identity_id"), 120),
            user_name=clean_text(raw.get("user_name") or raw.get("display_name") or raw.get("label_name"), 80),
            group_id=group_id,
            owner_bot_id=clean_text(
                raw.get("owner_bot_id") or raw.get("bot_id") or raw.get("target_owner_bot_id"),
                120,
            ),
            persona_id=clean_text(raw.get("persona_id") or raw.get("target_persona_id"), 96),
            session_id=clean_text(raw.get("session_id") or raw.get("target_session_id"), 200),
            platform=clean_text(raw.get("platform") or raw.get("target_platform"), 80),
            subject_person_id=clean_text(raw.get("subject_person_id"), 80),
            identity_assurance=clean_text(raw.get("identity_assurance"), 40),
        ).normalized()

    @property
    def target_id(self) -> str:
        return self.group_id if self.scope == "group" else self.user_id

    def summary_label(self) -> str:
        scope_label = "私聊" if self.scope == "private" else "群聊"
        who = self.user_name or self.target_id or self.session_id
        parts = [f"{scope_label} {who}"]
        if self.platform:
            parts.append(self.platform)
        if self.persona_id:
            parts.append(f"人格:{self.persona_id}")
        if self.owner_bot_id:
            parts.append(f"Bot:{self.owner_bot_id}")
        return " · ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "visibility": self.visibility,
            "user_id": self.user_id,
            "identity_id": self.identity_id,
            "user_name": self.user_name,
            "group_id": self.group_id,
            "owner_bot_id": self.owner_bot_id,
            "persona_id": self.persona_id,
            "session_id": self.session_id,
            "platform": self.platform,
            "subject_person_id": self.subject_person_id,
            "identity_assurance": self.identity_assurance,
            "summary": self.summary_label(),
        }


class LivingMemoryMigrator:
    def __init__(self, store: MemoryStore, plugin_root: Path, data_dir: Path):
        self.store = store
        self.plugin_root = Path(plugin_root)
        self.data_dir = Path(data_dir)
        self.importance = ImportanceEvaluator()

    @staticmethod
    def _clean_configured_path(raw: str) -> str:
        text = str(raw or "").strip()
        while len(text) >= 2 and (
            (text[0] == text[-1] and text[0] in {'"', "'"})
            or (text[0] == "“" and text[-1] == "”")
            or (text[0] == "‘" and text[-1] == "’")
        ):
            text = text[1:-1].strip()
        return text

    @staticmethod
    def _scan_directory_dbs(directory: Path) -> list[Path]:
        """Scan a directory for LivingMemory SQLite files with common names prioritized."""
        priority = [
            directory / "livingmemory.db",
            directory / "data" / "livingmemory.db",
            directory / "astrbot_plugin_livingmemory" / "livingmemory.db",
            directory / "astrbot_plugin_livingmemory" / "data" / "livingmemory.db",
            directory / "memory.db",
            directory / "data" / "memory.db",
        ]
        found: list[Path] = [path for path in priority if path.is_file()]
        discovered: list[tuple[int, str, Path]] = []
        try:
            for path in directory.rglob("*.db"):
                if not path.is_file():
                    continue
                lower_name = path.name.lower()
                if lower_name == "memory_companion.db" or ".before_" in lower_name:
                    continue
                try:
                    rel_depth = len(path.relative_to(directory).parts)
                except ValueError:
                    rel_depth = 99
                discovered.append((rel_depth, lower_name, path))
                if len(discovered) >= 64:
                    break
        except OSError:
            pass
        discovered.sort(key=lambda item: (item[0], item[1]))
        found.extend(item[2] for item in discovered)
        return found

    def candidate_paths(self, configured_path: str = "") -> list[Path]:
        candidates: list[Path] = []
        cleaned = self._clean_configured_path(configured_path)
        if cleaned:
            configured = Path(cleaned).expanduser()
            if configured.is_dir():
                candidates.extend(self._scan_directory_dbs(configured))
            else:
                candidates.append(configured)

        plugins_dir = self.plugin_root.parent
        data_parent = self.data_dir.parent
        candidates.extend(
            [
                plugins_dir / "astrbot_plugin_livingmemory" / "data" / "livingmemory.db",
                plugins_dir / "astrbot_plugin_livingmemory" / "livingmemory.db",
                data_parent / "astrbot_plugin_livingmemory" / "livingmemory.db",
                data_parent / "astrbot_plugin_livingmemory" / "memory.db",
                data_parent / "livingmemory.db",
            ]
        )

        for base in [plugins_dir / "astrbot_plugin_livingmemory", data_parent / "astrbot_plugin_livingmemory"]:
            if base.exists():
                candidates.extend(base.rglob("*.db"))

        unique: list[Path] = []
        seen: set[str] = set()
        for path in candidates:
            try:
                key = str(path.resolve())
            except Exception:
                key = str(path)
            if key not in seen:
                seen.add(key)
                unique.append(path)
        return unique

    def preview(self, configured_path: str = "") -> dict[str, Any]:
        paths = self.candidate_paths(configured_path)
        reports = []
        for path in paths:
            if not path.exists() or not path.is_file():
                continue
            report = self._inspect_db(path)
            if report:
                reports.append(report)
        return {"candidates": reports, "count": len(reports)}

    async def import_data(
        self,
        *,
        configured_path: str = "",
        default_review_status: str = "auto",
        limit: int = 5000,
        binding_target: BindingTarget | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved_binding = BindingTarget.from_mapping(binding_target)
        preview = await asyncio.to_thread(self.preview, configured_path)
        if not preview["candidates"]:
            return {"imported": 0, "skipped": 0, "reason": "未找到可用 LivingMemory 数据库"}

        source = preview["candidates"][0]
        if source.get("error"):
            raise sqlite3.DatabaseError(f"LivingMemory 数据库损坏或无法读取: {source['error']}")

        path = Path(source["path"])
        batch_id = await self.store.add_import_batch(
            source_plugin="livingmemory",
            source_path=str(path),
            mode="import_bound" if resolved_binding is not None else "import",
            stats={
                "tables": source.get("tables", []),
                "binding_target": resolved_binding.to_dict() if resolved_binding is not None else None,
            },
        )
        imported = 0
        skipped = 0
        bound_orphans = 0
        unbound_orphans = 0
        preserved_scoped = 0
        importable_tables: list[dict[str, Any]] = []
        skipped_tables: list[dict[str, Any]] = []

        for table in source.get("tables", []):
            if not table.get("importable"):
                skipped_tables.append(
                    {
                        "name": table.get("name"),
                        "count": table.get("count", 0),
                        "note": table.get("note") or "not_importable",
                    }
                )
                continue
            before_table = imported
            remaining = max(0, limit - imported) if limit > 0 else int(table.get("count") or 0)
            rows = await asyncio.to_thread(
                self._read_rows, path, table["name"], table["columns"], remaining
            )
            for row in rows:
                record, bind_state = self._row_to_record_with_state(
                    row,
                    table["columns"],
                    table["name"],
                    batch_id,
                    default_review_status,
                    binding_target=resolved_binding,
                )
                if not record:
                    skipped += 1
                    continue
                await self.store.insert_memory(record)
                imported += 1
                if bind_state == "bound_orphan":
                    bound_orphans += 1
                elif bind_state == "unbound_orphan":
                    unbound_orphans += 1
                else:
                    preserved_scoped += 1
                if limit > 0 and imported >= limit:
                    break
            importable_tables.append(
                {
                    "name": table.get("name"),
                    "count": table.get("count", 0),
                    "imported": imported - before_table,
                }
            )
            if limit > 0 and imported >= limit:
                break

        index_result = await self.store.rebuild_memory_indexes()
        self._invalidate_store_caches("livingmemory_import")
        return {
            "imported": imported,
            "skipped": skipped,
            "bound_orphans": bound_orphans,
            "unbound_orphans": unbound_orphans,
            "preserved_scoped": preserved_scoped,
            "binding_target": resolved_binding.to_dict() if resolved_binding is not None else None,
            "batch_id": batch_id,
            "source_path": str(path),
            "strategy": "只导入 documents 完整摘要，跳过 graph_entries/memory_atoms/messages 等派生碎片。",
            "default_review_status": default_review_status,
            "import_limit": limit,
            "importable_tables": importable_tables,
            "skipped_tables": skipped_tables,
            "fts_enabled": bool(index_result.get("fts_enabled")),
            "fts_rebuilt": int(index_result.get("fts_rebuilt") or 0),
        }

    def _invalidate_store_caches(self, reason: str) -> None:
        invalidate_store_caches(self.store, reason=reason)

    async def repair_imported_content(self, configured_path: str = "") -> dict[str, Any]:
        preview = await asyncio.to_thread(self.preview, configured_path)
        if not preview["candidates"]:
            return {"updated": 0, "skipped": 0, "reason": "未找到可用 LivingMemory 数据库"}
        source = preview["candidates"][0]
        if source.get("error"):
            return {
                "updated": 0,
                "skipped": 0,
                "source_path": str(source.get("path") or ""),
                "error": str(source.get("error")),
            }
        path = Path(source["path"])
        candidates = await self.store.list_livingmemory_content_repair_candidates()
        if not candidates:
            return {"updated": 0, "skipped": 0, "source_path": str(path)}

        updated = 0
        skipped = 0
        try:
            payloads, skipped = await asyncio.to_thread(
                self._collect_repair_payloads_sync, path, candidates
            )
            for item_id, payload in payloads:
                if await self.store.update_livingmemory_import_payload(item_id, payload):
                    updated += 1
                else:
                    skipped += 1
        except Exception as exc:
            return {"updated": updated, "skipped": skipped, "source_path": str(path), "error": str(exc)}
        if updated > 0:
            await self.store.rebuild_memory_indexes()
            self._invalidate_store_caches("livingmemory_content_repair")
        return {"updated": updated, "skipped": skipped, "source_path": str(path)}

    def _collect_repair_payloads_sync(
        self, path: Path, candidates: list[dict[str, Any]]
    ) -> tuple[list[tuple[str, dict[str, Any]]], int]:
        collected: list[tuple[str, dict[str, Any]]] = []
        skipped = 0
        with open_external_sqlite(path) as conn:
            for item in candidates:
                payload = self._repair_payload(conn, item)
                if not payload:
                    skipped += 1
                    continue
                collected.append((item["id"], payload))
        return collected, skipped

    def _inspect_table_ownership_stats(
        self,
        conn: sqlite3.Connection,
        table: str,
        columns: list[str],
    ) -> dict[str, int]:
        stats = {
            "global_rows": 0,
            "unknown_rows": 0,
            "orphan_or_global_rows": 0,
            "bound_rows": 0,
        }
        content_col = self._pick_content_column(columns)
        if not content_col:
            return stats
        session_cols = [col for col in SESSION_COLUMNS if self._pick_exact(columns, (col,))]
        select_cols = {content_col}
        for col in session_cols:
            matched = self._pick_exact(columns, (col,))
            if matched:
                select_cols.add(matched)
        for extra in ("metadata", "scope", "group_id", "user_id"):
            matched = self._pick_exact(columns, (extra,))
            if matched:
                select_cols.add(matched)
        col_sql = ", ".join(self._quote(c) for c in sorted(select_cols))
        cur = conn.execute(f"SELECT {col_sql} FROM {self._quote(table)}")
        for row in cur:
            if not clean_text(row[content_col], 3000):
                continue
            info = self._session_info_for_row(row, columns)
            if info.is_orphan_or_global:
                stats["orphan_or_global_rows"] += 1
                if info.original_scope == "global":
                    stats["global_rows"] += 1
                else:
                    stats["unknown_rows"] += 1
            else:
                stats["bound_rows"] += 1
        return stats

    def _inspect_db(self, path: Path) -> dict[str, Any] | None:
        try:
            with open_external_sqlite(path) as conn:
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall()
                tables = []
                total_importable = 0
                total_global = 0
                total_unknown = 0
                total_bound = 0
                for row in rows:
                    table = row["name"]
                    table_key = table.lower()
                    if table.startswith("sqlite_") or "_fts" in table_key or table_key in SKIP_TABLES:
                        continue
                    columns = [
                        item["name"]
                        for item in conn.execute(f"PRAGMA table_info({self._quote(table)})").fetchall()
                    ]
                    count = int(conn.execute(f"SELECT COUNT(*) FROM {self._quote(table)}").fetchone()[0] or 0)
                    content_col = self._pick_content_column(columns)
                    is_derived = table_key in DERIVED_TABLES
                    importable = bool(content_col and count > 0 and not is_derived)
                    ownership = (
                        self._inspect_table_ownership_stats(conn, table, columns)
                        if importable
                        else {
                            "global_rows": 0,
                            "unknown_rows": 0,
                            "orphan_or_global_rows": 0,
                            "bound_rows": 0,
                        }
                    )
                    if importable:
                        total_importable += count
                        total_global += ownership["global_rows"]
                        total_unknown += ownership["unknown_rows"]
                        total_bound += ownership["bound_rows"]
                    tables.append(
                        {
                            "name": table,
                            "columns": columns,
                            "count": count,
                            "content_column": content_col,
                            "session_column": self._pick_exact(columns, SESSION_COLUMNS),
                            "persona_column": self._pick(columns, PERSONA_COLUMNS),
                            "time_column": self._pick_exact(columns, TIME_COLUMNS),
                            "importable": importable,
                            "note": "derived_fragment_not_imported" if is_derived else "",
                            **ownership,
                        }
                    )
            if not tables:
                return None
            tables.sort(
                key=lambda item: (
                    IMPORT_TABLE_PRIORITY.get(str(item.get("name") or "").lower(), 50),
                    str(item.get("name") or ""),
                )
            )
            return {
                "path": str(path),
                "tables": tables,
                "importable_rows": total_importable,
                "global_rows": total_global,
                "unknown_rows": total_unknown,
                "orphan_or_global_rows": total_global + total_unknown,
                "bound_rows": total_bound,
            }
        except Exception as exc:
            return {"path": str(path), "error": str(exc), "tables": []}

    def _read_rows(self, path: Path, table: str, columns: list[str], limit: int) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        try:
            with open_external_sqlite(path) as conn:
                rows = conn.execute(f"SELECT * FROM {self._quote(table)} LIMIT ?", (limit,)).fetchall()
                return [dict(row) for row in rows]
        except Exception:
            return []

    def _session_info_for_row(
        self,
        row: Mapping[str, Any] | sqlite3.Row,
        columns: list[str],
    ) -> LivingMemorySessionInfo:
        source_metadata = self._loads(self._row_get(row, "metadata"), {})
        if not isinstance(source_metadata, dict):
            source_metadata = {}
        candidate_sessions: list[str] = []
        for col_name in SESSION_COLUMNS:
            actual_col = self._pick_exact(columns, (col_name,))
            if actual_col:
                val = clean_text(self._row_get(row, actual_col), 200)
                if val and val not in candidate_sessions:
                    candidate_sessions.append(val)
        for meta_key in SESSION_COLUMNS:
            val = clean_text(source_metadata.get(meta_key), 200)
            if val and val not in candidate_sessions:
                candidate_sessions.append(val)
        return parse_livingmemory_session(
            candidate_sessions,
            metadata=source_metadata,
            row_scope=self._row_get(row, "scope"),
            row_group_id=self._row_get(row, "group_id"),
            row_user_id=self._row_get(row, "user_id"),
        )

    def _row_to_record(
        self,
        row: Mapping[str, Any] | sqlite3.Row,
        columns: list[str],
        table_name: str,
        batch_id: str,
        default_review_status: str,
        *,
        binding_target: BindingTarget | None = None,
    ) -> MemoryRecord | None:
        record, _state = self._row_to_record_with_state(
            row,
            columns,
            table_name,
            batch_id,
            default_review_status,
            binding_target=binding_target,
        )
        return record

    def _row_to_record_with_state(
        self,
        row: Mapping[str, Any] | sqlite3.Row,
        columns: list[str],
        table_name: str,
        batch_id: str,
        default_review_status: str,
        *,
        binding_target: BindingTarget | None = None,
    ) -> tuple[MemoryRecord | None, str]:
        table_key = table_name.lower()
        if table_key in SKIP_TABLES:
            return None, "skipped"
        if table_key == "memory_atoms":
            status = clean_text(self._row_get(row, "status"), 40).lower()
            if status in {"expired", "deleted", "archived", "disabled"}:
                return None, "skipped"

        content_col = self._pick_content_column(columns)
        if not content_col:
            return None, "skipped"
        content = clean_text(self._row_get(row, content_col), 3000)
        if not content:
            return None, "skipped"

        source_metadata = self._loads(self._row_get(row, "metadata"), {})
        if not isinstance(source_metadata, dict):
            source_metadata = {}
        info = self._session_info_for_row(row, columns)

        source_persona = clean_text(
            self._row_get(row, "persona_id") or source_metadata.get("persona_id"),
            120,
        )
        source_owner_bot = clean_text(
            self._row_get(row, "owner_bot_id") or source_metadata.get("owner_bot_id"),
            120,
        )
        if source_owner_bot.casefold() in _PLACEHOLDER_IDS:
            source_owner_bot = ""

        bind_state = "preserved_scoped"
        subject_person_id = ""
        identity_assurance = ""
        owner_bot_id = source_owner_bot
        persona_id = source_persona
        bound_identity_id = ""
        bound_by = ""

        if info.is_orphan_or_global:
            if binding_target is not None:
                bind_state = "bound_orphan"
                bound_by = "explicit_binding_target"
                scope = binding_target.scope
                visibility = binding_target.visibility
                session_id = binding_target.session_id
                platform = binding_target.platform
                group_id = binding_target.group_id if scope == "group" else ""
                if scope == "private":
                    subject_ref = EntityRef(
                        kind="user",
                        id=binding_target.user_id,
                        name=binding_target.user_name,
                        role="imported_user",
                    )
                    object_ref = EntityRef(
                        kind="user",
                        id=binding_target.user_id,
                        name=binding_target.user_name,
                        role="imported_target",
                    )
                    subject_person_id = binding_target.subject_person_id
                    identity_assurance = binding_target.identity_assurance
                else:
                    subject_ref = EntityRef(kind="unknown", id="", role="imported_subject")
                    object_ref = EntityRef(
                        kind="group",
                        id=binding_target.group_id,
                        role="imported_group",
                    )
                if binding_target.owner_bot_id:
                    owner_bot_id = binding_target.owner_bot_id
                if binding_target.persona_id:
                    persona_id = binding_target.persona_id
                bound_identity_id = binding_target.identity_id
            else:
                bind_state = "unbound_orphan"
                scope = "unknown"
                visibility = "internal"
                session_id = info.original_session_id
                platform = info.canonical_platform
                group_id = ""
                subject_ref = EntityRef(kind="unknown", id="", role="imported_subject")
                object_ref = EntityRef(kind="user", id="", role="imported_target")
        else:
            scope = info.scope
            target = info.target
            group_id = target if scope == "group" else ""
            session_id = info.session_id
            platform = info.canonical_platform
            visibility = "group_public" if scope == "group" else "private_pair"
            if scope == "private":
                user_name = clean_text(
                    source_metadata.get("user_name")
                    or source_metadata.get("sender_name")
                    or source_metadata.get("nickname"),
                    80,
                )
                subject_ref = EntityRef(kind="user", id=target, name=user_name, role="imported_user")
                object_ref = EntityRef(kind="user", id=target, name=user_name, role="imported_target")
            else:
                subject_ref = EntityRef(kind="unknown", id="", role="imported_subject")
                object_ref = EntityRef(kind="group", id=target, role="imported_target")

        occurred_col = self._pick_exact(columns, TIME_COLUMNS)
        occurred_at = self._normalize_time(self._row_get(row, occurred_col)) if occurred_col else ""

        memory_type = self._memory_type_for_table(table_key, row)
        importance = self._float(
            self._row_get(row, "importance"),
            self._float(source_metadata.get("importance"), 0.35),
        )
        confidence = self._float(
            self._row_get(row, "confidence"),
            self._float(source_metadata.get("confidence"), 0.55),
        )
        tags = ["livingmemory_import", table_name]
        if info.original_scope == "global":
            tags.append("livingmemory_global")
        atom_type = clean_text(self._row_get(row, "atom_type"), 60)
        if atom_type:
            tags.append(atom_type)
        entry_type = clean_text(self._row_get(row, "entry_type"), 60)
        if entry_type:
            tags.append(entry_type)
        status = clean_text(self._row_get(row, "status"), 60)
        if status:
            tags.append(f"status:{status}")

        metadata: dict[str, Any] = {
            "source_table": table_name,
            "source_row_id": self._row_get(row, "id"),
            "source_doc_id": self._row_get(row, "doc_id"),
            "source_memory_id": self._row_get(row, "source_memory_id") or self._row_get(row, "parent_memory_id"),
            "source_scope": info.original_scope,
            "origin_kind": info.origin_kind,
            "livingmemory_original_scope": info.original_scope,
            "livingmemory_original_session_id": info.original_session_id,
            "livingmemory_original_visibility": "internal" if info.is_orphan_or_global else visibility,
            "source_platform": info.source_platform_hint or info.raw_platform,
            "persona_id": persona_id,
            "owner_bot_id": owner_bot_id,
            "livingmemory_metadata": source_metadata,
        }
        if bound_by:
            metadata["livingmemory_bound_by"] = bound_by
        if bound_identity_id:
            metadata["bound_identity_id"] = bound_identity_id
        if source_persona and persona_id and source_persona != persona_id:
            metadata["source_persona_id"] = source_persona
        metadata.update(self._promoted_metadata(source_metadata))
        metadata = {key: value for key, value in metadata.items() if value not in ("", None, {}, [])}

        record = MemoryRecord(
            id=new_id("imported"),
            memory_type=memory_type,
            subject=subject_ref,
            object=object_ref,
            scope=scope,
            session_id=session_id,
            platform=platform,
            group_id=group_id,
            visibility=visibility,
            sayability="indirect",
            reality_level="imported_summary",
            lifecycle="stable_memory",
            content=content,
            evidence=content,
            confidence=confidence,
            importance=importance,
            owner_bot_id=owner_bot_id,
            subject_person_id=subject_person_id,
            identity_assurance=identity_assurance,
            review_status=default_review_status if default_review_status in {"pending", "auto"} else "auto",
            tags=tags,
            metadata=metadata,
            occurred_at=occurred_at,
            source_plugin="livingmemory",
            import_batch_id=batch_id,
        )
        return self.importance.calibrate(record, source="livingmemory_import"), bind_state

    def _memory_type_for_table(self, table_name: str, row: Mapping[str, Any] | sqlite3.Row) -> str:
        if table_name == "memory_atoms":
            atom_type = clean_text(self._row_get(row, "atom_type"), 60)
            return f"livingmemory_atom:{atom_type}" if atom_type else "livingmemory_atom"
        if table_name == "graph_entries":
            entry_type = clean_text(self._row_get(row, "entry_type"), 60)
            return f"livingmemory_graph:{entry_type}" if entry_type else "livingmemory_graph"
        if table_name == "documents":
            return "conversation_summary"
        if table_name == "messages":
            return "conversation_event"
        return "imported_memory"

    def _promoted_metadata(self, source_metadata: dict[str, Any]) -> dict[str, Any]:
        promoted: dict[str, Any] = {}
        for key in ("canonical_summary", "persona_summary", "sentiment", "interaction_type", "summary_quality"):
            value = clean_text(source_metadata.get(key), 1200 if key.endswith("summary") else 80)
            if value:
                promoted[key] = value
        for key, limit, item_limit in (
            ("topics", 8, 80),
            ("key_facts", 10, 180),
            ("participants", 12, 80),
        ):
            value = source_metadata.get(key)
            if isinstance(value, list):
                items = [clean_text(item, item_limit) for item in value if clean_text(item, item_limit)]
                if items:
                    promoted[key] = items[:limit]
        source_window = source_metadata.get("source_window")
        if isinstance(source_window, dict):
            promoted["source_window"] = source_window
        return promoted

    def _pick(self, columns: list[str], names: tuple[str, ...]) -> str:
        return self._pick_exact(columns, names)

    def _pick_exact(self, columns: list[str], names: tuple[str, ...]) -> str:
        lowered = {column.lower(): column for column in columns}
        for name in names:
            if name in lowered:
                return lowered[name]
        return ""

    def _pick_content_column(self, columns: list[str]) -> str:
        exact = self._pick_exact(columns, CONTENT_COLUMNS)
        if exact:
            return exact
        safe_tokens = {"summary", "memory", "text", "content"}
        for column in columns:
            lower = column.lower()
            if lower in {
                "id",
                "doc_id",
                "edge_key",
                "node_key",
                "metadata",
                "status",
                "memory_id",
                "parent_memory_id",
                "source_memory_id",
            }:
                continue
            if any(token in lower for token in safe_tokens):
                return column
        return ""

    def _repair_payload(self, conn: sqlite3.Connection, item: dict[str, Any]) -> dict[str, Any] | None:
        metadata = self._loads(item.get("metadata"), {})
        source_table = clean_text(metadata.get("source_table"), 80)
        source_row_id = self._int(item.get("content"))
        if not source_table or source_row_id <= 0:
            return None

        if source_table == "graph_edges":
            row = conn.execute("SELECT * FROM graph_edges WHERE id=?", (source_row_id,)).fetchone()
            if not row:
                return self._document_repair_payload(conn, source_row_id, metadata)
            edge_meta = self._loads(row["metadata"], {})
            text = clean_text(edge_meta.get("summary"), 4000)
            if not text:
                return None
            doc_meta: dict[str, Any] = {}
            doc_row = None
            if row["source_memory_id"]:
                doc_row = conn.execute("SELECT * FROM documents WHERE id=?", (row["source_memory_id"],)).fetchone()
                if doc_row:
                    doc_meta = self._loads(doc_row["metadata"], {})
            session_id = clean_text(doc_meta.get("session_id"), 200)
            scope, target = self._scope_from_session(session_id)
            group_id = target if scope == "group" else ""
            metadata.update(
                {
                    "source_table": source_table,
                    "source_row_id": source_row_id,
                    "source_memory_id": row["source_memory_id"],
                    "source_relation_type": row["relation_type"],
                    "source_edge_key": row["edge_key"],
                    "repaired_from_numeric_content": True,
                }
            )
            return {
                "content": text,
                "evidence": text,
                "metadata": metadata,
                "scope": scope,
                "session_id": session_id,
                "group_id": group_id,
                "visibility": "group_public" if scope == "group" else ("private_pair" if scope == "private" else "internal"),
                "object_kind": "group" if scope == "group" else "user",
                "object_id": target,
                "object_role": "imported_target",
                "occurred_at": clean_text((doc_row["created_at"] if doc_row else "") or row["created_at"], 80),
            }

        if source_table == "documents":
            return self._document_repair_payload(conn, source_row_id, metadata)
        return None

    def _document_repair_payload(
        self,
        conn: sqlite3.Connection,
        source_row_id: int,
        metadata: dict[str, Any],
    ) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM documents WHERE id=?", (source_row_id,)).fetchone()
        if not row:
            return None
        text = clean_text(row["text"], 4000)
        if not text:
            return None
        doc_meta = self._loads(row["metadata"], {})
        session_id = clean_text(doc_meta.get("session_id"), 200)
        scope, target = self._scope_from_session(session_id)
        group_id = target if scope == "group" else ""
        metadata.update(
            {
                "source_table": "documents",
                "source_row_id": source_row_id,
                "source_doc_id": row["doc_id"],
                "repaired_from_numeric_content": True,
            }
        )
        return {
            "content": text,
            "evidence": text,
            "metadata": metadata,
            "scope": scope,
            "session_id": session_id,
            "group_id": group_id,
            "visibility": "group_public" if scope == "group" else ("private_pair" if scope == "private" else "internal"),
            "object_kind": "group" if scope == "group" else "user",
            "object_id": target,
            "object_role": "imported_target",
            "occurred_at": clean_text(row["created_at"], 80),
        }

    def _loads(self, value: Any, fallback: Any) -> Any:
        if isinstance(value, dict):
            return value
        try:
            return json.loads(value or "")
        except Exception:
            return fallback

    def _int(self, value: Any) -> int:
        try:
            return int(str(value).strip())
        except Exception:
            return 0

    def _float(self, value: Any, default: float) -> float:
        try:
            return float(value)
        except Exception:
            return default

    def _row_get(self, row: Mapping[str, Any] | sqlite3.Row, key: str, default: Any = "") -> Any:
        try:
            if isinstance(row, Mapping):
                return row.get(key, default)
            if key in row.keys():
                return row[key]
        except Exception:
            pass
        return default

    def _normalize_time(self, value: Any) -> str:
        if value in (None, "") or isinstance(value, bool):
            return ""
        if isinstance(value, (int, float)):
            numeric = float(value)
            if not math.isfinite(numeric):
                return ""
            if abs(numeric) > 1e14:
                numeric /= 1_000_000.0
            elif abs(numeric) > 1e10:
                numeric /= 1000.0
            try:
                return datetime.fromtimestamp(numeric, tz=timezone.utc).isoformat()
            except (OSError, OverflowError, ValueError):
                return clean_text(value, 80)
        text = clean_text(value, 80)
        try:
            numeric = float(text)
            if math.isfinite(numeric) and numeric > 1_000_000_000:
                if numeric > 1e14:
                    numeric /= 1_000_000.0
                elif numeric > 1e10:
                    numeric /= 1000.0
                return datetime.fromtimestamp(numeric, tz=timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            pass
        return text

    def _scope_from_session(self, session_id: str) -> tuple[str, str]:
        scope, target, _plat = _parse_single_session_string(session_id)
        if scope in {"private", "group"} and target:
            return scope, target
        return "unknown", ""

    def _quote(self, name: str) -> str:
        return '"' + name.replace('"', '""') + '"'


__all__ = [
    "BindingTarget",
    "CONTENT_COLUMNS",
    "DERIVED_TABLES",
    "IMPORT_TABLE_PRIORITY",
    "KNOWN_CANONICAL_PLATFORMS",
    "LivingMemoryMigrator",
    "LivingMemorySessionInfo",
    "PERSONA_COLUMNS",
    "SESSION_COLUMNS",
    "SKIP_TABLES",
    "SYNTHETIC_PLATFORMS",
    "TIME_COLUMNS",
    "canonicalize_import_platform",
    "invalidate_store_caches",
    "open_external_sqlite",
    "parse_livingmemory_session",
]
