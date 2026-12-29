"""Retrieval tokenization, FTS5 matching, SQL escaping, and candidate query builders.

Low-dependency, stateless helpers extracted from ``core/store.py`` so lexical
indexing, query construction, keyset pagination, and bot-scope filtering can be
tested and reused without importing ``MemoryStore``.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Any, Callable, Sequence

from ..models import (
    MemoryRecord,
    clean_text,
    is_memory_placeholder,
    json_dumps,
    json_loads,
)

SQLITE_IN_CHUNK_SIZE = 450
MEMORY_FTS_SCHEMA_VERSION = "contentless-rowid-v3-cjk-dual"
FTS_MATCH_MAX_CLAUSES = 24
FTS_MATCH_MAX_TOKENS = 48
FTS_TERM_MAX_VARIANTS = 16
KEYWORD_CANDIDATE_MAX_TERMS = 12

_CJK_ASCII_SEGMENT_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+")
_SQL_COLUMN_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")

_FTS_METADATA_SCALAR_KEYS = (
    "canonical_summary",
    "persona_summary",
    "memory_reason",
    "title",
    "topic",
    "fact_key",
)
_FTS_METADATA_LIST_KEYS = (
    "key_facts",
    "routine_check_notes",
    "topics",
    "participants",
    "aliases",
    "query_anchors",
)
_KEYWORD_CANDIDATE_COLUMNS = (
    "content",
    "subject_name",
    "object_name",
    "tags",
    "evidence",
    "subject_id",
    "object_id",
    "session_id",
    "group_id",
)


@dataclass(frozen=True)
class _FtsRebuildSpec:
    """Declarative registry entry for an implicit-rowid-bound FTS5 table."""

    fts_table: str
    source_table: str
    enabled_attr: str
    rebuild_method: str
    requires_rowid_flag: str = ""
    misalignment_method: str = ""


_FTS_REBUILD_REGISTRY: tuple[_FtsRebuildSpec, ...] = (
    _FtsRebuildSpec(
        fts_table="memory_fts",
        source_table="memories",
        enabled_attr="_fts_enabled",
        rebuild_method="_rebuild_memory_fts_sync",
        requires_rowid_flag="_fts_uses_rowid",
    ),
    _FtsRebuildSpec(
        fts_table="timeline_source_fts",
        source_table="timeline",
        enabled_attr="_source_fts_enabled",
        rebuild_method="_rebuild_timeline_source_fts_sync",
    ),
    _FtsRebuildSpec(
        fts_table="knowledge_label_trgm",
        source_table="knowledge_nodes",
        enabled_attr="_knowledge_trgm_enabled",
        rebuild_method="_rebuild_knowledge_label_trgm_sync",
        misalignment_method="_knowledge_trgm_is_misaligned_sync",
    ),
    _FtsRebuildSpec(
        fts_table="knowledge_label_cjk_fts",
        source_table="knowledge_nodes",
        enabled_attr="_knowledge_cjk_fts_enabled",
        rebuild_method="_rebuild_knowledge_cjk_fts_sync",
        misalignment_method="_knowledge_cjk_fts_is_misaligned_sync",
    ),
)


def _chunk_sequence(
    items: list[Any] | tuple[Any, ...],
    chunk_size: int = SQLITE_IN_CHUNK_SIZE,
) -> list[list[Any]]:
    """Split a sequence into bounded chunks so SQLite IN (...) stays safely below parameter limits."""
    size = max(1, min(500, int(chunk_size)))
    seq = list(items)
    return [seq[idx:idx + size] for idx in range(0, len(seq), size)]


def _quote_sqlite_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _escape_like_suffix(value: str) -> str:
    return clean_text(value, 120).lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_pattern(term: str) -> str:
    escaped = clean_text(term, 120).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _like_id(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}"


def _timeline_time_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"COALESCE(julianday(NULLIF({prefix}occurred_at, '')), "
        f"julianday(NULLIF({prefix}created_at, '')), 0)"
    )


def _memory_time_sql(
    alias: str = "",
    *,
    include_updated: bool = False,
    include_valid_from: bool = False,
) -> str:
    prefix = f"{alias}." if alias else ""
    columns = (["valid_from"] if include_valid_from else []) + ["occurred_at"]
    if include_updated:
        columns.append("updated_at")
    columns.append("created_at")
    values = [f"julianday(NULLIF({prefix}{column}, ''))" for column in columns]
    return f"COALESCE({', '.join(values)}, 0)"


def _timeline_order_key(row: dict[str, Any]) -> tuple[float, str, str]:
    for value in (row.get("occurred_at"), row.get("created_at")):
        text = clean_text(value, 80)
        if not text:
            continue
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            timestamp = moment.astimezone(timezone.utc).timestamp()
            return timestamp, clean_text(row.get("created_at"), 80), clean_text(row.get("id"), 160)
        except (TypeError, ValueError, OverflowError):
            continue
    return float("-inf"), clean_text(row.get("created_at"), 80), clean_text(row.get("id"), 160)


def encode_time_keyset_cursor(
    *, occurred_at: str = "", created_at: str = "", row_id: str = ""
) -> str:
    """Encode a stable Keyset pagination cursor for (event_time DESC, created_at DESC, id DESC)."""
    payload = json.dumps(
        {
            "v": 1,
            "o": clean_text(occurred_at, 80),
            "c": clean_text(created_at, 80),
            "i": clean_text(row_id, 160),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_time_keyset_cursor(token: Any) -> tuple[str, str, str] | None:
    """Decode a Keyset cursor token (or 3-tuple) into (occurred_at, created_at, id)."""
    if isinstance(token, tuple) and len(token) == 3:
        row_id = clean_text(token[2], 160)
        if not row_id:
            return None
        return (clean_text(token[0], 80), clean_text(token[1], 80), row_id)
    raw = clean_text(token, 512)
    if not raw:
        return None
    pad = "=" * ((4 - len(raw) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode((raw + pad).encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    row_id = clean_text(data.get("i"), 160)
    if not row_id:
        return None
    return (clean_text(data.get("o"), 80), clean_text(data.get("c"), 80), row_id)


def _keyset_seek_predicate(
    conn: sqlite3.Connection,
    time_sql: str,
    cursor: tuple[str, str, str] | str | None,
) -> tuple[str, list[Any]]:
    """Build an expression-index-friendly Keyset seek predicate for SQLite.

    SQLite does not match row-value comparisons ``(expr, created_at, id) < (?, ?, ?)``
    against expression indexes, so we emit an explicit scalar upper bound ``expr <= ?``
    (which triggers an O(log N) B-Tree seek on ``idx_memories_list_order`` /
    ``idx_timeline_*``) combined with the strict tuple tie-breaker.
    """
    parsed = decode_time_keyset_cursor(cursor) if cursor is not None else None
    if parsed is None:
        return "", []
    cur_occurred, cur_created, cur_id = parsed
    row = conn.execute(
        "SELECT COALESCE(julianday(NULLIF(?, '')), julianday(NULLIF(?, '')), 0)",
        (cur_occurred, cur_created),
    ).fetchone()
    cursor_jd = float(row[0]) if row and row[0] is not None else 0.0
    clause = (
        f" AND {time_sql} <= ?"
        f" AND ({time_sql} < ? OR created_at < ? OR (created_at = ? AND id < ?))"
    )
    return clause, [cursor_jd, cursor_jd, cur_created, cur_created, cur_id]


def _dual_track_cjk_tokens(
    text: str,
    *,
    max_bigrams: int = 2048,
    max_unigrams: int = 1024,
    max_ascii: int = 1024,
) -> tuple[list[str], list[str], list[str]]:
    """Segment mixed CJK+ASCII text into isolated ASCII tokens, deduplicated CJK bigrams, and CJK unigrams."""
    lowered = clean_text(text, 24000).lower()
    if not lowered:
        return [], [], []
    segments = _CJK_ASCII_SEGMENT_RE.findall(lowered)
    ascii_tokens: list[str] = []
    ascii_seen: set[str] = set()
    bigrams: list[str] = []
    bigram_seen: set[str] = set()
    unigrams: list[str] = []
    unigram_seen: set[str] = set()
    for seg in segments:
        first_ord = ord(seg[0])
        if 0x4E00 <= first_ord <= 0x9FFF:
            if len(bigrams) < max_bigrams and len(seg) >= 2:
                for index in range(0, len(seg) - 1):
                    gram = seg[index : index + 2]
                    if gram not in bigram_seen:
                        bigram_seen.add(gram)
                        bigrams.append(gram)
                        if len(bigrams) >= max_bigrams:
                            break
            if len(unigrams) < max_unigrams:
                for ch in seg:
                    if ch not in unigram_seen:
                        unigram_seen.add(ch)
                        unigrams.append(ch)
                        if len(unigrams) >= max_unigrams:
                            break
        else:
            if len(ascii_tokens) < max_ascii and seg not in ascii_seen:
                ascii_seen.add(seg)
                ascii_tokens.append(seg)
    return ascii_tokens, bigrams, unigrams


def _cjk_bigrams(text: str, *, max_bigrams: int = 2048) -> list[str]:
    _ascii, bigrams, _unigrams = _dual_track_cjk_tokens(
        text, max_bigrams=max_bigrams
    )
    return bigrams


def _memory_fts_text(
    row: sqlite3.Row,
    *,
    tokenizer: Callable[[str], tuple[list[str], list[str], list[str]]] | None = None,
) -> str:
    """Build FTS5 search text from a memory row, returning empty string for placeholders."""
    from ..topic_segmentation import extract_association_search_parts

    if is_memory_placeholder(MemoryRecord.from_row_light(row)):
        return ""
    metadata = json_loads(row["metadata"], {})
    if not isinstance(metadata, dict):
        metadata = {}
    tags = json_loads(row["tags"], [])
    if not isinstance(tags, list):
        tags = []
    row_content = clean_text(row["content"], 800)
    metadata_parts: list[str] = []
    for key in _FTS_METADATA_SCALAR_KEYS:
        value = metadata.get(key)
        if isinstance(value, dict):
            value = json_dumps(value)
        cleaned_val = clean_text(value, 800) if value else ""
        if not cleaned_val:
            continue
        if key == "persona_summary" and cleaned_val == row_content:
            continue
        metadata_parts.append(cleaned_val)
    for key in _FTS_METADATA_LIST_KEYS:
        value = metadata.get(key)
        if isinstance(value, list):
            metadata_parts.extend(clean_text(item, 160) for item in value if clean_text(item, 160))
    assoc_parts = extract_association_search_parts(metadata.get("associations"), max_items=8)
    if assoc_parts:
        metadata_parts.extend(assoc_parts)
    parts = [
        row["memory_type"],
        row["subject_id"],
        row["subject_name"],
        row["object_id"],
        row["object_name"],
        row["session_id"],
        row["group_id"],
        row["content"],
        row["evidence"],
        " ".join(clean_text(tag, 80) for tag in tags if clean_text(tag, 80)),
        " ".join(metadata_parts),
    ]
    text = clean_text(" ".join(part for part in parts if part), 12000)
    tokenize_fn = tokenizer or _dual_track_cjk_tokens
    ascii_tokens, bigrams, unigrams = tokenize_fn(text)
    index_parts: list[str] = []
    if ascii_tokens:
        index_parts.append(" ".join(ascii_tokens))
    if bigrams:
        index_parts.append(" ".join(bigrams))
    if unigrams:
        index_parts.append(" ".join(unigrams))
    if text:
        index_parts.append(text)
    return clean_text(" ".join(index_parts), 24000)


def _quote_fts_term(term: str) -> str:
    return '"' + clean_text(term, 80).replace('"', '""') + '"'


def _fts_term_variants(term: str) -> list[str]:
    """Segment mixed CJK+ASCII query terms into conjunctive FTS5 index tokens."""
    lowered = clean_text(term, 80).lower()
    if not lowered:
        return []
    segments = _CJK_ASCII_SEGMENT_RE.findall(lowered)
    if not segments:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for seg in segments:
        first_ord = ord(seg[0])
        if 0x4E00 <= first_ord <= 0x9FFF:
            if len(seg) <= 2:
                if seg not in seen:
                    seen.add(seg)
                    tokens.append(seg)
            else:
                for index in range(0, len(seg) - 1):
                    gram = seg[index : index + 2]
                    if gram not in seen:
                        seen.add(gram)
                        tokens.append(gram)
                        if len(tokens) >= FTS_TERM_MAX_VARIANTS:
                            return tokens
        else:
            if seg not in seen:
                seen.add(seg)
                tokens.append(seg)
        if len(tokens) >= FTS_TERM_MAX_VARIANTS:
            return tokens
    return tokens


def _fts_clause_from_tokens(
    tokens: Sequence[str],
    *,
    quoter: Callable[[str], str] | None = None,
) -> str:
    if not tokens:
        return ""
    quote_fn = quoter or _quote_fts_term
    quoted = [quote_fn(tok) for tok in tokens if tok]
    if not quoted:
        return ""
    if len(quoted) == 1:
        return quoted[0]
    return "(" + " AND ".join(quoted) + ")"


def _fts_term_clause(
    term: str,
    *,
    variants_fn: Callable[[str], list[str]] | None = None,
    clause_fn: Callable[[Sequence[str]], str] | None = None,
) -> str:
    get_variants = variants_fn or _fts_term_variants
    build_clause = clause_fn or _fts_clause_from_tokens
    tokens = get_variants(clean_text(term, 80).lower())
    return build_clause(tokens)


def _fts_match_query(
    terms: Sequence[str] | None,
    *,
    variants_fn: Callable[[str], list[str]] | None = None,
    clause_fn: Callable[[Sequence[str]], str] | None = None,
) -> str:
    get_variants = variants_fn or _fts_term_variants
    build_clause = clause_fn or _fts_clause_from_tokens
    multi_items: list[tuple[str, list[str]]] = []
    single_han_tokens: list[str] = []
    for term in terms or []:
        text = clean_text(term, 80).lower()
        if not text:
            continue
        tokens = get_variants(text)
        if not tokens:
            continue
        if len(tokens) == 1 and len(tokens[0]) == 1 and 0x4E00 <= ord(tokens[0][0]) <= 0x9FFF:
            if tokens[0] not in single_han_tokens and len(single_han_tokens) < 4:
                single_han_tokens.append(tokens[0])
            continue
        multi_items.append((text, tokens))

    reserved_single = len(single_han_tokens)
    max_multi_clauses = max(1, FTS_MATCH_MAX_CLAUSES - reserved_single)
    max_multi_tokens = max(1, FTS_MATCH_MAX_TOKENS - reserved_single * 2)
    multi_clauses: list[str] = []
    seen_clauses: set[str] = set()
    total_tokens = 0
    first_cjk_anchor = ""
    first_any_anchor = ""
    for text, tokens in multi_items:
        if total_tokens + len(tokens) > max_multi_tokens:
            remaining = max_multi_tokens - total_tokens
            if remaining <= 0:
                break
            tokens = tokens[:remaining]
        clause = build_clause(tokens)
        if clause and clause not in seen_clauses:
            seen_clauses.add(clause)
            multi_clauses.append(clause)
            total_tokens += len(tokens)
            if not first_any_anchor:
                first_any_anchor = clause
            if not first_cjk_anchor and any(0x4E00 <= ord(ch) <= 0x9FFF for ch in text):
                first_cjk_anchor = clause
        if len(multi_clauses) >= max_multi_clauses or total_tokens >= max_multi_tokens:
            break
    clauses = list(multi_clauses)
    if single_han_tokens:
        anchor = first_cjk_anchor or first_any_anchor
        for tok in single_han_tokens:
            tok_clause = build_clause([tok])
            if not tok_clause:
                continue
            # When multi-char terms are present, pair single-Han tokens with
            # the primary anchor clause so they boost corroborating rows in
            # FTS5 BM25 without flooding top-K with unrelated single-char hits.
            combined = f"({anchor} AND {tok_clause})" if anchor else tok_clause
            if combined not in seen_clauses and len(clauses) < FTS_MATCH_MAX_CLAUSES:
                seen_clauses.add(combined)
                clauses.append(combined)
    return " OR ".join(clauses)


def _bot_scope_clause(
    column: str,
    value: str,
    *,
    allow_all_when_empty: bool = False,
) -> tuple[str, list[Any]]:
    """S13 / P0-8：bot 归属的统一口径 —— 有 bot_id 的行只归该 bot，'' 是旧数据。

    默认 fail-closed：当 ``value`` 为空且未显式声明 ``allow_all_when_empty=True``
    时，强制返回 ``AND COALESCE(<column>, '')=''``，绝不放通其他 Bot 的行。
    """
    column_name = clean_text(column, 40)
    bot = clean_text(value, 120)
    if not column_name or not _SQL_COLUMN_IDENT_RE.fullmatch(column_name):
        return "", []
    if not bot:
        if allow_all_when_empty:
            return "", []
        return f" AND COALESCE({column_name}, '')=''", []
    return f" AND ({column_name}=? OR {column_name}='')", [bot]


def build_fts_candidate_query(
    fts_query: str,
    recallable_sql: str,
    *,
    limit: int,
    include_pending: bool,
    owner_bot_id: str = "",
    scope: str = "",
    group_id: str = "",
    session_id: str = "",
    user_id: str = "",
    subject_person_id: str = "",
    strict_session_only: bool = False,
    allow_cross_window: bool = False,
    fts_uses_rowid: bool = True,
    light_projection: bool = False,
) -> tuple[str, list[Any]]:
    """Build the BM25-ranked FTS5 candidate retrieval SQL query and bound parameters."""
    if not fts_query:
        return "", []
    where = f"m.lifecycle != 'archived' AND {recallable_sql}"
    params: list[Any] = [fts_query]
    if not include_pending:
        where += " AND m.review_status != 'pending'"
    norm_bot = clean_text(owner_bot_id, 120)
    if norm_bot and norm_bot.casefold() not in {"self", "bot", "bot_self"}:
        where += " AND COALESCE(m.owner_bot_id, '') IN ('', 'self', ?)"
        params.append(norm_bot)
    norm_session = clean_text(session_id, 200)
    norm_scope = clean_text(scope, 40).lower()
    norm_group = clean_text(group_id, 120)
    norm_user = clean_text(user_id, 120)
    norm_person = clean_text(subject_person_id, 80)
    if strict_session_only and norm_session:
        where += " AND m.session_id = ?"
        params.append(norm_session)
    elif not allow_cross_window and norm_scope:
        if norm_scope == "group" and norm_group:
            group_parts = [
                "m.group_id = ?",
                "COALESCE(m.visibility, '') IN ('shareable', 'bot_self', '')",
                "COALESCE(m.scope, '') = ''",
            ]
            params.append(norm_group)
            if norm_user:
                group_parts.append("m.subject_id = ?")
                group_parts.append("m.object_id = ?")
                params.extend([norm_user, norm_user])
            if norm_person:
                group_parts.append("m.subject_person_id = ?")
                params.append(norm_person)
            where += f" AND ({' OR '.join(group_parts)})"
        elif norm_scope == "private" and (norm_session or norm_user or norm_person):
            priv_parts = [
                "COALESCE(m.visibility, '') IN ('shareable', 'bot_self', '')",
                "COALESCE(m.scope, '') = ''",
            ]
            if norm_session:
                priv_parts.append("m.session_id = ?")
                params.append(norm_session)
            if norm_user:
                priv_parts.append("m.subject_id = ?")
                priv_parts.append("m.object_id = ?")
                params.extend([norm_user, norm_user])
            if norm_person:
                priv_parts.append("m.subject_person_id = ?")
                params.append(norm_person)
            where += f" AND ({' OR '.join(priv_parts)})"
    join_clause = (
        "JOIN memories m ON m.rowid = memory_fts.rowid"
        if fts_uses_rowid
        else "JOIN memories m ON m.id = memory_fts.memory_id"
    )
    select_cols = (
        "m.id, m.updated_at, m.reinforcement_score, m.injection_count, "
        "m.last_injected_at, m.last_accessed_at, m.access_count"
        if light_projection
        else "m.*"
    )
    sql = f"""
        WITH matched AS (
            SELECT m.rowid AS _rid,
                   bm25(memory_fts) AS _rank,
                   m.importance AS _imp,
                   {_memory_time_sql('m')} AS _ts
            FROM memory_fts
            {join_clause}
            WHERE memory_fts MATCH ?
              AND {where}
            ORDER BY _rank, _imp DESC, _ts DESC
            LIMIT ?
        )
        SELECT {select_cols}
        FROM matched
        JOIN memories m ON m.rowid = matched._rid
        ORDER BY matched._rank, matched._imp DESC, matched._ts DESC
    """
    return sql, params + [max(1, int(limit or 1))]


def build_keyword_candidate_query(
    terms: Sequence[str] | None,
    recallable_sql: str,
    *,
    limit: int,
    include_pending: bool,
    like_pattern_fn: Callable[[str], str] | None = None,
) -> tuple[str, list[Any]]:
    """Build the LIKE fallback candidate retrieval SQL query (excluding metadata JSON)."""
    cleaned_terms: list[str] = []
    for term in terms or []:
        text = clean_text(term, 80).lower()
        if text and text not in cleaned_terms:
            cleaned_terms.append(text)
        if len(cleaned_terms) >= KEYWORD_CANDIDATE_MAX_TERMS:
            break
    if not cleaned_terms:
        return "", []

    where = f"lifecycle != 'archived' AND {recallable_sql}"
    params: list[Any] = []
    if not include_pending:
        where += " AND review_status != 'pending'"

    like_builder = like_pattern_fn or _like_pattern
    likes = [like_builder(term) for term in cleaned_terms]
    col_clauses: list[str] = []
    for column in _KEYWORD_CANDIDATE_COLUMNS:
        col_clauses.append(
            "(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for _ in likes) + ")"
        )
        params.extend(likes)
    where += " AND (" + " OR ".join(col_clauses) + ")"

    sql = f"""
        WITH matched AS (
            SELECT rowid AS _rid,
                   CASE WHEN session_id != '' THEN 0 ELSE 1 END AS _s,
                   importance AS _imp,
                   occurred_at AS _occ,
                   created_at AS _cre
            FROM memories
            WHERE {where}
            ORDER BY _s, _imp DESC, _occ DESC, _cre DESC
            LIMIT ?
        )
        SELECT m.*
        FROM matched
        JOIN memories m ON m.rowid = matched._rid
        ORDER BY matched._s, matched._imp DESC, matched._occ DESC, matched._cre DESC
    """
    return sql, params + [max(1, int(limit or 1))]


__all__ = [
    "SQLITE_IN_CHUNK_SIZE",
    "MEMORY_FTS_SCHEMA_VERSION",
    "FTS_MATCH_MAX_CLAUSES",
    "FTS_MATCH_MAX_TOKENS",
    "FTS_TERM_MAX_VARIANTS",
    "KEYWORD_CANDIDATE_MAX_TERMS",
    "_CJK_ASCII_SEGMENT_RE",
    "_SQL_COLUMN_IDENT_RE",
    "_FTS_METADATA_SCALAR_KEYS",
    "_FTS_METADATA_LIST_KEYS",
    "_KEYWORD_CANDIDATE_COLUMNS",
    "_FtsRebuildSpec",
    "_FTS_REBUILD_REGISTRY",
    "_chunk_sequence",
    "_quote_sqlite_ident",
    "_escape_like_suffix",
    "_like_pattern",
    "_like_id",
    "_timeline_time_sql",
    "_memory_time_sql",
    "_timeline_order_key",
    "encode_time_keyset_cursor",
    "decode_time_keyset_cursor",
    "_keyset_seek_predicate",
    "_dual_track_cjk_tokens",
    "_cjk_bigrams",
    "_memory_fts_text",
    "_quote_fts_term",
    "_fts_term_variants",
    "_fts_clause_from_tokens",
    "_fts_term_clause",
    "_fts_match_query",
    "_bot_scope_clause",
    "build_fts_candidate_query",
    "build_keyword_candidate_query",
]
