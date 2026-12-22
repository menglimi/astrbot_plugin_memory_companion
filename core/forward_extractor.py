"""Bounded extraction and shared-cache reuse for QQ/OneBot merged forward messages.

This module has zero cross-plugin imports:
- First reuses the cross-layer ``_astrbot_parsed_forwards`` payload on ``event``
  when AstrBot Core or another plugin has already resolved the forward cards
  (zero duplicate ``get_forward_msg`` RPCs).
- Falls back to bounded standalone extraction (inline ``Node``/``Nodes`` or
  OneBot ``get_forward_msg`` with strict wall-clock, card, node, and depth caps)
  and caches the normalized result back onto ``event`` for downstream hooks.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import html
import json
import math
import re
import time
from typing import Any
import xml.etree.ElementTree as ET

from .identity import maybe_await
from .latency import await_with_timeout, exclude_model_call_wait
from .models import clean_text

SHARED_EXTRA_KEY = "_astrbot_parsed_forwards"
FORWARD_PROTOCOL_VERSION = 1
EXTRACTOR_CAPABILITIES = "nested_xml_json_v2"
FORWARD_FALLBACK_PLACEHOLDER = "[合并转发聊天记录]"
FORWARD_HEADER_PREFIX = "[合并转发聊天记录"

DEFAULT_TIMEOUT_SECONDS = 2.0
DEFAULT_MAX_FORWARDS = 12
DEFAULT_MAX_NODES = 120
DEFAULT_MAX_DEPTH = 4
DEFAULT_MAX_FETCHES = 16
DEFAULT_CARD_MAX_CHARS = 4000
DEFAULT_COMBINED_MAX_CHARS = 16000
DEFAULT_MAX_IMAGE_URLS = 16
TIMELINE_FORWARD_MAX_CHARS = 1000
CAPTURE_FORWARD_MAX_BYTES = 240 * 1024
_MAX_CARD_PAYLOAD_CHARS = 256 * 1024

_CQ_CODE_RE = re.compile(r"\[CQ:([a-zA-Z0-9_]+)(?:,([^\]]*))?\]")
_CQ_PARAM_SPLIT_RE = re.compile(r",(?=[a-zA-Z0-9_]+=)")
_XML_DOCTYPE_RE = re.compile(r"<!DOCTYPE\b[^[>]*(?:\[[^\]]*\])?\s*>|<!ENTITY\b[^>]*>", re.IGNORECASE | re.DOTALL)
_XML_MSG_TAG_RE = re.compile(r"<msg\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_XML_SOURCE_TAG_RE = re.compile(r"<source\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_XML_ATTR_RE = re.compile(r"""([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_XML_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_XML_SUMMARY_TAG_RE = re.compile(r"<summary\b[^>]*>(.*?)</summary>", re.IGNORECASE | re.DOTALL)
_XML_STRIP_TAGS_RE = re.compile(r"<[^>]+>")
_FORWARD_DIGEST_RE = re.compile(r"(?:\[转发#\d+\]\s*)?\[合并转发聊天记录[^\]]*\].*", re.DOTALL)
_FORWARD_CONTENT_HEAD_RE = re.compile(r"^(?:\[转发#\d+\]\s*)?\[合并转发聊天记录")


@dataclass(frozen=True, slots=True)
class ForwardCard:
    forward_id: str = ""
    message_id: str = ""
    node_count: int = 0
    truncated: bool = False
    summary_text: str = ""
    title: str = ""
    timestamp: str = ""
    image_urls: tuple[str, ...] = ()
    fallback: bool = False

    def to_extra_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "forward_id": self.forward_id,
            "node_count": self.node_count,
            "truncated": self.truncated,
            "summary_text": self.summary_text,
        }
        if self.message_id:
            data["message_id"] = self.message_id
        if self.title:
            data["title"] = self.title
        if self.timestamp:
            data["timestamp"] = self.timestamp
        if self.image_urls:
            data["image_urls"] = list(self.image_urls)
        if self.fallback:
            data["fallback"] = True
        return data


@dataclass(frozen=True, slots=True)
class ParsedForwards:
    version: int = FORWARD_PROTOCOL_VERSION
    source: str = "memory_companion"
    cards: tuple[ForwardCard, ...] = ()
    combined_text: str = ""
    total_nodes: int = 0
    image_urls: tuple[str, ...] = ()
    truncated: bool = False
    extractor_capabilities: str = EXTRACTOR_CAPABILITIES

    def to_extra_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "source": self.source,
            "cards": [card.to_extra_dict() for card in self.cards],
            "combined_text": self.combined_text,
            "total_nodes": self.total_nodes,
            "image_urls": list(self.image_urls),
            "truncated": self.truncated,
        }
        if self.extractor_capabilities:
            payload["extractor_capabilities"] = self.extractor_capabilities
        return payload


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_forward_timestamp(value: Any) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value) and value > 0:
            try:
                return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                return ""
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if text.isdigit():
        return normalize_forward_timestamp(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.utcoffset() is None:
            return ""
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return ""


def _clip_multiline(value: Any, limit: int) -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [" ".join(line.split()) for line in raw.split("\n")]
    compact = "\n".join(line for line in lines if line).strip()
    if limit <= 0 or len(compact) <= limit:
        return compact
    if limit <= 1:
        return compact[:limit]
    return compact[: limit - 1].rstrip() + "…"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 4:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    suffix = "…"
    budget = max_bytes - len(suffix.encode("utf-8"))
    return encoded[:budget].decode("utf-8", errors="ignore").rstrip() + suffix


def _component_type_name(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("type") or "").strip().lower()
    raw_type = getattr(item, "type", None)
    if raw_type is not None:
        val = getattr(raw_type, "value", raw_type)
        name = str(val or "").strip().lower()
        if "." in name:
            name = name.rsplit(".", 1)[-1]
        if name:
            return name
    return item.__class__.__name__.strip().lower()


def _component_data(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        data = item.get("data")
        return data if isinstance(data, dict) else item
    data = getattr(item, "data", None)
    return data if isinstance(data, dict) else {}


def _card_body_key(card: ForwardCard) -> str:
    return clean_text(card.summary_text, 4000)


def _dedupe_cards(cards: list[ForwardCard]) -> tuple[ForwardCard, ...]:
    """Deduplicate identical or fallback cards while preserving distinct-content multi-cards.

    Some OneBot implementations (e.g. NapCat) emit multiple distinct forward cards
    inside a single message sharing the same ``(message_id, forward_id)`` pair.
    Only merge cards with the same ``(msg_id, fwd_id)`` when their normalized body
    is identical or when one side is a ``fallback`` placeholder.
    """
    deduped: list[ForwardCard] = []
    indices_by_key: dict[tuple[str, str], list[int]] = {}
    for card in cards:
        msg_id = card.message_id
        fwd_id = card.forward_id
        key: tuple[str, str] | None = (msg_id, fwd_id) if (msg_id or fwd_id) else None
        if key is not None and key in indices_by_key:
            card_body = _card_body_key(card)
            merged = False
            for idx in indices_by_key[key]:
                existing = deduped[idx]
                if _card_body_key(existing) == card_body:
                    if existing.fallback and not card.fallback:
                        deduped[idx] = card
                    merged = True
                    break
                if existing.fallback and not card.fallback:
                    deduped[idx] = card
                    merged = True
                    break
                if card.fallback and not existing.fallback:
                    merged = True
                    break
            if merged:
                continue
        if key is not None:
            indices_by_key.setdefault(key, []).append(len(deduped))
        deduped.append(card)
    return tuple(deduped)


def _merge_image_urls(cards: tuple[ForwardCard, ...], extra_urls: Any = None, *, limit: int = DEFAULT_MAX_IMAGE_URLS) -> tuple[str, ...]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(raw: Any) -> None:
        if len(urls) >= limit or not isinstance(raw, str):
            return
        url = raw.strip()
        if not url or url in seen or len(url) > 1024:
            return
        seen.add(url)
        urls.append(url)

    if isinstance(extra_urls, (list, tuple)):
        for item in extra_urls:
            add(item)
    for card in cards:
        for item in card.image_urls:
            add(item)
    return tuple(urls)


def _normalize_cached_payload(raw: Any) -> ParsedForwards | None:
    if isinstance(raw, ParsedForwards):
        return raw if (raw.cards or raw.combined_text) else None
    if not isinstance(raw, dict):
        return None
    version = _safe_int(raw.get("version"), FORWARD_PROTOCOL_VERSION)
    source = clean_text(raw.get("source"), 80) or "shared_cache"
    raw_cards = raw.get("cards")
    cards_list: list[ForwardCard] = []
    cache_cards_truncated = False
    if isinstance(raw_cards, (list, tuple)):
        if len(raw_cards) > 32:
            cache_cards_truncated = True
        for item in raw_cards[:32]:
            if not isinstance(item, dict):
                continue
            fwd_id = clean_text(item.get("forward_id") or item.get("id") or "", 160)
            msg_id = clean_text(item.get("message_id") or "", 120)
            node_count = max(0, _safe_int(item.get("node_count"), 0))
            truncated = bool(item.get("truncated", False))
            summary = _clip_multiline(
                item.get("summary_text") or item.get("text") or item.get("content") or "",
                DEFAULT_CARD_MAX_CHARS,
            )
            title = clean_text(item.get("title") or "", 160)
            ts = normalize_forward_timestamp(
                item.get("timestamp") or item.get("occurred_at") or item.get("message_at") or ""
            )
            raw_imgs = item.get("image_urls")
            imgs = tuple(
                str(u).strip()
                for u in (raw_imgs if isinstance(raw_imgs, (list, tuple)) else ())
                if isinstance(u, str) and u.strip() and len(u.strip()) <= 1024
            )[:DEFAULT_MAX_IMAGE_URLS]
            fallback = bool(item.get("fallback", False) or item.get("failed", False)) or (
                not summary and node_count == 0
            )
            if not summary:
                summary = FORWARD_FALLBACK_PLACEHOLDER
            cards_list.append(
                ForwardCard(
                    forward_id=fwd_id,
                    message_id=msg_id,
                    node_count=node_count,
                    truncated=truncated,
                    summary_text=summary,
                    title=title,
                    timestamp=ts,
                    image_urls=imgs,
                    fallback=fallback,
                )
            )

    combined_text = _clip_multiline(raw.get("combined_text") or "", DEFAULT_COMBINED_MAX_CHARS)
    total_nodes = max(0, _safe_int(raw.get("total_nodes"), 0))
    truncated = bool(raw.get("truncated", False))

    if not cards_list and combined_text:
        cards_list.append(
            ForwardCard(
                node_count=total_nodes,
                truncated=truncated,
                summary_text=_clip_multiline(combined_text, DEFAULT_CARD_MAX_CHARS),
                fallback=combined_text == FORWARD_FALLBACK_PLACEHOLDER and total_nodes == 0,
            )
        )
    if not cards_list:
        return None

    cards = _dedupe_cards(cards_list)
    sum_nodes = sum(card.node_count for card in cards)
    effective_nodes = max(total_nodes, sum_nodes)
    effective_truncated = truncated or cache_cards_truncated or any(card.truncated for card in cards)
    if not combined_text:
        combined_text = _compose_combined_text(cards, max_chars=DEFAULT_COMBINED_MAX_CHARS)
    image_urls = _merge_image_urls(cards, raw.get("image_urls"))
    capabilities = clean_text(raw.get("extractor_capabilities") or "", 80)
    return ParsedForwards(
        version=version if version >= 1 else FORWARD_PROTOCOL_VERSION,
        source=source,
        cards=cards,
        combined_text=combined_text,
        total_nodes=effective_nodes,
        image_urls=image_urls,
        truncated=effective_truncated,
        extractor_capabilities=capabilities,
    )


def read_cached_forwards(event: Any) -> ParsedForwards | None:
    """Read already-resolved forward cards from ``event`` without making any RPC."""
    if event is None:
        return None
    raw = None
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra):
        try:
            raw = get_extra(SHARED_EXTRA_KEY)
        except Exception:
            raw = None
    if raw is None:
        raw = getattr(event, SHARED_EXTRA_KEY, None)
    return _normalize_cached_payload(raw)


def write_cached_forwards(event: Any, parsed: ParsedForwards) -> None:
    """Publish resolved forward cards onto ``event`` for downstream reuse."""
    if event is None:
        return
    payload = parsed.to_extra_dict()
    set_extra = getattr(event, "set_extra", None)
    if callable(set_extra):
        try:
            set_extra(SHARED_EXTRA_KEY, payload)
            return
        except Exception:
            pass
    try:
        setattr(event, SHARED_EXTRA_KEY, payload)
    except Exception:
        pass


def _event_components(event: Any) -> list[Any]:
    if event is None:
        return []
    message_obj = getattr(event, "message_obj", None)
    parts = getattr(message_obj, "message", None)
    if isinstance(parts, (list, tuple)) and parts:
        return list(parts)
    get_messages = getattr(event, "get_messages", None)
    if callable(get_messages):
        try:
            res = get_messages()
            if isinstance(res, (list, tuple)) and res:
                return list(res)
        except Exception:
            pass
    raw_msg = getattr(message_obj, "raw_message", None)
    if isinstance(raw_msg, dict):
        raw_parts = raw_msg.get("message")
        if isinstance(raw_parts, list) and raw_parts:
            return list(raw_parts)
    return []


def _raw_message_segments(event: Any) -> list[Any]:
    if event is None:
        return []
    message_obj = getattr(event, "message_obj", None)
    raw_msg = getattr(message_obj, "raw_message", None)
    if isinstance(raw_msg, dict):
        raw_parts = raw_msg.get("message")
        if isinstance(raw_parts, list) and raw_parts:
            return list(raw_parts)
    return []


def _extract_forward_candidate_ids(comp: Any, data: dict[str, Any]) -> tuple[str, ...]:
    raw_values = (
        getattr(comp, "id", ""),
        getattr(comp, "res_id", ""),
        getattr(comp, "resid", ""),
        getattr(comp, "message_id", ""),
        getattr(comp, "forward_id", ""),
        data.get("id"),
        data.get("res_id"),
        data.get("resid"),
        data.get("message_id"),
        data.get("forward_id"),
    )
    out: list[str] = []
    seen: set[str] = set()
    for val in raw_values:
        cleaned = clean_text(val, 160)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _extract_raw_card_payload(comp: Any, data: dict[str, Any]) -> Any:
    raw_attr = getattr(comp, "data", None)
    if isinstance(raw_attr, str) and raw_attr.strip():
        return raw_attr
    if isinstance(data, dict):
        for key in ("data", "xml", "json", "content"):
            inner = data.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner
            if isinstance(inner, dict) and inner:
                return inner
        if any(k in data for k in ("app", "meta", "prompt", "desc", "title", "view")):
            return data
    return ""


def _component_to_top_level_spec(comp: Any) -> dict[str, Any] | None:
    tname = _component_type_name(comp)
    data = _component_data(comp)
    if tname == "forward":
        cids = _extract_forward_candidate_ids(comp, data)
        inline_nodes = (
            getattr(comp, "nodes", None)
            or getattr(comp, "messages", None)
            or (getattr(comp, "content", None) if isinstance(getattr(comp, "content", None), list) else None)
            or (data.get("content") if isinstance(data.get("content"), list) else None)
            or (data.get("messages") if isinstance(data.get("messages"), list) else None)
        )
        return {
            "kind": "forward",
            "forward_id": cids[0] if cids else "",
            "candidate_ids": cids,
            "inline_nodes": inline_nodes,
            "fallback_preview": "",
        }
    if tname == "nodes":
        raw_nodes = (
            getattr(comp, "nodes", None)
            or data.get("nodes")
            or data.get("messages")
            or []
        )
        nodes_list = list(raw_nodes) if isinstance(raw_nodes, (list, tuple)) else []
        return {
            "kind": "nodes",
            "forward_id": "",
            "candidate_ids": (),
            "inline_nodes": nodes_list,
            "fallback_preview": "",
        }
    if tname == "node":
        return {
            "kind": "node",
            "forward_id": "",
            "candidate_ids": (),
            "inline_nodes": [comp],
            "fallback_preview": "",
        }
    if tname in {"json", "xml"}:
        raw_card = _extract_raw_card_payload(comp, data)
        info = _inspect_card_payload(raw_card, seg_type=tname)
        if info.is_multimsg:
            return {
                "kind": f"card_{tname}",
                "forward_id": info.candidate_ids[0] if info.candidate_ids else "",
                "candidate_ids": info.candidate_ids,
                "inline_nodes": None,
                "fallback_preview": info.preview_text,
            }
    return None


def has_forward_components(event: Any) -> bool:
    """O(N) check for top-level forward/multimsg components or cached forwards."""
    if read_cached_forwards(event) is not None:
        return True
    has_unknown = False
    for comp in _event_components(event):
        tname = _component_type_name(comp)
        if tname in {"forward", "node", "nodes"}:
            return True
        if tname in {"json", "xml"}:
            info = _inspect_card_payload(_extract_raw_card_payload(comp, _component_data(comp)), seg_type=tname)
            if info.is_multimsg:
                return True
        elif tname == "unknown":
            has_unknown = True
    if has_unknown:
        for raw_seg in _raw_message_segments(event):
            if _component_to_top_level_spec(raw_seg) is not None:
                return True
    return False


def _top_level_forward_specs(event: Any, *, max_forwards: int) -> tuple[list[dict[str, Any]], bool]:
    specs: list[dict[str, Any]] = []
    truncated = False
    has_unknown = False
    for comp in _event_components(event):
        if _component_type_name(comp) == "unknown":
            has_unknown = True
            continue
        spec = _component_to_top_level_spec(comp)
        if spec is None:
            continue
        if len(specs) >= max_forwards:
            truncated = True
            break
        specs.append(spec)
    if has_unknown and not truncated:
        existing_ids = {
            cid for sp in specs for cid in (sp.get("candidate_ids") or ()) if cid
        }
        for raw_seg in _raw_message_segments(event):
            raw_tname = _component_type_name(raw_seg)
            if raw_tname in {"node", "nodes"} and specs:
                continue
            spec = _component_to_top_level_spec(raw_seg)
            if spec is None:
                continue
            spec_ids = tuple(cid for cid in (spec.get("candidate_ids") or ()) if cid)
            if spec_ids and any(cid in existing_ids for cid in spec_ids):
                continue
            if not spec_ids and specs and spec.get("fallback_preview") and any(
                sp.get("fallback_preview") == spec.get("fallback_preview") for sp in specs
            ):
                continue
            if len(specs) >= max_forwards:
                truncated = True
                break
            specs.append(spec)
            existing_ids.update(spec_ids)
    return specs, truncated


def _resolve_event_self_id(event: Any) -> str:
    if event is None:
        return ""
    candidates: list[Any] = []
    getter = getattr(event, "get_self_id", None)
    if callable(getter):
        try:
            candidates.append(getter())
        except Exception:
            pass
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is not None:
        candidates.append(getattr(msg_obj, "self_id", ""))
        raw_msg = getattr(msg_obj, "raw_message", None)
        if isinstance(raw_msg, dict):
            candidates.append(raw_msg.get("self_id"))
    candidates.append(getattr(event, "self_id", ""))
    for raw in candidates:
        val = clean_text(raw, 64)
        if val and val.casefold() != "astrbot":
            return val
    return ""


def _coerce_self_id_param(self_id: str) -> int | str:
    text = clean_text(self_id, 64)
    if text and re.fullmatch(r"[0-9]+", text):
        num = int(text)
        if num > 0:
            return num
    return text


def _resolve_call_action(event: Any) -> Any | None:
    bot = getattr(event, "bot", None)
    if bot is None:
        return None
    api = getattr(bot, "api", None)
    call_action = getattr(api, "call_action", None)
    if callable(call_action):
        return call_action
    direct = getattr(bot, "call_action", None)
    return direct if callable(direct) else None


def _extract_messages_from_rpc_result(result: Any) -> list[Any]:
    if isinstance(result, list):
        return result
    if not isinstance(result, dict):
        return []
    containers: list[Any] = [result]
    data = result.get("data")
    if isinstance(data, dict):
        containers.insert(0, data)
    elif isinstance(data, list):
        return data
    for container in containers:
        for key in ("messages", "message", "nodes", "content"):
            val = container.get(key)
            if isinstance(val, list) and val:
                return val
    return []


async def _fetch_forward_messages(
    call_action: Any,
    forward_id: str,
    *,
    deadline_mono: float,
    self_id: str = "",
) -> list[Any] | None:
    fid = clean_text(forward_id, 160)
    if not fid or not callable(call_action):
        return None
    is_numeric = bool(re.fullmatch(r"-?[0-9]+", fid))
    param_attempts: list[dict[str, Any]] = [{"id": fid}, {"message_id": fid}]
    if is_numeric:
        int_id = int(fid)
        if int_id != 0:
            param_attempts.extend([{"id": int_id}, {"message_id": int_id}])
    else:
        param_attempts.extend([{"resid": fid}, {"res_id": fid}])
    routed_self_id = _coerce_self_id_param(self_id) if self_id else None
    accepts_self_id = routed_self_id is not None
    for params in param_attempts:
        remaining = deadline_mono - time.monotonic()
        if remaining <= 0.02:
            return None
        result = None
        if accepts_self_id:
            try:
                async with exclude_model_call_wait():
                    result = await await_with_timeout(
                        maybe_await(call_action("get_forward_msg", self_id=routed_self_id, **params)),
                        remaining,
                    )
            except asyncio.TimeoutError:
                return None
            except TypeError:
                accepts_self_id = False
            except Exception:
                continue
        if not accepts_self_id:
            remaining = deadline_mono - time.monotonic()
            if remaining <= 0.02:
                return None
            try:
                async with exclude_model_call_wait():
                    result = await await_with_timeout(
                        maybe_await(call_action("get_forward_msg", **params)),
                        remaining,
                    )
            except asyncio.TimeoutError:
                return None
            except Exception:
                continue
        messages = _extract_messages_from_rpc_result(result)
        if messages:
            return messages
    return None


@dataclass(frozen=True, slots=True)
class _CardInspection:
    is_multimsg: bool = False
    candidate_ids: tuple[str, ...] = ()
    preview_text: str = "[卡片消息]"


def _dedupe_text_items(items: list[str], *, limit: int = 8) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        val = clean_text(raw, 180)
        if not val:
            continue
        norm = val.casefold()
        if norm in seen:
            continue
        seen.add(norm)
        out.append(val)
        if len(out) >= limit:
            break
    return out


def _dedupe_candidate_ids(raw_ids: list[Any]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        val = clean_text(raw, 160)
        if not val or val in {"0", "-0"} or val in seen:
            continue
        seen.add(val)
        out.append(val)
    return tuple(out)


def _format_nested_multimsg_preview(
    *,
    source: str = "",
    lines: list[str] | None = None,
    summary: str = "",
    fallback_brief: str = "",
) -> str:
    parts: list[str] = []
    cleaned_lines = _dedupe_text_items(lines or [], limit=8)
    src = clean_text(source, 80)
    if src and not any(src.casefold() in item.casefold() for item in cleaned_lines[:1]):
        parts.append(src)
    parts.extend(cleaned_lines)
    summ = clean_text(summary, 100)
    if summ and not any(summ.casefold() == item.casefold() for item in parts):
        parts.append(summ)
    if not parts:
        brief = clean_text(fallback_brief, 120)
        if brief:
            parts.append(brief)
    if parts:
        body = clean_text(" | ".join(parts), 520)
        return f"[嵌套聊天记录（摘要）: {body}]"
    return "[嵌套转发消息]"


def _parse_maybe_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return {}
    text = raw.strip()
    if not text or len(text) > _MAX_CARD_PAYLOAD_CHARS:
        return {}
    try:
        parsed = json.loads(html.unescape(text))
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _inspect_json_card(raw_payload: Any) -> _CardInspection:
    parsed = _parse_maybe_json_dict(raw_payload)
    if not parsed:
        return _CardInspection(is_multimsg=False, candidate_ids=(), preview_text="[卡片消息]")
    app = str(parsed.get("app") or "").strip().lower()
    meta = parsed.get("meta") if isinstance(parsed.get("meta"), dict) else {}
    detail = meta.get("detail") if isinstance(meta.get("detail"), dict) else {}
    extra_dict = _parse_maybe_json_dict(parsed.get("extra"))
    raw_news = detail.get("news") if isinstance(detail.get("news"), list) else []
    news_lines: list[str] = []
    for entry in raw_news[:12]:
        if isinstance(entry, dict):
            line = clean_text(entry.get("text") or entry.get("title") or "", 160)
        elif isinstance(entry, str):
            line = clean_text(entry, 160)
        else:
            line = ""
        if line:
            news_lines.append(line)

    candidate_ids = _dedupe_candidate_ids(
        [
            detail.get("resid"),
            detail.get("res_id"),
            detail.get("m_resid"),
            extra_dict.get("filename"),
            extra_dict.get("m_fileName"),
            detail.get("filename"),
            detail.get("m_fileName"),
            detail.get("uniseq"),
        ]
    )
    is_multimsg = (
        app == "com.tencent.multimsg"
        or bool(detail.get("resid") or detail.get("res_id") or detail.get("m_resid"))
        or (bool(news_lines) and (str(parsed.get("view") or "").strip().lower() == "contact" or bool(detail.get("summary"))))
    )
    if is_multimsg:
        preview = _format_nested_multimsg_preview(
            source=str(detail.get("source") or ""),
            lines=news_lines,
            summary=str(detail.get("summary") or ""),
            fallback_brief=str(parsed.get("prompt") or parsed.get("desc") or ""),
        )
        return _CardInspection(is_multimsg=True, candidate_ids=candidate_ids, preview_text=preview)

    for key in ("prompt", "desc", "title"):
        val = clean_text(parsed.get(key), 140)
        if val:
            return _CardInspection(is_multimsg=False, candidate_ids=(), preview_text=f"[卡片:{val}]")
    for section in meta.values():
        if isinstance(section, dict):
            snippets = _dedupe_text_items(
                [str(section.get(k) or "") for k in ("title", "desc", "summary", "tag")],
                limit=3,
            )
            if snippets:
                return _CardInspection(
                    is_multimsg=False,
                    candidate_ids=(),
                    preview_text=f"[卡片:{clean_text(' - '.join(snippets), 160)}]",
                )
    return _CardInspection(is_multimsg=False, candidate_ids=(), preview_text="[卡片消息]")


def _parse_xml_attrs_regex(attr_text: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _XML_ATTR_RE.finditer(attr_text or ""):
        key = match.group(1).strip().lower()
        val = html.unescape(match.group(2) if match.group(2) is not None else (match.group(3) or "")).strip()
        if key and key not in attrs:
            attrs[key] = val
    return attrs


def _inspect_xml_card(raw_payload: Any) -> _CardInspection:
    text = str(raw_payload or "").strip()
    if not text or len(text) > _MAX_CARD_PAYLOAD_CHARS:
        return _CardInspection(is_multimsg=False, candidate_ids=(), preview_text="[卡片消息]")
    decoded = html.unescape(text) if ("&lt;" in text and "<" not in text) else text
    safe_xml = _XML_DOCTYPE_RE.sub("", decoded).strip()

    service_id = ""
    action = ""
    brief = ""
    source_name = ""
    raw_ids: list[Any] = []
    titles: list[str] = []
    summaries: list[str] = []

    parsed_ok = False
    try:
        root = ET.fromstring(safe_xml)
        parsed_ok = True
        root_attrs = {str(k).strip().lower(): str(v).strip() for k, v in root.attrib.items()}
        service_id = root_attrs.get("serviceid", "")
        action = root_attrs.get("action", "")
        brief = root_attrs.get("brief", "")
        raw_ids.extend(
            [
                root_attrs.get("m_resid", ""),
                root_attrs.get("resid", ""),
                root_attrs.get("res_id", ""),
                root_attrs.get("m_filename", ""),
                root_attrs.get("filename", ""),
            ]
        )
        for elem in root.iter():
            tag = str(elem.tag or "").rsplit("}", 1)[-1].strip().lower()
            if tag == "title":
                txt = clean_text("".join(elem.itertext()), 180)
                if txt:
                    titles.append(txt)
            elif tag == "summary":
                txt = clean_text("".join(elem.itertext()), 140)
                if txt:
                    summaries.append(txt)
            elif tag == "source":
                s_attrs = {str(k).strip().lower(): str(v).strip() for k, v in elem.attrib.items()}
                cand = clean_text(s_attrs.get("name") or "".join(elem.itertext()), 80)
                if cand and not source_name:
                    source_name = cand
    except Exception:
        parsed_ok = False

    if not parsed_ok:
        m_msg = _XML_MSG_TAG_RE.search(safe_xml)
        root_attrs = _parse_xml_attrs_regex(m_msg.group(1)) if m_msg else {}
        service_id = root_attrs.get("serviceid", "")
        action = root_attrs.get("action", "")
        brief = root_attrs.get("brief", "")
        raw_ids.extend(
            [
                root_attrs.get("m_resid", ""),
                root_attrs.get("resid", ""),
                root_attrs.get("res_id", ""),
                root_attrs.get("m_filename", ""),
                root_attrs.get("filename", ""),
            ]
        )
        for match in _XML_TITLE_TAG_RE.finditer(safe_xml):
            txt = clean_text(html.unescape(_XML_STRIP_TAGS_RE.sub("", match.group(1))), 180)
            if txt:
                titles.append(txt)
        for match in _XML_SUMMARY_TAG_RE.finditer(safe_xml):
            txt = clean_text(html.unescape(_XML_STRIP_TAGS_RE.sub("", match.group(1))), 140)
            if txt:
                summaries.append(txt)
        m_src = _XML_SOURCE_TAG_RE.search(safe_xml)
        if m_src:
            src_attrs = _parse_xml_attrs_regex(m_src.group(1))
            source_name = clean_text(src_attrs.get("name", ""), 80)

    candidate_ids = _dedupe_candidate_ids(raw_ids)
    action_l = action.casefold()
    is_multimsg = (
        service_id == "35"
        or "viewmultimsg" in action_l
        or "multimsg" in action_l
        or any(cid.lower().startswith("multimsg") for cid in candidate_ids)
        or (bool(candidate_ids) and "聊天记录" in f"{brief} {source_name}")
    )
    if is_multimsg:
        preview = _format_nested_multimsg_preview(
            source=source_name,
            lines=titles,
            summary=" | ".join(_dedupe_text_items(summaries, limit=3)),
            fallback_brief=brief,
        )
        return _CardInspection(is_multimsg=True, candidate_ids=candidate_ids, preview_text=preview)

    non_multimsg_parts = _dedupe_text_items([*titles, *summaries, brief, source_name], limit=3)
    if non_multimsg_parts:
        return _CardInspection(
            is_multimsg=False,
            candidate_ids=(),
            preview_text=f"[卡片:{clean_text(' - '.join(non_multimsg_parts), 160)}]",
        )
    return _CardInspection(is_multimsg=False, candidate_ids=(), preview_text="[卡片消息]")


def _inspect_card_payload(raw_payload: Any, *, seg_type: str = "") -> _CardInspection:
    if isinstance(raw_payload, dict):
        return _inspect_json_card(raw_payload)
    text = str(raw_payload or "").strip()
    if not text:
        return _CardInspection(is_multimsg=False, candidate_ids=(), preview_text="[卡片消息]")
    decoded_head = html.unescape(text[:64]).lstrip()
    if decoded_head.startswith("<") or (seg_type == "xml" and not decoded_head.startswith("{")):
        return _inspect_xml_card(text)
    if decoded_head.startswith("{"):
        return _inspect_json_card(text)
    if seg_type == "json":
        res = _inspect_json_card(text)
        if res.preview_text != "[卡片消息]" or res.is_multimsg:
            return res
    return _inspect_xml_card(text) if "<" in text else _inspect_json_card(text)


def _parse_cq_params(params_str: str) -> dict[str, str]:
    params: dict[str, str] = {}
    if not params_str:
        return params
    for chunk in _CQ_PARAM_SPLIT_RE.split(params_str):
        if "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        key = k.strip().lower()
        if key:
            params[key] = html.unescape(v).strip()
    return params


def _decode_cq_text(
    raw: str,
    *,
    nested_collector: list[tuple[tuple[str, ...], list[Any] | None, str]] | None = None,
    allow_nested_expand: bool = False,
    seen_forward_ids: set[str] | None = None,
) -> str:
    if not raw:
        return ""

    def replace_cq(match: re.Match[str]) -> str:
        cq_type = match.group(1).lower()
        params_str = match.group(2) or ""
        if cq_type == "image":
            return "[图片]"
        if cq_type in {"face", "mface", "bface", "sface"}:
            return "[表情]"
        if cq_type == "at":
            m_name = re.search(r"(?:^|,)name=([^,\]]+)", params_str)
            m_qq = re.search(r"(?:^|,)qq=([^,\]]+)", params_str)
            target = (m_name.group(1) if m_name else "") or (m_qq.group(1) if m_qq else "")
            target = html.unescape(target).strip()
            if target.lower() == "all":
                return "[@全体成员]"
            return f"[@{target}]" if target else "[@]"
        if cq_type == "reply":
            return "[回复]"
        if cq_type == "record":
            return "[语音]"
        if cq_type == "video":
            return "[视频]"
        if cq_type == "file":
            return "[文件]"
        if cq_type == "forward":
            cq_params = _parse_cq_params(params_str)
            cids = _dedupe_candidate_ids(
                [cq_params.get("id"), cq_params.get("res_id"), cq_params.get("resid"), cq_params.get("message_id"), cq_params.get("forward_id")]
            )
            if (
                nested_collector is not None
                and allow_nested_expand
                and cids
                and any(seen_forward_ids is None or cid not in seen_forward_ids for cid in cids)
            ):
                nested_collector.append((cids, None, "[嵌套转发消息]"))
                return ""
            return "[嵌套转发消息]"
        if cq_type in {"json", "xml"}:
            cq_params = _parse_cq_params(params_str)
            info = _inspect_card_payload(cq_params.get("data", ""), seg_type=cq_type)
            if (
                info.is_multimsg
                and nested_collector is not None
                and allow_nested_expand
                and info.candidate_ids
                and any(seen_forward_ids is None or cid not in seen_forward_ids for cid in info.candidate_ids)
            ):
                nested_collector.append((info.candidate_ids, None, info.preview_text))
                return ""
            return info.preview_text
        return "[非文本消息]"

    rendered = _CQ_CODE_RE.sub(replace_cq, raw)
    return html.unescape(rendered)


def _extract_card_json_preview(raw_payload: Any) -> str:
    return _inspect_card_payload(raw_payload).preview_text


def _node_sender_and_content(node: Any) -> tuple[str, Any]:
    if isinstance(node, dict):
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        sender_obj = node.get("sender") if isinstance(node.get("sender"), dict) else {}
        data_sender = data.get("sender") if isinstance(data.get("sender"), dict) else {}
        sender = clean_text(
            data.get("nickname")
            or data.get("name")
            or data_sender.get("card")
            or data_sender.get("nickname")
            or sender_obj.get("card")
            or sender_obj.get("nickname")
            or node.get("nickname")
            or node.get("name")
            or data.get("user_id")
            or data.get("uin")
            or sender_obj.get("user_id")
            or node.get("user_id")
            or "",
            60,
        )
        content = (
            data.get("content")
            if data.get("content") is not None
            else (
                data.get("message")
                if data.get("message") is not None
                else (
                    node.get("content")
                    if node.get("content") is not None
                    else (
                        node.get("message")
                        if node.get("message") is not None
                        else node.get("raw_message")
                    )
                )
            )
        )
        return sender, content

    sender = clean_text(
        getattr(node, "name", "")
        or getattr(node, "nickname", "")
        or getattr(node, "uin", "")
        or getattr(node, "user_id", "")
        or "",
        60,
    )
    content = getattr(node, "content", None)
    if content is None:
        content = getattr(node, "message", None)
    return sender, content


async def _parse_node_list(
    nodes: list[Any],
    *,
    call_action: Any | None,
    depth: int,
    max_depth: int,
    budget: dict[str, Any],
    seen_forward_ids: set[str],
    lines: list[str],
    image_urls: list[str],
) -> None:
    for node in nodes:
        if budget["nodes"] >= budget["max_nodes"]:
            budget["truncated"] = True
            return
        sender, content = _node_sender_and_content(node)
        budget["nodes"] += 1
        parts: list[str] = []
        nested_forwards: list[tuple[tuple[str, ...], list[Any] | None, str]] = []
        allow_expand = depth < max_depth and callable(call_action)

        if isinstance(content, str):
            decoded = clean_text(
                _decode_cq_text(
                    content,
                    nested_collector=nested_forwards,
                    allow_nested_expand=allow_expand,
                    seen_forward_ids=seen_forward_ids,
                ),
                600,
            )
            if decoded:
                parts.append(decoded)
        elif isinstance(content, (list, tuple)):
            for seg in content:
                if isinstance(seg, str):
                    decoded = clean_text(
                        _decode_cq_text(
                            seg,
                            nested_collector=nested_forwards,
                            allow_nested_expand=allow_expand,
                            seen_forward_ids=seen_forward_ids,
                        ),
                        600,
                    )
                    if decoded:
                        parts.append(decoded)
                    continue
                tname = _component_type_name(seg)
                data = _component_data(seg)
                if tname in {"plain", "text"}:
                    txt = clean_text(getattr(seg, "text", "") or data.get("text") or "", 600)
                    if txt:
                        parts.append(txt)
                elif tname == "image":
                    parts.append("[图片]")
                    url = clean_text(getattr(seg, "url", "") or data.get("url") or data.get("file") or "", 1024)
                    if url.startswith(("http://", "https://")) and len(image_urls) < DEFAULT_MAX_IMAGE_URLS and url not in image_urls:
                        image_urls.append(url)
                elif tname in {"face", "mface", "marketface", "bface", "sface"}:
                    parts.append("[表情]")
                    mface_url = clean_text(getattr(seg, "url", "") or data.get("url") or "", 1024)
                    if mface_url.startswith(("http://", "https://")) and len(image_urls) < DEFAULT_MAX_IMAGE_URLS and mface_url not in image_urls:
                        image_urls.append(mface_url)
                elif tname == "at":
                    target = clean_text(
                        getattr(seg, "name", "")
                        or data.get("name")
                        or getattr(seg, "qq", "")
                        or data.get("qq")
                        or "",
                        60,
                    )
                    if target.lower() == "all":
                        parts.append("[@全体成员]")
                    else:
                        parts.append(f"[@{target}]" if target else "[@]")
                elif tname == "atall":
                    parts.append("[@全体成员]")
                elif tname == "reply":
                    parts.append("[回复]")
                elif tname == "record":
                    parts.append("[语音]")
                elif tname == "video":
                    parts.append("[视频]")
                elif tname == "file":
                    fname = clean_text(getattr(seg, "name", "") or data.get("name") or data.get("file") or "", 80)
                    parts.append(f"[文件:{fname}]" if fname else "[文件]")
                elif tname in {"json", "xml"}:
                    raw_card = _extract_raw_card_payload(seg, data)
                    card_info = _inspect_card_payload(raw_card, seg_type=tname)
                    if (
                        card_info.is_multimsg
                        and allow_expand
                        and card_info.candidate_ids
                        and any(cid not in seen_forward_ids for cid in card_info.candidate_ids)
                    ):
                        nested_forwards.append((card_info.candidate_ids, None, card_info.preview_text))
                    else:
                        parts.append(card_info.preview_text)
                elif tname == "forward":
                    nested_ids = _extract_forward_candidate_ids(seg, data)
                    inline = (
                        getattr(seg, "nodes", None)
                        or getattr(seg, "messages", None)
                        or (getattr(seg, "content", None) if isinstance(getattr(seg, "content", None), list) else None)
                        or (data.get("content") if isinstance(data.get("content"), list) else None)
                        or (data.get("messages") if isinstance(data.get("messages"), list) else None)
                    )
                    if depth < max_depth and (inline or (nested_ids and any(cid not in seen_forward_ids for cid in nested_ids))):
                        nested_forwards.append((nested_ids, list(inline) if isinstance(inline, (list, tuple)) else None, "[嵌套转发消息]"))
                    else:
                        parts.append("[嵌套转发消息]")
                elif tname in {"node", "nodes"}:
                    raw_sub = getattr(seg, "nodes", None) or data.get("nodes") or ([seg] if tname == "node" else [])
                    if depth < max_depth and isinstance(raw_sub, (list, tuple)) and raw_sub:
                        nested_forwards.append(((), list(raw_sub), "[嵌套转发消息]"))
                    else:
                        parts.append("[嵌套转发消息]")
                else:
                    parts.append("[非文本消息]")
        elif content is not None:
            tname = _component_type_name(content)
            if tname in {"plain", "text"}:
                txt = clean_text(getattr(content, "text", ""), 600)
                if txt:
                    parts.append(txt)

        line_body = clean_text(" ".join(p for p in parts if p), 600)
        prefix = "  " * max(0, depth - 1)
        if line_body:
            lines.append(f"{prefix}{sender}: {line_body}" if sender else f"{prefix}{line_body}")

        self_id = str(budget.get("self_id") or "")
        for candidate_ids, inline_nodes, fallback_preview in nested_forwards:
            if budget["nodes"] >= budget["max_nodes"]:
                budget["truncated"] = True
                return
            sub_nodes = inline_nodes
            if sub_nodes is None and candidate_ids:
                for cid in candidate_ids:
                    if cid in seen_forward_ids or budget["fetches"] >= budget["max_fetches"]:
                        continue
                    seen_forward_ids.add(cid)
                    budget["fetches"] += 1
                    sub_nodes = await _fetch_forward_messages(
                        call_action,
                        cid,
                        deadline_mono=budget["deadline_mono"],
                        self_id=self_id,
                    )
                    if sub_nodes:
                        break
            if sub_nodes:
                await _parse_node_list(
                    sub_nodes,
                    call_action=call_action,
                    depth=depth + 1,
                    max_depth=max_depth,
                    budget=budget,
                    seen_forward_ids=seen_forward_ids,
                    lines=lines,
                    image_urls=image_urls,
                )
            else:
                fb = fallback_preview or "[嵌套转发消息]"
                if sender and not line_body and fb != "[嵌套转发消息]":
                    lines.append(f"{prefix}{sender}: {fb}")
                else:
                    lines.append(f"{'  ' * depth}{fb}")


def _compose_combined_text(cards: tuple[ForwardCard, ...], *, max_chars: int = DEFAULT_COMBINED_MAX_CHARS) -> str:
    parts = [format_single_card_text(card, max_chars=DEFAULT_CARD_MAX_CHARS, single_line=False) for card in cards]
    joined = "\n\n".join(part for part in parts if part)
    return _clip_multiline(joined, max_chars)


async def extract_forwards(
    event: Any,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_forwards: int = DEFAULT_MAX_FORWARDS,
    max_nodes: int = DEFAULT_MAX_NODES,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_fetches: int = DEFAULT_MAX_FETCHES,
) -> ParsedForwards | None:
    """Resolve merged forward cards from shared cache first, else bounded standalone RPC."""
    cached = read_cached_forwards(event)
    if cached is not None:
        return cached

    safe_max_forwards = max(1, min(32, int(max_forwards or DEFAULT_MAX_FORWARDS)))
    specs, cards_truncated = _top_level_forward_specs(event, max_forwards=safe_max_forwards)
    if not specs:
        return None

    safe_timeout = (
        max(0.05, min(float(timeout_seconds), DEFAULT_TIMEOUT_SECONDS))
        if isinstance(timeout_seconds, (int, float)) and math.isfinite(timeout_seconds) and timeout_seconds > 0
        else DEFAULT_TIMEOUT_SECONDS
    )
    safe_max_nodes = max(1, min(300, int(max_nodes or DEFAULT_MAX_NODES)))
    safe_max_depth = max(1, min(6, int(max_depth or DEFAULT_MAX_DEPTH)))
    safe_max_fetches = max(1, min(32, int(max_fetches or DEFAULT_MAX_FETCHES)))
    call_action = _resolve_call_action(event)
    self_id = _resolve_event_self_id(event)
    outer_msg_id = clean_text(
        getattr(getattr(event, "message_obj", None), "message_id", "") or "",
        120,
    )
    outer_ts = normalize_forward_timestamp(
        getattr(getattr(event, "message_obj", None), "timestamp", None)
    )
    deadline_mono = time.monotonic() + safe_timeout

    budget: dict[str, Any] = {
        "nodes": 0,
        "max_nodes": safe_max_nodes,
        "fetches": 0,
        "max_fetches": safe_max_fetches,
        "truncated": cards_truncated,
        "deadline_mono": deadline_mono,
        "self_id": self_id,
    }
    seen_forward_ids: set[str] = set()
    cards_list: list[ForwardCard] = []

    for spec in specs:
        candidate_ids = tuple(cid for cid in (spec.get("candidate_ids") or ()) if cid)
        fwd_id = str(spec.get("forward_id") or (candidate_ids[0] if candidate_ids else ""))
        fallback_preview = str(spec.get("fallback_preview") or "")
        inline_nodes = spec.get("inline_nodes")
        raw_nodes: list[Any] | None = list(inline_nodes) if isinstance(inline_nodes, (list, tuple)) and inline_nodes else None
        if raw_nodes is None and candidate_ids:
            if all(cid in seen_forward_ids for cid in candidate_ids):
                continue
            for cid in candidate_ids:
                if cid in seen_forward_ids:
                    continue
                seen_forward_ids.add(cid)
                if budget["fetches"] >= budget["max_fetches"]:
                    break
                budget["fetches"] += 1
                raw_nodes = await _fetch_forward_messages(
                    call_action,
                    cid,
                    deadline_mono=deadline_mono,
                    self_id=self_id,
                )
                if raw_nodes:
                    fwd_id = cid
                    break

        if not raw_nodes:
            has_structured_preview = bool(fallback_preview and fallback_preview != "[嵌套转发消息]")
            cards_list.append(
                ForwardCard(
                    forward_id=fwd_id,
                    message_id=outer_msg_id,
                    node_count=0,
                    truncated=False,
                    summary_text=fallback_preview if has_structured_preview else FORWARD_FALLBACK_PLACEHOLDER,
                    timestamp=outer_ts,
                    fallback=not has_structured_preview,
                )
            )
            continue

        nodes_before = budget["nodes"]
        truncated_before = budget["truncated"]
        card_lines: list[str] = []
        card_images: list[str] = []
        await _parse_node_list(
            raw_nodes,
            call_action=call_action,
            depth=1,
            max_depth=safe_max_depth,
            budget=budget,
            seen_forward_ids=seen_forward_ids,
            lines=card_lines,
            image_urls=card_images,
        )
        card_node_count = max(0, budget["nodes"] - nodes_before)
        card_truncated = bool(budget["truncated"] and not truncated_before) or (
            budget["nodes"] >= budget["max_nodes"] and len(raw_nodes) > card_node_count
        )
        summary = _clip_multiline("\n".join(card_lines), DEFAULT_CARD_MAX_CHARS)
        is_fallback = not summary
        if not summary:
            summary = FORWARD_FALLBACK_PLACEHOLDER
        cards_list.append(
            ForwardCard(
                forward_id=fwd_id,
                message_id=outer_msg_id,
                node_count=card_node_count,
                truncated=card_truncated,
                summary_text=summary,
                timestamp=outer_ts,
                image_urls=tuple(card_images[:DEFAULT_MAX_IMAGE_URLS]),
                fallback=is_fallback,
            )
        )

    if not cards_list:
        return None
    cards = _dedupe_cards(cards_list)
    parsed = ParsedForwards(
        version=FORWARD_PROTOCOL_VERSION,
        source="memory_companion",
        cards=cards,
        combined_text=_compose_combined_text(cards, max_chars=DEFAULT_COMBINED_MAX_CHARS),
        total_nodes=sum(card.node_count for card in cards),
        image_urls=_merge_image_urls(cards),
        truncated=bool(budget["truncated"] or any(card.truncated for card in cards)),
    )
    write_cached_forwards(event, parsed)
    return parsed


def format_single_card_header(card: ForwardCard) -> str:
    if card.node_count > 0:
        return f"[合并转发聊天记录({card.node_count}条)]"
    return FORWARD_FALLBACK_PLACEHOLDER


def format_single_card_text(
    card: ForwardCard,
    *,
    max_chars: int = TIMELINE_FORWARD_MAX_CHARS,
    single_line: bool = True,
) -> str:
    header = format_single_card_header(card)
    body = card.summary_text.strip()
    if not body or body == FORWARD_FALLBACK_PLACEHOLDER:
        return header
    if body.startswith(FORWARD_HEADER_PREFIX):
        return clean_text(body, max_chars) if single_line else _clip_multiline(body, max_chars)
    if single_line:
        flat_body = " | ".join(line.strip() for line in body.splitlines() if line.strip())
        return clean_text(f"{header} {flat_body}", max_chars)
    return _clip_multiline(f"{header}\n{body}", max_chars)


def format_forward_timeline_text(
    parsed: ParsedForwards,
    *,
    max_chars: int = TIMELINE_FORWARD_MAX_CHARS,
) -> str:
    """Format a compact, clearly-framed timeline projection (<= max_chars)."""
    if not parsed.cards:
        return FORWARD_FALLBACK_PLACEHOLDER
    if len(parsed.cards) == 1:
        return format_single_card_text(parsed.cards[0], max_chars=max_chars, single_line=True)
    count = len(parsed.cards)
    header = (
        f"[合并转发聊天记录({count}组/共{parsed.total_nodes}条)]"
        if parsed.total_nodes > 0
        else f"[合并转发聊天记录({count}组)]"
    )
    per_card_budget = max(80, (max_chars - len(header) - 8) // count)
    snippets: list[str] = []
    for idx, card in enumerate(parsed.cards, start=1):
        body = " | ".join(line.strip() for line in card.summary_text.splitlines() if line.strip())
        if body.startswith(FORWARD_HEADER_PREFIX):
            body = re.sub(r"^\[合并转发聊天记录[^\]]*\]\s*", "", body).strip()
        if not body or body == FORWARD_FALLBACK_PLACEHOLDER:
            snippets.append(f"#{idx}: [合并转发聊天记录]")
        else:
            snippets.append(f"#{idx}: {clean_text(body, per_card_budget)}")
    return clean_text(f"{header} " + " || ".join(snippets), max_chars)


def format_forward_capture_body(
    plain_text: str,
    parsed: ParsedForwards,
    *,
    max_bytes: int = CAPTURE_FORWARD_MAX_BYTES,
) -> str:
    """Build a bounded full capture body for ``capture_sources`` (UTF-8 safe)."""
    parts: list[str] = []
    own = str(plain_text or "").strip()
    if own:
        parts.append(own)
    for idx, card in enumerate(parsed.cards, start=1):
        rendered = format_single_card_text(card, max_chars=DEFAULT_CARD_MAX_CHARS, single_line=False)
        if len(parsed.cards) > 1:
            parts.append(f"[转发#{idx}] {rendered}")
        else:
            parts.append(rendered)
    return _truncate_utf8("\n".join(part for part in parts if part), max_bytes)


def build_forward_media_refs(cards: tuple[ForwardCard, ...] | list[ForwardCard]) -> list[dict[str, str]]:
    """Build bounded ``SourceCapture.prepare(media=...)`` forward references."""
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for idx, card in enumerate(cards, start=1):
        if len(refs) >= 32:
            break
        base = clean_text(card.forward_id or card.message_id or f"card_{idx}", 148)
        if not base:
            continue
        ref = base if base not in seen else f"{base}#{idx}"
        if ref in seen:
            continue
        seen.add(ref)
        refs.append({"kind": "forward", "ref": ref})
    return refs


def split_distinct_card_entries(
    parsed: ParsedForwards,
    *,
    outer_message_id: str,
    has_own_text: bool,
) -> tuple[list[ForwardCard], list[ForwardCard]]:
    """Partition cards into separate-message cards vs cards belonging to the outer event.

    When a debounce layer aggregates multiple earlier pure-forward events (each with
    its own ``message_id``) onto a final event, separate-message cards are captured
    individually under their real ``message_id`` so deduplication and range recall
    stay exact per card.
    """
    outer_id = clean_text(outer_message_id, 120)
    separate: list[ForwardCard] = []
    attached: list[ForwardCard] = []
    if any(card.message_id and card.message_id != outer_id for card in parsed.cards):
        for card in parsed.cards:
            if card.message_id and (card.message_id != outer_id or not has_own_text):
                separate.append(card)
            else:
                attached.append(card)
        return separate, attached
    return separate, list(parsed.cards)


def group_separate_card_entries(
    cards: list[ForwardCard] | tuple[ForwardCard, ...],
) -> list[tuple[str, list[ForwardCard]]]:
    """Group ``separate_cards`` by message identity without losing multi-card messages.

    - Cards sharing a non-empty ``message_id`` (e.g. a single NapCat message carrying
      multiple distinct forward cards) merge into one grouped message record under
      that ``message_id`` (keeping 1:1 ``message_id`` idempotency with zero card loss).
    - Cards with an empty ``message_id`` get a deterministic ``forward:<id>`` key,
      disambiguated by a content digest suffix when distinct cards share ``forward_id``.
    """
    grouped: list[tuple[str, list[ForwardCard]]] = []
    by_msg_id: dict[str, int] = {}
    empty_mid_fwd_counts: dict[str, int] = {}
    for card in cards:
        if not card.message_id and card.forward_id:
            empty_mid_fwd_counts[card.forward_id] = empty_mid_fwd_counts.get(card.forward_id, 0) + 1

    seen_empty_keys: set[str] = set()
    for idx, card in enumerate(cards, start=1):
        if card.message_id:
            if card.message_id in by_msg_id:
                grouped[by_msg_id[card.message_id]][1].append(card)
            else:
                by_msg_id[card.message_id] = len(grouped)
                grouped.append((card.message_id, [card]))
            continue

        if card.forward_id:
            if empty_mid_fwd_counts.get(card.forward_id, 0) > 1:
                digest8 = hashlib.sha256(_card_body_key(card).encode("utf-8")).hexdigest()[:8]
                unit_id = f"forward:{card.forward_id}:{digest8}"
                if unit_id in seen_empty_keys:
                    unit_id = f"forward:{card.forward_id}:{digest8}:{idx}"
            else:
                unit_id = f"forward:{card.forward_id}"
        else:
            digest8 = hashlib.sha256(_card_body_key(card).encode("utf-8")).hexdigest()[:8]
            unit_id = f"forward:card:{idx}:{digest8}"
        if unit_id in seen_empty_keys:
            continue
        seen_empty_keys.add(unit_id)
        grouped.append((unit_id, [card]))
    return grouped


def strip_forward_digest_segments(text: Any) -> str:
    """Strip ``[合并转发聊天记录...]`` (including ``[转发#N]``) projections before user-attribution checks."""
    raw = str(text or "")
    if not raw or (FORWARD_HEADER_PREFIX not in raw and "[转发#" not in raw):
        return raw
    return _FORWARD_DIGEST_RE.sub("", raw).strip()


def timeline_row_has_forward(row: dict[str, Any], metadata: dict[str, Any] | None = None) -> bool:
    """Detect whether a timeline row carries a forwarded chat log projection."""
    meta = metadata if isinstance(metadata, dict) else {}
    if bool(meta.get("has_forward")):
        return True
    media = meta.get("media")
    if isinstance(media, list):
        for item in media:
            if isinstance(item, dict) and str(item.get("kind") or "").strip().lower() == "forward":
                return True
    content = str(row.get("content") or "").lstrip()
    return bool(_FORWARD_CONTENT_HEAD_RE.match(content))
