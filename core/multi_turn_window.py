"""Zero-LLM position-independent multi-turn window association (MIT Clean-Room).

Enables natural associative recall across the recent 3–5 conversation turns
without making any extra LLM or embedding API calls. Each turn in the active
window is matched independently against graph/entity anchors, lexical terms,
and lightweight local signed-hash subword vectors (plus any already-cached
dense vectors when available), then aggregated with position-independent MAX:

    assoc_score(m) = max_{t in W} match_score(turn_t, m)

Because there is no recency decay across turns inside the window, a topic or
entity mentioned 3–4 messages ago (e.g. "上次那家拉面") still fires at full
strength even when the latest message is brief conversational noise ("哈哈").
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import math
import re
from typing import Any

from .models import clean_text

DEFAULT_MULTI_TURN_WINDOW_SIZE = 5
MAX_MULTI_TURN_WINDOW_SIZE = 5
MIN_MULTI_TURN_WINDOW_SIZE = 1
DEFAULT_ANCHOR_VECTOR_DIM = 256
MULTI_TURN_ASSOC_THRESHOLD = 0.26
MAX_WINDOW_SEARCH_TERMS = 16

_PROTOCOL_TAG_RE = re.compile(r"\[(?:CQ|At|Reply|Image|File|Record|Video|Forward):[^\]]*\]", re.IGNORECASE)
_AT_HANDLE_RE = re.compile(r"@\S+")
_TOKEN_ASCII_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,31}", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]{2,}")
_STRIP_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def clean_turn_text(raw: Any, *, max_chars: int = 400) -> str:
    """Normalize a single chat turn by removing protocol tags and excess space."""
    text = clean_text(raw, max_chars)
    if not text:
        return ""
    text = _PROTOCOL_TAG_RE.sub(" ", text)
    text = _AT_HANDLE_RE.sub(" ", text)
    return clean_text(text, max_chars)


def _compact_alnum_cjk(text: str) -> str:
    return _STRIP_PUNCT_RE.sub("", text.casefold())


def _is_repeated_char_noise(compact: str) -> bool:
    """Detect pure single-character repetition (e.g. '哈哈哈哈', '嗯嗯', '....')."""
    if len(compact) < 2:
        return True
    unique_chars = set(compact)
    return len(unique_chars) == 1


def default_turn_tokenize(text: str) -> list[str]:
    """Script-based zero-wordlist tokenizer for ASCII tokens and CJK runs/bigrams."""
    cleaned = clean_turn_text(text, max_chars=400)
    if not cleaned:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        norm = tok.strip().casefold()
        if len(norm) < 2 or norm in seen or _is_repeated_char_noise(norm):
            return
        seen.add(norm)
        tokens.append(norm)

    for match in _TOKEN_ASCII_RE.finditer(cleaned):
        _add(match.group(0))

    for match in _CJK_RUN_RE.finditer(cleaned):
        run = match.group(0)
        if len(run) <= 6:
            _add(run)
        if len(run) >= 2:
            for i in range(len(run) - 1):
                _add(run[i : i + 2])
        if len(run) >= 3:
            for i in range(len(run) - 2):
                _add(run[i : i + 3])
    return tokens


def lightweight_anchor_vector(
    text: str,
    *,
    tokens: Sequence[str] | None = None,
    dim: int = DEFAULT_ANCHOR_VECTOR_DIM,
) -> tuple[float, ...]:
    """Build a deterministic L2-normalized local signed-hash subword vector.

    Zero network calls, zero LLM calls, and zero external dependencies.
    """
    n_dim = max(32, min(1024, int(dim or DEFAULT_ANCHOR_VECTOR_DIM)))
    cleaned = clean_turn_text(text, max_chars=600)
    compact = _compact_alnum_cjk(cleaned)
    if len(compact) < 2 or _is_repeated_char_noise(compact):
        return ()

    features: list[tuple[str, float]] = []
    tok_list = list(tokens) if tokens is not None else default_turn_tokenize(cleaned)
    for tok in tok_list[:48]:
        norm = tok.casefold()
        if len(norm) >= 2 and not _is_repeated_char_noise(norm):
            weight = 1.45 if len(norm) >= 3 else 1.15
            features.append((f"t:{norm}", weight))

    # Add contiguous character 2-grams and 3-grams for fuzzy CJK/Latin subword recall.
    capped = compact[:240]
    for i in range(len(capped) - 1):
        bg = capped[i : i + 2]
        if not _is_repeated_char_noise(bg):
            features.append((f"2:{bg}", 0.85))
    for i in range(len(capped) - 2):
        tg = capped[i : i + 3]
        if not _is_repeated_char_noise(tg):
            features.append((f"3:{tg}", 1.05))

    if not features:
        return ()

    vec = [0.0] * n_dim
    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8", errors="ignore"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % n_dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    norm_sq = math.fsum(v * v for v in vec)
    if norm_sq <= 1e-12:
        return ()
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv_norm for v in vec)


def cosine_similarity_vectors(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute bounded cosine similarity for equal-length L2-normalized vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = math.fsum(x * y for x, y in zip(a, b))
    if not math.isfinite(dot):
        return 0.0
    return max(-1.0, min(1.0, dot))


@dataclass(frozen=True, slots=True)
class WindowTurn:
    """One normalized message slot inside the multi-turn associative window."""

    index: int  # 0 = current query, 1..N-1 = earlier turns (no positional decay)
    text: str
    normalized: str
    compact: str
    terms: tuple[str, ...]
    anchor_vector: tuple[float, ...]
    dense_vector: tuple[float, ...] = ()
    is_current: bool = False


@dataclass(frozen=True, slots=True)
class MultiTurnWindowPlan:
    """Prepared multi-turn window ready for candidate expansion & max scoring."""

    turns: tuple[WindowTurn, ...]
    earlier_search_terms: tuple[str, ...]
    all_search_terms: tuple[str, ...]

    @property
    def has_earlier_turns(self) -> bool:
        return any(not turn.is_current for turn in self.turns)

    def as_diagnostics(self) -> dict[str, Any]:
        return {
            "turn_count": len(self.turns),
            "earlier_turn_count": sum(1 for t in self.turns if not t.is_current),
            "earlier_search_terms": list(self.earlier_search_terms[:10]),
            "zero_llm_calls": True,
        }


@dataclass(frozen=True, slots=True)
class MultiTurnAssociation:
    """Position-independent MAX associative hit for a single memory candidate."""

    memory_id: str
    score: float
    best_turn_index: int
    best_turn_preview: str
    entity_hits: tuple[str, ...] = ()
    matched_terms: tuple[str, ...] = ()
    lexical_score: float = 0.0
    anchor_cosine: float = 0.0
    dense_cosine: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 4),
            "best_turn_index": self.best_turn_index,
            "best_turn_preview": self.best_turn_preview,
            "entity_hits": list(self.entity_hits[:6]),
            "matched_terms": list(self.matched_terms[:6]),
            "lexical_score": round(self.lexical_score, 4),
            "anchor_cosine": round(self.anchor_cosine, 4),
            "dense_cosine": round(self.dense_cosine, 4),
        }


def extract_recent_turns_from_context(
    *,
    req_contexts: Sequence[Any] | None = None,
    timeline_rows: Sequence[Mapping[str, Any]] | None = None,
    current_query: str = "",
    max_turns: int = DEFAULT_MULTI_TURN_WINDOW_SIZE,
    clean_history_fn: Callable[[Any], str] | None = None,
    skip_item_fn: Callable[[Any], bool] | None = None,
) -> list[str]:
    """Extract up to ``max_turns`` recent non-empty conversation turns (oldest to newest).

    Returns chronological order ``[t-k, ..., t-2, t-1]`` matching ``build_multi_turn_window``
    so the immediately preceding turn ``t-1`` is always retained at ``turn.index == 1``.
    Pure helper for thin service wiring; never performs DB I/O or LLM calls.
    """
    cap = max(MIN_MULTI_TURN_WINDOW_SIZE, min(MAX_MULTI_TURN_WINDOW_SIZE, int(max_turns or DEFAULT_MULTI_TURN_WINDOW_SIZE)))
    current_compact = _compact_alnum_cjk(clean_turn_text(current_query, max_chars=400))
    collected: list[str] = []
    seen_compact: set[str] = set()
    if current_compact:
        seen_compact.add(current_compact)

    def _try_push(raw_content: Any) -> None:
        if len(collected) >= cap:
            return
        extracted = clean_history_fn(raw_content) if callable(clean_history_fn) else raw_content
        cleaned = clean_turn_text(extracted, max_chars=400)
        if not cleaned:
            return
        comp = _compact_alnum_cjk(cleaned)
        if not comp or comp in seen_compact:
            return
        seen_compact.add(comp)
        collected.append(cleaned)

    if req_contexts:
        for item in reversed(list(req_contexts)[-max(cap * 3, 12) :]):
            if callable(skip_item_fn) and skip_item_fn(item):
                continue
            role = item.get("role") if isinstance(item, Mapping) else getattr(item, "role", "")
            if str(role or "").strip().lower() not in {"user", "assistant"}:
                continue
            content = item.get("content") if isinstance(item, Mapping) else getattr(item, "content", None)
            _try_push(content)
            if len(collected) >= cap:
                break

    if len(collected) < cap and timeline_rows:
        t_rows = [r for r in timeline_rows if isinstance(r, Mapping)]
        # Walk newest-first regardless of whether caller passed ascending or descending rows.
        if len(t_rows) >= 2:
            first_ts = str(t_rows[0].get("occurred_at") or t_rows[0].get("created_at") or "")
            last_ts = str(t_rows[-1].get("occurred_at") or t_rows[-1].get("created_at") or "")
            if first_ts and last_ts and first_ts <= last_ts:
                t_rows = list(reversed(t_rows))
        for row in t_rows:
            ev_type = str(row.get("event_type") or "").strip().lower()
            if ev_type and ev_type not in {"user_message", "bot_response"}:
                continue
            _try_push(row.get("content"))
            if len(collected) >= cap:
                break

    collected.reverse()
    return collected


def build_multi_turn_window(
    query: str,
    recent_turns: Sequence[str] | None,
    *,
    max_turns: int = DEFAULT_MULTI_TURN_WINDOW_SIZE,
    tokenize: Callable[[str], Sequence[str]] | None = None,
    turn_dense_vectors: Mapping[str, Sequence[float]] | None = None,
    anchor_dim: int = DEFAULT_ANCHOR_VECTOR_DIM,
) -> MultiTurnWindowPlan:
    """Build a position-independent multi-turn window from ``query`` + ``recent_turns``.

    Accepts ``recent_turns`` ordered either oldest-to-newest or newest-to-oldest
    (since aggregation is position-independent MAX, relative order inside the
    recent window never suppresses an older turn). Duplicate texts matching
    ``query`` are deduplicated cleanly.
    """
    cap = max(MIN_MULTI_TURN_WINDOW_SIZE, min(MAX_MULTI_TURN_WINDOW_SIZE, int(max_turns or DEFAULT_MULTI_TURN_WINDOW_SIZE)))
    tok_fn = tokenize if callable(tokenize) else default_turn_tokenize
    dense_lookup = turn_dense_vectors or {}

    raw_candidates: list[tuple[str, bool]] = []
    q_clean = clean_turn_text(query, max_chars=400)
    if q_clean:
        raw_candidates.append((q_clean, True))

    earlier_clean: list[str] = []
    for raw in recent_turns or ():
        cleaned = clean_turn_text(raw, max_chars=400)
        if cleaned:
            earlier_clean.append(cleaned)
    # Keep up to ``cap`` most-recent turns if caller passed a longer history.
    if len(earlier_clean) > cap:
        earlier_clean = earlier_clean[-cap:]
    for text in reversed(earlier_clean):
        raw_candidates.append((text, False))

    turns: list[WindowTurn] = []
    seen_compacts: set[str] = set()
    current_term_set: set[str] = set()
    earlier_terms: list[str] = []
    all_terms: list[str] = []
    seen_all_terms: set[str] = set()

    for text, is_current in raw_candidates:
        if len(turns) >= cap:
            break
        norm = text.casefold()
        comp = _compact_alnum_cjk(text)
        if not comp:
            continue
        if comp in seen_compacts:
            continue
        seen_compacts.add(comp)

        merged_tokens: list[str] = []
        seen_tok: set[str] = set()
        for raw_tok in (*tok_fn(text), *default_turn_tokenize(text)):
            tok = clean_text(raw_tok, 64).casefold()
            if len(tok) < 2 or tok in seen_tok or _is_repeated_char_noise(tok):
                continue
            seen_tok.add(tok)
            merged_tokens.append(tok)

        anchor_vec = lightweight_anchor_vector(text, tokens=merged_tokens, dim=anchor_dim)
        raw_dense = dense_lookup.get(text) or dense_lookup.get(norm)
        dense_vec: tuple[float, ...] = ()
        if raw_dense:
            vals = [float(v) for v in raw_dense]
            if all(math.isfinite(v) for v in vals):
                norm_sq = math.fsum(v * v for v in vals)
                if math.isfinite(norm_sq) and norm_sq > 1e-12:
                    inv = 1.0 / math.sqrt(norm_sq)
                    dense_vec = tuple(v * inv for v in vals)

        turn = WindowTurn(
            index=len(turns),
            text=text,
            normalized=norm,
            compact=comp,
            terms=tuple(merged_tokens[:24]),
            anchor_vector=anchor_vec,
            dense_vector=dense_vec,
            is_current=is_current,
        )
        turns.append(turn)

        if is_current:
            current_term_set.update(turn.terms)
        for tok in turn.terms:
            if tok not in seen_all_terms:
                seen_all_terms.add(tok)
                all_terms.append(tok)

    seen_earlier: set[str] = set()
    for turn in turns:
        if turn.is_current:
            continue
        for tok in turn.terms:
            if tok in current_term_set or tok in seen_earlier:
                continue
            seen_earlier.add(tok)
            earlier_terms.append(tok)
            if len(earlier_terms) >= MAX_WINDOW_SEARCH_TERMS:
                break
        if len(earlier_terms) >= MAX_WINDOW_SEARCH_TERMS:
            break

    return MultiTurnWindowPlan(
        turns=tuple(turns),
        earlier_search_terms=tuple(earlier_terms),
        all_search_terms=tuple(all_terms[: MAX_WINDOW_SEARCH_TERMS * 2]),
    )


def extract_window_search_terms(
    plan: MultiTurnWindowPlan,
    *,
    exclude_terms: Iterable[str] = (),
    max_terms: int = MAX_WINDOW_SEARCH_TERMS,
) -> list[str]:
    """Return informative anchor terms from earlier turns for FTS/graph candidate fetch."""
    excluded = {clean_text(t, 80).casefold() for t in (exclude_terms or ()) if clean_text(t, 80)}
    cap = max(0, int(max_terms or 0))
    if cap <= 0:
        return []
    # Prefer longer, more specific multi-character tokens first while preserving diversity.
    ordered = sorted(
        (t for t in plan.earlier_search_terms if t not in excluded),
        key=lambda tok: (-min(len(tok), 8), tok),
    )
    return ordered[:cap]


def score_candidates_across_turns(
    plan: MultiTurnWindowPlan,
    candidates: Sequence[Any],
    *,
    haystack_fn: Callable[[Any], str] | None = None,
    entity_labels: Iterable[str] = (),
    memory_dense_vectors: Mapping[str, Sequence[float]] | None = None,
    min_score: float = MULTI_TURN_ASSOC_THRESHOLD,
    earlier_turns_only: bool = False,
    anchor_dim: int = DEFAULT_ANCHOR_VECTOR_DIM,
) -> dict[str, MultiTurnAssociation]:
    """Score candidate memories with position-independent MAX across all window turns.

    Every turn in ``plan.turns`` is evaluated on equal footing (zero turn-age
    penalty). The final association score for each memory is the strict maximum
    over turns, ensuring an entity or topic raised 3–4 messages earlier wakes
    relevant memories at full strength even when the latest turn is pure noise.
    """
    active_turns = [
        turn
        for turn in plan.turns
        if (not earlier_turns_only or not turn.is_current)
        and (turn.terms or turn.anchor_vector or turn.dense_vector)
    ]
    if not active_turns or not candidates:
        return {}

    # Normalize global graph entity labels (length >= 2)
    global_entities: tuple[str, ...] = tuple(
        dict.fromkeys(
            norm
            for raw in (entity_labels or ())
            if len(norm := clean_text(raw, 80).casefold()) >= 2 and not _is_repeated_char_noise(norm)
        )
    )

    # Precompute candidate haystacks, tags, subject labels, and lightweight vectors once.
    mem_entries: list[tuple[str, str, str, tuple[str, ...], tuple[float, ...]]] = []
    term_df: dict[str, int] = {}
    all_turn_terms: set[str] = set()
    for turn in active_turns:
        all_turn_terms.update(turn.terms)

    for mem in candidates:
        mid = clean_text(getattr(mem, "id", ""), 120)
        if not mid:
            continue
        if callable(haystack_fn):
            raw_hay = haystack_fn(mem)
        else:
            tags_str = " ".join(str(t) for t in (getattr(mem, "tags", None) or ()))
            subj = getattr(mem, "subject", None)
            subj_name = clean_text(getattr(subj, "name", ""), 80) if subj is not None else ""
            raw_hay = f"{clean_text(getattr(mem, 'content', ''), 1600)} {tags_str} {subj_name}".strip()
        hay_norm = clean_text(raw_hay, 2000).casefold()
        hay_compact = _compact_alnum_cjk(hay_norm)
        if not hay_compact:
            continue

        # Collect memory-local entity labels (tags + subject name)
        local_entities: list[str] = []
        for tag in getattr(mem, "tags", None) or ():
            tn = clean_text(tag, 64).casefold()
            if len(tn) >= 2 and not _is_repeated_char_noise(tn):
                local_entities.append(tn)
        subj = getattr(mem, "subject", None)
        if subj is not None:
            sn = clean_text(getattr(subj, "name", ""), 64).casefold()
            if len(sn) >= 2 and not _is_repeated_char_noise(sn):
                local_entities.append(sn)

        for tok in all_turn_terms:
            if tok in hay_norm or tok in hay_compact:
                term_df[tok] = term_df.get(tok, 0) + 1

        mem_vec = lightweight_anchor_vector(hay_norm, dim=anchor_dim)
        mem_entries.append((mid, hay_norm, hay_compact, tuple(dict.fromkeys(local_entities)), mem_vec))

    if not mem_entries:
        return {}

    corpus_n = len(mem_entries)
    term_idf: dict[str, float] = {
        tok: math.log((corpus_n + 1.5) / (df + 0.5)) + 1.0
        for tok, df in term_df.items()
    }
    max_idf = max(term_idf.values(), default=1.0)

    # Pre-match global graph entities per turn so inner loop stays O(1) per entity.
    turn_global_entities: dict[int, tuple[str, ...]] = {}
    for turn in active_turns:
        matched_g = tuple(
            ent
            for ent in global_entities
            if ent in turn.normalized or ent in turn.compact
        )
        turn_global_entities[turn.index] = matched_g

    dense_map = memory_dense_vectors or {}
    threshold = max(0.05, float(min_score))
    results: dict[str, MultiTurnAssociation] = {}

    for mid, hay_norm, hay_compact, local_entities, mem_vec in mem_entries:
        mem_dense = dense_map.get(mid)
        best_assoc: MultiTurnAssociation | None = None

        for turn in active_turns:
            # 1) Entity / tag anchor hits (shared between this turn and this memory)
            ent_hits: list[str] = []
            seen_ent: set[str] = set()
            for ent in turn_global_entities.get(turn.index, ()):
                if ent in hay_norm or ent in hay_compact:
                    if ent not in seen_ent:
                        seen_ent.add(ent)
                        ent_hits.append(ent)
            for ent in local_entities:
                if ent in turn.normalized or ent in turn.compact:
                    if ent not in seen_ent:
                        seen_ent.add(ent)
                        ent_hits.append(ent)

            entity_score = 0.0
            if ent_hits:
                entity_score = min(1.0, 0.62 + 0.14 * (len(ent_hits) - 1))

            # 2) IDF-weighted lexical term overlap for this turn (saturated so a concise
            #    shared topic anchor in a longer conversational sentence still fires cleanly)
            matched_terms: list[tuple[float, str]] = []
            for tok in turn.terms:
                if tok in hay_norm or tok in hay_compact:
                    idf = term_idf.get(tok, 1.0)
                    # Slightly favor longer specific terms over 2-char fragments
                    len_boost = 1.25 if len(tok) >= 3 else 1.0
                    matched_terms.append((idf * len_boost, tok))
            matched_terms.sort(key=lambda item: (-item[0], -len(item[1]), item[1]))
            # Deduplicate overlapping substrings when accumulating top-3 salient hits
            salient_terms: list[str] = []
            salient_idf_sum = 0.0
            for weighted_idf, tok in matched_terms:
                if any(tok in kept for kept in salient_terms):
                    continue
                salient_terms.append(tok)
                salient_idf_sum += weighted_idf
                if len(salient_terms) >= 3:
                    break

            lexical_score = 0.0
            if salient_idf_sum > 0.0:
                norm_idf_sum = salient_idf_sum / max(1.0, max_idf)
                lexical_score = norm_idf_sum / (norm_idf_sum + 0.85)
                # Guard against ubiquitous high-DF filler words when corpus is large
                top_tok = salient_terms[0]
                top_df = term_df.get(top_tok, 0)
                if corpus_n >= 8 and top_df > max(2, int(corpus_n * 0.65)) and len(salient_terms) == 1 and not ent_hits:
                    lexical_score *= 0.30

            # 3) Lightweight local signed-hash vector cosine
            anchor_cos = 0.0
            if turn.anchor_vector and mem_vec:
                raw_cos = cosine_similarity_vectors(turn.anchor_vector, mem_vec)
                if raw_cos > 0.0:
                    anchor_cos = raw_cos

            # 4) Optional pre-cached dense embedding cosine (zero extra API calls)
            dense_cos = 0.0
            if turn.dense_vector and mem_dense:
                raw_dense_cos = cosine_similarity_vectors(turn.dense_vector, mem_dense)
                if raw_dense_cos > 0.0:
                    dense_cos = raw_dense_cos

            # Combine signals for THIS turn (strictly independent of turn.index!)
            has_corroboration = bool(ent_hits or salient_terms or dense_cos >= 0.35 or anchor_cos >= 0.30)
            if not has_corroboration:
                continue

            blended = (
                0.50 * lexical_score
                + 0.32 * max(anchor_cos, dense_cos)
                + 0.18 * entity_score
            )
            turn_score = max(entity_score * 0.90, dense_cos * 0.95, blended)
            turn_score = max(0.0, min(1.0, turn_score))

            if best_assoc is None or turn_score > best_assoc.score:
                best_assoc = MultiTurnAssociation(
                    memory_id=mid,
                    score=round(turn_score, 6),
                    best_turn_index=turn.index,
                    best_turn_preview=clean_text(turn.text, 48),
                    entity_hits=tuple(ent_hits[:6]),
                    matched_terms=tuple(salient_terms[:6]),
                    lexical_score=round(lexical_score, 6),
                    anchor_cosine=round(anchor_cos, 6),
                    dense_cosine=round(dense_cos, 6),
                )

        if best_assoc is not None and best_assoc.score >= threshold:
            results[mid] = best_assoc

    return results


__all__ = [
    "DEFAULT_ANCHOR_VECTOR_DIM",
    "DEFAULT_MULTI_TURN_WINDOW_SIZE",
    "MAX_MULTI_TURN_WINDOW_SIZE",
    "MAX_WINDOW_SEARCH_TERMS",
    "MIN_MULTI_TURN_WINDOW_SIZE",
    "MULTI_TURN_ASSOC_THRESHOLD",
    "MultiTurnAssociation",
    "MultiTurnWindowPlan",
    "WindowTurn",
    "build_multi_turn_window",
    "clean_turn_text",
    "cosine_similarity_vectors",
    "default_turn_tokenize",
    "extract_recent_turns_from_context",
    "extract_window_search_terms",
    "lightweight_anchor_vector",
    "score_candidates_across_turns",
]
