"""Match private companion events to the identity used by QQ chat capture."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .models import (
    MemoryRecord,
    clean_text,
    json_dumps,
    json_loads,
    stable_fingerprint,
    utc_now,
)

COMPANION_PLUGIN = "astrbot_plugin_private_companion"
QQ_C2C_SELF_ID = "unknown_selfid"
QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook", "qqofficial"})
KNOWN_ADAPTER_PLATFORMS = frozenset(
    {
        "aiocqhttp",
        "qq_official",
        "qq_official_webhook",
        "qqofficial",
        "telegram",
        "discord",
        "wechat",
        "wechat_native",
        "wechatpadpro",
        "gewechat",
        "wecom",
        "lark",
        "feishu",
        "dingtalk",
        "slack",
        "kook",
        "matrix",
        "line",
        "whatsapp",
        "webchat",
        "satori",
        "misskey",
        "vtb",
    }
)
SYNTHETIC_UMO_PREFIXES = frozenset(
    {
        "",
        "cron",
        "private",
        "group",
        "private_companion",
        "private_companion_v2",
        "together_companion",
        "external",
    }
)
_PLACEHOLDER_ACCOUNTS = frozenset({"", "self", "unknown", "bot", "bot_self", "none", "null", "astrbot"})


def is_custom_instance_vs_adapter_pair(
    session_id: str,
    observed_platforms: Iterable[str],
    *,
    normalize_platform: Any = None,
) -> str:
    """Return the canonical adapter platform when ``observed_platforms`` is exactly
    ``{custom_umo_instance, one_known_adapter}`` for a private/group UMO, else ``""``.
    """
    raw_sid = clean_text(session_id, 240)
    parts = raw_sid.split(":")
    if len(parts) < 3:
        return ""
    umo_prefix = clean_text(parts[0], 160).casefold()
    umo_msg_kind = clean_text(parts[1], 80).casefold()
    if umo_prefix in SYNTHETIC_UMO_PREFIXES or umo_msg_kind not in {"friendmessage", "groupmessage"}:
        return ""
    norm_fn = normalize_platform if callable(normalize_platform) else (lambda v: clean_text(v, 80).casefold())
    umo_plat = norm_fn(umo_prefix)
    if not umo_plat or umo_plat in KNOWN_ADAPTER_PLATFORMS:
        return ""
    raw_by_norm: dict[str, str] = {}
    for raw in observed_platforms or ():
        cleaned = clean_text(raw, 80)
        if not cleaned:
            continue
        norm = norm_fn(cleaned)
        if norm and norm not in raw_by_norm:
            raw_by_norm[norm] = cleaned
    if len(raw_by_norm) != 2 or umo_plat not in raw_by_norm:
        return ""
    other_norm = next(iter(set(raw_by_norm) - {umo_plat}))
    if other_norm in KNOWN_ADAPTER_PLATFORMS:
        return raw_by_norm[other_norm]
    return ""


def _instance_bot_id(instance: str) -> str:
    # Match private_companion's derive_bot_id(account_id) for non-OneBot accounts.
    if instance.isascii():
        return "bot-" + instance
    encoded = json.dumps({"native_account": instance}, ensure_ascii=True, separators=(",", ":"))
    return "bot-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def qq_companion_source(record: MemoryRecord) -> str:
    """Check the V2 account fields before consulting native chat in this window."""
    if (
        record.source_plugin != COMPANION_PLUGIN
        or record.memory_type not in {"proactive_message", "shared_experience"}
        or record.scope != "private"
        or record.group_id
        or record.subject.kind != "bot"
        or record.object.kind != "user"
    ):
        return ""
    instance, sep, user = record.session_id.partition(":FriendMessage:")
    if not instance or not sep or not user or user != record.object.id:
        return ""
    if record.platform != instance and record.platform.casefold() not in KNOWN_ADAPTER_PLATFORMS:
        return ""
    meta = record.metadata
    if meta.get("group_id") or any(
        meta.get(key) and meta[key] != user for key in ("user_id", "participant_user_id")
    ):
        return ""
    account = clean_text(meta.get("owner_bot_id"), 120)
    owners = {
        record.owner_bot_id,
        record.subject.id,
        clean_text(meta.get("bot_id"), 120),
        account,
    }
    source = _instance_bot_id(instance)
    target = QQ_C2C_SELF_ID
    # Native adapters supply the concrete login alongside the V2 subject on shared experiences.
    if (
        account
        and account != instance
        and account.casefold() not in _PLACEHOLDER_ACCOUNTS
        and record.owner_bot_id == "bot-" + account
    ):
        source = record.owner_bot_id
        target = account
    if source not in owners or owners - {source, instance, target, "", "self"}:
        return ""
    return source


def qq_chat_identity(conn: sqlite3.Connection, session_id: str, source: str) -> tuple[str, str]:
    """Require one native owner and one adapter type for the exact private UMO."""
    instance, _, user = session_id.partition(":FriendMessage:")
    rows = conn.execute(
        """
        SELECT DISTINCT bot_id, json_extract(metadata, '$.bot_id'), json_extract(metadata, '$.owner_bot_id'),
               json_extract(metadata, '$.platform')
        FROM timeline
        WHERE session_id = ? AND scope = 'private' AND event_type = 'user_message'
          AND subject_id = ? AND import_batch_id = '' AND checkpoint_discarded_at = ''
          AND json_valid(metadata) AND COALESCE(json_extract(metadata, '$.source_plugin'), '') = ''
        """,
        (session_id, user),
    )
    owners: set[str] = set()
    platforms: set[str] = set()
    for row in rows:
        # Older timelines have the owner only in metadata, and some use the instance
        # as the platform label. Neither by itself establishes an adapter type.
        owners.update(str(value) for value in row[:3] if value)
        if row[3]:
            platforms.add(row[3])
        if len(owners) > 1:
            return "", ""
    if len(platforms) > 1:
        platforms.discard(instance)
    if len(owners) != 1 or len(platforms) != 1:
        return "", ""
    owner = owners.pop()
    platform = platforms.pop()
    platform_cf = platform.casefold()
    if platform_cf in QQ_OFFICIAL_PLATFORMS and owner == QQ_C2C_SELF_ID and source == _instance_bot_id(instance):
        return owner, platform
    if platform_cf == "aiocqhttp" and owner.isdecimal() and source == "bot-" + owner:
        return owner, platform
    if (
        platform_cf in KNOWN_ADAPTER_PLATFORMS
        and platform_cf not in QQ_OFFICIAL_PLATFORMS
        and platform_cf != "aiocqhttp"
        and owner
        and owner.casefold() not in _PLACEHOLDER_ACCOUNTS
        and source in {_instance_bot_id(instance), "bot-" + owner}
    ):
        return owner, platform
    return "", ""


def set_companion_owner(record: MemoryRecord, source: str, target: str, *, platform: str = "") -> None:
    record.metadata["companion_original_bot_id"] = source
    record.metadata["owner_bot_id"] = target
    record.metadata["bot_id"] = target
    record.owner_bot_id = target
    if record.subject.kind == "bot":
        record.subject = replace(record.subject, id=target)
    if platform:
        record.platform = platform
        if "platform" in record.metadata:
            record.metadata["platform"] = platform


@dataclass
class QQCompanionRepair:
    source: str
    target: str
    platform: str
    memory_ids: set[str] = field(default_factory=set)
    proactive_ids: set[str] = field(default_factory=set)
    timeline_ids: set[str] = field(default_factory=set)
    batch_ids: set[str] = field(default_factory=set)


def plan_qq_companion_repairs(
    conn: sqlite3.Connection, aliases: dict[str, Any]
) -> dict[str, QQCompanionRepair]:
    """Find paired companion writes, including messages already split into batches."""
    sessions = conn.execute(
        """
        SELECT DISTINCT session_id, owner_bot_id FROM memories
        WHERE memory_type IN ('proactive_message', 'shared_experience') AND scope = 'private'
          AND owner_bot_id GLOB 'bot-*' AND source_plugin = ? AND lifecycle != 'archived'
        """,
        (COMPANION_PLUGIN,),
    ).fetchall()
    repairs = {}
    for session_id, source in sessions:
        instance, sep, user = session_id.partition(":FriendMessage:")
        if not instance or not sep or not user:
            continue
        target, platform = qq_chat_identity(conn, session_id, source)
        if not target:
            continue
        mapping = aliases.get(instance)
        if isinstance(mapping, dict) and mapping.get(source, target) != target:
            continue
        plan = QQCompanionRepair(source, target, platform)
        rows = conn.execute(
            """
            SELECT t.id AS event_id, t.metadata AS event_meta,
                   sbe.batch_id AS linked_batch, m.*
            FROM timeline t
            JOIN memories m ON m.id = CASE WHEN json_valid(t.metadata)
                THEN json_extract(t.metadata, '$.memory_id') END
            LEFT JOIN summary_batch_events sbe ON sbe.event_id = t.id
            LEFT JOIN summary_batches b ON b.id = sbe.batch_id
            WHERE t.session_id = ? AND t.scope = 'private' AND t.object_id = ?
              AND t.event_type = m.memory_type AND t.subject_id = ? AND t.bot_id = ?
              AND t.checkpoint_discarded_at = '' AND t.import_batch_id = ''
              AND m.session_id = t.session_id AND m.owner_bot_id = t.bot_id
              AND m.lifecycle != 'archived' AND m.import_batch_id = ''
              AND (sbe.batch_id IS NULL OR (b.session_id = t.session_id AND b.scope = t.scope
                   AND (b.lease_token = '' OR b.lease_expires_at IS NULL OR b.lease_expires_at <= ?)))
              AND NOT EXISTS (
                  SELECT 1 FROM timeline other
                  WHERE t.message_id != '' AND other.session_id = t.session_id
                    AND other.message_id = t.message_id AND other.event_type = t.event_type
                    AND other.subject_id = ? AND other.checkpoint_discarded_at = ''
              )
            """,
            (session_id, user, source, source, utc_now(), target),
        )
        for row in rows:
            record = MemoryRecord.from_row_light(row)
            meta = json_loads(row["event_meta"], {})
            if (
                qq_companion_source(record) != source
                or record.platform not in {instance, platform}
                or meta.get("source_plugin") != COMPANION_PLUGIN
                or meta.get("platform") not in {instance, platform}
                or any(meta.get(key, source) != source for key in ("bot_id", "owner_bot_id"))
                or meta.get("user_id", user) != user
                or meta.get("persona_id", "") != record.metadata.get("persona_id", "")
            ):
                continue
            plan.memory_ids.add(record.id)
            if record.memory_type == "proactive_message":
                plan.proactive_ids.add(record.id)
            plan.timeline_ids.add(row["event_id"])
            if row["linked_batch"]:
                plan.batch_ids.add(row["linked_batch"])
        if plan.memory_ids:
            repairs[session_id] = plan
    return repairs


def apply_qq_companion_repair(store: Any, plan: QQCompanionRepair, now: str) -> None:
    """Run inside the clinic's backup-protected transaction. Keep the original row ids."""
    conn = store._conn
    for memory_id in plan.memory_ids:
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        record = MemoryRecord.from_row_light(row)
        set_companion_owner(record, plan.source, plan.target, platform=plan.platform)
        metadata = json_dumps(record.metadata)
        atom = store._memory_atom_record_for_row(
            row, reset_semantic_keys=True, metadata=metadata, platform=record.platform,
            owner_bot_id=record.owner_bot_id, subject_id=record.subject.id,
        )
        conn.execute(
            """
            UPDATE memories SET owner_bot_id = ?, subject_id = ?, platform = ?, metadata = ?,
                canonical_key = ?, content_fingerprint = ?, updated_at = ? WHERE id = ?
            """,
            (
                record.owner_bot_id, record.subject.id, record.platform, metadata,
                atom.canonical_key, atom.content_fingerprint, now, memory_id,
            ),
        )
        conn.execute(
            "UPDATE memory_person_links SET bot_id = ?, platform = ?, updated_at = ? WHERE memory_id = ?",
            (record.owner_bot_id, record.platform, now, memory_id),
        )
        refreshed = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        store._upsert_memory_fts_row(refreshed)

    for event_id in plan.timeline_ids:
        row = conn.execute("SELECT * FROM timeline WHERE id = ?", (event_id,)).fetchone()
        meta = json_loads(row["metadata"], {})
        meta.update(
            platform=plan.platform,
            bot_id=plan.target,
            owner_bot_id=plan.target,
            companion_original_bot_id=plan.source,
        )
        dedupe = ""
        if row["message_id"]:
            dedupe = stable_fingerprint(
                "timeline", row["event_type"], plan.platform, row["session_id"], plan.target, row["message_id"]
            )
        conn.execute(
            "UPDATE timeline SET bot_id = ?, subject_id = ?, metadata = ?, dedupe_key = ? WHERE id = ?",
            (plan.target, plan.target, json_dumps(meta), dedupe, event_id),
        )
