"""Native Companion V2 Vision Bridge.

Connects MemoryCompanion's perceptual image memory directly to ``private_companion``
v2 vision capabilities through two zero-coupling channels while falling back cleanly
to standard ``<image_caption>`` tags when running standalone:

  - Channel A (Hot Path): reads ``event.extra["_companion_v2_image_observations"]``
    (or ``req._companion_v2_image_observations``) for precomputed ``sha256`` /
    ``dhash64`` / ready ``caption`` / local ``thumb_path``, avoiding redundant
    vision LLM calls and supporting hash-only recall/recording even when thumbnails
    are unavailable.
  - Channel B (CEP v2 Extension Bus): subscribes to ``vision.caption.ready``
    asynchronous caption completion events with strict ``ScopeEnvelope`` isolation
    and triggers optional caption embedding scheduling.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import inspect
from typing import Any

from .astrbot_compat import logger
from .image_memory import (
    COMPANION_VISION_CAPTION_READY_EVENT,
    _READY_CAPTION_STATUSES,
    _clean_image_caption_candidate,
    _decode_local_image_source,
    compute_dhash64,
    compute_sha256_hex,
    extract_companion_v2_image_observations,
    record_image_observation,
)
from .models import SessionContext, clean_text
from .scope_envelope import ScopeEnvelope
from .sensitive_data import redact_sensitive_text

_VISION_SUB_ATTR = "_companion_vision_bus_sub"


def _nested_mapping(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _extract_caption_ready_fields(payload: Any) -> dict[str, Any] | None:
    """Normalize flat or nested CEP v2 ``vision.caption.ready`` payloads."""
    if not isinstance(payload, Mapping):
        return None
    data = _nested_mapping(payload.get("data"))
    body = data if data else payload
    context_doc = _nested_mapping(body.get("context") or payload.get("context"))
    raw_context_scope = context_doc.get("scope")
    raw_body_scope = body.get("scope")
    scope_doc = _nested_mapping(
        raw_context_scope
        if isinstance(raw_context_scope, Mapping) and raw_context_scope
        else (raw_body_scope if isinstance(raw_body_scope, Mapping) else {})
    )
    user_doc = _nested_mapping(context_doc.get("user"))
    role_doc = _nested_mapping(context_doc.get("role"))

    if bool(body.get("is_sticker") or payload.get("is_sticker")):
        return None

    status = clean_text(body.get("caption_status") or payload.get("caption_status"), 32).lower()
    if status not in _READY_CAPTION_STATUSES:
        return None

    raw_caption = _clean_image_caption_candidate(
        body.get("caption") or payload.get("caption"),
        max_chars=400,
    )
    if not raw_caption:
        return None
    caption = redact_sensitive_text(raw_caption)

    sha256 = clean_text(
        body.get("sha256") or body.get("content_sha256") or payload.get("sha256") or payload.get("content_sha256"),
        128,
    ).lower()
    dhash64 = clean_text(body.get("dhash64") or payload.get("dhash64"), 32).lower()
    thumb_path = clean_text(body.get("thumb_path") or payload.get("thumb_path"), 512)
    raw_bytes = _decode_local_image_source(thumb_path) if thumb_path else None
    if raw_bytes:
        if not sha256:
            sha256 = compute_sha256_hex(raw_bytes)
        if not dhash64:
            dhash64 = compute_dhash64(raw_bytes) or ""
    if not sha256 and not dhash64:
        return None

    raw_scope_val = body.get("scope") if isinstance(body.get("scope"), str) else ""
    scope_key = clean_text(body.get("scope_key") or payload.get("scope_key"), 200)
    scope = clean_text(
        raw_scope_val or scope_doc.get("kind") or scope_doc.get("scope") or payload.get("scope"),
        32,
    ).lower()
    session_id = clean_text(
        body.get("session_id") or scope_doc.get("session_id") or payload.get("session_id"),
        200,
    )
    group_id = clean_text(
        body.get("group_id")
        or (scope_doc.get("native_scope_id") or scope_doc.get("target_id") if scope == "group" else "")
        or payload.get("group_id"),
        120,
    )
    if not group_id and scope_key.startswith("group:") and len(scope_key) > 6:
        group_id = clean_text(scope_key.split(":", 1)[1], 120)
        if not scope:
            scope = "group"
    user_id = clean_text(
        body.get("user_id")
        or user_doc.get("id")
        or (scope_doc.get("native_scope_id") or scope_doc.get("target_id") if scope == "private" else "")
        or payload.get("user_id"),
        120,
    )
    owner_bot_id = clean_text(
        body.get("owner_bot_id")
        or body.get("account_id")
        or body.get("bot_id")
        or scope_doc.get("account_id")
        or scope_doc.get("bot_id")
        or payload.get("owner_bot_id")
        or payload.get("bot_id"),
        120,
    )
    persona_id = clean_text(
        body.get("persona_id")
        or scope_doc.get("persona_id")
        or role_doc.get("persona_id")
        or context_doc.get("persona_id")
        or payload.get("persona_id"),
        120,
    )
    platform = clean_text(
        body.get("platform") or scope_doc.get("platform") or payload.get("platform"),
        80,
    )
    memory_id = clean_text(body.get("memory_id") or payload.get("memory_id"), 120)
    visibility = clean_text(body.get("visibility") or payload.get("visibility"), 32).lower()

    if not scope:
        scope = "group" if group_id else ("private" if (session_id or user_id) else "")
    if scope not in {"private", "group"}:
        return None
    if scope == "group" and not group_id:
        return None
    if scope == "private" and not (session_id or user_id):
        return None
    if not session_id:
        session_id = f"{platform or 'companion'}:{'GroupMessage' if scope == 'group' else 'FriendMessage'}:{group_id or user_id}"
    if visibility not in {"group_public", "private_pair"}:
        visibility = "group_public" if scope == "group" else "private_pair"
    if scope == "group":
        visibility = "group_public"

    return {
        "sha256": sha256,
        "dhash64": dhash64,
        "caption": caption,
        "scope": scope,
        "session_id": session_id,
        "group_id": group_id if scope == "group" else "",
        "user_id": user_id,
        "owner_bot_id": owner_bot_id,
        "persona_id": persona_id,
        "platform": platform,
        "visibility": visibility,
        "memory_id": memory_id,
        "image_bytes": raw_bytes or b"",
    }


async def ingest_companion_vision_caption_ready(
    store: Any,
    payload: Any,
    *,
    service: Any = None,
    schedule_embedding: bool = True,
) -> dict[str, Any] | None:
    """Persist a CEP v2 ``vision.caption.ready`` event strictly inside its ScopeEnvelope."""
    if store is None or not callable(getattr(store, "upsert_image_asset", None)):
        return None
    parsed = await asyncio.to_thread(_extract_caption_ready_fields, payload)
    if parsed is None:
        return None

    ctx = SessionContext(
        session_id=parsed["session_id"],
        scope=parsed["scope"],
        platform=parsed["platform"],
        user_id=parsed["user_id"],
        group_id=parsed["group_id"],
        bot_id=parsed["owner_bot_id"],
        persona_id=parsed["persona_id"],
    )
    env = ScopeEnvelope.from_context(ctx)
    if env.has_attribution_conflict:
        return None

    embedding: list[float] | None = None
    emb_space = ""
    if service is not None:
        space_fn = getattr(service, "_visual_embedding_space", None)
        if callable(space_fn):
            try:
                emb_space = str(space_fn() or "")
            except Exception:
                emb_space = ""
        lookup_fn = getattr(service, "_lookup_cached_text_embedding", None)
        if callable(lookup_fn):
            try:
                cached = lookup_fn(parsed["caption"])
                if cached:
                    embedding = list(cached)
            except Exception:
                embedding = None

    rec = await record_image_observation(
        store,
        image_bytes=parsed["image_bytes"],
        content_sha256=parsed["sha256"],
        dhash64=parsed["dhash64"],
        ctx=ctx,
        caption=parsed["caption"],
        memory_id=parsed["memory_id"],
        embedding=embedding,
        embedding_space=emb_space,
        visibility=parsed["visibility"],
    )
    if (
        rec
        and service is not None
        and schedule_embedding
        and embedding is None
        and (not rec.get("has_embedding") or rec.get("caption_changed"))
    ):
        sched_fn = getattr(service, "_schedule_image_asset_embedding", None)
        effective_caption = clean_text(rec.get("caption"), 400)
        if callable(sched_fn) and effective_caption and rec.get("id"):
            try:
                sched_fn(ctx, asset_id=str(rec["id"]), caption=effective_caption)
            except Exception:
                pass
    return rec


async def sync_companion_v2_hash_only_observations(
    service: Any,
    ctx: SessionContext,
    *,
    event: Any = None,
    req: Any = None,
    already_saved_shas: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Record Companion V2 observations whose bytes were absent locally (sha256/dhash64 + caption)."""
    store = getattr(service, "store", None)
    if store is None:
        return []
    obs_list = extract_companion_v2_image_observations(
        event=event,
        req=req,
        max_images=4,
        include_stickers=False,
        load_local_bytes=False,
    )
    if not obs_list:
        return []
    saved: list[dict[str, Any]] = []
    space_fn = getattr(service, "_visual_embedding_space", None)
    emb_space = str(space_fn() or "") if callable(space_fn) else ""
    lookup_fn = getattr(service, "_lookup_cached_text_embedding", None)
    sched_fn = getattr(service, "_schedule_image_asset_embedding", None)
    for obs in obs_list:
        if obs.sha256 and obs.sha256 in already_saved_shas:
            continue
        if not obs.sha256 and not obs.dhash64:
            continue
        cached_vec = None
        if obs.caption and callable(lookup_fn):
            try:
                cached_vec = lookup_fn(obs.caption) or None
            except Exception:
                cached_vec = None
        try:
            rec = await record_image_observation(
                store,
                image_bytes=b"",
                content_sha256=obs.sha256,
                dhash64=obs.dhash64,
                ctx=ctx,
                caption=obs.caption,
                embedding=cached_vec,
                embedding_space=emb_space,
            )
            if rec:
                saved.append(rec)
                eff_cap = clean_text(rec.get("caption"), 400)
                if eff_cap and cached_vec is None and callable(sched_fn) and (not rec.get("has_embedding") or rec.get("caption_changed")):
                    sched_fn(ctx, asset_id=str(rec.get("id") or ""), caption=eff_cap)
        except Exception as exc:
            logger.debug("[MemoryCompanion] Companion V2 视觉摘要同步跳过: %s", exc)
    return saved


def _discover_extension_bus(linkage: Any) -> Any | None:
    """Locate a CEP v2 extension bus exposing subscribe/on without assuming a specific class."""
    candidates: list[Any] = []
    registry = getattr(linkage, "_registry", None)
    plugin = getattr(linkage, "plugin", None)
    context = getattr(plugin, "context", None) if plugin is not None else None
    for host in (registry, context):
        if host is None:
            continue
        for attr in ("extension_bus", "_private_companion_extension_bus", "event_bus", "bus"):
            bus = getattr(host, attr, None)
            if bus is not None:
                candidates.append(bus)
    if context is not None and callable(getattr(context, "get_all_stars", None)):
        try:
            for star in context.get_all_stars() or ():
                star_obj = getattr(star, "star_cls", None) or star
                for attr in ("extension_bus", "extension_api"):
                    obj = getattr(star_obj, attr, None)
                    if obj is not None:
                        bus = getattr(obj, "extension_bus", None) or obj
                        candidates.append(bus)
        except Exception:
            pass
    for bus in candidates:
        if (
            callable(getattr(bus, "subscribe_event", None))
            or callable(getattr(bus, "subscribe", None))
            or callable(getattr(bus, "on", None))
        ):
            return bus
    return None


def attach_companion_vision_listener(linkage: Any) -> bool:
    """Subscribe to CEP v2 ``vision.caption.ready`` events when an extension bus is present."""
    if getattr(linkage, _VISION_SUB_ATTR, None) is not None:
        return True
    bus = _discover_extension_bus(linkage)
    if bus is None:
        return False

    async def _on_caption_ready(payload: Any) -> None:
        service = getattr(linkage, "_service", None)
        store = getattr(service, "store", None) if service is not None else None
        if store is None:
            return
        try:
            await ingest_companion_vision_caption_ready(store, payload, service=service)
        except Exception as exc:
            logger.debug("[MemoryCompanion] vision.caption.ready 处理跳过: %s", exc)

    subscribe_event_fn = getattr(bus, "subscribe_event", None)
    subscribe_fn = subscribe_event_fn or getattr(bus, "subscribe", None) or getattr(bus, "on", None)
    if not callable(subscribe_fn):
        return False
    try:
        if callable(subscribe_event_fn):
            try:
                token = subscribe_event_fn(
                    COMPANION_VISION_CAPTION_READY_EVENT,
                    _on_caption_ready,
                    subscriber_id="memory_companion.vision",
                )
            except TypeError:
                token = subscribe_event_fn(COMPANION_VISION_CAPTION_READY_EVENT, _on_caption_ready)
        else:
            token = subscribe_fn(COMPANION_VISION_CAPTION_READY_EVENT, _on_caption_ready)
        if inspect.isawaitable(token):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(token)
            except RuntimeError:
                pass
            token = None
        setattr(linkage, _VISION_SUB_ATTR, (bus, token, _on_caption_ready))
        return True
    except Exception as exc:
        logger.debug("[MemoryCompanion] vision.caption.ready 订阅跳过: %s", exc)
        return False


def detach_companion_vision_listener(linkage: Any) -> None:
    """Cleanly unsubscribe the CEP v2 ``vision.caption.ready`` listener on shutdown."""
    state = getattr(linkage, _VISION_SUB_ATTR, None)
    setattr(linkage, _VISION_SUB_ATTR, None)
    if not state:
        return
    bus, token, callback = state
    try:
        if callable(token):
            token()
            return
        unsub = (
            getattr(bus, "unsubscribe_event", None)
            or getattr(bus, "unsubscribe", None)
            or getattr(bus, "off", None)
        )
        if callable(unsub):
            if token is not None:
                try:
                    unsub(token)
                    return
                except TypeError:
                    pass
            unsub(COMPANION_VISION_CAPTION_READY_EVENT, callback)
    except Exception as exc:
        logger.debug("[MemoryCompanion] vision.caption.ready 注销跳过: %s", exc)
