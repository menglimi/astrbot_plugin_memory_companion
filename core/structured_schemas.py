"""Cached cross-vendor strict JSON schemas for MemoryCompanion LLM tasks.

All canonical schemas strictly satisfy OpenAI ``strict: true`` requirements
(every object sets ``additionalProperties: false`` and lists every property in
``required``) and provide deterministic normalizers for OpenAI Responses
``text.format``, Google Gemini ``GenerateContentConfig.response_schema``
(recursively stripping ``additionalProperties``), and Anthropic forced typed
tool definitions.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from typing import Any


_GEMINI_STRIP_KEYS = frozenset({"additionalProperties", "$schema", "title", "default"})

_ASSERTION_PREDICATES = [
    "birthday",
    "occupation",
    "education",
    "preferred_address",
    "residence",
    "zodiac",
    "blood_type",
    "preference",
    "dietary_restriction",
    "habit",
    "boundary",
    "commitment",
    "health",
    "relation",
    "schedule",
    "dislike",
]

_EPISTEMIC_STANCES = [
    "direct_fact",
    "joke_or_sarcasm",
    "roleplay",
    "hypothetical",
    "third_party_report",
    "fleeting_mood",
]

_SIGNAL_DIMENSIONS = [
    "preference",
    "relationship",
    "promise",
    "open_loop",
    "creative",
    "emotional",
    "self_continuity",
    "intimacy",
    "vulnerability",
]


def _strict_object(properties: dict[str, Any], *, description: str = "") -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": list(properties.keys()),
        "additionalProperties": False,
    }
    if description:
        schema["description"] = description
    return schema


def _str_field(*, enum: list[str] | None = None, description: str = "") -> dict[str, Any]:
    field: dict[str, Any] = {"type": "string"}
    if enum is not None:
        field["enum"] = list(enum)
    if description:
        field["description"] = description
    return field


def _bool_field(*, description: str = "") -> dict[str, Any]:
    field: dict[str, Any] = {"type": "boolean"}
    if description:
        field["description"] = description
    return field


def _num_field(*, description: str = "") -> dict[str, Any]:
    field: dict[str, Any] = {"type": "number"}
    if description:
        field["description"] = description
    return field


def _arr_field(items: dict[str, Any], *, description: str = "") -> dict[str, Any]:
    field: dict[str, Any] = {"type": "array", "items": items}
    if description:
        field["description"] = description
    return field


def _str_array(*, enum: list[str] | None = None, description: str = "") -> dict[str, Any]:
    return _arr_field(_str_field(enum=enum), description=description)


@lru_cache(maxsize=16)
def _build_summarizer_schema_cached(
    is_group: bool = False,
    has_injected_memories: bool = False,
    include_weight_adjustment: bool = False,
) -> dict[str, Any]:
    """Build cached OpenAI-strict JSON schema for memory summarization.

    Cached variants cover ``is_group × has_injected_memories ×
    include_weight_adjustment`` so standalone deployments do not force an
    undocumented ``weight_adjustment`` field, while Rule-29 enabled prompts can
    opt in strictly.
    """
    is_group = bool(is_group)
    has_injected_memories = bool(has_injected_memories)
    include_weight_adjustment = bool(include_weight_adjustment)

    assertion_item = _strict_object(
        {
            "subject": _str_field(),
            "predicate": _str_field(enum=_ASSERTION_PREDICATES),
            "value": _str_field(),
            "qualifier": _str_field(),
            "polarity": _str_field(enum=["positive", "negative"]),
            "durability": _str_field(enum=["stable", "situational"]),
            "epistemic_stance": _str_field(enum=_EPISTEMIC_STANCES),
            "about_who": _str_field(
                enum=["speaker_self", "bot_self", "third_party", "group_shared"]
            ),
            "sensitivity": _str_field(enum=["low", "sensitive", "high"]),
            "cross_scene_safe": _bool_field(),
            "supersedes_ids": _str_array(),
            "merges_with_id": _str_field(),
            "refs": _str_array(),
        }
    )

    evidence_item = _strict_object(
        {
            "ref": _str_field(),
            "quote": _str_field(),
        }
    )

    key_fact_item = _strict_object(
        {
            "fact": _str_field(),
            "subject_ids": _str_array(),
            "refs": _str_array(),
            "evidence": _arr_field(evidence_item),
        }
    )

    association_item = _strict_object(
        {
            "cue": _str_field(),
            "tag": _str_field(),
            "content": _str_field(),
            "refs": _str_array(),
            "layer": _str_field(enum=["episodic", "semantic", "abstraction"]),
        }
    )

    signals_obj = _strict_object(
        {
            "emotional_polarity": _str_field(enum=["positive", "neutral", "negative", "mixed"]),
            "unresolved_hurt": _bool_field(),
            "relationship_phase": _str_field(
                enum=["neutral", "closeness", "comfort", "conflict", "repair", "boundary"]
            ),
            "dimensions": _str_array(enum=_SIGNAL_DIMENSIONS),
            "mention_hint": _str_field(
                enum=["direct", "soft_echo", "tone_only", "avoid_unless_asked"]
            ),
        }
    )

    open_loop_item = _strict_object(
        {
            "topic": _str_field(),
            "kind": _str_field(enum=["promise", "unfinished_topic", "todo", "emotional_debt"]),
            "owner": _str_field(enum=["user", "bot", "both"]),
            "due_at": _str_field(),
            "surface_phrase": _str_field(),
            "true_meaning": _str_field(),
            "recurrence": _str_field(enum=["", "once", "daily", "weekly", "situational"]),
            "playful_seed": _bool_field(),
            "supersedes_id": _str_field(),
            "valid_to": _str_field(),
            "refs": _str_array(),
        }
    )

    relational_glossary_item = _strict_object(
        {
            "surface_phrase": _str_field(),
            "true_meaning": _str_field(),
            "kind": _str_field(enum=["shared_code", "warm_wish"]),
            "playful_seed": _bool_field(),
            "refs": _str_array(),
        }
    )

    resolved_open_loop_item = _strict_object(
        {
            "memory_id": _str_field(),
            "status": _str_field(enum=["resolved", "cancelled"]),
            "refs": _str_array(),
        }
    )

    weight_adjustment_obj = _strict_object(
        {
            "action": _str_field(enum=["boost", "demote", "forget", "none"]),
            "target": _str_field(),
            "reason": _str_field(),
        }
    )

    topic_segment_item = _strict_object(
        {
            "topic": _str_field(),
            "event_ids": _str_array(),
            "summary": _str_field(),
            "canonical_summary": _str_field(),
            "topics": _str_array(),
        }
    )

    properties: dict[str, Any] = {
        "assertions": _arr_field(assertion_item),
        "outcome": _str_field(enum=["memory", "no_memory"]),
        "summary_refs": _str_array(),
        "no_memory_reason": _str_field(),
        "summary": _str_field(),
        "summary_epistemic_stance": _str_field(enum=_EPISTEMIC_STANCES),
        "canonical_summary": _str_field(),
        "topics": _str_array(),
        "key_facts": _arr_field(key_fact_item),
        "associations": _arr_field(association_item),
        "routine_check_notes": _str_array(),
    }

    if is_group:
        properties["bot_self_facts"] = _arr_field(
            _strict_object(
                {
                    "event_id": _str_field(),
                    "fact": _str_field(),
                    "kind": _str_field(enum=["schedule", "commitment", "action"]),
                }
            )
        )

    properties["self_experience"] = _str_field()

    if is_group:
        properties["participants"] = _str_array()

    properties["sentiment"] = _str_field(enum=["positive", "neutral", "negative"])
    properties["signals"] = signals_obj

    if not is_group:
        properties["interaction_events"] = _arr_field(
            _strict_object(
                {
                    "event_type": _str_field(
                        enum=["hurt", "apology", "comfort", "praise", "intimacy", "play", "boundary"]
                    ),
                    "intensity": _num_field(),
                    "valence": _num_field(),
                    "refs": _str_array(),
                }
            )
        )

    # Always include memory_feedback in the unified schema (returns [] when no
    # memories were injected in this batch) so L1 response_schema stays
    # byte-identical across consecutive batches for KV prefix caching.
    properties["memory_feedback"] = _arr_field(
        _strict_object(
            {
                "memory_id": _str_field(),
                "reaction": _str_field(
                    enum=["corrected", "denied", "awkward", "touched", "accepted"]
                ),
                "refs": _str_array(),
            }
        )
    )

    properties["memory_tier"] = _str_field(enum=["normal", "important", "imprint"])
    properties["tier_reason"] = _str_field()
    properties["sensitivity"] = _str_field(enum=["internal", "private", "restricted"])
    properties["transient_tool_failure"] = _bool_field()
    properties["affected_tools"] = _str_array()
    properties["open_loops"] = _arr_field(open_loop_item)
    properties["resolved_open_loop_ids"] = _arr_field(resolved_open_loop_item)
    if not is_group:
        properties["relational_glossary"] = _arr_field(relational_glossary_item)
    if include_weight_adjustment:
        properties["weight_adjustment"] = weight_adjustment_obj
    properties["topic_segments"] = _arr_field(topic_segment_item)
    properties["importance"] = _num_field()

    return _strict_object(properties)


def get_summarizer_schema(
    is_group: bool = False,
    has_injected_memories: bool = False,
    *,
    include_weight_adjustment: bool = False,
) -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for memory summarization."""
    return _clone_json_value(
        _build_summarizer_schema_cached(
            bool(is_group),
            bool(has_injected_memories),
            bool(include_weight_adjustment),
        )
    )


@lru_cache(maxsize=1)
def _build_decay_summary_schema_cached() -> dict[str, Any]:
    return _strict_object(
        {
            "summary": _str_field(),
            "sensitivity": _str_field(enum=["internal", "private", "restricted"]),
            "memory_tier": _str_field(enum=["normal", "important"]),
            "open_loops": _str_array(),
        }
    )


def get_decay_summary_schema() -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for sleep decay consolidation."""
    return _clone_json_value(_build_decay_summary_schema_cached())


@lru_cache(maxsize=1)
def _build_audit_proposals_schema_cached() -> dict[str, Any]:
    item = _strict_object(
        {
            "memory_id": _str_field(),
            "action": _str_field(enum=["replace", "archive"]),
            "content": _str_field(),
            "reason": _str_field(),
            "refs": _str_array(),
        }
    )
    return _strict_object({"items": _arr_field(item)})


def get_audit_proposals_schema() -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for read-only memory audit proposals."""
    return _clone_json_value(_build_audit_proposals_schema_cached())


@lru_cache(maxsize=1)
def _build_chat_import_summary_schema_cached() -> dict[str, Any]:
    """Return cached strict JSON schema for ``historical_chat_summary``."""
    important_event = _strict_object(
        {
            "title": _str_field(),
            "event_type": _str_field(
                enum=[
                    "promise",
                    "reminder",
                    "action",
                    "relationship_change",
                    "preference",
                    "milestone",
                    "health",
                    "emotion",
                    "project",
                ]
            ),
            "actor": _str_field(),
            "object": _str_field(),
            "content": _str_field(),
            "start_at": _str_field(),
            "end_at": _str_field(),
            "status": _str_field(
                enum=["planned", "confirmed", "ongoing", "completed", "cancelled", "corrected"]
            ),
            "thread_key": _str_field(),
            "importance": _num_field(),
            "confidence": _num_field(),
            "source_message_ids": _str_array(),
        }
    )
    stable_fact = _strict_object(
        {
            "content": _str_field(),
            "valid_from": _str_field(),
            "confidence": _num_field(),
            "epistemic_stance": _str_field(enum=_EPISTEMIC_STANCES),
            "sensitivity": _str_field(enum=["internal", "private", "restricted"]),
            "source_message_ids": _str_array(),
        }
    )
    rel_obs = _strict_object(
        {
            "title": _str_field(),
            "content": _str_field(),
            "observed_at": _str_field(),
            "confidence": _num_field(),
            "source_message_ids": _str_array(),
        }
    )
    segment = _strict_object(
        {
            "segment_id": _str_field(),
            "worth_long_term": _bool_field(),
            "summary": _str_field(),
            "canonical_summary": _str_field(),
            "archive_note": _str_field(),
            "topics": _str_array(),
            "importance": _num_field(),
            "confidence": _num_field(),
            "sensitivity": _str_field(enum=["internal", "private", "restricted"]),
            "memory_tier": _str_field(enum=["normal", "important", "imprint"]),
            "important_events": _arr_field(important_event),
            "stable_facts": _arr_field(stable_fact),
            "relationship_observations": _arr_field(rel_obs),
        }
    )
    return _strict_object({"segments": _arr_field(segment)})


def get_chat_import_summary_schema() -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for ``historical_chat_summary``."""
    return _clone_json_value(_build_chat_import_summary_schema_cached())


@lru_cache(maxsize=1)
def _build_chat_import_detail_enrichment_schema_cached() -> dict[str, Any]:
    segment = _strict_object(
        {
            "segment_id": _str_field(),
            "detailed_summary": _str_field(),
            "canonical_summary": _str_field(),
        }
    )
    return _strict_object({"segments": _arr_field(segment)})


def get_chat_import_detail_enrichment_schema() -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for ``historical_chat_detail_enrichment``."""
    return _clone_json_value(_build_chat_import_detail_enrichment_schema_cached())


@lru_cache(maxsize=1)
def _build_chat_import_reconcile_schema_cached() -> dict[str, Any]:
    """Return cached strict JSON schema for ``historical_chat_reconcile``."""
    daily_digest = _strict_object(
        {
            "date": _str_field(),
            "summary": _str_field(),
            "importance": _num_field(),
        }
    )
    stable_fact = _strict_object(
        {
            "content": _str_field(),
            "valid_from": _str_field(),
            "confidence": _num_field(),
            "epistemic_stance": _str_field(enum=_EPISTEMIC_STANCES),
            "sensitivity": _str_field(enum=["internal", "private", "restricted"]),
            "segment_ids": _str_array(),
        }
    )
    rel_obs = _strict_object(
        {
            "title": _str_field(),
            "content": _str_field(),
            "observed_at": _str_field(),
            "confidence": _num_field(),
            "segment_ids": _str_array(),
        }
    )
    return _strict_object(
        {
            "daily_digests": _arr_field(daily_digest),
            "stable_facts": _arr_field(stable_fact),
            "relationship_observations": _arr_field(rel_obs),
            "phase_summary": _str_field(),
        }
    )


def get_chat_import_reconcile_schema() -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for ``historical_chat_reconcile``."""
    return _clone_json_value(_build_chat_import_reconcile_schema_cached())


@lru_cache(maxsize=1)
def _build_chat_import_phase_summary_schema_cached() -> dict[str, Any]:
    return _strict_object({"phase_summary": _str_field()})


def get_chat_import_phase_summary_schema() -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for ``historical_chat_phase_summary``."""
    return _clone_json_value(_build_chat_import_phase_summary_schema_cached())


@lru_cache(maxsize=1)
def _build_chat_import_daily_enrichment_schema_cached() -> dict[str, Any]:
    digest = _strict_object(
        {
            "date": _str_field(),
            "summary": _str_field(),
        }
    )
    return _strict_object({"daily_digests": _arr_field(digest)})


def get_chat_import_daily_enrichment_schema() -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for ``historical_chat_daily_enrichment``."""
    return _clone_json_value(_build_chat_import_daily_enrichment_schema_cached())


@lru_cache(maxsize=16)
def _build_boolean_gate_schema_cached(field_name: str) -> dict[str, Any]:
    key = str(field_name or "allow").strip() or "allow"
    return _strict_object({key: _bool_field()})


def get_boolean_gate_schema(field_name: str) -> dict[str, Any]:
    """Return a deep-copied strict JSON schema for tiny hot-path boolean gate tasks."""
    key = str(field_name or "allow").strip() or "allow"
    return _clone_json_value(_build_boolean_gate_schema_cached(key))


def get_recall_worthiness_schema() -> dict[str, Any]:
    """Cached schema for hot-path ``recall_worthiness_gate``."""
    return get_boolean_gate_schema("needs_recall")


def get_summary_worthiness_schema() -> dict[str, Any]:
    """Cached schema for ``summary_worthiness_gate``."""
    return get_boolean_gate_schema("worthy")


def get_chat_import_schema_for_task(task: str) -> tuple[str, dict[str, Any]]:
    """Map a chat-import task identifier to its canonical ``(schema_name, schema)``."""
    mapping = {
        "historical_chat_summary": ("historical_chat_summary", get_chat_import_summary_schema),
        "historical_chat_detail_enrichment": (
            "historical_chat_detail_enrichment",
            get_chat_import_detail_enrichment_schema,
        ),
        "historical_chat_reconcile": (
            "historical_chat_reconcile",
            get_chat_import_reconcile_schema,
        ),
        "historical_chat_phase_summary": (
            "historical_chat_phase_summary",
            get_chat_import_phase_summary_schema,
        ),
        "historical_chat_daily_enrichment": (
            "historical_chat_daily_enrichment",
            get_chat_import_daily_enrichment_schema,
        ),
    }
    entry = mapping.get(str(task or "").strip())
    if entry is not None:
        name, builder = entry
        return name, builder()
    return "historical_chat_summary", get_chat_import_summary_schema()


def _clone_json_value(value: Any, *, strip_keys: frozenset[str] = frozenset()) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key in strip_keys:
                continue
            out[str(key)] = _clone_json_value(item, strip_keys=strip_keys)
        return out
    if isinstance(value, list):
        return [_clone_json_value(item, strip_keys=strip_keys) for item in value]
    if isinstance(value, tuple):
        return [_clone_json_value(item, strip_keys=strip_keys) for item in value]
    return value


def normalize_schema_for_gemini(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a strict JSON schema for Gemini ``GenerateContentConfig.response_schema``.

    Gemini's Schema proto rejects ``additionalProperties`` and metadata keys
    such as ``$schema``, ``title``, and ``default``.
    """
    return _clone_json_value(schema, strip_keys=_GEMINI_STRIP_KEYS)


def to_openai_response_format(
    schema_name: str,
    schema: Mapping[str, Any],
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """Build OpenAI Chat Completions ``response_format`` for ``json_schema``."""
    safe_name = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in str(schema_name or "structured_json"))[:64]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": safe_name or "structured_json",
            "strict": bool(strict),
            "schema": _clone_json_value(schema),
        },
    }


def to_openai_responses_text_format(
    schema_name: str,
    schema: Mapping[str, Any],
    *,
    mode: str = "json_schema",
    strict: bool = True,
) -> dict[str, Any]:
    """Build OpenAI Responses API ``text`` payload containing ``format``."""
    if mode == "json_object":
        return {"format": {"type": "json_object"}}
    safe_name = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in str(schema_name or "structured_json"))[:64]
    return {
        "format": {
            "type": "json_schema",
            "name": safe_name or "structured_json",
            "strict": bool(strict),
            "schema": _clone_json_value(schema),
        }
    }


def to_anthropic_tool_definition(
    tool_name: str,
    schema: Mapping[str, Any],
    *,
    description: str = "Emit the final structured JSON result strictly matching the schema.",
) -> dict[str, Any]:
    """Build an Anthropic forced typed tool definition carrying ``input_schema``."""
    safe_name = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in str(tool_name or "emit_json"))[:64]
    return {
        "name": safe_name or "emit_json",
        "description": str(description or "Emit structured JSON output."),
        "input_schema": _clone_json_value(schema),
    }


def validate_openai_strict_schema(schema: Mapping[str, Any], *, path: str = "$") -> list[str]:
    """Validate that a schema tree complies with OpenAI ``strict: true`` constraints."""
    errors: list[str] = []
    if not isinstance(schema, Mapping):
        return [f"{path}: schema node must be a mapping"]

    node_type = schema.get("type")
    for forbidden in ("oneOf", "patternProperties", "dependencies"):
        if forbidden in schema:
            errors.append(f"{path}: forbidden strict-schema keyword {forbidden!r}")

    if node_type == "object":
        if schema.get("additionalProperties") is not False:
            errors.append(f"{path}: object missing additionalProperties=False")
        props = schema.get("properties")
        if not isinstance(props, Mapping):
            errors.append(f"{path}: object missing properties mapping")
        else:
            req = schema.get("required")
            if not isinstance(req, list):
                errors.append(f"{path}: object missing required list")
            else:
                prop_keys = list(props.keys())
                missing = [k for k in prop_keys if k not in req]
                extra = [k for k in req if k not in props]
                if missing:
                    errors.append(f"{path}: required missing keys {missing}")
                if extra:
                    errors.append(f"{path}: required has unknown keys {extra}")
            for key, sub in props.items():
                errors.extend(validate_openai_strict_schema(sub, path=f"{path}.{key}"))
    elif node_type == "array":
        items = schema.get("items")
        if not isinstance(items, Mapping):
            errors.append(f"{path}: array missing items schema")
        else:
            errors.extend(validate_openai_strict_schema(items, path=f"{path}[]"))
    return errors


__all__ = [
    "get_audit_proposals_schema",
    "get_boolean_gate_schema",
    "get_chat_import_daily_enrichment_schema",
    "get_chat_import_detail_enrichment_schema",
    "get_chat_import_phase_summary_schema",
    "get_chat_import_reconcile_schema",
    "get_chat_import_schema_for_task",
    "get_chat_import_summary_schema",
    "get_decay_summary_schema",
    "get_recall_worthiness_schema",
    "get_summarizer_schema",
    "get_summary_worthiness_schema",
    "normalize_schema_for_gemini",
    "to_anthropic_tool_definition",
    "to_openai_response_format",
    "to_openai_responses_text_format",
    "validate_openai_strict_schema",
]
