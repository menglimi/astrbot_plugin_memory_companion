"""CEP v2.5 declarative ``laya_center`` contribution hook.

When host ``private_companion`` exposes CEP v2.5 ``api.register_contribution``
(checked strictly via ``hasattr`` / ``callable``), declaratively registers
``memory_companion``'s 8 Laya/JEV/gate decision switches into
``slot="laya_center"``. On older CEP v2 hosts without ``register_contribution``,
this is a 100% graceful zero-error no-op.
"""

from __future__ import annotations

from collections.abc import Mapping
import inspect
from typing import Any

from .astrbot_compat import logger
from .recall_gate import build_laya_gate_status_snapshot

CONTRIBUTION_EXTENSION_ID = "astrbot_plugin_memory_companion"
CONTRIBUTION_PLUGIN_ID = "astrbot_plugin_memory_companion"
COMPANION_HOST_PLUGIN_ID = "astrbot_plugin_private_companion"
CONTRIBUTION_SECTION_ID = "laya_gates"
CONTRIBUTION_ID = f"{CONTRIBUTION_EXTENSION_ID}.{CONTRIBUTION_SECTION_ID}"
CONTRIBUTION_SLOT = "laya_center"

LAYA_SWITCH_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "recall_gate_mode",
        "config_key": "recall_gate.mode",
        "type": "enum",
        "label": "短寒暄智能跳检模式",
        "description": "控制短寒暄是否由 Laya/本地规则跳过重型长期记忆检索",
        "options": (
            {"value": "auto", "label": "智能自动（推荐）"},
            {"value": "laya_only", "label": "始终由语义模型判断"},
            {"value": "rules_only", "label": "仅用本机快速规则"},
            {"value": "off", "label": "关闭（每次都完整检索）"},
        ),
        "default": "auto",
        "readonly": True,
    },
    {
        "key": "recall_gate_timeout_seconds",
        "config_key": "recall_gate.timeout_seconds",
        "type": "number",
        "label": "语义召回门控超时",
        "description": "Laya 召回门控单次判定等待上限（0.3–5.0 秒）",
        "min": 0.3,
        "max": 5.0,
        "step": 0.1,
        "unit": "秒",
        "default": 1.2,
        "readonly": True,
    },
    {
        "key": "write_gate_engine",
        "config_key": "memory_capture.write_gate_engine",
        "type": "enum",
        "label": "写入与伤痕智能门控引擎",
        "description": "决定新对话记忆写入前的价值筛选引擎",
        "options": (
            {"value": "auto_jev", "label": "智能自动（auto_jev · 推荐）"},
            {"value": "rules_only", "label": "仅本地规则（rules_only）"},
        ),
        "default": "auto_jev",
        "readonly": True,
    },
    {
        "key": "write_gate_async_timeout_seconds",
        "config_key": "memory_capture.write_gate_async_timeout_seconds",
        "type": "number",
        "label": "后台摘要质量检查等待上限",
        "description": "后台检查记忆摘要质量与写门控的最长等待时间（1.0–15.0 秒）",
        "min": 1.0,
        "max": 15.0,
        "step": 0.5,
        "unit": "秒",
        "default": 4.5,
        "readonly": True,
    },
    {
        "key": "enable_p5_b1_recall_gate",
        "config_key": "private_companion_bridge.enable_p5_b1_recall_gate",
        "type": "bool",
        "label": "联动记忆读取强校验（高级）",
        "description": "开启后普通记忆注入与主动检索要求附带本轮一次性联动凭证",
        "default": False,
        "readonly": True,
    },
    {
        "key": "enable_p5_b1_bridge_gate",
        "config_key": "private_companion_bridge.enable_p5_b1_bridge_gate",
        "type": "bool",
        "label": "跨插件接口调用强校验（高级）",
        "description": "开启后跨插件桥接搜索与读取需提供本轮一次性联动凭证",
        "default": False,
        "readonly": True,
    },
    {
        "key": "summary_worthiness_gate_enabled",
        "config_key": "memory_summary.worthiness_gate_enabled",
        "type": "bool",
        "label": "启用总结前价值门控",
        "description": "在总结前过滤纯寒暄无信息量批次，节省总结模型开销",
        "default": True,
        "readonly": True,
    },
    {
        "key": "temporal_llm_fallback_enabled",
        "config_key": "retrieval.temporal_llm_fallback_enabled",
        "type": "bool",
        "label": "启用时间表达 LLM 兜底解析",
        "description": "规则无法解析的复杂时间表达交由轻量模型兜底解析",
        "default": False,
        "readonly": True,
    },
)


def build_cep_v25_laya_fields() -> list[dict[str, Any]]:
    """Build CEP v2.5 ``ContributionFieldSpec``-compatible field descriptors (8 switches)."""
    fields: list[dict[str, Any]] = []
    for spec in LAYA_SWITCH_SPECS:
        item = {k: v for k, v in spec.items() if k != "config_key"}
        if "options" in item:
            item["options"] = [dict(opt) for opt in item["options"]]
        fields.append(item)
    return fields


def _read_config_key(config: Any, dotted_key: str, default: Any) -> Any:
    if config is None or not dotted_key:
        return default
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            val = getter(dotted_key, None)
            if val is not None:
                return val
        except Exception:
            pass
    raw = getattr(config, "raw", config)
    if isinstance(raw, Mapping):
        cur: Any = raw
        for part in dotted_key.split("."):
            if isinstance(cur, Mapping) and part in cur:
                cur = cur[part]
            else:
                return default
        return default if cur is None else cur
    return default


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off", ""}:
            return False
    return bool(default)


def _resolve_laya_switch_values(
    config: Any,
    snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for spec in LAYA_SWITCH_SPECS:
        key = spec["key"]
        raw_val = (
            snapshot.get(key)
            if (key in snapshot and snapshot.get(key) is not None)
            else _read_config_key(config, spec["config_key"], spec["default"])
        )
        if spec["type"] == "bool":
            values[key] = _coerce_bool(raw_val, bool(spec["default"]))
        elif spec["type"] == "number":
            try:
                values[key] = round(float(raw_val), 3)
            except (TypeError, ValueError):
                values[key] = spec["default"]
        else:
            values[key] = str(raw_val) if raw_val is not None else spec["default"]
    return values


def build_laya_center_contribution_payload(
    config: Any,
    *,
    context: Any = None,
    write_gates: Any = None,
) -> dict[str, Any]:
    """Build declarative CEP v2.5 payload describing all 8 Laya/JEV switches."""
    snapshot = build_laya_gate_status_snapshot(config, context=context, write_gates=write_gates)
    values = _resolve_laya_switch_values(config, snapshot)
    switches: list[dict[str, Any]] = []
    for spec in LAYA_SWITCH_SPECS:
        sid = spec["key"]
        entry: dict[str, Any] = {
            "id": sid,
            "key": sid,
            "config_key": spec["config_key"],
            "label_zh": spec["label"],
            "value_type": spec["type"],
            "value": values.get(sid),
        }
        if "options" in spec:
            entry["options"] = [opt["value"] for opt in spec["options"]]
        switches.append(entry)

    return {
        "extension_id": CONTRIBUTION_EXTENSION_ID,
        "section_id": CONTRIBUTION_SECTION_ID,
        "contribution_id": CONTRIBUTION_ID,
        "slot": CONTRIBUTION_SLOT,
        "plugin": CONTRIBUTION_PLUGIN_ID,
        "title_zh": "记忆伴侣 · Laya / JEV 决策门控",
        "switch_count": len(switches),
        "switches": switches,
        "fields": build_cep_v25_laya_fields(),
        "values": values,
        "snapshot": snapshot,
    }


def _is_target_companion_host_star(star: Any) -> bool:
    """Return True iff ``star`` is an activated ``astrbot_plugin_private_companion`` star."""
    if not getattr(star, "activated", False):
        return False
    root_dir = str(getattr(star, "root_dir_name", "") or "").strip()
    if root_dir == COMPANION_HOST_PLUGIN_ID:
        return True
    star_name = str(getattr(star, "name", "") or "").strip()
    if star_name == COMPANION_HOST_PLUGIN_ID:
        return True
    if root_dir or star_name:
        return False
    module_path = str(getattr(star, "module_path", "") or "").strip()
    if module_path:
        return COMPANION_HOST_PLUGIN_ID in module_path
    star_obj = getattr(star, "star_cls", None) or star
    module_name = str(getattr(star_obj, "__module__", "") or "").strip()
    return COMPANION_HOST_PLUGIN_ID in module_name


def _discover_cep_v25_host(linkage: Any) -> Any | None:
    """Locate a CEP v2.5 host API exposing ``register_contribution``."""
    direct_api = getattr(linkage, "_cep_v25_host_api", None)
    if callable(getattr(direct_api, "register_contribution", None)):
        return direct_api
    registry = getattr(linkage, "_registry", None)
    if callable(getattr(registry, "register_contribution", None)):
        return registry
    plugin = getattr(linkage, "plugin", None)
    context = getattr(plugin, "context", None) if plugin is not None else None
    if context is not None:
        for attr in ("private_companion_extension_api", "extension_api"):
            cand = getattr(context, attr, None)
            if callable(getattr(cand, "register_contribution", None)):
                return cand
        get_stars = getattr(context, "get_all_stars", None)
        if callable(get_stars):
            try:
                for star in get_stars() or ():
                    if not _is_target_companion_host_star(star):
                        continue
                    star_obj = getattr(star, "star_cls", None) or star
                    ext_api = getattr(star_obj, "extension_api", None)
                    if callable(getattr(ext_api, "register_contribution", None)):
                        return ext_api
            except Exception:
                pass
    return None


def _filter_supported_kwargs(fn: Any, offered: Mapping[str, Any]) -> dict[str, Any]:
    """Filter keyword arguments to those accepted by ``fn``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(offered)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return dict(offered)
    allowed = {
        name
        for name, p in sig.parameters.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in offered.items() if k in allowed}


def register_laya_center_contribution(
    host_api: Any,
    *,
    config: Any,
    context: Any = None,
    write_gates: Any = None,
    plugin: Any = None,
    plugin_id: str = CONTRIBUTION_PLUGIN_ID,
    extension_token: str = "",
) -> Any:
    """Register the 8 Laya/JEV switches into ``slot='laya_center'`` if CEP v2.5 is present.

    Returns the registration result/handle when registered, or ``None`` silently
    on older CEP v2 hosts that do not expose ``register_contribution``.
    """
    if host_api is None or not hasattr(host_api, "register_contribution"):
        return None
    reg_fn = getattr(host_api, "register_contribution", None)
    if not callable(reg_fn):
        return None

    def _get_values() -> dict[str, Any]:
        snap = build_laya_gate_status_snapshot(config, context=context, write_gates=write_gates)
        return _resolve_laya_switch_values(config, snap)

    fields = build_cep_v25_laya_fields()
    offered: dict[str, Any] = {
        "slot": CONTRIBUTION_SLOT,
        "section_id": CONTRIBUTION_SECTION_ID,
        "title": "记忆伴侣 · Laya / JEV 决策门控",
        "description": "来自「我会牢牢记住你」的 8 项 Laya / JEV / 联动门控状态",
        "fields": fields,
        "get_values": _get_values,
        "display_name": "我会牢牢记住你",
        "laya_heads": ("recall_gate", "write_gate", "worthiness_gate"),
    }
    if extension_token:
        offered["extension_token"] = str(extension_token)
    if plugin is not None:
        offered["plugin"] = plugin
        offered["plugin_id"] = str(plugin_id or CONTRIBUTION_PLUGIN_ID)
    try:
        try:
            # Primary: exact CEP v2.5 IntegrationRegistry.register_contribution signature
            call_kwargs = _filter_supported_kwargs(reg_fn, offered)
            handle = reg_fn(CONTRIBUTION_EXTENSION_ID, **call_kwargs)
        except TypeError:
            payload = build_laya_center_contribution_payload(
                config, context=context, write_gates=write_gates
            )
            handle = reg_fn(slot=CONTRIBUTION_SLOT, payload=payload)
        if isinstance(handle, Mapping) and handle.get("ok") is False:
            logger.debug(
                "[MemoryCompanion] CEP v2.5 laya_center 贡献被宿主拒绝: %s",
                handle.get("error") or handle.get("reason") or "rejected",
            )
            return None
        logger.info(
            "[MemoryCompanion] 已向 CEP v2.5 slot=%s 注册 %d 项 Laya 决策开关",
            CONTRIBUTION_SLOT,
            len(LAYA_SWITCH_SPECS),
        )
        return handle if handle is not None else CONTRIBUTION_ID
    except Exception as exc:
        logger.debug("[MemoryCompanion] CEP v2.5 laya_center 贡献注册跳过: %s", exc)
        return None


def on_companion_cep_ready(
    api: Any,
    *,
    config: Any = None,
    context: Any = None,
    write_gates: Any = None,
    plugin: Any = None,
    service: Any = None,
    linkage: Any = None,
    plugin_id: str = CONTRIBUTION_PLUGIN_ID,
    extension_token: str = "",
) -> Any:
    """Host-agnostic CEP v2.5 readiness entry point for AstrBot and standalone hosts.

    Allows a host or standalone Companion daemon to hand ``api`` directly without
    scanning ``context.get_all_stars()``.
    """
    if api is None:
        return None
    resolved_service = service if service is not None else (getattr(linkage, "_service", None) if linkage is not None else None)
    resolved_plugin = plugin if plugin is not None else (getattr(linkage, "plugin", None) if linkage is not None else None)
    resolved_config = config if config is not None else getattr(resolved_service, "config", None)
    resolved_write_gates = write_gates if write_gates is not None else getattr(resolved_service, "write_gates", None)
    resolved_context = (
        context
        if context is not None
        else (getattr(resolved_plugin, "context", None) if resolved_plugin is not None else None)
    )
    if linkage is not None:
        prev_host = getattr(linkage, "_cep_laya_contribution_host", None)
        prev_handle = getattr(linkage, "_cep_laya_contribution_handle", None)
        prev_token = str(getattr(linkage, "_cep_laya_contribution_token", "") or "")
        prev_plugin_id = str(getattr(linkage, "_cep_laya_contribution_plugin_id", "") or CONTRIBUTION_PLUGIN_ID)
        if prev_host is not None and prev_host is not api and prev_handle is not None:
            unregister_laya_center_contribution(
                prev_host,
                prev_handle,
                plugin=resolved_plugin,
                plugin_id=prev_plugin_id,
                extension_token=prev_token or extension_token,
            )
        linkage._cep_v25_host_api = api
    handle = register_laya_center_contribution(
        api,
        config=resolved_config,
        context=resolved_context,
        write_gates=resolved_write_gates,
        plugin=resolved_plugin,
        plugin_id=plugin_id,
        extension_token=extension_token,
    )
    if linkage is not None:
        linkage._cep_laya_contribution_host = api if handle is not None else None
        linkage._cep_laya_contribution_handle = handle
        linkage._cep_laya_contribution_token = str(extension_token or "") if handle is not None else ""
        linkage._cep_laya_contribution_plugin_id = (
            str(plugin_id or CONTRIBUTION_PLUGIN_ID) if handle is not None else CONTRIBUTION_PLUGIN_ID
        )
    return handle


def attach_companion_laya_contribution(linkage: Any) -> Any:
    """Attach CEP v2.5 ``laya_center`` contribution to a ``CompanionMemoryLinkage`` instance."""
    host_api = _discover_cep_v25_host(linkage)
    if host_api is None:
        linkage._cep_laya_contribution_host = None
        linkage._cep_laya_contribution_handle = None
        linkage._cep_laya_contribution_token = ""
        linkage._cep_laya_contribution_plugin_id = CONTRIBUTION_PLUGIN_ID
        return None
    return on_companion_cep_ready(host_api, linkage=linkage)


def detach_companion_laya_contribution(linkage: Any) -> None:
    """Detach any registered CEP v2.5 ``laya_center`` contribution safely."""
    handle = getattr(linkage, "_cep_laya_contribution_handle", None)
    host_api = (
        getattr(linkage, "_cep_laya_contribution_host", None)
        or getattr(linkage, "_cep_v25_host_api", None)
        or getattr(linkage, "_registry", None)
    )
    plugin = getattr(linkage, "plugin", None)
    saved_token = str(getattr(linkage, "_cep_laya_contribution_token", "") or "")
    saved_plugin_id = str(getattr(linkage, "_cep_laya_contribution_plugin_id", "") or CONTRIBUTION_PLUGIN_ID)
    linkage._cep_laya_contribution_handle = None
    linkage._cep_laya_contribution_host = None
    linkage._cep_laya_contribution_token = ""
    linkage._cep_laya_contribution_plugin_id = CONTRIBUTION_PLUGIN_ID
    linkage._cep_v25_host_api = None
    unregister_laya_center_contribution(
        host_api,
        handle,
        plugin=plugin,
        plugin_id=saved_plugin_id,
        extension_token=saved_token,
    )


def _is_unregister_rejected(result: Any) -> bool:
    if result is False:
        return True
    if isinstance(result, Mapping) and result.get("ok") is False:
        return True
    return False


def unregister_laya_center_contribution(
    host_api: Any,
    handle: Any,
    *,
    plugin: Any = None,
    plugin_id: str = CONTRIBUTION_PLUGIN_ID,
    extension_token: str = "",
) -> bool:
    """Gracefully unregister the CEP v2.5 contribution with ``unregister_extension`` fallback."""
    if host_api is None or handle is None:
        return False
    auth_offered: dict[str, Any] = {}
    if extension_token:
        auth_offered["extension_token"] = str(extension_token)
    if plugin is not None:
        auth_offered["plugin"] = plugin
        auth_offered["plugin_id"] = str(plugin_id or CONTRIBUTION_PLUGIN_ID)

    unreg = getattr(host_api, "unregister_contribution", None)
    if callable(unreg):
        token = (
            handle.get("contribution_id")
            if isinstance(handle, Mapping) and handle.get("contribution_id")
            else handle
        )
        try:
            call_kwargs = _filter_supported_kwargs(unreg, auth_offered)
            res = unreg(token, **call_kwargs)
            if not _is_unregister_rejected(res):
                return True
        except Exception:
            pass
        try:
            named_kwargs = _filter_supported_kwargs(
                unreg,
                {
                    "slot": CONTRIBUTION_SLOT,
                    "section_id": CONTRIBUTION_SECTION_ID,
                    **auth_offered,
                },
            )
            res = unreg(CONTRIBUTION_EXTENSION_ID, **named_kwargs)
            if not _is_unregister_rejected(res):
                return True
        except Exception:
            pass

    # Fallback for older CEP v2.5 hosts that only expose unregister_extension
    unreg_ext = getattr(host_api, "unregister_extension", None)
    if callable(unreg_ext):
        try:
            ext_kwargs = _filter_supported_kwargs(unreg_ext, auth_offered)
            res = unreg_ext(CONTRIBUTION_EXTENSION_ID, **ext_kwargs)
            return not _is_unregister_rejected(res)
        except Exception:
            return False
    return False
