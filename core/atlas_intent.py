"""Lightweight geo-index builders and same-process Atlas deep-link handoff store.

Provides:
- O(N) ``geo_index`` (place_id -> memory_ids) and ``geo_name_index`` (normalized
  place/city name -> memory_ids) builders shared by full, incremental, and
  legacy-cache vector-space paths.
- Thread-safe, TTL-bounded in-process pending Atlas navigation intent handoff so
  companion plugins (e.g. map_companion) can stage a 3D Atlas spotlight target
  even when the host Dashboard strips URL query parameters on iframe load.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from .models import clean_text

DEFAULT_PENDING_INTENT_TTL_SECONDS = 120.0
MIN_PENDING_INTENT_TTL_SECONDS = 5.0
MAX_PENDING_INTENT_TTL_SECONDS = 600.0

_STORE_ATTACH_LOCK = threading.Lock()
_STRIP_WRAPPER_CHARS = " \t\r\n\"'“”‘’「」『』【】[]()"


def normalize_geo_name_key(raw: Any) -> str:
    """Normalize a human-readable geo place/city name into a lookup key."""
    text = clean_text(raw, 120)
    if not text:
        return ""
    trimmed = text.strip(_STRIP_WRAPPER_CHARS)
    if not trimmed:
        return ""
    collapsed = " ".join(trimmed.split())
    return collapsed.casefold()


def extract_geo_fields(raw_meta: Mapping[str, Any] | None) -> tuple[str, str, str]:
    """Extract ``(geo_place_id, geo_place_name, geo_city)`` from memory metadata."""
    if not isinstance(raw_meta, Mapping) or not raw_meta:
        return "", "", ""
    place_id = clean_text(raw_meta.get("geo_place_id") or raw_meta.get("place_id") or "", 120)
    place_name = clean_text(raw_meta.get("geo_place_name") or raw_meta.get("place_name") or "", 120)
    city = clean_text(raw_meta.get("geo_city") or "", 80)
    return place_id, place_name, city


def _append_unique(bucket: dict[str, list[str]], seen: dict[str, set[str]], key: str, mid: str) -> None:
    if not key or not mid:
        return
    key_seen = seen.get(key)
    if key_seen is None:
        seen[key] = {mid}
        bucket[key] = [mid]
        return
    if mid not in key_seen:
        key_seen.add(mid)
        bucket[key].append(mid)


def build_geo_indexes(
    ids: Sequence[str],
    meta_map: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Build ``(geo_index, geo_name_index)`` in a single O(N) pass over ``ids``."""
    geo_index: dict[str, list[str]] = {}
    geo_seen: dict[str, set[str]] = {}
    geo_name_index: dict[str, list[str]] = {}
    name_seen: dict[str, set[str]] = {}

    for raw_mid in ids:
        mid = str(raw_mid or "")
        if not mid:
            continue
        info = meta_map.get(mid)
        if not isinstance(info, Mapping):
            continue
        place_id = clean_text(info.get("geo_place_id"), 120)
        if place_id:
            _append_unique(geo_index, geo_seen, place_id, mid)

        candidates: list[Any] = [
            info.get("geo_place_name"),
            info.get("geo_city"),
        ]
        hints = info.get("geo_hints")
        if isinstance(hints, (list, tuple)):
            candidates.extend(hints)
        for cand in candidates:
            norm = normalize_geo_name_key(cand)
            if norm:
                _append_unique(geo_name_index, name_seen, norm, mid)

    return geo_index, geo_name_index


def merge_geo_indexes_incremental(
    prev_geo_index: Mapping[str, Any] | None,
    prev_geo_name_index: Mapping[str, Any] | None,
    kept_id_set: set[str],
    new_ids: Sequence[str],
    meta_map: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Keep surviving previous entries and append newly projected memory ids in O(N)."""
    geo_index: dict[str, list[str]] = {}
    geo_seen: dict[str, set[str]] = {}
    geo_name_index: dict[str, list[str]] = {}
    name_seen: dict[str, set[str]] = {}

    if isinstance(prev_geo_index, Mapping):
        for raw_key, raw_mids in prev_geo_index.items():
            key = clean_text(raw_key, 120)
            if not key or not isinstance(raw_mids, list):
                continue
            for mid in raw_mids:
                s_mid = str(mid or "")
                if s_mid in kept_id_set:
                    _append_unique(geo_index, geo_seen, key, s_mid)

    if isinstance(prev_geo_name_index, Mapping):
        for raw_key, raw_mids in prev_geo_name_index.items():
            key = normalize_geo_name_key(raw_key)
            if not key or not isinstance(raw_mids, list):
                continue
            for mid in raw_mids:
                s_mid = str(mid or "")
                if s_mid in kept_id_set:
                    _append_unique(geo_name_index, name_seen, key, s_mid)

    add_geo, add_name = build_geo_indexes(new_ids, meta_map)
    for key, mids in add_geo.items():
        for mid in mids:
            _append_unique(geo_index, geo_seen, key, mid)
    for key, mids in add_name.items():
        for mid in mids:
            _append_unique(geo_name_index, name_seen, key, mid)

    return geo_index, geo_name_index


def backfill_geo_indexes_from_conn(
    conn: sqlite3.Connection,
    ids: Sequence[str],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Fast O(N) backfill for legacy cached vector payloads missing geo indexes."""
    id_set = {str(mid) for mid in ids if mid}
    if not id_set:
        return {}, {}

    meta_map: dict[str, dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT id, metadata FROM memories "
            "WHERE metadata IS NOT NULL AND metadata != '' AND metadata != '{}' "
            "AND (metadata LIKE '%geo_%' OR metadata LIKE '%place_id%' OR metadata LIKE '%place_name%')"
        )
        for row in rows:
            mid = str(row[0] or "")
            if mid not in id_set:
                continue
            raw_str = row[1]
            if not raw_str:
                continue
            try:
                parsed = json.loads(raw_str)
            except (TypeError, ValueError):
                continue
            if not isinstance(parsed, dict):
                continue
            place_id, place_name, city = extract_geo_fields(parsed)
            hints: list[str] = []
            for gk in ("geo_city", "geo_place_name", "geo_room_name"):
                gv = clean_text(parsed.get(gk), 48)
                if gv and gv not in hints:
                    hints.append(gv)
            if place_id or place_name or city or hints:
                meta_map[mid] = {
                    "geo_place_id": place_id,
                    "geo_place_name": place_name,
                    "geo_city": city,
                    "geo_hints": hints,
                }
    except sqlite3.Error:
        return {}, {}

    return build_geo_indexes(ids, meta_map)


def _escape_like_pattern(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def count_geo_matches_for_intent(
    store: Any,
    *,
    geo_place_id: str = "",
    place_name: str = "",
    memory_id: str = "",
) -> int:
    """Count active memories matching a staged geo/memory Atlas intent (read-only)."""
    if store is None:
        return 0
    clean_pid = clean_text(geo_place_id, 120)
    clean_name = clean_text(place_name, 120)
    clean_mid = clean_text(memory_id, 120)
    if not (clean_pid or clean_name or clean_mid):
        return 0

    conn: sqlite3.Connection | None = None
    owns_conn = False
    try:
        db_path = getattr(store, "db_path", None)
        if db_path:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
            owns_conn = True
        elif hasattr(store, "_conn") and callable(store._conn):
            conn = store._conn()
    except Exception:
        conn = None
        if hasattr(store, "_conn") and callable(store._conn):
            try:
                conn = store._conn()
            except Exception:
                conn = None

    if conn is None:
        return 0

    try:
        clauses: list[str] = []
        params: list[Any] = []
        if clean_mid:
            clauses.append("m.id = ?")
            params.append(clean_mid)
        if clean_pid:
            clauses.append(
                "(json_valid(m.metadata) AND ("
                "CAST(COALESCE(json_extract(m.metadata, '$.geo_place_id'), '') AS TEXT) = ?"
                " OR CAST(COALESCE(json_extract(m.metadata, '$.place_id'), '') AS TEXT) = ?"
                "))"
            )
            params.extend([clean_pid, clean_pid])
        if clean_name:
            like_pat = _escape_like_pattern(clean_name)
            clauses.append(
                "((json_valid(m.metadata) AND ("
                "LOWER(CAST(COALESCE(json_extract(m.metadata, '$.geo_place_name'), '') AS TEXT)) = LOWER(?)"
                " OR LOWER(CAST(COALESCE(json_extract(m.metadata, '$.place_name'), '') AS TEXT)) = LOWER(?)"
                " OR LOWER(CAST(COALESCE(json_extract(m.metadata, '$.geo_city'), '') AS TEXT)) = LOWER(?)"
                ")) OR m.content LIKE ? ESCAPE '\\' OR m.tags LIKE ? ESCAPE '\\')"
            )
            params.extend([clean_name, clean_name, clean_name, like_pat, like_pat])

        if not clauses:
            return 0

        sql = (
            "SELECT COUNT(1) FROM memories m "
            "WHERE COALESCE(m.validity_status, 'active') NOT IN ('deleted', 'superseded', 'archived') "
            "AND COALESCE(m.lifecycle, '') != 'archived' "
            f"AND ({' OR '.join(clauses)})"
        )
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        if owns_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class PendingAtlasIntentStore:
    """Thread-safe, TTL-bounded single-slot pending Atlas navigation intent store."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, Any] | None = None
        self._expires_mono: float = 0.0

    def set_intent(
        self,
        payload: Mapping[str, Any] | None,
        *,
        store: Any = None,
        ttl_seconds: float = DEFAULT_PENDING_INTENT_TTL_SECONDS,
    ) -> dict[str, Any]:
        data = payload if isinstance(payload, Mapping) else {}
        geo_place_id = clean_text(
            data.get("geo_place_id") or data.get("geoPlaceId") or data.get("place_id") or "",
            120,
        )
        place_name = clean_text(
            data.get("place_name") or data.get("placeName") or data.get("geo_place_name") or "",
            120,
        )
        memory_id = clean_text(
            data.get("memory_id") or data.get("memoryId") or data.get("focus_memory") or "",
            120,
        )
        world_id = clean_text(data.get("world_id") or data.get("worldId") or "", 120)
        if not (geo_place_id or place_name or memory_id):
            return {
                "ok": False,
                "installed": True,
                "matched_count": 0,
                "reason": "empty_target",
            }

        raw_view = clean_text(data.get("view") or "atlas", 24).lower()
        view = "atlas" if raw_view not in {"atlas", "inspect"} else raw_view
        if view == "inspect" and (geo_place_id or place_name) and not data.get("force_inspect"):
            view = "atlas"

        raw_tab = clean_text(data.get("tab") or data.get("submode") or "vector", 20).lower()
        tab = "graph" if raw_tab == "graph" else "vector"

        raw_dim = clean_text(data.get("dim") or "3d", 10).lower()
        dim = "2d" if raw_dim == "2d" else "3d"

        source = clean_text(data.get("source") or "map_companion", 64) or "map_companion"

        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = DEFAULT_PENDING_INTENT_TTL_SECONDS
        ttl = max(MIN_PENDING_INTENT_TTL_SECONDS, min(MAX_PENDING_INTENT_TTL_SECONDS, ttl))

        matched_count = count_geo_matches_for_intent(
            store,
            geo_place_id=geo_place_id,
            place_name=place_name,
            memory_id=memory_id,
        )

        now_wall = time.time()
        now_mono = time.monotonic()
        intent_id = uuid.uuid4().hex[:12]
        record: dict[str, Any] = {
            "intent_id": intent_id,
            "source": source,
            "view": view,
            "tab": tab,
            "submode": tab,
            "dim": dim,
            "geo_place_id": geo_place_id,
            "place_name": place_name,
            "memory_id": memory_id,
            "world_id": world_id,
            "matched_count": matched_count,
            "created_at": round(now_wall, 3),
            "expires_at": round(now_wall + ttl, 3),
        }

        with self._lock:
            self._pending = record
            self._expires_mono = now_mono + ttl

        return {
            "ok": True,
            "installed": True,
            "matched_count": matched_count,
            "intent_id": intent_id,
            "ttl_seconds": ttl,
            "expires_at": record["expires_at"],
            "geo_place_id": geo_place_id,
            "place_name": place_name,
            "memory_id": memory_id,
            "world_id": world_id,
            "view": view,
            "tab": tab,
            "dim": dim,
        }

    def peek_intent(self) -> dict[str, Any] | None:
        now_mono = time.monotonic()
        with self._lock:
            if self._pending is None:
                return None
            if now_mono > self._expires_mono:
                self._pending = None
                self._expires_mono = 0.0
                return None
            return dict(self._pending)

    def consume_intent(self) -> dict[str, Any] | None:
        now_mono = time.monotonic()
        with self._lock:
            if self._pending is None:
                return None
            if now_mono > self._expires_mono:
                self._pending = None
                self._expires_mono = 0.0
                return None
            record = dict(self._pending)
            self._pending = None
            self._expires_mono = 0.0
            return record

    def clear(self) -> None:
        with self._lock:
            self._pending = None
            self._expires_mono = 0.0


def get_pending_atlas_intent_store(owner: Any) -> PendingAtlasIntentStore:
    """Resolve or lazily attach a per-service ``PendingAtlasIntentStore``."""
    target = getattr(owner, "service", None) or owner
    if target is None:
        return PendingAtlasIntentStore()
    existing = getattr(target, "_pending_atlas_intent_store", None)
    if isinstance(existing, PendingAtlasIntentStore):
        return existing
    with _STORE_ATTACH_LOCK:
        existing = getattr(target, "_pending_atlas_intent_store", None)
        if isinstance(existing, PendingAtlasIntentStore):
            return existing
        created = PendingAtlasIntentStore()
        try:
            setattr(target, "_pending_atlas_intent_store", created)
        except Exception:
            pass
        return created
