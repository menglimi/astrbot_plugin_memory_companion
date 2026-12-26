"""Operator-confirmed, reversible private card references. Never copy memory rows."""
from __future__ import annotations

import sqlite3
from typing import Any

from ..identity import canonical_user_id, session_target_id
from ..models import clean_text, json_loads
from ..scope_envelope import ScopeEnvelope, normalize_platform_family


def private_card_options(
    conn: sqlite3.Connection, source_user: str, bot_id: str = "",
) -> list[dict[str, Any]]:
    """Show active links even when the operator has removed the alias."""
    target_user = canonical_user_id(source_user)
    options = []
    rows = conn.execute(
        """
        SELECT src.id AS source_id, src.platform AS source_platform,
               dst.id AS target_id, dst.platform AS target_platform,
               dst.entity_id AS target_user, dst.display_name, dst.profile,
               link.bot_id, link.created_at
        FROM private_card_links link
        JOIN identities src ON src.id=link.source_id
        JOIN identities dst ON dst.id=link.target_id
        WHERE src.entity_id=? AND (?='' OR link.bot_id=?)
        """,
        (source_user, bot_id, bot_id),
    ).fetchall()
    linked = {(row["source_id"], row["bot_id"]) for row in rows}
    if target_user != source_user and canonical_user_id(target_user) == target_user:
        # The alias selects the account. The operator selects the exact two
        # identities and bot, including a legacy source with no platform.
        candidates = conn.execute(
            """
            SELECT src.id AS source_id, src.platform AS source_platform,
                   dst.id AS target_id, dst.platform AS target_platform,
                   dst.entity_id AS target_user, dst.display_name, dst.profile,
                   w.bot_id, '' AS created_at
            FROM identities src
            JOIN identities dst ON dst.entity_kind='user' AND dst.entity_id=?
            JOIN person_weights w ON w.user_id=dst.entity_id
            WHERE src.entity_kind='user' AND src.entity_id=?
              AND w.bot_id NOT IN ('', 'self', 'unknown', 'bot', 'bot_self')
              AND (?='' OR w.bot_id=?)
            GROUP BY src.id, dst.id, w.bot_id
            ORDER BY src.platform, dst.platform, w.bot_id
            """,
            (target_user, source_user, bot_id, bot_id),
        )
        rows.extend(row for row in candidates if (row["source_id"], row["bot_id"]) not in linked)
    for row in rows:
        item = dict(row)
        profile = json_loads(item.pop("profile"), {})
        if not isinstance(profile, dict):
            profile = {}
        weight = conn.execute(
            "SELECT weight FROM person_weights WHERE user_id=? AND bot_id=? AND platform=?",
            (item["target_user"], item["bot_id"], normalize_platform_family(item["target_platform"])),
        ).fetchone()
        if weight is None and not item["created_at"]:
            continue
        item["weight"] = weight["weight"] if weight else None
        item["address"] = clean_text(profile.get("relation_address"), 60)
        item["relation"] = clean_text(profile.get("relation_label"), 40)
        item["active"] = bool(item["created_at"] and target_user == item["target_user"])
        options.append(item)
    return options


def private_card_identity(
    conn: sqlite3.Connection, env: ScopeEnvelope, user_id: str,
) -> sqlite3.Row | None:
    if not env.is_private or env.strict_session_only or not env.owner_bot_id:
        return None
    source_user = session_target_id(env.session_id, "private") or user_id
    target_user = canonical_user_id(source_user)
    if source_user == target_user or user_id not in (source_user, target_user):
        return None
    if canonical_user_id(target_user) != target_user:
        return None
    # A blank legacy platform is usable only while the source is unambiguous.
    return conn.execute(
        """
        SELECT dst.* FROM private_card_links link
        JOIN identities src ON src.id=link.source_id
        JOIN identities dst ON dst.id=link.target_id
        WHERE link.bot_id=? AND src.entity_kind='user' AND src.entity_id=?
          AND dst.entity_kind='user' AND dst.entity_id=?
          AND (src.platform=? OR (src.platform='' AND NOT EXISTS (
              SELECT 1 FROM identities other WHERE other.entity_kind='user'
                AND other.entity_id=src.entity_id AND other.id<>src.id
          )))
        """,
        (env.owner_bot_id, source_user, target_user, env.platform),
    ).fetchone()
