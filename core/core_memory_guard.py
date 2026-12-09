"""Pure-Python guardrails, filtering, and validity normalization for core memory.

Keeps per-block size limits, user-configured regex filtering, and ISO
``valid_from``/``valid_to`` parsing in one isolated, testable module shared
across write-time (``save_core_memory_block``), render-time
(``InjectionComposer._build_core_memory_lines``), and background consolidation.

Contains zero built-in topic/keyword wordlists: filtering is strictly opt-in
through user-configured regular expressions.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import json
import re
from typing import Any, Sequence

from .astrbot_compat import logger
from .local_time import local_tz
from .models import clean_text

_CLAUSE_SPLIT_RE = re.compile(r"([。！？!?；;\r\n]+)")
_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_HARD_SENTENCE_BREAKS = frozenset("。！？!?；;")
_SOFT_CLAUSE_BREAKS = frozenset("，, \t\n")
_LEADING_SEP_RE = re.compile(r"^[\s。！？!?；;,，、]+")
_TRAILING_DANGLING_RE = re.compile(r"[\s；;,，、]+$")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_VALID_MODES = frozenset({"explicit_only", "proactive"})


def normalize_llm_management_mode(raw: Any) -> str:
    """Normalize ``core_memory.llm_management_mode`` to a known value."""
    text = clean_text(raw, 32).lower()
    return text if text in _VALID_MODES else "explicit_only"


def parse_configured_strings(raw: Any, *, split_commas: bool = False) -> list[str]:
    """Parse a string list from a Python sequence, JSON array string, or delimited text.

    When ``split_commas`` is False (used for regular expressions so quantifiers
    like ``{1,3}`` stay intact), plain text is split on line breaks only.
    """
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        items = [str(item) for item in raw]
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        parsed_json = False
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
                items = list(parsed)
                parsed_json = True
        if not parsed_json:
            if split_commas:
                items = re.split(r"[\r\n,，;；]+", stripped)
            else:
                items = stripped.splitlines()
    else:
        return []

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = str(item or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


@lru_cache(maxsize=64)
def _compile_pattern_tuple(pattern_texts: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    for raw in pattern_texts:
        try:
            pattern = re.compile(raw, re.IGNORECASE)
        except re.error as exc:
            logger.warning(
                "[MemoryCompanion] 忽略非法核心记忆过滤正则 %r: %s",
                raw[:80],
                exc,
            )
            continue
        if pattern.search("") is not None:
            logger.warning(
                "[MemoryCompanion] 忽略可匹配空字符串的核心记忆过滤正则 %r（防止误清空全部核心块）",
                raw[:80],
            )
            continue
        compiled.append(pattern)
    return tuple(compiled)


def compile_filter_patterns(raw: Any) -> tuple[re.Pattern[str], ...]:
    """Compile user-configured regex filter patterns safely (fail-safe on bad regex)."""
    if isinstance(raw, tuple) and all(isinstance(item, re.Pattern) for item in raw):
        return raw
    texts = tuple(parse_configured_strings(raw, split_commas=False))
    if not texts:
        return ()
    return _compile_pattern_tuple(texts)


def filter_core_memory_text(text: str, patterns: Any) -> tuple[str, bool]:
    """Strip clauses or spans matching user-configured regex patterns.

    Returns ``(filtered_text, changed)``. When no patterns are configured or no
    pattern matches, returns ``(text, False)`` unchanged.
    """
    if not text:
        return "", False
    compiled = compile_filter_patterns(patterns)
    if not compiled:
        return text, False
    if not any(pattern.search(text) for pattern in compiled):
        return text, False

    tokens = _CLAUSE_SPLIT_RE.split(text)
    kept_pairs: list[tuple[str, str]] = []
    idx = 0
    while idx < len(tokens):
        clause = tokens[idx]
        sep = tokens[idx + 1] if idx + 1 < len(tokens) else ""
        idx += 2
        if not clause.strip():
            continue
        if any(pattern.search(clause) for pattern in compiled):
            continue
        kept_pairs.append((clause.strip(), sep))

    if not kept_pairs:
        result = ""
    else:
        pieces: list[str] = []
        for pos, (clause, sep) in enumerate(kept_pairs):
            pieces.append(clause)
            if pos < len(kept_pairs) - 1:
                pieces.append(sep if sep else "；")
            elif sep and sep[0] in "。！？!?":
                pieces.append(sep[0])
        result = "".join(pieces)

    # Also handle patterns that spanned across clause separators.
    for pattern in compiled:
        if result and pattern.search(result):
            result = pattern.sub("", result)

    result = _MULTI_SPACE_RE.sub(" ", result)
    result = _MULTI_NEWLINE_RE.sub("\n\n", result)
    result = _LEADING_SEP_RE.sub("", result)
    result = _TRAILING_DANGLING_RE.sub("", result).strip()
    return result, (result != text)


def enforce_block_char_limit(content: str, max_block_chars: int) -> tuple[str, bool]:
    """Clamp a single core memory block to ``max_block_chars`` when > 0.

    Returns ``(text, truncated)``. When ``max_block_chars <= 0`` (default),
    returns ``(content, False)`` untouched.
    """
    try:
        limit = int(max_block_chars or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0 or len(content) <= limit:
        return content, False
    if limit <= 1:
        return content[:limit], True

    window = content[:limit]
    min_cut = max(1, limit // 2)

    # Prefer ending right after a natural sentence boundary.
    best_hard = -1
    for idx in range(len(window) - 1, min_cut - 1, -1):
        if window[idx] in _HARD_SENTENCE_BREAKS:
            best_hard = idx
            break
    if best_hard >= min_cut:
        candidate = window[: best_hard + 1].rstrip()
        if candidate and len(candidate) <= limit:
            return candidate, True

    # Next prefer a softer clause/word break followed by ellipsis.
    soft_window = content[: limit - 1]
    best_soft = -1
    for idx in range(len(soft_window) - 1, min_cut - 1, -1):
        if soft_window[idx] in _SOFT_CLAUSE_BREAKS:
            best_soft = idx
            break
    if best_soft >= min_cut:
        prefix = soft_window[:best_soft].rstrip("，,、；; \t\n")
        if prefix:
            return f"{prefix}…", True

    clipped = soft_window.rstrip()
    return (f"{clipped}…" if clipped else content[:limit]), True


def normalize_core_valid_time(value: Any, *, is_end: bool = False) -> tuple[str, bool]:
    """Normalize an optional ISO date or datetime bound into canonical UTC ISO-8601.

    Date-only strings (``YYYY-MM-DD``) resolve in local timezone to start-of-day
    (``00:00:00``) for ``valid_from`` and end-of-day (``23:59:59``) for
    ``valid_to`` so both SQLite ``julianday()`` and ``memory_revision.current_memory``
    interpret the window identically.
    """
    raw = clean_text(value, 80)
    if not raw:
        return "", True
    date_match = _DATE_ONLY_RE.fullmatch(raw)
    if date_match:
        try:
            year, month, day = (int(part) for part in date_match.groups())
            dt = datetime(
                year,
                month,
                day,
                23 if is_end else 0,
                59 if is_end else 0,
                59 if is_end else 0,
                tzinfo=local_tz(),
            )
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds"), True
        except ValueError:
            return "", False
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return "", False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_tz())
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds"), True


def is_valid_time_order(valid_from: str, valid_to: str) -> bool:
    """Return True unless both bounds are present and ``valid_from > valid_to``."""
    if not valid_from or not valid_to:
        return True
    try:
        start = datetime.fromisoformat(valid_from.replace("Z", "+00:00"))
        end = datetime.fromisoformat(valid_to.replace("Z", "+00:00"))
    except ValueError:
        return False
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return start <= end


def format_core_updated_date(value: Any) -> str:
    """Format a record timestamp as a local ``YYYY-MM-DD`` date for `<block updated=...>`."""
    raw = clean_text(value, 80)
    if not raw:
        return ""
    if _DATE_ONLY_RE.fullmatch(raw):
        return raw
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:10] if _DATE_ONLY_RE.fullmatch(raw[:10]) else ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(local_tz()).date().isoformat()


def pattern_fingerprint(raw: Any) -> tuple[str, ...]:
    """Stable hashable cache key fragment for configured regex filter patterns."""
    return tuple(parse_configured_strings(raw, split_commas=False))


__all__ = [
    "compile_filter_patterns",
    "enforce_block_char_limit",
    "filter_core_memory_text",
    "format_core_updated_date",
    "is_valid_time_order",
    "normalize_core_valid_time",
    "normalize_llm_management_mode",
    "parse_configured_strings",
    "pattern_fingerprint",
]
