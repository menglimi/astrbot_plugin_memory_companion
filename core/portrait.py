"""REQ-036 portrait facts, evidence normalization, and pre-retrieval policy."""
from __future__ import annotations

import hashlib
import re
from typing import Any

try:
    from ..unified_profile_contract import (
        LOW_SENSITIVITY,
        build_person_ref,
        validate_person_ref,
        validate_portrait_request,
    )
except ImportError:  # Existing standalone core.* test/import compatibility.
    from unified_profile_contract import (  # type: ignore[no-redef]
        LOW_SENSITIVITY,
        build_person_ref,
        validate_person_ref,
        validate_portrait_request,
    )
from .forward_extractor import strip_forward_digest_segments
from .models import clean_text
from .profile_quality import RULE_EXTRACTOR, extract_profile_candidates
from .sensitive_data import redact_sensitive_text

PORTRAIT_TIERS = frozenset({"base", "intelligent"})
SENSITIVITY_LEVELS = frozenset({"low", "sensitive", "high"})
MEMORY_SENSITIVITY_LEVELS = frozenset({"internal", "private", "restricted"})
_PORTRAIT_SENSITIVITY_RANK = {"low": 0, "sensitive": 1, "high": 2}
_MEMORY_SENSITIVITY_RANK = {"internal": 0, "private": 1, "restricted": 2}
SUPPRESSION_STATUSES = frozenset({"active", "reconfirmation_pending", "revoked", "superseded", "expired"})
PURPOSE_RESULT_CODES = {
    "adapt_for_subject": "profile_exact",
    "summarize_to_subject": "profile_exact",
    "disclose_to_third_party": "portrait_third_party_forbidden",
}

PORTRAIT_OWNER_SENSITIVITY_OVERRIDE_CONFIG_KEY = (
    "portrait.portrait_allow_owner_sensitivity_override"
)
# Hard A-class safety/crisis/credential/PII privacy floor only.  Broad topic
# classification (food, hobbies, work, daily routines, communication tone) is
# handled by the summarizer LLM's `sensitivity` and `cross_scene_safe` fields.
# lexicon-guard: allow(A_SAFETY, reason="Unconditional acute self-harm and explicit non-disclosure redline")
_HARD_RESTRICTED_TOKENS = (
    "轻生", "割腕", "绝对不要再提", "千万别跟任何人说", "严禁提及",
)
# Idiomatic non-crisis compounds containing "自杀" (e.g., gaming/movies/sports).
_NON_CRISIS_SELF_HARM_COMPOUNDS = ("自杀式", "自杀小队", "自杀球", "自杀梗")
# lexicon-guard: allow(A_SAFETY, reason="Explicit secret assignment or redacted credential redline")
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?:密码|passwd|password|密钥|秘钥)\s*(?:是|为|=|:|：)\s*\S+"
    r"|\b(?:api[_-]?key|access_token|refresh_token|private_key|client_secret)\b"
    r"|身份证号?\s*(?:是|为|=|:|：)?\s*[0-9xX]{6,}",
    re.IGNORECASE,
)
_OWNER_OVERRIDE_ALLOWED_DIMENSIONS = frozenset(
    {
        "preferred_address",
        "communication_preference",
        "preference",
        "dietary_restriction",
        "allergy",
        "medical",
        "health",
        "address",
        "location",
        "residence",
        "trip",
        "travel",
        "schedule",
        "occupation",
        "education",
        "work",
        "school",
        "relationship",
        "intimacy",
        "emotion",
        "trauma",
        "finance",
        "personal_background",
        "identity",
        "family",
        "lifestyle",
        "boundary",
        "social_vibe",
        "recurring_memes",
    }
)
# Cross-scene / third-party privacy floor only (used when private owner override is OFF or in group/cross-scene isolation).
# lexicon-guard: allow(A_SAFETY, reason="Cross-scene and group PII isolation floor")
_HARD_PII_SAFETY_TOKENS = (
    "疾病", "病史", "病情", "病历", "生病", "患病", "看病", "过敏", "治疗", "药物",
    "用药", "吃药", "服药", "医院", "政治", "宗教", "信仰", "性别", "性取向",
    "性生活", "性行为", "性经历", "性病", "性侵", "性骚扰", "住址", "地址", "定位",
    "行程", "财务", "工资", "月薪", "房贷", "银行卡", "身份证",
    "创伤", "轻生", "割腕",
)
_CROSS_SCENE_ALLOWED_DIMENSIONS = frozenset({
    "preferred_address",
    "communication_preference",
    "preference",
    "dietary_restriction",
    "birthday",
    "social_vibe",
    "recurring_memes",
})


def _text(value: Any, limit: int = 240) -> str:
    return clean_text(value, limit) if value is not None else ""


def is_private_portrait_scope(scope: Any) -> bool:
    """Return True strictly for private scopes; empty and group scopes stay fail-closed."""
    normalized = _text(scope, 80).lower()
    return normalized == "private" or normalized.startswith(("private@", "private:"))


def portrait_owner_sensitivity_override_enabled(config: Any, *, scope: Any = "") -> bool:
    """Return True only when private owner explicitly opted into sensitivity override.

    Group scopes ALWAYS return False so multi-user privacy isolation remains fail-closed.
    """
    if not is_private_portrait_scope(scope) or config is None:
        return False
    bool_fn = getattr(config, "bool", None)
    if callable(bool_fn):
        for key in (
            PORTRAIT_OWNER_SENSITIVITY_OVERRIDE_CONFIG_KEY,
            "portrait.allow_owner_sensitivity_override",
            "portrait_allow_owner_sensitivity_override",
        ):
            try:
                if bool(bool_fn(key, False)):
                    return True
            except Exception:
                continue
        return False
    if isinstance(config, dict):
        if bool(config.get("portrait_allow_owner_sensitivity_override")):
            return True
        portrait_cfg = config.get("portrait")
        if isinstance(portrait_cfg, dict):
            return bool(
                portrait_cfg.get("portrait_allow_owner_sensitivity_override")
                or portrait_cfg.get("allow_owner_sensitivity_override")
            )
    return False


def _has_acute_self_harm_or_nondisclosure_redline(raw: str) -> bool:
    lowered = raw.lower()
    if any(token in lowered for token in _HARD_RESTRICTED_TOKENS):
        return True
    if "自杀" in lowered:
        stripped = lowered
        for compound in _NON_CRISIS_SELF_HARM_COMPOUNDS:
            stripped = stripped.replace(compound, "")
        if "自杀" in stripped:
            return True
    return False


def _has_hard_safety_or_credential_redline(raw: str) -> bool:
    lowered = raw.lower()
    if _has_acute_self_harm_or_nondisclosure_redline(raw):
        return True
    if "[redacted]" in lowered or _CREDENTIAL_ASSIGNMENT_RE.search(raw):
        return True
    return redact_sensitive_text(raw) != raw


def normalized_claim_hash(dimension: Any, claim: Any) -> str:
    normalized = re.sub(r"\s+", "", _text(claim, 160).lower())
    raw = f"{_text(dimension, 80).lower()}:{normalized}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def evidence_hash(*, person_id: Any, scope: Any, session_id: Any, message_id: Any, text: Any) -> str:
    raw = "|".join(
        (
            _text(person_id, 80),
            _text(scope, 80),
            _text(session_id, 200),
            _text(message_id, 120),
            _text(text, 1800),
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def statement_fingerprint(text: Any) -> str:
    """Hash a normalized source statement without retaining its body.

    Message IDs keep event evidence auditable.  This separate fingerprint keeps
    mechanically repeated statements from becoming artificial independent
    evidence for one portrait claim.
    """
    normalized = re.sub(r"\s+", "", _text(text, 1800).lower())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


def classify_sensitivity(
    claim: Any,
    *,
    scope: str = "",
    portrait_allow_owner_sensitivity_override: bool = False,
) -> str:
    raw = _text(claim, 2000)
    if not raw:
        return LOW_SENSITIVITY
    if _has_hard_safety_or_credential_redline(raw):
        return "high"
    if portrait_allow_owner_sensitivity_override and is_private_portrait_scope(scope):
        return LOW_SENSITIVITY
    text = raw.lower()
    if any(token.lower() in text for token in _HARD_PII_SAFETY_TOKENS):
        return "high"
    return LOW_SENSITIVITY


def normalize_portrait_sensitivity(value: Any) -> str:
    cleaned = _text(value, 24).lower()
    return cleaned if cleaned in SENSITIVITY_LEVELS else ""


def normalize_memory_sensitivity(value: Any) -> str:
    cleaned = _text(value, 24).lower()
    return cleaned if cleaned in MEMORY_SENSITIVITY_LEVELS else ""


def escalate_portrait_sensitivity(
    llm_sensitivity: Any,
    claim: Any,
    *,
    scope: str = "",
    portrait_allow_owner_sensitivity_override: bool = False,
) -> str:
    """Monotonic fail-closed portrait sensitivity: max(LLM, deterministic).

    When ``portrait_allow_owner_sensitivity_override=True`` in a private scope,
    the deterministic floor only enforces hard safety/credential redlines so
    private owners can opt into recalling allergy/medical/address/trip facts.
    Group scopes ignore the override and remain strictly fail-closed.
    """
    det = classify_sensitivity(
        claim,
        scope=scope,
        portrait_allow_owner_sensitivity_override=portrait_allow_owner_sensitivity_override,
    )
    llm = normalize_portrait_sensitivity(llm_sensitivity) or LOW_SENSITIVITY
    return llm if _PORTRAIT_SENSITIVITY_RANK[llm] >= _PORTRAIT_SENSITIVITY_RANK[det] else det


def deterministic_memory_sensitivity(
    text: Any,
    *,
    scope: str = "",
    portrait_allow_owner_sensitivity_override: bool = False,
) -> str:
    """Deterministic privacy floor for memories; never downgraded by LLM output."""
    raw = _text(text, 2000)
    if not raw:
        return "internal"
    lowered = raw.lower()
    if _has_acute_self_harm_or_nondisclosure_redline(raw):
        return "restricted"
    if _has_hard_safety_or_credential_redline(raw):
        return "private"
    if is_private_portrait_scope(scope):
        if portrait_allow_owner_sensitivity_override:
            return "internal"
        if any(token.lower() in lowered for token in _HARD_PII_SAFETY_TOKENS):
            return "private"
    return "internal"


def escalate_memory_sensitivity(
    llm_sensitivity: Any,
    text: Any = "",
    *,
    scope: str = "",
    floor: str = "internal",
    portrait_allow_owner_sensitivity_override: bool = False,
) -> str:
    """Monotonic fail-closed memory sensitivity: max(LLM, deterministic, floor)."""
    llm = normalize_memory_sensitivity(llm_sensitivity) or "internal"
    det = deterministic_memory_sensitivity(
        text,
        scope=scope,
        portrait_allow_owner_sensitivity_override=portrait_allow_owner_sensitivity_override,
    )
    base = normalize_memory_sensitivity(floor) or "internal"
    return max((llm, det, base), key=lambda level: _MEMORY_SENSITIVITY_RANK[level])


def cross_scene_whitelisted_fact(
    *,
    dimension: Any,
    claim_summary: Any,
    sensitivity: Any,
    source_scope: Any,
    llm_cross_scene_safe: bool | None = None,
    target_scope: Any = "",
    portrait_allow_owner_sensitivity_override: bool = False,
) -> bool:
    """Return whether a fact may leave its source scope for its own subject.

    The first REQ-036 release is deliberately allowlist-only.  Low sensitivity
    alone is insufficient because work, schedule, location, and relationship
    details can be low-labelled yet still violate the frozen cross-scene policy.
    When ``llm_cross_scene_safe`` is supplied by the summarizer, ``False``
    always tightens (denies), while ``True`` allows benign preferences/dietary
    facts only if sensitivity is ``low`` and no hard private-domain markers hit.

    When ``portrait_allow_owner_sensitivity_override=True`` for a private source
    scope and an explicit private ``target_scope`` is provided, owner-opted
    personal facts (allergy, medical, address, trip) are no longer hard-locked
    by ``_HARD_PRIVATE_CROSS_SCENE_DENY`` while credentials and crisis redlines
    remain strictly blocked. Empty ``target_scope`` (global ``self_low_global``
    persistence) and group ``target_scope`` NEVER receive the override so
    private personal facts can never leak into group scopes.
    """
    normalized_scope = _text(source_scope, 80)
    if not is_private_portrait_scope(normalized_scope):
        return False
    if llm_cross_scene_safe is False:
        return False
    normalized_target = _text(target_scope, 80).lower()
    target_is_explicit_private = bool(
        normalized_target and is_private_portrait_scope(normalized_target)
    )
    effective_override = bool(
        portrait_allow_owner_sensitivity_override and target_is_explicit_private
    )

    normalized_sensitivity = _text(sensitivity, 24).lower()
    normalized_dimension = _text(dimension, 80).lower()
    raw_summary = _text(claim_summary, 2000)
    summary = raw_summary.lower()
    if not summary:
        return False
    if _has_hard_safety_or_credential_redline(raw_summary):
        return False

    if effective_override:
        if normalized_sensitivity not in {LOW_SENSITIVITY, "sensitive", "high"}:
            return False
        if llm_cross_scene_safe is True:
            return normalized_dimension in _OWNER_OVERRIDE_ALLOWED_DIMENSIONS
        if normalized_sensitivity == LOW_SENSITIVITY and normalized_dimension in _OWNER_OVERRIDE_ALLOWED_DIMENSIONS:
            return True
        return False

    if normalized_sensitivity != LOW_SENSITIVITY:
        return False
    if classify_sensitivity(raw_summary) != LOW_SENSITIVITY:
        return False
    if llm_cross_scene_safe is True:
        return normalized_dimension in _CROSS_SCENE_ALLOWED_DIMENSIONS
    # Fail closed when LLM did not explicitly certify cross_scene_safe, except
    # low-sensitivity preferred_address which carries no private domain payload.
    return normalized_dimension == "preferred_address"


def extract_explicit_candidates(
    text: Any,
    *,
    scope: str = "",
    high_precision_only: bool = False,
    portrait_allow_owner_sensitivity_override: bool = False,
) -> list[dict[str, Any]]:
    """Extract only self-contained first-person statements without context text."""
    own_text = strip_forward_digest_segments(text)
    if not own_text:
        return []
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in extract_profile_candidates(
        own_text,
        high_precision_only=high_precision_only,
    ):
        dimension = _text(candidate.get("profile_dimension"), 80)
        kind = _text(candidate.get("kind"), 40)
        value = _text(candidate.get("profile_value"), 80)
        normalized_value = _text(candidate.get("normalized_value"), 80)
        summary = _text(candidate.get("claim_summary"), 180)
        if (
            not dimension
            or not kind
            or not value
            or not normalized_value
            or not summary
        ):
            continue
        claim_hash = normalized_claim_hash(dimension, f"{kind}:{normalized_value}")
        if claim_hash in seen:
            continue
        seen.add(claim_hash)
        item = {
            "dimension": dimension,
            "profile_dimension": dimension,
            "profile_value": value,
            "normalized_value": normalized_value,
            "profile_polarity": kind,
            "profile_cardinality": _text(candidate.get("profile_cardinality"), 16)
            or "multi",
            "normalized_claim_hash": claim_hash,
            "claim_summary": summary,
            "sensitivity": classify_sensitivity(
                f"{value} {summary}",
                scope=scope,
                portrait_allow_owner_sensitivity_override=portrait_allow_owner_sensitivity_override,
            ),
            "producer_kind": "rule_explicit",
            "producer_version": "req036.rule.v2",
            "extractor": RULE_EXTRACTOR,
            "derivation_kind": "explicit_statement",
            "epistemic_status": "explicit",
            "extraction_quality": _text(candidate.get("extraction_quality"), 40)
            or "explicit",
            "extraction_quality_score": float(
                candidate.get("extraction_quality_score") or 0.0
            ),
            "evidence_strength": _text(candidate.get("evidence_strength"), 40)
            or "direct_statement",
            "profile_state": _text(candidate.get("profile_state"), 40) or "candidate",
            "quality_gate_passed": bool(candidate.get("quality_gate_passed")),
        }
        results.append(item)
    return results


def build_evidence(
    *,
    person_ref: Any,
    scope: Any,
    session_id: Any,
    message_id: Any,
    source_identity_key: Any,
    text: Any,
    context_refs: list[str] | None = None,
) -> dict[str, Any]:
    ref = build_person_ref(person_ref)
    return {
        "person_id": ref["person_id"],
        "origin_identity_key": _text(source_identity_key, 96) or ref["resolved_identity_key"],
        "scope": _text(scope, 80),
        "session_id": _text(session_id, 200),
        "message_id": _text(message_id, 120),
        "evidence_hash": evidence_hash(
            person_id=ref["person_id"],
            scope=scope,
            session_id=session_id,
            message_id=message_id,
            text=text,
        ),
        "statement_fingerprint": statement_fingerprint(text),
        "context_refs": [_text(item, 160) for item in (context_refs or []) if _text(item, 160)][:8],
    }


def portrait_access_decision(
    request: Any,
    *,
    portrait_allow_owner_sensitivity_override: bool = False,
) -> dict[str, Any]:
    """Return before candidate retrieval; callers must obey candidates_allowed."""
    errors = validate_portrait_request(request)
    if errors:
        return {
            "allowed": False,
            "candidates_allowed": False,
            "code": "bridge_contract_mismatch",
            "errors": errors,
            "max_sensitivity": "",
        }
    payload = request if isinstance(request, dict) else {}
    person_ref = payload.get("person_ref") if isinstance(payload.get("person_ref"), dict) else {}
    ref_errors = validate_person_ref(person_ref)
    if ref_errors:
        return {
            "allowed": False,
            "candidates_allowed": False,
            "code": "bridge_person_mismatch",
            "errors": ref_errors,
            "max_sensitivity": "",
        }
    requester = _text(payload.get("requester_person_id"), 80)
    target = _text(payload.get("target_person_id"), 80)
    purpose = _text(payload.get("purpose"), 80)
    if purpose == "disclose_to_third_party" or not requester or requester != target:
        return {
            "allowed": False,
            "candidates_allowed": False,
            "code": "portrait_third_party_forbidden",
            "errors": [],
            "max_sensitivity": "",
        }
    if person_ref.get("person_id") != target or person_ref.get("profile_status") != "active":
        return {
            "allowed": False,
            "candidates_allowed": False,
            "code": "bridge_person_mismatch",
            "errors": [],
            "max_sensitivity": "",
        }
    if person_ref.get("identity_assurance") not in {"observed", "verified", "explicit_linked"}:
        return {
            "allowed": False,
            "candidates_allowed": False,
            "code": "bridge_person_mismatch",
            "errors": [],
            "max_sensitivity": "",
        }
    req_scope = _text(payload.get("scope"), 80)
    ns_ctx = payload.get("namespace_context")
    if isinstance(ns_ctx, dict):
        ns_scope = _text(ns_ctx.get("source_scope") or ns_ctx.get("scope"), 80)
        if ns_scope:
            req_scope = ns_scope
    effective_override = bool(
        portrait_allow_owner_sensitivity_override
        and is_private_portrait_scope(req_scope)
    )
    return {
        "allowed": True,
        "candidates_allowed": True,
        "code": PURPOSE_RESULT_CODES.get(purpose, "bridge_contract_mismatch"),
        "errors": [],
        "max_sensitivity": "high" if effective_override else LOW_SENSITIVITY,
    }


def suppression_key(person_id: Any, dimension: Any, claim_hash: Any, scope: Any) -> str:
    raw = "|".join((_text(person_id, 80), _text(dimension, 80), _text(claim_hash, 80), _text(scope, 80)))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


__all__ = [name for name in globals() if name.isupper() or name in {
    "build_evidence", "classify_sensitivity", "cross_scene_whitelisted_fact",
    "deterministic_memory_sensitivity", "escalate_memory_sensitivity",
    "escalate_portrait_sensitivity", "evidence_hash", "extract_explicit_candidates",
    "is_private_portrait_scope", "normalize_memory_sensitivity",
    "normalize_portrait_sensitivity", "normalized_claim_hash",
    "portrait_access_decision", "portrait_owner_sensitivity_override_enabled",
    "statement_fingerprint", "suppression_key",
}]
