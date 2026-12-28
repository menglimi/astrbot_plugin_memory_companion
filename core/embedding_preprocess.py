"""Asymmetric embedding prefixing, 60/40 head-tail truncation, and revision fingerprinting.

Supports asymmetric retrieval models (BGE, E5, Qwen3-Embedding, Nomic, etc.)
with optional ``embedding_query_prefix`` and ``embedding_doc_prefix`` while
keeping default empty prefixes 100% byte-for-byte identical for existing users.
"""

from __future__ import annotations

import hashlib
from typing import Any

from .models import clean_text

DEFAULT_EMBEDDING_MAX_CHARS = 1200
HEAD_TAIL_SEPARATOR = " ... "


def normalize_embedding_prefix(prefix: Any, *, max_len: int = 240) -> str:
    """Normalize an optional embedding prefix preserving intentional trailing whitespace."""
    if not isinstance(prefix, str):
        return ""
    # Strip leading/trailing newlines & control chars, keep single trailing space if provided.
    text = prefix.replace("\r", " ").replace("\n", " ")
    if not text.strip():
        return ""
    return text[:max_len]


def fit_text_for_embedding(
    text: Any,
    *,
    max_chars: int = DEFAULT_EMBEDDING_MAX_CHARS,
    head_ratio: float = 0.60,
) -> str:
    """Smart 60% head / 40% tail truncation preserving opening context & closing resolution.

    When ``len(cleaned) <= max_chars`` (or ``max_chars <= 0``), returns the
    cleaned text untouched.
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    limit = int(max_chars or 0)
    if limit <= 0 or len(raw) <= limit:
        return raw
    sep = HEAD_TAIL_SEPARATOR
    if limit <= len(sep) + 4:
        return raw[:limit]
    usable = limit - len(sep)
    ratio = min(0.85, max(0.15, float(head_ratio)))
    head_len = max(1, int(round(usable * ratio)))
    tail_len = max(1, usable - head_len)
    head = raw[:head_len].rstrip()
    tail = raw[-tail_len:].lstrip()
    if not tail:
        return head[:limit]
    combined = f"{head}{sep}{tail}"
    return combined[:limit]


def apply_embedding_prefix(
    text: Any,
    prefix: Any = "",
    *,
    max_chars: int = DEFAULT_EMBEDDING_MAX_CHARS,
    head_ratio: float = 0.60,
) -> str:
    """Apply optional asymmetric embedding prefix + 60/40 smart truncation.

    Never mutates stored memory content or FTS text; callers only pass the
    returned string to embedding provider APIs.
    """
    norm_prefix = normalize_embedding_prefix(prefix)
    limit = max(0, int(max_chars or 0))
    if not norm_prefix:
        return fit_text_for_embedding(text, max_chars=limit, head_ratio=head_ratio)

    # Reserve prefix length inside max_chars so total input stays bounded.
    body_limit = max(32, limit - len(norm_prefix)) if limit > 0 else 0
    body = fit_text_for_embedding(text, max_chars=body_limit, head_ratio=head_ratio)
    if not body:
        return ""
    if body.startswith(norm_prefix):
        return body
    return f"{norm_prefix}{body}"


def prefix_revision_token(doc_prefix: Any) -> str:
    """Return a stable revision token for non-empty ``embedding_doc_prefix``.

    Returns ``""`` when ``doc_prefix`` is empty so existing fingerprints and
    ``normalized_key`` remain 100% lossless and never trigger spurious rebuilds.
    """
    norm = normalize_embedding_prefix(doc_prefix)
    if not norm:
        return ""
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return f"dpfx:{digest}"


def compose_fingerprint_revision(base_revision: Any = "", *, doc_prefix: Any = "") -> str:
    """Combine an optional base revision string with the ``doc_prefix`` token."""
    base = clean_text(base_revision, 96)
    token = prefix_revision_token(doc_prefix)
    if not token:
        return base
    if not base:
        return token
    if token in base.split("|"):
        return base
    return f"{base}|{token}"[:120]


def _read_config_str(config: Any, key: str, default: str = "") -> str:
    if config is None:
        return default
    str_getter = getattr(config, "str", None)
    if callable(str_getter):
        return str_getter(key, default)
    getter = getattr(config, "get", None)
    if callable(getter):
        value = getter(key, default)
        if value is None:
            return default
        text = str(value)
        return text if text.strip() else default
    return default


def prepare_provider_embedding_text(
    config: Any,
    text: str,
    *,
    usage_task: str = "memory_embedding",
    max_chars: int = DEFAULT_EMBEDDING_MAX_CHARS,
) -> tuple[str, str]:
    """Return ``(prefixed_fitted_text, doc_prefix)`` for query vs document embedding calls."""
    if config is None:
        return fit_text_for_embedding(text, max_chars=max_chars), ""
    doc_prefix = normalize_embedding_prefix(_read_config_str(config, "retrieval_advanced.embedding_doc_prefix", ""))
    if usage_task == "memory_embedding_query":
        prefix = normalize_embedding_prefix(_read_config_str(config, "retrieval_advanced.embedding_query_prefix", ""))
    else:
        prefix = doc_prefix
    return apply_embedding_prefix(text, prefix, max_chars=max_chars), doc_prefix


def query_prefix_cache_tag(query_prefix: Any) -> str:
    """Return a short cache discriminator when ``embedding_query_prefix`` is non-empty."""
    norm = normalize_embedding_prefix(query_prefix)
    if not norm:
        return ""
    return f"qpfx:{hashlib.sha256(norm.encode('utf-8')).hexdigest()[:10]}"
