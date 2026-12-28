"""Validate map extension authority against the live PC registration, never the UMO tail alone."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from .models import json_dumps

_MAP = "astrbot_plugin_map_companion"
_PC = "astrbot_plugin_private_companion"
_PROOF = ("extension_id", "authorization_version", "account_id", "window_id")
_TARGET = ("platform", "persona_id", "role_id", "session_id", "owner_bot_id", "user_id")
_FORBIDDEN_SESSION_PREFIXES = frozenset(
    {"", "map", "map_companion", "private_companion", "private_companion_v2", "external", "cron"}
)
_GROUP_SESSION_MARKERS = (
    "group",
    "guild",
    "channel",
    "room",
    "broadcast",
    "topic",
    "public",
)


def _is_valid_private_session_id(session_id: str, platform: str) -> bool:
    """Platform-agnostic private session check (OneBot/Telegram/WeChat/WebChat/mobile).

    Rejects synthetic namespaces, empty segments, and any group/guild/channel/room
    session identifier while allowing valid multi-instance AstrBot UMOs
    (``<platform_id>:<MessageType>:<target>``) and direct-session formats across
    platforms. Live authorization against private_companion still validates exact
    window ownership in ``active()``.
    """
    sid = session_id.strip()
    plat = platform.strip().casefold()
    if not sid or not plat or plat in _FORBIDDEN_SESSION_PREFIXES:
        return False
    if ":" in sid:
        parts = sid.split(":")
        head = parts[0].strip().casefold()
        if not head or head in _FORBIDDEN_SESSION_PREFIXES:
            return False
        if len(parts) >= 3:
            kind = parts[1].strip().casefold()
            target = ":".join(parts[2:]).strip()
            if not kind or not target:
                return False
            if any(marker in kind for marker in _GROUP_SESSION_MARKERS):
                return False
            return True
        tail = parts[1].strip()
        tail_cf = tail.casefold()
        if not tail or any(
            tail_cf.startswith(f"{marker}_") or tail_cf.startswith(f"{marker}-")
            for marker in _GROUP_SESSION_MARKERS
        ):
            return False
        return True
    sid_cf = sid.casefold()
    if sid_cf in _FORBIDDEN_SESSION_PREFIXES:
        return False
    if any(
        sid_cf.startswith(f"{marker}_") or sid_cf.startswith(f"{marker}-")
        for marker in _GROUP_SESSION_MARKERS
    ):
        return False
    return True


@dataclass(frozen=True, slots=True)
class MapAuthority:
    context: Any = field(repr=False)
    payload: dict[str, str] = field(repr=False)
    window_key: str

    @classmethod
    def bind(cls, plugin, proof, identity, source_plugin=_MAP):
        if proof is None:
            return None
        payload = {}
        if (
            isinstance(proof, Mapping)
            and set(proof) == set(_PROOF)
            and proof.get("extension_id") == source_plugin == _MAP
            and identity.get("scope") == "private"
            and not identity.get("group_id")
        ):
            payload = {**proof, **{k: identity.get(k) for k in _TARGET}}
            if any(
                not isinstance(v, str) or not v.strip() or len(v) > 256
                for v in payload.values()
            ) or not _is_valid_private_session_id(
                payload["session_id"], payload["platform"]
            ):
                payload = {}
        key = (
            sha256(
                json_dumps([payload["account_id"], payload["window_id"]]).encode()
            ).hexdigest()
            if payload
            else ""
        )
        return cls(getattr(plugin, "context", None), payload, key)

    def active(self) -> bool:
        if not self.payload:
            return False
        try:
            metadata = self.context.get_registered_star(_PC)
            if getattr(metadata, "activated", True) is not True:
                return False
            check = metadata.star_cls.extension_api.authorize_extension_memory_target
            return check(dict(self.payload)) is True
        except (
            AttributeError,
            LookupError,
            RuntimeError,
            TypeError,
            ValueError,
            PermissionError,
        ):
            return False

    @staticmethod
    def matches(meta: Mapping[str, Any], authority: MapAuthority | None) -> bool:
        bound = meta.get("map_window_key")
        return not bound or bool(
            authority and authority.window_key and bound == authority.window_key
        )
