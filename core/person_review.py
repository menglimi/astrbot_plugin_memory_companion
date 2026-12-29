"""Non-sensitive social portrait dimensions (social_vibe & recurring_memes) and person pending-review API.

Provides:
  - Extraction of ``social_vibe`` (熟人相处氛围) & ``recurring_memes`` (标志性旧梗)
    from person profile dicts, assertions, and portrait facts;
  - Bot/platform-isolated low-confidence ``pending_review`` collection for
    ``GET /person`` and lock-free read-pool batch counts for ``GET /people``;
  - Strict ownership- and status-guarded 1-click ``approve`` / ``dismiss``
    persistence for ``POST /person/pending-review``.
"""

from __future__ import annotations

from contextlib import nullcontext
import sqlite3
import threading
from typing import Any, Mapping

from .models import clean_text, json_dumps, json_loads, utc_now

SOCIAL_TRAIT_DIMENSIONS: tuple[str, str] = ("social_vibe", "recurring_memes")
_PENDING_PORTRAIT_STATUSES: tuple[str, ...] = ("pending", "reconfirmation_pending", "candidate")

DIMENSION_LABELS_ZH: dict[str, str] = {
    "social_vibe": "相处氛围",
    "recurring_memes": "标志性旧梗",
    "preference": "喜好",
    "dislike": "雷区与不喜欢",
    "habit": "习惯",
    "occupation": "工作",
    "education": "学业",
    "schedule": "作息",
    "relation": "关系",
    "preferred_address": "称呼",
    "communication_preference": "聊天偏好",
    "dietary_restriction": "忌口",
    "user_profile": "人物印象",
    "user_preference": "喜好印象",
    "person_fact": "人物细节",
}


def _escape_like_literal(raw: str) -> str:
    return str(raw or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _portrait_person_clause(
    uid: str,
    *,
    platform: str = "",
) -> tuple[str, list[Any]]:
    """Build an escaped, platform-safe SQL predicate matching ``portrait_facts.person_id``."""
    clean_plat = clean_text(platform, 40)
    if clean_plat:
        # Match exact uid, exact platform:uid, or <prefix>:<platform>:<uid> with escaped wildcards.
        plat_uid = f"{clean_plat}:{uid}"
        escaped_plat_uid = _escape_like_literal(plat_uid)
        return (
            "(person_id = ? OR person_id = ? OR person_id LIKE ? ESCAPE '\\')",
            [uid, plat_uid, f"%:{escaped_plat_uid}"],
        )
    escaped_uid = _escape_like_literal(uid)
    return (
        "(person_id = ? OR person_id LIKE ? ESCAPE '\\')",
        [uid, f"%:{escaped_uid}"],
    )


def _portrait_person_matches(raw_person_id: str, uid: str, *, platform: str = "") -> bool:
    raw = clean_text(raw_person_id, 160)
    if not raw or not uid:
        return False
    clean_plat = clean_text(platform, 40)
    if clean_plat:
        return raw == uid or raw == f"{clean_plat}:{uid}" or raw.endswith(f":{clean_plat}:{uid}")
    return raw == uid or raw.endswith(f":{uid}")


def _collect_string_list(raw: Any, *, max_items: int = 8, max_len: int = 80) -> list[str]:
    out: list[str] = []
    if isinstance(raw, str):
        val = clean_text(raw, max_len)
        if val:
            out.append(val)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            val = clean_text(item, max_len)
            if val and val not in out:
                out.append(val)
            if len(out) >= max_items:
                break
    return out


def extract_social_traits(
    *,
    profile: Mapping[str, Any] | None = None,
    memories: list[Mapping[str, Any]] | None = None,
    portrait_rows: list[Mapping[str, Any]] | None = None,
    max_per_dim: int = 8,
) -> tuple[list[str], list[str]]:
    """Collect deduplicated ``(social_vibe, recurring_memes)`` strings for a person."""
    vibes: list[str] = []
    memes: list[str] = []

    def _add(target: list[str], value: Any) -> None:
        for item in _collect_string_list(value, max_items=max_per_dim):
            if item not in target and len(target) < max_per_dim:
                target.append(item)

    if isinstance(profile, Mapping):
        _add(vibes, profile.get("social_vibe"))
        _add(memes, profile.get("recurring_memes"))

    for row in portrait_rows or ():
        if not isinstance(row, Mapping):
            if hasattr(row, "keys"):
                row = dict(row)
            else:
                continue
        status = clean_text(row.get("status"), 32).lower()
        if status and status != "active":
            continue
        dim = clean_text(row.get("dimension"), 48).lower()
        claim = clean_text(row.get("claim_summary") or row.get("claim"), 80)
        if dim == "social_vibe" and claim:
            _add(vibes, claim)
        elif dim == "recurring_memes" and claim:
            _add(memes, claim)

    for mem in memories or ():
        if not isinstance(mem, Mapping):
            if hasattr(mem, "keys"):
                mem = dict(mem)
            else:
                continue
        rs = clean_text(mem.get("review_status"), 32).lower()
        if rs in {"pending", "rejected"}:
            continue
        meta = mem.get("metadata")
        if isinstance(meta, str):
            meta = json_loads(meta, {})
        if not isinstance(meta, Mapping):
            meta = {}
        dim = clean_text(meta.get("dimension") or meta.get("profile_dimension"), 48).lower()
        if dim == "social_vibe":
            _add(vibes, mem.get("content") or meta.get("claim"))
        elif dim == "recurring_memes":
            _add(memes, mem.get("content") or meta.get("claim"))
        _add(vibes, meta.get("social_vibe"))
        _add(memes, meta.get("recurring_memes"))

    return vibes, memes


def list_person_pending_reviews_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock | None = None,
    *,
    user_id: str,
    bot_id: str = "",
    platform: str = "",
    limit: int = 24,
) -> list[dict[str, Any]]:
    """Collect pending low-confidence memories and portrait facts strictly scoped by bot/platform."""
    uid = clean_text(user_id, 120)
    if not uid:
        return []
    clean_bot = clean_text(bot_id, 120)
    clean_plat = clean_text(platform, 40)
    cap = max(1, min(60, int(limit or 24)))
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    ctx_mgr = lock if lock is not None else nullcontext()
    with ctx_mgr:
        # 1. Pending memories linked via memory_person_links or direct subject_id
        has_mpl = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_person_links'"
            ).fetchone()
        )
        mem_rows: list[Any] = []
        if has_mpl:
            params: list[Any] = [uid]
            extra = ""
            if clean_bot == "__empty__":
                extra += " AND mpl.bot_id='' AND m.owner_bot_id=''"
            elif clean_bot:
                extra += " AND (mpl.bot_id='' OR mpl.bot_id=?) AND (m.owner_bot_id='' OR m.owner_bot_id=?)"
                params.extend([clean_bot, clean_bot])
            if clean_plat:
                extra += " AND (mpl.platform='' OR mpl.platform=?) AND (m.platform='' OR m.platform=?)"
                params.extend([clean_plat, clean_plat])
            mem_rows = list(
                conn.execute(
                    f"""
                    SELECT DISTINCT m.id, m.memory_type, m.content, m.confidence,
                                    m.metadata, m.occurred_at, m.created_at
                      FROM memory_person_links mpl
                      JOIN memories m ON m.id = mpl.memory_id
                     WHERE mpl.user_id = ?
                       AND m.review_status = 'pending'
                       AND m.lifecycle != 'archived'
                       AND COALESCE(m.validity_status, 'active') = 'active'
                       {extra}
                     ORDER BY m.occurred_at DESC, m.created_at DESC
                     LIMIT ?
                    """,
                    (*params, cap),
                ).fetchall()
            )
        if len(mem_rows) < cap:
            direct_params: list[Any] = [uid]
            direct_extra = ""
            if clean_bot == "__empty__":
                direct_extra += " AND owner_bot_id=''"
            elif clean_bot:
                direct_extra += " AND (owner_bot_id='' OR owner_bot_id=?)"
                direct_params.append(clean_bot)
            if clean_plat:
                direct_extra += " AND (platform='' OR platform=?)"
                direct_params.append(clean_plat)
            direct_rows = conn.execute(
                f"""
                SELECT id, memory_type, content, confidence, metadata, occurred_at, created_at
                  FROM memories
                 WHERE subject_id = ?
                   AND review_status = 'pending'
                   AND lifecycle != 'archived'
                   AND COALESCE(validity_status, 'active') = 'active'
                   {direct_extra}
                 ORDER BY occurred_at DESC, created_at DESC
                 LIMIT ?
                """,
                (*direct_params, cap),
            ).fetchall()
            mem_rows.extend(direct_rows)

        for r in mem_rows:
            mid = clean_text(r["id"], 120)
            if not mid or mid in seen_ids:
                continue
            seen_ids.add(mid)
            meta = json_loads(r["metadata"], {}) if r["metadata"] else {}
            if not isinstance(meta, dict):
                meta = {}
            dim = clean_text(meta.get("dimension") or meta.get("profile_dimension") or r["memory_type"], 48).lower()
            items.append(
                {
                    "id": mid,
                    "kind": "memory",
                    "dimension": dim or "person_fact",
                    "dimension_label": DIMENSION_LABELS_ZH.get(dim, "待确认印象"),
                    "content": clean_text(r["content"], 260),
                    "confidence": round(float(r["confidence"] or 0.0), 3),
                    "evidence_preview": clean_text(meta.get("evidence_excerpt") or meta.get("reverify_reason") or "", 140),
                    "occurred_at": clean_text(r["occurred_at"] or r["created_at"], 80),
                }
            )
            if len(items) >= cap:
                break

        # 2. Pending / low-confidence portrait_facts awaiting confirmation
        if len(items) < cap:
            has_pf = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portrait_facts'"
                ).fetchone()
            )
            if has_pf:
                pf_clause, pf_params = _portrait_person_clause(uid, platform=clean_plat)
                pf_rows = conn.execute(
                    f"""
                    SELECT id, person_id, dimension, claim_summary, confidence, last_evidence_at, created_at, status
                      FROM portrait_facts
                     WHERE {pf_clause}
                       AND status IN ('pending', 'reconfirmation_pending', 'candidate')
                     ORDER BY updated_at DESC
                     LIMIT ?
                    """,
                    (*pf_params, cap - len(items)),
                ).fetchall()
                for pr in pf_rows:
                    pid = clean_text(pr["id"], 120)
                    if not pid or pid in seen_ids:
                        continue
                    if not _portrait_person_matches(str(pr["person_id"] or ""), uid, platform=clean_plat):
                        continue
                    seen_ids.add(pid)
                    dim = clean_text(pr["dimension"], 48).lower()
                    items.append(
                        {
                            "id": pid,
                            "kind": "portrait_fact",
                            "dimension": dim or "user_profile",
                            "dimension_label": DIMENSION_LABELS_ZH.get(dim, "人物画像"),
                            "content": clean_text(pr["claim_summary"], 260),
                            "confidence": round(float(pr["confidence"] or 0.0), 3),
                            "evidence_preview": "",
                            "occurred_at": clean_text(pr["last_evidence_at"] or pr["created_at"], 80),
                        }
                    )
    return items


def query_person_traits_and_pending_counts_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock | None,
    user_ids: list[str],
    *,
    bot_id: str = "",
    platform: str = "",
) -> dict[str, dict[str, Any]]:
    """Batch-fetch ``pending_review_count``, ``social_vibe``, and ``recurring_memes`` for ``GET /people``.

    Accepts a dedicated read-pool connection with ``lock=None`` so ``GET /people``
    never acquires the store write lock. Filters strictly by ``user_ids``,
    ``bot_id``, and ``platform`` with ZERO global unfiltered table scan.
    """
    clean_uids = list(dict.fromkeys(clean_text(u, 120) for u in user_ids if clean_text(u, 120)))
    if not clean_uids:
        return {}
    clean_bot = clean_text(bot_id, 120)
    clean_plat = clean_text(platform, 40)
    out: dict[str, dict[str, Any]] = {
        uid: {"pending_review_count": 0, "social_vibe": [], "recurring_memes": []}
        for uid in clean_uids
    }
    marks = ",".join("?" for _ in clean_uids)
    ctx_mgr = lock if lock is not None else nullcontext()
    with ctx_mgr:
        # 1. Direct pending counts from memories (strictly bot/platform scoped).
        mem_params: list[Any] = list(clean_uids)
        mem_extra = ""
        if clean_bot == "__empty__":
            mem_extra += " AND owner_bot_id=''"
        elif clean_bot:
            mem_extra += " AND (owner_bot_id='' OR owner_bot_id=?)"
            mem_params.append(clean_bot)
        if clean_plat:
            mem_extra += " AND (platform='' OR platform=?)"
            mem_params.append(clean_plat)
        rows = conn.execute(
            f"""
            SELECT subject_id, COUNT(*) AS n
              FROM memories
             WHERE subject_id IN ({marks})
               AND review_status = 'pending'
               AND lifecycle != 'archived'
               AND COALESCE(validity_status, 'active') = 'active'
               {mem_extra}
             GROUP BY subject_id
            """,
            mem_params,
        ).fetchall()
        for r in rows:
            uid = clean_text(r["subject_id"], 120)
            if uid in out:
                out[uid]["pending_review_count"] += int(r["n"] or 0)

        # 2. Linked pending counts from memory_person_links (excluding already-counted subject_id).
        has_mpl = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_person_links'"
            ).fetchone()
        )
        if has_mpl:
            mpl_params: list[Any] = list(clean_uids)
            mpl_extra = ""
            if clean_bot == "__empty__":
                mpl_extra += " AND mpl.bot_id='' AND m.owner_bot_id=''"
            elif clean_bot:
                mpl_extra += " AND (mpl.bot_id='' OR mpl.bot_id=?) AND (m.owner_bot_id='' OR m.owner_bot_id=?)"
                mpl_params.extend([clean_bot, clean_bot])
            if clean_plat:
                mpl_extra += " AND (mpl.platform='' OR mpl.platform=?) AND (m.platform='' OR m.platform=?)"
                mpl_params.extend([clean_plat, clean_plat])
            mpl_rows = conn.execute(
                f"""
                SELECT mpl.user_id, COUNT(DISTINCT m.id) AS n
                  FROM memory_person_links mpl
                  JOIN memories m ON m.id = mpl.memory_id
                 WHERE mpl.user_id IN ({marks})
                   AND m.subject_id != mpl.user_id
                   AND m.review_status = 'pending'
                   AND m.lifecycle != 'archived'
                   AND COALESCE(m.validity_status, 'active') = 'active'
                   {mpl_extra}
                 GROUP BY mpl.user_id
                """,
                mpl_params,
            ).fetchall()
            for r in mpl_rows:
                uid = clean_text(r["user_id"], 120)
                if uid in out:
                    out[uid]["pending_review_count"] += int(r["n"] or 0)

        # 3. Portrait facts strictly scoped to the requested user_ids (NO global LIMIT 500 scan!).
        has_pf = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portrait_facts'"
            ).fetchone()
        )
        if has_pf:
            # Batch per-user escaped clauses in chunks of 40 to stay well under SQLite variable limits.
            for start in range(0, len(clean_uids), 40):
                chunk_uids = clean_uids[start : start + 40]
                or_clauses: list[str] = []
                pf_params: list[Any] = []
                for uid in chunk_uids:
                    clause, cparams = _portrait_person_clause(uid, platform=clean_plat)
                    or_clauses.append(clause)
                    pf_params.extend(cparams)
                pf_rows = conn.execute(
                    f"""
                    SELECT person_id, dimension, claim_summary, status
                      FROM portrait_facts
                     WHERE ({' OR '.join(or_clauses)})
                       AND (
                           dimension IN ('social_vibe', 'recurring_memes')
                           OR status IN ('pending', 'reconfirmation_pending', 'candidate')
                       )
                    """,
                    pf_params,
                ).fetchall()
                for pr in pf_rows:
                    raw_pid = clean_text(pr["person_id"], 160)
                    matched_uid = ""
                    for uid in chunk_uids:
                        if _portrait_person_matches(raw_pid, uid, platform=clean_plat):
                            matched_uid = uid
                            break
                    if not matched_uid or matched_uid not in out:
                        continue
                    status = clean_text(pr["status"], 32).lower()
                    dim = clean_text(pr["dimension"], 48).lower()
                    claim = clean_text(pr["claim_summary"], 80)
                    if status in _PENDING_PORTRAIT_STATUSES:
                        out[matched_uid]["pending_review_count"] += 1
                    elif status == "active" and claim:
                        if dim == "social_vibe" and claim not in out[matched_uid]["social_vibe"]:
                            out[matched_uid]["social_vibe"].append(claim)
                        elif dim == "recurring_memes" and claim not in out[matched_uid]["recurring_memes"]:
                            out[matched_uid]["recurring_memes"].append(claim)
    return out


def hydrate_person_detail_traits_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock | None,
    detail: dict[str, Any],
    *,
    profile: Mapping[str, Any] | None,
    memories: Any,
    user_id: str,
    bot_id: str = "",
    platform: str = "",
) -> None:
    """Attach ``pending_review``, ``social_vibe``, and ``recurring_memes`` to ``GET /person``."""
    uid = clean_text(user_id, 120)
    clean_plat = clean_text(platform, 40)
    portrait_rows: list[Any] = []
    ctx_mgr = lock if lock is not None else nullcontext()
    if uid:
        with ctx_mgr:
            has_pf = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portrait_facts'"
                ).fetchone()
            )
            if has_pf:
                pf_clause, pf_params = _portrait_person_clause(uid, platform=clean_plat)
                portrait_rows = conn.execute(
                    f"SELECT person_id, dimension, claim_summary, status FROM portrait_facts "
                    f"WHERE {pf_clause} AND dimension IN ('social_vibe','recurring_memes') AND status='active'",
                    pf_params,
                ).fetchall()
                portrait_rows = [
                    r for r in portrait_rows
                    if _portrait_person_matches(str(r["person_id"] or ""), uid, platform=clean_plat)
                ]
    vibes, memes = extract_social_traits(profile=profile, memories=memories, portrait_rows=portrait_rows)
    detail["pending_review"] = list_person_pending_reviews_sync(
        conn, lock, user_id=uid, bot_id=bot_id, platform=clean_plat
    )
    detail["social_vibe"] = vibes
    detail["recurring_memes"] = memes


def resolve_pending_review_sync(
    conn: sqlite3.Connection,
    lock: threading.RLock,
    *,
    item_id: str,
    action: str,
    kind: str = "",
    user_id: str = "",
    bot_id: str = "",
    platform: str = "",
) -> dict[str, Any]:
    """Approve or dismiss a pending low-confidence memory or portrait fact with strict guards.

    Enforces:
      - Ownership check against ``user_id`` (plus ``bot_id`` / ``platform`` when supplied);
      - Precondition check that the target is currently ``pending`` (memories) or
        ``pending``/``reconfirmation_pending``/``candidate`` (portrait_facts) so
        already-approved or archived items can never be overwritten;
      - Returns the actual applied DB status (``approved``/``rejected`` for memory,
        ``active``/``revoked`` for portrait_fact).
    """
    iid = clean_text(item_id, 120)
    act = clean_text(action, 24).lower()
    if act in {"accept", "confirm", "approved"}:
        act = "approve"
    elif act in {"reject", "ignore", "rejected"}:
        act = "dismiss"
    if not iid or act not in {"approve", "dismiss"}:
        return {"ok": False, "status": 400, "error": "invalid id or action (approve|dismiss)"}

    now_iso = utc_now()
    norm_kind = clean_text(kind, 32).lower()
    req_uid = clean_text(user_id, 120)
    req_bot = clean_text(bot_id, 120)
    req_plat = clean_text(platform, 40)
    new_mem_status = "approved" if act == "approve" else "rejected"
    new_pf_status = "active" if act == "approve" else "revoked"
    updated_kind = ""
    applied_status = ""
    found_uid = req_uid

    with lock:
        if norm_kind in {"", "memory"}:
            row = conn.execute(
                "SELECT id, subject_id, owner_bot_id, platform, review_status, lifecycle, validity_status, metadata "
                "FROM memories WHERE id=?",
                (iid,),
            ).fetchone()
            if row is not None:
                # 1. Verify ownership (user_id + bot_id + platform)
                row_subject = clean_text(row["subject_id"], 120)
                row_bot = clean_text(row["owner_bot_id"], 120)
                row_plat = clean_text(row["platform"], 40)
                if req_bot and row_bot and row_bot != req_bot:
                    return {"ok": False, "status": 403, "error": "review item does not belong to requested bot"}
                if req_plat and row_plat and row_plat != req_plat:
                    return {"ok": False, "status": 403, "error": "review item does not belong to requested platform"}
                if req_uid:
                    owns = row_subject == req_uid
                    if not owns:
                        has_mpl = bool(
                            conn.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_person_links'"
                            ).fetchone()
                        )
                        if has_mpl:
                            link = conn.execute(
                                "SELECT 1 FROM memory_person_links WHERE memory_id=? AND user_id=? LIMIT 1",
                                (iid, req_uid),
                            ).fetchone()
                            owns = link is not None
                    if not owns:
                        return {"ok": False, "status": 403, "error": "review item does not belong to requested user"}
                # 2. Enforce pending + active precondition (never clobber approved/archived memories)
                cur_rs = clean_text(row["review_status"], 32).lower()
                cur_lc = clean_text(row["lifecycle"], 32).lower()
                cur_vs = clean_text(row["validity_status"] or "active", 32).lower()
                if cur_rs != "pending" or cur_lc == "archived" or cur_vs != "active":
                    return {"ok": False, "status": 409, "error": f"memory is not pending review (status={cur_rs or 'unknown'})"}

                found_uid = found_uid or row_subject
                meta = json_loads(row["metadata"], {}) if row["metadata"] else {}
                if not isinstance(meta, dict):
                    meta = {}
                meta["reviewed_at"] = now_iso
                meta["review_action"] = act
                if act == "approve":
                    meta["manually_verified"] = True
                cur = conn.execute(
                    "UPDATE memories SET review_status=?, metadata=?, updated_at=? "
                    "WHERE id=? AND review_status='pending' AND lifecycle!='archived'",
                    (new_mem_status, json_dumps(meta), now_iso, iid),
                )
                if cur.rowcount != 1:
                    return {"ok": False, "status": 409, "error": "memory review state changed concurrently"}
                conn.commit()
                updated_kind = "memory"
                applied_status = new_mem_status

        if not updated_kind and norm_kind in {"", "portrait_fact"}:
            has_pf = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portrait_facts'"
                ).fetchone()
            )
            if has_pf:
                prow = conn.execute(
                    "SELECT id, person_id, status FROM portrait_facts WHERE id=?",
                    (iid,),
                ).fetchone()
                if prow is not None:
                    raw_pid = clean_text(prow["person_id"], 160)
                    if req_uid and not _portrait_person_matches(raw_pid, req_uid, platform=req_plat):
                        return {"ok": False, "status": 403, "error": "portrait fact does not belong to requested user"}
                    cur_status = clean_text(prow["status"], 32).lower()
                    if cur_status not in _PENDING_PORTRAIT_STATUSES:
                        return {"ok": False, "status": 409, "error": f"portrait fact is not pending review (status={cur_status or 'unknown'})"}
                    found_uid = found_uid or (raw_pid.rsplit(":", 1)[-1] if ":" in raw_pid else raw_pid)
                    cur = conn.execute(
                        "UPDATE portrait_facts SET status=?, updated_at=? "
                        "WHERE id=? AND status IN ('pending', 'reconfirmation_pending', 'candidate')",
                        (new_pf_status, now_iso, iid),
                    )
                    if cur.rowcount != 1:
                        return {"ok": False, "status": 409, "error": "portrait fact review state changed concurrently"}
                    conn.commit()
                    updated_kind = "portrait_fact"
                    applied_status = new_pf_status

    if not updated_kind:
        return {"ok": False, "status": 404, "error": "pending review item not found"}

    remaining = (
        len(
            list_person_pending_reviews_sync(
                conn, lock, user_id=found_uid, bot_id=req_bot, platform=req_plat
            )
        )
        if found_uid
        else 0
    )
    return {
        "ok": True,
        "id": iid,
        "kind": updated_kind,
        "action": act,
        "review_status": applied_status,
        "remaining_count": remaining,
    }
