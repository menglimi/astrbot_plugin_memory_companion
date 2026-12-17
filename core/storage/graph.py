"""Knowledge graph nodes, edges, multi-hop paths, dynamic relation normalization, scoped subgraphs, and scrubbing."""
from __future__ import annotations
import re
import sqlite3
import time
from typing import Any
from ..models import clean_text, json_dumps, json_loads, stable_fingerprint, utc_now
from ..scope_envelope import (
    ScopeEnvelope,
    is_active_validity,
    normalize_owner_bot_id,
    normalize_persona_id,
    normalize_scope,
    normalize_visibility,
)
from ..sensitive_data import redact_sensitive_text, redact_sensitive_value
from .common import (
    SQLITE_IN_CHUNK_SIZE,
    _CANONICAL_ROUTES_TO,
    _DYNAMIC_ROUTES_TO_RE,
    _chunk_sequence,
    _merge_association_tags,
    normalize_knowledge_relation_type,
)


class StoreGraphMixin:
    """Knowledge graph nodes, edges, multi-hop paths, dynamic relation normalization, scoped subgraphs, and scrubbing."""

    async def upsert_knowledge_node(
        self,
        *,
        node_type: str,
        label: str,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        confidence: float = 0.6,
        metadata: dict[str, Any] | None = None,
        owner_bot_id: str = "",
        persona_id: str = "",
        visibility: str = "",
    ) -> str:
        return await self._run_sync(
            self._upsert_knowledge_node_sync,
            node_type,
            label,
            scope,
            session_id,
            group_id,
            confidence,
            metadata or {},
            owner_bot_id,
            persona_id,
            visibility,
        )

    def _upsert_knowledge_node_in_tx_sync(
        self,
        node_type: str,
        label: str,
        scope: str,
        session_id: str,
        group_id: str,
        confidence: float,
        metadata: dict[str, Any],
        owner_bot_id: str = "",
        persona_id: str = "",
        visibility: str = "",
        *,
        now: str,
    ) -> str:
        node_type = clean_text(node_type, 40)
        label = clean_text(redact_sensitive_text(label), 160)
        metadata = redact_sensitive_value(metadata)
        scope = normalize_scope(scope)
        session_id = clean_text(session_id, 200)
        group_id = clean_text(group_id, 120)
        owner_bot_id = normalize_owner_bot_id(owner_bot_id)
        persona_id = normalize_persona_id(persona_id)
        visibility = normalize_visibility(visibility)
        if not visibility:
            if scope == "private":
                visibility = "private_pair"
            elif scope == "group":
                visibility = "group_public"
        if not node_type or not label:
            return ""
        node_key = stable_fingerprint(node_type, label.lower())
        node_id = "kg_node_" + stable_fingerprint(node_type, node_key, scope, session_id)[:16]
        self._conn.execute(
            """
            INSERT INTO knowledge_nodes(
                id, node_type, node_key, label, scope, session_id, group_id,
                owner_bot_id, persona_id, visibility,
                confidence, metadata, created_at, updated_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(node_type, node_key, scope, session_id) DO UPDATE SET
                label=excluded.label,
                group_id=CASE WHEN excluded.group_id!='' THEN excluded.group_id ELSE knowledge_nodes.group_id END,
                owner_bot_id=CASE
                    WHEN knowledge_nodes.owner_bot_id = excluded.owner_bot_id THEN excluded.owner_bot_id
                    WHEN knowledge_nodes.owner_bot_id = '' THEN excluded.owner_bot_id
                    WHEN excluded.owner_bot_id = '' THEN knowledge_nodes.owner_bot_id
                    ELSE ''
                END,
                persona_id=CASE
                    WHEN knowledge_nodes.persona_id = excluded.persona_id THEN excluded.persona_id
                    WHEN knowledge_nodes.persona_id = '' THEN excluded.persona_id
                    WHEN excluded.persona_id = '' THEN knowledge_nodes.persona_id
                    ELSE ''
                END,
                visibility=CASE
                    WHEN knowledge_nodes.visibility = 'private_pair' OR excluded.visibility = 'private_pair' THEN 'private_pair'
                    WHEN excluded.visibility != '' THEN excluded.visibility
                    ELSE knowledge_nodes.visibility
                END,
                confidence=max(knowledge_nodes.confidence, excluded.confidence),
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
            """,
            (
                node_id,
                node_type,
                node_key,
                label,
                scope,
                session_id,
                group_id,
                owner_bot_id,
                persona_id,
                visibility,
                max(0.0, min(1.0, float(confidence or 0.0))),
                json_dumps(metadata),
                now,
                now,
            ),
        )
        row = self._conn.execute(
            """
            SELECT id FROM knowledge_nodes
            WHERE node_type=? AND node_key=? AND scope=? AND session_id=?
            """,
            (node_type, node_key, scope, session_id),
        ).fetchone()
        return str(row["id"] if row else node_id)

    def _upsert_knowledge_node_sync(
        self,
        node_type: str,
        label: str,
        scope: str,
        session_id: str,
        group_id: str,
        confidence: float,
        metadata: dict[str, Any],
        owner_bot_id: str = "",
        persona_id: str = "",
        visibility: str = "",
    ) -> str:
        now = utc_now()
        with self._lock, self._transaction_sync():
            return self._upsert_knowledge_node_in_tx_sync(
                node_type,
                label,
                scope,
                session_id,
                group_id,
                confidence,
                metadata,
                owner_bot_id,
                persona_id,
                visibility,
                now=now,
            )

    def _upsert_knowledge_edge_in_tx_sync(
        self,
        source_node_id: str,
        target_node_id: str,
        relation_type: str,
        scope: str,
        session_id: str,
        group_id: str,
        source_memory_id: str,
        evidence: str,
        confidence: float,
        review_status: str,
        metadata: dict[str, Any],
        owner_bot_id: str = "",
        persona_id: str = "",
        visibility: str = "",
        *,
        now: str,
    ) -> str:
        source_node_id = clean_text(source_node_id, 120)
        target_node_id = clean_text(target_node_id, 120)
        raw_relation = clean_text(relation_type, 60)
        relation_match = _DYNAMIC_ROUTES_TO_RE.match(raw_relation) if raw_relation else None
        relation_type = relation_match.group(1).lower() if relation_match else raw_relation
        source_memory_id = clean_text(source_memory_id, 120)
        scope_clean = normalize_scope(scope)
        session_clean = clean_text(session_id, 200)
        group_clean = clean_text(group_id, 120)
        owner_clean = normalize_owner_bot_id(owner_bot_id)
        persona_clean = normalize_persona_id(persona_id)
        vis_clean = normalize_visibility(visibility)
        if not vis_clean:
            if scope_clean == "private":
                vis_clean = "private_pair"
            elif scope_clean == "group":
                vis_clean = "group_public"
        evidence = redact_sensitive_text(evidence)
        metadata = redact_sensitive_value(dict(metadata) if isinstance(metadata, dict) else {})
        if relation_match and isinstance(metadata, dict) and not metadata.get("association_fingerprint"):
            metadata["association_fingerprint"] = relation_match.group(2).lower()
        if not source_node_id or not target_node_id or not relation_type:
            return ""
        edge_id = "kg_edge_" + stable_fingerprint(source_node_id, target_node_id, relation_type, source_memory_id)[:16]
        if relation_type in _CANONICAL_ROUTES_TO:
            previous = self._conn.execute(
                "SELECT id, metadata FROM knowledge_edges WHERE source_node_id=? AND target_node_id=? "
                "AND relation_type=? AND source_memory_id=?",
                (source_node_id, target_node_id, relation_type, source_memory_id),
            ).fetchone()
            if previous:
                edge_id = previous["id"]
                previous_metadata = json_loads(previous["metadata"], {})
                if isinstance(previous_metadata, dict):
                    _merge_association_tags(metadata, previous_metadata)
        self._conn.execute(
            """
            INSERT INTO knowledge_edges(
                id, source_node_id, target_node_id, relation_type, scope, session_id,
                group_id, owner_bot_id, persona_id, visibility,
                source_memory_id, evidence, confidence, review_status,
                metadata, created_at, updated_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_node_id, target_node_id, relation_type, source_memory_id) DO UPDATE SET
                scope=CASE WHEN excluded.scope!='' THEN excluded.scope ELSE knowledge_edges.scope END,
                session_id=CASE WHEN excluded.session_id!='' THEN excluded.session_id ELSE knowledge_edges.session_id END,
                group_id=CASE WHEN excluded.group_id!='' THEN excluded.group_id ELSE knowledge_edges.group_id END,
                owner_bot_id=CASE WHEN excluded.owner_bot_id!='' THEN excluded.owner_bot_id ELSE knowledge_edges.owner_bot_id END,
                persona_id=CASE WHEN excluded.persona_id!='' THEN excluded.persona_id ELSE knowledge_edges.persona_id END,
                visibility=CASE
                    WHEN knowledge_edges.visibility = 'private_pair' OR excluded.visibility = 'private_pair' THEN 'private_pair'
                    WHEN excluded.visibility != '' THEN excluded.visibility
                    ELSE knowledge_edges.visibility
                END,
                evidence=excluded.evidence,
                confidence=max(knowledge_edges.confidence, excluded.confidence),
                review_status=excluded.review_status,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
            """,
            (
                edge_id,
                source_node_id,
                target_node_id,
                relation_type,
                scope_clean,
                session_clean,
                group_clean,
                owner_clean,
                persona_clean,
                vis_clean,
                source_memory_id,
                clean_text(evidence, 1000),
                max(0.0, min(1.0, float(confidence or 0.0))),
                clean_text(review_status, 40),
                json_dumps(metadata),
                now,
                now,
            ),
        )
        return edge_id

    def _mark_memory_kg_indexed_in_tx_sync(
        self,
        memory_id: str,
        kg_indexed_version: str,
        *,
        now: str,
    ) -> bool:
        memory_id = clean_text(memory_id, 120)
        version = clean_text(kg_indexed_version, 64)
        if not memory_id or not version:
            return False
        row = self._conn.execute(
            "SELECT metadata FROM memories WHERE id=?",
            (memory_id,),
        ).fetchone()
        if row is None:
            return False
        metadata = json_loads(row["metadata"], {})
        if not isinstance(metadata, dict):
            metadata = {}
        metadata["kg_indexed_version"] = version
        metadata["kg_indexed_at"] = now
        self._conn.execute(
            "UPDATE memories SET metadata=? WHERE id=?",
            (json_dumps(metadata), memory_id),
        )
        return True

    async def mark_memory_kg_indexed(self, memory_id: str, kg_indexed_version: str) -> bool:
        return await self._run_sync(
            self._mark_memory_kg_indexed_sync, memory_id, kg_indexed_version
        )

    def _mark_memory_kg_indexed_sync(self, memory_id: str, kg_indexed_version: str) -> bool:
        now = utc_now()
        with self._lock, self._transaction_sync():
            return self._mark_memory_kg_indexed_in_tx_sync(
                memory_id, kg_indexed_version, now=now
            )

    async def upsert_knowledge_graph_batch(
        self,
        *,
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        mark_summary_memory_id: str = "",
        kg_indexed_version: str = "",
    ) -> dict[str, Any]:
        """Atomically upsert a batch of KG nodes, edges, and summary watermark in 1 transaction."""
        return await self._run_sync(
            self._upsert_knowledge_graph_batch_sync,
            nodes,
            edges,
            mark_summary_memory_id,
            kg_indexed_version,
        )

    def _upsert_knowledge_graph_batch_sync(
        self,
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        mark_summary_memory_id: str = "",
        kg_indexed_version: str = "",
    ) -> dict[str, Any]:
        now = utc_now()
        resolved_refs: dict[str, str] = {}
        nodes_written = 0
        edges_written = 0
        with self._lock, self._transaction_sync():
            for item in nodes or []:
                if not isinstance(item, dict):
                    continue
                node_id = self._upsert_knowledge_node_in_tx_sync(
                    str(item.get("node_type") or ""),
                    str(item.get("label") or ""),
                    str(item.get("scope") or ""),
                    str(item.get("session_id") or ""),
                    str(item.get("group_id") or ""),
                    float(item.get("confidence", 0.6) or 0.6),
                    item.get("metadata") if isinstance(item.get("metadata"), dict) else {},
                    str(item.get("owner_bot_id") or ""),
                    str(item.get("persona_id") or ""),
                    str(item.get("visibility") or ""),
                    now=now,
                )
                if node_id:
                    nodes_written += 1
                    ref = clean_text(item.get("ref"), 80)
                    if ref:
                        resolved_refs[ref] = node_id
            for edge in edges or []:
                if not isinstance(edge, dict):
                    continue
                src_ref = clean_text(edge.get("source_ref"), 80)
                dst_ref = clean_text(edge.get("target_ref"), 80)
                src_id = resolved_refs.get(src_ref, "") or clean_text(edge.get("source_node_id"), 120)
                dst_id = resolved_refs.get(dst_ref, "") or clean_text(edge.get("target_node_id"), 120)
                if not src_id or not dst_id:
                    continue
                edge_id = self._upsert_knowledge_edge_in_tx_sync(
                    src_id,
                    dst_id,
                    str(edge.get("relation_type") or ""),
                    str(edge.get("scope") or ""),
                    str(edge.get("session_id") or ""),
                    str(edge.get("group_id") or ""),
                    str(edge.get("source_memory_id") or ""),
                    str(edge.get("evidence") or ""),
                    float(edge.get("confidence", 0.6) or 0.6),
                    str(edge.get("review_status") or "auto"),
                    edge.get("metadata") if isinstance(edge.get("metadata"), dict) else {},
                    str(edge.get("owner_bot_id") or ""),
                    str(edge.get("persona_id") or ""),
                    str(edge.get("visibility") or ""),
                    now=now,
                )
                if edge_id:
                    edges_written += 1
            marked = False
            if mark_summary_memory_id and kg_indexed_version:
                marked = self._mark_memory_kg_indexed_in_tx_sync(
                    mark_summary_memory_id, kg_indexed_version, now=now
                )
        return {
            "nodes_written": nodes_written,
            "edges_written": edges_written,
            "marked": marked,
            "node_ids": resolved_refs,
        }

    async def upsert_knowledge_edge(
        self,
        *,
        source_node_id: str,
        target_node_id: str,
        relation_type: str,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        source_memory_id: str = "",
        evidence: str = "",
        confidence: float = 0.6,
        review_status: str = "auto",
        metadata: dict[str, Any] | None = None,
        owner_bot_id: str = "",
        persona_id: str = "",
        visibility: str = "",
    ) -> str:
        return await self._run_sync(
            self._upsert_knowledge_edge_sync,
            source_node_id,
            target_node_id,
            relation_type,
            scope,
            session_id,
            group_id,
            source_memory_id,
            evidence,
            confidence,
            review_status,
            metadata or {},
            owner_bot_id,
            persona_id,
            visibility,
        )

    def _upsert_knowledge_edge_sync(
        self,
        source_node_id: str,
        target_node_id: str,
        relation_type: str,
        scope: str,
        session_id: str,
        group_id: str,
        source_memory_id: str,
        evidence: str,
        confidence: float,
        review_status: str,
        metadata: dict[str, Any],
        owner_bot_id: str = "",
        persona_id: str = "",
        visibility: str = "",
    ) -> str:
        now = utc_now()
        with self._lock, self._transaction_sync():
            return self._upsert_knowledge_edge_in_tx_sync(
                source_node_id,
                target_node_id,
                relation_type,
                scope,
                session_id,
                group_id,
                source_memory_id,
                evidence,
                confidence,
                review_status,
                metadata,
                owner_bot_id,
                persona_id,
                visibility,
                now=now,
            )

    async def list_knowledge_edges(
        self,
        limit: int = 50,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        node: str = "",
    ) -> list[dict[str, Any]]:
        return await self._run_sync(
            self._list_knowledge_edges_sync,
            limit,
            scope,
            session_id,
            group_id,
            node,
        )

    def _list_knowledge_edges_sync(
        self,
        limit: int,
        scope: str,
        session_id: str,
        group_id: str,
        node: str,
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "1=1"
        if scope:
            where += " AND e.scope=?"
            params.append(clean_text(scope, 40))
        if session_id:
            where += " AND e.session_id=?"
            params.append(clean_text(session_id, 200))
        if group_id:
            where += " AND e.group_id=?"
            params.append(clean_text(group_id, 120))
        node = clean_text(node, 160)
        if node:
            where += " AND (s.label LIKE ? ESCAPE '\\' OR t.label LIKE ? ESCAPE '\\')"
            like = self._like_pattern(node)
            params.extend([like, like])
        with self._read_conn_sync() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    e.*,
                    s.node_type AS source_type,
                    s.label AS source_label,
                    t.node_type AS target_type,
                    t.label AS target_label
                FROM knowledge_edges e
                LEFT JOIN knowledge_nodes s ON s.id=e.source_node_id
                LEFT JOIN knowledge_nodes t ON t.id=e.target_node_id
                WHERE {where}
                ORDER BY e.updated_at DESC
                LIMIT ?
                """,
                params + [max(1, int(limit))],
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["relation_type"] = normalize_knowledge_relation_type(item.get("relation_type"))
            results.append(item)
        return results

    async def query_knowledge_paths(
        self,
        terms: list[str],
        *,
        tag: str = "",
        node_type: str = "",
        memory_ids: list[str] | None = None,
        limit: int = 80,
        session_id: str = "",
        scope: str = "",
        group_id: str = "",
        user_id: str = "",
    ) -> list[dict[str, Any]]:
        """Return bounded one-hop graph paths for active memory reconstruction.

        This storage query intentionally does not decide visibility. Callers must
        resolve ``source_memory_id`` values to memories and apply the current ACL
        before exposing any returned evidence.
        """
        return await self._run_sync(
            self._query_knowledge_paths_sync,
            terms,
            tag,
            node_type,
            memory_ids,
            limit,
            session_id,
            scope,
            group_id,
            user_id,
        )

    def _query_knowledge_paths_sync(
        self,
        terms: list[str],
        tag: str,
        node_type: str,
        memory_ids: list[str] | None,
        limit: int,
        session_id: str,
        scope: str,
        group_id: str,
        user_id: str,
    ) -> list[dict[str, Any]]:
        # Keep placeholder counts comfortably below SQLite's common variable
        # limit. Repeated tool calls provide traversal depth at the service layer.
        cleaned_terms: list[str] = []
        raw_terms = terms if isinstance(terms, list) else []
        for raw_term in raw_terms:
            term = clean_text(raw_term, 160).lower()
            if term and term not in cleaned_terms:
                cleaned_terms.append(term)
            if len(cleaned_terms) >= 32:
                break

        cleaned_memory_ids: list[str] = []
        raw_memory_ids = memory_ids if isinstance(memory_ids, list) else []
        for raw_memory_id in raw_memory_ids:
            memory_id = clean_text(raw_memory_id, 120)
            if memory_id and memory_id not in cleaned_memory_ids:
                cleaned_memory_ids.append(memory_id)
            if len(cleaned_memory_ids) >= 256:
                break

        tag = clean_text(tag, 80).lower()
        node_type = clean_text(node_type, 40).lower()
        session_id = clean_text(session_id, 200)
        scope = clean_text(scope, 40).lower()
        group_id = clean_text(group_id, 120)
        user_id = clean_text(user_id, 160)
        if not cleaned_terms and not tag and not node_type and not cleaned_memory_ids:
            return []

        def literal_like(value: str) -> str:
            escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            return f"%{escaped}%"

        clauses: list[str] = []
        params: list[Any] = []
        if cleaned_terms:
            term_clauses: list[str] = []
            for term in cleaned_terms:
                term_clauses.append(
                    "(lower(s.label) LIKE ? ESCAPE '\\' OR lower(t.label) LIKE ? ESCAPE '\\')"
                )
                pattern = literal_like(term)
                params.extend([pattern, pattern])
            clauses.append("(" + " OR ".join(term_clauses) + ")")
        if tag:
            tag_pattern = literal_like(tag)
            clauses.append(
                """
                (
                    lower(
                        CASE
                            WHEN json_valid(e.metadata)
                            THEN coalesce(CAST(json_extract(e.metadata, '$.associative_tag') AS TEXT), '')
                            ELSE ''
                        END
                    ) LIKE ? ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1 FROM json_each(
                            CASE WHEN json_valid(e.metadata) THEN e.metadata ELSE '{}' END,
                            '$.extra_associative_tags'
                        ) AS extra_tag
                        WHERE extra_tag.type = 'text' AND lower(extra_tag.value) LIKE ? ESCAPE '\\'
                    )
                    OR (lower(s.node_type)='tag' AND lower(s.label) LIKE ? ESCAPE '\\')
                    OR (lower(t.node_type)='tag' AND lower(t.label) LIKE ? ESCAPE '\\')
                )
                """
            )
            params.extend([tag_pattern, tag_pattern, tag_pattern, tag_pattern])
        if node_type:
            clauses.append("(lower(s.node_type)=? OR lower(t.node_type)=?)")
            params.extend([node_type, node_type])
        if cleaned_memory_ids:
            placeholders = ",".join("?" for _ in cleaned_memory_ids)
            clauses.append(f"e.source_memory_id IN ({placeholders})")
            params.extend(cleaned_memory_ids)

        try:
            bounded_limit = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            bounded_limit = 80

        # Prefer paths that are likely to survive the service-layer visibility
        # check. This keeps a dense, unrelated user's graph from consuming the
        # bounded scan budget before current-session evidence is considered.
        priority_cases: list[str] = []
        priority_params: list[Any] = []
        if session_id:
            priority_cases.append("WHEN e.session_id=? THEN 0")
            priority_params.append(session_id)
        if user_id:
            priority_cases.append("WHEN (m.subject_id=? OR m.object_id=?) THEN 1")
            priority_params.extend([user_id, user_id])
        if group_id:
            priority_cases.append("WHEN e.group_id=? THEN 2")
            priority_params.append(group_id)
        if scope:
            priority_cases.append("WHEN lower(e.scope)=? THEN 3")
            priority_params.append(scope)
        priority_order = (
            "CASE " + " ".join(priority_cases) + " ELSE 4 END, "
            if priority_cases
            else ""
        )
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT
                    e.id AS edge_id,
                    e.source_memory_id,
                    e.source_node_id,
                    s.node_type AS source_type,
                    s.node_key AS source_key,
                    s.label AS source_label,
                    s.metadata AS source_metadata,
                    e.target_node_id,
                    t.node_type AS target_type,
                    t.node_key AS target_key,
                    t.label AS target_label,
                    t.metadata AS target_metadata,
                    e.relation_type,
                    e.evidence,
                    e.confidence,
                    e.review_status,
                    e.scope,
                    e.session_id,
                    e.group_id,
                    e.metadata AS edge_metadata,
                    e.created_at,
                    e.updated_at
                FROM knowledge_edges e
                JOIN knowledge_nodes s ON s.id=e.source_node_id
                JOIN knowledge_nodes t ON t.id=e.target_node_id
                LEFT JOIN memories m ON m.id=e.source_memory_id
                WHERE {' AND '.join(clauses)}
                ORDER BY {priority_order}e.confidence DESC, e.updated_at DESC, e.id ASC
                LIMIT ?
                """,
                params + priority_params + [bounded_limit],
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["relation_type"] = normalize_knowledge_relation_type(item.get("relation_type"))
            for key in ("source_metadata", "target_metadata", "edge_metadata"):
                parsed = json_loads(item.get(key), {})
                item[key] = parsed if isinstance(parsed, dict) else {}
            results.append(item)
        return results

    async def normalize_dynamic_knowledge_relations(
        self,
        *,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, int]:
        """Migrate legacy ``routes_to_{fact,topic,memory}_<hex>`` edges to canonical relation names."""
        return await self._run_sync(
            self._normalize_dynamic_knowledge_relations_sync,
            batch_size,
            max_rows,
        )

    def _normalize_dynamic_knowledge_relations_sync(
        self,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, int]:
        safe_batch = max(16, min(2000, int(batch_size or 500)))
        if max_rows is None:
            unlimited = True
            limit_rows = 0
        else:
            parsed = int(max_rows)
            unlimited = parsed < 0
            limit_rows = max(0, parsed)
        scanned = 0
        normalized = 0
        merged = 0
        skipped = 0
        if not unlimited and limit_rows == 0:
            return {"scanned": 0, "normalized": 0, "merged": 0, "skipped": 0}
        last_rowid = 0
        while unlimited or scanned < limit_rows:
            take = safe_batch if unlimited else min(safe_batch, limit_rows - scanned)
            if take <= 0:
                break
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT rowid AS _rid, id, source_node_id, target_node_id, relation_type,
                           source_memory_id, confidence, evidence, metadata, updated_at
                    FROM knowledge_edges
                    WHERE rowid > ?
                      AND (
                          relation_type LIKE 'routes!_to!_fact!_%' ESCAPE '!'
                          OR relation_type LIKE 'routes!_to!_topic!_%' ESCAPE '!'
                          OR relation_type LIKE 'routes!_to!_memory!_%' ESCAPE '!'
                      )
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    (last_rowid, take),
                ).fetchall()
            if not rows:
                break
            last_rowid = int(rows[-1]["_rid"])
            scanned += len(rows)
            pending: list[tuple[Any, str, str]] = []
            for row in rows:
                raw_rel = clean_text(row["relation_type"], 60)
                match = _DYNAMIC_ROUTES_TO_RE.match(raw_rel) if raw_rel else None
                if not match:
                    skipped += 1
                    continue
                pending.append((row, match.group(1).lower(), match.group(2).lower()))
            if pending:
                with self._lock, self._transaction_sync():
                    for row, canonical_rel, suffix in pending:
                        edge_id = clean_text(row["id"], 120)
                        row = self._conn.execute(
                            "SELECT * FROM knowledge_edges WHERE id=? AND relation_type=?",
                            (edge_id, row["relation_type"]),
                        ).fetchone()
                        if row is None:
                            skipped += 1
                            continue
                        src = clean_text(row["source_node_id"], 120)
                        dst = clean_text(row["target_node_id"], 120)
                        mem_id = clean_text(row["source_memory_id"], 120)
                        existing = self._conn.execute(
                            """
                            SELECT id, confidence, metadata
                            FROM knowledge_edges
                            WHERE source_node_id=? AND target_node_id=?
                              AND relation_type=? AND source_memory_id=? AND id!=?
                            LIMIT 1
                            """,
                            (src, dst, canonical_rel, mem_id, edge_id),
                        ).fetchone()
                        if existing is not None:
                            keep_meta = json_loads(existing["metadata"], {})
                            if not isinstance(keep_meta, dict):
                                keep_meta = {}
                            old_meta = json_loads(row["metadata"], {})
                            if not isinstance(old_meta, dict):
                                old_meta = {}
                            _merge_association_tags(keep_meta, old_meta)
                            merged_conf = max(
                                float(existing["confidence"] or 0.0),
                                float(row["confidence"] or 0.0),
                            )
                            self._conn.execute(
                                "UPDATE knowledge_edges SET confidence=?, metadata=?, updated_at=? WHERE id=?",
                                (merged_conf, json_dumps(keep_meta), utc_now(), existing["id"]),
                            )
                            self._conn.execute("DELETE FROM knowledge_edges WHERE id=?", (edge_id,))
                            merged += 1
                        else:
                            meta = json_loads(row["metadata"], {})
                            if not isinstance(meta, dict):
                                meta = {}
                            if not meta.get("association_fingerprint"):
                                meta["association_fingerprint"] = suffix
                            self._conn.execute(
                                "UPDATE knowledge_edges SET relation_type=?, metadata=? WHERE id=?",
                                (canonical_rel, json_dumps(meta), edge_id),
                            )
                            normalized += 1
            if len(rows) < take:
                break
            time.sleep(0)
        return {
            "scanned": scanned,
            "normalized": normalized,
            "merged": merged,
            "skipped": skipped,
        }

    async def prune_archived_knowledge_edges(
        self,
        *,
        max_edges: int = 2000,
        prune_orphan_nodes: bool = True,
    ) -> dict[str, int]:
        """Remove cold knowledge edges referencing archived or deleted memories, plus orphaned nodes."""
        return await self._run_sync(
            self._prune_archived_knowledge_edges_sync,
            max_edges,
            prune_orphan_nodes,
        )

    def _prune_archived_knowledge_edges_sync(
        self,
        max_edges: int = 2000,
        prune_orphan_nodes: bool = True,
    ) -> dict[str, int]:
        safe_limit = max(0, int(max_edges or 0))
        if safe_limit == 0:
            return {"deleted_edges": 0, "deleted_nodes": 0}
        with self._lock, self._transaction_sync():
            rows = self._conn.execute(
                """
                SELECT e.id, e.source_node_id, e.target_node_id
                FROM knowledge_edges e
                LEFT JOIN memories m ON m.id = e.source_memory_id
                WHERE e.source_memory_id != ''
                  AND (m.id IS NULL OR m.lifecycle = 'archived' OR COALESCE(m.validity_status, 'active') != 'active')
                ORDER BY e.updated_at ASC, e.id ASC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            edge_ids = [clean_text(r["id"], 120) for r in rows if clean_text(r["id"], 120)]
            candidate_nodes: set[str] = set()
            for r in rows:
                for nid in (r["source_node_id"], r["target_node_id"]):
                    cleaned = clean_text(nid, 120)
                    if cleaned:
                        candidate_nodes.add(cleaned)
            deleted_edges = 0
            for chunk in _chunk_sequence(edge_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                deleted_edges += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_edges WHERE id IN ({placeholders})",
                        chunk,
                    ).rowcount or 0
                )
            deleted_nodes = (
                self._delete_orphan_knowledge_nodes_sync(candidate_nodes)
                if prune_orphan_nodes and candidate_nodes
                else 0
            )
            if prune_orphan_nodes:
                try:
                    owned_rows = self._conn.execute(
                        """
                        SELECT n.id
                        FROM knowledge_nodes n
                        LEFT JOIN memories m ON m.id = json_extract(n.metadata, '$.memory_id')
                        WHERE json_valid(n.metadata)
                          AND json_extract(n.metadata, '$.memory_id') IS NOT NULL
                          AND json_extract(n.metadata, '$.memory_id') != ''
                          AND (m.id IS NULL OR m.lifecycle = 'archived' OR COALESCE(m.validity_status, 'active') != 'active')
                        ORDER BY n.updated_at ASC, n.id ASC
                        LIMIT ?
                        """,
                        (safe_limit,),
                    ).fetchall()
                    src_rows = self._conn.execute(
                        """
                        SELECT n.id
                        FROM knowledge_nodes n
                        LEFT JOIN memories m ON m.id = json_extract(n.metadata, '$.source_memory_id')
                        WHERE json_valid(n.metadata)
                          AND json_extract(n.metadata, '$.source_memory_id') IS NOT NULL
                          AND json_extract(n.metadata, '$.source_memory_id') != ''
                          AND (m.id IS NULL OR m.lifecycle = 'archived' OR COALESCE(m.validity_status, 'active') != 'active')
                        ORDER BY n.updated_at ASC, n.id ASC
                        LIMIT ?
                        """,
                        (safe_limit,),
                    ).fetchall()
                    extra_owned = list(dict.fromkeys(
                        clean_text(r["id"], 120) for r in owned_rows if clean_text(r["id"], 120)
                    ))
                    extra_owned_set = set(extra_owned)
                    extra_candidates: set[str] = {
                        clean_text(r["id"], 120)
                        for r in src_rows
                        if clean_text(r["id"], 120) and clean_text(r["id"], 120) not in extra_owned_set
                    }
                    if extra_owned:
                        for chunk in _chunk_sequence(extra_owned, SQLITE_IN_CHUNK_SIZE):
                            placeholders = ",".join("?" for _ in chunk)
                            for erow in self._conn.execute(
                                f"SELECT source_node_id, target_node_id FROM knowledge_edges "
                                f"WHERE source_node_id IN ({placeholders}) OR target_node_id IN ({placeholders})",
                                [*chunk, *chunk],
                            ).fetchall():
                                for nb in (erow["source_node_id"], erow["target_node_id"]):
                                    nb_id = clean_text(nb, 120)
                                    if nb_id and nb_id not in extra_owned_set:
                                        extra_candidates.add(nb_id)
                            deleted_edges += int(
                                self._conn.execute(
                                    f"DELETE FROM knowledge_edges WHERE source_node_id IN ({placeholders}) OR target_node_id IN ({placeholders})",
                                    [*chunk, *chunk],
                                ).rowcount or 0
                            )
                            deleted_nodes += int(
                                self._conn.execute(
                                    f"DELETE FROM knowledge_nodes WHERE id IN ({placeholders})",
                                    chunk,
                                ).rowcount or 0
                            )
                    if extra_candidates:
                        deleted_nodes += self._delete_orphan_knowledge_nodes_sync(extra_candidates)
                        for chunk in _chunk_sequence(sorted(extra_candidates), SQLITE_IN_CHUNK_SIZE):
                            placeholders = ",".join("?" for _ in chunk)
                            self._conn.execute(
                                f"""
                                UPDATE knowledge_nodes
                                SET metadata = json_remove(metadata, '$.source_memory_id')
                                WHERE id IN ({placeholders}) AND json_valid(metadata)
                                """,
                                chunk,
                            )
                except sqlite3.OperationalError:
                    pass
        return {"deleted_edges": deleted_edges, "deleted_nodes": deleted_nodes}

    async def related_knowledge_terms(
        self,
        terms: list[str],
        *,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        user_id: str = "",
        strict_session_only: bool = False,
        allow_group_public_in_private: bool = False,
        envelope: ScopeEnvelope | None = None,
        limit: int = 12,
    ) -> list[str]:
        return await self._run_sync(
            self._related_knowledge_terms_sync,
            terms,
            scope,
            session_id,
            group_id,
            limit,
            owner_bot_id,
            persona_id,
            user_id,
            strict_session_only,
            allow_group_public_in_private,
            envelope,
        )

    @staticmethod
    def _knowledge_entity_sql_filter(
        alias: str,
        env: ScopeEnvelope,
        *,
        allow_group_public_in_private: bool = False,
        allow_shared_seed: bool = False,
    ) -> tuple[str, list[Any]]:
        if env.has_attribution_conflict:
            return " AND 1 = 0", []
        pure_unscoped_sql = (
            f"({alias}.scope = '' AND {alias}.visibility = '' AND {alias}.owner_bot_id = '' "
            f"AND {alias}.persona_id = '' AND {alias}.group_id = '' AND {alias}.session_id = '')"
        )
        clauses: list[str] = [f"COALESCE({alias}.visibility, '') != 'internal'"]
        params: list[Any] = []
        if env.is_group:
            if not env.group_id or not env.owner_bot_id:
                if allow_shared_seed and not (env.strict_session_only and not env.session_id):
                    return f" AND {pure_unscoped_sql}", []
                return " AND 1 = 0", []
            scoped_parts: list[str] = [
                f"{alias}.owner_bot_id = ?",
                f"{alias}.persona_id = ?",
                (
                    f"(({alias}.scope = 'group' AND {alias}.group_id = ? "
                    f"AND lower(COALESCE({alias}.visibility, '')) IN ('group_public', 'shareable')) "
                    f"OR (lower(COALESCE({alias}.visibility, '')) = 'shareable' "
                    f"AND ({alias}.scope != 'group' OR {alias}.group_id = ?)))"
                ),
            ]
            scoped_params: list[Any] = [env.owner_bot_id, env.persona_id, env.group_id, env.group_id]
            if env.strict_session_only:
                if not env.session_id:
                    return " AND 1 = 0", []
                scoped_parts.append(f"{alias}.session_id = ?")
                scoped_params.append(env.session_id)
            scoped_sql = "(" + " AND ".join(scoped_parts) + ")"
            if allow_shared_seed:
                clauses.append(f"({scoped_sql} OR {pure_unscoped_sql})")
            else:
                clauses.append(scoped_sql)
            params.extend(scoped_params)
        elif env.is_private:
            if not env.owner_bot_id:
                if allow_shared_seed and not (env.strict_session_only and not env.session_id):
                    return f" AND {pure_unscoped_sql}", []
                return " AND 1 = 0", []
            if env.strict_session_only and not env.session_id:
                return " AND 1 = 0", []
            vis_branches: list[str] = [
                f"lower(COALESCE({alias}.visibility, '')) IN ('shareable', 'bot_self')"
            ]
            scoped_params = [env.owner_bot_id, env.persona_id]
            if env.session_id:
                vis_branches.append(
                    f"({alias}.scope = 'private' AND lower(COALESCE({alias}.visibility, '')) = 'private_pair' "
                    f"AND {alias}.session_id = ?)"
                )
                scoped_params.append(env.session_id)
            if allow_group_public_in_private:
                vis_branches.append(
                    f"({alias}.scope = 'group' AND {alias}.group_id != '' "
                    f"AND lower(COALESCE({alias}.visibility, '')) = 'group_public')"
                )
            scoped_parts = [
                f"{alias}.owner_bot_id = ?",
                f"{alias}.persona_id = ?",
                "(" + " OR ".join(vis_branches) + ")",
            ]
            if env.strict_session_only:
                scoped_parts.append(f"{alias}.session_id = ?")
                scoped_params.append(env.session_id)
            scoped_sql = "(" + " AND ".join(scoped_parts) + ")"
            if allow_shared_seed:
                clauses.append(f"({scoped_sql} OR {pure_unscoped_sql})")
            else:
                clauses.append(scoped_sql)
            params.extend(scoped_params)
        else:
            # Unscoped diagnostic caller: never expose private, internal, or bot/persona-owned rows.
            clauses.append(
                f"lower(COALESCE({alias}.scope, '')) != 'private' "
                f"AND lower(COALESCE({alias}.visibility, '')) NOT IN ('private_pair', 'internal') "
                f"AND {alias}.owner_bot_id = '' AND {alias}.persona_id = ''"
            )
            if env.session_id:
                clauses.append(f"({alias}.session_id = '' OR {alias}.session_id = ?)")
                params.append(env.session_id)
            if env.group_id:
                clauses.append(f"({alias}.group_id = '' OR {alias}.group_id = ?)")
                params.append(env.group_id)

        return " AND " + " AND ".join(clauses), params

    def _related_knowledge_terms_sync(
        self,
        terms: list[str],
        scope: str,
        session_id: str,
        group_id: str,
        limit: int,
        owner_bot_id: str = "",
        persona_id: str = "",
        user_id: str = "",
        strict_session_only: bool = False,
        allow_group_public_in_private: bool = False,
        envelope: ScopeEnvelope | None = None,
    ) -> list[str]:
        cleaned_terms = [clean_text(term, 80).lower() for term in terms if clean_text(term, 80)]
        if not cleaned_terms:
            return []
        env = envelope or ScopeEnvelope.from_fields(
            owner_bot_id=owner_bot_id,
            persona_id=persona_id,
            scope=scope,
            group_id=group_id,
            session_id=session_id,
            user_id=user_id,
            strict_session_only=strict_session_only,
        )
        if env.has_attribution_conflict:
            return []
        scope_filter, params = self._knowledge_entity_sql_filter(
            "n",
            env,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_shared_seed=True,
        )
        safe_limit = max(1, int(limit))
        trgm_query = ""
        cjk_fts_query = ""
        cjk_fts_terms: list[str] = []
        like_terms: list[str] = []
        trgm_terms: list[str] = []
        for term in cleaned_terms:
            has_cjk = bool(re.search(r"[\u4e00-\u9fff]", term))
            if has_cjk and self._knowledge_cjk_fts_enabled:
                clause = self._fts_term_clause(term)
                if clause:
                    cjk_fts_terms.append(term)
                    continue
            if self._knowledge_trgm_enabled and len(term) >= 3 and term.isalnum():
                trgm_terms.append(term)
            else:
                like_terms.append(term)
        if cjk_fts_terms:
            clauses = [c for c in (self._fts_term_clause(t) for t in cjk_fts_terms) if c]
            cjk_fts_query = " OR ".join(clauses)
        if trgm_terms:
            trgm_query = " OR ".join(self._quote_fts_term(term) for term in trgm_terms)
        branches: list[str] = []
        branch_params: list[Any] = []
        if cjk_fts_query:
            exact_guard = " OR ".join("instr(lower(n.label), lower(?)) > 0" for _ in cjk_fts_terms)
            branches.append(
                f"""
                SELECT id, label, scope, session_id, group_id, owner_bot_id, persona_id, visibility, metadata, updated_at FROM (
                    SELECT n.id, n.label, n.scope, n.session_id, n.group_id,
                           n.owner_bot_id, n.persona_id, n.visibility, n.metadata, n.updated_at
                    FROM knowledge_nodes n
                    WHERE n.rowid IN (
                        SELECT rowid FROM knowledge_label_cjk_fts WHERE knowledge_label_cjk_fts MATCH ?
                    ) AND ({exact_guard}) {scope_filter}
                    ORDER BY n.updated_at DESC
                    LIMIT ?
                )
                """
            )
            branch_params.extend([cjk_fts_query, *cjk_fts_terms, *params, safe_limit])
        if trgm_query:
            branches.append(
                f"""
                SELECT id, label, scope, session_id, group_id, owner_bot_id, persona_id, visibility, metadata, updated_at FROM (
                    SELECT n.id, n.label, n.scope, n.session_id, n.group_id,
                           n.owner_bot_id, n.persona_id, n.visibility, n.metadata, n.updated_at
                    FROM knowledge_nodes n
                    WHERE n.rowid IN (
                        SELECT rowid FROM knowledge_label_trgm WHERE knowledge_label_trgm MATCH ?
                    ) {scope_filter}
                    ORDER BY n.updated_at DESC
                    LIMIT ?
                )
                """
            )
            branch_params.extend([trgm_query, *params, safe_limit])
        if like_terms:
            like_sql = " OR ".join(["lower(n.label) LIKE ? ESCAPE '\\'" for _ in like_terms])
            branches.append(
                f"""
                SELECT id, label, scope, session_id, group_id, owner_bot_id, persona_id, visibility, metadata, updated_at FROM (
                    SELECT n.id, n.label, n.scope, n.session_id, n.group_id,
                           n.owner_bot_id, n.persona_id, n.visibility, n.metadata, n.updated_at
                    FROM knowledge_nodes n
                    WHERE ({like_sql}) {scope_filter}
                    ORDER BY n.updated_at DESC
                    LIMIT ?
                )
                """
            )
            branch_params.extend(self._like_pattern(term) for term in like_terms)
            branch_params.extend([*params, safe_limit])
        if not branches:
            return []
        edge_filter, edge_params = self._knowledge_entity_sql_filter(
            "e",
            env,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_shared_seed=False,
        )
        neighbor_filter, neighbor_params = self._knowledge_entity_sql_filter(
            "n",
            env,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_shared_seed=False,
        )
        with self._read_conn_sync() as conn:
            if len(branches) == 1:
                matched_raw = conn.execute(branches[0], branch_params).fetchall()
            else:
                union_sql = " UNION ".join(branches)
                matched_raw = conn.execute(
                    f"""
                    SELECT id, label, scope, session_id, group_id, owner_bot_id, persona_id, visibility, metadata
                    FROM ({union_sql})
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    [*branch_params, safe_limit],
                ).fetchall()
            seed_mem_ids: set[str] = set()
            seed_metas: list[dict[str, Any]] = []
            for row in matched_raw:
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict):
                    meta = {}
                seed_metas.append(meta)
                for key in ("memory_id", "source_memory_id"):
                    mid = clean_text(meta.get(key), 120)
                    if mid:
                        seed_mem_ids.add(mid)
            seed_mem_rows: dict[str, sqlite3.Row] = {}
            if seed_mem_ids:
                seed_list = sorted(seed_mem_ids)
                for offset in range(0, len(seed_list), SQLITE_IN_CHUNK_SIZE):
                    chunk = seed_list[offset : offset + SQLITE_IN_CHUNK_SIZE]
                    seed_ph = ",".join("?" for _ in chunk)
                    for mrow in conn.execute(
                        f"""
                        SELECT id, lifecycle, validity_status, valid_to, sensitivity,
                               visibility, scope, group_id, session_id, owner_bot_id, platform, metadata
                        FROM memories
                        WHERE id IN ({seed_ph})
                        """,
                        chunk,
                    ).fetchall():
                        seed_mem_rows[str(mrow["id"])] = mrow
            accepted_seed_ids: set[str] = set()
            fallback_seed_ids: list[str] = []
            for row, meta in zip(matched_raw, seed_metas):
                node_env = ScopeEnvelope.from_row(row)
                if not env.allows_knowledge_node(
                    node_env,
                    allow_group_public_in_private=allow_group_public_in_private,
                    allow_shared_seed=True,
                ):
                    continue
                row_id = str(row["id"])
                dedicated_mem_id = clean_text(meta.get("memory_id"), 120)
                source_mem_id = clean_text(meta.get("source_memory_id"), 120)
                if dedicated_mem_id:
                    mrow = seed_mem_rows.get(dedicated_mem_id)
                    if mrow is None:
                        continue
                    if not is_active_validity(
                        mrow["validity_status"], mrow["lifecycle"], mrow["valid_to"]
                    ):
                        continue
                    if clean_text(mrow["sensitivity"], 32).casefold() == "restricted":
                        continue
                    if not env.allows_knowledge_node(
                        ScopeEnvelope.from_row(mrow),
                        allow_group_public_in_private=allow_group_public_in_private,
                        allow_shared_seed=False,
                    ):
                        continue
                    accepted_seed_ids.add(row_id)
                elif source_mem_id:
                    mrow = seed_mem_rows.get(source_mem_id)
                    source_ok = (
                        mrow is not None
                        and is_active_validity(
                            mrow["validity_status"], mrow["lifecycle"], mrow["valid_to"]
                        )
                        and clean_text(mrow["sensitivity"], 32).casefold() != "restricted"
                        and env.allows_knowledge_node(
                            ScopeEnvelope.from_row(mrow),
                            allow_group_public_in_private=allow_group_public_in_private,
                            allow_shared_seed=False,
                        )
                    )
                    if source_ok:
                        accepted_seed_ids.add(row_id)
                    else:
                        fallback_seed_ids.append(row_id)
                else:
                    accepted_seed_ids.add(row_id)
            if fallback_seed_ids:
                unique_fallback = list(dict.fromkeys(fallback_seed_ids))
                for offset in range(0, len(unique_fallback), SQLITE_IN_CHUNK_SIZE):
                    chunk = unique_fallback[offset : offset + SQLITE_IN_CHUNK_SIZE]
                    fb_ph = ",".join("?" for _ in chunk)
                    fb_rows = conn.execute(
                        f"""
                        WITH fb_edges AS (
                            SELECT e.source_node_id AS seed_id,
                                   e.target_node_id AS other_id,
                                   e.scope AS edge_scope,
                                   e.session_id AS edge_session_id,
                                   e.group_id AS edge_group_id,
                                   e.owner_bot_id AS edge_owner_bot_id,
                                   e.persona_id AS edge_persona_id,
                                   e.visibility AS edge_visibility,
                                   e.metadata AS edge_metadata,
                                   e.source_memory_id AS source_memory_id
                            FROM knowledge_edges e
                            WHERE e.source_node_id IN ({fb_ph}) {edge_filter}
                            UNION ALL
                            SELECT e.target_node_id AS seed_id,
                                   e.source_node_id AS other_id,
                                   e.scope AS edge_scope,
                                   e.session_id AS edge_session_id,
                                   e.group_id AS edge_group_id,
                                   e.owner_bot_id AS edge_owner_bot_id,
                                   e.persona_id AS edge_persona_id,
                                   e.visibility AS edge_visibility,
                                   e.metadata AS edge_metadata,
                                   e.source_memory_id AS source_memory_id
                            FROM knowledge_edges e
                            WHERE e.target_node_id IN ({fb_ph}) {edge_filter}
                        )
                        SELECT fe.seed_id,
                               fe.edge_scope,
                               fe.edge_session_id,
                               fe.edge_group_id,
                               fe.edge_owner_bot_id,
                               fe.edge_persona_id,
                               fe.edge_visibility,
                               fe.edge_metadata,
                               fe.source_memory_id,
                               n.scope AS neighbor_scope,
                               n.session_id AS neighbor_session_id,
                               n.group_id AS neighbor_group_id,
                               n.owner_bot_id AS neighbor_owner_bot_id,
                               n.persona_id AS neighbor_persona_id,
                               n.visibility AS neighbor_visibility,
                               n.metadata AS neighbor_metadata,
                               m.id AS mem_id,
                               m.lifecycle AS mem_lifecycle,
                               m.validity_status AS mem_validity_status,
                               m.valid_to AS mem_valid_to,
                               m.sensitivity AS mem_sensitivity,
                               m.visibility AS mem_visibility,
                               m.scope AS mem_scope,
                               m.group_id AS mem_group_id,
                               m.session_id AS mem_session_id,
                               m.owner_bot_id AS mem_owner_bot_id,
                               m.platform AS mem_platform,
                               m.metadata AS mem_metadata
                        FROM fb_edges fe
                        JOIN knowledge_nodes n ON n.id = fe.other_id
                        LEFT JOIN memories m ON m.id = fe.source_memory_id AND fe.source_memory_id != ''
                        WHERE (
                            fe.source_memory_id = ''
                            OR (
                                m.id IS NOT NULL
                                AND m.lifecycle != 'archived'
                                AND COALESCE(m.validity_status, 'active') = 'active'
                                AND COALESCE(m.sensitivity, 'internal') != 'restricted'
                                AND COALESCE(m.visibility, '') != 'internal'
                            )
                        ) {neighbor_filter}
                        """,
                        [*chunk, *edge_params, *chunk, *edge_params, *neighbor_params],
                    ).fetchall()
                    for fb in fb_rows:
                        sid = str(fb["seed_id"])
                        if sid in accepted_seed_ids:
                            continue
                        fb_edge_env = ScopeEnvelope.from_record(
                            {
                                "owner_bot_id": fb["edge_owner_bot_id"],
                                "persona_id": fb["edge_persona_id"],
                                "scope": fb["edge_scope"],
                                "visibility": fb["edge_visibility"],
                                "group_id": fb["edge_group_id"],
                                "session_id": fb["edge_session_id"],
                                "metadata": fb["edge_metadata"],
                            }
                        )
                        fb_neighbor_env = ScopeEnvelope.from_record(
                            {
                                "owner_bot_id": fb["neighbor_owner_bot_id"],
                                "persona_id": fb["neighbor_persona_id"],
                                "scope": fb["neighbor_scope"],
                                "visibility": fb["neighbor_visibility"],
                                "group_id": fb["neighbor_group_id"],
                                "session_id": fb["neighbor_session_id"],
                                "metadata": fb["neighbor_metadata"],
                            }
                        )
                        fb_src_id = clean_text(fb["source_memory_id"], 120)
                        fb_mem_present = bool(fb["mem_id"])
                        fb_mem_active = (
                            is_active_validity(
                                fb["mem_validity_status"], fb["mem_lifecycle"], fb["mem_valid_to"]
                            )
                            if fb_mem_present
                            else False
                        )
                        fb_mem_env = (
                            ScopeEnvelope.from_record(
                                {
                                    "owner_bot_id": fb["mem_owner_bot_id"],
                                    "scope": fb["mem_scope"],
                                    "visibility": fb["mem_visibility"],
                                    "platform": fb["mem_platform"],
                                    "group_id": fb["mem_group_id"],
                                    "session_id": fb["mem_session_id"],
                                    "metadata": fb["mem_metadata"],
                                }
                            )
                            if fb_mem_present
                            else None
                        )
                        if env.allows_knowledge_edge(
                            fb_edge_env,
                            fb_neighbor_env,
                            source_memory_id=fb_src_id,
                            source_memory_env=fb_mem_env,
                            source_memory_present=fb_mem_present,
                            source_memory_active=fb_mem_active,
                            source_memory_sensitivity=clean_text(fb["mem_sensitivity"], 32),
                            allow_group_public_in_private=allow_group_public_in_private,
                        ):
                            accepted_seed_ids.add(sid)
            matched_ids: list[str] = []
            labels: list[str] = []
            for row in matched_raw:
                row_id = str(row["id"])
                if row_id not in accepted_seed_ids:
                    continue
                matched_ids.append(row_id)
                lbl = clean_text(row["label"], 80)
                if lbl and lbl not in labels:
                    labels.append(lbl)
            if not matched_ids:
                return labels[:limit]
            placeholders = ",".join("?" for _ in matched_ids)
            edge_cap = max(16, int(limit) * 6)
            related_rows = conn.execute(
                f"""
                WITH neighbor_edges AS (
                    SELECT e.target_node_id AS node_id,
                           e.scope AS edge_scope,
                           e.session_id AS edge_session_id,
                           e.group_id AS edge_group_id,
                           e.owner_bot_id AS edge_owner_bot_id,
                           e.persona_id AS edge_persona_id,
                           e.visibility AS edge_visibility,
                           e.metadata AS edge_metadata,
                           e.source_memory_id AS source_memory_id,
                           e.updated_at AS updated_at
                    FROM knowledge_edges e
                    WHERE e.source_node_id IN ({placeholders}) {edge_filter}
                    UNION ALL
                    SELECT e.source_node_id AS node_id,
                           e.scope AS edge_scope,
                           e.session_id AS edge_session_id,
                           e.group_id AS edge_group_id,
                           e.owner_bot_id AS edge_owner_bot_id,
                           e.persona_id AS edge_persona_id,
                           e.visibility AS edge_visibility,
                           e.metadata AS edge_metadata,
                           e.source_memory_id AS source_memory_id,
                           e.updated_at AS updated_at
                    FROM knowledge_edges e
                    WHERE e.target_node_id IN ({placeholders}) {edge_filter}
                )
                SELECT n.label AS neighbor_label,
                       n.scope AS neighbor_scope,
                       n.session_id AS neighbor_session_id,
                       n.group_id AS neighbor_group_id,
                       n.owner_bot_id AS neighbor_owner_bot_id,
                       n.persona_id AS neighbor_persona_id,
                       n.visibility AS neighbor_visibility,
                       n.metadata AS neighbor_metadata,
                       ne.edge_scope,
                       ne.edge_session_id,
                       ne.edge_group_id,
                       ne.edge_owner_bot_id,
                       ne.edge_persona_id,
                       ne.edge_visibility,
                       ne.edge_metadata,
                       ne.source_memory_id,
                       ne.updated_at,
                       m.id AS mem_id,
                       m.lifecycle AS mem_lifecycle,
                       m.validity_status AS mem_validity_status,
                       m.valid_to AS mem_valid_to,
                       m.sensitivity AS mem_sensitivity,
                       m.visibility AS mem_visibility,
                       m.scope AS mem_scope,
                       m.group_id AS mem_group_id,
                       m.session_id AS mem_session_id,
                       m.owner_bot_id AS mem_owner_bot_id,
                       m.platform AS mem_platform,
                       m.metadata AS mem_metadata
                FROM neighbor_edges ne
                JOIN knowledge_nodes n ON n.id = ne.node_id
                LEFT JOIN memories m ON m.id = ne.source_memory_id AND ne.source_memory_id != ''
                WHERE (
                    ne.source_memory_id = ''
                    OR (
                        m.id IS NOT NULL
                        AND m.lifecycle != 'archived'
                        AND COALESCE(m.validity_status, 'active') = 'active'
                        AND COALESCE(m.sensitivity, 'internal') != 'restricted'
                        AND COALESCE(m.visibility, '') != 'internal'
                    )
                ) {neighbor_filter}
                ORDER BY ne.updated_at DESC
                LIMIT ?
                """,
                [
                    *matched_ids,
                    *edge_params,
                    *matched_ids,
                    *edge_params,
                    *neighbor_params,
                    edge_cap,
                ],
            ).fetchall()
        for row in related_rows:
            edge_env = ScopeEnvelope.from_record(
                {
                    "owner_bot_id": row["edge_owner_bot_id"],
                    "persona_id": row["edge_persona_id"],
                    "scope": row["edge_scope"],
                    "visibility": row["edge_visibility"],
                    "group_id": row["edge_group_id"],
                    "session_id": row["edge_session_id"],
                    "metadata": row["edge_metadata"],
                }
            )
            neighbor_env = ScopeEnvelope.from_record(
                {
                    "owner_bot_id": row["neighbor_owner_bot_id"],
                    "persona_id": row["neighbor_persona_id"],
                    "scope": row["neighbor_scope"],
                    "visibility": row["neighbor_visibility"],
                    "group_id": row["neighbor_group_id"],
                    "session_id": row["neighbor_session_id"],
                    "metadata": row["neighbor_metadata"],
                }
            )
            src_mem_id = clean_text(row["source_memory_id"], 120)
            mem_present = bool(row["mem_id"])
            mem_active = (
                is_active_validity(
                    row["mem_validity_status"], row["mem_lifecycle"], row["mem_valid_to"]
                )
                if mem_present
                else False
            )
            mem_env = (
                ScopeEnvelope.from_record(
                    {
                        "owner_bot_id": row["mem_owner_bot_id"],
                        "scope": row["mem_scope"],
                        "visibility": row["mem_visibility"],
                        "platform": row["mem_platform"],
                        "group_id": row["mem_group_id"],
                        "session_id": row["mem_session_id"],
                        "metadata": row["mem_metadata"],
                    }
                )
                if mem_present
                else None
            )
            if not env.allows_knowledge_edge(
                edge_env,
                neighbor_env,
                source_memory_id=src_mem_id,
                source_memory_env=mem_env,
                source_memory_present=mem_present,
                source_memory_active=mem_active,
                source_memory_sensitivity=clean_text(row["mem_sensitivity"], 32),
                allow_group_public_in_private=allow_group_public_in_private,
            ):
                continue
            label = clean_text(row["neighbor_label"], 80)
            if label and label.lower() not in cleaned_terms and label not in labels:
                labels.append(label)
            if len(labels) >= limit:
                break
        return labels[:limit]

    async def fetch_scoped_knowledge_subgraph(
        self,
        *,
        scope: str = "",
        session_id: str = "",
        group_id: str = "",
        owner_bot_id: str = "",
        persona_id: str = "",
        user_id: str = "",
        strict_session_only: bool = False,
        allow_group_public_in_private: bool = False,
        envelope: ScopeEnvelope | None = None,
        max_nodes: int = 400,
        max_edges: int = 800,
        max_person_links: int = 300,
        max_threads: int = 64,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch a bounded, ScopeEnvelope-isolated subgraph for sparse PPR diffusion.

        Reuses existing ``knowledge_nodes``, ``knowledge_edges``,
        ``memory_person_links``, and ``cross_window_threads`` tables with zero
        schema migration and enforces both SQL-level and envelope-level ACL checks.
        """
        return await self._run_sync(
            self._fetch_scoped_knowledge_subgraph_sync,
            scope,
            session_id,
            group_id,
            owner_bot_id,
            persona_id,
            user_id,
            strict_session_only,
            allow_group_public_in_private,
            envelope,
            max_nodes,
            max_edges,
            max_person_links,
            max_threads,
        )

    def _fetch_scoped_knowledge_subgraph_sync(
        self,
        scope: str,
        session_id: str,
        group_id: str,
        owner_bot_id: str = "",
        persona_id: str = "",
        user_id: str = "",
        strict_session_only: bool = False,
        allow_group_public_in_private: bool = False,
        envelope: ScopeEnvelope | None = None,
        max_nodes: int = 400,
        max_edges: int = 800,
        max_person_links: int = 300,
        max_threads: int = 64,
    ) -> dict[str, list[dict[str, Any]]]:
        empty: dict[str, list[dict[str, Any]]] = {
            "nodes": [],
            "edges": [],
            "person_links": [],
            "cross_window_threads": [],
        }
        env = envelope or ScopeEnvelope.from_fields(
            owner_bot_id=owner_bot_id,
            persona_id=persona_id,
            scope=scope,
            group_id=group_id,
            session_id=session_id,
            user_id=user_id,
            strict_session_only=strict_session_only,
        )
        if env.has_attribution_conflict:
            return empty

        node_cap = max(16, min(1000, int(max_nodes or 400)))
        edge_cap = max(16, min(2000, int(max_edges or 800)))
        link_cap = max(0, min(600, int(max_person_links or 300)))
        thread_cap = max(0, min(128, int(max_threads or 64)))

        node_filter, node_params = self._knowledge_entity_sql_filter(
            "n",
            env,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_shared_seed=True,
        )
        edge_filter, edge_params = self._knowledge_entity_sql_filter(
            "e",
            env,
            allow_group_public_in_private=allow_group_public_in_private,
            allow_shared_seed=False,
        )

        with self._read_conn_sync() as conn:
            node_rows = conn.execute(
                f"""
                SELECT n.id, n.node_type, n.node_key, n.label, n.confidence,
                       n.scope, n.session_id, n.group_id, n.owner_bot_id,
                       n.persona_id, n.visibility, n.metadata
                FROM knowledge_nodes n
                WHERE 1 = 1 {node_filter}
                ORDER BY n.updated_at DESC
                LIMIT ?
                """,
                [*node_params, node_cap],
            ).fetchall()
            if not node_rows:
                return empty

            nodes: list[dict[str, Any]] = []
            node_env_map: dict[str, ScopeEnvelope] = {}
            for row in node_rows:
                n_env = ScopeEnvelope.from_row(row)
                if not env.allows_knowledge_node(
                    n_env,
                    allow_group_public_in_private=allow_group_public_in_private,
                    allow_shared_seed=True,
                ):
                    continue
                nid = str(row["id"])
                node_env_map[nid] = n_env
                nodes.append(
                    {
                        "id": nid,
                        "node_type": clean_text(row["node_type"], 64),
                        "node_key": clean_text(row["node_key"], 160),
                        "label": clean_text(row["label"], 120),
                        "confidence": float(row["confidence"] or 0.5),
                    }
                )
            if not nodes:
                return empty

            edge_rows = conn.execute(
                f"""
                SELECT e.source_node_id, e.target_node_id, e.relation_type,
                       e.source_memory_id, e.evidence, e.confidence,
                       e.scope AS edge_scope, e.session_id AS edge_session_id,
                       e.group_id AS edge_group_id, e.owner_bot_id AS edge_owner_bot_id,
                       e.persona_id AS edge_persona_id, e.visibility AS edge_visibility,
                       e.metadata AS edge_metadata,
                       m.id AS mem_id, m.lifecycle AS mem_lifecycle,
                       m.validity_status AS mem_validity_status, m.valid_to AS mem_valid_to,
                       m.sensitivity AS mem_sensitivity, m.visibility AS mem_visibility,
                       m.scope AS mem_scope, m.group_id AS mem_group_id,
                       m.session_id AS mem_session_id, m.owner_bot_id AS mem_owner_bot_id,
                       m.platform AS mem_platform, m.metadata AS mem_metadata
                FROM knowledge_edges e
                LEFT JOIN memories m ON m.id = e.source_memory_id AND e.source_memory_id != ''
                WHERE 1 = 1 {edge_filter}
                  AND (
                      e.source_memory_id = ''
                      OR (
                          m.id IS NOT NULL
                          AND m.lifecycle != 'archived'
                          AND COALESCE(m.validity_status, 'active') = 'active'
                          AND COALESCE(m.sensitivity, 'internal') != 'restricted'
                          AND COALESCE(m.visibility, '') != 'internal'
                      )
                  )
                ORDER BY e.updated_at DESC
                LIMIT ?
                """,
                [*edge_params, edge_cap],
            ).fetchall()

            edges: list[dict[str, Any]] = []
            for row in edge_rows:
                src_id = str(row["source_node_id"])
                dst_id = str(row["target_node_id"])
                if src_id not in node_env_map or dst_id not in node_env_map:
                    continue
                edge_env = ScopeEnvelope.from_record(
                    {
                        "owner_bot_id": row["edge_owner_bot_id"],
                        "persona_id": row["edge_persona_id"],
                        "scope": row["edge_scope"],
                        "visibility": row["edge_visibility"],
                        "group_id": row["edge_group_id"],
                        "session_id": row["edge_session_id"],
                        "metadata": row["edge_metadata"],
                    }
                )
                src_mem_id = clean_text(row["source_memory_id"], 120)
                mem_present = bool(row["mem_id"])
                mem_active = (
                    is_active_validity(
                        row["mem_validity_status"], row["mem_lifecycle"], row["mem_valid_to"]
                    )
                    if mem_present
                    else False
                )
                mem_env = (
                    ScopeEnvelope.from_record(
                        {
                            "owner_bot_id": row["mem_owner_bot_id"],
                            "scope": row["mem_scope"],
                            "visibility": row["mem_visibility"],
                            "platform": row["mem_platform"],
                            "group_id": row["mem_group_id"],
                            "session_id": row["mem_session_id"],
                            "metadata": row["mem_metadata"],
                        }
                    )
                    if mem_present
                    else None
                )
                if not env.allows_knowledge_edge(
                    edge_env,
                    node_env_map[dst_id],
                    source_memory_id=src_mem_id,
                    source_memory_env=mem_env,
                    source_memory_present=mem_present,
                    source_memory_active=mem_active,
                    source_memory_sensitivity=clean_text(row["mem_sensitivity"], 32),
                    allow_group_public_in_private=allow_group_public_in_private,
                ):
                    continue
                if not env.allows_knowledge_edge(
                    edge_env,
                    node_env_map[src_id],
                    source_memory_id=src_mem_id,
                    source_memory_env=mem_env,
                    source_memory_present=mem_present,
                    source_memory_active=mem_active,
                    source_memory_sensitivity=clean_text(row["mem_sensitivity"], 32),
                    allow_group_public_in_private=allow_group_public_in_private,
                ):
                    continue
                edges.append(
                    {
                        "source_node_id": src_id,
                        "target_node_id": dst_id,
                        "relation_type": clean_text(row["relation_type"], 64),
                        "source_memory_id": src_mem_id,
                        "evidence": clean_text(row["evidence"], 160),
                        "confidence": float(row["confidence"] or 0.5),
                    }
                )

            person_links: list[dict[str, Any]] = []
            if link_cap > 0 and env.owner_bot_id:
                try:
                    link_rows = conn.execute(
                        """
                        SELECT l.memory_id, l.user_id, l.link_role,
                               m.lifecycle, m.validity_status, m.valid_to,
                               m.sensitivity, m.visibility, m.scope,
                               m.group_id, m.session_id, m.owner_bot_id,
                               m.platform, m.metadata
                        FROM memory_person_links l
                        JOIN memories m ON m.id = l.memory_id
                        WHERE m.owner_bot_id = ?
                          AND m.lifecycle != 'archived'
                          AND COALESCE(m.validity_status, 'active') = 'active'
                          AND COALESCE(m.sensitivity, 'internal') != 'restricted'
                          AND COALESCE(m.visibility, '') != 'internal'
                        ORDER BY l.updated_at DESC
                        LIMIT ?
                        """,
                        (env.owner_bot_id, link_cap),
                    ).fetchall()
                    for lrow in link_rows:
                        if not is_active_validity(
                            lrow["validity_status"], lrow["lifecycle"], lrow["valid_to"]
                        ):
                            continue
                        m_env = ScopeEnvelope.from_row(lrow)
                        if not env.allows_knowledge_node(
                            m_env,
                            allow_group_public_in_private=allow_group_public_in_private,
                            allow_shared_seed=False,
                        ):
                            continue
                        person_links.append(
                            {
                                "memory_id": str(lrow["memory_id"]),
                                "user_id": clean_text(lrow["user_id"], 120),
                                "link_role": clean_text(lrow["link_role"], 32),
                            }
                        )
                except sqlite3.OperationalError:
                    person_links = []

            cross_window_threads: list[dict[str, Any]] = []
            if thread_cap > 0 and env.session_id:
                try:
                    t_rows = conn.execute(
                        """
                        SELECT id, topic, from_session, to_session, visibility
                        FROM cross_window_threads
                        WHERE status = 'open'
                          AND (from_session = ? OR to_session = ?)
                          AND lower(COALESCE(visibility, '')) IN ('shareable', 'group_public')
                        ORDER BY updated_at DESC
                        LIMIT ?
                        """,
                        (env.session_id, env.session_id, thread_cap),
                    ).fetchall()
                    for trow in t_rows:
                        cross_window_threads.append(
                            {
                                "id": str(trow["id"]),
                                "topic": clean_text(trow["topic"], 120),
                                "from_session": clean_text(trow["from_session"], 120),
                                "to_session": clean_text(trow["to_session"], 120),
                            }
                        )
                except sqlite3.OperationalError:
                    cross_window_threads = []

        return {
            "nodes": nodes,
            "edges": edges,
            "person_links": person_links,
            "cross_window_threads": cross_window_threads,
        }

    def _delete_orphan_knowledge_nodes_sync(
        self,
        candidate_node_ids: list[str] | set[str] | tuple[str, ...],
    ) -> int:
        """Delete candidate knowledge_nodes with zero remaining incident edges in bounded batches."""
        unique_ids = list(
            dict.fromkeys(
                clean_text(node_id, 120)
                for node_id in candidate_node_ids
                if clean_text(node_id, 120)
            )
        )
        if not unique_ids:
            return 0
        removed = 0
        for chunk in _chunk_sequence(unique_ids, SQLITE_IN_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            used_ids = {
                str(row[0])
                for row in self._conn.execute(
                    f"""
                    SELECT source_node_id AS node_id FROM knowledge_edges WHERE source_node_id IN ({placeholders})
                    UNION
                    SELECT target_node_id AS node_id FROM knowledge_edges WHERE target_node_id IN ({placeholders})
                    """,
                    [*chunk, *chunk],
                ).fetchall()
            }
            orphan_ids = [node_id for node_id in chunk if node_id not in used_ids]
            if orphan_ids:
                del_placeholders = ",".join("?" for _ in orphan_ids)
                removed += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_nodes WHERE id IN ({del_placeholders})",
                        orphan_ids,
                    ).rowcount or 0
                )
        return removed

    def _scrub_knowledge_nodes_for_memories_sync(self, memory_ids: list[str]) -> dict[str, int]:
        """P0-2：记忆删掉后，它在知识图谱里投影出的节点/边不能留下。

        memory 节点的 label 就是记忆正文，person/topic/fact/cue 节点的 label 来自
        这条记忆的抽取结果；只删边不删节点，等于把内容换个表继续留着。
        被别的记忆共用的节点只在没有任何边再指向它时才删。
        """
        ids = [clean_text(value, 120) for value in memory_ids if clean_text(value, 120)]
        counts = {"knowledge_edges": 0, "knowledge_nodes": 0}
        if not ids:
            return counts
        id_set = set(ids)
        candidates: set[str] = set()
        owned_nodes: set[str] = set()
        for chunk in _chunk_sequence(ids, 400):
            placeholders = ",".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT source_node_id, target_node_id FROM knowledge_edges "
                f"WHERE source_memory_id IN ({placeholders})",
                chunk,
            ).fetchall():
                for node_id in (row["source_node_id"], row["target_node_id"]):
                    node_id = clean_text(node_id, 120)
                    if node_id:
                        candidates.add(node_id)
            try:
                node_rows = self._conn.execute(
                    f"""
                    SELECT id, json_extract(metadata, '$.memory_id') AS memory_id,
                           json_extract(metadata, '$.source_memory_id') AS source_memory_id
                    FROM knowledge_nodes
                    WHERE json_valid(metadata)
                      AND json_extract(metadata, '$.memory_id') IN ({placeholders})
                    UNION
                    SELECT id, json_extract(metadata, '$.memory_id') AS memory_id,
                           json_extract(metadata, '$.source_memory_id') AS source_memory_id
                    FROM knowledge_nodes
                    WHERE json_valid(metadata)
                      AND json_extract(metadata, '$.source_memory_id') IN ({placeholders})
                    """,
                    [*chunk, *chunk],
                ).fetchall()
                for row in node_rows:
                    node_id = clean_text(row["id"], 120)
                    if not node_id:
                        continue
                    if clean_text(row["memory_id"], 120) in id_set:
                        owned_nodes.add(node_id)
                    else:
                        candidates.add(node_id)
            except sqlite3.OperationalError:
                for row in self._conn.execute(
                    "SELECT id, metadata FROM knowledge_nodes WHERE metadata LIKE '%memory_id%'"
                ).fetchall():
                    meta = json_loads(row["metadata"], {})
                    if not isinstance(meta, dict):
                        continue
                    node_id = clean_text(row["id"], 120)
                    if not node_id:
                        continue
                    if clean_text(meta.get("memory_id"), 120) in id_set:
                        owned_nodes.add(node_id)
                    elif clean_text(meta.get("source_memory_id"), 120) in id_set:
                        candidates.add(node_id)
            counts["knowledge_edges"] += int(
                self._conn.execute(
                    f"DELETE FROM knowledge_edges WHERE source_memory_id IN ({placeholders})",
                    chunk,
                ).rowcount or 0
            )
        if owned_nodes:
            for chunk in _chunk_sequence(sorted(owned_nodes), SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                counts["knowledge_edges"] += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_edges WHERE source_node_id IN ({placeholders}) OR target_node_id IN ({placeholders})",
                        [*chunk, *chunk],
                    ).rowcount or 0
                )
                counts["knowledge_nodes"] += int(
                    self._conn.execute(
                        f"DELETE FROM knowledge_nodes WHERE id IN ({placeholders})",
                        chunk,
                    ).rowcount or 0
                )
        remaining_candidates = candidates - owned_nodes
        if remaining_candidates:
            counts["knowledge_nodes"] += self._delete_orphan_knowledge_nodes_sync(remaining_candidates)
        # Scrub dangling metadata.source_memory_id on surviving shared nodes (e.g. person/user nodes)
        for chunk in _chunk_sequence(ids, 400):
            placeholders = ",".join("?" for _ in chunk)
            try:
                self._conn.execute(
                    f"""
                    UPDATE knowledge_nodes
                    SET metadata = json_remove(metadata, '$.source_memory_id')
                    WHERE json_valid(metadata)
                      AND json_extract(metadata, '$.source_memory_id') IN ({placeholders})
                    """,
                    chunk,
                )
            except sqlite3.OperationalError:
                rows = self._conn.execute(
                    "SELECT id, metadata FROM knowledge_nodes WHERE metadata LIKE '%source_memory_id%'"
                ).fetchall()
                for row in rows:
                    meta = json_loads(row["metadata"], {})
                    if isinstance(meta, dict) and clean_text(meta.get("source_memory_id"), 120) in id_set:
                        meta.pop("source_memory_id", None)
                        self._conn.execute(
                            "UPDATE knowledge_nodes SET metadata=? WHERE id=?",
                            (json_dumps(meta), row["id"]),
                        )
        return counts

    def _scrub_person_knowledge_nodes_sync(self, user_id: str, platform: str = "") -> dict[str, int]:
        """P0-2：知识图谱里以这个人为标签的节点也要一起消失。

        节点本身不存 user_id，只能靠 label 认人：先用 identities 里登记过的显示名
        和别名收齐候选标签，再按 label 精确匹配，避免误删同名的人。
        """
        user_id = clean_text(user_id, 120)
        platform = clean_text(platform, 40)
        counts = {"knowledge_edges": 0, "knowledge_nodes": 0}
        if not user_id:
            return counts
        labels: set[str] = {user_id}
        if self._table_exists_sync("identities"):
            where = "entity_kind='user' AND entity_id=?"
            params: list[Any] = [user_id]
            if platform:
                where += " AND platform=?"
                params.append(platform)
            for row in self._conn.execute(
                f"SELECT display_name, aliases FROM identities WHERE {where}", params
            ).fetchall():
                display_name = clean_text(row["display_name"], 160)
                if display_name:
                    labels.add(display_name)
                raw_aliases = json_loads(row["aliases"], [])
                if isinstance(raw_aliases, list):
                    for alias in raw_aliases[:20]:
                        alias = clean_text(alias, 160)
                        if alias:
                            labels.add(alias)
        labels = {label for label in labels if len(label) >= 2}
        if not labels or not self._table_exists_sync("knowledge_nodes"):
            return counts
        node_ids: set[str] = set()
        for label in labels:
            for row in self._conn.execute(
                "SELECT id FROM knowledge_nodes "
                "WHERE node_type IN ('person', 'bot', 'user', 'window') "
                "AND lower(label)=lower(?)",
                (label,),
            ).fetchall():
                node_ids.add(clean_text(row["id"], 120))
            for row in self._conn.execute(
                "SELECT id FROM knowledge_nodes WHERE node_type='window' "
                "AND lower(label) LIKE lower(?)",
                (f"%{label}%",),
            ).fetchall():
                node_ids.add(clean_text(row["id"], 120))
        for node_id in node_ids:
            if not node_id:
                continue
            counts["knowledge_edges"] += int(
                self._conn.execute(
                    "DELETE FROM knowledge_edges WHERE source_node_id=? OR target_node_id=?",
                    (node_id, node_id),
                ).rowcount or 0
            )
            counts["knowledge_nodes"] += int(
                self._conn.execute("DELETE FROM knowledge_nodes WHERE id=?", (node_id,)).rowcount or 0
            )
        return counts
