"""Schema-first profile value normalization and storage quality gates.

The legacy 34-regex rule-v2 Chinese profile extractor has been retired in favor
of the summarizer LLM's structured ``assertions`` schema.  This module keeps
the zero-lexicon canonical value normalizer, metadata builder, and storage
quality gates shared across store, retrieval, injection, and remediation paths,
plus backward-compatible empty stubs for legacy extractor entrypoints.
"""

from __future__ import annotations

import math
import re
from typing import Any

RULE_EXTRACTOR = "rule_v2"
PROFILE_MEMORY_TYPES = frozenset({"user_profile", "user_preference", "user_habit"})
PROFILE_STATES = frozenset({"candidate", "active", "rejected", "superseded"})
HIGH_PRECISION_PROFILE_DIMENSIONS = frozenset(
    {
        "preferred_address",
        "dietary_restriction",
        "birthday",
        "boundary",
        "preference",
        "occupation",
        "education",
    }
)
HIGH_PRECISION_MIN_SCORE = 0.88

_TRIM_CHARS = " \t\r\n，,。！？!?；;：:、"
_QUOTE_PAIRS = (
    ("“", "”"),
    ("‘", "’"),
    ('"', '"'),
    ("'", "'"),
    ("「", "」"),
    ("『", "』"),
)


def _clean_text(value: Any, limit: int = 240) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if not text:
        return ""
    return " ".join(text.split())[:limit]


def _strip_matching_quotes(value: str) -> str:
    text = value.strip()
    changed = True
    while changed and len(text) >= 2:
        changed = False
        for opening, closing in _QUOTE_PAIRS:
            if text.startswith(opening) and text.endswith(closing):
                text = text[len(opening) : len(text) - len(closing)].strip()
                changed = True
                break
    return text


def _clean_value(
    value: Any,
    *,
    limit: int = 80,
    strip_terminal_de: bool = False,
    stop_at_colon: bool = False,
) -> str:
    text = _clean_text(value, limit + 32).strip(_TRIM_CHARS)
    if stop_at_colon:
        text = re.split(r"[：:]", text, maxsplit=1)[0].rstrip()
    text = _strip_matching_quotes(text)
    if strip_terminal_de and text.endswith("的") and len(text) > 1:
        text = text[:-1].rstrip()
    return _strip_matching_quotes(text.strip(_TRIM_CHARS))[:limit]


def normalize_profile_value(value: Any) -> str:
    """Return the canonical comparison value while preserving readable text."""
    return re.sub(r"\s+", " ", _clean_value(value, limit=80).casefold()).strip()


def reported_speech_prefix(prefix: str) -> bool:
    """Deprecated regex helper retained as a zero-lexicon compatibility stub.

    Reported-speech detection is handled authoritatively by the summarizer
    LLM's ``epistemic_stance="third_party_report"`` and ``about_who`` fields.
    """
    _ = prefix
    return False


def extract_preferred_address(text: Any) -> dict[str, Any] | None:
    """Retired regex address extractor; handled by summarizer assertions."""
    _ = text
    return None


def extract_profile_candidates(
    text: Any,
    *,
    llm_summarizer_active: bool = False,
    rules_only: bool = True,
    high_precision_only: bool = False,
) -> list[dict[str, Any]]:
    """Retired regex profile extractor; handled by summarizer assertions."""
    _ = (text, llm_summarizer_active, rules_only, high_precision_only)
    return []


def extract_profile_candidates_gated(
    text: Any,
    *,
    llm_summarizer_active: bool = False,
    rules_only: bool = False,
    high_precision_only: bool = False,
) -> list[dict[str, Any]]:
    """Hot-path gated wrapper; retired alongside regex profile extraction."""
    return extract_profile_candidates(
        text,
        llm_summarizer_active=llm_summarizer_active,
        rules_only=rules_only,
        high_precision_only=high_precision_only,
    )
def profile_rejection_reason(text: Any) -> str:
    """Retired regex diagnostic helper; returns empty string under schema-first."""
    _ = text
    return ""


def profile_candidate_metadata(
    candidate: Any, *, source_memory_id: str = ""
) -> dict[str, Any]:
    payload = candidate if isinstance(candidate, dict) else {}
    state = _clean_text(payload.get("profile_state"), 40) or "candidate"
    metadata: dict[str, Any] = {
        "extractor": RULE_EXTRACTOR,
        "profile_dimension": _clean_text(
            payload.get("profile_dimension") or payload.get("dimension"), 80
        ),
        "profile_value": _clean_text(
            payload.get("profile_value") or payload.get("value"), 80
        ),
        "normalized_value": normalize_profile_value(
            payload.get("normalized_value")
            or payload.get("profile_value")
            or payload.get("value")
        ),
        "profile_polarity": _clean_text(payload.get("kind"), 40),
        "profile_cardinality": _clean_text(payload.get("profile_cardinality"), 16)
        or "multi",
        "extraction_quality": _clean_text(payload.get("extraction_quality"), 40)
        or "explicit",
        "extraction_quality_score": float(
            payload.get("extraction_quality_score") or 0.0
        ),
        "evidence_strength": _clean_text(payload.get("evidence_strength"), 40)
        or "direct_statement",
        "profile_state": state,
        "quality_gate_passed": False,
        "source_memory_id": _clean_text(source_memory_id, 120),
    }
    passed, _reason = profile_quality_decision(
        {
            "memory_type": payload.get("memory_type") or "user_profile",
            "metadata": metadata,
        },
        require_active=state == "active",
        minimum_score=0.75 if state == "active" else 0.5,
    )
    metadata["quality_gate_passed"] = bool(passed)
    return metadata


def _memory_and_metadata(value: Any) -> tuple[str, dict[str, Any]]:
    if isinstance(value, dict):
        nested = value.get("metadata")
        if isinstance(nested, dict):
            return _clean_text(value.get("memory_type"), 80), nested
        return _clean_text(value.get("memory_type"), 80), value
    metadata = getattr(value, "metadata", None)
    return _clean_text(getattr(value, "memory_type", ""), 80), metadata if isinstance(
        metadata, dict
    ) else {}


def _rule_profile_parts(
    memory_or_metadata: Any,
) -> tuple[str, dict[str, Any], bool]:
    memory_type, metadata = _memory_and_metadata(memory_or_metadata)
    extractor = _clean_text(metadata.get("extractor"), 80).lower()
    producer_kind = _clean_text(metadata.get("producer_kind"), 80).lower()
    has_rule_metadata = any(
        key in metadata
        for key in (
            "profile_state",
            "profile_dimension",
            "profile_value",
            "normalized_value",
            "extraction_quality",
            "extraction_quality_score",
            "evidence_strength",
        )
    )
    rule_source = extractor.startswith("rule_") or producer_kind.startswith("rule_")
    is_rule_profile = rule_source and (
        memory_type in PROFILE_MEMORY_TYPES or has_rule_metadata
    )
    return memory_type, metadata, is_rule_profile


def _has_profile_conflict(metadata: dict[str, Any]) -> bool:
    if metadata.get("profile_conflict") or metadata.get("conflict_reason"):
        return True
    conflicts = metadata.get("conflicts_with")
    if isinstance(conflicts, (list, tuple, set, frozenset)):
        return bool(conflicts)
    return bool(_clean_text(conflicts, 200))


def _profile_payload_checks(
    metadata: dict[str, Any],
    *,
    minimum_score: float,
    require_inferred_evidence: bool,
) -> tuple[bool, str]:
    dimension = _clean_text(
        metadata.get("profile_dimension") or metadata.get("dimension"), 80
    )
    value = _clean_text(metadata.get("profile_value") or metadata.get("value"), 80)
    normalized = normalize_profile_value(metadata.get("normalized_value"))
    if not dimension:
        return False, "profile_dimension_missing"
    if not value:
        return False, "profile_value_missing"
    if not normalized:
        return False, "profile_normalized_value_missing"
    if normalized != normalize_profile_value(value):
        return False, "profile_normalized_value_mismatch"
    if _has_profile_conflict(metadata):
        return False, "profile_conflict"
    if metadata.get("write_salience_rejected") is True:
        return False, "profile_write_salience_rejected"
    try:
        score = float(metadata.get("extraction_quality_score"))
    except (TypeError, ValueError):
        return False, "profile_quality_score_missing"
    if not math.isfinite(score) or score < minimum_score or score > 1.0:
        return False, "profile_quality_rejected"
    quality = _clean_text(metadata.get("extraction_quality"), 40).lower()
    if quality not in {"explicit", "confirmed", "corroborated", "inferred"}:
        return False, "profile_extraction_quality_missing"
    evidence = _clean_text(metadata.get("evidence_strength"), 60).lower()
    if evidence not in {
        "direct_statement",
        "user_confirmed",
        "multiple_independent_evidence",
        "independent_evidence",
    }:
        return False, "profile_evidence_missing"
    if require_inferred_evidence and quality == "inferred":
        try:
            evidence_count = int(
                metadata.get("independent_evidence_count")
                or metadata.get("evidence_count")
                or 0
            )
        except (TypeError, ValueError):
            evidence_count = 0
        if evidence_count < 2 and evidence not in {
            "user_confirmed",
            "multiple_independent_evidence",
        }:
            return False, "profile_evidence_insufficient"
    return True, "profile_quality_passed"


def profile_quality_decision(
    memory_or_metadata: Any,
    *,
    require_active: bool = True,
    minimum_score: float = 0.75,
) -> tuple[bool, str]:
    """Validate rule-produced profile metadata while preserving manual records."""
    _memory_type, metadata, is_rule_profile = _rule_profile_parts(
        memory_or_metadata
    )
    if not is_rule_profile:
        return True, "profile_quality_compatible"

    state = _clean_text(
        metadata.get("profile_state") or metadata.get("status"), 40
    ).lower()
    if not state:
        return False, "profile_state_missing"
    if state == "pending":
        return False, f"profile_state_{state}"
    if state in {"rejected", "superseded", "archived"}:
        return False, f"profile_state_{state}"
    if state not in PROFILE_STATES:
        return False, "profile_state_invalid"
    if require_active and state != "active":
        return False, f"profile_state_{state}"

    allowed, reason = _profile_payload_checks(
        metadata,
        minimum_score=minimum_score,
        require_inferred_evidence=state == "active",
    )
    if not allowed:
        return False, reason
    return True, "profile_quality_passed"


def profile_quality_activation_check(
    memory_or_metadata: Any,
) -> tuple[bool, str]:
    """Check whether a rule candidate may be promoted to active."""
    _memory_type, metadata, is_rule_profile = _rule_profile_parts(
        memory_or_metadata
    )
    if not is_rule_profile:
        return True, "profile_quality_compatible"
    state = _clean_text(
        metadata.get("profile_state") or metadata.get("status"), 40
    ).lower()
    if state not in {"candidate", "active"}:
        if not state:
            return False, "profile_state_missing"
        if state in {"rejected", "superseded", "archived", "pending"}:
            return False, f"profile_state_{state}"
        return False, "profile_state_invalid"
    return _profile_payload_checks(
        metadata,
        minimum_score=0.75,
        require_inferred_evidence=True,
    )


def profile_quality_gate_passed(
    memory_or_metadata: Any,
    *,
    require_active: bool = True,
    minimum_score: float = 0.75,
) -> bool:
    """Convenience boolean wrapper around profile_quality_decision."""
    passed, _reason = profile_quality_decision(
        memory_or_metadata,
        require_active=require_active,
        minimum_score=minimum_score,
    )
    return bool(passed)


def apply_write_salience_gate(
    metadata: dict[str, Any],
    *,
    salience_score: float | None,
    allow: bool,
    source: str = "jev",
    reason: str = "",
    min_active_score: float = 0.35,
    reject_below_score: float = 0.20,
) -> tuple[dict[str, Any], str]:
    """Optionally annotate/demote rule-profile metadata using a fast write-salience gate.

    When ``source != "jev"`` (e.g. Laya/Decision unavailable or ``rules_only``),
    returns ``(metadata, "passthrough")`` untouched so deterministic behavior is
    100% preserved.
    """
    updated = dict(metadata) if isinstance(metadata, dict) else {}
    if source != "jev" or salience_score is None:
        return updated, "passthrough"
    try:
        score = max(0.0, min(1.0, float(salience_score)))
    except (TypeError, ValueError):
        return updated, "passthrough"
    updated["write_salience_score"] = round(score, 4)
    updated["write_salience_source"] = source
    if not allow and score < float(reject_below_score):
        updated["write_salience_rejected"] = True
        updated["rejection_reason"] = _clean_text(reason, 80) or "profile_write_salience_rejected"
        return updated, "rejected"
    if (not allow) or score < float(min_active_score):
        updated["write_salience_demoted"] = True
        if _clean_text(updated.get("profile_state"), 32).lower() == "active":
            updated["profile_state"] = "candidate"
        if _clean_text(updated.get("profile_status"), 32).lower() == "active":
            updated["profile_status"] = "candidate"
        return updated, "demoted"
    return updated, "allowed"


__all__ = [
    "HIGH_PRECISION_MIN_SCORE",
    "HIGH_PRECISION_PROFILE_DIMENSIONS",
    "PROFILE_MEMORY_TYPES",
    "PROFILE_STATES",
    "RULE_EXTRACTOR",
    "apply_write_salience_gate",
    "extract_preferred_address",
    "extract_profile_candidates",
    "extract_profile_candidates_gated",
    "normalize_profile_value",
    "profile_candidate_metadata",
    "profile_quality_activation_check",
    "profile_quality_decision",
    "profile_quality_gate_passed",
    "profile_rejection_reason",
    "reported_speech_prefix",
]
