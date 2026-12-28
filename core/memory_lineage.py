"""Unified Memory Lineage graph inspector.

Traces a single memory's complete provenance in one read-only call:
  - Bi-temporal supersede chain (both ancestors ``supersedes_id`` and descendants ``superseded_by``);
  - Consolidation / merge ancestry (``merged_from``, ``source_memory_ids``);
  - Timeline source events (``source_event_ids``);
  - Active linked knowledge-graph edges/nodes (excluding frozen/recycled/rejected edges);
  - Recent injection logs citing this memory (real ``query`` & ``selected_memory_ids`` schema);
  - Portrait / person links with resolved ``identities.display_name``;
  - Version history records (if core memory).
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import threading
from typing import Any

try:
    from .episode_store import get_episodes_for_memory_sync
except ImportError:  # pragma: no cover - optional when episode_store module is absent
    get_episodes_for_memory_sync = None  # type: ignore[assignment]
from .local_time import parse_timestamp
from .models import clean_text, json_loads, utc_now
try:
    from .version_history import list_entity_versions_sync
except ImportError:  # pragma: no cover - optional when version_history module is absent
    list_entity_versions_sync = None  # type: ignore[assignment]


def _escape_like_literal(value: str) -> str:
    """Escape SQLite LIKE metacharacters so ``\\``, ``%``, and ``_`` match literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _compact_memory_node(row: Any) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "memory_type": row["memory_type"],
        "content_preview": clean_text(row["content"], 180),
        "lifecycle": row["lifecycle"],
        "validity_status": row["validity_status"] if "validity_status" in keys else "active",
        "supersedes_id": row["supersedes_id"] if "supersedes_id" in keys else "",
        "occurred_at": row["occurred_at"] or row["created_at"],
        "updated_at": row["updated_at"],
    }


@contextmanager
def _lineage_read_connection(store: Any):
    """Yield a synchronized SQLite connection (read pool when available, else locked ``_conn``)."""
    read_ctx = getattr(store, "_read_conn_sync", None)
    if callable(read_ctx):
        with read_ctx() as conn:
            yield conn
        return
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None) or threading.RLock()
    with lock:
        yield conn


def _resolve_display_names_sync(conn: Any, user_ids: list[str], platforms_by_uid: dict[str, str]) -> dict[str, str]:
    """Resolve human display names from ``identities`` for a bounded set of user IDs."""
    unique_ids = [uid for uid in dict.fromkeys(user_ids) if uid]
    if not unique_ids:
        return {}
    try:
        has_ident = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities'"
            ).fetchone()
        )
        if not has_ident:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        rows = conn.execute(
            f"SELECT entity_id, platform, display_name, updated_at FROM identities "
            f"WHERE entity_kind='user' AND entity_id IN ({placeholders}) "
            f"ORDER BY updated_at DESC",
            unique_ids,
        ).fetchall()
    except Exception:
        return {}

    resolved: dict[str, str] = {}
    fallback: dict[str, str] = {}
    for row in rows:
        uid = clean_text(row["entity_id"], 120)
        dname = clean_text(row["display_name"], 120)
        if not uid or not dname:
            continue
        wanted_plat = platforms_by_uid.get(uid, "")
        row_plat = clean_text(row["platform"], 40)
        if wanted_plat and row_plat == wanted_plat and uid not in resolved:
            resolved[uid] = dname
        elif uid not in fallback:
            fallback[uid] = dname
    for uid, dname in fallback.items():
        resolved.setdefault(uid, dname)
    return resolved


def build_memory_lineage_sync(
    store: Any,
    memory_id: str,
    *,
    max_depth: int = 8,
    max_citations: int = 12,
) -> dict[str, Any] | None:
    """Build complete provenance tree for ``memory_id`` under synchronized read access."""
    mid = clean_text(memory_id, 120)
    if not mid or (getattr(store, "_conn", None) is None and not callable(getattr(store, "_read_conn_sync", None))):
        return None
    depth_cap = max(1, min(20, int(max_depth or 8)))
    citation_cap = max(1, min(30, int(max_citations or 12)))
    versions: list[dict[str, Any]] = []
    use_external_versions = callable(list_entity_versions_sync)

    with _lineage_read_connection(store) as conn:
        if conn is None:
            return None
        root_row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
        if root_row is None:
            return None
        root = _compact_memory_node(root_row)
        meta = json_loads(root_row["metadata"], {}) if root_row["metadata"] else {}
        if not isinstance(meta, dict):
            meta = {}

        # 1. Reverse supersede chain (ancestors this memory superseded)
        ancestors: list[dict[str, Any]] = []
        seen = {mid}
        cur_sup = clean_text(root.get("supersedes_id") or meta.get("supersedes_id"), 120)
        for _ in range(depth_cap):
            if not cur_sup or cur_sup in seen:
                break
            seen.add(cur_sup)
            row = conn.execute("SELECT * FROM memories WHERE id=?", (cur_sup,)).fetchone()
            if row is None:
                ancestors.append({"id": cur_sup, "missing": True})
                break
            node = _compact_memory_node(row)
            ancestors.append(node)
            row_meta = json_loads(row["metadata"], {}) if row["metadata"] else {}
            cur_sup = clean_text(
                node.get("supersedes_id") or (row_meta.get("supersedes_id") if isinstance(row_meta, dict) else ""),
                120,
            )

        # 2. Forward supersede chain (memories that superseded this memory)
        descendants: list[dict[str, Any]] = []
        frontier = [mid]
        seen_desc = {mid}
        for _ in range(depth_cap):
            if not frontier:
                break
            placeholders = ",".join("?" for _ in frontier)
            rows = conn.execute(
                f"SELECT * FROM memories WHERE supersedes_id IN ({placeholders}) ORDER BY created_at ASC LIMIT 24",
                frontier,
            ).fetchall()
            next_frontier: list[str] = []
            for row in rows:
                rid = clean_text(row["id"], 120)
                if not rid or rid in seen_desc:
                    continue
                seen_desc.add(rid)
                descendants.append(_compact_memory_node(row))
                next_frontier.append(rid)
            frontier = next_frontier

        # 3. Consolidated / merged source memories
        merged_ids: list[str] = []
        for key in ("merged_from", "source_memory_ids", "consolidated_from"):
            vals = meta.get(key)
            if isinstance(vals, list):
                for val in vals:
                    cid = clean_text(val, 120)
                    if cid and cid != mid and cid not in merged_ids:
                        merged_ids.append(cid)
        consolidated_from: list[dict[str, Any]] = []
        if merged_ids:
            placeholders = ",".join("?" for _ in merged_ids[:32])
            mrows = conn.execute(f"SELECT * FROM memories WHERE id IN ({placeholders})", merged_ids[:32]).fetchall()
            found_map = {r["id"]: _compact_memory_node(r) for r in mrows}
            for cid in merged_ids[:32]:
                consolidated_from.append(found_map.get(cid, {"id": cid, "missing": True}))

        # 4. Source timeline events
        src_event_ids: list[str] = []
        raw_src = meta.get("source_event_ids")
        if isinstance(raw_src, list):
            src_event_ids = [clean_text(x, 160) for x in raw_src if clean_text(x, 160)][:24]
        source_events: list[dict[str, Any]] = []
        if src_event_ids:
            placeholders = ",".join("?" for _ in src_event_ids)
            trows = conn.execute(
                f"SELECT id, event_type, subject_id, content, occurred_at FROM timeline WHERE id IN ({placeholders}) ORDER BY occurred_at ASC",
                src_event_ids,
            ).fetchall()
            for tr in trows:
                source_events.append(
                    {
                        "id": tr["id"],
                        "event_type": tr["event_type"],
                        "subject_id": tr["subject_id"],
                        "content_preview": clean_text(tr["content"], 160),
                        "occurred_at": tr["occurred_at"],
                    }
                )

        # 5. Linked active knowledge-graph edges (exclude frozen/recycled/rejected edges)
        kg_edges: list[dict[str, Any]] = []
        try:
            edge_cols = {
                str(col[1])
                for col in conn.execute("PRAGMA table_info(knowledge_edges)").fetchall()
            }
            edge_where = [
                "e.source_memory_id = ?",
                "COALESCE(e.review_status, '') NOT IN ('rejected', 'deleted')",
            ]
            edge_params: list[Any] = [mid]
            if "lifecycle_state" in edge_cols:
                edge_where.append("COALESCE(e.lifecycle_state, 'active') = 'active'")
            if "threshold_crossing_at" in edge_cols:
                if "protected" in edge_cols:
                    edge_where.append(
                        "(COALESCE(e.protected, 0) = 1 OR COALESCE(e.threshold_crossing_at, '') = '' OR e.threshold_crossing_at > ?)"
                    )
                else:
                    edge_where.append(
                        "(COALESCE(e.threshold_crossing_at, '') = '' OR e.threshold_crossing_at > ?)"
                    )
                edge_params.append(utc_now())
            krows = conn.execute(
                f"""
                SELECT e.relation_type, e.confidence,
                       sn.label AS source_label, sn.node_type AS source_type,
                       tn.label AS target_label, tn.node_type AS target_type
                FROM knowledge_edges e
                LEFT JOIN knowledge_nodes sn ON sn.id = e.source_node_id
                LEFT JOIN knowledge_nodes tn ON tn.id = e.target_node_id
                WHERE {' AND '.join(edge_where)}
                LIMIT 24
                """,
                edge_params,
            ).fetchall()
            for kr in krows:
                kg_edges.append(
                    {
                        "source": kr["source_label"] or "",
                        "source_type": kr["source_type"] or "",
                        "relation": kr["relation_type"] or "",
                        "target": kr["target_label"] or "",
                        "target_type": kr["target_type"] or "",
                        "confidence": round(float(kr["confidence"] or 0.0), 3),
                    }
                )
        except Exception:
            kg_edges = []

        # 6. Recent injection logs citing this memory (real columns: query, selected_memory_ids)
        citing_logs: list[dict[str, Any]] = []
        try:
            escaped_mid = _escape_like_literal(mid)
            like_pattern = f'%"{escaped_mid}"%'
            scan_cap = min(120, citation_cap * 4)
            lrows = conn.execute(
                "SELECT id, session_id, scope, created_at, query, selected_memory_ids "
                "FROM injection_logs WHERE selected_memory_ids LIKE ? ESCAPE '\\' "
                "ORDER BY created_at DESC LIMIT ?",
                (like_pattern, scan_cap),
            ).fetchall()
            for lr in lrows:
                raw_ids = json_loads(lr["selected_memory_ids"], [])
                if not isinstance(raw_ids, list):
                    continue
                if mid not in [str(x) for x in raw_ids]:
                    continue
                citing_logs.append(
                    {
                        "log_id": lr["id"],
                        "session_id": lr["session_id"],
                        "scope": lr["scope"],
                        "created_at": lr["created_at"],
                        "query_preview": clean_text(lr["query"], 100),
                    }
                )
                if len(citing_logs) >= citation_cap:
                    break
        except Exception:
            citing_logs = []

        # 7. First-class Episodes linked to this memory
        if callable(get_episodes_for_memory_sync):
            try:
                episodes = get_episodes_for_memory_sync(conn, mid, limit=8)
            except Exception:
                episodes = []
        else:
            episodes = []

        # 8. Structured assertions / sub-facts derived from or linked to this memory
        assertions_out: list[dict[str, Any]] = []
        now_utc = datetime.now(timezone.utc)
        raw_refs = meta.get("linked_assertion_refs")
        if isinstance(raw_refs, list):
            for ref in raw_refs[:16]:
                if not isinstance(ref, dict):
                    continue
                valid_to = clean_text(ref.get("valid_to"), 80)
                dt_end = parse_timestamp(valid_to) if valid_to else None
                if dt_end is not None and dt_end.tzinfo is None:
                    dt_end = dt_end.replace(tzinfo=timezone.utc)
                status = clean_text(ref.get("status") or "active", 32).lower()
                expired = bool((dt_end is not None and now_utc >= dt_end) or status in {"expired", "superseded", "retracted"})
                assertions_out.append(
                    {
                        "id": clean_text(ref.get("assertion_id"), 120),
                        "dimension": clean_text(ref.get("dimension") or ref.get("situational_tier") or "fact", 48),
                        "claim": clean_text(ref.get("claim"), 200),
                        "status": status,
                        "valid_to": valid_to,
                        "expired": expired,
                    }
                )

        # 9. Portrait / person links tied to this memory (resolved display_name from identities)
        portrait_links: list[dict[str, Any]] = []
        try:
            has_mpl = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_person_links'"
                ).fetchone()
            )
            if has_mpl:
                prows = conn.execute(
                    "SELECT user_id, platform, link_role, fact_excerpt FROM memory_person_links WHERE memory_id=? LIMIT 12",
                    (mid,),
                ).fetchall()
                uids: list[str] = []
                platforms_by_uid: dict[str, str] = {}
                for pr in prows:
                    uid = clean_text(pr["user_id"], 120)
                    if uid:
                        uids.append(uid)
                        plat = clean_text(pr["platform"], 40)
                        if plat and uid not in platforms_by_uid:
                            platforms_by_uid[uid] = plat
                display_names = _resolve_display_names_sync(conn, uids, platforms_by_uid)
                for pr in prows:
                    uid = clean_text(pr["user_id"], 120)
                    portrait_links.append(
                        {
                            "user_id": uid,
                            "display_name": display_names.get(uid) or uid,
                            "dimension": clean_text(pr["link_role"] or "subject", 40),
                            "claim": clean_text(pr["fact_excerpt"] or root.get("content_preview"), 180),
                        }
                    )
        except Exception:
            portrait_links = []

        # 10. Version history (strictly inside synchronized read context when external helper is absent)
        if not use_external_versions:
            try:
                has_vh = bool(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_version_history'"
                    ).fetchone()
                )
                if has_vh:
                    vrows = conn.execute(
                        "SELECT * FROM entity_version_history WHERE entity_kind=? AND entity_id=? ORDER BY version DESC LIMIT 20",
                        ("core_memory", mid),
                    ).fetchall()
                    versions = [dict(vr) for vr in vrows]
            except Exception:
                versions = []

    if use_external_versions:
        versions = list_entity_versions_sync(store, entity_kind="core_memory", entity_id=mid, limit=20)

    return {
        "ok": True,
        "memory": root,
        "supersedes_chain": ancestors,
        "superseded_by_chain": descendants,
        "consolidated_from": consolidated_from,
        "source_events": source_events,
        "knowledge_graph_edges": kg_edges,
        "recent_injection_citations": citing_logs,
        "version_history": versions,
        "episodes": episodes,
        "assertions": assertions_out,
        "portrait_links": portrait_links,
    }
