"""Cross-platform confirmed identity alignment helpers (#308 Phase A).

Strictly honors user-confirmed ``identity_alias.json`` mappings when
``identity.merge_platform_accounts`` is enabled. Zero automatic nickname
guessing and strict group-chat privacy isolation:

1. Private ``_person_snapshot_sync`` and ``_identity_relation_sync`` fall back
   across confirmed alias IDs when the current platform only holds an empty
   shell or no row yet.
2. ``earliest_first_seen`` aggregates the earliest active memory date across
   all confirmed platform identities (respecting ``persona_id`` isolation and
   explicit ``memory_acl_rules`` DENY rules), so migrating QQ -> Telegram keeps
   the original acquaintance date.
3. ``person_weight`` resolves confirmed alias weights (preferring manual
   overrides, then highest effective weight) so one person is not split into
   separate relationship tiers across platforms.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from .identity import identity_alias_group, identity_merge_enabled
from .models import clean_text, json_dumps, json_loads
from .person_weight import clamp_weight
from .scope_envelope import normalize_platform_family


def _extract_day(value: Any) -> str:
    text = clean_text(value, 40)
    if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
        return text[:10]
    return ""


def _parse_aliases(raw: Any) -> list[str]:
    if isinstance(raw, str):
        parsed = json_loads(raw, [])
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        parsed = []
    out: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        val = clean_text(item, 80)
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _parse_profile(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        parsed = json_loads(raw, {})
    elif isinstance(raw, dict):
        parsed = dict(raw)
    else:
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def resolve_private_subject_alias_ids(
    user_id: str,
    *,
    allow_cross_platform: bool,
) -> tuple[str, tuple[str, ...]]:
    cleaned = clean_text(user_id, 120)
    if not cleaned:
        return "", ()
    if not allow_cross_platform or not identity_merge_enabled():
        return cleaned, (cleaned,)
    return identity_alias_group(cleaned)


def resolve_snapshot_identity_row(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    platform: str,
    allow_cross_platform: bool,
    env: Any = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Resolve user identity row; prefers operator-confirmed private_card_links, then confirmed aliases."""
    linked_identity = None
    if env is not None and allow_cross_platform:
        from .storage.private_cards import private_card_identity
        try:
            linked_identity = private_card_identity(conn, env, user_id)
        except sqlite3.Error:
            linked_identity = None
    if linked_identity is not None:
        return dict(linked_identity), True

    sql = "SELECT * FROM identities WHERE entity_kind='user' AND entity_id=?"
    params: list[Any] = [user_id]
    if platform:
        sql += " AND platform=?"
        params.append(platform)
    sql += " ORDER BY confidence DESC, updated_at DESC LIMIT 1"
    exact_row = conn.execute(sql, params).fetchone()
    base = dict(exact_row) if exact_row is not None else None

    if not allow_cross_platform or not identity_merge_enabled():
        return base, False

    canonical_id, alias_ids = identity_alias_group(user_id)
    if len(alias_ids) <= 1 and base is not None:
        other_rows = conn.execute(
            "SELECT * FROM identities WHERE entity_kind='user' AND entity_id=? ORDER BY confidence DESC, updated_at DESC",
            (canonical_id,),
        ).fetchall()
    else:
        marks = ",".join("?" for _ in alias_ids)
        other_rows = conn.execute(
            f"SELECT * FROM identities WHERE entity_kind='user' AND entity_id IN ({marks}) "
            "ORDER BY confidence DESC, updated_at DESC",
            list(alias_ids),
        ).fetchall()
    if not other_rows:
        return base, False

    candidates = [dict(r) for r in other_rows]
    plat_cf = clean_text(platform, 40).casefold()

    def _richness(item: dict[str, Any]) -> tuple[int, int, int, int, float, str]:
        eid = clean_text(item.get("entity_id"), 120)
        r_plat = clean_text(item.get("platform"), 40).casefold()
        prof = _parse_profile(item.get("profile"))
        has_rel = 1 if (clean_text(prof.get("relation_label"), 40) or clean_text(prof.get("relation_address"), 60)) else 0
        has_name = 1 if clean_text(item.get("display_name"), 80) else 0
        is_canonical = 1 if eid == canonical_id else 0
        same_plat = 1 if (plat_cf and r_plat == plat_cf) else 0
        conf = float(item.get("confidence") or 0.0)
        return (has_rel, has_name, is_canonical, same_plat, conf, clean_text(item.get("updated_at"), 64))

    ordered = sorted(candidates, key=_richness, reverse=True)
    merged = dict(base) if base is not None else dict(ordered[0])
    merged_profile = _parse_profile(merged.get("profile"))
    merged_aliases = _parse_aliases(merged.get("aliases"))
    seen_aliases = set(merged_aliases)

    for cand in ordered:
        if not clean_text(merged.get("display_name"), 80) and clean_text(cand.get("display_name"), 80):
            merged["display_name"] = cand["display_name"]
        if not clean_text(merged.get("person_id"), 80) and clean_text(cand.get("person_id"), 80):
            merged["person_id"] = cand["person_id"]
        for alias in _parse_aliases(cand.get("aliases")):
            if alias not in seen_aliases:
                seen_aliases.add(alias)
                merged_aliases.append(alias)
        cand_name = clean_text(cand.get("display_name"), 80)
        if cand_name and cand_name not in seen_aliases and cand_name != clean_text(merged.get("display_name"), 80):
            seen_aliases.add(cand_name)
            merged_aliases.append(cand_name)
        cand_prof = _parse_profile(cand.get("profile"))
        for k, v in cand_prof.items():
            if k not in merged_profile or merged_profile[k] in ("", None, [], {}):
                if v not in ("", None, [], {}):
                    merged_profile[k] = v

    if isinstance(merged.get("aliases"), str) or base is None or "aliases" in merged:
        merged["aliases"] = json_dumps(merged_aliases)
    merged["profile"] = json_dumps(merged_profile)
    return merged, False


def resolve_private_identity_relation(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    kind: str,
    platform: str,
    owner_bot_id: str,
    persona_id: str,
    scope: str,
    group_id: str,
    is_group: bool,
    is_private: bool,
    relation_keys: tuple[str, ...],
) -> dict[str, Any]:
    """Read identity_relations strictly by scope; in private mode with merge enabled, fall back across confirmed aliases."""
    row = conn.execute(
        """
        SELECT relation_label, relation_address, relation_note,
               relation_source, relation_seen_at
        FROM identity_relations
        WHERE platform=? AND entity_kind=? AND entity_id=?
          AND owner_bot_id=? AND persona_id=? AND scope=? AND group_id=?
        LIMIT 1
        """,
        (platform, kind, entity_id, owner_bot_id, persona_id, scope, group_id),
    ).fetchone()
    if row is not None:
        return {k: clean_text(row[k], 120) for k in relation_keys if clean_text(row[k], 120)}

    if is_group:
        return {}

    if is_private and kind == "user" and identity_merge_enabled():
        canonical_id, alias_ids = identity_alias_group(entity_id)
        marks = ",".join("?" for _ in alias_ids)
        clean_persona = clean_text(persona_id, 120)
        cur_plat_family = normalize_platform_family(platform)
        if clean_persona:
            rows = conn.execute(
                f"""
                SELECT entity_id, platform, owner_bot_id, relation_label, relation_address,
                       relation_note, relation_source, relation_seen_at, updated_at
                FROM identity_relations
                WHERE entity_kind='user' AND entity_id IN ({marks})
                  AND persona_id=? AND scope='private'
                """,
                [*alias_ids, clean_persona],
            ).fetchall()
            # Same-platform different-bot rows must never bleed across bots even when persona_id matches.
            if owner_bot_id and cur_plat_family:
                rows = [
                    r
                    for r in rows
                    if clean_text(r["owner_bot_id"], 120) == owner_bot_id
                    or normalize_platform_family(r["platform"]) != cur_plat_family
                ]
        else:
            # When persona_id is empty, strictly require same owner_bot_id to avoid cross-bot leaks.
            rows = conn.execute(
                f"""
                SELECT entity_id, platform, owner_bot_id, relation_label, relation_address,
                       relation_note, relation_source, relation_seen_at, updated_at
                FROM identity_relations
                WHERE entity_kind='user' AND entity_id IN ({marks})
                  AND owner_bot_id=? AND persona_id='' AND scope='private'
                """,
                [*alias_ids, owner_bot_id],
            ).fetchall()
        if rows:
            def _rel_rank(item: Any) -> tuple[int, int, int, str]:
                has_core = 1 if (clean_text(item["relation_label"], 120) or clean_text(item["relation_address"], 120)) else 0
                is_canon = 1 if clean_text(item["entity_id"], 120) == canonical_id else 0
                same_bot = 1 if clean_text(item["owner_bot_id"], 120) == owner_bot_id else 0
                return (has_core, is_canon, same_bot, clean_text(item["updated_at"] or item["relation_seen_at"], 64))

            best = max(rows, key=_rel_rank)
            extracted = {k: clean_text(best[k], 120) for k in relation_keys if clean_text(best[k], 120)}
            if extracted:
                return extracted

    if is_private and not persona_id:
        legacy_row = conn.execute(
            "SELECT profile FROM identities "
            "WHERE platform=? AND entity_kind=? AND entity_id=? "
            "ORDER BY updated_at DESC LIMIT 1",
            (platform, kind, entity_id),
        ).fetchone()
        if legacy_row is not None:
            legacy_profile = json_loads(legacy_row["profile"], {})
            if isinstance(legacy_profile, dict):
                return {
                    k: clean_text(legacy_profile.get(k), 120)
                    for k in relation_keys
                    if clean_text(legacy_profile.get(k), 120)
                }
        if kind == "user" and identity_merge_enabled():
            merged, _ = resolve_snapshot_identity_row(
                conn, user_id=entity_id, platform=platform, allow_cross_platform=True
            )
            if merged is not None:
                prof = _parse_profile(merged.get("profile"))
                return {k: clean_text(prof.get(k), 120) for k in relation_keys if clean_text(prof.get(k), 120)}
    return {}


def query_earliest_first_seen(
    conn: sqlite3.Connection,
    *,
    local_earliest: str,
    alias_ids: tuple[str, ...],
    allow_cross_platform: bool,
    persona_clause: str,
    persona_params: Sequence[Any],
    hide_pending: bool,
    include_raw_events: bool,
    denied_private_ids: set[str],
    denied_group_ids: set[str],
    linked_entity_id: str = "",
    allow_group_public_in_private: bool = False,
    allowed_group_ids: set[str] | frozenset[str] = frozenset(),
    bot_id: str = "",
    bot_clause: str = "",
    bot_params: Sequence[Any] = (),
    platform_match_values: Sequence[str] = (),
    persona_id: str = "",
) -> str:
    """Compute earliest interaction date (YYYY-MM-DD), scanning linked platform identities in private mode."""
    best = _extract_day(local_earliest)
    if not allow_cross_platform or (not identity_merge_enabled() and not linked_entity_id):
        return best
    pool = list(alias_ids)
    if linked_entity_id and linked_entity_id not in pool:
        pool.append(linked_entity_id)
    allowed_ids = [aid for aid in pool if aid and aid not in denied_private_ids]
    if not allowed_ids:
        return best
    marks = ",".join("?" for _ in allowed_ids)
    where = (
        f"subject_id IN ({marks}) AND lifecycle!='archived' "
        "AND COALESCE(validity_status, 'active') = 'active' "
        "AND COALESCE(sensitivity, 'internal') != 'restricted'"
    )
    params: list[Any] = list(allowed_ids)
    # Enforce private visibility + group allowlist rules (never leak bot_self, internal, or unauthorized groups).
    if allow_group_public_in_private:
        where += " AND COALESCE(visibility, '') IN ('private_pair', 'shareable', 'group_public')"
    else:
        clean_allowed_groups = sorted(
            {clean_text(g, 120) for g in (allowed_group_ids or ()) if clean_text(g, 120) and clean_text(g, 120) not in denied_group_ids}
        )
        if clean_allowed_groups:
            g_marks = ",".join("?" for _ in clean_allowed_groups)
            where += (
                " AND (COALESCE(visibility, '') IN ('private_pair', 'shareable') "
                f"OR (COALESCE(visibility, '') = 'group_public' AND COALESCE(scope, '')='group' AND COALESCE(group_id, '') IN ({g_marks})))"
            )
            params.extend(clean_allowed_groups)
        else:
            where += " AND COALESCE(visibility, '') IN ('private_pair', 'shareable')"
    if hide_pending:
        where += " AND COALESCE(review_status, '') != 'pending'"
    if not include_raw_events:
        where += " AND COALESCE(lifecycle, '') != 'raw_event'"
    clean_persona = clean_text(persona_id, 120)
    if persona_clause:
        where += persona_clause
        params.extend(persona_params)
    if not clean_persona:
        # Without persona scoping, strictly scope to owner_bot_id so separate bots never leak dates.
        if bot_clause:
            where += bot_clause
            params.extend(bot_params)
        elif bot_id:
            where += " AND COALESCE(owner_bot_id, '') = ?"
            params.append(bot_id)
        else:
            where += " AND COALESCE(owner_bot_id, '') = ''"
    elif bot_id:
        # Even with persona_id set, two distinct bots on the same platform never bleed dates,
        # and legacy persona_id=''/'legacy' rows (if include_legacy_persona=True) remain scoped to owner_bot_id.
        if platform_match_values:
            plat_vals = [clean_text(p, 40).casefold() for p in platform_match_values if clean_text(p, 40)]
            if plat_vals:
                p_marks = ",".join("?" for _ in plat_vals)
                where += (
                    f" AND NOT (LOWER(COALESCE(platform, '')) IN ({p_marks}) "
                    "AND COALESCE(owner_bot_id, '') != '' AND owner_bot_id != ?)"
                )
                params.extend(plat_vals)
                params.append(bot_id)
        where += (
            " AND (CASE WHEN json_valid(metadata) "
            "THEN COALESCE(json_extract(metadata, '$.persona_id'), '') ELSE '' END NOT IN ('', 'legacy') "
            "OR COALESCE(owner_bot_id, '') = ?)"
        )
        params.append(bot_id)
    for gid in sorted(denied_group_ids):
        where += " AND NOT (COALESCE(scope, '')='group' AND COALESCE(group_id, '')=?)"
        params.append(gid)
    row = conn.execute(
        f"SELECT MIN(COALESCE(NULLIF(occurred_at, ''), created_at)) AS earliest_at FROM memories WHERE {where}",
        params,
    ).fetchone()
    cross_day = _extract_day(row["earliest_at"]) if row is not None else ""
    if cross_day and (not best or cross_day < best):
        best = cross_day
    return best


def _bot_has_persona_link_for_aliases(
    conn: sqlite3.Connection,
    *,
    candidate_bot_id: str,
    persona_id: str,
    alias_ids: Sequence[str],
) -> bool:
    """Return True when ``candidate_bot_id`` holds private relation or active memory evidence for ``persona_id``."""
    clean_bot = clean_text(candidate_bot_id, 120)
    clean_persona = clean_text(persona_id, 120)
    ids = [clean_text(a, 120) for a in alias_ids if clean_text(a, 120)]
    if not clean_bot or not clean_persona or not ids:
        return False
    marks = ",".join("?" for _ in ids)
    try:
        rel = conn.execute(
            f"""
            SELECT 1 FROM identity_relations
            WHERE entity_kind='user' AND entity_id IN ({marks})
              AND owner_bot_id=? AND persona_id=? AND scope='private'
            LIMIT 1
            """,
            [*ids, clean_bot, clean_persona],
        ).fetchone()
        if rel is not None:
            return True
    except sqlite3.Error:
        pass
    try:
        mem = conn.execute(
            f"""
            SELECT 1 FROM memories
            WHERE subject_id IN ({marks})
              AND owner_bot_id=?
              AND lifecycle != 'archived'
              AND COALESCE(validity_status, 'active') = 'active'
              AND (CASE WHEN json_valid(metadata) THEN COALESCE(json_extract(metadata, '$.persona_id'), '') ELSE '' END) = ?
            LIMIT 1
            """,
            [*ids, clean_bot, clean_persona],
        ).fetchone()
        return mem is not None
    except sqlite3.Error:
        return False


def query_person_weight_alias_rows(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    platform_match_values: tuple[str, ...],
    bot_id: str,
    platform: str = "",
    persona_id: str = "",
) -> list[dict[str, Any]]:
    """Fetch person_weights rows for ``user_id``, expanding across confirmed cross-platform aliases with bot/persona isolation."""
    merge_on = identity_merge_enabled()
    canonical_id, alias_ids = identity_alias_group(user_id) if merge_on else (user_id, (user_id,))
    ids = alias_ids or (user_id,)
    id_marks = ",".join("?" for _ in ids)

    if platform_match_values:
        plat_marks = ",".join("?" for _ in platform_match_values)
        rows = conn.execute(
            f"SELECT * FROM person_weights WHERE bot_id=? AND user_id IN ({id_marks}) AND platform IN ({plat_marks})",
            [bot_id, *ids, *platform_match_values],
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT * FROM person_weights WHERE bot_id=? AND user_id IN ({id_marks})",
            [bot_id, *ids],
        ).fetchall()
    results = [dict(row) for row in rows]
    if not merge_on:
        return results

    seen_keys = {
        (clean_text(r.get("bot_id"), 120), clean_text(r.get("platform"), 40), clean_text(r.get("user_id"), 120))
        for r in results
    }
    clean_bot = clean_text(bot_id, 120)
    clean_persona = clean_text(persona_id, 120)
    cur_plat_values = {clean_text(v, 40).casefold() for v in platform_match_values if clean_text(v, 40)}
    cur_plat_family = normalize_platform_family(platform)
    if len(ids) > 1 or canonical_id != user_id:
        extra_rows = conn.execute(
            f"""
            SELECT * FROM person_weights
            WHERE user_id IN ({id_marks})
              AND (weight > 0 OR correction != 0 OR COALESCE(NULLIF(TRIM(source), ''), 'auto') != 'auto')
            """,
            list(ids),
        ).fetchall()
        verified_bots: dict[str, bool] = {}
        for row in extra_rows:
            item = dict(row)
            row_bot = clean_text(item.get("bot_id"), 120)
            row_plat = clean_text(item.get("platform"), 40)
            row_uid = clean_text(item.get("user_id"), 120)
            key = (row_bot, row_plat, row_uid)
            if key in seen_keys:
                continue
            if row_bot != clean_bot:
                # Never inherit another bot's weight on the same platform family.
                row_plat_cf = row_plat.casefold()
                row_plat_family = normalize_platform_family(row_plat)
                if (
                    (cur_plat_values and row_plat_cf in cur_plat_values)
                    or (cur_plat_family and row_plat_family == cur_plat_family)
                ):
                    continue
                # Across platforms with a different bot_id, require matching persona_id evidence.
                if not clean_persona:
                    continue
                allowed_bot = verified_bots.get(row_bot)
                if allowed_bot is None:
                    allowed_bot = _bot_has_persona_link_for_aliases(
                        conn,
                        candidate_bot_id=row_bot,
                        persona_id=clean_persona,
                        alias_ids=ids,
                    )
                    verified_bots[row_bot] = allowed_bot
                if not allowed_bot:
                    continue
            seen_keys.add(key)
            results.append(item)
    return results


def prefer_linked_alias_weight(
    best_existing: dict[str, Any] | None,
    refreshed: dict[str, Any],
    *,
    to_dict_fn: Any,
) -> dict[str, Any]:
    """Keep stronger linked cross-platform alias weight when local platform only has fewer memories."""
    if not identity_merge_enabled() or best_existing is None:
        return refreshed
    existing_w = clamp_weight(best_existing.get("weight"))
    refreshed_w = clamp_weight(refreshed.get("weight"))
    if existing_w > refreshed_w:
        return to_dict_fn(best_existing)
    return refreshed
