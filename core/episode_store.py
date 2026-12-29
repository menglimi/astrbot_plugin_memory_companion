"""First-class Episode event segment storage, auto-idempotent migration, and scoped retrieval.

Represents coherent multi-turn event segments with title, summary, time span,
evidence hash, source memory IDs (indexed via ``episode_memory_links``), and
optional embedding vector inside auto-migrated ``memory_episodes`` and
``episode_memory_links`` tables strictly honoring scope/persona/bot/user
isolation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
import sqlite3
import struct
import threading
from typing import Any, Mapping, Sequence

from .models import clean_text, json_dumps, json_loads, new_id, utc_now


@dataclass(slots=True)
class EpisodeRecord:
    """First-class semantic Episode event segment."""

    id: str
    title: str
    summary: str
    scope: str = "private"
    session_id: str = ""
    platform: str = ""
    owner_bot_id: str = ""
    persona_id: str = ""
    group_id: str = ""
    user_id: str = ""
    start_at: str = ""
    end_at: str = ""
    memory_ids: list[str] = field(default_factory=list)
    evidence_hash: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "scope": self.scope,
            "session_id": self.session_id,
            "platform": self.platform,
            "owner_bot_id": self.owner_bot_id,
            "persona_id": self.persona_id,
            "group_id": self.group_id,
            "user_id": self.user_id,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "memory_ids": list(self.memory_ids),
            "memory_count": len(self.memory_ids),
            "evidence_hash": self.evidence_hash,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _escape_like_literal(raw: str) -> str:
    return str(raw or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def ensure_episodes_schema_sync(conn: sqlite3.Connection) -> None:
    """Auto-idempotent SQLite migration creating ``memory_episodes`` and ``episode_memory_links``.

    Uses individual ``conn.execute()`` calls (NEVER ``executescript()``) so it
    never issues an implicit ``COMMIT`` inside an active transaction.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_episodes (
            id TEXT PRIMARY KEY,
            scope TEXT NOT NULL DEFAULT 'private',
            session_id TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '',
            owner_bot_id TEXT NOT NULL DEFAULT '',
            persona_id TEXT NOT NULL DEFAULT '',
            group_id TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            start_at TEXT NOT NULL DEFAULT '',
            end_at TEXT NOT NULL DEFAULT '',
            memory_ids_json TEXT NOT NULL DEFAULT '[]',
            evidence_hash TEXT NOT NULL DEFAULT '',
            vector_blob BLOB DEFAULT NULL,
            vector_dim INTEGER NOT NULL DEFAULT 0,
            metadata TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_episodes_scope_time "
        "ON memory_episodes(scope, session_id, start_at, end_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_episodes_owner "
        "ON memory_episodes(owner_bot_id, persona_id, user_id, group_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_episodes_dedupe "
        "ON memory_episodes(owner_bot_id, user_id, scope, session_id, evidence_hash)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS episode_memory_links (
            episode_id TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (episode_id, memory_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_episode_memory_links_memory "
        "ON episode_memory_links(memory_id, episode_id)"
    )


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _pack_vec_f32(vector: Sequence[float] | None) -> tuple[bytes | None, int]:
    if not vector:
        return None, 0
    vals = [float(x) for x in vector]
    norm = math.sqrt(sum(v * v for v in vals))
    if norm > 1e-12:
        vals = [v / norm for v in vals]
    return struct.pack(f"<{len(vals)}f", *vals), len(vals)


def _unpack_vec_f32(blob: bytes | None, dim: int) -> list[float]:
    if not blob or dim <= 0 or len(blob) != dim * 4:
        return []
    return list(struct.unpack(f"<{dim}f", blob))


def compute_episode_evidence_hash(memory_ids: Sequence[str], title: str, summary: str) -> str:
    raw = "|".join(sorted(str(m) for m in memory_ids)) + "||" + clean_text(title, 120) + "||" + clean_text(summary, 400)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _row_to_episode(row: Any) -> EpisodeRecord:
    mids = json_loads(row["memory_ids_json"], []) if row["memory_ids_json"] else []
    if not isinstance(mids, list):
        mids = []
    meta = json_loads(row["metadata"], {}) if row["metadata"] else {}
    if not isinstance(meta, dict):
        meta = {}
    return EpisodeRecord(
        id=clean_text(row["id"], 120),
        title=clean_text(row["title"], 160),
        summary=clean_text(row["summary"], 1200),
        scope=clean_text(row["scope"], 32),
        session_id=clean_text(row["session_id"], 200),
        platform=clean_text(row["platform"], 40),
        owner_bot_id=clean_text(row["owner_bot_id"], 120),
        persona_id=clean_text(row["persona_id"], 120),
        group_id=clean_text(row["group_id"], 120),
        user_id=clean_text(row["user_id"], 120),
        start_at=clean_text(row["start_at"], 80),
        end_at=clean_text(row["end_at"], 80),
        memory_ids=[clean_text(x, 120) for x in mids if clean_text(x, 120)],
        evidence_hash=clean_text(row["evidence_hash"], 64),
        metadata=meta,
        created_at=clean_text(row["created_at"], 80),
        updated_at=clean_text(row["updated_at"], 80),
    )


def upsert_episode_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    *,
    title: str,
    summary: str,
    scope: str = "private",
    session_id: str = "",
    platform: str = "",
    owner_bot_id: str = "",
    persona_id: str = "",
    group_id: str = "",
    user_id: str = "",
    start_at: str = "",
    end_at: str = "",
    memory_ids: Sequence[str] = (),
    vector: Sequence[float] | None = None,
    metadata: Mapping[str, Any] | None = None,
    episode_id: str = "",
) -> EpisodeRecord:
    """Insert or update a first-class Episode record idempotently with tenant-scoped dedupe."""
    now = utc_now()
    mids = list(dict.fromkeys(clean_text(x, 120) for x in (memory_ids or ()) if clean_text(x, 120)))
    norm_scope = clean_text(scope, 32) or "private"
    norm_session = clean_text(session_id, 200)
    norm_platform = clean_text(platform, 40)
    norm_bot = clean_text(owner_bot_id, 120)
    norm_persona = clean_text(persona_id, 120)
    norm_group = clean_text(group_id, 120)
    norm_user = clean_text(user_id, 120)
    norm_title = clean_text(title, 160)
    norm_summary = clean_text(summary, 1200)
    norm_start = clean_text(start_at, 80)
    norm_end = clean_text(end_at, 80)

    ev_hash = compute_episode_evidence_hash(mids, norm_title, norm_summary)
    explicit_eid = clean_text(episode_id, 120)
    eid = explicit_eid or new_id("ep")
    blob, dim = _pack_vec_f32(vector)
    meta_dict = dict(metadata or {})

    with lock:
        if not _table_exists(conn, "memory_episodes") or not _table_exists(conn, "episode_memory_links"):
            ensure_episodes_schema_sync(conn)
        existing = None
        if explicit_eid:
            id_row = conn.execute(
                "SELECT id, created_at, owner_bot_id, persona_id, user_id, group_id, scope, session_id "
                "FROM memory_episodes WHERE id=? LIMIT 1",
                (explicit_eid,),
            ).fetchone()
            if id_row is not None:
                if (
                    clean_text(id_row["owner_bot_id"], 120) == norm_bot
                    and clean_text(id_row["persona_id"], 120) == norm_persona
                    and clean_text(id_row["user_id"], 120) == norm_user
                    and clean_text(id_row["group_id"], 120) == norm_group
                    and clean_text(id_row["scope"], 32) == norm_scope
                    and clean_text(id_row["session_id"], 200) == norm_session
                ):
                    existing = id_row
                else:
                    # Explicit ID belongs to a different tenant or session; never overwrite foreign row.
                    eid = new_id("ep")
        if existing is None:
            existing = conn.execute(
                """
                SELECT id, created_at FROM memory_episodes
                 WHERE evidence_hash=?
                   AND scope=?
                   AND session_id=?
                   AND owner_bot_id=?
                   AND persona_id=?
                   AND user_id=?
                   AND group_id=?
                 LIMIT 1
                """,
                (ev_hash, norm_scope, norm_session, norm_bot, norm_persona, norm_user, norm_group),
            ).fetchone()
        created = now
        if existing is not None:
            eid = clean_text(existing["id"], 120) or eid
            created = clean_text(existing["created_at"], 80) or now
        conn.execute(
            """
            INSERT OR REPLACE INTO memory_episodes (
                id, scope, session_id, platform, owner_bot_id, persona_id,
                group_id, user_id, title, summary, start_at, end_at,
                memory_ids_json, evidence_hash, vector_blob, vector_dim,
                metadata, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                norm_scope,
                norm_session,
                norm_platform,
                norm_bot,
                norm_persona,
                norm_group,
                norm_user,
                norm_title,
                norm_summary,
                norm_start,
                norm_end,
                json_dumps(mids),
                ev_hash,
                blob,
                dim,
                json_dumps(meta_dict),
                created,
                now,
            ),
        )
        conn.execute("DELETE FROM episode_memory_links WHERE episode_id=?", (eid,))
        if mids:
            conn.executemany(
                "INSERT OR REPLACE INTO episode_memory_links(episode_id, memory_id, position) VALUES (?, ?, ?)",
                [(eid, mid, idx) for idx, mid in enumerate(mids)],
            )
        conn.commit()
    return EpisodeRecord(
        id=eid,
        title=norm_title,
        summary=norm_summary,
        scope=norm_scope,
        session_id=norm_session,
        platform=norm_platform,
        owner_bot_id=norm_bot,
        persona_id=norm_persona,
        group_id=norm_group,
        user_id=norm_user,
        start_at=norm_start,
        end_at=norm_end,
        memory_ids=mids,
        evidence_hash=ev_hash,
        metadata=meta_dict,
        created_at=created,
        updated_at=now,
    )


def _lexical_overlap_score(query: str, text: str) -> float:
    q = clean_text(query, 200).lower()
    t = clean_text(text, 1200).lower()
    if not q or not t:
        return 0.0
    if q in t:
        return 1.0
    # Character bigram + whitespace token overlap (zero language wordlists).
    q_tokens = {w for w in q.split() if len(w) >= 2}
    q_bigrams = {q[i : i + 2] for i in range(max(0, len(q) - 1)) if q[i : i + 2].strip()}
    q_set = q_tokens | q_bigrams
    if not q_set:
        return 0.0
    hits = sum(1 for tok in q_set if tok in t)
    return hits / len(q_set)


def search_episodes_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    *,
    query: str = "",
    query_vector: Sequence[float] | None = None,
    scope: str = "",
    session_id: str = "",
    owner_bot_id: str = "",
    persona_id: str = "",
    group_id: str = "",
    user_id: str = "",
    start_after: str = "",
    end_before: str = "",
    top_k: int = 8,
) -> list[tuple[EpisodeRecord, float]]:
    """Scope-enforced Episode search combining vector cosine (when present) + lexical overlap."""
    norm_scope = clean_text(scope, 32)
    norm_session = clean_text(session_id, 200)
    norm_bot = clean_text(owner_bot_id, 120)
    norm_persona = clean_text(persona_id, 120)
    norm_group = clean_text(group_id, 120)
    norm_user = clean_text(user_id, 120)

    where_parts: list[str] = ["1=1"]
    params: list[Any] = []
    if norm_scope:
        where_parts.append("scope = ?")
        params.append(norm_scope)
    if norm_session:
        where_parts.append("session_id = ?")
        params.append(norm_session)
    if norm_bot:
        where_parts.append("(owner_bot_id = '' OR owner_bot_id = ?)")
        params.append(norm_bot)
    if norm_persona:
        where_parts.append("(persona_id = '' OR persona_id = ?)")
        params.append(norm_persona)
    if norm_group:
        where_parts.append("group_id = ?")
        params.append(norm_group)
    if norm_user:
        # On private lookups without an explicit session_id, enforce exact user_id isolation
        # so untagged or other users' private episodes can never leak across sessions.
        if norm_scope == "private" and not norm_session:
            where_parts.append("user_id = ?")
        else:
            where_parts.append("(user_id = '' OR user_id = ?)")
        params.append(norm_user)
    elif norm_scope == "private" and not norm_session:
        # Fail-closed: never scan all private episodes with neither session_id nor user_id.
        return []
    if start_after:
        where_parts.append("(end_at = '' OR end_at >= ?)")
        params.append(clean_text(start_after, 80))
    if end_before:
        where_parts.append("(start_at = '' OR start_at <= ?)")
        params.append(clean_text(end_before, 80))

    with lock:
        if not _table_exists(conn, "memory_episodes"):
            return []
        rows = conn.execute(
            f"SELECT * FROM memory_episodes WHERE {' AND '.join(where_parts)} ORDER BY updated_at DESC LIMIT 200",
            params,
        ).fetchall()

    q_vec_norm: list[float] = []
    if query_vector:
        vals = [float(x) for x in query_vector]
        n = math.sqrt(sum(v * v for v in vals))
        if n > 1e-12:
            q_vec_norm = [v / n for v in vals]

    scored: list[tuple[EpisodeRecord, float]] = []
    for row in rows:
        ep = _row_to_episode(row)
        vec_score = 0.0
        if q_vec_norm and row["vector_blob"] and int(row["vector_dim"] or 0) == len(q_vec_norm):
            evec = _unpack_vec_f32(row["vector_blob"], int(row["vector_dim"]))
            if len(evec) == len(q_vec_norm):
                vec_score = max(0.0, sum(a * b for a, b in zip(q_vec_norm, evec)))
        lex_score = _lexical_overlap_score(query, f"{ep.title} {ep.summary}") if query else 0.0
        if q_vec_norm and query:
            combined = 0.65 * vec_score + 0.35 * lex_score
        elif q_vec_norm:
            combined = vec_score
        elif query:
            combined = lex_score
        else:
            combined = 0.5
        if combined > 0.0:
            scored.append((ep, round(float(combined), 6)))

    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[: max(1, int(top_k or 8))]


def get_episodes_for_memory_sync(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    lock: threading.RLock | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return compact Episode dicts referencing ``memory_id`` for ``/memory/lineage``."""
    mid = clean_text(memory_id, 120)
    if not mid:
        return []
    cap = max(1, min(32, int(limit or 8)))

    def _query() -> list[dict[str, Any]]:
        if not _table_exists(conn, "memory_episodes"):
            return []
        rows: list[Any] = []
        seen_ids: set[str] = set()
        if _table_exists(conn, "episode_memory_links"):
            link_rows = conn.execute(
                """
                SELECT e.id, e.title, e.summary, e.start_at, e.end_at, e.memory_ids_json
                  FROM episode_memory_links l
                  JOIN memory_episodes e ON e.id = l.episode_id
                 WHERE l.memory_id = ?
                 ORDER BY e.start_at DESC, e.updated_at DESC
                 LIMIT ?
                """,
                (mid, cap),
            ).fetchall()
            for r in link_rows:
                eid = clean_text(r["id"], 120)
                if eid and eid not in seen_ids:
                    seen_ids.add(eid)
                    rows.append(r)

        if len(rows) < cap:
            escaped_mid = _escape_like_literal(mid)
            # Over-fetch moderately before exact JSON membership check to prevent LIMIT starvation.
            legacy_rows = conn.execute(
                "SELECT id, title, summary, start_at, end_at, memory_ids_json "
                "FROM memory_episodes WHERE memory_ids_json LIKE ? ESCAPE '\\' "
                "ORDER BY start_at DESC, updated_at DESC LIMIT ?",
                (f'%"{escaped_mid}"%', min(128, cap * 4)),
            ).fetchall()
            for r in legacy_rows:
                eid = clean_text(r["id"], 120)
                if not eid or eid in seen_ids:
                    continue
                mids = json_loads(r["memory_ids_json"], []) if r["memory_ids_json"] else []
                if isinstance(mids, list) and mid in mids:
                    seen_ids.add(eid)
                    rows.append(r)
                    if len(rows) >= cap:
                        break

        out: list[dict[str, Any]] = []
        for r in rows[:cap]:
            mids = json_loads(r["memory_ids_json"], []) if r["memory_ids_json"] else []
            if not isinstance(mids, list):
                mids = []
            out.append(
                {
                    "id": clean_text(r["id"], 120),
                    "title": clean_text(r["title"], 160),
                    "summary": clean_text(r["summary"], 300),
                    "start_at": clean_text(r["start_at"], 80),
                    "end_at": clean_text(r["end_at"], 80),
                    "memory_count": len(mids),
                }
            )
        return out

    if lock is not None:
        with lock:
            return _query()
    return _query()
