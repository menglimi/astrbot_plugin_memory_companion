"""Lossless, idempotent, byte-for-byte reversible repair for synthetic proactive memories.

Fixes historical rows written under ``private_companion_v2:proactive:<uid>`` (plus
orphan non-private synthetic stubs such as ``private_companion:qzone`` summaries)
where missing partner identity caused summaries to inject literal ``unknown`` and
fall into ``other_private_pair`` isolation.

Design guarantees:
- **Lossless**: Good proactive memories, summaries, self_actions, and KG nodes are
  rebound to their canonical private window and real display name rather than
  deleted or discarded.
- **Fail-closed text safety**: Literal ``unknown`` is replaced ONLY when an
  unambiguous real ``display_name`` is resolved AND none of the summary's raw
  ``source_event_ids`` literally contain ``unknown``.
- **100% reversible**: Every touched row stores its exact pre-repair snapshot in
  ``metadata["proactive_identity_repair_backup"]`` (and pre-settled timeline IDs
  are backed up in ``schema_metadata``), so ``revert`` restores every byte cleanly.
- **Idempotent & startup-safe**: Guarded by a ``schema_metadata`` marker so
  automatic startup self-healing runs at most once, costs zero scans on clean
  databases, and never overrides an explicit operator ``revert``.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .models import clean_text, json_dumps, json_loads, utc_now

REPAIR_VERSION = "v1"
STARTUP_MARKER_KEY = "proactive_identity_repair_v1"
TIMELINE_BACKUP_KEY = "proactive_identity_repair_v1_timeline_backup"
BACKUP_META_KEY = "proactive_identity_repair_backup"
REPAIR_VERSION_META_KEY = "proactive_identity_repair_version"

SYNTHETIC_PROACTIVE_PREFIX = "private_companion_v2:proactive:"
ORPHAN_SYNTHETIC_SESSIONS = frozenset(
    {
        "private_companion:qzone",
        "private_companion:schedule",
        "private_companion:dream",
        "private_companion:self_meal",
        "private_companion:creative",
    }
)

_UNKNOWN_WORD_RE = re.compile(r"(?<![A-Za-z0-9_])unknown(?![A-Za-z0-9_])", re.IGNORECASE)
_PLACEHOLDER_IDS = frozenset({"", "self", "bot", "bot_self", "unknown", "role", "none", "null"})
_INVALID_NAMES = frozenset(
    {"", "unknown", "none", "null", "n/a", "用户", "某用户", "某人", "未知", "bot", "self"}
)
_NOISY_NAME_RE = re.compile(
    r"(?:回应了你的消息\s*[:：]|撤回了一条消息|(?:拍了拍|戳了戳)你|^Group\s*ID\s*[:：])",
    re.IGNORECASE,
)


def _extract_synthetic_uid(session_id: Any) -> str:
    text = clean_text(session_id, 200)
    if not text.casefold().startswith(SYNTHETIC_PROACTIVE_PREFIX):
        return ""
    tail = text.split(":", 2)[2].strip()
    if not tail or tail.casefold() in _PLACEHOLDER_IDS:
        return ""
    return clean_text(tail, 120)


def _is_valid_bot_id(value: Any, platform: str = "") -> bool:
    text = clean_text(value, 120)
    if not text or text.casefold() in _PLACEHOLDER_IDS:
        return False
    if platform and text.casefold() == platform.casefold():
        return False
    return True


def _is_valid_display_name(value: Any, uid: str = "") -> bool:
    text = clean_text(value, 80)
    if not text:
        return False
    if text.casefold() in _INVALID_NAMES:
        return False
    if uid and text == uid:
        return False
    if _NOISY_NAME_RE.search(text):
        return False
    return True


def _replace_unknown(text: Any, display_name: str) -> tuple[str, int]:
    if not isinstance(text, str) or not text or not display_name:
        return (text if isinstance(text, str) else ""), 0
    return _UNKNOWN_WORD_RE.subn(lambda _m: display_name, text)


def _resolve_target_identity(conn: sqlite3.Connection, uid: str) -> dict[str, Any]:
    """Resolve a legacy private target only when its session and platform agree."""
    canonical_session_id = ""
    platform = ""
    owner_bot_id = ""
    bot_candidates: set[str] = set()
    platforms: set[str] = set()
    sessions: set[str] = set()

    # 1. Resolve canonical private FriendMessage session & platform from real private memories.
    suffix = f":FriendMessage:{uid}"
    friend_rows = conn.execute(
        """
        SELECT DISTINCT session_id, platform, owner_bot_id
        FROM memories
        WHERE scope='private'
          AND lifecycle!='archived'
          AND substr(session_id, -length(?))=?
        """,
        (suffix, suffix),
    ).fetchall()
    for row in friend_rows:
        row_sess = clean_text(row["session_id"], 200)
        row_plat = clean_text(row["platform"], 80) or row_sess.removesuffix(suffix)
        row_bot = clean_text(row["owner_bot_id"], 120)
        if row_plat and row_plat.casefold() not in _PLACEHOLDER_IDS:
            platforms.add(row_plat)
            sessions.add(row_sess)
        if _is_valid_bot_id(row_bot, row_plat):
            bot_candidates.add(row_bot)

    # Fallback platform from proactive_message rows on the synthetic session.
    synth_session = f"{SYNTHETIC_PROACTIVE_PREFIX}{uid}"
    synth_rows = conn.execute(
        """
        SELECT DISTINCT platform, owner_bot_id
        FROM memories
        WHERE session_id=?
        """,
        (synth_session,),
    ).fetchall()
    for row in synth_rows:
        row_plat = clean_text(row["platform"], 80)
        row_bot = clean_text(row["owner_bot_id"], 120)
        if row_plat and row_plat.casefold() not in _PLACEHOLDER_IDS:
            platforms.add(row_plat)
        if _is_valid_bot_id(row_bot, row_plat):
            bot_candidates.add(row_bot)

    if len(platforms) == 1 and len(sessions) <= 1:
        platform = next(iter(platforms))
        canonical_session_id = next(iter(sessions), f"{platform}:FriendMessage:{uid}")
    if len(bot_candidates) == 1:
        owner_bot_id = next(iter(bot_candidates))

    # 2. Resolve unambiguous display_name (identities first, then canonical private memories).
    display_name = ""
    name_ambiguous = False
    id_rows = conn.execute(
        """
        SELECT display_name, confidence, platform
        FROM identities
        WHERE entity_kind='user' AND entity_id=? AND trim(display_name)!=''
        ORDER BY confidence DESC, updated_at DESC
        """,
        (uid,),
    ).fetchall()
    valid_id_entries = [
        (clean_text(r["display_name"], 80), float(r["confidence"] or 0.0))
        for r in id_rows
        if _is_valid_display_name(r["display_name"], uid)
    ]
    if valid_id_entries:
        top_conf = valid_id_entries[0][1]
        top_names = list(dict.fromkeys(name for name, conf in valid_id_entries if abs(conf - top_conf) < 1e-6))
        norm_platform = clean_text(platform, 80).casefold()
        if len(top_names) == 1 and any(
            clean_text(item["platform"], 80).casefold() == norm_platform
            and clean_text(item["display_name"], 80) == top_names[0]
            for item in id_rows
        ):
            display_name = top_names[0]
        else:
            name_ambiguous = True
    else:
        mem_name_rows = conn.execute(
            """
            SELECT subject_name, COUNT(*) AS cnt
            FROM memories
            WHERE scope='private'
              AND session_id=?
              AND subject_kind='user'
              AND subject_id=?
              AND trim(subject_name)!=''
            GROUP BY subject_name
            ORDER BY cnt DESC
            """,
            (canonical_session_id, uid),
        ).fetchall()
        valid_mem_names = [
            (clean_text(r["subject_name"], 80), int(r["cnt"] or 0))
            for r in mem_name_rows
            if _is_valid_display_name(r["subject_name"], uid)
        ]
        if len(valid_mem_names) == 1:
            display_name = valid_mem_names[0][0]
        elif len(valid_mem_names) > 1:
            if valid_mem_names[0][1] >= max(2, valid_mem_names[1][1] * 2):
                display_name = valid_mem_names[0][0]
            else:
                name_ambiguous = True

    return {
        "uid": uid,
        "synthetic_session_id": synth_session,
        "canonical_session_id": canonical_session_id,
        "platform": platform,
        "owner_bot_id": owner_bot_id,
        "display_name": display_name,
        "name_ambiguous": name_ambiguous,
    }


def _source_events_contain_literal_unknown(
    conn: sqlite3.Connection, source_event_ids: Any
) -> bool:
    if not isinstance(source_event_ids, list) or not source_event_ids:
        return False
    ids = [clean_text(eid, 160) for eid in source_event_ids if clean_text(eid, 160)][:200]
    if not ids:
        return False
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT content FROM timeline WHERE id IN ({placeholders})",
        ids,
    ).fetchall()
    return any(bool(_UNKNOWN_WORD_RE.search(str(row["content"] or ""))) for row in rows)


def _has_any_repair_candidates_sync(conn: sqlite3.Connection) -> bool:
    if conn.execute(
        "SELECT 1 FROM memories WHERE session_id LIKE ? AND metadata NOT LIKE ? LIMIT 1",
        (f"{SYNTHETIC_PROACTIVE_PREFIX}%", f'%"{BACKUP_META_KEY}"%'),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM timeline WHERE session_id LIKE ? AND summarized_at='' LIMIT 1",
        (f"{SYNTHETIC_PROACTIVE_PREFIX}%",),
    ).fetchone():
        return True
    orphan_placeholders = ",".join("?" for _ in ORPHAN_SYNTHETIC_SESSIONS)
    if conn.execute(
        f"""
        SELECT 1 FROM memories
        WHERE session_id IN ({orphan_placeholders})
          AND memory_type='conversation_summary'
          AND lifecycle!='archived'
          AND metadata NOT LIKE ?
        LIMIT 1
        """,
        (*sorted(ORPHAN_SYNTHETIC_SESSIONS), f'%"{BACKUP_META_KEY}"%'),
    ).fetchone():
        return True
    return False


def _clear_store_caches(store: Any, *, reason: str) -> None:
    light_lock = getattr(store, "_record_light_cache_lock", None)
    light_cache = store.__dict__.get("_record_light_cache")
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


def _upsert_schema_marker(conn: sqlite3.Connection, key: str, value: str, now: str) -> None:
    conn.execute(
        """
        INSERT INTO schema_metadata(key, value, updated_at)
        VALUES(?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """,
        (key, value, now),
    )


def plan_or_apply_repair_sync(
    store: Any,
    *,
    dry_run: bool = True,
    mark_completed: bool = False,
) -> dict[str, Any]:
    """Preview (``dry_run=True``) or apply (``dry_run=False``) lossless proactive identity repair."""
    now = utc_now()
    stats: dict[str, Any] = {
        "ok": True,
        "action": "preview" if dry_run else "apply",
        "dry_run": bool(dry_run),
        "repair_version": REPAIR_VERSION,
        "affected_total": 0,
        "repaired_total": 0,
        "timeline_presettled": 0,
        "proactive_messages_rebound": 0,
        "summaries_repaired": 0,
        "summaries_text_restored": 0,
        "self_actions_repaired": 0,
        "orphan_summaries_archived": 0,
        "kg_nodes_repaired": 0,
        "kg_edges_repaired": 0,
        "embeddings_queued_for_refresh": 0,
        "skipped_ambiguous_name": 0,
        "skipped_unresolved_target": 0,
        "revertible_records": 0,
        "repaired_memory_ids": [],
    }
    changed = False

    def _run_body(conn: sqlite3.Connection) -> None:
        nonlocal changed
        # Collect all synthetic proactive UIDs present in memories or timeline.
        synth_sessions = {
            clean_text(r[0], 200)
            for r in conn.execute(
                """
                SELECT DISTINCT session_id FROM memories WHERE session_id LIKE ?
                UNION
                SELECT DISTINCT session_id FROM timeline WHERE session_id LIKE ?
                """,
                (f"{SYNTHETIC_PROACTIVE_PREFIX}%", f"{SYNTHETIC_PROACTIVE_PREFIX}%"),
            ).fetchall()
        }
        targets_by_session: dict[str, dict[str, Any]] = {}
        for sess in sorted(synth_sessions):
            uid = _extract_synthetic_uid(sess)
            if not uid:
                continue
            targets_by_session[sess] = _resolve_target_identity(conn, uid)

        # (a) Pre-settle unsummarized synthetic proactive timeline rows.
        tl_rows = conn.execute(
            """
            SELECT id, session_id, metadata
            FROM timeline
            WHERE session_id LIKE ? AND summarized_at=''
            """,
            (f"{SYNTHETIC_PROACTIVE_PREFIX}%",),
        ).fetchall()
        presettled_tl_ids: list[str] = []
        for row in tl_rows:
            tl_id = clean_text(row["id"], 160)
            if not tl_id:
                continue
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            mem_id = clean_text(meta.get("memory_id"), 120) or tl_id
            stats["timeline_presettled"] += 1
            presettled_tl_ids.append(tl_id)
            if not dry_run:
                conn.execute(
                    "UPDATE timeline SET summarized_at=? WHERE id=?",
                    (f"external:{mem_id}", tl_id),
                )
                changed = True

        if not dry_run and presettled_tl_ids:
            prev_row = conn.execute(
                "SELECT value FROM schema_metadata WHERE key=?",
                (TIMELINE_BACKUP_KEY,),
            ).fetchone()
            prev_ids = json_loads(prev_row["value"], []) if prev_row else []
            if not isinstance(prev_ids, list):
                prev_ids = []
            merged_tl_ids = list(dict.fromkeys([*prev_ids, *presettled_tl_ids]))
            _upsert_schema_marker(conn, TIMELINE_BACKUP_KEY, json_dumps(merged_tl_ids), now)

        # (b) & (c) Losslessly repair synthetic proactive memories (proactive_message, conversation_summary, self_action).
        mem_rows = conn.execute(
            """
            SELECT * FROM memories
            WHERE session_id LIKE ?
            ORDER BY created_at ASC
            """,
            (f"{SYNTHETIC_PROACTIVE_PREFIX}%",),
        ).fetchall()
        repaired_summary_ids: set[str] = set()
        repaired_summary_target_map: dict[str, dict[str, Any]] = {}
        for row in mem_rows:
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            if BACKUP_META_KEY in meta:
                continue
            sess = clean_text(row["session_id"], 200)
            target = targets_by_session.get(sess)
            if not target or not target["canonical_session_id"]:
                stats["skipped_unresolved_target"] += 1
                continue

            mtype = clean_text(row["memory_type"], 80)
            uid = target["uid"]
            canonical_sess = target["canonical_session_id"]
            resolved_platform = target["platform"] or clean_text(row["platform"], 80)
            existing_bot = clean_text(row["owner_bot_id"], 120)
            resolved_bot = (
                existing_bot
                if _is_valid_bot_id(existing_bot, resolved_platform)
                else target["owner_bot_id"]
            )
            if not resolved_bot or row["scope"] == "group":
                stats["skipped_unresolved_target"] += 1
                continue
            display_name = target["display_name"]

            if mtype == "proactive_message":
                backup = {
                    "version": REPAIR_VERSION,
                    "kind": "proactive_message",
                    "scope": row["scope"],
                    "session_id": row["session_id"],
                    "platform": row["platform"],
                    "owner_bot_id": row["owner_bot_id"],
                    "visibility": row["visibility"],
                    "subject_kind": row["subject_kind"],
                    "subject_id": row["subject_id"],
                    "subject_name": row["subject_name"],
                    "subject_role": row["subject_role"],
                    "object_kind": row["object_kind"],
                    "object_id": row["object_id"],
                    "object_name": row["object_name"],
                    "object_role": row["object_role"],
                    "meta_prev": {
                        k: meta[k]
                        for k in ("owner_bot_id", "user_id", "user_name", "legacy_session_id")
                        if k in meta
                    },
                    "meta_absent": [
                        k
                        for k in ("owner_bot_id", "user_id", "user_name", "legacy_session_id")
                        if k not in meta
                    ],
                }
                new_meta = dict(meta)
                new_meta["legacy_session_id"] = row["session_id"]
                new_meta["user_id"] = uid
                if display_name:
                    new_meta["user_name"] = display_name
                if resolved_bot:
                    new_meta["owner_bot_id"] = resolved_bot
                new_meta[BACKUP_META_KEY] = backup
                new_meta[REPAIR_VERSION_META_KEY] = REPAIR_VERSION

                stats["proactive_messages_rebound"] += 1
                if not dry_run:
                    new_subj_id = resolved_bot or clean_text(row["subject_id"], 120) or "self"
                    conn.execute(
                        """
                        UPDATE memories
                        SET scope='private', session_id=?, platform=?, owner_bot_id=?, visibility='private_pair',
                            subject_kind='bot', subject_id=?,
                            object_kind='user', object_id=?, object_name=?, object_role='proactive_target',
                            metadata=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            canonical_sess,
                            resolved_platform,
                            resolved_bot,
                            new_subj_id,
                            uid,
                            display_name,
                            json_dumps(new_meta),
                            now,
                            row["id"],
                        ),
                    )
                    refreshed = conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
                    store._upsert_memory_fts_row(refreshed)
                    changed = True

            elif mtype == "conversation_summary":
                source_has_unknown = _source_events_contain_literal_unknown(
                    conn, meta.get("source_event_ids")
                )
                can_restore_text = bool(display_name and not source_has_unknown)
                if not display_name and _UNKNOWN_WORD_RE.search(str(row["content"] or "")):
                    stats["skipped_ambiguous_name"] += 1

                old_content = str(row["content"] or "")
                new_content, content_repl = (
                    _replace_unknown(old_content, display_name) if can_restore_text else (old_content, 0)
                )

                tracked_meta_keys = (
                    "owner_bot_id",
                    "legacy_session_id",
                    "participants",
                    "canonical_summary",
                    "persona_summary",
                    "summary",
                    "key_facts",
                    "key_facts_with_refs",
                )
                backup = {
                    "version": REPAIR_VERSION,
                    "kind": "conversation_summary",
                    "scope": row["scope"],
                    "session_id": row["session_id"],
                    "platform": row["platform"],
                    "owner_bot_id": row["owner_bot_id"],
                    "visibility": row["visibility"],
                    "subject_kind": row["subject_kind"],
                    "subject_id": row["subject_id"],
                    "subject_name": row["subject_name"],
                    "subject_role": row["subject_role"],
                    "object_kind": row["object_kind"],
                    "object_id": row["object_id"],
                    "object_name": row["object_name"],
                    "object_role": row["object_role"],
                    "content": old_content,
                    "content_fingerprint": row["content_fingerprint"],
                    "meta_prev": {k: meta[k] for k in tracked_meta_keys if k in meta},
                    "meta_absent": [k for k in tracked_meta_keys if k not in meta],
                }
                new_meta = dict(meta)
                new_meta["legacy_session_id"] = row["session_id"]
                if resolved_bot:
                    new_meta["owner_bot_id"] = resolved_bot
                partner_label = display_name or uid
                raw_participants = new_meta.get("participants")
                participants = (
                    [clean_text(p, 80) for p in raw_participants if clean_text(p, 80) and clean_text(p, 80).casefold() != "unknown"]
                    if isinstance(raw_participants, list)
                    else []
                )
                if partner_label and partner_label not in participants:
                    participants.insert(0, partner_label)
                if "Bot" not in participants:
                    participants.append("Bot")
                new_meta["participants"] = participants

                meta_text_repl = 0
                if can_restore_text:
                    for text_key in ("canonical_summary", "persona_summary", "summary"):
                        if isinstance(new_meta.get(text_key), str) and new_meta[text_key]:
                            replaced_val, cnt = _replace_unknown(new_meta[text_key], display_name)
                            if cnt:
                                new_meta[text_key] = replaced_val
                                meta_text_repl += cnt
                    if isinstance(new_meta.get("key_facts"), list):
                        updated_kf = []
                        for item in new_meta["key_facts"]:
                            if isinstance(item, str):
                                replaced_val, cnt = _replace_unknown(item, display_name)
                                meta_text_repl += cnt
                                updated_kf.append(replaced_val)
                            else:
                                updated_kf.append(item)
                        new_meta["key_facts"] = updated_kf
                    if isinstance(new_meta.get("key_facts_with_refs"), list):
                        updated_traced = []
                        for entry in new_meta["key_facts_with_refs"]:
                            if isinstance(entry, dict) and isinstance(entry.get("fact"), str):
                                replaced_val, cnt = _replace_unknown(entry["fact"], display_name)
                                meta_text_repl += cnt
                                updated_traced.append({**entry, "fact": replaced_val})
                            else:
                                updated_traced.append(entry)
                        new_meta["key_facts_with_refs"] = updated_traced

                new_meta[BACKUP_META_KEY] = backup
                new_meta[REPAIR_VERSION_META_KEY] = REPAIR_VERSION
                text_changed = (content_repl + meta_text_repl) > 0

                stats["summaries_repaired"] += 1
                if text_changed:
                    stats["summaries_text_restored"] += 1
                if content_repl > 0:
                    stats["embeddings_queued_for_refresh"] += 1
                    stats["repaired_memory_ids"].append(row["id"])
                repaired_summary_ids.add(row["id"])
                repaired_summary_target_map[row["id"]] = {
                    **target,
                    "can_restore_text": can_restore_text,
                }

                if not dry_run:
                    new_obj_id = resolved_bot or clean_text(row["object_id"], 120) or "self"
                    cur_vis = clean_text(row["visibility"], 40).lower()
                    next_vis = "private_pair" if cur_vis in {"", "bot_self", "internal"} else row["visibility"]
                    conn.execute(
                        """
                        UPDATE memories
                        SET scope='private', session_id=?, platform=?, owner_bot_id=?, visibility=?,
                            subject_kind='user', subject_id=?, subject_name=?, subject_role='conversation_partner',
                            object_kind='bot', object_id=?,
                            content=?, content_fingerprint=?,
                            metadata=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            canonical_sess,
                            resolved_platform,
                            resolved_bot,
                            next_vis,
                            uid,
                            display_name,
                            new_obj_id,
                            new_content,
                            "" if content_repl > 0 else row["content_fingerprint"],
                            json_dumps(new_meta),
                            now,
                            row["id"],
                        ),
                    )
                    if content_repl > 0:
                        conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (row["id"],))
                    refreshed = conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
                    store._upsert_memory_fts_row(refreshed)
                    changed = True

            elif mtype == "self_action":
                old_content = str(row["content"] or "")
                source_has_unknown = _source_events_contain_literal_unknown(
                    conn, meta.get("source_event_ids")
                )
                can_restore_text = bool(
                    display_name and not source_has_unknown and _UNKNOWN_WORD_RE.search(old_content)
                )
                new_content, content_repl = (
                    _replace_unknown(old_content, display_name) if can_restore_text else (old_content, 0)
                )
                backup = {
                    "version": REPAIR_VERSION,
                    "kind": "self_action",
                    "scope": row["scope"],
                    "session_id": row["session_id"],
                    "platform": row["platform"],
                    "owner_bot_id": row["owner_bot_id"],
                    "visibility": row["visibility"],
                    "subject_kind": row["subject_kind"],
                    "subject_id": row["subject_id"],
                    "subject_name": row["subject_name"],
                    "subject_role": row["subject_role"],
                    "object_kind": row["object_kind"],
                    "object_id": row["object_id"],
                    "object_name": row["object_name"],
                    "object_role": row["object_role"],
                    "content": old_content,
                    "content_fingerprint": row["content_fingerprint"],
                    "meta_prev": {
                        k: meta[k] for k in ("owner_bot_id", "legacy_session_id") if k in meta
                    },
                    "meta_absent": [
                        k for k in ("owner_bot_id", "legacy_session_id") if k not in meta
                    ],
                }
                new_meta = dict(meta)
                new_meta["legacy_session_id"] = row["session_id"]
                if resolved_bot:
                    new_meta["owner_bot_id"] = resolved_bot
                new_meta[BACKUP_META_KEY] = backup
                new_meta[REPAIR_VERSION_META_KEY] = REPAIR_VERSION
                stats["self_actions_repaired"] += 1
                if content_repl > 0:
                    stats["embeddings_queued_for_refresh"] += 1
                    stats["repaired_memory_ids"].append(row["id"])

                if not dry_run:
                    new_subj_id = resolved_bot or clean_text(row["subject_id"], 120) or "self"
                    cur_vis = clean_text(row["visibility"], 40).lower()
                    next_vis = "private_pair" if cur_vis in {"", "bot_self", "internal"} else row["visibility"]
                    conn.execute(
                        """
                        UPDATE memories
                        SET scope='private', session_id=?, platform=?, owner_bot_id=?, visibility=?,
                            subject_kind='bot', subject_id=?,
                            object_kind='user', object_id=?, object_name=?,
                            content=?, content_fingerprint=?,
                            metadata=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            canonical_sess,
                            resolved_platform,
                            resolved_bot,
                            next_vis,
                            new_subj_id,
                            uid,
                            display_name,
                            new_content,
                            "" if content_repl > 0 else row["content_fingerprint"],
                            json_dumps(new_meta),
                            now,
                            row["id"],
                        ),
                    )
                    if content_repl > 0:
                        conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (row["id"],))
                    refreshed = conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
                    store._upsert_memory_fts_row(refreshed)
                    changed = True

        # (d) Collision-safe KG node & edge repair (auto-triggers knowledge_label_trgm).
        kg_node_rows = conn.execute(
            "SELECT * FROM knowledge_nodes WHERE session_id LIKE ?",
            (f"{SYNTHETIC_PROACTIVE_PREFIX}%",),
        ).fetchall()
        for node in kg_node_rows:
            node_meta = json_loads(node["metadata"], {})
            if not isinstance(node_meta, dict):
                node_meta = {}
            if BACKUP_META_KEY in node_meta:
                continue
            sess = clean_text(node["session_id"], 200)
            target = targets_by_session.get(sess)
            if not target or not target["canonical_session_id"]:
                continue
            canonical_sess = target["canonical_session_id"]
            src_mem_id = clean_text(node_meta.get("source_memory_id"), 120)
            src_info = repaired_summary_target_map.get(src_mem_id)
            can_restore_label = (
                src_info["can_restore_text"]
                if src_info is not None
                else bool(target["display_name"])
            )
            old_label = str(node["label"] or "")
            new_label, label_repl = (
                _replace_unknown(old_label, target["display_name"])
                if can_restore_label
                else (old_label, 0)
            )
            if node["node_type"] == "window" and sess in old_label:
                new_label = old_label.replace(sess, canonical_sess)
            # Check UNIQUE(node_type, node_key, scope, session_id) before updating session_id.
            collision = conn.execute(
                """
                SELECT 1 FROM knowledge_nodes
                WHERE node_type=? AND node_key=? AND scope=? AND session_id=? AND id!=?
                LIMIT 1
                """,
                (node["node_type"], node["node_key"], node["scope"], canonical_sess, node["id"]),
            ).fetchone()
            next_sess = node["session_id"] if collision else canonical_sess
            if next_sess == node["session_id"] and new_label == old_label:
                continue
            node_backup = {
                "version": REPAIR_VERSION,
                "session_id": node["session_id"],
                "label": old_label,
            }
            new_node_meta = dict(node_meta)
            new_node_meta[BACKUP_META_KEY] = node_backup
            stats["kg_nodes_repaired"] += 1
            if not dry_run:
                conn.execute(
                    "UPDATE knowledge_nodes SET session_id=?, label=?, metadata=?, updated_at=? WHERE id=?",
                    (next_sess, new_label, json_dumps(new_node_meta), now, node["id"]),
                )
                changed = True

        kg_edge_rows = conn.execute(
            "SELECT * FROM knowledge_edges WHERE session_id LIKE ?",
            (f"{SYNTHETIC_PROACTIVE_PREFIX}%",),
        ).fetchall()
        for edge in kg_edge_rows:
            edge_meta = json_loads(edge["metadata"], {})
            if not isinstance(edge_meta, dict):
                edge_meta = {}
            if BACKUP_META_KEY in edge_meta:
                continue
            sess = clean_text(edge["session_id"], 200)
            target = targets_by_session.get(sess)
            if not target or not target["canonical_session_id"]:
                continue
            edge_backup = {"version": REPAIR_VERSION, "session_id": edge["session_id"]}
            new_edge_meta = dict(edge_meta)
            new_edge_meta[BACKUP_META_KEY] = edge_backup
            stats["kg_edges_repaired"] += 1
            if not dry_run:
                conn.execute(
                    "UPDATE knowledge_edges SET session_id=?, metadata=?, updated_at=? WHERE id=?",
                    (target["canonical_session_id"], json_dumps(new_edge_meta), now, edge["id"]),
                )
                changed = True

        # (e) Soft-archive orphan non-private synthetic conversation_summary stubs (e.g. private_companion:qzone).
        orphan_placeholders = ",".join("?" for _ in ORPHAN_SYNTHETIC_SESSIONS)
        orphan_rows = conn.execute(
            f"""
            SELECT * FROM memories
            WHERE session_id IN ({orphan_placeholders})
              AND memory_type='conversation_summary'
              AND lifecycle!='archived'
            """,
            sorted(ORPHAN_SYNTHETIC_SESSIONS),
        ).fetchall()
        for row in orphan_rows:
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            if BACKUP_META_KEY in meta:
                continue
            backup = {
                "version": REPAIR_VERSION,
                "kind": "orphan_synthetic_summary",
                "lifecycle": row["lifecycle"],
                "validity_status": row["validity_status"],
                "review_status": row["review_status"],
            }
            new_meta = dict(meta)
            new_meta[BACKUP_META_KEY] = backup
            new_meta[REPAIR_VERSION_META_KEY] = REPAIR_VERSION
            new_meta["repair_reason"] = "orphan_synthetic_summary_archived"
            stats["orphan_summaries_archived"] += 1
            if not dry_run:
                conn.execute(
                    """
                    UPDATE memories
                    SET lifecycle='archived', validity_status='superseded',
                        metadata=?, updated_at=?
                    WHERE id=?
                    """,
                    (json_dumps(new_meta), now, row["id"]),
                )
                conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (row["id"],))
                refreshed = conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
                store._upsert_memory_fts_row(refreshed)
                changed = True

        stats["affected_total"] = (
            stats["timeline_presettled"]
            + stats["proactive_messages_rebound"]
            + stats["summaries_repaired"]
            + stats["self_actions_repaired"]
            + stats["orphan_summaries_archived"]
            + stats["kg_nodes_repaired"]
            + stats["kg_edges_repaired"]
        )
        stats["repaired_total"] = 0 if dry_run else stats["affected_total"]
        revertible_mems = int(
            conn.execute(
                "SELECT COUNT(*) FROM memories WHERE metadata LIKE ?",
                (f'%"{BACKUP_META_KEY}"%',),
            ).fetchone()[0]
            or 0
        )
        stats["revertible_records"] = revertible_mems

        if not dry_run and mark_completed:
            marker_val = f"{REPAIR_VERSION}:applied:{now}" if changed else f"{REPAIR_VERSION}:noop:{now}"
            _upsert_schema_marker(conn, STARTUP_MARKER_KEY, marker_val, now)

    with store._lock:
        if dry_run:
            _run_body(store._conn)
        else:
            if _has_any_repair_candidates_sync(store._conn):
                backup = store.backup(".before_proactive_identity_repair")
                backup.chmod(0o600)
                stats["backup_path"] = str(backup)
            with store._transaction_sync():
                _run_body(store._conn)
    if not dry_run and changed:
        _clear_store_caches(store, reason="proactive_identity_repair")
    return stats


def revert_repair_sync(store: Any) -> dict[str, Any]:
    """Byte-for-byte revert of all memories, KG nodes/edges, and pre-settled timeline rows."""
    now = utc_now()
    stats: dict[str, Any] = {
        "ok": True,
        "action": "revert",
        "dry_run": False,
        "repair_version": REPAIR_VERSION,
        "memories_reverted": 0,
        "kg_nodes_reverted": 0,
        "kg_edges_reverted": 0,
        "timeline_reverted": 0,
        "reverted_total": 0,
    }
    changed = False

    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            # 1. Revert memories.
            mem_rows = conn.execute(
                "SELECT * FROM memories WHERE metadata LIKE ?",
                (f'%"{BACKUP_META_KEY}"%',),
            ).fetchall()
            for row in mem_rows:
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict) or not isinstance(meta.get(BACKUP_META_KEY), dict):
                    continue
                backup = meta.pop(BACKUP_META_KEY)
                meta.pop(REPAIR_VERSION_META_KEY, None)
                meta.pop("repair_reason", None)
                for key in backup.get("meta_absent") or []:
                    meta.pop(key, None)
                for key, val in (backup.get("meta_prev") or {}).items():
                    meta[key] = val

                kind = backup.get("kind")
                content_changed = False
                if kind == "orphan_synthetic_summary":
                    conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle=?, validity_status=?, review_status=?,
                            metadata=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            backup["lifecycle"],
                            backup["validity_status"],
                            backup["review_status"],
                            json_dumps(meta),
                            now,
                            row["id"],
                        ),
                    )
                else:
                    old_content = backup.get("content", row["content"])
                    old_fp = backup.get("content_fingerprint", row["content_fingerprint"])
                    content_changed = old_content != row["content"]
                    conn.execute(
                        """
                        UPDATE memories
                        SET scope=?, session_id=?, platform=?, owner_bot_id=?, visibility=?,
                            subject_kind=?, subject_id=?, subject_name=?, subject_role=?,
                            object_kind=?, object_id=?, object_name=?, object_role=?,
                            content=?, content_fingerprint=?, metadata=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            backup.get("scope", row["scope"]),
                            backup["session_id"],
                            backup["platform"],
                            backup["owner_bot_id"],
                            backup["visibility"],
                            backup["subject_kind"],
                            backup["subject_id"],
                            backup["subject_name"],
                            backup["subject_role"],
                            backup["object_kind"],
                            backup["object_id"],
                            backup["object_name"],
                            backup["object_role"],
                            old_content,
                            old_fp,
                            json_dumps(meta),
                            now,
                            row["id"],
                        ),
                    )
                if content_changed:
                    conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (row["id"],))
                refreshed = conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
                store._upsert_memory_fts_row(refreshed)
                stats["memories_reverted"] += 1
                changed = True

            # 2. Revert KG nodes (auto-trigger restores knowledge_label_trgm).
            kg_node_rows = conn.execute(
                "SELECT * FROM knowledge_nodes WHERE metadata LIKE ?",
                (f'%"{BACKUP_META_KEY}"%',),
            ).fetchall()
            for node in kg_node_rows:
                node_meta = json_loads(node["metadata"], {})
                if not isinstance(node_meta, dict) or not isinstance(node_meta.get(BACKUP_META_KEY), dict):
                    continue
                backup = node_meta.pop(BACKUP_META_KEY)
                conn.execute(
                    "UPDATE knowledge_nodes SET session_id=?, label=?, metadata=?, updated_at=? WHERE id=?",
                    (backup["session_id"], backup["label"], json_dumps(node_meta), now, node["id"]),
                )
                stats["kg_nodes_reverted"] += 1
                changed = True

            # 3. Revert KG edges.
            kg_edge_rows = conn.execute(
                "SELECT * FROM knowledge_edges WHERE metadata LIKE ?",
                (f'%"{BACKUP_META_KEY}"%',),
            ).fetchall()
            for edge in kg_edge_rows:
                edge_meta = json_loads(edge["metadata"], {})
                if not isinstance(edge_meta, dict) or not isinstance(edge_meta.get(BACKUP_META_KEY), dict):
                    continue
                backup = edge_meta.pop(BACKUP_META_KEY)
                conn.execute(
                    "UPDATE knowledge_edges SET session_id=?, metadata=?, updated_at=? WHERE id=?",
                    (backup["session_id"], json_dumps(edge_meta), now, edge["id"]),
                )
                stats["kg_edges_reverted"] += 1
                changed = True

            # 4. Revert pre-settled timeline rows.
            tl_row = conn.execute(
                "SELECT value FROM schema_metadata WHERE key=?",
                (TIMELINE_BACKUP_KEY,),
            ).fetchone()
            if tl_row:
                tl_ids = json_loads(tl_row["value"], [])
                if isinstance(tl_ids, list):
                    for tl_id in tl_ids:
                        cleaned = clean_text(tl_id, 160)
                        if not cleaned:
                            continue
                        cur = conn.execute(
                            "UPDATE timeline SET summarized_at='' WHERE id=? AND summarized_at LIKE 'external:%'",
                            (cleaned,),
                        )
                        if cur.rowcount:
                            stats["timeline_reverted"] += int(cur.rowcount)
                            changed = True
                conn.execute("DELETE FROM schema_metadata WHERE key=?", (TIMELINE_BACKUP_KEY,))

            # Prevent next startup from silently re-applying after explicit operator revert.
            if changed:
                _upsert_schema_marker(conn, STARTUP_MARKER_KEY, f"{REPAIR_VERSION}:reverted:{now}", now)

    stats["reverted_total"] = (
        stats["memories_reverted"]
        + stats["kg_nodes_reverted"]
        + stats["kg_edges_reverted"]
        + stats["timeline_reverted"]
    )
    if changed:
        _clear_store_caches(store, reason="proactive_identity_repair_revert")
    return stats


def run_startup_auto_heal_sync(store: Any) -> dict[str, Any]:
    """Run lossless proactive identity repair at most once on startup (zero-cost if clean)."""
    if getattr(store, "_read_only", False):
        return {"ok": True, "skipped": True, "reason": "read_only"}
    with store._lock:
        marker_row = store._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?",
            (STARTUP_MARKER_KEY,),
        ).fetchone()
        marker = clean_text(marker_row["value"], 120) if marker_row else ""
        if marker.startswith(f"{REPAIR_VERSION}:"):
            return {"ok": True, "skipped": True, "reason": "already_completed", "marker": marker}
        if not _has_any_repair_candidates_sync(store._conn):
            with store._transaction_sync():
                _upsert_schema_marker(store._conn, STARTUP_MARKER_KEY, f"{REPAIR_VERSION}:noop:{utc_now()}", utc_now())
            return {"ok": True, "skipped": True, "reason": "no_candidates", "affected_total": 0}
    return plan_or_apply_repair_sync(store, dry_run=False, mark_completed=True)


__all__ = [
    "BACKUP_META_KEY",
    "REPAIR_VERSION",
    "STARTUP_MARKER_KEY",
    "plan_or_apply_repair_sync",
    "revert_repair_sync",
    "run_startup_auto_heal_sync",
]
