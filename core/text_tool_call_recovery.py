"""Deterministic plain-text tool-call parser with strict JSON Schema validation.

Recovers well-formed tool calls emitted inside plain text by weak OpenAI-compatible
relays (``<tool_call>{...}</tool_call>``, ``<invoke name="...">...</invoke>``,
or DSML ``function_calls`` blocks) while:
  - Strictly skipping fenced Markdown code blocks (`` ```...``` ``) and inline
    backtick spans so documentation/examples NEVER false-trigger;
  - Strictly validating tool names against a caller-supplied schema allowlist;
  - Strictly validating parameter types, required keys, enums, and
    ``additionalProperties`` — ZERO arbitrary execution, ZERO silent coercion
    of broken arguments.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any, Mapping

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", re.IGNORECASE)
_INVOKE_TAG_RE = re.compile(
    r"<invoke\s+name=[\"']([a-zA-Z0-9_.-]+)[\"']\s*>([\s\S]*?)</invoke>",
    re.IGNORECASE,
)
_PARAM_TAG_RE = re.compile(
    r"<parameter\s+name=[\"']([a-zA-Z0-9_.-]+)[\"']\s*>([\s\S]*?)</parameter>",
    re.IGNORECASE,
)
_DSML_CALL_RE = re.compile(
    r"<[|｜]DSML[|｜]invoke\s+name=[\"']([a-zA-Z0-9_.-]+)[\"']\s*>([\s\S]*?)</[|｜]DSML[|｜]invoke>",
    re.IGNORECASE,
)
_DSML_PARAM_RE = re.compile(
    r"<[|｜]DSML[|｜]parameter\s+name=[\"']([a-zA-Z0-9_.-]+)[\"'][^>]*>([\s\S]*?)</[|｜]DSML[|｜]parameter>",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RecoveredToolCall:
    """Validated tool call recovered from plain text."""

    name: str
    arguments: dict[str, Any]
    source_format: str


@dataclass(frozen=True)
class ToolCallRecoveryResult:
    """Result of scanning plain text for recoverable tool calls."""

    calls: tuple[RecoveredToolCall, ...] = ()
    rejected: tuple[dict[str, str], ...] = ()
    cleaned_text: str = ""


def _mask_code_spans(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Return masked text (code blocks replaced with spaces) keeping indices identical."""
    chars = list(text)
    spans: list[tuple[int, int]] = []
    for pattern in (_FENCED_CODE_RE, _INLINE_CODE_RE):
        for match in pattern.finditer(text):
            start, end = match.span()
            spans.append((start, end))
            for i in range(start, end):
                if chars[i] != "\n":
                    chars[i] = " "
    return "".join(chars), spans


def _type_matches(expected_type: str, value: Any) -> bool:
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "null":
        return value is None
    return False


def validate_arguments_against_schema(
    arguments: Any,
    schema: Mapping[str, Any],
) -> tuple[bool, str]:
    """Strict deterministic JSON Schema subset validator for tool arguments."""
    if not isinstance(arguments, dict):
        return False, "arguments_must_be_object"

    props = schema.get("properties")
    prop_map = props if isinstance(props, Mapping) else {}
    required = schema.get("required")
    if isinstance(required, (list, tuple)):
        for req_key in required:
            if str(req_key) not in arguments:
                return False, f"missing_required:{req_key}"

    additional = schema.get("additionalProperties", True)
    for key, val in arguments.items():
        if key not in prop_map:
            if additional is False:
                return False, f"unexpected_property:{key}"
            continue
        spec = prop_map[key]
        if not isinstance(spec, Mapping):
            continue
        exp_type = spec.get("type")
        if isinstance(exp_type, str):
            if not _type_matches(exp_type, val):
                return False, f"invalid_type:{key}:expected_{exp_type}"
        elif isinstance(exp_type, list):
            if not any(_type_matches(str(t), val) for t in exp_type):
                return False, f"invalid_type:{key}"
        enum_vals = spec.get("enum")
        if isinstance(enum_vals, list) and val not in enum_vals:
            return False, f"invalid_enum:{key}"
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if "minimum" in spec and val < spec["minimum"]:
                return False, f"below_minimum:{key}"
            if "maximum" in spec and val > spec["maximum"]:
                return False, f"above_maximum:{key}"
        if isinstance(val, list) and isinstance(spec.get("items"), Mapping):
            item_type = spec["items"].get("type")
            if isinstance(item_type, str):
                for elem in val:
                    if not _type_matches(item_type, elem):
                        return False, f"invalid_array_item:{key}"
    return True, ""


def _parse_tag_value(raw_text: str, spec: Mapping[str, Any] | None) -> Any:
    stripped = raw_text.strip()
    expected = str((spec or {}).get("type") or "")
    if expected == "string":
        return stripped
    try:
        return json.loads(stripped)
    except Exception:
        return stripped


def recover_text_tool_calls(
    text: str,
    tool_schemas: Mapping[str, Mapping[str, Any]],
) -> ToolCallRecoveryResult:
    """Scan ``text`` outside Markdown code spans and recover strictly schema-valid tool calls."""
    if not isinstance(text, str) or not text.strip() or not tool_schemas:
        return ToolCallRecoveryResult(calls=(), rejected=(), cleaned_text=str(text or ""))

    masked, _spans = _mask_code_spans(text)
    recovered: list[RecoveredToolCall] = []
    rejected: list[dict[str, str]] = []
    removal_spans: list[tuple[int, int]] = []

    def _validate_and_accept(name: str, args: Any, fmt: str, span: tuple[int, int]) -> None:
        if name not in tool_schemas:
            rejected.append({"name": name, "format": fmt, "reason": "unknown_tool"})
            return
        ok, reason = validate_arguments_against_schema(args, tool_schemas[name])
        if not ok:
            rejected.append({"name": name, "format": fmt, "reason": reason})
            return
        recovered.append(RecoveredToolCall(name=name, arguments=dict(args), source_format=fmt))
        removal_spans.append(span)

    # 1. <tool_call>{"name": "...", "arguments": {...}}</tool_call>
    for match in _TOOL_CALL_TAG_RE.finditer(masked):
        raw_json = text[match.start(1) : match.end(1)]
        try:
            obj = json.loads(raw_json)
        except Exception:
            rejected.append({"name": "", "format": "tool_call_tag", "reason": "invalid_json"})
            continue
        if not isinstance(obj, dict):
            rejected.append({"name": "", "format": "tool_call_tag", "reason": "root_not_object"})
            continue
        name = str(obj.get("name") or "").strip()
        args = obj.get("arguments", obj.get("parameters", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                rejected.append({"name": name, "format": "tool_call_tag", "reason": "invalid_arguments_json"})
                continue
        _validate_and_accept(name, args, "tool_call_tag", match.span())

    # 2. <invoke name="..."><parameter name="...">...</parameter></invoke>
    for pattern, param_re, fmt in (
        (_INVOKE_TAG_RE, _PARAM_TAG_RE, "xml_invoke"),
        (_DSML_CALL_RE, _DSML_PARAM_RE, "dsml_invoke"),
    ):
        for match in pattern.finditer(masked):
            name = match.group(1).strip()
            inner = text[match.start(2) : match.end(2)]
            schema = tool_schemas.get(name) if name in tool_schemas else None
            prop_map = schema.get("properties") if isinstance(schema, Mapping) else {}
            args: dict[str, Any] = {}
            for pm in param_re.finditer(inner):
                pname = pm.group(1).strip()
                pval_raw = pm.group(2)
                pspec = prop_map.get(pname) if isinstance(prop_map, Mapping) else None
                args[pname] = _parse_tag_value(pval_raw, pspec if isinstance(pspec, Mapping) else None)
            _validate_and_accept(name, args, fmt, match.span())

    # Remove accepted tool-call tags cleanly from prose text.
    cleaned = text
    for start, end in sorted(removal_spans, reverse=True):
        cleaned = cleaned[:start] + cleaned[end:]
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    return ToolCallRecoveryResult(
        calls=tuple(recovered),
        rejected=tuple(rejected),
        cleaned_text=cleaned,
    )
