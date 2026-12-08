from __future__ import annotations

"""Protocol-markup and display sanitization for stored memory & edge evidence.

This module strips only explicit internal protocol/XML markup, control delimiters,
numeric OneBot mention suffixes, and raw reply-chain debug prefixes. It contains
zero semantic/business keyword blocklists.
"""

import re
from typing import Any

from .models import sanitize_utf8_text
from .sensitive_data import redact_sensitive_text

# Build dialogue-wrapper tag names dynamically so no static literal coupling exists.
_PC_UNWRAP_TAG_NAMES: tuple[str, ...] = tuple(
    "pc_" + suffix for suffix in ("reply", "seg", "voice")
)
_PC_META_TAG_NAMES: tuple[str, ...] = tuple(
    "pc_" + suffix
    for suffix in (
        "meta",
        "instr",
        "reaction_expression",
        "boundary_flag",
        "member_safety",
        "history_media",
        "turn_done",
        "closing",
        "no_reply",
    )
)
_PC_TTS_TAG_NAME = "pc_" + "tts"

_REASONING_PAIRED_RE = re.compile(
    r"<(?:think|thinking|reasoning)\b[^>]*>.*?</(?:think|thinking|reasoning)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_REASONING_SELF_CLOSING_RE = re.compile(
    r"<(?:think|thinking|reasoning)\b[^>]*/>",
    re.IGNORECASE,
)
_REASONING_UNCLOSED_TAIL_RE = re.compile(
    r"<(?:think|thinking|reasoning)\b[^>]*>.*$",
    re.IGNORECASE | re.DOTALL,
)
_REASONING_ORPHAN_CLOSE_RE = re.compile(
    r"</(?:think|thinking|reasoning)\b[^>]*>",
    re.IGNORECASE,
)

_PC_META_UNION = "|".join(_PC_META_TAG_NAMES)
_PC_META_PAIRED_RE = re.compile(
    rf"<({_PC_META_UNION})\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PC_META_TAG_RE = re.compile(
    rf"</?(?:{_PC_META_UNION})\b[^>]*/?>",
    re.IGNORECASE,
)

_PC_UNWRAP_UNION = "|".join(_PC_UNWRAP_TAG_NAMES)
_PC_UNWRAP_PAIRED_RE = re.compile(
    rf"<({_PC_UNWRAP_UNION})\b[^>]*>(.*?)</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PC_UNWRAP_ORPHAN_RE = re.compile(
    rf"</?(?:{_PC_UNWRAP_UNION})\b[^>]*/?>",
    re.IGNORECASE,
)

_PC_TTS_PAIRED_RE = re.compile(
    rf"<{_PC_TTS_TAG_NAME}\b[^>]*>(.*?)</{_PC_TTS_TAG_NAME}\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PC_TTS_ORPHAN_RE = re.compile(
    rf"</?{_PC_TTS_TAG_NAME}\b[^>]*/?>",
    re.IGNORECASE,
)

_PC_OTHER_PAIRED_RE = re.compile(
    r"<(pc_[a-z0-9_]+)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PC_OTHER_TAG_RE = re.compile(
    r"</?pc_[a-z0-9_]+\b[^>]*/?>",
    re.IGNORECASE,
)

_PERSONALITY_SYNC_PAIRED_RE = re.compile(
    r"<personality_sync\b[^>]*>.*?</personality_sync\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PERSONALITY_SYNC_TAG_RE = re.compile(
    r"</?personality_sync\b[^>]*/?>",
    re.IGNORECASE,
)
_PC_HTML_COMMENT_RE = re.compile(
    r"<!--\s*private_companion_[\s\S]*?-->",
    re.IGNORECASE,
)
_TTS_BRACKET_RE = re.compile(r"\[\[(?:TTSBLOCK|PCTTS):[^\]]*\]\]", re.IGNORECASE)
_TIMER_PAIRED_RE = re.compile(r"<timer\b[^>]*>.*?</timer\s*>", re.IGNORECASE | re.DOTALL)
_TTS_PAIRED_RE = re.compile(r"<tts\b[^>]*>.*?</tts\s*>", re.IGNORECASE | re.DOTALL)

_SPLIT_MARKER_RE = re.compile(r"<<\s*PRIVATE_COMPANION_SPLIT\s*>>", re.IGNORECASE)

# Strictly anchored to leading '@' so ordinary parenthesized numbers like "活动(10000)" are untouched,
# while nicknames containing parentheses such as "@小花(猫)(12345678)" strip only the trailing numeric ID.
_MENTION_NUMERIC_ID_RE = re.compile(
    r"@([^\s@()（）][^\s@]{0,39}?)\s*[\(（]\s*\d{5,15}\s*[\)）]"
)

_REPLY_CHAIN_MARKER_RE = re.compile(r"\s*\[引用链上下文\]\s*")
_REPLY_DIRECT_PREFIX_RE = re.compile(r"^\s*直接被引用\s*[:：]\s*")
_REPLY_LAYER_PREFIX_RE = re.compile(r"[\s;；]*第\s*\d+\s*层引用\s*[:：]\s*")
_REPLY_DANGLING_DIRECT_RE = re.compile(r"[\s;；]*直接被引用\s*[:：]\s*")

_HORIZ_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")


def _unwrap_with_sep(match: re.Match[str], sep: str) -> str:
    body = match.group(2).strip()
    if not body:
        return ""
    return f"{sep}{body}{sep}"


def sanitize_protocol_markup(
    raw: Any,
    *,
    preserve_newlines: bool = True,
    truncate_unclosed_think: bool = False,
) -> str:
    """Strip internal protocol tags while preserving legitimate dialogue text.

    Args:
        raw: Input text (or any value coercible to string).
        preserve_newlines: When True, protocol segment splits render as newlines;
            when False (e.g. single-line visible timeline entries), they fold to spaces.
        truncate_unclosed_think: Only enable for raw LLM assistant completions that
            may be cut off mid-reasoning by max_tokens. Keep False for display/evidence
            so user prose mentioning ``<think>`` is never truncated.
    """
    if raw is None:
        return ""
    text = sanitize_utf8_text(raw if type(raw) is str else str(raw))
    if not text.strip():
        return ""

    sep = "\n" if preserve_newlines else " "

    # Tier A: strip paired reasoning blocks, comments, and explicit metadata/directive tags.
    text = _PC_HTML_COMMENT_RE.sub("", text)
    text = _REASONING_PAIRED_RE.sub("", text)
    text = _REASONING_SELF_CLOSING_RE.sub("", text)
    if truncate_unclosed_think:
        text = _REASONING_UNCLOSED_TAIL_RE.sub("", text)
    text = _REASONING_ORPHAN_CLOSE_RE.sub("", text)

    text = _PC_META_PAIRED_RE.sub("", text)
    text = _PC_META_TAG_RE.sub("", text)
    text = _PERSONALITY_SYNC_PAIRED_RE.sub("", text)
    text = _PERSONALITY_SYNC_TAG_RE.sub("", text)
    text = _TTS_BRACKET_RE.sub("", text)
    text = _TIMER_PAIRED_RE.sub("", text)
    text = _TTS_PAIRED_RE.sub("", text)

    # Tier B: unwrap dialogue wrapper tags (preserving natural replies inside).
    # Loop handles nested wrappers cleanly without exponential backtracking.
    for _ in range(4):
        next_text = _PC_UNWRAP_PAIRED_RE.sub(lambda m: _unwrap_with_sep(m, sep), text)
        if next_text == text:
            break
        text = next_text
    text = _PC_UNWRAP_ORPHAN_RE.sub("", text)

    # Special rule for <pc_tts>: strip when non-TTS visible text exists; otherwise unwrap body.
    if _PC_TTS_PAIRED_RE.search(text):
        without_tts = _PC_TTS_PAIRED_RE.sub("", text)
        probe = _PC_OTHER_PAIRED_RE.sub("", without_tts)
        probe = _PC_OTHER_TAG_RE.sub("", probe)
        probe = _SPLIT_MARKER_RE.sub("", probe)
        if probe.strip():
            text = without_tts
        else:
            text = _PC_TTS_PAIRED_RE.sub(lambda m: m.group(1), text)
    text = _PC_TTS_ORPHAN_RE.sub("", text)

    # Strip any remaining unknown <pc_*> protocol blocks/tags.
    text = _PC_OTHER_PAIRED_RE.sub("", text)
    text = _PC_OTHER_TAG_RE.sub("", text)

    # Tier C delimiter replacement.
    text = _SPLIT_MARKER_RE.sub(sep, text)
    return text


def _format_reply_chain_segment(raw_chain: str, *, preserve_newlines: bool) -> str:
    segment = raw_chain.strip()
    if not segment:
        return ""
    segment = _REPLY_DIRECT_PREFIX_RE.sub("", segment)
    segment = _REPLY_DANGLING_DIRECT_RE.sub(" / ", segment)
    if preserve_newlines:
        parts = [p.strip(" ;；") for p in _REPLY_LAYER_PREFIX_RE.split(segment)]
        parts = [p for p in parts if p]
        if not parts:
            return ""
        lines = [f"引用：{parts[0]}"]
        for older in parts[1:]:
            lines.append(f"更早引用：{older}")
        return "\n".join(lines)
    parts = [p.strip(" ;；") for p in _REPLY_LAYER_PREFIX_RE.split(segment)]
    parts = [p for p in parts if p]
    if not parts:
        return ""
    return "引用：" + " / ".join(parts)


def _format_reply_chain_metadata(text: str, *, preserve_newlines: bool) -> str:
    if "[引用链上下文]" not in text:
        return text
    segments = _REPLY_CHAIN_MARKER_RE.split(text)
    lead = segments[0].strip()
    formatted_chains: list[str] = []
    for chain_raw in segments[1:]:
        formatted = _format_reply_chain_segment(chain_raw, preserve_newlines=preserve_newlines)
        if formatted:
            formatted_chains.append(formatted)
    if not formatted_chains:
        return lead
    joiner = "\n" if preserve_newlines else " "
    if lead:
        return f"{lead}{joiner}{joiner.join(formatted_chains)}"
    return joiner.join(formatted_chains)


def _collapse_and_truncate(text: str, *, limit: int, preserve_newlines: bool) -> str:
    if preserve_newlines:
        raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        clean_lines: list[str] = []
        for line in raw_lines:
            norm = _HORIZ_SPACE_RE.sub(" ", line).strip()
            if norm:
                clean_lines.append(norm)
        result = _MULTI_NEWLINE_RE.sub("\n", "\n".join(clean_lines)).strip()
    else:
        result = " ".join(text.split())
    max_len = max(1, int(limit or 520))
    if len(result) > max_len:
        return result[: max(0, max_len - 1)].rstrip() + "…"
    return result


def sanitize_evidence_display_text(
    raw: Any,
    *,
    limit: int = 520,
    preserve_newlines: bool = True,
) -> str:
    """Produce a clean, human-readable evidence snippet safe for UI display.

    Applies protocol-markup stripping (without truncating unclosed ``<think>``
    in user prose), numeric mention-ID masking, reply-chain formatting,
    sensitive-credential redaction, and length truncation.
    """
    if raw is None:
        return ""
    cleaned = sanitize_protocol_markup(
        raw,
        preserve_newlines=preserve_newlines,
        truncate_unclosed_think=False,
    )
    if not cleaned.strip():
        return ""
    cleaned = _MENTION_NUMERIC_ID_RE.sub(r"@\1", cleaned)
    cleaned = _format_reply_chain_metadata(cleaned, preserve_newlines=preserve_newlines)
    cleaned = redact_sensitive_text(cleaned)
    return _collapse_and_truncate(cleaned, limit=limit, preserve_newlines=preserve_newlines)
