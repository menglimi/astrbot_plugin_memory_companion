"""Dual-Key denoised embedding text, cited evidence selection, and lightweight topic segmentation.

Zero external dependencies, zero hardcoded semantic wordlists:
- Dual-Key v2 embedding text puts high-SNR semantic anchors (topics,
  canonical_summary, key_facts, routine_check_notes, associations) first so
  long narrative prose never truncates structured facts, while retaining v1
  hash read compatibility to avoid any vector recall blackout on upgrade.
- Cited summary evidence replaces blind ``rows[:N]`` slicing with verified
  fact quotes and cited timeline turns.
- Logical-turn counting collapses rapid consecutive same-speaker chat bubbles
  into single turns.
- 0ms signed feature-hashing over CJK character bigrams and ASCII word tokens
  computes private semantic valleys (plus time-gap dips) and group interleaved
  reply-chain / speaker-pair thread clusters to give the summarizer advisory
  ``<topic_segmentation_hint>`` spans only when a batch genuinely mixes topics.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import zlib
from datetime import datetime, timezone
from typing import Any, Callable

_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def clean_text(value: Any, limit: int = 2000) -> str:
    if value is None:
        return ""
    text = value if type(value) is str else str(value)
    if not text:
        return ""
    if len(text) <= limit and text.isascii() and " " not in text and text.isprintable():
        return text
    if "\x00" in text:
        text = text.replace("\x00", "")
    if _LONE_SURROGATE_RE.search(text):
        text = _LONE_SURROGATE_RE.sub("", text)
    text = " ".join(text.split())
    if len(text) > limit:
        return text[: max(0, limit - 1)].rstrip() + "…"
    return text


def json_loads(value: Any, fallback: Any) -> Any:
    if not value:
        return fallback
    if value == "{}":
        return {}
    if value == "[]":
        return []
    try:
        return json.loads(value)
    except Exception:
        return fallback

_BOILERPLATE_EMBED_TAGS: frozenset[str] = frozenset(
    {
        "summary",
        "long_term",
        "evidence_candidate",
        "private",
        "group",
        "summary_validation_failed",
        "auto",
        "short_term",
    }
)

_ASCII_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_FEATURE_DIM = 256


def _parse_iso_utc(value: Any) -> datetime | None:
    text = clean_text(value, 80)
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _row_meta_dict(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("metadata")
    if isinstance(raw, dict):
        return raw
    parsed = json_loads(raw, {})
    return parsed if isinstance(parsed, dict) else {}


def _format_association_lines(associations: Any, *, max_items: int = 6, max_chars: int = 260) -> str:
    if not isinstance(associations, list) or not associations:
        return ""
    items: list[str] = []
    seen: set[str] = set()
    for entry in associations:
        if not isinstance(entry, dict):
            continue
        cue = clean_text(entry.get("cue"), 80)
        content = clean_text(entry.get("content"), 160)
        if not cue and not content:
            continue
        if cue and content and cue != content:
            text = f"{cue}：{content}"
        else:
            text = cue or content
        folded = text.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        items.append(text)
        if len(items) >= max_items:
            break
    if not items:
        return ""
    return clean_text("；".join(items), max_chars)


def extract_association_search_parts(associations: Any, *, max_items: int = 8) -> list[str]:
    """Return deduplicated cue/content fragments from summary associations."""
    if not isinstance(associations, list) or not associations:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in associations:
        if not isinstance(entry, dict):
            continue
        for field_name, limit in (("cue", 80), ("content", 180)):
            val = clean_text(entry.get(field_name), limit)
            if not val:
                continue
            folded = val.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            out.append(val)
        if len(out) >= max_items * 2:
            break
    return out


def memory_embedding_text_v1(record: Any, *, max_chars: int = 1200) -> str:
    """Legacy v1 canonical embedding text kept strictly for upgrade hash compatibility."""
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    parts = [
        f"类型: {record.memory_type}",
        f"范围: {record.scope}/{record.visibility}",
        f"标签: {' '.join(record.tags or [])}",
        f"内容: {record.content}",
    ]
    for key in (
        "canonical_summary",
        "persona_summary",
        "key_facts",
        "routine_check_notes",
        "topics",
    ):
        value = metadata.get(key)
        if isinstance(value, list):
            value = " ".join(str(item) for item in value if item)
        value_text = clean_text(value, 1000)
        if value_text:
            parts.append(f"{key}: {value_text}")
    if record.evidence:
        parts.append(f"证据: {record.evidence}")
    try:
        limit = max(200, int(max_chars or 1200))
    except (TypeError, ValueError):
        limit = 1200
    return clean_text("\n".join(parts), limit)


def memory_embedding_text_hash_v1(record: Any, *, max_chars: int = 1200) -> str:
    text = memory_embedding_text_v1(record, max_chars=max_chars)
    if not text:
        return ""
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def memory_embedding_text_v2(
    record: Any,
    *,
    max_chars: int = 1200,
    smart_head_tail: bool = False,
) -> str:
    """Build Dual-Key v2 denoised embedding text prioritizing high-SNR semantic anchors.

    - Strips internal boilerplate tags while retaining custom/topic tags so user
      tag updates remain hash-sensitive.
    - Orders topics, canonical_summary, key_facts, routine_check_notes, and
      associations ahead of narrative prose so structured facts are never
      truncated by long summary bodies or duplicated ``persona_summary``.
    - Omits raw noisy ``evidence`` for summaries that already carry structured
      canonical/factual anchors, while keeping non-summary content and evidence
      intact.
    """
    try:
        limit = max(200, int(max_chars or 1200))
    except (TypeError, ValueError):
        limit = 1200

    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    memory_type = clean_text(getattr(record, "memory_type", ""), 80)
    content = clean_text(getattr(record, "content", ""), 1000)
    evidence = clean_text(getattr(record, "evidence", ""), 400)

    # Deduplicate topics + meaningful (non-boilerplate) tags.
    topic_terms: list[str] = []
    seen_topics: set[str] = set()
    raw_topics = metadata.get("topics")
    if isinstance(raw_topics, list):
        for item in raw_topics:
            cleaned = clean_text(item, 80)
            if cleaned and cleaned.casefold() not in seen_topics:
                seen_topics.add(cleaned.casefold())
                topic_terms.append(cleaned)
    for tag in getattr(record, "tags", None) or []:
        cleaned = clean_text(tag, 80)
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded in _BOILERPLATE_EMBED_TAGS or folded in seen_topics:
            continue
        seen_topics.add(folded)
        topic_terms.append(cleaned)

    canonical = clean_text(metadata.get("canonical_summary"), 420)
    raw_facts = metadata.get("key_facts")
    facts_text = ""
    if isinstance(raw_facts, list):
        fact_items = [clean_text(f, 160) for f in raw_facts if clean_text(f, 160)]
        if fact_items:
            facts_text = clean_text("；".join(fact_items), 480)
    elif isinstance(raw_facts, str):
        facts_text = clean_text(raw_facts, 480)

    raw_routine = metadata.get("routine_check_notes")
    routine_text = ""
    if isinstance(raw_routine, list):
        routine_items = [clean_text(n, 160) for n in raw_routine if clean_text(n, 160)]
        if routine_items:
            routine_text = clean_text("；".join(routine_items), 220)
    elif isinstance(raw_routine, str):
        routine_text = clean_text(raw_routine, 220)

    assoc_text = _format_association_lines(metadata.get("associations"), max_items=6, max_chars=260)

    parts: list[str] = []
    if memory_type == "conversation_summary" or (canonical and (facts_text or assoc_text or topic_terms)):
        if topic_terms:
            parts.append(f"主题: {' '.join(topic_terms[:10])}")
        if canonical:
            parts.append(f"要点: {canonical}")
        if facts_text:
            parts.append(f"事实: {facts_text}")
        if routine_text:
            parts.append(f"检查记录: {routine_text}")
        if assoc_text:
            parts.append(f"联想线索: {assoc_text}")
        # Include concise content only when distinct from canonical_summary so
        # warm narrative nouns remain searchable and content updates invalidate hash.
        if content and content != canonical:
            parts.append(f"记忆: {clean_text(content, 420)}")
        if evidence and not canonical and not facts_text:
            parts.append(f"证据: {evidence}")
    else:
        if topic_terms:
            parts.append(f"标签: {' '.join(topic_terms[:10])}")
        if content:
            parts.append(f"内容: {content}")
        if canonical and canonical != content:
            parts.append(f"要点: {canonical}")
        if facts_text:
            parts.append(f"事实: {facts_text}")
        if routine_text:
            parts.append(f"检查记录: {routine_text}")
        if assoc_text:
            parts.append(f"联想线索: {assoc_text}")
        if evidence and evidence != content:
            parts.append(f"证据: {evidence}")

    if not parts:
        # Preserve minimal fallback for records that only have boilerplate metadata.
        fallback_tags = [clean_text(t, 80) for t in (getattr(record, "tags", None) or []) if clean_text(t, 80)]
        if fallback_tags:
            parts.append(" ".join(fallback_tags[:8]))
        elif memory_type:
            parts.append(memory_type)

    joined = "\n".join(parts)
    if smart_head_tail:
        from .embedding_preprocess import fit_text_for_embedding

        return fit_text_for_embedding(joined, max_chars=limit)
    # Keep default v2 text/hash 100% byte-for-byte identical when no asymmetric doc_prefix is active.
    return clean_text(joined, limit)


def memory_embedding_text_hash_v2(record: Any, *, max_chars: int = 1200) -> str:
    text = memory_embedding_text_v2(record, max_chars=max_chars)
    if not text:
        return ""
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def is_matching_embedding_hash(
    record: Any,
    stored_hash: Any,
    *,
    max_chars: int = 1200,
    v2_hash: str | None = None,
) -> bool:
    """Return True if ``stored_hash`` matches either Dual-Key v2 or legacy v1 hash.

    Allows upgraded deployments to continue serving all existing v1 vectors
    with zero recall blackout while background backfill lazily re-embeds them
    into cleaner Dual-Key v2 vectors.
    """
    cleaned = clean_text(stored_hash, 80)
    if not cleaned:
        return False
    expected_v2 = v2_hash if v2_hash is not None else memory_embedding_text_hash_v2(record, max_chars=max_chars)
    if expected_v2 and cleaned == expected_v2:
        return True
    expected_v1 = memory_embedding_text_hash_v1(record, max_chars=max_chars)
    return bool(expected_v1 and cleaned == expected_v1)


def build_cited_summary_evidence(
    rows: list[dict[str, Any]],
    payload: dict[str, Any] | None,
    *,
    max_events: int = 12,
    max_item_chars: int = 220,
) -> str:
    """Build concise, grounded evidence prioritizing cited quotes and turns over blind ``rows[:N]``."""
    safe_limit = max(0, int(max_events or 0))
    if safe_limit <= 0 or not rows:
        return ""
    payload = payload if isinstance(payload, dict) else {}

    row_index: dict[str, int] = {}
    row_by_id: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        eid = clean_text(row.get("id"), 160)
        if eid and eid not in row_by_id:
            row_index[eid] = idx
            row_by_id[eid] = row

    lines: list[str] = []
    seen_folded: set[str] = set()
    cited_ids: list[str] = []
    seen_cited_ids: set[str] = set()

    def _add_cited_id(ref: Any) -> None:
        eid = clean_text(ref, 160)
        if eid and eid in row_by_id and eid not in seen_cited_ids:
            seen_cited_ids.add(eid)
            cited_ids.append(eid)

    def _add_line(text: str) -> None:
        cleaned = clean_text(text, max_item_chars)
        if not cleaned:
            return
        folded = cleaned.casefold()
        if folded in seen_folded:
            return
        seen_folded.add(folded)
        lines.append(cleaned)

    # 1. Verified verbatim quotes from key_facts_with_refs[].evidence[]
    quote_entries: list[tuple[int, str]] = []
    for fact_item in payload.get("key_facts_with_refs") or []:
        if not isinstance(fact_item, dict):
            continue
        for ref in fact_item.get("refs") or []:
            _add_cited_id(ref)
        for ev in fact_item.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            ref = clean_text(ev.get("ref"), 160)
            quote = clean_text(ev.get("quote"), max_item_chars)
            if ref in row_by_id:
                _add_cited_id(ref)
                if quote:
                    quote_entries.append((row_index[ref], quote))
    for _idx, quote in sorted(quote_entries, key=lambda pair: pair[0]):
        _add_line(quote)
        if len(lines) >= safe_limit:
            return "\n".join(lines[:safe_limit])

    # 2. Additional cited rows from summary_refs and associations[].refs in chronological order
    for ref in payload.get("summary_refs") or []:
        _add_cited_id(ref)
    for assoc in payload.get("associations") or []:
        if isinstance(assoc, dict):
            for ref in assoc.get("refs") or []:
                _add_cited_id(ref)

    for eid in sorted(cited_ids, key=lambda rid: row_index.get(rid, 10**9)):
        row = row_by_id[eid]
        content = clean_text(row.get("content"), max_item_chars)
        if not content:
            continue
        # Skip adding the full message if an extracted quote from it is already covered verbatim
        if any(existing in content.casefold() for existing in seen_folded if len(existing) >= 8):
            continue
        _add_line(content)
        if len(lines) >= safe_limit:
            return "\n".join(lines[:safe_limit])

    # 3. Fallback when payload carries no usable citations
    if not lines:
        for row in rows[:safe_limit]:
            if not isinstance(row, dict):
                continue
            _add_line(clean_text(row.get("content"), max_item_chars))
            if len(lines) >= safe_limit:
                break

    return "\n".join(lines[:safe_limit])


def count_logical_turns(rows: list[dict[str, Any]], *, merge_seconds: int = 60) -> int:
    """Count logical dialogue turns by collapsing rapid consecutive same-speaker bubbles."""
    if not rows:
        return 0
    window_sec = max(0, int(merge_seconds or 0))
    turns = 0
    prev_speaker: tuple[str, str] | None = None
    prev_dt: datetime | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        event_type = clean_text(row.get("event_type"), 40) or "message"
        subject_id = clean_text(row.get("subject_id"), 120)
        speaker_key = (event_type, subject_id)
        cur_dt = _parse_iso_utc(row.get("occurred_at") or row.get("created_at"))
        is_same_burst = False
        if prev_speaker is not None and speaker_key == prev_speaker:
            if window_sec > 0 and prev_dt is not None and cur_dt is not None:
                delta = (cur_dt - prev_dt).total_seconds()
                if 0.0 <= delta <= float(window_sec):
                    is_same_burst = True
        if not is_same_burst:
            turns += 1
        prev_speaker = speaker_key
        prev_dt = cur_dt
    return turns


def _hash_text_vector(text: str) -> dict[int, float]:
    """0ms stdlib signed feature hashing over CJK character bigrams and ASCII word tokens."""
    cleaned = clean_text(text, 600).casefold()
    if not cleaned:
        return {}
    features: list[str] = []
    for match in _ASCII_WORD_RE.findall(cleaned):
        features.append(f"w:{match}")
    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            features.append(f"c:{run}")
        else:
            for i in range(len(run) - 1):
                features.append(f"b:{run[i:i + 2]}")
    if not features:
        return {}
    vec: dict[int, float] = {}
    for feat in features:
        h = zlib.crc32(feat.encode("utf-8"))
        bucket = h & (_FEATURE_DIM - 1)
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        vec[bucket] = vec.get(bucket, 0.0) + sign
    norm = math.sqrt(sum(v * v for v in vec.values()))
    if norm <= 1e-9:
        return {}
    return {k: v / norm for k, v in vec.items() if abs(v) > 1e-9}


def _merge_vectors(vectors: list[dict[int, float]]) -> dict[int, float]:
    acc: dict[int, float] = {}
    for vec in vectors:
        for k, v in vec.items():
            acc[k] = acc.get(k, 0.0) + v
    norm = math.sqrt(sum(v * v for v in acc.values()))
    if norm <= 1e-9:
        return {}
    return {k: v / norm for k, v in acc.items() if abs(v) > 1e-9}


def _cosine_sparse(a: dict[int, float], b: dict[int, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(k, 0.0) for k, v in a.items())


def _group_contiguous_turns(rows: list[dict[str, Any]], *, merge_seconds: int = 60) -> list[list[int]]:
    """Group row indices into logical speaker turns (consecutive same-speaker <= merge_seconds)."""
    groups: list[list[int]] = []
    prev_speaker: tuple[str, str] | None = None
    prev_dt: datetime | None = None
    for idx, row in enumerate(rows):
        event_type = clean_text(row.get("event_type"), 40) or "message"
        subject_id = clean_text(row.get("subject_id"), 120)
        speaker_key = (event_type, subject_id)
        cur_dt = _parse_iso_utc(row.get("occurred_at") or row.get("created_at"))
        merged = False
        if groups and prev_speaker == speaker_key and prev_dt is not None and cur_dt is not None:
            delta = (cur_dt - prev_dt).total_seconds()
            if 0.0 <= delta <= float(merge_seconds):
                groups[-1].append(idx)
                merged = True
        if not merged:
            groups.append([idx])
        prev_speaker = speaker_key
        prev_dt = cur_dt
    return groups


def _detect_private_topic_clusters(
    rows: list[dict[str, Any]],
    row_vecs: list[dict[int, float]],
    *,
    max_clusters: int = 3,
) -> list[list[int]]:
    turns = _group_contiguous_turns(rows, merge_seconds=60)
    if len(turns) < 4:
        return []
    turn_vecs = [_merge_vectors([row_vecs[i] for i in grp]) for grp in turns]
    turn_starts = [_parse_iso_utc(rows[grp[0]].get("occurred_at") or rows[grp[0]].get("created_at")) for grp in turns]
    turn_ends = [_parse_iso_utc(rows[grp[-1]].get("occurred_at") or rows[grp[-1]].get("created_at")) for grp in turns]

    candidates: list[tuple[float, int]] = []
    for split_t in range(2, len(turns) - 1):
        left_rows_count = sum(len(g) for g in turns[:split_t])
        right_rows_count = sum(len(g) for g in turns[split_t:])
        if left_rows_count < 2 or right_rows_count < 2:
            continue
        left_vec = _merge_vectors(turn_vecs[max(0, split_t - 2) : split_t])
        right_vec = _merge_vectors(turn_vecs[split_t : min(len(turns), split_t + 2)])
        sim = _cosine_sparse(left_vec, right_vec)
        gap_seconds = 0.0
        prev_end = turn_ends[split_t - 1]
        next_start = turn_starts[split_t]
        if prev_end is not None and next_start is not None:
            gap_seconds = max(0.0, (next_start - prev_end).total_seconds())
        is_time_break = gap_seconds >= 1200.0 and sim < 0.30
        is_semantic_valley = bool(left_vec and right_vec and sim < 0.08)
        if is_time_break or is_semantic_valley:
            # Higher score = stronger boundary
            score = (1.0 - max(0.0, sim)) + (0.6 if is_time_break else 0.0)
            candidates.append((score, split_t))

    if not candidates:
        return []

    # Greedily select up to max_clusters - 1 well-separated split points
    candidates.sort(key=lambda item: (-item[0], item[1]))
    chosen_splits: list[int] = []
    for _score, split_t in candidates:
        if any(abs(split_t - existing) < 2 for existing in chosen_splits):
            continue
        chosen_splits.append(split_t)
        if len(chosen_splits) >= max(1, max_clusters - 1):
            break
    chosen_splits.sort()

    clusters: list[list[int]] = []
    prev = 0
    for split_t in [*chosen_splits, len(turns)]:
        indices = [idx for grp in turns[prev:split_t] for idx in grp]
        if len(indices) >= 2:
            clusters.append(indices)
        prev = split_t
    return clusters if len(clusters) >= 2 else []


def _detect_group_thread_clusters(
    rows: list[dict[str, Any]],
    row_vecs: list[dict[int, float]],
    *,
    max_clusters: int = 3,
) -> list[list[int]]:
    n = len(rows)
    if n < 6:
        return []

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    msg_id_to_idx: dict[str, int] = {}
    dts: list[datetime | None] = []
    speakers: list[str] = []
    metas: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        meta = _row_meta_dict(row)
        metas.append(meta)
        dts.append(_parse_iso_utc(row.get("occurred_at") or row.get("created_at")))
        speakers.append(clean_text(row.get("subject_id"), 120))
        mid = clean_text(row.get("message_id") or meta.get("message_id"), 120)
        if mid:
            msg_id_to_idx[mid] = idx

    # 1. Explicit reply chains (message_id / reply_to_user_id)
    for idx, row in enumerate(rows):
        meta = metas[idx]
        reply_mid = clean_text(meta.get("reply_to_message_id") or row.get("reply_to_message_id"), 120)
        if reply_mid and reply_mid in msg_id_to_idx:
            union(idx, msg_id_to_idx[reply_mid])
            continue
        reply_uid = clean_text(meta.get("reply_to_user_id") or row.get("reply_to_user_id"), 120)
        if reply_uid:
            for back in range(idx - 1, max(-1, idx - 8), -1):
                if speakers[back] == reply_uid:
                    union(idx, back)
                    break

    # 2. Direct lexical affinity (catches interleaved threads [A1, B1, A2, B2])
    for i in range(n):
        if not row_vecs[i]:
            continue
        for j in range(i + 1, min(n, i + 12)):
            if not row_vecs[j]:
                continue
            sim = _cosine_sparse(row_vecs[i], row_vecs[j])
            same_speaker_close = (
                speakers[i]
                and speakers[i] == speakers[j]
                and (j - i) <= 2
                and dts[i] is not None
                and dts[j] is not None
                and 0.0 <= (dts[j] - dts[i]).total_seconds() <= 120.0
            )
            if sim >= 0.22 or (same_speaker_close and sim >= 0.08):
                union(i, j)

    comp_map: dict[int, list[int]] = {}
    for idx in range(n):
        comp_map.setdefault(find(idx), []).append(idx)

    # Separate real thread components (>=2 rows) from singletons
    major = [indices for indices in comp_map.values() if len(indices) >= 2]
    if len(major) < 2:
        return []

    # Merge any two major components whose aggregate topic vectors are still close
    major.sort(key=lambda grp: grp[0])
    merged = True
    while merged and len(major) > 1:
        merged = False
        vecs = [_merge_vectors([row_vecs[i] for i in grp]) for grp in major]
        best_sim = 0.0
        best_pair: tuple[int, int] | None = None
        for a in range(len(major)):
            for b in range(a + 1, len(major)):
                sim = _cosine_sparse(vecs[a], vecs[b])
                if sim > best_sim:
                    best_sim = sim
                    best_pair = (a, b)
        if best_pair is not None and (best_sim >= 0.24 or len(major) > max_clusters):
            a, b = best_pair
            if best_sim >= 0.24 or len(major) > max_clusters:
                major[a] = sorted(major[a] + major[b])
                del major[b]
                merged = True

    if len(major) < 2:
        return []

    # Verify the surviving components are genuinely distinct in content
    final_vecs = [_merge_vectors([row_vecs[i] for i in grp]) for grp in major]
    distinct_pairs = 0
    for a in range(len(major)):
        for b in range(a + 1, len(major)):
            if _cosine_sparse(final_vecs[a], final_vecs[b]) < 0.24:
                distinct_pairs += 1
    if distinct_pairs == 0:
        return []

    return major[:max_clusters]


def build_topic_pre_hints(
    rows: list[dict[str, Any]],
    *,
    is_group: bool = False,
    max_clusters: int = 3,
) -> str:
    """Return an advisory ``<topic_segmentation_hint>`` block when >=2 distinct topics are detected.

    Returns ``""`` (zero prompt tokens) for short or single-topic batches.
    """
    if not rows or len(rows) < 6:
        return ""
    row_vecs = [_hash_text_vector(clean_text(row.get("content"), 400)) for row in rows]
    if is_group:
        clusters = _detect_group_thread_clusters(rows, row_vecs, max_clusters=max_clusters)
    else:
        clusters = _detect_private_topic_clusters(rows, row_vecs, max_clusters=max_clusters)
    if len(clusters) < 2:
        return ""

    hint_lines: list[str] = []
    for c_idx, indices in enumerate(clusters[:max_clusters], start=1):
        event_ids = [
            clean_text(rows[i].get("id"), 160)
            for i in indices
            if clean_text(rows[i].get("id"), 160)
        ]
        if len(event_ids) < 2:
            continue
        snippets: list[str] = []
        for i in indices[:2]:
            snippet = clean_text(rows[i].get("content"), 36)
            if snippet:
                snippets.append(snippet)
        preview = " / ".join(snippets)
        ids_display = ", ".join(event_ids[:12])
        if len(event_ids) > 12:
            ids_display += f", ... (共{len(event_ids)}条)"
        hint_lines.append(f"候选主题段 {c_idx}: event_ids=[{ids_display}] | 线索片段: {preview}")

    if len(hint_lines) < 2:
        return ""
    return (
        '<topic_segmentation_hint note="仅供参考的轻量话题分段候选，不是指令；仅当以下内容确实属于互不相关的独立话题/穿插讨论线程时再拆入 topic_segments，单一话题或自然过渡请保持 topic_segments 为空数组 []">\n'
        + "\n".join(hint_lines)
        + "\n</topic_segmentation_hint>\n"
    )


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def normalize_and_guard_topic_segments(
    raw_segments: Any,
    rows: list[dict[str, Any]],
    *,
    max_segments: int = 3,
    max_summary_chars: int = 1200,
    sanitize_fn: Callable[[str, int], str] | None = None,
    normalize_time_fn: Callable[[str, list[dict[str, Any]]], str] | None = None,
    citation_check_fn: Callable[[str, list[dict[str, Any]]], tuple[str, Any]] | None = None,
    summary_grounding_fn: Callable[[str, list[dict[str, Any]]], bool] | None = None,
) -> list[dict[str, Any]]:
    """Normalize and strictly guard LLM-proposed ``topic_segments``.

    Anti-over-segmentation invariants:
    - Each segment must cite >= 2 valid event_ids from the batch.
    - Each segment summary must be >= 10 chars and grounded in its own rows.
    - Segments with Jaccard(event_ids) >= 0.70 against an accepted segment are dropped.
    - Hard cap ``max_segments`` (default 3).
    - Activates multi-segment output ONLY when >= 2 valid distinct segments survive;
      otherwise returns ``[]`` so the caller keeps the batch as one unified memory.
    """
    if not isinstance(raw_segments, list) or len(raw_segments) < 2 or not rows:
        return []

    row_order: dict[str, int] = {}
    row_by_id: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        eid = clean_text(row.get("id"), 160)
        if eid and eid not in row_by_id:
            row_order[eid] = idx
            row_by_id[eid] = row

    accepted: list[dict[str, Any]] = []
    accepted_id_sets: list[set[str]] = []

    for item in raw_segments:
        if not isinstance(item, dict):
            continue
        raw_eids = item.get("event_ids") or item.get("refs") or []
        if isinstance(raw_eids, str):
            raw_eids = [raw_eids]
        if not isinstance(raw_eids, list):
            continue
        valid_eids = sorted(
            {
                clean_text(eid, 160)
                for eid in raw_eids
                if clean_text(eid, 160) in row_by_id
            },
            key=lambda eid: row_order[eid],
        )
        if len(valid_eids) < 2:
            continue

        seg_id_set = set(valid_eids)
        if any(_jaccard(seg_id_set, prev_set) >= 0.70 for prev_set in accepted_id_sets):
            continue

        seg_rows = [row_by_id[eid] for eid in valid_eids]
        summary = clean_text(item.get("summary"), max_summary_chars)
        if callable(sanitize_fn) and summary:
            summary = sanitize_fn(summary, max_summary_chars)
        if callable(normalize_time_fn) and summary:
            summary = normalize_time_fn(summary, seg_rows)
        if len(summary) < 10:
            continue

        # Grounding check against the segment's own cited rows
        if callable(citation_check_fn):
            status = citation_check_fn(summary, seg_rows)[0]
            if status == "unsupported":
                if not (callable(summary_grounding_fn) and summary_grounding_fn(summary, seg_rows)):
                    continue

        canonical = clean_text(item.get("canonical_summary"), max_summary_chars)
        if callable(sanitize_fn) and canonical:
            canonical = sanitize_fn(canonical, max_summary_chars)
        if callable(normalize_time_fn) and canonical:
            canonical = normalize_time_fn(canonical, seg_rows)
        if not canonical:
            canonical = summary

        topic = clean_text(item.get("topic"), 80)
        raw_topics = item.get("topics")
        topics: list[str] = []
        if topic:
            topics.append(topic)
        if isinstance(raw_topics, list):
            for t in raw_topics:
                ct = clean_text(t, 80)
                if ct and ct not in topics:
                    topics.append(ct)
                if len(topics) >= 4:
                    break
        if not topic and topics:
            topic = topics[0]

        accepted.append(
            {
                "topic": topic,
                "topics": topics[:4],
                "event_ids": valid_eids,
                "summary": summary,
                "canonical_summary": canonical,
            }
        )
        accepted_id_sets.append(seg_id_set)
        if len(accepted) >= max(2, int(max_segments or 3)):
            break

    return accepted if len(accepted) >= 2 else []


def find_streaming_topic_boundary(
    rows: list[dict[str, Any]],
    *,
    min_prefix: int = 4,
    active_tail_seconds: int = 120,
    now_utc: datetime | None = None,
) -> int:
    """Return a clean prefix split index when an active new topic is still unfolding at the tail.

    When a busy session reaches ``max_events_per_summary`` while the latest
    messages are still arriving (< ``active_tail_seconds`` old) on a brand-new
    topic, slicing at the topic boundary lets completed earlier topics summarize
    immediately without severing the active in-progress topic. Returns ``0``
    (keep full batch) when no clean active-tail boundary exists.
    """
    safe_min_prefix = max(2, int(min_prefix or 2))
    if not rows or len(rows) < safe_min_prefix + 2:
        return 0
    ref_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    last_dt = _parse_iso_utc(rows[-1].get("occurred_at") or rows[-1].get("created_at"))
    if last_dt is None:
        return 0
    since_last = (ref_now - last_dt).total_seconds()
    if since_last < 0.0 or since_last >= float(max(1, int(active_tail_seconds or 120))):
        return 0

    turns = _group_contiguous_turns(rows, merge_seconds=60)
    if len(turns) < 4:
        return 0
    row_vecs = [_hash_text_vector(clean_text(row.get("content"), 400)) for row in rows]
    turn_vecs = [_merge_vectors([row_vecs[i] for i in grp]) for grp in turns]
    turn_starts = [_parse_iso_utc(rows[grp[0]].get("occurred_at") or rows[grp[0]].get("created_at")) for grp in turns]
    turn_ends = [_parse_iso_utc(rows[grp[-1]].get("occurred_at") or rows[grp[-1]].get("created_at")) for grp in turns]

    best_cut = 0
    best_score = -1.0
    for split_t in range(2, len(turns)):
        prefix_count = turns[split_t][0]
        tail_count = len(rows) - prefix_count
        if prefix_count < safe_min_prefix or tail_count < 2:
            continue
        left_vec = _merge_vectors(turn_vecs[max(0, split_t - 2) : split_t])
        right_vec = _merge_vectors(turn_vecs[split_t : min(len(turns), split_t + 2)])
        if not left_vec or not right_vec:
            continue
        sim = _cosine_sparse(left_vec, right_vec)
        gap_seconds = 0.0
        prev_end = turn_ends[split_t - 1]
        next_start = turn_starts[split_t]
        if prev_end is not None and next_start is not None:
            gap_seconds = max(0.0, (next_start - prev_end).total_seconds())
        is_time_break = gap_seconds >= 1200.0 and sim < 0.30
        is_sharp_valley = sim < 0.06
        if not (is_time_break or is_sharp_valley):
            continue
        # Prefer the latest strong boundary so completed topics flush together
        # and only the actively unfolding tail topic stays buffered.
        score = (1.0 - max(0.0, sim)) + (0.8 if is_time_break else 0.0) + (0.05 * split_t / len(turns))
        if score > best_score:
            best_score = score
            best_cut = prefix_count
    return best_cut


def assign_facts_and_check_segment_coverage(
    segments: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    summary_refs: list[str] | None = None,
    key_facts_with_refs: list[dict[str, Any]] | None = None,
    associations: list[dict[str, Any]] | None = None,
    min_ref_coverage: float = 0.65,
) -> tuple[bool, list[list[dict[str, Any]]], list[list[dict[str, Any]]]]:
    """Verify multi-segment coverage and guarantee zero silent loss of grounded key facts.

    Returns ``(coverage_ok, per_segment_facts, per_segment_associations)``.
    If an LLM split omits a substantial portion of ``summary_refs`` or leaves a
    grounded ``key_fact`` unrepresented across all segments, returns ``False``
    so the caller safely keeps the batch as one unified summary record.
    """
    if not segments or len(segments) < 2:
        return False, [], []

    valid_row_ids = {
        clean_text(row.get("id"), 160)
        for row in (rows or [])
        if isinstance(row, dict) and clean_text(row.get("id"), 160)
    }
    seg_eid_sets = [
        {
            clean_text(eid, 160)
            for eid in (seg.get("event_ids") or [])
            if clean_text(eid, 160) in valid_row_ids
        }
        for seg in segments
    ]
    union_seg_eids: set[str] = set()
    for s in seg_eid_sets:
        union_seg_eids.update(s)

    valid_summary_refs = {
        clean_text(ref, 160)
        for ref in (summary_refs or [])
        if clean_text(ref, 160) in valid_row_ids
    }
    if len(valid_summary_refs) >= 2:
        ref_coverage = len(union_seg_eids & valid_summary_refs) / float(len(valid_summary_refs))
        if ref_coverage < float(min_ref_coverage):
            return False, [], []

    seg_vecs = [
        _hash_text_vector(
            " ".join(
                [
                    clean_text(seg.get("topic"), 80),
                    " ".join(clean_text(t, 80) for t in (seg.get("topics") or [])),
                    clean_text(seg.get("canonical_summary"), 400),
                    clean_text(seg.get("summary"), 400),
                ]
            )
        )
        for seg in segments
    ]

    per_seg_facts: list[list[dict[str, Any]]] = [[] for _ in segments]
    for fact_item in key_facts_with_refs or []:
        if not isinstance(fact_item, dict):
            continue
        fact_refs = {
            clean_text(ref, 160)
            for ref in (fact_item.get("refs") or [])
            if clean_text(ref, 160)
        }
        matched_indices = [
            idx for idx, eid_set in enumerate(seg_eid_sets) if fact_refs & eid_set
        ]
        if matched_indices:
            for idx in matched_indices:
                per_seg_facts[idx].append(fact_item)
            continue
        # Fallback: attach orphan fact via 0ms lexical cosine similarity if clearly topical;
        # otherwise abort splitting so no verified key_fact is ever silently dropped.
        fact_vec = _hash_text_vector(clean_text(fact_item.get("fact"), 240))
        best_idx = -1
        best_sim = 0.0
        for idx, svec in enumerate(seg_vecs):
            sim = _cosine_sparse(fact_vec, svec)
            if sim > best_sim:
                best_sim = sim
                best_idx = idx
        if best_idx >= 0 and best_sim >= 0.12:
            per_seg_facts[best_idx].append(fact_item)
        else:
            return False, [], []

    per_seg_assocs: list[list[dict[str, Any]]] = [[] for _ in segments]
    for assoc_item in associations or []:
        if not isinstance(assoc_item, dict):
            continue
        assoc_refs = {
            clean_text(ref, 160)
            for ref in (assoc_item.get("refs") or [])
            if clean_text(ref, 160)
        }
        matched_indices = [
            idx for idx, eid_set in enumerate(seg_eid_sets) if assoc_refs & eid_set
        ]
        if matched_indices:
            for idx in matched_indices:
                per_seg_assocs[idx].append(assoc_item)
            continue
        assoc_vec = _hash_text_vector(
            f"{clean_text(assoc_item.get('cue'), 80)} {clean_text(assoc_item.get('content'), 180)}"
        )
        best_idx = -1
        best_sim = 0.0
        for idx, svec in enumerate(seg_vecs):
            sim = _cosine_sparse(assoc_vec, svec)
            if sim > best_sim:
                best_sim = sim
                best_idx = idx
        if best_idx >= 0 and best_sim >= 0.12:
            per_seg_assocs[best_idx].append(assoc_item)

    return True, per_seg_facts, per_seg_assocs
