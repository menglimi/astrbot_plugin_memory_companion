"""Build exact-route read predicates; legacy summaries need every original event."""

from .visibility import _platform_family_sql_values, normalize_platform_family


def sessionless_core_platform_values(member) -> tuple[str, ...]:
    """Return allowed lowercase SQL platform values for sessionless core_memory.

    Returns ``()`` when ``memory_identity.platform_name`` is empty or a
    placeholder (preserving named adapter instances and ``default``).
    """
    identity = member.get("memory_identity")
    identity = identity if isinstance(identity, dict) else {}
    platform_name = identity.get("platform_name", "")
    if not isinstance(platform_name, str) or not normalize_platform_family(platform_name):
        return ()
    allowed = [v.casefold() for v in _platform_family_sql_values(platform_name)]
    member_platform = member.get("platform", "")
    if isinstance(member_platform, str) and member_platform.strip():
        allowed.append(member_platform.strip().casefold())
    return tuple(dict.fromkeys(allowed))


def member_predicate(member, persona, reader):
    if not isinstance(member, dict):
        raise ValueError("complete private route identity required")
    session = member.get("session_id")
    peer = member.get("native_account_id")
    if (
        not isinstance(session, str) or not session.strip()
        or not isinstance(peer, str) or not peer.strip()
        or not isinstance(persona, str) or not persona.strip()
        or not isinstance(reader, str) or not reader.strip()
    ):
        raise ValueError("complete private route identity required")
    identity = member.get("memory_identity")
    identity = identity if isinstance(identity, dict) else {}
    owner = identity.get("owner_bot_id", member.get("account_id"))
    if not isinstance(owner, str) or not owner.strip() or owner.strip() == "self":
        raise ValueError("verified native login required")
    meta = "CASE WHEN json_valid(m.metadata) THEN m.metadata ELSE '{}' END"
    persona_sql = f"COALESCE(json_extract({meta},'$.persona_id'),'')"
    direct = f"(m.owner_bot_id=? AND {persona_sql}=?)"
    # Panel/consolidator private core_memory rows persist session_id='' while
    # still binding exact scope, subject_id, owner_bot_id, persona_id, and
    # compatible platform family. Only memory_type='core_memory' may match
    # session_id=''; episodic/regular memories continue to require exact
    # session_id equality.
    platform_values = sessionless_core_platform_values(member)
    platform_clause = ""
    if platform_values:
        marks = ",".join("?" for _ in platform_values)
        platform_clause = f"\n            AND LOWER(COALESCE(m.platform,'')) IN ({marks})"
    route_match = f"""((m.session_id=?
            AND (m.subject_kind!='user' OR m.subject_id IN ('',?))
            AND (m.object_kind!='user' OR m.object_id IN ('',?)))
        OR (m.memory_type='core_memory'
            AND m.session_id=''
            AND m.scope='private'
            AND m.group_id=''
            AND m.subject_kind='user'
            AND m.subject_id=?
            AND (m.object_kind!='user' OR m.object_id IN ('',?))
            AND COALESCE(json_extract({meta},'$.core_scope'),'') IN ('','private')
            AND COALESCE(json_extract({meta},'$.target_id'),'') IN ('',?)
            AND COALESCE(json_extract({meta},'$.owner_bot_id'),'') IN ('',?){platform_clause}))"""
    args = [
        session,
        peer,
        peer,
        peer,
        peer,
        peer,
        owner,
        *platform_values,
        peer,
        reader,
        owner,
        persona,
    ]
    # This is an explicit host-issued capability, not an inference from a wxid.
    if identity.get("platform_name") == "wechat_native":
        refs = f"json_extract({meta},'$.source_event_ids')"
        tm = "CASE WHEN json_valid(t.metadata) THEN t.metadata ELSE '{}' END"
        proof = f"""(m.memory_type='conversation_summary' AND m.source_plugin='memory_companion'
            AND m.owner_bot_id IN (?, 'self', '') AND {persona_sql} IN ('', ?)
            AND json_type({meta},'$.source_event_ids')='array'
            AND json_array_length({refs}) BETWEEN 1 AND 256
            AND NOT EXISTS (SELECT 1 FROM json_each({refs}) ref
                LEFT JOIN timeline t ON t.id=ref.value
                WHERE ref.type!='text' OR t.id IS NULL OR t.scope!='private' OR t.session_id!=m.session_id
                OR COALESCE(json_extract({tm},'$.owner_bot_id'),'')!=?
                OR COALESCE(json_extract({tm},'$.bot_id'),?) NOT IN ('', ?)
                OR COALESCE(json_extract({tm},'$.persona_id'),'')!=?
                OR COALESCE(json_extract({tm},'$.platform'),'')!='wechat_native'
                OR t.event_type NOT IN ('user_message','bot_response')
                OR NOT ((t.event_type='user_message' AND t.subject_id=? AND t.object_id=?)
                    OR (t.event_type='bot_response' AND t.subject_id=? AND t.object_id=?))) )"""
        args.extend([owner, persona, owner, owner, owner, persona, peer, peer, owner, peer])
        direct = f"({direct} OR {proof})"
    clause = f"""({route_match}
        AND NOT EXISTS (SELECT 1 FROM memory_acl_rules acl WHERE acl.enabled=1
            AND acl.effect='deny' AND acl.owner_scope='private' AND acl.reader_scope='private'
            AND acl.owner_id=? AND acl.reader_id=?)
        AND {direct}"""
    if member.get("since") is not None:
        clause += f""" AND julianday(m.created_at)>=julianday(?) AND julianday(m.occurred_at)>=julianday(?)
            AND (json_extract({meta},'$.start_at') IS NULL
                OR julianday(json_extract({meta},'$.start_at'))>=julianday(?))"""
        args.extend([member["since"]] * 3)
        if identity.get("platform_name") == "wechat_native":
            clause += f""" AND NOT EXISTS (SELECT 1 FROM json_each({meta},'$.source_event_ids') ref
                JOIN timeline t ON t.id=ref.value WHERE julianday(t.occurred_at) IS NULL
                OR julianday(t.occurred_at)<julianday(?))"""
            args.append(member["since"])
    return clause + ")", args
