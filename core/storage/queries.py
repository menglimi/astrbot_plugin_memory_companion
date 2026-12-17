"""Memory listing, unified search, validity queries, authorized linked memory reads, buckets, and window display classification."""
from __future__ import annotations
import re
import sqlite3
import time
from typing import Any, Callable
from ..identity import clean_group_display_name, parse_scope_from_session
from ..memory_atom import VALIDITY_STATUSES, validity_where_clause
from ..models import MemoryRecord, clean_text, json_loads, utc_now
from ..person_weight import BAND_LABELS, band_of, clamp_weight
from ..sensitive_data import redact_sensitive_text
from .common import _keyset_seek_predicate, _memory_time_sql, decode_time_keyset_cursor


class StoreQueriesMixin:
    """Memory listing, unified search, validity queries, authorized linked memory reads, buckets, and window display classification."""

    async def recent_memories(self, limit: int = 10, include_pending: bool = True) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(self._recent_memories_sync, limit, include_pending)

    def _recent_memories_sync(self, limit: int, include_pending: bool) -> list[MemoryRecord]:
        where = self._recallable_memory_sql()
        if not include_pending:
            where += " AND review_status != 'pending'"
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {where} ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def list_memories(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        include_pending: bool = True,
        query: str = "",
        memory_type: str = "",
        scope: str = "",
        visibility: str = "",
        review_status: str = "",
        lifecycle: str = "",
        session_id: str = "",
        group_id: str = "",
        entity_id: str = "",
        memory_types: list[str] | tuple[str, ...] | None = None,
        lifecycle_values: list[str] | tuple[str, ...] | None = None,
        visibility_values: list[str] | tuple[str, ...] | None = None,
        source_plugin_exclude: str = "",
        source_plugin_excludes: list[str] | tuple[str, ...] | None = None,
        owner_bot_id: str = "",
        owner_bot_strict: bool = False,
        cursor: tuple[str, str, str] | str | None = None,
        source_plugin: str = "",
    ) -> list[MemoryRecord]:
        return await self._run_recoverable_database_operation(
            self._list_memories_sync,
            limit,
            offset,
            include_pending,
            query,
            memory_type,
            scope,
            visibility,
            review_status,
            lifecycle,
            session_id,
            group_id,
            entity_id,
            memory_types,
            lifecycle_values,
            visibility_values,
            source_plugin_exclude,
            source_plugin_excludes,
            owner_bot_id,
            owner_bot_strict,
            cursor,
            source_plugin,
        )

    def _list_memories_sync(
        self,
        limit: int,
        offset: int,
        include_pending: bool,
        query: str,
        memory_type: str,
        scope: str,
        visibility: str,
        review_status: str,
        lifecycle: str,
        session_id: str,
        group_id: str,
        entity_id: str,
        memory_types: list[str] | tuple[str, ...] | None,
        lifecycle_values: list[str] | tuple[str, ...] | None,
        visibility_values: list[str] | tuple[str, ...] | None,
        source_plugin_exclude: str,
        source_plugin_excludes: list[str] | tuple[str, ...] | None = None,
        owner_bot_id: str = "",
        owner_bot_strict: bool = False,
        cursor: tuple[str, str, str] | str | None = None,
        source_plugin: str = "",
    ) -> list[MemoryRecord]:
        params: list[Any] = []
        where = "1=1"
        owner_bot = clean_text(owner_bot_id, 120)
        if owner_bot_strict:
            # 面板按 Bot 分块查看时要精确匹配：空串代表 2.5.0 之前的旧数据，
            # 不能像召回那样把旧数据混进别的 Bot 的列表里。
            bot_clause, bot_params = " AND owner_bot_id=?", [owner_bot]
        else:
            bot_clause, bot_params = self._bot_scope_clause(
                "owner_bot_id", owner_bot, allow_all_when_empty=True
            )
        if bot_clause:
            # 有 bot_id 的行只归该 bot；'' 是旧数据，继续按公共兜底可读。
            where += bot_clause
            params.extend(bot_params)
        if not include_pending:
            where += " AND review_status != 'pending'"
        if query:
            raw_query = clean_text(query, 200)
            q_tokens = [clean_text(tok, 120) for tok in raw_query.split() if clean_text(tok, 120)][:8]
            if not q_tokens and raw_query:
                q_tokens = [raw_query]
            for tok in q_tokens:
                id_tok = tok.lstrip("#").strip() if tok.startswith("#") else tok
                like_tok = self._like_pattern(tok)
                if id_tok and id_tok != tok:
                    id_like = self._like_pattern(id_tok)
                    where += (
                        " AND (id = ? OR id LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR evidence LIKE ? ESCAPE '\\'"
                        " OR tags LIKE ? ESCAPE '\\' OR subject_id LIKE ? ESCAPE '\\' OR subject_name LIKE ? ESCAPE '\\'"
                        " OR object_id LIKE ? ESCAPE '\\' OR object_name LIKE ? ESCAPE '\\'"
                        " OR session_id LIKE ? ESCAPE '\\' OR group_id LIKE ? ESCAPE '\\')"
                    )
                    params.extend([id_tok, id_like] + [like_tok] * 9)
                else:
                    where += (
                        " AND (id LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR evidence LIKE ? ESCAPE '\\'"
                        " OR tags LIKE ? ESCAPE '\\' OR subject_id LIKE ? ESCAPE '\\' OR subject_name LIKE ? ESCAPE '\\'"
                        " OR object_id LIKE ? ESCAPE '\\' OR object_name LIKE ? ESCAPE '\\'"
                        " OR session_id LIKE ? ESCAPE '\\' OR group_id LIKE ? ESCAPE '\\')"
                    )
                    params.extend([like_tok] * 10)
        requested_types = [clean_text(value, 80) for value in (memory_types or ()) if clean_text(value, 80)]
        if requested_types:
            marks = ",".join("?" for _ in requested_types)
            where += f" AND memory_type IN ({marks})"
            params.extend(requested_types)
        elif memory_type:
            where += " AND memory_type=?"
            params.append(clean_text(memory_type, 80))
        if scope:
            where += " AND scope=?"
            params.append(clean_text(scope, 40))
        requested_visibilities = [clean_text(value, 40) for value in (visibility_values or ()) if clean_text(value, 40)]
        if requested_visibilities:
            marks = ",".join("?" for _ in requested_visibilities)
            where += f" AND visibility IN ({marks})"
            params.extend(requested_visibilities)
        elif visibility:
            where += " AND visibility=?"
            params.append(clean_text(visibility, 40))
        clean_source_plugin = clean_text(source_plugin, 120)
        if clean_source_plugin:
            where += " AND source_plugin = ?"
            params.append(clean_source_plugin)
        excluded_plugins: list[str] = []
        if source_plugin_exclude:
            excluded_plugins.append(clean_text(source_plugin_exclude, 120))
        for item in source_plugin_excludes or ():
            cleaned = clean_text(item, 120)
            if cleaned and cleaned not in excluded_plugins:
                excluded_plugins.append(cleaned)
        if len(excluded_plugins) == 1:
            where += " AND source_plugin != ?"
            params.append(excluded_plugins[0])
        elif len(excluded_plugins) > 1:
            marks = ",".join("?" for _ in excluded_plugins)
            where += f" AND source_plugin NOT IN ({marks})"
            params.extend(excluded_plugins)
        if review_status:
            where += " AND review_status=?"
            params.append(clean_text(review_status, 40))
        requested_lifecycles = [clean_text(value, 40) for value in (lifecycle_values or ()) if clean_text(value, 40)]
        if requested_lifecycles:
            marks = ",".join("?" for _ in requested_lifecycles)
            where += f" AND lifecycle IN ({marks})"
            params.extend(requested_lifecycles)
        elif lifecycle:
            where += " AND lifecycle=?"
            params.append(clean_text(lifecycle, 40))
        if session_id:
            where += " AND session_id=?"
            params.append(clean_text(session_id, 200))
        if group_id:
            where += " AND group_id=?"
            params.append(clean_text(group_id, 120))
        if entity_id:
            entity = clean_text(entity_id, 120)
            where += " AND (subject_id=? OR object_id=? OR group_id=? OR session_id LIKE ? ESCAPE '\\')"
            params.extend([entity, entity, entity, self._like_pattern(entity)])
        # 列表/面板最热的纯读路径：走硬件自适应只读连接池，
        # 既保持单请求复用 _read_conn 热缓存，又支持并发突发多路并行、零写锁阻塞，
        # 同时在主连接存在未提交事务时自动回读主连接保证读己之写。
        memory_time_sql = _memory_time_sql()
        parsed_cursor = decode_time_keyset_cursor(cursor) if cursor is not None else None
        effective_offset = 0 if parsed_cursor is not None else max(0, int(offset))
        with self._read_conn_sync() as conn:
            cursor_clause, cursor_params = _keyset_seek_predicate(conn, memory_time_sql, parsed_cursor)
            rows = conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {where}{cursor_clause}
                ORDER BY {memory_time_sql} DESC, created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params + cursor_params + [max(1, int(limit)), effective_offset],
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def unified_search(
        self,
        *,
        query: str,
        scope: str = "",
        bot_id: str = "",
        types: tuple[str, ...] = ("memory", "person", "node"),
        limit: int = 8,
    ) -> dict[str, Any]:
        """Pure read-only federated search for Ctrl+K dual-modal palette (<35ms, zero write lock)."""
        return await self._run_recoverable_database_operation(
            self._unified_search_sync,
            query,
            scope,
            bot_id,
            types,
            limit,
        )

    def _unified_search_sync(
        self,
        query: str,
        scope: str = "",
        bot_id: str = "",
        types: tuple[str, ...] = ("memory", "person", "node"),
        limit: int = 8,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        raw_q = clean_text(query, 200)
        safe_limit = max(1, min(20, int(limit or 8)))
        clean_scope = clean_text(scope, 40).lower()
        if clean_scope == "all":
            clean_scope = ""
        clean_bot = clean_text(bot_id, 120)
        wanted = {str(t).strip().lower() for t in (types or ("memory", "person", "node")) if str(t).strip()}

        if not raw_q:
            return {
                "query": "",
                "mode": "empty",
                "exact_id_hit": False,
                "memories": [],
                "people": [],
                "people_pinyin_candidates": [],
                "nodes": [],
                "elapsed_ms": 0.0,
            }

        memories_out: list[dict[str, Any]] = []
        people_out: list[dict[str, Any]] = []
        people_pinyin_candidates: list[dict[str, Any]] = []
        nodes_out: list[dict[str, Any]] = []
        exact_id_hit = False
        mem_mode = "none"

        with self._read_conn_sync() as conn:
            # 1) Memories: exact #ID fast-path -> FTS5 BM25 -> multi-term AND LIKE (including tags)
            if "memory" in wanted:
                base_where = [
                    "COALESCE(LOWER(m.review_status), 'auto') != 'pending'",
                    "m.lifecycle != 'archived'",
                    "COALESCE(m.validity_status, 'active') NOT IN ('deleted', 'quarantined', 'archived', 'superseded')",
                    "COALESCE(LOWER(m.sensitivity), 'internal') != 'restricted'",
                    "COALESCE(LOWER(m.visibility), 'public') != 'internal'",
                    self._recallable_memory_sql("m"),
                ]
                base_params: list[Any] = []
                if clean_scope:
                    base_where.append("LOWER(m.scope) = ?")
                    base_params.append(clean_scope)
                if clean_bot:
                    if clean_bot == "__empty__":
                        base_where.append("COALESCE(m.owner_bot_id, '') = ''")
                    elif clean_bot != "__all__":
                        base_where.append("m.owner_bot_id = ?")
                        base_params.append(clean_bot)
                base_sql = " AND ".join(base_where)
                memory_time_sql = _memory_time_sql("m")

                seen_mem_ids: set[str] = set()
                collected_mem_rows: list[tuple[str, Any]] = []

                # 1a) Exact / prefix #ID fast-path
                stripped_id = raw_q.lstrip("#").strip()
                looks_like_id = bool(
                    stripped_id
                    and (
                        raw_q.startswith("#")
                        or re.match(r"^(?:mem_|cap_|core_|rel_|lm_|evt_|m_)[A-Za-z0-9_-]{2,}$", stripped_id, re.I)
                        or (re.match(r"^[0-9a-f_-]{6,}$", stripped_id, re.I) and " " not in stripped_id)
                    )
                )
                if looks_like_id:
                    id_prefix = (
                        clean_text(stripped_id, 120)
                        .replace("\\", "\\\\")
                        .replace("%", "\\%")
                        .replace("_", "\\_")
                        + "%"
                    )
                    try:
                        id_rows = conn.execute(
                            f"""
                            SELECT m.*
                            FROM memories m
                            WHERE (m.id = ? OR m.id LIKE ? ESCAPE '\\')
                              AND {base_sql}
                            ORDER BY CASE WHEN m.id = ? THEN 0 ELSE 1 END, {memory_time_sql} DESC
                            LIMIT ?
                            """,
                            [stripped_id, id_prefix, *base_params, stripped_id, min(5, safe_limit)],
                        ).fetchall()
                    except sqlite3.Error:
                        id_rows = []
                    for r in id_rows:
                        mid = str(r["id"])
                        if mid not in seen_mem_ids:
                            seen_mem_ids.add(mid)
                            is_exact = mid.lower() == stripped_id.lower()
                            if is_exact:
                                exact_id_hit = True
                            collected_mem_rows.append(("exact_id" if is_exact else "id_prefix", r))
                    if collected_mem_rows:
                        mem_mode = "exact_id"

                # 1b) FTS5 BM25 recall (100% injection-safe)
                q_for_text = stripped_id if raw_q.startswith("#") else raw_q
                q_terms = [clean_text(t, 80) for t in q_for_text.split() if clean_text(t, 80)][:8]
                if not q_terms and q_for_text:
                    q_terms = [q_for_text]

                if self._fts_enabled and len(collected_mem_rows) < safe_limit and q_terms:
                    fts_query = self._fts_match_query(q_terms)
                    if fts_query:
                        join_clause = (
                            "JOIN memories m ON m.rowid = memory_fts.rowid"
                            if self._fts_uses_rowid
                            else "JOIN memories m ON m.id = memory_fts.memory_id"
                        )
                        try:
                            fts_rows = conn.execute(
                                f"""
                                WITH matched AS (
                                    SELECT m.rowid AS _rid,
                                           bm25(memory_fts) AS _rank,
                                           m.importance AS _imp,
                                           {memory_time_sql} AS _ts
                                    FROM memory_fts
                                    {join_clause}
                                    WHERE memory_fts MATCH ?
                                      AND {base_sql}
                                    ORDER BY _rank, _imp DESC, _ts DESC
                                    LIMIT ?
                                )
                                SELECT m.*
                                FROM matched
                                JOIN memories m ON m.rowid = matched._rid
                                ORDER BY matched._rank, matched._imp DESC, matched._ts DESC
                                """,
                                [fts_query, *base_params, safe_limit * 2],
                            ).fetchall()
                        except sqlite3.Error:
                            fts_rows = []
                        # For multi-term queries, prefer rows matching ALL terms first
                        if len(q_terms) > 1 and fts_rows:
                            lowered_terms = [t.lower() for t in q_terms]
                            all_match = []
                            partial_match = []
                            for r in fts_rows:
                                geo_hay = ""
                                raw_meta_val = r["metadata"] if "metadata" in r.keys() else ""
                                if raw_meta_val and "geo_" in str(raw_meta_val):
                                    parsed_meta = json_loads(raw_meta_val, {})
                                    if isinstance(parsed_meta, dict):
                                        geo_hay = " ".join(
                                            clean_text(parsed_meta.get(gk), 64)
                                            for gk in ("geo_city", "geo_place_name", "geo_room_name", "geo_place_id")
                                            if parsed_meta.get(gk)
                                        )
                                hay = (
                                    str(r["id"] or "")
                                    + " "
                                    + str(r["content"] or "")
                                    + " "
                                    + str(r["tags"] or "")
                                    + " "
                                    + str(r["subject_name"] or "")
                                    + " "
                                    + str(r["evidence"] or "")
                                    + " "
                                    + geo_hay
                                ).lower()
                                if all(t in hay for t in lowered_terms):
                                    all_match.append(r)
                                else:
                                    partial_match.append(r)
                            fts_rows = all_match + partial_match
                        for r in fts_rows:
                            if len(collected_mem_rows) >= safe_limit:
                                break
                            mid = str(r["id"])
                            if mid not in seen_mem_ids:
                                seen_mem_ids.add(mid)
                                collected_mem_rows.append(("fts", r))
                        if fts_rows and mem_mode == "none":
                            mem_mode = "fts"

                # 1c) Multi-term AND LIKE fallback (including tags column, ESCAPE '\' safe)
                if len(collected_mem_rows) < safe_limit and q_terms:
                    like_clauses = [base_sql]
                    like_params: list[Any] = list(base_params)
                    for tok in q_terms[:6]:
                        pat = self._like_pattern(tok)
                        like_clauses.append(
                            "(m.id LIKE ? ESCAPE '\\' OR m.content LIKE ? ESCAPE '\\' OR m.evidence LIKE ? ESCAPE '\\'"
                            " OR m.tags LIKE ? ESCAPE '\\' OR m.subject_id LIKE ? ESCAPE '\\' OR m.subject_name LIKE ? ESCAPE '\\'"
                            " OR m.object_id LIKE ? ESCAPE '\\' OR m.object_name LIKE ? ESCAPE '\\'"
                            " OR (json_valid(m.metadata) AND ("
                            "CAST(COALESCE(json_extract(m.metadata, '$.geo_city'), '') AS TEXT) LIKE ? ESCAPE '\\'"
                            " OR CAST(COALESCE(json_extract(m.metadata, '$.geo_place_name'), '') AS TEXT) LIKE ? ESCAPE '\\'"
                            " OR CAST(COALESCE(json_extract(m.metadata, '$.geo_room_name'), '') AS TEXT) LIKE ? ESCAPE '\\'"
                            " OR CAST(COALESCE(json_extract(m.metadata, '$.geo_place_id'), '') AS TEXT) LIKE ? ESCAPE '\\')))"
                        )
                        like_params.extend([pat] * 12)
                    if seen_mem_ids:
                        excl_marks = ",".join("?" for _ in seen_mem_ids)
                        like_clauses.append(f"m.id NOT IN ({excl_marks})")
                        like_params.extend(sorted(seen_mem_ids))
                    need = max(1, safe_limit - len(collected_mem_rows))
                    try:
                        like_rows = conn.execute(
                            f"""
                            SELECT m.*
                            FROM memories m
                            WHERE {' AND '.join(like_clauses)}
                            ORDER BY m.importance DESC, {memory_time_sql} DESC, m.id DESC
                            LIMIT ?
                            """,
                            like_params + [need],
                        ).fetchall()
                    except sqlite3.Error:
                        like_rows = []
                    for r in like_rows:
                        mid = str(r["id"])
                        if mid not in seen_mem_ids:
                            seen_mem_ids.add(mid)
                            collected_mem_rows.append(("like", r))
                    if like_rows and mem_mode == "none":
                        mem_mode = "like"

                # Batch-check whether matched memories have vectors in memory_embeddings
                vec_mem_ids: set[str] = set()
                if collected_mem_rows:
                    cand_ids = [str(r["id"]) for _src, r in collected_mem_rows]
                    try:
                        v_marks = ",".join("?" for _ in cand_ids)
                        for vrow in conn.execute(
                            f"SELECT DISTINCT memory_id FROM memory_embeddings WHERE memory_id IN ({v_marks})",
                            cand_ids,
                        ).fetchall():
                            vec_mem_ids.add(str(vrow[0] or ""))
                    except sqlite3.Error:
                        vec_mem_ids = set()

                for src_kind, r in collected_mem_rows[:safe_limit]:
                    mid = str(r["id"])
                    safe_content = redact_sensitive_text(str(r["content"] or ""))
                    raw_tags = json_loads(r["tags"], [])
                    safe_tags = [
                        clean_text(redact_sensitive_text(str(t)), 40)
                        for t in (raw_tags if isinstance(raw_tags, list) else [])
                        if clean_text(str(t), 40)
                    ][:6]
                    memories_out.append(
                        {
                            "id": mid,
                            "snippet": clean_text(safe_content, 160),
                            "scope": clean_text(r["scope"], 40).lower(),
                            "memory_type": clean_text(r["memory_type"], 60),
                            "durability": clean_text(r["durability"], 20) or "normal",
                            "importance": round(float(r["importance"] or 0.5), 3),
                            "subject_id": clean_text(r["subject_id"], 120),
                            "subject_name": clean_text(redact_sensitive_text(str(r["subject_name"] or "")), 80),
                            "occurred_at": clean_text(r["occurred_at"] or r["created_at"], 40),
                            "tags": safe_tags,
                            "match_source": src_kind,
                            "in_atlas_vector": mid in vec_mem_ids,
                        }
                    )

            # 2) People: breaks the 48-person pagination limit, pure read-only
            if "person" in wanted:
                q_person = raw_q.lstrip("@").strip()
                p_terms = [t.casefold() for t in q_person.split() if t.strip()][:6]
                if p_terms:
                    filter_by_bot, target_bot_id = self._normalize_person_bot_filter(clean_bot)
                    pw_sql = (
                        "SELECT bot_id, platform, user_id, weight, correction, band, source, updated_at "
                        "FROM person_weights"
                    )
                    pw_params: list[Any] = []
                    if filter_by_bot:
                        pw_sql += " WHERE bot_id=?"
                        pw_params.append(target_bot_id)
                    pw_sql += " ORDER BY weight DESC, updated_at DESC LIMIT 4000"
                    try:
                        pw_rows = [dict(r) for r in conn.execute(pw_sql, pw_params).fetchall()]
                    except sqlite3.Error:
                        pw_rows = []
                    if pw_rows:
                        user_ids = sorted(
                            {
                                clean_text(r.get("user_id"), 120)
                                for r in pw_rows
                                if clean_text(r.get("user_id"), 120)
                            }
                        )
                        identities = self._person_identity_rows_sync(conn, user_ids)
                        groups: dict[str, list[dict[str, Any]]] = {}
                        for r in pw_rows:
                            uid = clean_text(r.get("user_id"), 120)
                            if uid:
                                groups.setdefault(uid, []).append(r)

                        all_person_cards: list[tuple[int, float, dict[str, Any]]] = []
                        ascii_only = bool(re.match(r"^[a-z0-9_-]{1,24}$", q_person.lower()))
                        for uid, grp in groups.items():
                            top_row = max(grp, key=lambda it: clamp_weight(it.get("weight")))
                            row_bot = clean_text(top_row.get("bot_id"), 120)
                            platforms: list[str] = []
                            bot_ids_list: list[str] = []
                            for it in grp:
                                pf = clean_text(it.get("platform"), 40)
                                if pf and pf not in platforms:
                                    platforms.append(pf)
                                ib = clean_text(it.get("bot_id"), 120)
                                if ib and ib not in bot_ids_list:
                                    bot_ids_list.append(ib)
                            id_pf = platforms[0] if len(platforms) == 1 and len(bot_ids_list) <= 1 else ""
                            identity = self._person_panel_identity(identities.get(uid, []), id_pf)
                            profile = identity.get("profile", {})
                            display_name = clean_text(identity.get("display_name"), 80)
                            address = clean_text(profile.get("relation_address"), 40)
                            relation = clean_text(profile.get("relation_label"), 40)
                            note = clean_text(profile.get("relation_note"), 80)
                            aliases = identity.get("aliases") or []
                            weight = clamp_weight(top_row.get("weight"))
                            band = clean_text(top_row.get("band"), 20) or band_of(weight)
                            spans_rows = len(platforms) > 1 or len(bot_ids_list) > 1
                            card_obj = {
                                "user_id": uid,
                                "platform": "" if spans_rows else (platforms[0] if platforms else ""),
                                "bot_id": "" if spans_rows else row_bot,
                                "display_name": display_name or address or uid,
                                "address": address,
                                "relation_label": relation,
                                "relation_note": note,
                                "aliases": aliases[:8],
                                "weight": weight,
                                "band": band,
                                "band_label": BAND_LABELS.get(band, BAND_LABELS["stranger"]),
                                "memory_count": 0,
                            }
                            hay = " ".join(
                                v.casefold()
                                for v in (display_name, address, relation, note, uid, " ".join(aliases))
                                if v
                            )
                            if all(term in hay for term in p_terms):
                                q_cf = q_person.casefold()
                                boost = 0
                                if q_cf in {display_name.casefold(), address.casefold(), uid.casefold()}:
                                    boost = 2
                                elif display_name.casefold().startswith(q_cf) or address.casefold().startswith(q_cf):
                                    boost = 1
                                all_person_cards.append((boost, float(weight), card_obj))
                            elif ascii_only and len(people_pinyin_candidates) < 250:
                                people_pinyin_candidates.append(card_obj)

                        all_person_cards.sort(key=lambda item: (-item[0], -item[1], item[2]["user_id"]))
                        top_people = [item[2] for item in all_person_cards[:safe_limit]]

                        # Fetch memory counts only for matched top people (ultra fast!)
                        if top_people:
                            top_uids = [p["user_id"] for p in top_people]
                            u_marks = ",".join("?" for _ in top_uids)
                            cnt_map: dict[str, int] = {}
                            try:
                                for crow in conn.execute(
                                    f"""
                                    SELECT subject_id, COUNT(*) AS cnt
                                    FROM memories
                                    WHERE subject_kind='user' AND lifecycle!='archived'
                                      AND COALESCE(validity_status, 'active') NOT IN
                                          ('archived', 'deleted', 'superseded', 'quarantined')
                                      AND subject_id IN ({u_marks})
                                    GROUP BY subject_id
                                    """,
                                    top_uids,
                                ).fetchall():
                                    cnt_map[clean_text(crow["subject_id"], 120)] = int(crow["cnt"] or 0)
                            except sqlite3.Error:
                                cnt_map = {}
                            for p in top_people:
                                p["memory_count"] = cnt_map.get(p["user_id"], 0)
                        people_out = top_people
                        if len(people_out) >= safe_limit:
                            people_pinyin_candidates = []

            # 3) Knowledge graph / Atlas nodes (topics, persons, entities)
            if "node" in wanted:
                q_node = raw_q.lstrip("#@").strip()
                n_terms = [clean_text(t, 80) for t in q_node.split() if clean_text(t, 80)][:6]
                if n_terms:
                    try:
                        has_nodes = (
                            conn.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_nodes' LIMIT 1"
                            ).fetchone()
                            is not None
                        )
                    except sqlite3.Error:
                        has_nodes = False
                    if has_nodes:
                        n_where = [
                            "COALESCE(node_type, '') NOT IN ('cue', 'memory', '')",
                            "TRIM(COALESCE(label, '')) != ''",
                        ]
                        n_params: list[Any] = []
                        if clean_scope:
                            n_where.append("(LOWER(scope) = ? OR COALESCE(scope, '') = '')")
                            n_params.append(clean_scope)
                        if clean_bot and clean_bot not in {"__all__", "__empty__"}:
                            n_where.append("(owner_bot_id = ? OR COALESCE(owner_bot_id, '') = '')")
                            n_params.append(clean_bot)
                        for tok in n_terms:
                            pat = self._like_pattern(tok)
                            n_where.append("(label LIKE ? ESCAPE '\\' OR node_key LIKE ? ESCAPE '\\')")
                            n_params.extend([pat, pat])
                        try:
                            n_rows = conn.execute(
                                f"""
                                SELECT id, node_type, node_key, label, scope, confidence
                                FROM knowledge_nodes
                                WHERE {' AND '.join(n_where)}
                                ORDER BY confidence DESC, updated_at DESC
                                LIMIT ?
                                """,
                                n_params + [safe_limit * 2],
                            ).fetchall()
                        except sqlite3.Error:
                            n_rows = []
                        if n_rows:
                            node_ids = [str(r["id"]) for r in n_rows]
                            deg_map: dict[str, int] = {}
                            try:
                                nm = ",".join("?" for _ in node_ids)
                                for erow in conn.execute(
                                    f"""
                                    SELECT source_node_id, target_node_id
                                    FROM knowledge_edges
                                    WHERE source_node_id IN ({nm}) OR target_node_id IN ({nm})
                                    """,
                                    node_ids + node_ids,
                                ).fetchall():
                                    s_id = str(erow[0] or "")
                                    t_id = str(erow[1] or "")
                                    if s_id in deg_map or s_id in node_ids:
                                        deg_map[s_id] = deg_map.get(s_id, 0) + 1
                                    if t_id in deg_map or t_id in node_ids:
                                        deg_map[t_id] = deg_map.get(t_id, 0) + 1
                            except sqlite3.Error:
                                deg_map = {}
                            node_items: list[dict[str, Any]] = []
                            for r in n_rows:
                                nid = str(r["id"])
                                node_items.append(
                                    {
                                        "node_id": nid,
                                        "node_key": clean_text(r["node_key"], 120),
                                        "node_type": clean_text(r["node_type"], 40),
                                        "label": clean_text(redact_sensitive_text(str(r["label"] or "")), 100),
                                        "scope": clean_text(r["scope"], 40).lower(),
                                        "degree": deg_map.get(nid, 0),
                                    }
                                )
                            node_items.sort(key=lambda item: (-item["degree"], item["node_id"]))
                            nodes_out = node_items[:safe_limit]

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "query": raw_q,
            "mode": mem_mode,
            "exact_id_hit": exact_id_hit,
            "memories": memories_out,
            "people": people_out,
            "people_pinyin_candidates": people_pinyin_candidates,
            "nodes": nodes_out,
            "elapsed_ms": elapsed_ms,
        }

    async def list_memories_by_validity(
        self,
        *,
        validity_statuses: list[str] | tuple[str, ...] | None = None,
        valid_at: str = "",
        owner_bot_id: str = "",
        platform: str = "",
        scope: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> list[MemoryRecord]:
        """Read a bounded Memory Atom set using reusable validity-time rules."""

        return await self._run_recoverable_database_operation(
            self._list_memories_by_validity_sync,
            validity_statuses,
            valid_at,
            owner_bot_id,
            platform,
            scope,
            limit,
            offset,
        )

    def _list_memories_by_validity_sync(
        self,
        validity_statuses: list[str] | tuple[str, ...] | None,
        valid_at: str,
        owner_bot_id: str,
        platform: str,
        scope: str,
        limit: int,
        offset: int,
    ) -> list[MemoryRecord]:
        statuses = [
            clean_text(value, 24).lower()
            for value in (validity_statuses or ["active"])
            if clean_text(value, 24).lower() in VALIDITY_STATUSES
        ]
        at = clean_text(valid_at, 80) or utc_now()
        validity_where, params = validity_where_clause(statuses=statuses, valid_at=at)
        where = [validity_where]
        owner = clean_text(owner_bot_id, 120)
        platform_value = clean_text(platform, 80)
        scope_value = clean_text(scope, 40)
        if owner:
            where.append("owner_bot_id=?")
            params.append(owner)
        if platform_value:
            where.append("platform=?")
            params.append(platform_value)
        if scope_value:
            where.append("scope=?")
            params.append(scope_value)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT *
                FROM memories
                WHERE {' AND '.join(where)}
                ORDER BY salience DESC, importance DESC,
                         {_memory_time_sql(include_valid_from=True)} DESC
                LIMIT ? OFFSET ?
                """,
                [*params, max(1, int(limit or 1)), max(0, int(offset or 0))],
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def read_authorized_linked_memories(
        self,
        authorization,
        *,
        limit=8,
        exclude_core: bool = False,
    ):
        """Exact native sessions + bot + persona; one predicate for rows/counts.

        The caller must validate the host lease before and after this await.
        No aliases, identity rewriting, group expansion or fallback search.
        """
        return await self._run_recoverable_database_operation(
            self._read_authorized_linked_memories_sync, authorization, limit, exclude_core)

    async def read_authorized_linked_memories_by_ids(
        self,
        authorization,
        memory_ids,
        *,
        include_core_limit: int = 0,
    ):
        """Filter candidate memory IDs and optional core blocks under the exact linked-read predicate."""
        return await self._run_recoverable_database_operation(
            self._read_authorized_linked_memories_by_ids_sync,
            authorization,
            list(memory_ids or ()),
            include_core_limit,
        )

    @staticmethod
    def _authorized_linked_where(authorization) -> tuple[str, list[Any], list[dict[str, Any]]]:
        members = authorization.get("members", [])
        persona = authorization.get("persona_id")
        reader = authorization.get("reader_user_id")
        if (authorization.get("schema") != "companion.linked-memory-read.v1"
                or not isinstance(persona, str) or not persona.strip()
                or not isinstance(reader, str) or not reader.strip()
                or not isinstance(members, list) or not 1 <= len(members) <= 16):
            raise ValueError("invalid authorized memory scope")
        from ..linked_memory_scope import member_predicate
        clauses, params = [], []
        for member in members:
            if not isinstance(member, dict):
                raise ValueError("incomplete native private route")
            session = member.get("session_id")
            native_account = member.get("native_account_id")
            bot_id = member.get("bot_id")
            account_id = member.get("account_id")
            platform = member.get("platform")
            if (
                not isinstance(session, str) or not session.strip()
                or not isinstance(native_account, str) or not native_account.strip()
                or not isinstance(bot_id, str) or not bot_id.strip()
                or not isinstance(account_id, str) or not account_id.strip()
                or not isinstance(platform, str) or not platform.strip()
            ):
                raise ValueError("incomplete native private route")
            scope, target = parse_scope_from_session(session)
            if (scope != "private" or not target or not session.startswith(platform + ":")):
                raise ValueError("incomplete native private route")
            clause, values = member_predicate(member, persona, reader)
            clauses.append(clause)
            params.extend(values)
        now = utc_now()
        validity, validity_params = validity_where_clause(valid_at=now, table_alias="m")
        where = ("m.scope='private' AND m.visibility IN ('private_pair','shareable') "
                 "AND m.review_status NOT IN ('pending','rejected') AND m.lifecycle='stable_memory' "
                 "AND (m.memory_type!='core_memory' OR m.source_plugin!='memory_companion_core_auto') "
                 "AND (m.memory_type!='core_memory' OR NOT json_valid(m.metadata) "
                 "OR json_type(m.metadata,'$.core_enabled') IS NULL "
                 "OR json_type(m.metadata,'$.core_enabled')='true') "
                 "AND (m.memory_type!='core_memory' OR NOT json_valid(m.metadata) "
                 "OR COALESCE(json_extract(m.metadata,'$.expires_at'),'')='' "
                 "OR (julianday(json_extract(m.metadata,'$.expires_at')) IS NOT NULL "
                 "AND julianday(json_extract(m.metadata,'$.expires_at'))>julianday(?))) "
                 "AND (" + " OR ".join(clauses) + ") AND " + validity)
        params = [now, *params, *validity_params]
        return where, params, members

    @staticmethod
    def _authorized_linked_provenance(
        records: list[MemoryRecord],
        members: list[dict[str, Any]],
        *,
        persona_id: str = "",
    ) -> dict[str, dict[str, Any]]:
        from ..linked_memory_scope import sessionless_core_platform_values

        provenance: dict[str, dict[str, Any]] = {}
        expected_persona = persona_id.strip() if isinstance(persona_id, str) else ""
        if records and not expected_persona:
            raise ValueError("unauthorized_linked_record_provenance")
        for record in records:
            if (
                record.memory_type == "core_memory"
                and clean_text(record.source_plugin, 80) == "memory_companion_core_auto"
            ):
                raise ValueError("unauthorized_linked_record_provenance")
            member = None
            if isinstance(record.session_id, str) and record.session_id.strip():
                member = next(
                    (
                        m
                        for m in members
                        if isinstance(m, dict)
                        and isinstance(m.get("session_id"), str)
                        and m["session_id"].strip()
                        and m["session_id"] == record.session_id
                    ),
                    None,
                )
            if (
                member is None
                and record.memory_type == "core_memory"
                and record.session_id == ""
                and record.scope == "private"
                and not record.group_id
                and record.subject.kind == "user"
                and isinstance(record.subject.id, str)
                and record.subject.id.strip()
                and (record.object.kind != "user" or record.object.id in ("", record.subject.id))
            ):
                rec_meta = record.metadata if isinstance(record.metadata, dict) else {}
                rec_persona = clean_text(rec_meta.get("persona_id"), 120)
                rec_core_scope = clean_text(rec_meta.get("core_scope"), 24).lower()
                rec_target_id = clean_text(rec_meta.get("target_id"), 160)
                rec_meta_owner = clean_text(rec_meta.get("owner_bot_id"), 120)
                rec_platform = clean_text(record.platform, 80).casefold()
                if (
                    rec_persona == expected_persona
                    and rec_core_scope in ("", "private")
                    and rec_target_id in ("", record.subject.id)
                    and rec_meta_owner in ("", record.owner_bot_id)
                ):
                    for candidate in members:
                        if not isinstance(candidate, dict):
                            continue
                        cand_identity = candidate.get("memory_identity")
                        cand_identity = cand_identity if isinstance(cand_identity, dict) else {}
                        cand_owner = cand_identity.get("owner_bot_id", candidate.get("account_id"))
                        cand_peer = candidate.get("native_account_id")
                        cand_session = candidate.get("session_id")
                        if (
                            not isinstance(cand_session, str)
                            or not cand_session.strip()
                            or not isinstance(cand_owner, str)
                            or not cand_owner.strip()
                            or cand_owner.strip() == "self"
                            or not isinstance(cand_peer, str)
                            or not cand_peer.strip()
                            or cand_peer != record.subject.id
                            or cand_owner != record.owner_bot_id
                        ):
                            continue
                        allowed_platforms = sessionless_core_platform_values(candidate)
                        if allowed_platforms and rec_platform not in allowed_platforms:
                            continue
                        member = candidate
                        break
            if not isinstance(member, dict):
                raise ValueError("unauthorized_linked_record_provenance")
            identity = member.get("memory_identity")
            identity = identity if isinstance(identity, dict) else {}
            member_session = member.get("session_id")
            user_id = member.get("native_account_id")
            owner_id = identity.get("owner_bot_id", member.get("account_id"))
            if (
                not isinstance(member_session, str)
                or not member_session.strip()
                or not isinstance(user_id, str)
                or not user_id.strip()
                or not isinstance(owner_id, str)
                or not owner_id.strip()
                or owner_id.strip() == "self"
            ):
                raise ValueError("unauthorized_linked_record_provenance")
            provenance[record.id] = {
                "user_id": user_id,
                "owner_bot_id": owner_id,
                "original_owner_bot_id": record.owner_bot_id,
            }
        return provenance

    def _read_authorized_linked_memories_sync(
        self,
        authorization,
        limit,
        exclude_core: bool = False,
    ):
        where, params, members = self._authorized_linked_where(authorization)
        safe_limit = max(0, min(20, int(limit)))
        row_where = f"{where} AND m.memory_type!='core_memory'" if exclude_core else where
        with self._lock:
            revision = self._memory_revision_sync()
            source_revision = self._source_revision_sync()
            rows = self._conn.execute("SELECT m.* FROM memories m WHERE " + row_where +
                " ORDER BY m.occurred_at DESC, m.created_at DESC, m.id DESC LIMIT ?", [*params, safe_limit]).fetchall()
            counts = self._conn.execute("SELECT m.memory_type,COUNT(*) AS n FROM memories m WHERE " +
                where + " GROUP BY m.memory_type", params).fetchall()
            if (self._memory_revision_sync() != revision or self._source_revision_sync() != source_revision):
                raise RuntimeError("memory_summary_snapshot_changed")
        records = [MemoryRecord.from_row(row) for row in rows]
        provenance = self._authorized_linked_provenance(
            records,
            members,
            persona_id=authorization.get("persona_id", ""),
        )
        return {"records": records, "provenance": provenance,
                "type_counts": {row["memory_type"]: int(row["n"]) for row in counts},
                "memory_revision": int(revision), "source_revision": source_revision}

    def _read_authorized_linked_memories_by_ids_sync(
        self,
        authorization,
        memory_ids: list[str],
        include_core_limit: int,
    ) -> dict[str, Any]:
        where, params, members = self._authorized_linked_where(authorization)
        ordered_ids = list(dict.fromkeys(clean_text(item, 120) for item in memory_ids if clean_text(item, 120)))[:64]
        safe_core_limit = max(0, min(50, int(include_core_limit or 0)))
        with self._lock:
            revision = self._memory_revision_sync()
            source_revision = self._source_revision_sync()
            matched_rows = []
            if ordered_ids:
                marks = ",".join("?" for _ in ordered_ids)
                matched_rows = self._conn.execute(
                    f"SELECT m.* FROM memories m WHERE {where} AND m.id IN ({marks})",
                    [*params, *ordered_ids],
                ).fetchall()
            core_rows = []
            if safe_core_limit > 0:
                core_rows = self._conn.execute(
                    f"""
                    SELECT m.* FROM memories m
                    WHERE {where} AND m.memory_type='core_memory'
                    ORDER BY
                        CASE
                            WHEN json_valid(m.metadata)
                            THEN COALESCE(CAST(json_extract(m.metadata, '$.core_priority') AS INTEGER), 50)
                            ELSE 50
                        END DESC,
                        m.updated_at DESC,
                        m.id ASC
                    LIMIT ?
                    """,
                    [*params, safe_core_limit],
                ).fetchall()
            if (self._memory_revision_sync() != revision or self._source_revision_sync() != source_revision):
                raise RuntimeError("memory_summary_snapshot_changed")
        matched_by_id = {row["id"]: MemoryRecord.from_row(row) for row in matched_rows}
        matched_records = [matched_by_id[mid] for mid in ordered_ids if mid in matched_by_id]
        core_records = [MemoryRecord.from_row(row) for row in core_rows]
        provenance = self._authorized_linked_provenance(
            [*core_records, *matched_records],
            members,
            persona_id=authorization.get("persona_id", ""),
        )
        return {
            "records": matched_records,
            "core_records": core_records,
            "provenance": provenance,
            "memory_revision": int(revision),
            "source_revision": source_revision,
        }

    async def read_user_memory_summary_records(
        self,
        user_id: str,
        *,
        session_id: str = "",
        limit: int = 8,
    ) -> dict[str, Any]:
        """Read a bounded exact-identity private-memory set for a bridge DTO.

        This is deliberately not a general search: it accepts no display name,
        has no cross-window expansion, and never reads group rows. A supplied
        session must itself resolve to the same private user identity.
        """

        return await self._run_recoverable_database_operation(
            self._read_user_memory_summary_records_sync,
            user_id,
            session_id,
            limit,
        )

    def _read_user_memory_summary_records_sync(
        self,
        user_id: str,
        session_id: str,
        limit: int,
    ) -> dict[str, Any]:
        identity = clean_text(user_id, 120)
        requested_session = clean_text(session_id, 200)
        empty = {"records": [], "total": 0, "type_counts": {}}
        if not identity:
            return empty
        if requested_session:
            scope, target_id = parse_scope_from_session(requested_session)
            if scope != "private" or clean_text(target_id, 120) != identity:
                return empty

        try:
            safe_limit = max(1, min(12, int(limit or 8)))
        except (TypeError, ValueError, OverflowError):
            safe_limit = 8
        session_filters = [
            "%:friendmessage:" + self._escape_like_suffix(identity),
            "%:privatemessage:" + self._escape_like_suffix(identity),
            "%:friend:" + self._escape_like_suffix(identity),
            "%:private:" + self._escape_like_suffix(identity),
        ]
        identity_clause = " OR ".join(
            ["subject_id=?", "object_id=?", *("LOWER(session_id) LIKE ? ESCAPE '\\'" for _ in session_filters)]
        )
        params: list[Any] = [identity, identity, *session_filters]
        session_clause = ""
        if requested_session:
            session_clause = " AND session_id=?"
            params.append(requested_session)
        validity_clause, validity_params = validity_where_clause(valid_at=utc_now())
        params.extend(validity_params)
        where = (
            "scope='private' AND review_status!='pending' "
            "AND visibility IN ('private_pair', 'shareable') "
            f"AND ({identity_clause}){session_clause} "
            f"AND lifecycle!='archived' AND {validity_clause}"
        )
        with self._lock:
            revision = int(self._memory_revision_sync())
            rows = self._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {where}
                ORDER BY {_memory_time_sql()} DESC, created_at DESC, id DESC
                LIMIT ?
                """,
                [*params, safe_limit],
            ).fetchall()
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS count FROM memories WHERE {where}",
                params,
            ).fetchone()
            type_rows = self._conn.execute(
                f"SELECT memory_type, COUNT(*) AS count FROM memories WHERE {where} GROUP BY memory_type",
                params,
            ).fetchall()
            # Other MemoryStore instances may write through another connection.
            # Do not pair old rows with a newer revision from a later read.
            if int(self._memory_revision_sync()) != revision:
                raise RuntimeError("memory_summary_snapshot_changed")

        records: list[MemoryRecord] = []
        for row in rows:
            record = MemoryRecord.from_row(row)
            parsed_scope, parsed_target = parse_scope_from_session(clean_text(record.session_id, 200))
            direct_identity = identity in {clean_text(record.subject.id, 120), clean_text(record.object.id, 120)}
            session_identity = parsed_scope == "private" and clean_text(parsed_target, 120) == identity
            if requested_session and record.session_id != requested_session:
                continue
            if direct_identity or session_identity:
                records.append(record)
        type_counts = {
            clean_text(row["memory_type"], 80): max(0, int(row["count"] or 0))
            for row in type_rows
            if clean_text(row["memory_type"], 80)
        }
        return {
            "records": records,
            "total": max(0, int(total_row["count"] or 0)) if total_row else 0,
            "type_counts": type_counts,
            "memory_revision": revision,
        }

    @staticmethod
    def _escape_like_suffix(value: str) -> str:
        return clean_text(value, 120).lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def list_memory_buckets(
        self,
        limit: int | None = 160,
        *,
        include_raw_events: bool = False,
        include_archive: bool = False,
    ) -> list[dict[str, Any]]:
        """Aggregate navigation buckets over recallable memories.

        ``include_archive=False`` (the default) reads the
        ``recallable_memories`` view, so storage-only ``bot_personal_bridge``
        archive rows can never surface as ordinary private/group windows.
        Callers that need the archive rows themselves (permission topology --
        an admin has to be able to grant access to a window whose only rows are
        archived) opt in explicitly.  Import targets deliberately do not: a
        ``bot_personal:<digest>`` row is an internal synthetic session, not a
        chat a user can import memories into.
        """
        return await self._run_sync(
            self._list_memory_buckets_sync,
            limit,
            include_raw_events,
            include_archive,
        )

    async def preferred_private_session_id(self, user_id: str, bot_id: str = "") -> str:
        return await self._run_sync(self._preferred_private_session_id_sync, user_id, bot_id)

    def _preferred_private_session_id_sync(self, user_id: str, bot_id: str = "") -> str:
        user_id = clean_text(user_id, 120)
        bot_id = clean_text(bot_id, 120)
        if not user_id:
            return ""
        bot_clause = ""
        params: list[Any] = [user_id, user_id, self._like_pattern(user_id)]
        if bot_id:
            bot_clause = """
                  AND (
                    (subject_kind='bot' AND subject_id=?)
                    OR (object_kind='bot' AND object_id=?)
                    OR CASE
                        WHEN json_valid(metadata)
                        THEN COALESCE(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), '')
                        ELSE ''
                       END=?
                  )
            """
            params.extend([bot_id, bot_id, bot_id])
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT
                    session_id,
                    SUM(CASE WHEN COALESCE(import_batch_id, '')='' THEN 1 ELSE 0 END) AS native_count,
                    COUNT(*) AS total_count,
                    MAX({_memory_time_sql()}) AS latest_at
                FROM memories
                WHERE scope='private' AND session_id!=''
                  AND (subject_id=? OR object_id=? OR session_id LIKE ? ESCAPE '\\')
                  {bot_clause}
                GROUP BY session_id
                ORDER BY native_count DESC, total_count DESC, latest_at DESC
                LIMIT 64
                """,
                params,
            ).fetchall()
        for row in rows:
            parsed_scope, parsed_target = parse_scope_from_session(clean_text(row["session_id"], 200))
            if parsed_scope == "private" and clean_text(parsed_target, 120) == user_id:
                return clean_text(row["session_id"], 200)
        return ""

    @staticmethod
    def _clone_bucket_items(items: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
        sliced = items[: max(1, int(limit))] if limit is not None else items
        cloned: list[dict[str, Any]] = []
        for bucket in sliced:
            copy_bucket = dict(bucket)
            contexts = bucket.get("sample_contexts")
            if isinstance(contexts, list):
                copy_bucket["sample_contexts"] = [dict(ctx) for ctx in contexts]
            cloned.append(copy_bucket)
        return cloned

    @staticmethod
    def _buckets_cache_watermark_sync(conn: sqlite3.Connection) -> str:
        """Read trigger-backed monotonic revisions covering memories and bucket names."""
        try:
            rev_row = conn.execute(
                "SELECT revision FROM retrieval_revision WHERE singleton=1"
            ).fetchone()
            meta_row = conn.execute(
                "SELECT revision FROM buckets_meta_revision WHERE singleton=1"
            ).fetchone()
        except sqlite3.OperationalError:
            return ""
        if rev_row is None or meta_row is None:
            return ""
        return f"{int(rev_row[0] or 0)}:{int(meta_row[0] or 0)}"

    def _list_memory_buckets_sync(
        self,
        limit: int | None,
        include_raw_events: bool = False,
        include_archive: bool = False,
    ) -> list[dict[str, Any]]:
        source = "memories" if include_archive else self.RECALLABLE_MEMORY_VIEW
        sep = "\x1f"
        with self._read_conn_sync() as conn:
            cache_key: tuple[str, bool, bool] | None = None
            in_uncommitted = (not self._read_only) and conn is self._conn and self._conn.in_transaction
            started_snapshot = False
            if not in_uncommitted and not conn.in_transaction:
                conn.execute("BEGIN")
                started_snapshot = True
            try:
                if started_snapshot:
                    watermark = self._buckets_cache_watermark_sync(conn)
                    if watermark:
                        cache_key = (watermark, bool(include_raw_events), bool(include_archive))
                        with self._buckets_cache_lock:
                            cached_buckets = self._buckets_cache.get(cache_key)
                        if cached_buckets is not None:
                            return self._clone_bucket_items(cached_buckets, limit)
                rows = conn.execute(
                    f"""
                    WITH normalized AS (
                        SELECT
                            scope,
                            CASE
                                WHEN scope='group' THEN
                                    CASE
                                        WHEN group_id!='' THEN group_id
                                        WHEN object_kind='group' AND object_id!='' THEN object_id
                                        ELSE session_id
                                    END
                                ELSE
                                    CASE
                                        WHEN subject_kind='user' AND subject_id!='' AND subject_id!='self' THEN subject_id
                                        WHEN object_kind='user' AND object_id!='' AND object_id!='self' THEN object_id
                                        ELSE session_id
                                    END
                            END AS target_id,
                            CASE
                                WHEN scope='group' THEN
                                    CASE
                                        WHEN object_kind='group' AND object_name!='' THEN object_name
                                        ELSE ''
                                    END
                                ELSE
                                    CASE
                                        WHEN subject_kind='user' AND subject_id!='' AND subject_id!='self' THEN subject_name
                                        WHEN object_kind='user' AND object_id!='' AND object_id!='self' THEN object_name
                                        ELSE ''
                                    END
                            END AS target_name,
                            session_id AS sample_session_id,
                            group_id AS sample_group_id,
                            CASE
                                WHEN owner_bot_id NOT IN ('', 'self') THEN owner_bot_id
                                WHEN instr(metadata, '"owner_bot_id"') > 0 AND json_valid(metadata) THEN
                                    COALESCE(
                                        NULLIF(NULLIF(CAST(json_extract(metadata, '$.owner_bot_id') AS TEXT), ''), 'self'),
                                        CASE
                                            WHEN subject_kind='bot' AND subject_id NOT IN ('', 'self') THEN subject_id
                                            WHEN object_kind='bot' AND object_id NOT IN ('', 'self') THEN object_id
                                            ELSE ''
                                        END
                                    )
                                WHEN subject_kind='bot' AND subject_id NOT IN ('', 'self') THEN subject_id
                                WHEN object_kind='bot' AND object_id NOT IN ('', 'self') THEN object_id
                                ELSE ''
                            END AS sample_bot_id,
                            lifecycle,
                            CASE
                                WHEN lifecycle!='archived'
                                     AND visibility!='internal'
                                     AND (?=1 OR lifecycle!='raw_event')
                                THEN 1
                                ELSE 0
                            END AS is_searchable,
                            CASE
                                WHEN source_plugin='bot_personal_bridge'
                                     OR lower(content) LIKE 'bot personal archive reference [%]'
                                THEN 1
                                ELSE 0
                            END AS is_bot_personal_archive,
                            occurred_at,
                            {_memory_time_sql()} AS sort_time
                        FROM {source}
                        WHERE +scope IN ('private', 'group')
                          AND review_status!='pending'
                    )
                    SELECT
                        scope,
                        target_id,
                        sample_bot_id,
                        COUNT(*) AS memory_count,
                        SUM(CASE WHEN lifecycle='archived' THEN 1 ELSE 0 END) AS archived_count,
                        SUM(is_searchable) AS searchable_count,
                        SUM(is_bot_personal_archive) AS bot_personal_count,
                        MAX(CASE WHEN is_searchable=1 THEN sort_time ELSE 0 END) AS active_latest_sort,
                        MAX(sort_time) AS latest_sort,
                        MAX(
                            printf('%d' || char(31) || '%020.6f' || char(31) || '%s' || char(31) || '%s' || char(31) || '%s',
                                   is_searchable, sort_time, sample_session_id, sample_group_id, occurred_at)
                        ) AS sample_pack,
                        MAX(
                            CASE WHEN target_name!='' THEN
                                printf('%020.6f' || char(31) || '%s' || char(31) || '%s' || char(31) || '%s',
                                       sort_time, sample_session_id, occurred_at, target_name)
                            ELSE '' END
                        ) AS name_pack,
                        MAX(
                            printf('%020.6f' || char(31) || '%s' || char(31) || '%s',
                                   sort_time, sample_session_id, occurred_at)
                        ) AS latest_pack
                    FROM normalized
                    WHERE target_id!=''
                    GROUP BY scope, target_id, sample_bot_id
                    ORDER BY
                        scope ASC,
                        CASE WHEN MAX(is_searchable)>0 THEN 0 ELSE 1 END ASC,
                        MAX(CASE WHEN is_searchable=1 THEN sort_time ELSE 0 END) DESC,
                        MAX(sort_time) DESC
                    """,
                    (1 if include_raw_events else 0,),
                ).fetchall()
                merged: dict[tuple[str, str], dict[str, Any]] = {}
                for raw in rows:
                    bucket = dict(raw)
                    sample_pack = str(bucket.pop("sample_pack", "") or "")
                    s_parts = sample_pack.split(sep, 4) if sample_pack else []
                    s_searchable = s_parts[0] == "1" if len(s_parts) >= 1 else False
                    bucket["sample_session_id"] = s_parts[2] if len(s_parts) >= 3 else ""
                    bucket["sample_group_id"] = s_parts[3] if len(s_parts) >= 4 else ""
                    bucket["active_latest_at"] = (s_parts[4] if len(s_parts) >= 5 else "") if s_searchable else ""

                    name_pack = str(bucket.pop("name_pack", "") or "")
                    if name_pack:
                        n_parts = name_pack.split(sep, 3)
                        try:
                            bucket["name_latest_sort"] = float(n_parts[0])
                        except (TypeError, ValueError):
                            bucket["name_latest_sort"] = 0.0
                        bucket["name_latest_at"] = n_parts[2] if len(n_parts) >= 3 else ""
                        bucket["target_name"] = n_parts[3] if len(n_parts) >= 4 else ""
                    else:
                        bucket["name_latest_sort"] = 0.0
                        bucket["name_latest_at"] = ""
                        bucket["target_name"] = ""

                    latest_pack = str(bucket.pop("latest_pack", "") or "")
                    l_parts = latest_pack.split(sep, 2) if latest_pack else []
                    bucket["latest_at"] = l_parts[2] if len(l_parts) >= 3 else ""

                    scope = clean_text(bucket.get("scope"), 40)
                    target_id = clean_text(bucket.get("target_id"), 200)
                    parsed_scope, parsed_target = parse_scope_from_session(target_id)
                    if parsed_scope == scope and clean_text(parsed_target, 120):
                        target_id = clean_text(parsed_target, 120)
                    key = (scope, target_id)
                    sample_context = {
                        "bot_id": clean_text(bucket.get("sample_bot_id"), 120),
                        "session_id": clean_text(bucket.get("sample_session_id"), 200),
                        "group_id": clean_text(bucket.get("sample_group_id"), 120),
                        "memory_count": int(bucket.get("memory_count") or 0),
                        "archived_count": int(bucket.get("archived_count") or 0),
                        "searchable_count": int(bucket.get("searchable_count") or 0),
                        "active_latest_at": clean_text(bucket.get("active_latest_at"), 80),
                        "latest_at": clean_text(bucket.get("latest_at"), 80),
                        "active_latest_sort": float(bucket.get("active_latest_sort") or 0),
                        "latest_sort": float(bucket.get("latest_sort") or 0),
                    }
                    candidate_priority = (
                        bool(sample_context["active_latest_at"]),
                        sample_context["active_latest_sort"] or sample_context["latest_sort"],
                    )
                    current = merged.get(key)
                    if current is None:
                        bucket["target_id"] = target_id
                        bucket["sample_contexts"] = [sample_context]
                        bucket["_sample_has_active"] = candidate_priority[0]
                        bucket["_sample_latest_sort"] = candidate_priority[1]
                        bucket["_name_latest_at"] = clean_text(bucket.get("name_latest_at"), 80)
                        bucket["_name_latest_sort"] = float(bucket.get("name_latest_sort") or 0)
                        merged[key] = bucket
                        continue
                    current["memory_count"] = int(current.get("memory_count") or 0) + int(bucket.get("memory_count") or 0)
                    current["archived_count"] = int(current.get("archived_count") or 0) + int(bucket.get("archived_count") or 0)
                    current["searchable_count"] = int(current.get("searchable_count") or 0) + int(bucket.get("searchable_count") or 0)
                    current["bot_personal_count"] = int(current.get("bot_personal_count") or 0) + int(bucket.get("bot_personal_count") or 0)
                    if sample_context["active_latest_sort"] > float(current.get("active_latest_sort") or 0):
                        current["active_latest_at"] = sample_context["active_latest_at"]
                        current["active_latest_sort"] = sample_context["active_latest_sort"]
                    if sample_context["latest_sort"] > float(current.get("latest_sort") or 0):
                        current["latest_at"] = sample_context["latest_at"]
                        current["latest_sort"] = sample_context["latest_sort"]
                    current_priority = (
                        bool(current.get("_sample_has_active")),
                        float(current.get("_sample_latest_sort") or 0),
                    )
                    if candidate_priority > current_priority:
                        current["sample_session_id"] = bucket.get("sample_session_id")
                        current["sample_group_id"] = bucket.get("sample_group_id")
                        current["sample_bot_id"] = bucket.get("sample_bot_id")
                        current["_sample_has_active"] = candidate_priority[0]
                        current["_sample_latest_sort"] = candidate_priority[1]
                    contexts = current.setdefault("sample_contexts", [])
                    existing_context = next(
                        (
                            item
                            for item in contexts
                            if clean_text(item.get("bot_id"), 120) == sample_context["bot_id"]
                        ),
                        None,
                    )
                    if existing_context is None:
                        contexts.append(sample_context)
                    else:
                        existing_priority = (
                            bool(clean_text(existing_context.get("active_latest_at"), 80)),
                            float(existing_context.get("active_latest_sort") or 0)
                            or float(existing_context.get("latest_sort") or 0),
                        )
                        existing_context["memory_count"] = int(existing_context.get("memory_count") or 0) + sample_context["memory_count"]
                        existing_context["archived_count"] = int(existing_context.get("archived_count") or 0) + sample_context["archived_count"]
                        existing_context["searchable_count"] = int(existing_context.get("searchable_count") or 0) + sample_context["searchable_count"]
                        if sample_context["active_latest_sort"] > float(existing_context.get("active_latest_sort") or 0):
                            existing_context["active_latest_at"] = sample_context["active_latest_at"]
                            existing_context["active_latest_sort"] = sample_context["active_latest_sort"]
                        if sample_context["latest_sort"] > float(existing_context.get("latest_sort") or 0):
                            existing_context["latest_at"] = sample_context["latest_at"]
                            existing_context["latest_sort"] = sample_context["latest_sort"]
                        if candidate_priority > existing_priority:
                            existing_context["session_id"] = sample_context["session_id"]
                            existing_context["group_id"] = sample_context["group_id"]
                    candidate_name = clean_text(bucket.get("target_name"), 120)
                    candidate_name_at = clean_text(bucket.get("name_latest_at"), 80)
                    candidate_name_sort = float(bucket.get("name_latest_sort") or 0)
                    current_name = clean_text(current.get("target_name"), 120)
                    current_name_at = clean_text(current.get("_name_latest_at"), 80)
                    current_name_sort = float(current.get("_name_latest_sort") or 0)
                    if (
                        candidate_name
                        and candidate_name not in {target_id, clean_text(bucket.get("sample_session_id"), 200)}
                        and (not current_name or candidate_name_sort > current_name_sort)
                    ):
                        current["target_name"] = candidate_name
                        current["_name_latest_at"] = candidate_name_at
                        current["_name_latest_sort"] = candidate_name_sort
                buckets = list(merged.values())
                for bucket in buckets:
                    contexts = bucket.get("sample_contexts") or []
                    contexts.sort(
                        key=lambda item: (
                            bool(clean_text(item.get("active_latest_at"), 80)),
                            float(item.get("active_latest_sort") or 0)
                            or float(item.get("latest_sort") or 0),
                        ),
                        reverse=True,
                    )
                    bucket.pop("_sample_has_active", None)
                    bucket.pop("_sample_latest_sort", None)
                    bucket.pop("_name_latest_at", None)
                    bucket.pop("_name_latest_sort", None)
                    bucket.pop("name_latest_at", None)
                    bucket.pop("name_latest_sort", None)
                buckets.sort(
                    key=lambda item: (
                        bool(int(item.get("searchable_count") or 0)),
                        float(item.get("active_latest_sort") or 0)
                        or float(item.get("latest_sort") or 0),
                        clean_text(item.get("scope"), 40),
                        clean_text(item.get("target_id"), 160),
                    ),
                    reverse=True,
                )
                resolved_names = self._resolve_bucket_target_names_batch_sync(conn, buckets)
                known_user_names: dict[str, str] = {}
                for bucket in buckets:
                    bucket.pop("active_latest_at", None)
                    bucket.pop("active_latest_sort", None)
                    bucket.pop("latest_sort", None)
                    for context in bucket.get("sample_contexts") or []:
                        context.pop("active_latest_at", None)
                        context.pop("active_latest_sort", None)
                        context.pop("latest_sort", None)
                    b_scope = clean_text(bucket.get("scope"), 40)
                    b_tid = clean_text(bucket.get("target_id"), 160)
                    b_fb = self._clean_window_display_name(bucket.get("target_name"))
                    resolved = (
                        b_fb
                        if (b_fb and b_fb != b_tid)
                        else resolved_names.get((b_scope, b_tid), b_fb)
                    )
                    bucket["target_name"] = resolved
                    if b_scope == "private" and b_tid and resolved and resolved != b_tid:
                        known_user_names[b_tid] = resolved
                for bucket in buckets:
                    b_scope = clean_text(bucket.get("scope"), 40)
                    b_tid = clean_text(bucket.get("target_id"), 160)
                    b_sess = clean_text(bucket.get("sample_session_id"), 200)
                    mem_cnt = int(bucket.get("memory_count") or 0)
                    bp_cnt = int(bucket.pop("bot_personal_count", 0) or 0)
                    bot_personal_only = mem_cnt > 0 and bp_cnt >= mem_cnt
                    bucket["is_bot_personal_only"] = bot_personal_only
                    bucket["target_kind"] = self._bucket_target_kind(b_scope, b_tid, b_sess)
                    category, is_system = self.classify_window_category(
                        b_scope,
                        b_tid,
                        b_sess,
                        bot_personal_only=bot_personal_only,
                    )
                    bucket["window_category"] = category
                    bucket["is_system"] = is_system
                    bucket["display_name"] = self.friendly_window_display_name(
                        b_scope,
                        b_tid,
                        target_name=clean_text(bucket.get("target_name"), 120),
                        label=clean_text(bucket.get("label"), 120),
                        window_category=category,
                        known_user_names=known_user_names,
                    )
                if cache_key is not None:
                    with self._buckets_cache_lock:
                        if len(self._buckets_cache) >= 8:
                            self._buckets_cache.clear()
                        self._buckets_cache[cache_key] = buckets
                    return self._clone_bucket_items(buckets, limit)
                return buckets[: max(1, int(limit))] if limit is not None else buckets
            finally:
                if started_snapshot:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass

    def _resolve_bucket_target_names_batch_sync(
        self,
        conn: sqlite3.Connection,
        buckets: list[dict[str, Any]],
    ) -> dict[tuple[str, str], str]:
        """Batch-resolve missing bucket display names via identities & relationship_edges."""
        need_groups: list[str] = []
        need_users: list[str] = []
        for bucket in buckets:
            scope = clean_text(bucket.get("scope"), 40)
            target_id = clean_text(bucket.get("target_id"), 160)
            fallback = self._clean_window_display_name(bucket.get("target_name"))
            if not target_id or (fallback and fallback != target_id):
                continue
            if scope == "group":
                need_groups.append(target_id)
            elif scope == "private":
                need_users.append(target_id)
        resolved: dict[tuple[str, str], str] = {}
        for scope_name, entity_kind, id_list in (
            ("group", "group", sorted(set(need_groups))),
            ("private", "user", sorted(set(need_users))),
        ):
            if not id_list:
                continue
            for chunk in self._chunk_ids(id_list):
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT entity_id, display_name
                    FROM identities
                    WHERE entity_kind=? AND entity_id IN ({marks}) AND display_name!=''
                    ORDER BY confidence DESC, updated_at DESC
                    """,
                    [entity_kind, *chunk],
                ).fetchall()
                for row in rows:
                    tid = clean_text(row["entity_id"], 160)
                    if (scope_name, tid) in resolved:
                        continue
                    name = self._clean_window_display_name(row["display_name"])
                    if name:
                        resolved[(scope_name, tid)] = name
            remaining = [tid for tid in id_list if (scope_name, tid) not in resolved]
            if not remaining:
                continue
            for chunk in self._chunk_ids(remaining):
                marks = ",".join("?" for _ in chunk)
                if scope_name == "group":
                    rows = conn.execute(
                        f"""
                        SELECT object_id AS tid, object_name AS name
                        FROM relationship_edges
                        WHERE object_kind='group' AND object_id IN ({marks}) AND object_name!=''
                        ORDER BY confidence DESC, updated_at DESC
                        """,
                        chunk,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT tid, name FROM (
                            SELECT subject_id AS tid, subject_name AS name, confidence, updated_at
                            FROM relationship_edges
                            WHERE subject_kind='user' AND subject_id IN ({marks}) AND subject_name!=''
                            UNION ALL
                            SELECT object_id AS tid, object_name AS name, confidence, updated_at
                            FROM relationship_edges
                            WHERE object_kind='user' AND object_id IN ({marks}) AND object_name!=''
                        )
                        ORDER BY confidence DESC, updated_at DESC
                        """,
                        [*chunk, *chunk],
                    ).fetchall()
                for row in rows:
                    tid = clean_text(row["tid"], 160)
                    if (scope_name, tid) in resolved:
                        continue
                    name = self._clean_window_display_name(row["name"])
                    if name:
                        resolved[(scope_name, tid)] = name
        return resolved

    @staticmethod
    def _bucket_target_kind(scope: str, target_id: str, session_id: str = "") -> str:
        if scope == "group":
            return "group"
        if scope != "private":
            return "unknown"
        target_id = clean_text(target_id, 160)
        target_lower = target_id.lower()
        session_lower = clean_text(session_id, 200).lower()
        if target_id.isdigit():
            return "qq"
        if "live2d" in session_lower:
            return "legacy_live2d"
        if target_lower.startswith("bot_personal:") or session_lower.startswith("bot_personal:"):
            return "bot_personal_archive"
        if target_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:")):
            return "internal"
        if "webchat!" in target_lower or session_lower.startswith("webchat:"):
            return "webchat"
        if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", target_id):
            return "legacy_session"
        return "private_session"

    @staticmethod
    def classify_window_category(
        scope: str,
        target_id: str,
        session_id: str = "",
        *,
        bot_personal_only: bool = False,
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
        if bot_personal_only or tid_lower.startswith("bot_personal:") or sess_lower.startswith("bot_personal:"):
            return "bot_personal_archive", True
        if (
            tid_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:"))
            or sess_lower.startswith(("private_companion:", "private_companion_v2:", "together_companion:"))
            or "live2d" in sess_lower
        ):
            return "companion_bridge", True
        if (
            "webchat!" in tid_lower
            or sess_lower.startswith("webchat:")
            or bool(re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", tid))
        ):
            return "webchat_ephemeral", True
        return "private", False

    @classmethod
    def friendly_window_display_name(
        cls,
        scope: str,
        target_id: str,
        *,
        target_name: str = "",
        label: str = "",
        window_category: str = "",
        known_user_names: dict[str, str] | None = None,
    ) -> str:
        """Build a clean, human-readable title for any real or synthetic window."""
        tid = clean_text(target_id, 160)
        names = known_user_names or {}
        for candidate in (label, target_name):
            cleaned = cls._clean_window_display_name(candidate)
            if cleaned and cleaned != tid:
                return cleaned
        category = clean_text(window_category, 40) or cls.classify_window_category(scope, tid)[0]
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

    def _resolve_bucket_target_name_sync(self, scope: str, target_id: str, fallback: str = "") -> str:
        fallback = self._clean_window_display_name(fallback)
        target_id = clean_text(target_id, 160)
        if fallback and fallback != target_id:
            return fallback
        if not target_id:
            return fallback

        entity_kind = "group" if scope == "group" else "user"
        row = self._conn.execute(
            """
            SELECT display_name FROM identities
            WHERE entity_kind=? AND entity_id=? AND display_name!=''
            ORDER BY confidence DESC, updated_at DESC
            LIMIT 1
            """,
            (entity_kind, target_id),
        ).fetchone()
        if row:
            name = self._clean_window_display_name(row["display_name"])
            if name:
                return name

        if scope == "group":
            row = self._conn.execute(
                """
                SELECT object_name AS name FROM relationship_edges
                WHERE object_kind='group' AND object_id=? AND object_name!=''
                ORDER BY confidence DESC, updated_at DESC
                LIMIT 1
                """,
                (target_id,),
            ).fetchone()
            if row:
                name = self._clean_window_display_name(row["name"])
                if name:
                    return name
        elif scope == "private":
            row = self._conn.execute(
                """
                SELECT name FROM (
                    SELECT subject_name AS name, confidence, updated_at FROM relationship_edges
                    WHERE subject_kind='user' AND subject_id=? AND subject_name!=''
                    UNION ALL
                    SELECT object_name AS name, confidence, updated_at FROM relationship_edges
                    WHERE object_kind='user' AND object_id=? AND object_name!=''
                )
                ORDER BY confidence DESC, updated_at DESC
                LIMIT 1
                """,
                (target_id, target_id),
            ).fetchone()
            if row:
                name = self._clean_window_display_name(row["name"])
                if name:
                    return name
        return fallback

    @staticmethod
    def _clean_window_display_name(value: Any) -> str:
        return clean_group_display_name(value)

    @staticmethod
    def _looks_like_dirty_group_repr(value: Any) -> bool:
        text = clean_text(value, 200)
        if not text:
            return False
        if re.match(r"^Group\s*ID\s*[:：]", text, re.IGNORECASE):
            return True
        if re.match(r"^\d{4,}\s+(?:Group\s*)?Name\s*[:：]", text, re.IGNORECASE):
            return True
        return bool(
            re.search(
                r"\s+(?:Avatar|Owner\s*ID|Admin\s*IDs?|Member\s*Count|Max\s*Member\s*Count)\s*[:：]",
                text,
                re.IGNORECASE,
            )
        )

    async def repair_dirty_group_names(self, *, dry_run: bool = True) -> dict[str, Any]:
        """Preview or atomically clean legacy stringified Group reprs across storage tables."""
        return await self._run_sync(self._repair_dirty_group_names_sync, dry_run)

    def _repair_dirty_group_names_sync(self, dry_run: bool = True) -> dict[str, Any]:
        like_clause = "(%s LIKE 'Group ID:%%' OR %s LIKE '%%Name:%%' OR %s LIKE '%%Avatar:%%')"
        samples: list[dict[str, str]] = []
        seen_samples: set[tuple[str, str]] = set()
        table_specs = (
            ("identities", "id", "display_name", "entity_kind='group'"),
            ("memories", "id", "object_name", "object_kind='group'"),
            ("relationship_edges", "id", "object_name", "object_kind='group'"),
        )
        plans: dict[str, list[tuple[str, str]]] = {t: [] for t, _, _, _ in table_specs}
        with self._lock:
            for table, pk_col, name_col, kind_filter in table_specs:
                cond = like_clause % (name_col, name_col, name_col)
                rows = self._conn.execute(
                    f"SELECT {pk_col} AS pk, {name_col} AS raw_name FROM {table} "
                    f"WHERE {kind_filter} AND {name_col}!='' AND {cond}"
                ).fetchall()
                for row in rows:
                    raw_name = str(row["raw_name"] or "")
                    if not self._looks_like_dirty_group_repr(raw_name):
                        continue
                    cleaned = self._clean_window_display_name(raw_name)
                    if not cleaned or cleaned == raw_name:
                        continue
                    plans[table].append((cleaned, str(row["pk"])))
                    pair_key = (raw_name, cleaned)
                    if pair_key not in seen_samples and len(samples) < 20:
                        seen_samples.add(pair_key)
                        samples.append({"before": raw_name, "after": cleaned, "table": table})

            counts = {table: len(items) for table, items in plans.items()}
            total = sum(counts.values())
            if dry_run or total == 0:
                return {
                    "dry_run": bool(dry_run),
                    "applied": False,
                    "total_candidates": total,
                    "by_table": counts,
                    "samples": samples,
                }

            now = utc_now()
            with self._transaction_sync():
                for table, pk_col, name_col, _ in table_specs:
                    updates = plans[table]
                    if not updates:
                        continue
                    self._conn.executemany(
                        f"UPDATE {table} SET {name_col}=?, updated_at=? WHERE {pk_col}=?",
                        [(cleaned, now, pk) for cleaned, pk in updates],
                    )
            with self._buckets_cache_lock:
                self._buckets_cache.clear()
        return {
            "dry_run": False,
            "applied": True,
            "total_candidates": total,
            "updated_total": total,
            "by_table": counts,
            "samples": samples,
        }
