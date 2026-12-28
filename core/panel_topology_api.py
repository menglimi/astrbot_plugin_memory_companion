"""Memory Topology WebUI short-term cross-window status & dual-plugin diagnostics helper.

Provides a lightweight, zero-AstrBot-dependency snapshot for ``/acl/matrix`` so the
Memory Topology view can present unified Long-Term + Short-Term dual-track status,
one-click scene presets, configurable trusted-group privacy guardrails, and clear
dual-plugin role boundaries alongside ``private_companion`` v2.
"""

from __future__ import annotations

from typing import Any

from .cross_window_bridge import (
    DEFAULT_CROSS_WINDOW_GROUP_TO_GROUP_ENABLED,
    DEFAULT_CROSS_WINDOW_RECENT_EVENT_LIMIT,
    DEFAULT_CROSS_WINDOW_RECENT_MINUTES,
    TRUSTED_GROUP_PRIVATE_MODES,
    resolve_trusted_group_private_config,
)

_DEFAULT_RECENT_MINUTES = DEFAULT_CROSS_WINDOW_RECENT_MINUTES
_DEFAULT_RECENT_EVENT_LIMIT = DEFAULT_CROSS_WINDOW_RECENT_EVENT_LIMIT


def _cfg_bool(cfg: Any, key: str, default: bool) -> bool:
    if cfg is None:
        return default
    fn = getattr(cfg, "bool", None)
    if callable(fn):
        try:
            return bool(fn(key, default))
        except Exception:
            return default
    return default


def _cfg_int(cfg: Any, key: str, default: int, low: int, high: int) -> int:
    if cfg is None:
        return default
    fn = getattr(cfg, "int", None)
    if callable(fn):
        try:
            return max(low, min(high, int(fn(key, default))))
        except Exception:
            return default
    return default


def build_short_term_topology_snapshot(plugin: Any) -> dict[str, Any]:
    """Build the ``short_term_context`` payload embedded in ``/acl/matrix``."""
    service = getattr(plugin, "service", None)
    cfg = getattr(service, "config", None)

    recent_enabled = _cfg_bool(cfg, "conversation_memory.cross_window_recent_continuity_enabled", True)
    recent_minutes = _cfg_int(cfg, "conversation_memory.cross_window_recent_minutes", _DEFAULT_RECENT_MINUTES, 0, 1440)
    recent_limit = _cfg_int(cfg, "conversation_memory.cross_window_recent_event_limit", _DEFAULT_RECENT_EVENT_LIMIT, 1, 64)
    g2p_enabled = _cfg_bool(cfg, "conversation_memory.cross_window_group_to_private_enabled", True)
    g2g_enabled = _cfg_bool(
        cfg,
        "conversation_memory.cross_window_group_to_group_enabled",
        DEFAULT_CROSS_WINDOW_GROUP_TO_GROUP_ENABLED,
    )

    trusted_cfg = resolve_trusted_group_private_config(cfg)
    trusted_mode = str(trusted_cfg.get("mode") or "off").strip().lower()
    if trusted_mode not in TRUSTED_GROUP_PRIVATE_MODES:
        trusted_mode = "off"

    linkage = getattr(plugin, "companion_linkage", None) or getattr(service, "_companion_linkage", None)
    linkage_status: dict[str, Any] = {}
    status_fn = getattr(linkage, "status", None)
    if callable(status_fn):
        try:
            raw_status = status_fn()
            if isinstance(raw_status, dict):
                linkage_status = raw_status
        except Exception:
            linkage_status = {}

    v2_linked = bool(linkage_status.get("registered"))
    v2_handles_memory = bool(linkage_status.get("handles_model_memory"))
    bridge_enabled = _cfg_bool(cfg, "private_companion_bridge.enabled", True)
    dedup_enabled = bridge_enabled and _cfg_bool(cfg, "private_companion_bridge.dedupe_prompt_context", True)

    return {
        "cross_window_recent_continuity_enabled": recent_enabled,
        "cross_window_recent_minutes": recent_minutes,
        "cross_window_recent_event_limit": recent_limit,
        "cross_window_group_to_private_enabled": g2p_enabled,
        "cross_window_group_to_group_enabled": g2g_enabled,
        "trusted_group_recent_private_mode": trusted_mode,
        "trusted_group_recent_private_owner_only": bool(trusted_cfg.get("owner_only", True)),
        "trusted_group_recent_private_redact": bool(trusted_cfg.get("redact", True)),
        "config_module": "conversation_memory_advanced",
        "companion_v2_linked": v2_linked,
        "companion_v2_handles_model_memory": v2_handles_memory,
        "companion_v2_dedup_enabled": dedup_enabled,
        "companion_v2_dedup_strategy": "coverage_negotiated" if (v2_linked and dedup_enabled) else "standalone",
        "roles": {
            "companion": "我会永远陪着你 · 负责陪伴在场感、关系推进与多窗关系信号",
            "memory": "我会牢牢记住你 · 负责长期记忆沉淀 + 近窗跨窗口短期上下文衔接（按覆盖度协商去重）",
        },
    }


__all__ = ["build_short_term_topology_snapshot"]
