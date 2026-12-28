from __future__ import annotations

import asyncio
import base64
import contextvars
import copy
import gzip
import json
import hashlib
import inspect
import math
import mimetypes
import os
import re
import sqlite3
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from astrbot.api.web import (
        file_response as astrbot_file_response,
        json_response as astrbot_json_response,
        request as astrbot_web_request,
    )
except Exception:  # pragma: no cover - optional in isolated page tests.
    astrbot_file_response = None
    astrbot_json_response = None
    astrbot_web_request = None

try:
    from starlette.responses import Response as StarletteResponse
except Exception:  # pragma: no cover - optional outside FastAPI/Starlette hosts.
    StarletteResponse = None

try:
    from quart import (
        jsonify as _quart_jsonify,
        request as _quart_request,
        send_file as _quart_send_file,
    )
except ImportError:  # pragma: no cover - AstrBot 4.30+ FastAPI-only hosts without quart.
    _quart_jsonify = None
    _quart_request = None
    _quart_send_file = None

try:
    from quart import Response as QuartResponse
except Exception:  # pragma: no cover - optional in stubbed or quart-free environments.
    QuartResponse = None

_ORIGINAL_QUART_RESPONSE = QuartResponse
_GZIP_JSON_MIN_BYTES = 16 * 1024


def _get_active_web_request() -> Any:
    web_req = astrbot_web_request
    if web_req is None:
        return None
    getter = getattr(web_req, "_get_current", None)
    if callable(getter):
        try:
            return getter()
        except (RuntimeError, LookupError):
            return None
    if any(hasattr(web_req, attr) for attr in ("query", "args", "method", "headers")):
        return web_req
    return None


def _get_active_quart_request() -> Any:
    q_req = _quart_request
    if q_req is None:
        return None
    getter = getattr(q_req, "_get_current_object", None)
    if callable(getter):
        try:
            return getter()
        except (RuntimeError, LookupError):
            return None
    return q_req


def _is_quart_request_obj(obj: Any) -> bool:
    if obj is None or obj is _EMPTY_REQUEST:
        return False
    mod = str(getattr(type(obj), "__module__", "") or "")
    return mod == "quart" or mod.startswith("quart.")


def _is_starlette_request_obj(obj: Any) -> bool:
    if obj is None or obj is _EMPTY_REQUEST:
        return False
    mod = str(getattr(type(obj), "__module__", "") or "")
    if mod.startswith(("starlette.", "fastapi.", "astrbot.api.web")):
        return True
    raw = getattr(obj, "_request", None) or getattr(obj, "raw", None)
    if raw is not None and raw is not obj:
        raw_mod = str(getattr(type(raw), "__module__", "") or "")
        if raw_mod.startswith(("starlette.", "fastapi.")):
            return True
    return False


def _is_fastapi_host() -> bool:
    """Return True only when the active host/request is FastAPI/Starlette rather than Quart.

    Never relies on bare ``StarletteResponse is not None``, because AstrBot 4.2x Quart hosts
    commonly have ``starlette`` installed alongside ``quart`` in the same virtual environment.
    """
    active = request._active() if isinstance(request, _WebRequestProxy) else request
    if _is_quart_request_obj(active):
        return False
    if _is_starlette_request_obj(active):
        return True
    if _get_active_quart_request() is not None:
        return False
    if _get_active_web_request() is not None:
        return True
    return astrbot_json_response is not None


class _FallbackWebResponse:
    """Lightweight JSON/binary response fallback when neither FastAPI nor Quart is loaded."""

    def __init__(
        self,
        body: bytes = b"",
        *,
        status_code: int = 200,
        media_type: str = "application/json",
        json_data: Any = None,
    ) -> None:
        self.body = body
        self.status_code = status_code
        self.media_type = media_type
        self.mimetype = media_type
        self.headers: dict[str, str] = {"content-type": media_type}
        self._json_data = json_data

    @property
    def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.body.decode("utf-8"))

    async def get_data(self) -> bytes:
        return self.body


class _EmptyRequest:
    method: str = "GET"
    path: str = ""
    args: dict[str, str] = {}
    query: dict[str, str] = {}
    headers: dict[str, str] = {}

    async def get_json(self, silent: bool = True) -> Any:
        return None

    async def json(self, default: Any = None) -> Any:
        return default

    async def body(self) -> bytes:
        return b""


_EMPTY_REQUEST = _EmptyRequest()


class _WebRequestProxy:
    """Host-agnostic request proxy: prefers astrbot.api.web.request, falls back to quart.request."""

    @staticmethod
    def _active() -> Any:
        current_web = _get_active_web_request()
        if current_web is not None:
            return current_web
        current_quart = _get_active_quart_request()
        if current_quart is not None:
            return current_quart
        return _EMPTY_REQUEST

    @property
    def args(self) -> Any:
        active = self._active()
        query = getattr(active, "query", None)
        if query is not None:
            return query
        args = getattr(active, "args", None)
        return args if args is not None else {}

    @property
    def query(self) -> Any:
        return self.args

    @property
    def method(self) -> str:
        return str(getattr(self._active(), "method", "GET") or "GET")

    @property
    def headers(self) -> Any:
        headers = getattr(self._active(), "headers", None)
        return headers if headers is not None else {}

    @property
    def path(self) -> str:
        return str(getattr(self._active(), "path", "") or "")

    @property
    def files(self) -> Any:
        active = self._active()
        files_attr = getattr(active, "files", None)
        if callable(files_attr):
            return files_attr()
        return files_attr

    async def get_json(self, silent: bool = True) -> Any:
        active = self._active()
        web_json = getattr(active, "json", None)
        if callable(web_json):
            try:
                result = web_json(default=None)
            except TypeError:
                result = web_json()
            if inspect.isawaitable(result):
                return await result
            return result
        legacy_json = getattr(active, "get_json", None)
        if callable(legacy_json):
            result = legacy_json(silent=silent)
            if inspect.isawaitable(result):
                return await result
            return result
        return None

    async def json(self, default: Any = None) -> Any:
        data = await self.get_json(silent=True)
        return default if data is None else data

    async def body(self) -> bytes:
        active = self._active()
        body_fn = getattr(active, "body", None)
        if callable(body_fn):
            result = body_fn()
            return await result if inspect.isawaitable(result) else bytes(result or b"")
        get_data = getattr(active, "get_data", None)
        if callable(get_data):
            result = get_data()
            return await result if inspect.isawaitable(result) else bytes(result or b"")
        return b""

    def __getattr__(self, key: str) -> Any:
        return getattr(self._active(), key)


request: Any = _WebRequestProxy()


def jsonify(payload: Any = None, **kwargs: Any) -> Any:
    """Create a JSON response matching the active host (FastAPI/Starlette vs legacy Quart)."""
    data = payload if payload is not None else kwargs
    if _is_fastapi_host() and astrbot_json_response is not None:
        return astrbot_json_response(data)
    if _quart_jsonify is not None:
        return _quart_jsonify(data)
    if astrbot_json_response is not None:
        return astrbot_json_response(data)
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return _FallbackWebResponse(raw, status_code=200, media_type="application/json", json_data=data)


async def send_file(file_or_path: Any, mimetype: str | None = None, **kwargs: Any) -> Any:
    """Send bytes/file using the active host backend (FastAPI/Starlette vs legacy Quart)."""
    fastapi_host = _is_fastapi_host()
    if isinstance(file_or_path, (str, Path)) and fastapi_host and astrbot_file_response is not None:
        return astrbot_file_response(file_or_path, content_type=mimetype)
    if isinstance(file_or_path, (bytes, bytearray)) or hasattr(file_or_path, "read"):
        raw = bytes(file_or_path) if isinstance(file_or_path, (bytes, bytearray)) else file_or_path.read()
        if fastapi_host:
            if StarletteResponse is not None:
                return StarletteResponse(
                    content=raw,
                    status_code=200,
                    media_type=mimetype or "application/octet-stream",
                )
            return _FallbackWebResponse(
                raw,
                status_code=200,
                media_type=mimetype or "application/octet-stream",
            )
        if _quart_send_file is not None:
            return await _quart_send_file(BytesIO(raw), mimetype=mimetype, **kwargs)
        if QuartResponse is not None:
            return QuartResponse(raw, status=200, mimetype=mimetype or "application/octet-stream")
        if StarletteResponse is not None:
            return StarletteResponse(
                content=raw,
                status_code=200,
                media_type=mimetype or "application/octet-stream",
            )
        return _FallbackWebResponse(
            raw,
            status_code=200,
            media_type=mimetype or "application/octet-stream",
        )
    if not fastapi_host and _quart_send_file is not None:
        return await _quart_send_file(file_or_path, mimetype=mimetype, **kwargs)
    if isinstance(file_or_path, (str, Path)) and astrbot_file_response is not None:
        return astrbot_file_response(file_or_path, content_type=mimetype)
    if _quart_send_file is not None:
        return await _quart_send_file(file_or_path, mimetype=mimetype, **kwargs)
    raise RuntimeError("No file response backend is available")


def _build_binary_response(
    data: bytes,
    *,
    status: int = 200,
    mimetype: str | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    """Build a binary/304/gzip response matching the active host, honoring test patches on QuartResponse."""

    def _attach_headers(resp: Any) -> Any:
        if headers and hasattr(resp, "headers"):
            for hdr_name, hdr_val in headers.items():
                resp.headers[hdr_name] = hdr_val
        return resp

    def _make_quart() -> Any:
        if status == 304:
            return _attach_headers(QuartResponse(b"", status=304))
        if mimetype and ";" in mimetype:
            try:
                return _attach_headers(QuartResponse(data, status=status, content_type=mimetype))
            except TypeError:
                resp = QuartResponse(data, status=status, mimetype=mimetype.split(";", 1)[0].strip())
                if hasattr(resp, "headers"):
                    resp.headers["Content-Type"] = mimetype
                return _attach_headers(resp)
        return _attach_headers(QuartResponse(data, status=status, mimetype=mimetype))

    def _make_starlette() -> Any:
        if headers:
            try:
                return StarletteResponse(
                    content=data,
                    status_code=status,
                    media_type=mimetype,
                    headers=dict(headers),
                )
            except TypeError:
                pass
        return _attach_headers(
            StarletteResponse(content=data, status_code=status, media_type=mimetype)
        )

    if QuartResponse is not None and QuartResponse is not _ORIGINAL_QUART_RESPONSE:
        return _make_quart()
    if _is_fastapi_host():
        if StarletteResponse is not None:
            return _make_starlette()
        return _attach_headers(
            _FallbackWebResponse(
                data,
                status_code=status,
                media_type=mimetype or "application/octet-stream",
            )
        )
    if QuartResponse is not None:
        return _make_quart()
    if StarletteResponse is not None:
        return _make_starlette()
    return _attach_headers(
        _FallbackWebResponse(
            data,
            status_code=status,
            media_type=mimetype or "application/octet-stream",
        )
    )


def _client_accepts_gzip() -> bool:
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    try:
        raw = headers.get("Accept-Encoding")
        if not raw:
            raw = headers.get("accept-encoding")
    except Exception:
        return False
    if not raw:
        return False
    for part in str(raw).split(","):
        tokens = [seg.strip().lower() for seg in part.split(";") if seg.strip()]
        if not tokens:
            continue
        if tokens[0] not in {"gzip", "x-gzip"}:
            continue
        q_val = 1.0
        for param in tokens[1:]:
            if param.startswith("q="):
                try:
                    q_val = float(param[2:])
                except ValueError:
                    q_val = 0.0
        if q_val > 0.0:
            return True
    return False


def _gzip_json_response(
    payload: Any = None,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    precompressed: bytes | None = None,
) -> Any:
    """Build a gzip-compressed JSON response using the active host's Response implementation."""
    if precompressed is not None:
        gz_bytes = bytes(precompressed)
    else:
        if isinstance(payload, (bytes, bytearray)):
            raw = bytes(payload)
        else:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw, compresslevel=5)
    merged_headers = {
        "Content-Encoding": "gzip",
        "Vary": "Accept-Encoding",
        "Content-Length": str(len(gz_bytes)),
    }
    if headers:
        merged_headers.update(headers)
    return _build_binary_response(
        gz_bytes,
        status=status,
        mimetype="application/json; charset=utf-8",
        headers=merged_headers,
    )


from .core.astrbot_compat import logger
from .core.atlas_service import AtlasService
from .core.brand_icon import (
    BrandIconStore,
    BrandIconValidationError,
    decode_brand_icon_data_url,
)
from .core.bridge import serialize_memory
from .core.capability_probe import CAPABILITY_SNAPSHOT_FIELDS
from .core.chat_import_upload import (
    MAX_CHUNK_BYTES,
    LocalImportSecurityError,
    validate_max_upload_mb,
)
from .core.coordination_status import build_coordination_status, project_p6_status
from .core.structured_llm import (
    DEFAULT_CAPABILITY_CACHE,
    DEFAULT_SUMMARY_THINKING_MODE,
    normalize_structured_output_mode,
    normalize_thinking_mode,
    tier_label_zh,
)
from .core.write_gates import (
    normalize_write_gate_async_timeout_seconds,
    normalize_write_gate_engine,
    resolve_write_gate_async_timeout_seconds,
)
from .core.group_capture_window import (
    GROUP_CAPTURE_MODE_DIRECTED_ONLY,
    GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
    normalize_group_capture_mode,
    resolve_group_capture_mode,
)
from .core.external_api import (
    DEFAULT_MAX_RESULTS_CAP,
    DEFAULT_WRITE_LIMIT_RPM,
    ExternalApiStore,
    dispatch_external_api_request,
    format_external_api_base_url,
    format_external_mcp_url,
    format_external_openapi_url,
    get_shared_external_api_store,
    read_external_api_config,
    read_plugin_version,
    run_external_api_self_test,
)
from .core.health_clinic import (
    apply_health_clinic_fix,
    preview_health_clinic_fix,
    run_health_clinic_scan,
)
from .core.identity import normalize_session_context_fields, parse_scope_from_session
from .core.local_time import local_tz
from .core.memory_atom import DURABILITY_LEVELS, SENSITIVITY_LEVELS, VALIDITY_STATUSES
from .core.memory_revision import MemoryRevisionError
from .core.migration_livingmemory import BindingTarget
from .core.microscope_remediation import (
    REMEDIATION_ACTIONS,
    build_blocked_item_payload,
    classify_remediation,
    matches_blocked_item_query,
    plan_memory_remediation,
)
from .core.absorb import ADDRESS_MAX_CHARS, NOTE_MAX_CHARS, RELATION_MAX_CHARS
from .core.acl_explain import (
    build_effective_matrix_and_diagnostics,
    build_evaluation_context,
    evaluate_window_access,
)
from .core.evidence_sanitize import sanitize_evidence_display_text
from .core.models import SessionContext, clean_text
from .core.operations import persist_runtime_config, persist_runtime_config_async
from .core.person_weight import clamp_weight
from .core.prompt_overrides import PROMPT_OVERRIDES_FILENAME, PromptOverrideStore
from .core.store import (
    MemoryStoreUnavailableError,
    decode_time_keyset_cursor,
    encode_time_keyset_cursor,
)
from .companion_page_bridge import (
    COMPANION_PLUGIN_ID,
    CompanionPageBridge,
    CompanionPageBridgeError,
    CompanionPagePhoto,
    CompanionPageSnapshot,
)

PLUGIN_NAME = "astrbot_plugin_memory_companion"
PAGE_API_PREFIXES = (f"/{PLUGIN_NAME}/page",)
HTTP_GZIP_MIN_BYTES = _GZIP_JSON_MIN_BYTES

# Windows 绝对路径（盘符或 UNC）：非 Windows 平台上必须显式拒绝，
# 否则 Path() 会把它当成普通相对路径拼到当前目录下。
_WINDOWS_ABSOLUTE_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")

UI_DENSITY_VALUES = frozenset({"comfortable", "compact"})
UI_ATLAS_COLORWAY_VALUES = frozenset(
    {"observatory", "archival_ivory", "spectrum", "obsidian_gold", "classic"}
)
ATLAS_DEFAULTS_SCHEMA_VERSION = 2
ATLAS_DISPLAY_FACTORY_DEFAULTS: dict[str, Any] = {
    "dim_mode": "2d",
    "view_mode": "vector",
    "projection_mode": "manifold",
    "graph_tier": "macro",
    "star_colorway": "observatory",
    "stage_theme": "dark",
    "show_nebula": True,
    "show_hulls": False,
    "motion_enabled": True,
    "edge_style": "ribbon",
    "edge_brightness": 1.0,
    "label_density": "balanced",
    "color_by": "cluster",
    "perf_tier": "auto",
}
_ATLAS_DEFAULTS_ENUMS: dict[str, frozenset[str]] = {
    "dim_mode": frozenset({"2d", "3d"}),
    "view_mode": frozenset({"vector", "graph"}),
    "projection_mode": frozenset({"manifold", "pca"}),
    "graph_tier": frozenset({"macro", "full"}),
    "star_colorway": frozenset({"observatory", "archival_ivory", "spectrum", "obsidian_gold"}),
    "stage_theme": frozenset({"dark", "light"}),
    "edge_style": frozenset({"ribbon", "crisp", "focus"}),
    "label_density": frozenset({"sparse", "balanced", "dense"}),
    "color_by": frozenset({"cluster", "scope", "type", "time", "emotion"}),
    "perf_tier": frozenset({"auto", "high", "balanced", "eco"}),
}
_ATLAS_DEFAULTS_BOOLS = frozenset({"show_nebula", "show_hulls", "motion_enabled"})
_ATLAS_DEFAULTS_KEYS = frozenset(ATLAS_DISPLAY_FACTORY_DEFAULTS.keys())

UI_SEARCH_CATALOG_VERSION = "mc.search.catalog.v3"

# 聚合层将 maintenance 与 maintenance_decay 重复的 2 个衰减键逻辑去重并指向主模块 maintenance_decay，
# 绝不修改 _conf_schema.json，100% 兼容老配置文件。
SCHEMA_DUPLICATE_KEY_CANONICAL_MAP: dict[str, str] = {
    "maintenance.memory_decay_scan_limit": "maintenance_decay.memory_decay_scan_limit",
    "maintenance.memory_decay_include_bot_self": "maintenance_decay.memory_decay_include_bot_self",
}

UI_SEARCH_MODULE_LABELS: dict[str, str] = {
    "appearance": "外观",
    "atlas": "记忆星图",
    "memory_capture": "记忆捕获",
    "scope_control": "范围控制",
    "portrait": "统一画像",
    "memory_assertions": "记忆断言",
    "memory_summary": "记忆摘要",
    "historical_chat_import": "历史聊天导入",
    "retrieval": "检索",
    "retrieval_advanced": "检索进阶",
    "source_semantic": "原文语义",
    "memory_injection": "记忆注入",
    "memory_humanization": "拟人化记忆",
    "conversation_memory": "对话记忆",
    "conversation_memory_advanced": "对话记忆进阶",
    "core_memory": "核心记忆",
    "context_orchestration": "上下文编排",
    "context_orchestration_advanced": "上下文编排进阶",
    "persona_memory": "记得这个人",
    "private_companion_bridge": "陪伴桥接",
    "visibility": "可见性",
    "memory_tools": "记忆工具",
    "memory_reconstruction": "记忆重建",
    "knowledge_graph": "知识图谱",
    "livingmemory_migration": "旧版记忆迁移",
    "maintenance": "维护",
    "maintenance_audit": "记忆审计",
    "maintenance_decay": "记忆衰减",
    "startup": "启动",
    "performance": "性能调优",
    "identity": "跨平台身份",
    "external_api": "外部记忆接口",
    "recall_gate": "语义召回门控",
}

UI_SEARCH_RESTART_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "external_api.enabled",
        "external_api.listen_host",
        "external_api.listen_port",
        "external_api.allow_remote",
        "startup.background_grace_seconds",
    }
)

UI_SEARCH_FIELD_EXTRA_ALIASES: dict[str, tuple[str, ...]] = {
    "recall_gate.mode": (
        "语义召回门控模式",
        "闲聊跳过",
        "短消息跳过",
        "寒暄跳过",
        "寒暄",
        "Laya 门控",
        "laya_only",
        "rules_only",
        "省 token 跳过",
        "召回门控",
        "语义门控",
    ),
    "recall_gate.timeout_seconds": (
        "语义召回门控超时",
        "门控超时",
        "闲聊跳过超时",
        "Laya 门控超时",
    ),
    "portrait.portrait_allow_owner_sensitivity_override": (
        "私聊画像敏感度",
        "放宽画像",
        "放宽画像敏感度",
        "过敏",
        "过敏不能记",
        "医疗",
        "地址",
        "行程",
        "个人敏感信息",
        "画像敏感度放宽",
        "sensitivity_override",
    ),
    "performance.profile": (
        "性能档位",
        "5档性能策略",
        "5档一键配置",
        "智能自动",
        "省资源",
        "均衡推荐",
        "高性能",
        "慢盘兼容",
        "0跟随档位",
        "自动预算",
    ),
    "memory_summary.thinking_mode": (
        "思考模式",
        "低思考",
        "省流思考",
        "总结思考强度",
        "reasoning",
        "reasoning_effort",
        "thinking_mode",
    ),
    "memory_summary.group_coalesce_quiet_seconds": (
        "群聊合批",
        "批量总结",
        "合批等待",
        "活跃群静默合批",
        "group_coalesce",
        "group_coalesce_quiet_seconds",
    ),
    "memory_summary.group_coalesce_max_wait_seconds": (
        "群聊合批",
        "批量总结",
        "合批等待",
        "合批最长等待",
        "group_coalesce",
        "group_coalesce_max_wait_seconds",
    ),
    "memory_summary.failure_circuit_threshold": (
        "总结熔断",
        "全局熔断",
        "402熔断",
        "惊群保护",
        "failure_circuit_threshold",
    ),
    "memory_summary.max_transient_retries": (
        "瞬时重试上限",
        "防无限重试",
        "单批瞬时故障重试上限",
        "max_transient_retries",
    ),
    "memory_summary.quarantine_max_auto_requeues": (
        "自动重排上限",
        "毒丸批次",
        "隔离批次最大自动重排轮次",
        "quarantine_max_auto_requeues",
    ),
    "memory_summary.daily_max_calls": (
        "每日调用上限",
        "每日次数上限",
        "防烧额度",
        "daily_max_calls",
    ),
    "memory_summary.daily_max_tokens": (
        "每日Token上限",
        "每日预算刹车",
        "防烧Token",
        "daily_max_tokens",
    ),
    "memory_summary.private_coalesce_quiet_seconds": (
        "私聊合批",
        "连发气泡合批",
        "私聊静默合批",
        "private_coalesce",
        "private_coalesce_quiet_seconds",
    ),
    "memory_summary.topic_segmentation_enabled": (
        "主题分段",
        "话题分段",
        "穿插话题拆分",
        "topic_segments",
        "topic_segmentation_enabled",
    ),
}

# 14 项星图启动默认显示设置声明式元数据（与 ATLAS_DISPLAY_FACTORY_DEFAULTS 1:1 绑定）
ATLAS_DEFAULTS_CATALOG_SPECS: tuple[dict[str, Any], ...] = (
    {
        "setting": "dim_mode",
        "dom_id": "atlasDefDimMode",
        "group": "启动视图与维度",
        "title": "星图默认维度（平面 2D / 立体 3D）",
        "desc": "配置每次进入记忆星图时的默认维度（2D 平面星图或 WebGL2 立体 3D 星海）。",
        "aliases": ("星图默认维度", "默认维度", "默认2D", "默认3D", "星图默认2D/3D", "立体3D默认", "dim_mode", "atlas_defaults.dim_mode"),
        "inline_control": True,
    },
    {
        "setting": "view_mode",
        "dom_id": "atlasDefViewMode",
        "group": "启动视图与维度",
        "title": "星图默认视图（语义分布 / 关系图谱）",
        "desc": "配置每次打开记忆星图时优先进入向量语义星海还是人物脉络关系图谱。",
        "aliases": ("星图默认视图", "默认视图", "星图启动视图", "默认语义星海", "默认关系图谱", "view_mode", "atlas_defaults.view_mode"),
    },
    {
        "setting": "projection_mode",
        "dom_id": "atlasDefProjectionMode",
        "group": "启动视图与维度",
        "title": "星图默认语义投影方式（语义聚类 / 正交坐标）",
        "desc": "配置语义星海启动默认采用流形聚类布局（manifold）还是正交主成分坐标（pca）。",
        "aliases": ("语义投影方式", "默认投影", "流形投影", "PCA坐标", "正交语义坐标", "projection_mode", "atlas_defaults.projection_mode"),
    },
    {
        "setting": "graph_tier",
        "dom_id": "atlasDefGraphTier",
        "group": "启动视图与维度",
        "title": "星图默认图谱展开层级（宏观关系 / 完整图谱）",
        "desc": "配置关系图谱默认显示核心宏观关系网还是完整知识图谱层级。",
        "aliases": ("图谱展开层级", "关系网层级", "宏观关系", "完整图谱", "默认图谱层级", "graph_tier", "atlas_defaults.graph_tier"),
    },
    {
        "setting": "star_colorway",
        "dom_id": "atlasDefStarColorway",
        "group": "星图视觉与图层",
        "title": "星图默认配色与画面风格",
        "desc": "配置星图启动默认画面风格：天文星表、宣纸图版、语义星彩或鎏金星河。",
        "aliases": ("星图默认配色", "星图配色", "星图画面风格", "天文星表", "宣纸图版", "语义星彩", "鎏金星河", "star_colorway", "atlas_defaults.star_colorway"),
    },
    {
        "setting": "stage_theme",
        "dom_id": "atlasDefStageTheme",
        "group": "星图视觉与图层",
        "title": "星图默认画布明暗（深空 / 浅色）",
        "desc": "配置星图舞台默认使用深色深空画布或浅色画布背景。",
        "aliases": ("背景深空", "星图背景深空", "画布明暗", "星图深色画布", "星图浅色画布", "stage_theme", "atlas_defaults.stage_theme"),
    },
    {
        "setting": "color_by",
        "dom_id": "atlasDefColorBy",
        "group": "星图视觉与图层",
        "title": "星图默认着色维度（主题 / 范围 / 类型 / 时间 / 情绪）",
        "desc": "配置星点默认按主题星团、私聊/群聊、记忆类型、时间远近或情绪印记着色。",
        "aliases": ("默认着色维度", "星图着色", "按主题分组", "按情绪印记", "按时间远近", "color_by", "atlas_defaults.color_by"),
    },
    {
        "setting": "show_nebula",
        "dom_id": "atlasDefShowNebula",
        "group": "星图视觉与图层",
        "title": "星图默认显示星团底雾（星云底雾）",
        "desc": "控制进入星图时是否默认渲染柔和的星团底雾与星云光晕背景。",
        "aliases": ("星云底雾", "星团底雾", "星云光晕", "底雾开关", "show_nebula", "atlas_defaults.show_nebula"),
    },
    {
        "setting": "show_hulls",
        "dom_id": "atlasDefShowHulls",
        "group": "星图视觉与图层",
        "title": "星图默认显示社群疆域（星团轮廓）",
        "desc": "控制进入星图时是否默认显示各主题星团的社群疆域边界轮廓。",
        "aliases": ("社群疆域", "星团轮廓", "聚类轮廓", "边界轮廓", "show_hulls", "atlas_defaults.show_hulls"),
    },
    {
        "setting": "motion_enabled",
        "dom_id": "atlasDefMotionEnabled",
        "group": "星图视觉与图层",
        "title": "星图默认启用缓慢漂移（自动旋转 / 星系流光）",
        "desc": "控制星图打开后是否默认开启柔和星海漂移与缓慢旋转动效。",
        "aliases": ("自动旋转", "缓慢漂移", "星系流光", "星图漂移", "星图旋转", "motion_enabled", "atlas_defaults.motion_enabled"),
    },
    {
        "setting": "edge_style",
        "dom_id": "atlasDefEdgeStyle",
        "group": "连线、标签与画质",
        "title": "星图默认连线风格与密度",
        "desc": "配置默认连线密度样式：主题连线、完整骨架或仅聚焦连线。",
        "aliases": ("连线密度", "连线风格", "主题连线", "完整骨架", "仅聚焦连线", "edge_style", "atlas_defaults.edge_style"),
    },
    {
        "setting": "edge_brightness",
        "dom_id": "atlasDefEdgeBrightness",
        "group": "连线、标签与画质",
        "title": "星图默认连线与星光亮度",
        "desc": "调节记忆星图连线与星系流光的默认亮度比例（40%–180%）。",
        "aliases": ("星光亮度", "连线亮度", "星图亮度", "星点亮度", "edge_brightness", "atlas_defaults.edge_brightness"),
    },
    {
        "setting": "label_density",
        "dom_id": "atlasDefLabelDensity",
        "group": "连线、标签与画质",
        "title": "星图默认聚类标签密度（精简 / 均衡 / 丰富）",
        "desc": "调节星海聚类标签与星团名称的默认显示密度，兼顾视野清爽与信息量。",
        "aliases": ("聚类标签", "标签密度", "星团标签", "星点标签", "label_density", "atlas_defaults.label_density"),
    },
    {
        "setting": "perf_tier",
        "dom_id": "atlasDefPerfTier",
        "group": "连线、标签与画质",
        "title": "星图默认画质与星点渲染档位",
        "desc": "配置星图启动默认渲染画质档位：跟随性能调优、高清画质、均衡画质或省电模式。",
        "aliases": ("星图默认画质", "星点大小", "星点渲染画质", "画质档位", "省电模式", "高清画质", "atlas_defaults.perf_tier"),
    },
)

UI_SEARCH_VIEWS_SPEC: tuple[dict[str, Any], ...] = (
    {"id": "overview", "title": "总览", "group": "面板视图 · 总览", "desc": "记忆库规模、范围分布与联动状态的整体快照"},
    {"id": "navigate", "title": "记忆导航", "group": "面板视图 · 记忆库", "desc": "按记忆归属进入：私聊、群聊、用户档案、Bot 个人、核心记忆与外部接口"},
    {"id": "inspect", "title": "记忆检视", "group": "面板视图 · 记忆库", "desc": "按范围、类型、可见性和生命周期筛选，逐条核对记忆参数、用原文重新总结与批量操作"},
    {"id": "core", "title": "核心记忆", "group": "面板视图 · 记忆库", "desc": "始终参与注入的稳定事实、规则与边界，按作用域与优先级排序"},
    {"id": "botlife", "title": "Bot 日程与相册", "group": "面板视图 · 记忆库", "desc": "Bot 自己的一天：日程安排、每日状态、相册、主观记忆与细化片段"},
    {"id": "atlas", "title": "记忆星图", "group": "快捷入口 · 洞察", "desc": "在真实向量语义星海与人物话题脉络中漫游记忆，支持立体 3D、语义探针、时光轴回放与记忆明信片"},
    {"id": "microscope", "title": "记忆显微镜", "group": "面板视图 · 洞察", "desc": "模拟一次真实召回：看哪些记忆被选中、拿到多少分，以及哪些被过滤掉"},
    {"id": "synergy", "title": "互动协同", "group": "面板视图 · 洞察", "desc": "表达权威归属、记忆触动趋势与情绪连续性 —— 只读，由陪伴插件主导"},
    {"id": "companion", "title": "陪伴插件联动", "group": "面板视图 · 联动", "desc": "主动陪伴插件的桥接状态、能力开关与个人记忆产出"},
    {"id": "external", "title": "外部接口与 MCP 桥接", "group": "面板视图 · 联动", "desc": "管理本机受限 API Key、Streamable HTTP / Stdio MCP 桥接与外部插件写入记忆"},
    {"id": "chatimport", "title": "历史聊天导入", "group": "面板视图 · 导入", "desc": "从 QQ 历史、Telegram 导出文件或本地聊天文件导入并生成长期记忆"},
    {"id": "migrate", "title": "维护与迁移", "group": "面板视图 · 导入", "desc": "数据库体检瘦身、功能预设、运维诊断、可移植数据、LivingMemory 迁移与可回滚审计"},
    {"id": "queue", "title": "排队处理", "group": "面板视图 · 导入", "desc": "排队等待整理的批次，只读；总结失败的会进入「待修复」"},
    {"id": "quarantine", "title": "待修复批次", "group": "面板视图 · 导入", "desc": "被隔离的总结批次：原文事件已冻结，需人工复核后重新排队或放弃"},
    {"id": "processed", "title": "已处理批次", "group": "面板视图 · 导入", "desc": "已经总结完的批次：产出记忆或确认没有新增，只读"},
    {"id": "config", "title": "模块配置", "group": "面板视图 · 设置", "desc": "按模块调整检索、注入、编排与维护策略，保存后立即写入插件配置"},
    {"id": "prompts", "title": "提示词模板", "group": "面板视图 · 设置", "desc": "可视化微调总结与提取提示词，覆盖内容独立保存在插件数据目录，升级插件不丢失"},
    {"id": "performance", "title": "性能调优", "group": "面板视图 · 设置", "desc": "按机器配置选择 5 档统一性能策略，也可展开微调 19 项底层参数"},
    {"id": "acl", "title": "权限拓扑", "group": "面板视图 · 设置", "desc": "谁可以读到哪个窗口的记忆 —— 授权矩阵、单个窗口策略与全局范围开关"},
)

UI_SEARCH_CORE_ACTIONS_SPEC: tuple[dict[str, Any], ...] = (
    {
        "key": "appearance.dark_mode",
        "title": "深色 / 浅色主题模式切换",
        "group": "快捷入口 · 外观",
        "desc": "在深色模式与护眼浅色模式间即时切换，跨控制台与「她记得的人」人物页同步生效。",
        "view_id": "config",
        "module_id": "appearance",
        "focus_target": "themeToggle",
        "inline_control": "dark_mode",
        "intent": {"page": "legacy", "view": "config", "action": "toggle-theme", "target": {"moduleId": "appearance"}},
        "aliases": ("深色模式", "浅色模式", "深浅色切换", "暗黑模式", "护眼浅色", "夜间模式", "日间模式", "dark mode", "light mode", "theme"),
    },
    {
        "key": "appearance.density",
        "title": "界面密度切换（舒展 / 紧凑）",
        "group": "外观工坊",
        "desc": "在舒展（默认）与紧凑密度模式间即时切换，跨控制台与人物页同步持久化。",
        "view_id": "config",
        "module_id": "appearance",
        "focus_target": "density",
        "inline_control": "density",
        "intent": {"page": "legacy", "view": "config", "action": "toggle-density", "target": {"moduleId": "appearance"}},
        "aliases": ("紧凑密度", "舒展密度", "密度切换", "紧凑模式", "舒展模式", "density", "compact", "comfortable"),
    },
    {
        "key": "people.merge_legacy_bots",
        "title": "合并历史 Bot 来源 / 清理幽灵人物与空来源",
        "group": "快捷入口 · 她记得的人",
        "desc": "前往人物页将历史空来源或旧版 self 归属安全合并到当前机器人，并自动清理无记忆幽灵人物记录。",
        "view_id": "",
        "href": "./people.html?action=merge-legacy-bots",
        "focus_target": "mergeLegacyBotsBtn",
        "intent": {"page": "people", "view": "people", "action": "merge-legacy-bots", "target": {}},
        "aliases": ("合并历史来源", "合并空来源", "清理空来源", "幽灵人物", "幽灵人物清理", "归并旧版来源", "self来源", "未归属历史记录", "merge_legacy_bots"),
    },
    {
        "key": "brand-icon.customize",
        "title": "品牌图标定制工坊（自定义左上角图标）",
        "group": "快捷入口 · 外观",
        "desc": "上传、裁剪并预览自定义左上角品牌图标（支持 PNG/JPG/WebP/GIF），跨控制台与人物页即时生效。",
        "view_id": "config",
        "module_id": "appearance",
        "focus_target": "brand-icon",
        "intent": {"page": "legacy", "view": "config", "action": "brand-icon", "target": {"moduleId": "appearance"}},
        "aliases": ("品牌图标", "自定义图标", "左上角图标", "图标工坊", "更换Logo", "logo", "brand-icon"),
    },
    {
        "key": "overview.readiness",
        "title": "3 步就绪自检与就绪状态条（显示 / 恢复）",
        "group": "快捷入口 · 总览",
        "desc": "恢复并展开总览顶部「记忆系统已就绪」自检状态条，检查总结模型、向量检索与陪伴联动状态。",
        "view_id": "overview",
        "focus_target": "mcReadinessBar",
        "inline_control": "readiness_bar",
        "intent": {"page": "legacy", "view": "overview", "action": "restore-readiness", "target": {}},
        "aliases": ("恢复状态条", "就绪条恢复", "就绪状态条", "3 步就绪自检", "记忆系统已就绪", "显示就绪状态条"),
    },
    {
        "key": "overview.tour",
        "title": "重新开启 30 秒界面导览",
        "group": "快捷入口 · 总览",
        "desc": "跳转到总览并重新启动 30 秒交互式界面导览。",
        "view_id": "overview",
        "focus_target": "mcStartTourBtn",
        "intent": {"page": "legacy", "view": "overview", "action": "restart-tour", "target": {}},
        "aliases": ("30 秒导览", "30 秒界面导览", "重新开启导览", "界面导览", "新手引导"),
    },
    {
        "key": "acl.window",
        "title": "权限拓扑 · 单窗口策略配置",
        "group": "快捷入口 · 权限拓扑",
        "desc": "按单个私聊或群聊窗口管理可读来源、分享范围与快捷隔离策略。",
        "view_id": "acl",
        "focus_target": "aclPickerSearch",
        "intent": {"page": "legacy", "view": "acl", "submode": "window", "target": {}},
        "aliases": ("单窗口策略", "窗口策略", "群聊隔离", "单窗口权限", "acl.window"),
    },
    {
        "key": "acl.matrix",
        "title": "权限拓扑 · 跨窗口授权矩阵",
        "group": "快捷入口 · 权限拓扑",
        "desc": "直接切到全局跨窗口授权矩阵并聚焦矩阵搜索框，一目了然排查任意两窗口读写权限。",
        "view_id": "acl",
        "focus_target": "aclMxSearch",
        "intent": {"page": "legacy", "view": "acl", "submode": "matrix", "target": {}},
        "aliases": ("授权矩阵", "跨窗口授权矩阵", "ACL 矩阵", "权限矩阵", "全局矩阵", "acl.matrix"),
    },
    {
        "key": "chatimport.telegram",
        "title": "Telegram 聊天记录文件导入（result.json 分片上传）",
        "group": "快捷入口 · 导入",
        "desc": "直达历史聊天导入的文件上传页，支持 Telegram Desktop result.json 分片上传与多会话选择。",
        "view_id": "chatimport",
        "focus_target": "fileDrop",
        "intent": {"page": "legacy", "view": "chatimport", "submode": "file", "target": {}},
        "aliases": ("Telegram 导入", "Telegram 文件导入", "result.json", "tg导入", "分片上传", "文件导入"),
    },
    {
        "key": "atlas.defaults",
        "title": "记忆星图 · 14 项启动默认显示设置",
        "group": "记忆星图 · 默认设置",
        "desc": "打开星图启动默认显示设置弹窗，统一配置默认 2D/3D、配色、星云底雾、连线亮度与画质档位等 14 项偏好。",
        "view_id": "atlas",
        "focus_target": "focus:defaults",
        "intent": {"page": "legacy", "view": "atlas", "action": "defaults", "target": {}},
        "aliases": ("星图默认设置", "星图14项默认设置", "星图启动默认", "星图显示偏好", "默认显示设置", "atlas_defaults"),
    },
    {
        "key": "migrate.livingmemory",
        "title": "LivingMemory 旧库预览与迁移",
        "group": "快捷入口 · 维护与迁移",
        "desc": "扫描或指定 LivingMemory 数据库路径，预览可导入数量并执行迁移或内容修复。",
        "view_id": "migrate",
        "focus_target": "lmPath",
        "intent": {"page": "legacy", "view": "migrate", "target": {"focusTarget": "lmPath"}},
        "aliases": ("livingmemory", "旧库迁移", "旧版迁移", "导入旧库", "内容修复"),
    },
    {
        "key": "maintenance.health_clinic",
        "title": "记忆健康诊所（开箱自检与一键自愈）",
        "group": "快捷入口 · 维护与迁移",
        "desc": "6 项只读诊断探针（防出戏旧记忆扫描与一键安全归档、平台别名冲突、旧版局部索引、FTS 漂移、向量指纹冲突、幽灵人物行），先预览影响、自动冷备后一键幂等修复。",
        "view_id": "migrate",
        "focus_target": "healthClinicCard",
        "intent": {"page": "legacy", "view": "migrate", "target": {"focusTarget": "healthClinicCard"}},
        "aliases": (
            "记忆健康诊所",
            "防出戏",
            "元叙事偏移",
            "一键归档",
            "health_clinic",
            "meta_narrative_pollution",
            "ooc",
            "fcx",
            "jkzs",
        ),
    },
)


def normalize_atlas_defaults(
    raw: Any,
    *,
    base: dict[str, Any] | None = None,
    strict: bool = False,
) -> tuple[dict[str, Any], str | None]:
    """Validate and normalize Memory Atlas startup display defaults (14 fields)."""
    merged: dict[str, Any] = dict(ATLAS_DISPLAY_FACTORY_DEFAULTS)
    if isinstance(base, dict):
        base_clean, _ = normalize_atlas_defaults(base, base=None, strict=False)
        merged.update(base_clean)

    if raw is None:
        return merged, None
    if not isinstance(raw, dict):
        if strict:
            return merged, "atlas_defaults must be an object or null"
        return merged, None

    for key, value in raw.items():
        if key not in _ATLAS_DEFAULTS_KEYS:
            if strict:
                return merged, f"unknown atlas_defaults field: {key}"
            continue
        if key in _ATLAS_DEFAULTS_BOOLS:
            if not isinstance(value, bool):
                if strict:
                    return merged, f"atlas_defaults.{key} must be a boolean"
                continue
            merged[key] = value
            continue
        if key == "edge_brightness":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                if strict:
                    return merged, "atlas_defaults.edge_brightness must be a number between 0.4 and 1.8"
                continue
            fval = float(value)
            if not math.isfinite(fval) or fval < 0.4 or fval > 1.8:
                if strict:
                    return merged, "atlas_defaults.edge_brightness must be between 0.4 and 1.8"
                continue
            merged[key] = round(fval, 2)
            continue
        if not isinstance(value, str):
            if strict:
                return merged, f"atlas_defaults.{key} must be a string"
            continue
        norm = value.strip().lower()
        if key == "star_colorway" and norm == "classic":
            norm = "observatory"
        allowed = _ATLAS_DEFAULTS_ENUMS[key]
        if norm not in allowed:
            if strict:
                return merged, f"atlas_defaults.{key} must be one of: {', '.join(sorted(allowed))}"
            continue
        merged[key] = norm

    return merged, None
MAX_CUSTOM_CSS_CHARS = 16384
MAX_BATCH_MEMORY_IDS = 100
BATCH_LIFECYCLE_VALUES = frozenset(
    {"active", "stable_memory", "recent", "fading", "archived", "expired", "current_window"}
)

_CSS_COMMENT_RE = re.compile(r"/\*[\s\S]*?(?:\*/|$)")
_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[\t \r\n\f]?")
_CSS_CHAR_ESCAPE_RE = re.compile(r"\\([^\n\r\f0-9a-fA-F])")
_CSS_DANGEROUS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"@\s*import\b[^;\n]*;?", re.IGNORECASE),
    re.compile(r"@\s*charset\b[^;\n]*;?", re.IGNORECASE),
    re.compile(r"javascript\s*:", re.IGNORECASE),
    re.compile(r"vbscript\s*:", re.IGNORECASE),
    re.compile(r"data\s*:\s*(?:text/html|image/svg\+xml|application/xhtml\+xml)", re.IGNORECASE),
    re.compile(r"expression\s*\(", re.IGNORECASE),
    re.compile(r"behavior\s*:", re.IGNORECASE),
    re.compile(r"-moz-binding\s*:", re.IGNORECASE),
    re.compile(r"</\s*style", re.IGNORECASE),
    re.compile(r"<\s*script", re.IGNORECASE),
    re.compile(r"<\s*iframe", re.IGNORECASE),
)


def _decode_css_hex_escape(match: re.Match[str]) -> str:
    try:
        code = int(match.group(1), 16)
    except ValueError:
        return ""
    if code <= 0x1F or 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
        return ""
    return chr(code)


def sanitize_custom_css(raw: Any) -> str:
    """Sanitize user-supplied appearance CSS via a true fixpoint loop."""
    if not isinstance(raw, str):
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")[:MAX_CUSTOM_CSS_CHARS]
    # True fixpoint loop: strip comments, decode CSS backslash escapes, and strip dangerous vectors
    # repeatedly until no further change occurs so nested/obfuscated payloads cannot survive.
    while True:
        previous = cleaned
        cleaned = _CSS_COMMENT_RE.sub("", cleaned)
        cleaned = _CSS_HEX_ESCAPE_RE.sub(_decode_css_hex_escape, cleaned)
        cleaned = _CSS_CHAR_ESCAPE_RE.sub(r"\1", cleaned)
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", cleaned)
        for pattern in _CSS_DANGEROUS_PATTERNS:
            cleaned = pattern.sub("", cleaned)
        if cleaned == previous:
            break
    return cleaned.strip()[:MAX_CUSTOM_CSS_CHARS]


def _split_capture_keywords(raw: Any) -> list[str]:
    """把 schema 里的字符串关键词（逗号/分号/空格分隔）拆成列表，兼容历史 list 值。"""

    if isinstance(raw, str):
        items: list[Any] = re.split(r"[,，;；\s]+", raw)
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    keywords: list[str] = []
    for item in items:
        text = clean_text(item, 40)
        if text and text not in keywords:
            keywords.append(text)
    return keywords

# 响应字段归属契约：端点 → 页面允许读取、且后端保证提供的业务字段。
# 沿用 core/capability_probe.py 的白名单范式：契约之外的字段不构成页面接口，
# 页面不得跨端点猜字段（例如从能力快照里读插件自身的功能开关）。
ENDPOINT_FIELD_CONTRACT: dict[str, tuple[str, ...]] = {
    "/capabilities/bot-personal": CAPABILITY_SNAPSHOT_FIELDS,
    "/companion/personal-memory": (
        "available",
        "plugin_name",
        "reason",
        "daily_plan_enabled",
        "detail_enabled",
        "role_state_managed",
        "bridge_available",
        "bridge_state",
        "bridge_reason",
        "selected_date",
        "dates",
        "snapshot",
        "actions",
    ),
    "/conversation-import/qq/capabilities": ("available", "adapters", "limits", "source"),
    "/acl/matrix": (
        "scope_control",
        "visibility_defaults",
        "windows",
        "rules",
        "policies",
        "effective_pairs",
        "diagnostics",
    ),
    "/acl/explain": (
        "owner_scope",
        "owner_id",
        "reader_scope",
        "reader_id",
        "effective_allowed",
        "effective_state",
        "explicit_effect",
        "explicit_rule_id",
        "redundant_rule",
        "conditional_note",
        "reason_code",
        "reason_zh",
        "steps",
        "suggested_actions",
    ),
    "/brand-icon/meta": ("custom", "updated_at", "mime", "size", "url"),
    "/atlas/overview": (
        "vector_corpus_revision",
        "knowledge_revision",
        "cache_revision",
        "graph_cache_revision",
        "revalidating",
        "perf_tier",
        "total_memories",
        "recallable_count",
        "embedding_count",
        "embedding_coverage",
        "embedding_enabled",
        "using_cached_embeddings",
        "embedding_providers",
        "embedding_dim",
        "embedding_dimensions",
        "has_mixed_dimensions",
        "node_counts",
        "effective_node_count",
        "cue_node_count",
        "edge_counts",
        "effective_edge_count",
        "route_noise_edge_count",
        "relationship_edge_count",
        "person_count",
        "emotion_event_count",
        "cache_state",
        "build_progress",
        "numpy_available",
    ),
    "/atlas/vector-space": (
        "not_modified",
        "revision",
        "live_revision",
        "mode",
        "cache_hit",
        "is_stale",
        "stale_delta",
        "revalidating",
        "count",
        "sampled_total",
        "truncated",
        "perf_tier",
        "provider_id",
        "dimension",
        "layout_source",
        "fallback_reason",
        "incremental_basis",
        "embedding_enabled",
        "using_cached_embeddings",
        "build_ms",
        "type_dict",
        "scope_dict",
        "durability_dict",
        "emotion_dict",
        "bot_dict",
        "person_dict",
        "session_dict",
        "clusters",
        "knn_links",
        "geo_index",
        "geo_name_index",
        "timeline",
        "columns",
    ),
    "/atlas/graph": (
        "not_modified",
        "revision",
        "live_revision",
        "tier",
        "cache_hit",
        "is_stale",
        "stale_delta",
        "revalidating",
        "perf_tier",
        "min_degree",
        "include_cues",
        "compact",
        "truncated",
        "truncated_node_count",
        "truncated_edge_count",
        "filtered_cue_nodes",
        "filtered_route_edges",
        "nodes",
        "edges",
        "node_type_dict",
        "scope_dict",
        "band_dict",
        "relation_dict",
        "node_columns",
        "edge_columns",
        "communities",
        "stats",
    ),
    "/atlas/ego": (
        "revision",
        "tier",
        "hops",
        "center_ids",
        "include_cues",
        "truncated",
        "truncated_edge_count",
        "nodes",
        "edges",
        "communities",
        "stats",
    ),
    "/atlas/probe": (
        "query",
        "mode",
        "fallback_reason",
        "provider_id",
        "probe_point",
        "hits",
        "total_searched",
    ),
    "/atlas/preview": ("items", "edges"),
    "/atlas/pending-intent": ("pending", "intent"),
    "/atlas/rebuild": (
        "rebuilt",
        "vector_count",
        "cluster_count",
        "graph_node_count",
        "graph_edge_count",
        "vector_revision",
        "knowledge_revision",
    ),
}
COMPANION_PERSONAL_FIELDS = ENDPOINT_FIELD_CONTRACT["/companion/personal-memory"]
QQ_HISTORY_CAPABILITY_FIELDS = ENDPOINT_FIELD_CONTRACT["/conversation-import/qq/capabilities"]
ATLAS_OVERVIEW_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/overview"]
ATLAS_VECTOR_SPACE_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/vector-space"]
ATLAS_GRAPH_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/graph"]
ATLAS_EGO_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/ego"]
ATLAS_PROBE_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/probe"]
ATLAS_PREVIEW_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/preview"]
ATLAS_PENDING_INTENT_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/pending-intent"]
ATLAS_REBUILD_FIELDS = ENDPOINT_FIELD_CONTRACT["/atlas/rebuild"]

THEME_NAME_TO_KEY = {
    "黄白游": "huangbaiyou",
    "天缥": "tianpiao",
    "海天霞": "haitianxia",
    "盈盈": "yingying",
    "欧碧": "oubi",
    "青冥": "qingming",
    "紫蒲": "zipu",
    "山岚": "shanlan",
    "窃蓝": "qielan",
    "退红": "tuihong",
    "葱倩": "congqing",
    "月白": "yuebai",
    "墨黪": "mocan",
    "骨缥": "gupiao",
}
THEME_KEYS = set(THEME_NAME_TO_KEY.values())
DEFAULT_THEME_NAME = "月白"
DEFAULT_THEME_KEY = THEME_NAME_TO_KEY[DEFAULT_THEME_NAME]

UI_CONTRACT_VERSION = "memory.page.ui.v2"
UI_MODES = (
    {"id": "standard", "label": "简洁管理"},
    {"id": "cinema", "label": "放映馆界面"},
)
UI_VIEW_ENDPOINTS = {
    "overview": ("/stats", "/buckets", "/logs", "/maintenance/backups"),
    "users": (
        "/memories",
        "/memories/batch",
        "/memory",
        "/memory/update",
        "/memory/remediate",
        "/memory/resummarize",
        "/memory/rebind-owner",
        "/memory/delete",
        "/portrait/profiles",
        "/portrait/profile",
        "/portrait/govern",
        "/maintenance/clear_scope",
    ),
    "groups": (
        "/memories",
        "/memories/batch",
        "/memory",
        "/memory/update",
        "/memory/resummarize",
        "/memory/delete",
        "/maintenance/clear_scope",
    ),
    "personal": ("/companion/personal-memory", "/companion/personal-photo-data"),
    "knowledge": (
        "/graph",
        "/relations",
        "/threads",
        "/thread/status",
        "/timeline",
        "/logs",
        "/persona-state",
        "/emotion/traces",
        "/emotion/trace",
        "/atlas/overview",
        "/atlas/vector-space",
        "/atlas/graph",
        "/atlas/ego",
        "/atlas/probe",
        "/atlas/preview",
        "/atlas/pending-intent",
        "/atlas/rebuild",
    ),
    "microscope": ("/search", "/search/blocked-items", "/memory/remediate", "/recall-traces", "/memory/lineage"),
    "archive": (
        "/core-memory",
        "/core-memory/distill/preview",
        "/core-memory/distill",
        "/core-memory/upsert",
        "/core-memory/delete",
        "/context/config",
        "/config/schema",
        "/config/module/update",
        "/retrieval/config/update",
        "/operations/diagnostics",
        "/operations/preset",
        "/performance/tuning",
        "/performance/auto-tune",
        "/maintenance",
        "/maintenance/db_health",
        "/maintenance/db_optimize",
        "/maintenance/health-clinic/scan",
        "/maintenance/health-clinic/preview",
        "/maintenance/health-clinic/repair",
        "/maintenance/summary_orphans/preview",
        "/maintenance/summary_orphans/resolve",
        "/maintenance/backups",
        "/maintenance/shadow-embedding",
        "/maintenance/prompt-templates",
        "/maintenance/audit/preview",
        "/maintenance/audit/status",
        "/maintenance/audit/apply",
        "/maintenance/audit/rollback",
        "/maintenance/mutation-ledger",
        "/maintenance/mutation-ledger/rollback",
        "/data/export",
        "/data/import/preview",
        "/data/import/run",
        "/conversation-import/targets",
        "/conversation-import/capabilities",
        "/conversation-import/qq/capabilities",
        "/conversation-import/qq/preview",
        "/conversation-import/upload",
        "/conversation-import/upload/init",
        "/conversation-import/upload/chunk",
        "/conversation-import/upload/complete",
        "/conversation-import/upload/abort",
        "/conversation-import/local/preview",
        "/conversation-import/telegram/select",
        "/conversation-import/start",
        "/conversation-import/status",
        "/conversation-import/pause",
        "/conversation-import/resume",
        "/conversation-import/rebind",
        "/conversation-import/rollback",
        "/maintenance/repair_livingmemory_content",
        "/maintenance/repair-proactive-identity",
        "/maintenance/livingmemory-orphans/status",
        "/maintenance/livingmemory-orphans/claim",
        "/maintenance/livingmemory-orphans/undo",
        "/maintenance/clear_all",
        "/import/livingmemory/preview",
        "/import/livingmemory/run",
        "/acl/matrix",
        "/acl/explain",
        "/acl/upsert",
        "/acl/delete",
        "/acl/policy/delete",
        "/acl/batch",
        "/maintenance/external-api-keys",
    ),
}

# The panel uses stable, user-facing categories while the store keeps the
# more specific memory types written by each producer. Keep this mapping at
# the API boundary so filtering a category does not accidentally query a
# literal type that is never persisted.
MEMORY_TYPE_FILTERS = {
    "profile": ("profile", "user_profile", "user_habit"),
    "preference": ("preference", "user_preference"),
    "relationship": ("relationship", "relationship_claim", "relationship_phase_summary"),
    "fact": ("fact", "stable_fact", "user_fact", "manual_memory", "explicit_memory"),
    "event": ("event", "conversation_event", "important_event", "timeline_event"),
    "state": ("state", "current_state", "stable_state", "stable_fact"),
    "promise": ("promise", "promise_memory"),
    "schedule": ("schedule", "schedule_fragment", "daily_digest"),
    "thought": ("thought", "companion_note", "internal_note"),
}

MEMORY_LIFECYCLE_FILTERS = {
    "active": ("active", "current_window", "recent", "open_loop", "planned_projection", "stable_memory"),
    "stable": ("stable", "stable_memory"),
    "fading": ("fading", "recent"),
    "archived": ("archived",),
    "expired": ("expired",),
}

MEMORY_VISIBILITY_FILTERS = {
    "public": ("public", "group_public"),
    "private": ("private", "private_pair"),
    "group_shared": ("group_shared", "group_public"),
    "bot_self": ("bot_self",),
    "restricted": ("restricted", "internal"),
}
UI_ENDPOINT_EXPOSURE = {
    "/maintenance/summary_admission": {"exposure": "advanced", "reason": "管理员通过受保护的维护入口暂停、限量试跑或恢复记忆整理"},
    "/maintenance/db_health": {"exposure": "visible", "reason": "管理员在维护与迁移面板查看数据库体积、向量精度分布与索引体检状态"},
    "/maintenance/db_optimize": {"exposure": "visible", "reason": "管理员在维护与迁移面板执行一键数据库瘦身、旧向量精度转码与回收"},
    "/maintenance/health-clinic/scan": {"exposure": "visible", "reason": "管理员在维护与迁移面板的记忆健康诊所执行纯只读毫秒级健康诊断扫描"},
    "/maintenance/health-clinic/preview": {"exposure": "visible", "reason": "管理员在记忆健康诊所干跑预览单项修复的影响范围，不修改数据库"},
    "/maintenance/health-clinic/repair": {"exposure": "visible", "reason": "管理员在记忆健康诊所执行自动冷备前置保护与幂等一键自愈"},
    "/maintenance/repair-proactive-identity": {"exposure": "visible", "reason": "管理员在维护与迁移面板预览、无损修复或回滚主动消息身份与 unknown 记忆"},
    "/maintenance/livingmemory-orphans/status": {"exposure": "visible", "reason": "管理员在维护与迁移面板查看 LivingMemory 孤儿与全局记忆体检、可选私聊目标与可撤销批次"},
    "/maintenance/livingmemory-orphans/claim": {"exposure": "visible", "reason": "管理员在维护与迁移面板预览影响或一键认领 LivingMemory 孤儿与全局记忆（执行前自动备份）"},
    "/maintenance/livingmemory-orphans/undo": {"exposure": "visible", "reason": "管理员在维护与迁移面板按批次编号完整无损撤销 LivingMemory 孤儿记忆认领"},
    "/maintenance/backups": {"exposure": "visible", "reason": "管理员在维护与迁移面板查看自动版本快照与每日滚动备份，并执行手动备份、完整性校验与删除"},
    "/maintenance/mutation-ledger": {"exposure": "visible", "reason": "管理员在维护与迁移面板查看近 30 天记忆时光机时间轴与可回滚状态"},
    "/maintenance/mutation-ledger/rollback": {"exposure": "visible", "reason": "管理员在维护与迁移面板将记忆时光机中的批量变更一键幂等放回记忆里"},
    "/performance/tuning": {"exposure": "visible", "reason": "在性能调优面板选择性能档位并微调数据库与检索性能参数"},
    "/performance/auto-tune": {"exposure": "visible", "reason": "在性能调优面板执行带 1% 退化拦截红线的一键检索自动调优与回滚"},
    "/memory/lineage": {"exposure": "visible", "reason": "记忆血缘追踪只读接口，返回修订链、合并来源、原始时间线、Episode、断言与图谱关联"},
    "/recall-traces": {"exposure": "visible", "reason": "记忆显微镜实时召回瀑布流追踪接口"},
    "/ui/capabilities": {"exposure": "internal", "reason": "前端启动时用于自校验，不作为业务按钮"},
    "/memory/visibility": {"exposure": "compat", "reason": "由统一 memory/update 表单覆盖"},
    "/memory/lifecycle": {"exposure": "compat", "reason": "由统一 memory/update 表单覆盖"},
    "/memory/resummarize": {"exposure": "visible", "reason": "管理员在记忆详情抽屉基于保留原文一键预览、重新总结或撤销回滚"},
    "/acl": {"exposure": "compat", "reason": "当前权限拓扑使用聚合 matrix 端点"},
    "/acl/policy": {"exposure": "advanced", "reason": "保留给高级策略调用，普通拓扑按规则管理"},
    "/maintenance/repair_group_names": {
        "exposure": "advanced",
        "reason": "管理员按需回填清洗历史 Group 对象字符串落盘的脏群名，默认 dry_run 预览并在执行前自动备份",
    },
    "/coordination/status": {"exposure": "internal", "reason": "由个人记忆和统计投影聚合展示"},
    "/profiles": {"exposure": "compat", "reason": "旧 Bot profile 查询兼容入口"},
    "/user-memory-summary": {"exposure": "compat", "reason": "旧用户摘要工作区兼容入口"},
    "/portrait/migration": {"exposure": "internal", "reason": "画像迁移控制，不向普通面板暴露"},
    "/capabilities/bot-personal": {"exposure": "internal", "reason": "跨插件能力探测"},
    "/companion/personal-photo": {"exposure": "internal", "reason": "图片代理兼容入口"},
    "/companion/personal-photo-data": {"exposure": "visible", "reason": "个人相册按需加载的数据端点"},
    "/maintenance/sleep": {"exposure": "compat", "reason": "页面使用统一 maintenance 操作，保留状态/命令兼容"},
    # 2.1.0 面板重写删除了一批旧视图入口，下列端点失去前端调用点；
    # 逐条登记保留理由，避免“后端有路由但没有消费方”再次静默发生。
    "/timeline": {"exposure": "compat", "reason": "旧记忆时间线视图入口，面板改为在 /memories 与 /stats 之上本地聚合，保留兼容读取"},
    "/relations": {"exposure": "compat", "reason": "旧关系视图入口，面板改为按 /memories 的关系记忆分类呈现，保留兼容读取"},
    "/graph": {"exposure": "compat", "reason": "旧知识图谱数据入口，面板改用 /memories 结果本地构图，保留兼容读取"},
    "/threads": {"exposure": "compat", "reason": "旧开放线程列表入口，面板改用 /stats 与 /memories 聚合，保留兼容读取"},
    "/thread/status": {"exposure": "advanced", "reason": "线程开闭状态写入，面板不提供按钮，保留给管理员直接维护未闭环线程"},
    "/logs": {"exposure": "visible", "reason": "总览与 Memory OS 展示最近注入轮次，内容为脱敏后的诊断摘要"},
    "/context/config": {"exposure": "compat", "reason": "上下文编排配置读取，面板统一走 /config/schema 的 context_orchestration 模块"},
    "/retrieval/config/update": {"exposure": "compat", "reason": "检索配置写入，面板统一走 /config/module/update 的 retrieval 模块"},
    "/memory/rebind-owner": {"exposure": "compat", "reason": "记忆归属改绑，面板统一走 /memory/update 表单，保留兼容修复入口"},
    "/core-memory/delete": {"exposure": "advanced", "reason": "核心记忆删除是危险操作，面板只提供 /core-memory/upsert，保留管理员直连删除"},
    "/maintenance/clear_scope": {"exposure": "advanced", "reason": "按私聊/群聊范围清理记忆是危险操作，面板只暴露 /maintenance/clear_all，保留管理员直连"},
    "/emotion/trace": {"exposure": "internal", "reason": "情绪痕迹诊断只对已绑定 Dashboard 管理员开放，面板以 /persona-state 投影展示"},
    "/emotion/traces": {"exposure": "internal", "reason": "情绪痕迹列表同样只对已绑定 Dashboard 管理员开放，面板不提供按钮"},
    "/conversation-import/targets": {"exposure": "advanced", "reason": "导入目标的私聊候选列表，面板改为手填会话 ID，保留给管理员核对候选窗口"},
    "/conversation-import/rebind": {"exposure": "advanced", "reason": "导入批次重新绑定目标窗口的修复入口，面板只做预览/开始/暂停/继续/回滚"},
    "/portrait/profiles": {"exposure": "compat", "reason": "统一画像档案列表，面板改用 /memories 的画像分类筛选，保留兼容读取"},
    "/portrait/profile": {"exposure": "compat", "reason": "统一画像单档详情，面板改用 /memories 的画像分类筛选，保留兼容读取"},
    "/portrait/govern": {"exposure": "advanced", "reason": "统一画像治理是危险操作，面板不提供按钮，保留管理员直连"},
    # 2.5.0 以人为主的新面板（people.html）专用端点：由人物面板首屏调用，
    # 不进入旧控制台视图，因此在这里登记用途，避免“后端有路由但没有消费方”。
    "/people": {"exposure": "internal", "reason": "人物面板首屏「她记得的人」目录，由 people.html 调用"},
    "/people/merge-legacy-bots": {"exposure": "internal", "reason": "人物面板把历史空来源或旧版 self 归属合并到当前机器人，由 people.html 确认后调用"},
    "/person": {"exposure": "internal", "reason": "人物面板单人详情，由 people.html 点开卡片时调用"},
    "/person/card-link": {"exposure": "internal", "reason": "人物面板预览后确认共用私聊主卡，或解除共用"},
    "/person/weight": {"exposure": "internal", "reason": "人物面板里改称呼/关系/分量，由 people.html 的编辑表单调用"},
    "/person/erase": {"exposure": "internal", "reason": "人物面板「擦掉这个人的一切」，由 people.html 二次确认后调用"},
    "/person/unlink": {"exposure": "internal", "reason": "人物面板对共享群聊记忆执行单人解绑并屏蔽，由 people.html 确认后调用，不影响其他群友"},
    # 2.6.0 页面安全基线：两个端点由 app.js/people.js 在每次写操作前自动调用，
    # 不对应任何按钮，因此登记为 internal。
    "/ui/csrf": {"exposure": "internal", "reason": "写操作前由前端取 CSRF 令牌，用户不可见"},
    "/ui/confirm-nonce": {"exposure": "internal", "reason": "危险操作前由前端换取一次性确认 nonce，用户不可见"},
    "/brand-icon/meta": {"exposure": "internal", "reason": "由独立模块 brand-icon.js 在 legacy.html 与 people.html 中查询自定义左上角图标元数据"},
    "/brand-icon": {"exposure": "internal", "reason": "由独立模块 brand-icon.js 在 legacy.html 与 people.html 中读取、上传与重置自定义左上角图标"},
    # 外部记忆 HTTP API 与本机 MCP 桥接：默认关闭，仅面向持合法 API Key 的外部客户端。
    "/external/v1/health": {"exposure": "advanced", "reason": "外部记忆 API 健康与权限自检入口，默认关闭且要求合法 API Key 与回环校验"},
    "/external/v1/scopes": {"exposure": "advanced", "reason": "外部记忆 API 可用人设、范围、用户与群组发现入口，严格按 API Key 白名单隔离"},
    "/external/v1/recall": {"exposure": "advanced", "reason": "外部记忆 API 受限召回入口，按 API Key 作用域/人设/用户白名单隔离"},
    "/external/v1/context": {"exposure": "advanced", "reason": "外部记忆 API 轮次启动上下文包入口，按字符预算汇总核心记忆、人物断言、未闭环与召回记忆"},
    "/external/v1/timeline": {"exposure": "advanced", "reason": "外部记忆 API 原始对话时间线只读查询入口，强制脱敏与白名单隔离"},
    "/external/v1/memory/get": {"exposure": "advanced", "reason": "外部记忆 API 单条记忆详情与原文证据入口，越权与不存在统一返回同态 404"},
    "/external/v1/memory/update": {"exposure": "advanced", "reason": "外部记忆 API 受限记忆更正、未闭环完结与软归档入口，需 write 权限并强制同态 404 隔离"},
    "/external/v1/people": {"exposure": "advanced", "reason": "外部记忆 API 人物档案与有效断言入口，查询前执行用户与人设白名单隔离"},
    "/external/v1/core-memory": {"exposure": "advanced", "reason": "外部记忆 API 核心记忆块读取与受限写入入口，写操作需 write 权限并强制脱敏"},
    "/external/v1/remember": {"exposure": "advanced", "reason": "外部记忆 API 幂等写入入口，需 write 权限、幂等键与敏感信息脱敏"},
    "/external/v1/openapi.json": {"exposure": "advanced", "reason": "外部记忆 API OpenAPI 3.1 契约描述入口，要求合法 API Key"},
}
UI_DANGEROUS_ENDPOINTS = frozenset(
    {
        "/memory/delete",
        "/memories/batch",
        "/core-memory/delete",
        "/portrait/govern",
        "/maintenance/audit/apply",
        "/maintenance/audit/rollback",
        "/maintenance/mutation-ledger/rollback",
        "/data/import/run",
        "/conversation-import/rollback",
        "/maintenance/clear_all",
        "/maintenance/clear_scope",
        "/import/livingmemory/run",
        # 2.6.0 安全整改：改分量与擦除一个人都不可撤销，统一走确认与审计。
        "/person/card-link",
        "/person/weight",
        "/person/erase",
        "/people/merge-legacy-bots",
        # P8：配置写入可以改 visibility / bridge 闸门这类安全键，必须走确认与审计。
        "/config/module/update",
        "/maintenance/summary_orphans/resolve",
    }
)

# 危险端点为什么危险——审计日志与 /ui/capabilities 都要给人话解释。
UI_DANGEROUS_REASONS = {
    "/memory/delete": "删除单条记忆，不可撤销",
    "/memories/batch": "批量归档、调整重要度或删除多条记忆，批量删除不可撤销",
    "/core-memory/delete": "删除核心记忆块，不可撤销",
    "/portrait/govern": "改写统一画像，影响她对这个人的长期判断",
    "/maintenance/audit/apply": "应用审计批次，会批量改写记忆",
    "/maintenance/audit/rollback": "回滚审计批次，会批量改写记忆",
    "/maintenance/mutation-ledger/rollback": "回滚记忆时光机中的批量变更记录，会恢复原记忆并收起本次派生结果",
    "/data/import/run": "导入便携数据，会写入记忆库",
    "/conversation-import/rollback": "回滚历史对话导入，会删除已生成的记忆",
    "/maintenance/clear_all": "清空全部记忆数据，不可撤销",
    "/maintenance/clear_scope": "按范围清空记忆数据，不可撤销",
    "/import/livingmemory/run": "执行 LivingMemory 迁移，会写入记忆库",
    "/person/card-link": "更改指定机器人私聊使用的人物卡与分量",
    "/person/weight": "改一个人在她心里的分量与称呼，属于人工判断写入",
    "/person/erase": "擦掉一个人的全部分量、档案与相关记忆，不可撤销",
    "/people/merge-legacy-bots": "将历史空来源或旧版 self 的人物分量与记忆归属合并到指定机器人",
    "/config/module/update": "写插件配置，可改可见性与桥接闸门等安全键",
    "/maintenance/summary_orphans/resolve": "归档跳过或修正身份受阻的未分批历史窗口，会改写时间线标记",
}

# 只读端点：不修改任何持久数据（方法可以是 GET，也可以是 POST 查询）。
UI_READ_ENDPOINTS = frozenset(
    {
        "/ui/capabilities",
        "/ui/csrf",
        "/ui-preferences",
        "/ui-search-catalog",
        "/stats",
        "/bots",
        "/people",
        "/person",
        "/buckets",
        "/memories",
        "/memory",
        "/core-memory",
        "/core-memory/distill/preview",
        "/acl",
        "/acl/matrix",
        "/acl/explain",
        "/search",
        "/search/unified",
        "/search/blocked-items",
        "/timeline",
        "/relations",
        "/graph",
        "/atlas/overview",
        "/atlas/vector-space",
        "/atlas/graph",
        "/atlas/ego",
        "/atlas/probe",
        "/atlas/preview",
        "/atlas/pending-intent",
        "/threads",
        "/logs",
        "/context/config",
        "/config/schema",
        "/operations/diagnostics",
        "/emotion/trace",
        "/emotion/traces",
        "/coordination/status",
        "/data/export",
        "/data/import/preview",
        "/conversation-import/capabilities",
        "/conversation-import/qq/capabilities",
        "/conversation-import/qq/preview",
        "/conversation-import/status",
        "/conversation-import/targets",
        "/profiles",
        "/user-memory-summary",
        "/portrait/profiles",
        "/portrait/profile",
        "/capabilities/bot-personal",
        "/companion/personal-memory",
        "/companion/personal-photo",
        "/companion/personal-photo-data",
        "/maintenance/audit/preview",
        "/maintenance/audit/status",
        "/maintenance/mutation-ledger",
        "/maintenance/summary_batches",
        "/maintenance/summary_status",
        "/maintenance/summary_orphans/preview",
        "/maintenance/db_health",
        "/maintenance/livingmemory-orphans/status",
        "/maintenance/health-clinic/scan",
        "/import/livingmemory/preview",
        "/persona-state",
        "/external/v1/health",
        "/external/v1/scopes",
        "/external/v1/recall",
        "/external/v1/context",
        "/external/v1/timeline",
        "/external/v1/memory/get",
        "/external/v1/people",
        "/external/v1/openapi.json",
        # 双方法路由：GET 只读状态，POST 才落盘，按请求方法分档。
        "/operations/preset",
        "/performance/tuning",
        "/performance/auto-tune",
        "/memory/lineage",
        "/recall-traces",
        "/maintenance/sleep",
        "/brand-icon/meta",
        "/brand-icon",
    }
)

# 敏感只读端点：虽不修改持久数据，但会导出全库、读取本地路径预览或暴露拦截明细，
# 仍归属于 UI_READ_ENDPOINTS，在 _wrap_route 中强制执行面板管理员鉴权。
UI_SENSITIVE_READ_ENDPOINTS = frozenset(
    {
        "/data/export",
        "/search/blocked-items",
        "/data/import/preview",
        "/conversation-import/local/preview",
        "/conversation-import/qq/preview",
        "/maintenance/audit/preview",
        "/maintenance/health-clinic/preview",
        "/maintenance/summary_orphans/preview",
        "/import/livingmemory/preview",
        "/atlas/preview",
        "/core-memory/distill/preview",
    }
)

# 会改数据的端点（危险端点之外）。GET 一律不允许出现在这些路由上。
UI_WRITE_ENDPOINTS = frozenset(
    {
        "/ui/confirm-nonce",
        "/person/unlink",
        "/memory/update",
        "/memory/remediate",
        "/memory/resummarize",
        "/memory/rebind-owner",
        "/memory/visibility",
        "/memory/lifecycle",
        "/core-memory/upsert",
        "/core-memory/distill",
        "/acl/upsert",
        "/acl/policy",
        "/acl/policy/delete",
        "/acl/delete",
        "/acl/batch",
        "/thread/status",
        "/config/module/update",
        "/retrieval/config/update",
        "/conversation-import/upload",
        "/conversation-import/upload/init",
        "/conversation-import/upload/chunk",
        "/conversation-import/upload/complete",
        "/conversation-import/upload/abort",
        "/conversation-import/local/preview",
        "/conversation-import/telegram/select",
        "/conversation-import/start",
        "/conversation-import/pause",
        "/conversation-import/resume",
        "/conversation-import/rebind",
        "/portrait/migration",
        "/maintenance",
        "/maintenance/repair_livingmemory_content",
        "/maintenance/repair_group_names",
        "/maintenance/repair-proactive-identity",
        "/maintenance/livingmemory-orphans/claim",
        "/maintenance/livingmemory-orphans/undo",
        "/maintenance/release_summary_batch",
        "/maintenance/release_summary_batches",
        "/maintenance/summary_admission",
        "/maintenance/db_optimize",
        "/maintenance/health-clinic/preview",
        "/maintenance/health-clinic/repair",
        "/atlas/rebuild",
        "/maintenance/backups",
        "/maintenance/shadow-embedding",
        "/maintenance/external-api-keys",
        "/external/v1/core-memory",
        "/external/v1/remember",
        "/external/v1/memory/update",
        "/maintenance/prompt-templates",
        "/ui-preferences/save",
        # 双方法路由的写分支（GET 分支只读，见 UI_READ_ENDPOINTS）。
        "/operations/preset",
        "/performance/tuning",
        "/performance/auto-tune",
        "/maintenance/sleep",
        "/brand-icon",
    }
)

# 危险端点的 confirm 约定：删除类 "DELETE:<target_id>"、清空类 "CLEAR:<scope>"、
# 擦人类 "ERASE:<user_id>"，其余 "CONFIRM:<route>"。
UI_CONFIRMATION_RULES = {
    "/memory/delete": ("DELETE", ("id",)),
    "/core-memory/delete": ("DELETE", ("id",)),
    "/person/erase": ("ERASE", ("user_id",)),
    "/maintenance/clear_all": ("CLEAR_ALL", ()),
    "/maintenance/clear_scope": ("CLEAR", ("target_type", "type", "scope")),
}
UI_CONFIRM_PREFIX = "CONFIRM"

PAGE_ACCESS_LOG_NAME = "page_access.log"
PAGE_ACCESS_LOG_ROTATE_BYTES = 1024 * 1024
AUDIT_CONFIRM_TEXT = "确认"
_AUDIT_BATCH_COALESCED_ROUTES = frozenset({"/atlas/preview"})
_AUDIT_BATCH_FLUSH_DELAY_SECONDS = 0.025
_AUDIT_BATCH_IMMEDIATE_THRESHOLD = 32
_AUDIT_FILE_LOCKS_GUARD = threading.Lock()
_AUDIT_FILE_LOCKS: dict[str, threading.Lock] = {}


def _get_audit_file_lock(log_path: Path) -> threading.Lock:
    key = os.path.abspath(str(log_path))
    with _AUDIT_FILE_LOCKS_GUARD:
        lock = _AUDIT_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUDIT_FILE_LOCKS[key] = lock
        return lock

# P13：写操作要求 CSRF 令牌。会话建立时由 GET /ui/csrf 下发，服务端内存校验，短 TTL。
UI_CSRF_HEADER = "X-CSRF-Token"
UI_CSRF_TTL_SECONDS = 900
UI_CSRF_MAX_TOKENS = 1024
# P9：危险操作的确认串改为一次性 nonce（服务端签发、短 TTL、用后作废）。
UI_CONFIRM_NONCE_TTL_SECONDS = 120
UI_CONFIRM_NONCE_HEX_CHARS = 24
UI_CONFIRM_NONCE_MAX_ENTRIES = 1024

# P8：安全键白名单。这些键决定谁能看到什么、外部插件能不能写进来，
# 面板的 /config/module/update 一律不允许修改——要改只能手工编辑插件配置，
# 由部署者自己承担；面板只保留非安全键的日常调整能力。
UI_PROTECTED_CONFIG_KEYS = frozenset(
    {
        "identity.companion_bot_aliases",
        "visibility.allow_self_timeline_everywhere",
        "visibility.allow_group_public_in_private",
        "visibility.private_memory_association_enabled",
        "visibility.enable_acl_rules",
        "visibility.hide_pending_review",
        "private_companion_bridge.accept_external_records",
        "private_companion_bridge.enable_p5_b1_recall_gate",
        "private_companion_bridge.enable_p5_b1_bridge_gate",
        "maintenance.backup_before_import",
        "external_api.enabled",
        "external_api.listen_host",
        "external_api.listen_port",
        "external_api.allow_remote",
    }
)
UI_EXTERNAL_API_ENDPOINTS = frozenset(
    {
        "/external/v1/health",
        "/external/v1/scopes",
        "/external/v1/recall",
        "/external/v1/context",
        "/external/v1/timeline",
        "/external/v1/memory/get",
        "/external/v1/memory/update",
        "/external/v1/people",
        "/external/v1/core-memory",
        "/external/v1/remember",
        "/external/v1/openapi.json",
    }
)
# 整个模块按安全模块处理：只允许改与鉴权无关的键。
UI_PROTECTED_CONFIG_MODULES = frozenset({"visibility"})
# 键名里出现这些词一律视为凭据类配置，面板不得写入。
UI_PROTECTED_CONFIG_TOKENS = ("secret", "password", "passwd", "token", "api_key", "apikey", "credential")


_BOUNDED_JSON_CACHE: contextvars.ContextVar[tuple[Any, dict[str, Any]] | None] = (
    contextvars.ContextVar("_mc_bounded_json_cache", default=None)
)


class PluginPageApi:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._companion_page_bridge = CompanionPageBridge(plugin)
        self._emotion_page_admin_capability = None
        bridge = getattr(plugin, "memory_companion", None)
        binder = getattr(bridge, "bind_emotion_page_api", None)
        if callable(binder):
            try:
                self._emotion_page_admin_capability = binder(self)
            except Exception:
                self._emotion_page_admin_capability = None
        # P13/P9：CSRF 令牌与一次性确认 nonce 只活在内存里，进程重启即全部失效。
        self._csrf_tokens: dict[str, float] = {}
        self._confirm_nonces: dict[str, tuple[str, str, float]] = {}
        # Microscope 排除项分页下钻快照（短 TTL 有界 LRU，仅存内存，不新增表结构）。
        self._search_blocked_snapshots: dict[str, dict[str, Any]] = {}
        # A6：记下真正挂到宿主上的路由，卸载时尽力摘除（宿主不支持时靠入口快速失败兜底）。
        self._registered_routes: list[str] = []
        self._unregistered = False
        self._terminate_hook_installed = False
        self._atlas_service_cache: tuple[int, AtlasService] | None = None
        self._audit_queue: list[tuple[Path, str, int]] = []
        self._audit_queue_lock = threading.Lock()
        self._audit_flush_task: asyncio.Task[Any] | None = None
        self._search_catalog_cache: tuple[Any, dict[str, Any]] | None = None

    def _route_specs(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            ("/ui/capabilities", self.ui_capabilities, ["GET"], "MemoryCompanion UI capability contract"),
            ("/ui-preferences", self.ui_preferences, ["GET"], "MemoryCompanion UI preferences"),
            ("/ui-search-catalog", self.ui_search_catalog, ["GET"], "MemoryCompanion unified search catalog SSOT"),
            (
                "/ui-preferences/save",
                self.ui_preferences_save,
                ["POST"],
                "MemoryCompanion UI preferences write",
            ),
            ("/stats", self.stats, ["GET"], "MemoryCompanion Page stats"),
            ("/people", self.people, ["GET"], "MemoryCompanion people panel cards"),
            (
                "/people/merge-legacy-bots",
                self.people_merge_legacy_bots,
                ["POST"],
                "MemoryCompanion merge legacy person bot records",
            ),
            ("/person", self.person, ["GET"], "MemoryCompanion people panel person detail"),
            ("/person/card-link", self.person_card_link, ["POST"], "MemoryCompanion link private person card"),
            ("/person/weight", self.person_weight_update, ["POST"], "MemoryCompanion people panel person weight update"),
            ("/person/erase", self.person_erase, ["POST"], "MemoryCompanion people panel erase one person"),
            ("/person/unlink", self.person_unlink, ["POST"], "MemoryCompanion people panel unlink one shared memory"),
            ("/buckets", self.buckets, ["GET"], "MemoryCompanion Page buckets"),
            ("/memories", self.memories, ["GET"], "MemoryCompanion Page memories"),
            ("/memories/batch", self.memories_batch, ["POST"], "MemoryCompanion Page batch memory actions"),
            ("/memory", self.memory_detail, ["GET"], "MemoryCompanion Page memory detail"),
            ("/memory/lineage", self.memory_lineage, ["GET"], "MemoryCompanion unified memory lineage graph"),
            ("/recall-traces", self.recall_traces, ["GET"], "MemoryCompanion agentic recall trace ring buffer"),
            ("/memory/update", self.memory_update, ["POST"], "MemoryCompanion Page memory update"),
            ("/memory/remediate", self.memory_remediate, ["POST"], "MemoryCompanion Microscope memory remediation"),
            ("/memory/resummarize", self.memory_resummarize, ["POST"], "MemoryCompanion Page one-click resummarize memory from timeline"),
            ("/memory/rebind-owner", self.memory_rebind_owner, ["POST"], "MemoryCompanion Page memory owner rebind"),
            ("/memory/delete", self.memory_delete, ["POST"], "MemoryCompanion Page memory delete"),
            ("/memory/visibility", self.memory_visibility, ["POST"], "MemoryCompanion Page memory visibility"),
            ("/memory/lifecycle", self.memory_lifecycle, ["POST"], "MemoryCompanion Page memory lifecycle"),
            ("/core-memory", self.core_memory_list, ["GET"], "MemoryCompanion core memory blocks"),
            (
                "/core-memory/distill/preview",
                self.core_memory_distill_preview,
                ["GET"],
                "MemoryCompanion core memory distill preview",
            ),
            (
                "/core-memory/distill",
                self.core_memory_distill,
                ["POST"],
                "MemoryCompanion core memory distill execute",
            ),
            ("/core-memory/upsert", self.core_memory_upsert, ["POST"], "MemoryCompanion core memory upsert"),
            ("/core-memory/delete", self.core_memory_delete, ["POST"], "MemoryCompanion core memory delete"),
            ("/acl", self.acl, ["GET"], "MemoryCompanion Page memory ACL rules"),
            ("/acl/explain", self.acl_explain, ["GET"], "MemoryCompanion Page memory ACL access explain"),
            ("/acl/upsert", self.acl_upsert, ["POST"], "MemoryCompanion Page memory ACL upsert"),
            ("/acl/policy", self.acl_policy, ["POST"], "MemoryCompanion Page memory ACL policy"),
            ("/acl/policy/delete", self.acl_policy_delete, ["POST"], "MemoryCompanion Page memory ACL policy reset"),
            ("/acl/delete", self.acl_delete, ["POST"], "MemoryCompanion Page memory ACL delete"),
            ("/acl/batch", self.acl_batch, ["POST"], "MemoryCompanion Page memory ACL batch dry-run and apply"),
            ("/search", self.search, ["POST"], "MemoryCompanion Page search"),
            ("/search/unified", self.search_unified, ["GET"], "MemoryCompanion unified read-only dual-modal search"),
            ("/search/blocked-items", self.search_blocked_items, ["POST"], "MemoryCompanion Microscope blocked items drill-down"),
            ("/timeline", self.timeline, ["GET"], "MemoryCompanion Page timeline"),
            ("/relations", self.relations, ["GET"], "MemoryCompanion Page relations"),
            ("/graph", self.graph, ["GET"], "MemoryCompanion Page knowledge graph"),
            ("/atlas/overview", self.atlas_overview, ["GET"], "MemoryCompanion Memory Atlas overview"),
            ("/atlas/vector-space", self.atlas_vector_space, ["GET"], "MemoryCompanion Memory Atlas vector space"),
            ("/atlas/graph", self.atlas_graph, ["GET"], "MemoryCompanion Memory Atlas knowledge graph"),
            ("/atlas/ego", self.atlas_ego, ["GET"], "MemoryCompanion Memory Atlas ego subgraph"),
            ("/atlas/probe", self.atlas_probe, ["GET"], "MemoryCompanion Memory Atlas semantic probe"),
            ("/atlas/preview", self.atlas_preview, ["GET"], "MemoryCompanion Memory Atlas hover preview"),
            ("/atlas/pending-intent", self.atlas_pending_intent, ["GET"], "MemoryCompanion Memory Atlas pending navigation intent"),
            ("/atlas/rebuild", self.atlas_rebuild, ["POST"], "MemoryCompanion Memory Atlas cache rebuild"),
            ("/threads", self.threads, ["GET"], "MemoryCompanion Page threads"),
            ("/thread/status", self.thread_status, ["POST"], "MemoryCompanion Page thread status"),
            ("/logs", self.logs, ["GET"], "MemoryCompanion Page injection logs"),
            ("/context/config", self.context_config, ["GET"], "MemoryCompanion Page context config"),
            ("/config/schema", self.config_schema, ["GET"], "MemoryCompanion Page config schema"),
            ("/config/module/update", self.config_module_update, ["POST"], "MemoryCompanion Page config module update"),
            ("/retrieval/config/update", self.retrieval_config_update, ["POST"], "MemoryCompanion Page retrieval config update"),
            ("/operations/diagnostics", self.operations_diagnostics, ["GET"], "MemoryCompanion operations diagnostics"),
            ("/emotion/trace", self.emotion_trace, ["GET"], "MemoryCompanion redacted emotion trace"),
            ("/emotion/traces", self.emotion_traces, ["GET"], "MemoryCompanion redacted emotion trace list"),
            ("/coordination/status", self.coordination_status, ["GET"], "MemoryCompanion safe coordination status"),
            ("/operations/preset", self.operations_preset, ["GET", "POST"], "MemoryCompanion operations preset"),
            ("/performance/tuning", self.performance_tuning, ["GET", "POST"], "MemoryCompanion performance tuning profiles"),
            ("/performance/auto-tune", self.performance_auto_tune, ["GET", "POST"], "MemoryCompanion guardrailed 1-click retrieval auto-tuner"),
            ("/data/export", self.data_export, ["POST"], "MemoryCompanion portable data export"),
            ("/data/import/preview", self.data_import_preview, ["GET"], "MemoryCompanion portable data preview"),
            ("/data/import/run", self.data_import_run, ["POST"], "MemoryCompanion portable data import"),
            ("/conversation-import/capabilities", self.conversation_import_capabilities, ["GET"], "MemoryCompanion historical chat import capabilities"),
            ("/conversation-import/qq/capabilities", self.conversation_import_qq_capabilities, ["GET"], "MemoryCompanion QQ history capabilities"),
            ("/conversation-import/qq/preview", self.conversation_import_qq_preview, ["POST"], "MemoryCompanion QQ history preview"),
            ("/conversation-import/upload", self.conversation_import_upload, ["POST"], "MemoryCompanion historical chat upload"),
            ("/conversation-import/upload/init", self.conversation_import_upload_init, ["POST"], "MemoryCompanion chunked historical chat upload init"),
            ("/conversation-import/upload/chunk", self.conversation_import_upload_chunk, ["POST"], "MemoryCompanion chunked historical chat upload chunk"),
            ("/conversation-import/upload/complete", self.conversation_import_upload_complete, ["POST"], "MemoryCompanion chunked historical chat upload complete"),
            ("/conversation-import/upload/abort", self.conversation_import_upload_abort, ["POST"], "MemoryCompanion chunked historical chat upload abort"),
            ("/conversation-import/local/preview", self.conversation_import_local_preview, ["POST"], "MemoryCompanion whitelisted local historical chat direct preview"),
            ("/conversation-import/telegram/select", self.conversation_import_telegram_select, ["POST"], "MemoryCompanion Telegram multi-chat selection preview"),
            ("/conversation-import/start", self.conversation_import_start, ["POST"], "MemoryCompanion historical chat start"),
            ("/conversation-import/status", self.conversation_import_status, ["GET"], "MemoryCompanion historical chat status"),
            ("/conversation-import/targets", self.conversation_import_targets, ["GET"], "MemoryCompanion historical chat private targets"),
            ("/conversation-import/pause", self.conversation_import_pause, ["POST"], "MemoryCompanion historical chat pause"),
            ("/conversation-import/resume", self.conversation_import_resume, ["POST"], "MemoryCompanion historical chat resume"),
            ("/conversation-import/rebind", self.conversation_import_rebind, ["POST"], "MemoryCompanion historical chat rebind"),
            ("/conversation-import/rollback", self.conversation_import_rollback, ["POST"], "MemoryCompanion historical chat rollback"),
            ("/bots", self.bots, ["GET"], "MemoryCompanion bot memory owners"),
            ("/profiles", self.profiles, ["GET"], "MemoryCompanion Bot Profiles"),
            ("/user-memory-summary", self.user_memory_summary, ["GET"], "MemoryCompanion User Memory workspace summary"),
            ("/portrait/profiles", self.portrait_profiles, ["GET"], "MemoryCompanion unified portrait profiles"),
            ("/portrait/profile", self.portrait_profile, ["GET"], "MemoryCompanion unified portrait governance detail"),
            ("/portrait/govern", self.portrait_govern, ["POST"], "MemoryCompanion unified portrait governance"),
            ("/portrait/migration", self.portrait_migration, ["POST"], "MemoryCompanion portrait migration control"),
            ("/capabilities/bot-personal", self.bot_personal_capabilities, ["GET"], "MemoryCompanion Bot Personal capability"),
            ("/companion/personal-memory", self.companion_personal_memory, ["GET"], "MemoryCompanion Page companion personal memory"),
            ("/companion/personal-photo", self.companion_personal_photo, ["GET"], "MemoryCompanion Page companion personal photo"),
            ("/companion/personal-photo-data", self.companion_personal_photo_data, ["GET"], "MemoryCompanion Page companion personal photo data"),
            ("/maintenance", self.maintenance, ["POST"], "MemoryCompanion Page maintenance"),
            ("/maintenance/sleep", self.sleep_maintenance, ["GET", "POST"], "MemoryCompanion Page sleep maintenance"),
            ("/maintenance/audit/preview", self.audit_preview, ["POST"], "MemoryCompanion memory audit preview"),
            ("/maintenance/audit/status", self.audit_status, ["GET"], "MemoryCompanion memory audit status"),
            ("/maintenance/audit/apply", self.audit_apply, ["POST"], "MemoryCompanion memory audit apply"),
            ("/maintenance/audit/rollback", self.audit_rollback, ["POST"], "MemoryCompanion memory audit rollback"),
            ("/maintenance/mutation-ledger", self.maintenance_mutation_ledger, ["GET"], "MemoryCompanion memory mutation ledger timeline"),
            ("/maintenance/mutation-ledger/rollback", self.maintenance_mutation_ledger_rollback, ["POST"], "MemoryCompanion memory mutation ledger rollback"),
            ("/maintenance/repair_livingmemory_content", self.repair_livingmemory_content, ["POST"], "MemoryCompanion Page repair LivingMemory content"),
            ("/maintenance/repair_group_names", self.repair_group_names, ["POST"], "MemoryCompanion Page repair legacy stringified group names"),
            ("/maintenance/repair-proactive-identity", self.repair_proactive_identity, ["POST"], "MemoryCompanion lossless proactive identity and unknown memory repair"),
            ("/maintenance/livingmemory-orphans/status", self.livingmemory_orphans_status, ["GET"], "MemoryCompanion LivingMemory orphan health and target catalog"),
            ("/maintenance/livingmemory-orphans/claim", self.livingmemory_orphans_claim, ["POST"], "MemoryCompanion preview or claim LivingMemory orphan memories"),
            ("/maintenance/livingmemory-orphans/undo", self.livingmemory_orphans_undo, ["POST"], "MemoryCompanion undo LivingMemory orphan claim batch"),
            ("/maintenance/clear_all", self.clear_all, ["POST"], "MemoryCompanion Page clear all memory data"),
            ("/maintenance/clear_scope", self.clear_scope, ["POST"], "MemoryCompanion Page clear scoped memory data"),
            ("/maintenance/release_summary_batch", self.release_summary_batch, ["POST"], "MemoryCompanion Page release quarantined summary batch"),
            ("/maintenance/summary_batches", self.summary_batches, ["GET"], "MemoryCompanion Page list quarantined summary batches"),
            ("/maintenance/summary_status", self.summary_status, ["GET"], "MemoryCompanion Page read-only recovery waits"),
            ("/maintenance/summary_orphans/preview", self.summary_orphans_preview, ["GET"], "MemoryCompanion Page preview identity-blocked unbatched windows"),
            ("/maintenance/summary_orphans/resolve", self.summary_orphans_resolve, ["POST"], "MemoryCompanion Page archive or reconcile identity-blocked unbatched windows"),
            ("/maintenance/summary_admission", self.summary_admission, ["POST"], "MemoryCompanion Page control summary admission"),
            ("/maintenance/db_health", self.db_health, ["GET"], "MemoryCompanion Page database health snapshot"),
            ("/maintenance/db_optimize", self.db_optimize, ["POST"], "MemoryCompanion Page database shrink and optimize"),
            ("/maintenance/health-clinic/scan", self.health_clinic_scan, ["GET"], "MemoryCompanion Page health clinic read-only scan"),
            ("/maintenance/health-clinic/preview", self.health_clinic_preview, ["POST"], "MemoryCompanion Page health clinic dry-run preview"),
            ("/maintenance/health-clinic/repair", self.health_clinic_repair, ["POST"], "MemoryCompanion Page health clinic backup-first idempotent repair"),
            ("/maintenance/backups", self.maintenance_backups, ["POST"], "MemoryCompanion Page managed SQLite backups"),
            (
                "/maintenance/shadow-embedding",
                self.shadow_embedding_maintenance,
                ["POST"],
                "MemoryCompanion Page shadow embedding rebuild and fingerprint",
            ),
            ("/maintenance/external-api-keys", self.external_api_keys_manage, ["POST"], "MemoryCompanion external API keys and audit console"),
            ("/external/v1/health", self.external_v1_health, ["GET"], "MemoryCompanion scoped external API health"),
            ("/external/v1/scopes", self.external_v1_scopes, ["GET"], "MemoryCompanion scoped external API discovery"),
            ("/external/v1/recall", self.external_v1_recall, ["POST"], "MemoryCompanion scoped external API recall"),
            ("/external/v1/context", self.external_v1_context, ["POST"], "MemoryCompanion scoped external API turn-start context pack"),
            ("/external/v1/timeline", self.external_v1_timeline, ["POST"], "MemoryCompanion scoped external API timeline"),
            ("/external/v1/memory/get", self.external_v1_memory_get, ["POST"], "MemoryCompanion scoped external API memory detail"),
            ("/external/v1/memory/update", self.external_v1_memory_update, ["POST"], "MemoryCompanion scoped external API memory update"),
            ("/external/v1/people", self.external_v1_people, ["POST"], "MemoryCompanion scoped external API people profiles"),
            ("/external/v1/core-memory", self.external_v1_core_memory, ["POST"], "MemoryCompanion scoped external API core memory blocks"),
            ("/external/v1/remember", self.external_v1_remember, ["POST"], "MemoryCompanion scoped external API remember"),
            ("/external/v1/openapi.json", self.external_v1_openapi, ["GET"], "MemoryCompanion scoped external API OpenAPI 3.1 spec"),
            ("/maintenance/prompt-templates", self.prompt_templates, ["POST"], "MemoryCompanion Page prompt template overrides"),
            ("/maintenance/release_summary_batches", self.release_summary_batches, ["POST"], "MemoryCompanion Page bulk release quarantined summary batches"),
            ("/import/livingmemory/preview", self.import_preview, ["GET"], "MemoryCompanion Page import preview"),
            ("/import/livingmemory/run", self.import_run, ["POST"], "MemoryCompanion Page import run"),
            ("/persona-state", self.persona_state, ["GET"], "MemoryCompanion Page persona state"),
            ("/acl/matrix", self.acl_matrix, ["GET"], "MemoryCompanion Page ACL matrix"),
            ("/ui/csrf", self.ui_csrf, ["GET"], "MemoryCompanion UI CSRF token"),
            ("/ui/confirm-nonce", self.ui_confirm_nonce, ["POST"], "MemoryCompanion one-time confirmation nonce"),
            ("/brand-icon/meta", self.brand_icon_meta, ["GET"], "MemoryCompanion custom brand icon metadata"),
            ("/brand-icon", self.brand_icon, ["GET", "POST", "DELETE"], "MemoryCompanion custom brand icon binary and mutation"),
        ]

    def register_routes(self) -> None:
        register = self.plugin.context.register_web_api
        self._registered_routes = []
        for prefix in PAGE_API_PREFIXES:
            for route, handler, methods, desc in self._route_specs():
                # 2.6.0：统一在挂载处包一层授权/确认/审计。保持 _route_specs 的
                # 字面量元组结构不变，既有的 AST 契约测试与直调 handler 的测试
                # 都不受影响；只有真正经 Web API 进来的请求会经过这一层。
                path = f"{prefix}{route}"
                register(
                    path,
                    self._wrap_route(route, handler),
                    methods,
                    desc,
                )
                self._registered_routes.append(path)
        self._install_terminate_hook()

    def _install_terminate_hook(self) -> None:
        """A6：把页面 API 的清理挂到插件 terminate 上（宿主不会替我们清）。

        AstrBot 的 PluginManager._unbind_plugin 只解除事件/指令绑定，不回收
        register_web_api 注册的路由（宿主 context.py:126 与 :723-727），所以
        插件侧只能尽力而为：terminate 时先摘路由、清令牌，再走原 terminate。
        宿主没有反注册接口时，_wrap_route 里的 terminated 快速失败仍然是兜底。
        """
        if getattr(self, "_terminate_hook_installed", False):
            return
        original = getattr(self.plugin, "terminate", None)
        if not callable(original):
            return
        api = self

        async def terminate_with_page_cleanup(*args: Any, **kwargs: Any):
            try:
                api.unregister_routes()
            except Exception as exc:  # pragma: no cover - 清理失败不能挡住卸载
                logger.warning("页面路由清理失败: %s", exc)
            return await original(*args, **kwargs)

        try:
            setattr(self.plugin, "terminate", terminate_with_page_cleanup)
        except Exception:  # pragma: no cover - 实例不允许赋值时放弃
            return
        self._terminate_hook_installed = True

    def unregister_routes(self) -> None:
        """Best-effort 反注册：摘掉本插件的 /page 路由并丢弃内存中的令牌。

        幂等：重复调用只做一次。宿主没有提供反注册 API 时返回已摘除数量 0，
        由 _wrap_route 的 terminated 分支继续兜底（见 _install_terminate_hook）。
        """
        if getattr(self, "_unregistered", False):
            return
        self._unregistered = True
        self._csrf_tokens.clear()
        self._confirm_nonces.clear()
        try:
            self._flush_audit_batch_sync()
        except Exception:
            pass
        self._shutdown_atlas_service()
        context = getattr(self.plugin, "context", None)
        removed = 0
        for path in list(getattr(self, "_registered_routes", [])):
            for attribute in ("unregister_web_api", "remove_web_api", "unregister_route"):
                remover = getattr(context, attribute, None)
                if not callable(remover):
                    continue
                try:
                    remover(path)
                    removed += 1
                except Exception as exc:  # pragma: no cover - 宿主实现差异
                    logger.warning("反注册页面路由 %s 失败: %s", path, exc)
                break
        self._registered_routes = []
        if removed:
            logger.info("已从宿主摘除 %s 条页面路由", removed)
        else:
            logger.warning("宿主未提供页面路由反注册接口，只能依赖 terminated 快速失败")


    # ---- 2.6.0 面板授权、确认与访问审计 ---------------------------------
    def _endpoint_policy(self, route: str, method: str = "") -> dict[str, str]:
        """给路由分档：read 只读 / write 会改数据 / dangerous 需确认。

        未登记的路由按 dangerous 处理（fail closed）：新增路由忘了分类时，
        宁可要求确认并打日志，也不能默认放行写入。
        """
        verb = (method or "").upper()
        if route in UI_DANGEROUS_ENDPOINTS:
            return {
                "policy": "dangerous",
                "reason": UI_DANGEROUS_REASONS.get(route, "危险操作，需要确认"),
            }
        if verb and verb != "GET" and route in UI_WRITE_ENDPOINTS:
            return {"policy": "write", "reason": "会修改持久数据"}
        if route in UI_READ_ENDPOINTS:
            return {"policy": "read", "reason": "只读查询"}
        if route in UI_WRITE_ENDPOINTS:
            return {"policy": "write", "reason": "会修改持久数据"}
        logger.warning("页面路由 %s 未登记权限档位，按 dangerous 处理", route)
        return {
            "policy": "dangerous",
            "reason": "未登记的路由默认按危险操作处理",
        }

    def _expected_confirmation(
        self, route: str, payload: dict[str, Any]
    ) -> tuple[str, str]:
        """返回 (期望的 confirm 文本, 供审计的目标标识)。"""
        rule = UI_CONFIRMATION_RULES.get(route)
        if rule is None:
            return f"{UI_CONFIRM_PREFIX}:{route}", ""
        kind, keys = rule
        if kind == "CLEAR_ALL":
            return "CLEAR:all", "all"
        value = ""
        for key in keys:
            value = clean_text(payload.get(key), 160)
            if value:
                break
        if not value:
            return "", ""
        if kind == "DELETE":
            return f"DELETE:{value}", value
        if kind == "ERASE":
            return f"ERASE:{value}", value
        return f"CLEAR:{value}", value

    def _confirmation_required_response(self, route: str):
        body = {
            "success": False,
            "status": "error",
            "error": "confirm_required",
            "message": "这个操作需要确认：请在面板里重新操作一次（confirm 缺失或不匹配）。",
            "route": route,
        }
        response = jsonify(body)
        response.status_code = 400
        return response

    @staticmethod
    def _csrf_required_response():
        response = jsonify(
            {
                "success": False,
                "status": "error",
                "error": "csrf_required",
                "message": "写操作需要 CSRF 令牌：请先 GET /ui/csrf 获取，再放进 X-CSRF-Token 头。(csrf_required)",
            }
        )
        response.status_code = 403
        return response

    @staticmethod
    def _admin_required_response():
        response = jsonify(
            {
                "success": False,
                "status": "error",
                "error": "admin_required",
                "message": "这个操作只允许 AstrBot 面板的管理员账号执行。",
            }
        )
        response.status_code = 403
        return response

    def _prune_csrf_tokens(self) -> None:
        now = time.monotonic()
        for token, expires_at in list(self._csrf_tokens.items()):
            if expires_at < now:
                self._csrf_tokens.pop(token, None)

    def _issue_csrf_token(self) -> tuple[str, int]:
        self._prune_csrf_tokens()
        while len(self._csrf_tokens) >= UI_CSRF_MAX_TOKENS:
            oldest = next(iter(self._csrf_tokens))
            self._csrf_tokens.pop(oldest, None)
        token = secrets.token_urlsafe(24)
        self._csrf_tokens[token] = time.monotonic() + UI_CSRF_TTL_SECONDS
        return token, UI_CSRF_TTL_SECONDS

    @staticmethod
    def _request_header(name: str) -> str:
        try:
            headers = getattr(request, "headers", None)
        except RuntimeError:
            return ""
        if headers is None:
            return ""
        try:
            value = headers.get(name)
            if not value:
                value = headers.get(name.lower())
        except Exception:
            return ""
        return clean_text(value, 300)

    def _request_csrf_token(self, payload: dict[str, Any]) -> str:
        """令牌优先取请求头；桥接通道无法加头时退化为 body 字段。"""
        token = self._request_header(UI_CSRF_HEADER)
        if token:
            return token
        return clean_text(payload.get("csrf_token"), 200)

    def _is_browser_context(self) -> bool:
        """浏览器发起的请求一定带 Origin 或 Referer；命令行/桥接调用通常没有。

        测试与本地脚本的请求桩没有 headers 属性，按非浏览器上下文处理——
        CSRF 保护的是被浏览器自动带上凭据的请求，非浏览器客户端不属于这个面。
        """
        try:
            headers = getattr(request, "headers", None)
        except RuntimeError:
            return False
        if headers is None:
            return False
        for name in ("Origin", "Referer"):
            if self._request_header(name):
                return True
        return False

    def _require_csrf(self, payload: dict[str, Any]):
        """写档的统一 CSRF 关口：返回响应表示拒绝，返回 None 表示放行。"""
        token = self._request_csrf_token(payload)
        if token:
            self._prune_csrf_tokens()
            expires_at = self._csrf_tokens.get(token)
            if expires_at is not None and expires_at >= time.monotonic():
                return None
            return self._csrf_required_response()
        if self._is_browser_context():
            return self._csrf_required_response()
        return None

    def _dashboard_admin_state(self) -> str:
        """返回 allowed / denied / unavailable。

        allowed：宿主注入的面板用户就是配置里的 dashboard.username。
        denied：宿主注入了一个用户但不是管理员。
        unavailable：宿主没有注入用户（命令行/测试）或没配置管理员账号——
        这时不能把所有人挡在门外，保持原有可用性并打 warning。
        """
        bound_request = astrbot_web_request
        if bound_request is None:
            return "unavailable"
        try:
            username = clean_text(bound_request.username, 160)
        except Exception:
            return "unavailable"
        context = getattr(self.plugin, "context", None)
        config_getter = getattr(context, "get_config", None)
        if not callable(config_getter):
            return "unavailable"
        try:
            config = config_getter()
        except Exception:
            return "unavailable"
        dashboard = config.get("dashboard") if isinstance(config, dict) else None
        expected_username = clean_text(
            dashboard.get("username") if isinstance(dashboard, dict) else "",
            160,
        )
        if not expected_username:
            return "unavailable"
        if username and username == expected_username:
            return "allowed"
        return "denied"

    def _require_dashboard_admin(self, route: str, method: str):
        """写档的统一管理员关口（P7/P9/P10/P13）。"""
        state = self._dashboard_admin_state()
        if state == "allowed":
            return None
        if state == "denied":
            return self._admin_required_response()
        logger.warning(
            "页面写路由 %s %s 无法校验面板管理员身份，按未启用面板鉴权放行",
            method,
            route,
        )
        return None

    def _prune_confirm_nonces(self) -> None:
        now = time.monotonic()
        for nonce, record in list(self._confirm_nonces.items()):
            if record[2] < now:
                self._confirm_nonces.pop(nonce, None)

    def _issue_confirmation_nonce(
        self, route: str, payload: dict[str, Any]
    ) -> tuple[str, int] | None:
        """为一次危险操作签发一次性确认串：<canonical>:<nonce>。"""
        expected, _target = self._expected_confirmation(route, payload)
        if not expected:
            return None
        self._prune_confirm_nonces()
        while len(self._confirm_nonces) >= UI_CONFIRM_NONCE_MAX_ENTRIES:
            oldest = next(iter(self._confirm_nonces))
            self._confirm_nonces.pop(oldest, None)
        nonce = secrets.token_hex(UI_CONFIRM_NONCE_HEX_CHARS // 2)
        self._confirm_nonces[nonce] = (
            route,
            expected,
            time.monotonic() + UI_CONFIRM_NONCE_TTL_SECONDS,
        )
        return f"{expected}:{nonce}", UI_CONFIRM_NONCE_TTL_SECONDS

    def _consume_confirmation_nonce(self, route: str, expected: str, provided: str) -> bool:
        """校验并作废一次性 nonce；路由或确认串不匹配一律拒绝。"""
        prefix = f"{expected}:"
        if not provided.startswith(prefix):
            return False
        nonce = provided[len(prefix):].strip()
        if len(nonce) != UI_CONFIRM_NONCE_HEX_CHARS:
            return False
        if any(character not in "0123456789abcdef" for character in nonce):
            return False
        record = self._confirm_nonces.pop(nonce, None)
        if record is None:
            return False
        recorded_route, recorded_expected, expires_at = record
        if recorded_route != route or recorded_expected != expected:
            return False
        return expires_at >= time.monotonic()

    def _confirmation_text(self, payload: dict[str, Any]) -> str:
        """剥掉一次性 nonce 后缀，供 handler 内部做直调防护比对。"""
        text = clean_text(payload.get("confirm"), 200)
        if ":" not in text:
            return text
        head, _separator, tail = text.rpartition(":")
        if len(tail) == UI_CONFIRM_NONCE_HEX_CHARS and all(
            character in "0123456789abcdef" for character in tail
        ):
            return head
        return text

    @staticmethod
    def _is_protected_config_key(module: str, key: str) -> bool:
        """P8：面板不能改的安全键。"""
        module_name = clean_text(module, 80)
        key_name = clean_text(key, 120)
        if not key_name:
            return True
        dotted = f"{module_name}.{key_name}".strip(".")
        if dotted in UI_PROTECTED_CONFIG_KEYS:
            return True
        lowered = key_name.lower()
        quota_keys = {"daily_max_tokens", "max_tokens", "prompt_max_tokens", "budget_tokens"}
        if lowered not in quota_keys and any(token in lowered for token in UI_PROTECTED_CONFIG_TOKENS):
            return True
        if module_name in UI_PROTECTED_CONFIG_MODULES:
            # visibility 整块都在回答"谁能看到什么"，面板一律只读。
            return True
        return False
    def _require_confirmation(self, route: str, payload: dict[str, Any]):
        """危险端点的统一关口。返回响应表示拒绝，返回 None 表示放行。

        P9：浏览器上下文必须带一次性 nonce（"<canonical>:<nonce>"），固定确认串
        只在非浏览器上下文（测试、命令行、本地桥接）继续接受，避免把"公开可推
        的固定串"当成唯一防线。
        """
        expected, _target = self._expected_confirmation(route, payload)
        if not expected:
            return self._confirmation_required_response(route)
        provided = clean_text(payload.get("confirm"), 200)
        if not provided:
            return self._confirmation_required_response(route)
        if provided == expected:
            if not self._is_browser_context():
                return None
            return self._confirmation_required_response(route)
        if self._consume_confirmation_nonce(route, expected, provided):
            return None
        return self._confirmation_required_response(route)

    @staticmethod
    def _audit_target(payload: dict[str, Any], fallback: str = "") -> str:
        for key in ("id", "memory_id", "user_id", "batch_id", "group_id",
                    "entity_id", "session_id", "target_id", "template_id", "path"):
            value = clean_text(payload.get(key), 160)
            if value:
                return value
        ids = payload.get("ids")
        if isinstance(ids, list) and ids:
            action = clean_text(payload.get("action"), 40) or "batch"
            return clean_text(f"{action}:{len(ids)}", 160)
        return clean_text(fallback, 160)

    def _page_data_dir(self) -> Path | None:
        data_dir = getattr(getattr(self.plugin, "service", None), "data_dir", "")
        text = str(data_dir or "").strip()
        if not text:
            return None
        return Path(text)

    def _audit_page_access(
        self,
        route: str,
        method: str,
        policy: str,
        outcome: str,
        target: str = "",
    ) -> None:
        """将 /page 访问日志入队等待后台线程批刷，避免阻塞主事件循环与并发轮转冲突。"""
        data_dir = self._page_data_dir()
        if data_dir is None:
            return
        line = json.dumps(
            {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "route": route,
                "method": method,
                "policy": policy,
                "outcome": outcome,
                "target": target,
            },
            ensure_ascii=False,
        )
        with self._audit_queue_lock:
            self._audit_queue.append((data_dir, line, int(PAGE_ACCESS_LOG_ROTATE_BYTES)))

    def _flush_audit_batch_sync(self) -> int:
        """在工作线程中串行加锁批量落盘访问日志，Windows 轮转遇短暂占用自动退避重试。"""
        with self._audit_queue_lock:
            if not self._audit_queue:
                return 0
            pending = self._audit_queue
            self._audit_queue = []

        written = 0
        grouped: dict[Path, list[tuple[str, int]]] = {}
        for data_dir, line, rotate_bytes in pending:
            grouped.setdefault(data_dir, []).append((line, rotate_bytes))

        for data_dir, entries in grouped.items():
            log_path = data_dir / PAGE_ACCESS_LOG_NAME
            file_lock = _get_audit_file_lock(log_path)
            with file_lock:
                try:
                    data_dir.mkdir(parents=True, exist_ok=True)
                    rotate_limit = min(max(1, limit) for _line, limit in entries)
                    try:
                        if (
                            log_path.exists()
                            and log_path.stat().st_size > rotate_limit
                        ):
                            rotated_path = log_path.with_name(log_path.name + ".1")
                            for attempt in range(4):
                                try:
                                    log_path.replace(rotated_path)
                                    break
                                except PermissionError:
                                    if attempt >= 3:
                                        raise
                                    time.sleep(0.01 * (attempt + 1))
                    except OSError as exc:
                        logger.warning("page_access.log 轮转失败: %s", exc)
                    chunk = "".join(line + "\n" for line, _limit in entries)
                    with log_path.open("a", encoding="utf-8") as handle:
                        handle.write(chunk)
                    written += len(entries)
                except OSError as exc:
                    logger.warning("page_access.log 写入失败: %s", exc)
                except Exception as exc:  # pragma: no cover - 审计不能影响业务
                    logger.warning("page_access.log 写入异常: %s", exc)
        return written

    async def flush_audit_log(self) -> int:
        """等待并刷新当前排队中的全部面板访问审计日志。"""
        task = getattr(self, "_audit_flush_task", None)
        if task is not None and not task.done():
            try:
                await task
            except Exception:
                pass
        with self._audit_queue_lock:
            has_pending = bool(self._audit_queue)
        if not has_pending:
            return 0
        return await asyncio.to_thread(self._flush_audit_batch_sync)

    def _schedule_coalesced_audit_flush(self) -> None:
        existing = getattr(self, "_audit_flush_task", None)
        if existing is not None and not existing.done():
            return
        with self._audit_queue_lock:
            qlen = len(self._audit_queue)
        delay = 0.0 if qlen >= _AUDIT_BATCH_IMMEDIATE_THRESHOLD else _AUDIT_BATCH_FLUSH_DELAY_SECONDS

        async def _runner() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                while True:
                    with self._audit_queue_lock:
                        if not self._audit_queue:
                            return
                    await asyncio.to_thread(self._flush_audit_batch_sync)
            except Exception as exc:  # pragma: no cover - 审计不能影响业务
                logger.warning("page_access.log 异步批刷异常: %s", exc)

        try:
            self._audit_flush_task = asyncio.create_task(_runner())
        except RuntimeError:
            self._flush_audit_batch_sync()

    async def _flush_audit_after_request(self, route: str, policy: str, outcome: str) -> None:
        with self._audit_queue_lock:
            if not self._audit_queue:
                return
        if route in _AUDIT_BATCH_COALESCED_ROUTES and outcome == "ok":
            self._schedule_coalesced_audit_flush()
            return
        await asyncio.to_thread(self._flush_audit_batch_sync)

    def _wrap_route(self, route: str, handler: Any):
        """所有页面请求的唯一入口：分档 -> 危险确认 -> 执行 -> 异步审计。"""

        async def guarded(*args: Any, **kwargs: Any):
            # A6：宿主不能反注册已经挂上的 web api，插件 terminate 之后这些路由仍存在。
            # 所以入口必须自己快速失败，不能再去碰已经关掉的服务和数据库。
            if getattr(self.plugin, "terminated", False) or getattr(
                self, "_unregistered", False
            ):
                response = jsonify(
                    {
                        "success": False,
                        "error": "plugin_terminated",
                        "message": "插件已卸载，页面接口不再提供服务。",
                    }
                )
                response.status_code = 503
                return response
            method = str(getattr(request, "method", "GET") or "GET").upper()
            policy = self._endpoint_policy(route, method)
            payload: dict[str, Any] = {}
            target = ""
            is_external_api = route in UI_EXTERNAL_API_ENDPOINTS
            is_sensitive_read = not is_external_api and route in UI_SENSITIVE_READ_ENDPOINTS
            mutating = (
                not is_external_api
                and method != "GET"
                and policy["policy"] in {"write", "dangerous"}
            )
            requires_csrf = not is_external_api and (method == "POST" or mutating)
            requires_admin = mutating or is_sensitive_read
            requires_confirmation = not is_external_api and policy["policy"] == "dangerous"
            content_type = self._request_header("Content-Type").lower()
            body_limit = self._route_body_size_limit(route, content_type)
            if body_limit is not None:
                ok, err_resp = self._check_request_content_length(body_limit)
                if not ok:
                    self._audit_page_access(
                        route, method, policy["policy"], "payload_too_large", ""
                    )
                    return err_resp
            is_non_json_chunk = route == "/conversation-import/upload/chunk" and (
                "application/octet-stream" in content_type
                or "multipart/form-data" in content_type
            )
            bounded_cache_token: contextvars.Token[Any] | None = None
            try:
                if requires_csrf or requires_confirmation:
                    if is_non_json_chunk:
                        payload = {}
                    elif body_limit is not None:
                        bounded_payload, err_resp = await self._read_bounded_json(body_limit)
                        if err_resp is not None:
                            self._audit_page_access(
                                route, method, policy["policy"], "payload_too_large", ""
                            )
                            return err_resp
                        payload = bounded_payload if isinstance(bounded_payload, dict) else {}
                        bounded_cache_token = _BOUNDED_JSON_CACHE.set((request, payload))
                    else:
                        try:
                            payload = await self._json()
                        except Exception:
                            payload = {}
                        if not isinstance(payload, dict):
                            payload = {}
                    target = self._audit_target(payload)
                if requires_csrf:
                    # P13：写档先过 CSRF；P7/P9/P10：再过管理员身份。
                    rejected = self._require_csrf(payload)
                    if rejected is not None:
                        self._audit_page_access(
                            route, method, policy["policy"], "csrf_required", target
                        )
                        await self._flush_audit_after_request(route, policy["policy"], "csrf_required")
                        return rejected
                if requires_admin:
                    rejected = self._require_dashboard_admin(route, method)
                    if rejected is not None:
                        self._audit_page_access(
                            route, method, policy["policy"], "admin_required", target
                        )
                        await self._flush_audit_after_request(route, policy["policy"], "admin_required")
                        return rejected
                if requires_confirmation:
                    rejected = self._require_confirmation(route, payload)
                    if rejected is not None:
                        self._audit_page_access(
                            route, method, policy["policy"], "confirm_required", target
                        )
                        await self._flush_audit_after_request(route, policy["policy"], "confirm_required")
                        return rejected
                try:
                    response = await handler(*args, **kwargs)
                except Exception:
                    self._audit_page_access(
                        route, method, policy["policy"], "exception", target
                    )
                    await self._flush_audit_after_request(route, policy["policy"], "exception")
                    raise
            finally:
                if bounded_cache_token is not None:
                    _BOUNDED_JSON_CACHE.reset(bounded_cache_token)
            status_code = getattr(response, "status_code", 200) or 200
            try:
                outcome = "ok" if int(status_code) < 400 else "error"
            except (TypeError, ValueError):
                outcome = "ok"
            self._audit_page_access(route, method, policy["policy"], outcome, target)
            await self._flush_audit_after_request(route, policy["policy"], outcome)
            return response

        guarded.__name__ = getattr(handler, "__name__", "page_api_handler")
        guarded.__doc__ = getattr(handler, "__doc__", None)
        return guarded

    async def ui_csrf(self):
        """P13：下发短 TTL 的 CSRF 令牌，写操作要带 X-CSRF-Token（或 body.csrf_token）。"""
        token, expires_in = self._issue_csrf_token()
        return self._ok(
            {"token": token, "expires_in": expires_in, "header": UI_CSRF_HEADER}
        )

    async def ui_confirm_nonce(self):
        """P9：为一次危险操作签发一次性确认串 <canonical>:<nonce>。

        前端先取 nonce，再把它放进 confirm 字段；服务端校验通过后立刻作废，
        所以同一个确认串不能重放，也无法从路由名推出来。
        """
        payload = await self._json()
        route = clean_text(payload.get("route"), 200)
        if not route:
            return self._err("route is required", 400)
        if route not in UI_DANGEROUS_ENDPOINTS:
            return self._err("route does not need a confirmation nonce", 400)
        inner = payload.get("payload")
        if not isinstance(inner, dict):
            inner = {}
        issued = self._issue_confirmation_nonce(route, inner)
        if issued is None:
            return self._err("route cannot be confirmed", 400)
        confirm, expires_in = issued
        return self._ok({"confirm": confirm, "expires_in": expires_in})

    async def ui_capabilities(self):
        routes = self._route_specs()
        endpoint_views: dict[str, list[str]] = {}
        for view, endpoints in UI_VIEW_ENDPOINTS.items():
            for endpoint in endpoints:
                endpoint_views.setdefault(endpoint, []).append(view)
        return self._ok(
            {
                "contract_version": UI_CONTRACT_VERSION,
                "modes": list(UI_MODES),
                "views": [
                    {"id": view, "endpoints": list(endpoints)}
                    for view, endpoints in UI_VIEW_ENDPOINTS.items()
                ],
                "endpoints": [
                    {
                        "path": path,
                        "methods": list(methods),
                        "description": description,
                        "exposure": UI_ENDPOINT_EXPOSURE.get(path, {}).get("exposure", "visible"),
                        "reason": UI_ENDPOINT_EXPOSURE.get(path, {}).get("reason", "面板直接功能"),
                        "views": endpoint_views.get(path, []),
                        "dangerous": path in UI_DANGEROUS_ENDPOINTS,
                        "policy": self._endpoint_policy(path)["policy"],
                    }
                    for path, _handler, methods, description in routes
                ],
            }
        )

    async def ui_preferences(self):
        """拓展页首屏要用的偏好：走哪套界面 + 用哪套配色。

        ``palette`` 必须在这里返回，而不是让面板自己再去读配置：``index.html`` 是在
        跳转**之前**调这个端点的，拿到就能先把 ``data-palette`` 打到 ``<html>`` 上，
        于是配色在第一帧就是对的，不会有「先紫后青」那种闪。

        GET 只读；POST 落盘深色/浅色偏好。浏览器 localStorage 在某些 WebView 里
        会被清掉，主题偏好因此改存插件数据目录，下次打开仍能恢复。
        """
        config = self.plugin.service.config
        style = clean_text(config.get("appearance.ui_style", "人物"), 20).lower()
        if style in {"modern", "new", "新版", "cinema", "三维终端", "三维"}:
            ui_style = "modern"
        elif style in {"legacy", "console", "classic", "旧版", "控制台"}:
            ui_style = "legacy"
        else:
            ui_style = "people"
        theme_name = str(config.get("appearance.theme", DEFAULT_THEME_NAME))
        saved = self._read_ui_preferences()
        dark_mode_saved = isinstance(saved.get("dark_mode"), bool)
        dark_mode = saved["dark_mode"] if dark_mode_saved else True
        density_raw = str(saved.get("density") or "comfortable").strip().lower()
        density = density_raw if density_raw in UI_DENSITY_VALUES else "comfortable"
        custom_css = sanitize_custom_css(saved.get("custom_css", ""))
        readiness_bar_dismissed = (
            saved["readiness_bar_dismissed"]
            if isinstance(saved.get("readiness_bar_dismissed"), bool)
            else False
        )
        tour_seen = (
            saved["tour_seen"]
            if isinstance(saved.get("tour_seen"), bool)
            else False
        )
        colorway_raw = str(saved.get("atlas_star_colorway") or "").strip().lower()
        atlas_star_colorway = (
            colorway_raw if colorway_raw in UI_ATLAS_COLORWAY_VALUES else ""
        )
        raw_atlas_defaults = saved.get("atlas_defaults")
        atlas_defaults_saved = isinstance(raw_atlas_defaults, dict) and len(raw_atlas_defaults) > 0
        raw_defaults_v = saved.get("atlas_defaults_v")
        saved_defaults_v = (
            raw_defaults_v
            if isinstance(raw_defaults_v, int) and not isinstance(raw_defaults_v, bool)
            else 1
        )
        atlas_defaults, _ = normalize_atlas_defaults(raw_atlas_defaults, strict=False)
        if atlas_defaults_saved and saved_defaults_v < ATLAS_DEFAULTS_SCHEMA_VERSION and atlas_defaults.get("show_hulls") is True:
            atlas_defaults["show_hulls"] = False
        if atlas_star_colorway and not (
            isinstance(raw_atlas_defaults, dict) and "star_colorway" in raw_atlas_defaults
        ):
            mapped_cw = "observatory" if atlas_star_colorway == "classic" else atlas_star_colorway
            atlas_defaults["star_colorway"] = mapped_cw
        elif not atlas_star_colorway and atlas_defaults_saved:
            atlas_star_colorway = atlas_defaults["star_colorway"]
        return self._ok(
            {
                "ui_style": ui_style,
                "palette": self._theme_key(theme_name),
                "theme": theme_name,
                "dark_mode": bool(dark_mode),
                "dark_mode_saved": dark_mode_saved,
                "density": density,
                "custom_css": custom_css,
                "readiness_bar_dismissed": readiness_bar_dismissed,
                "tour_seen": tour_seen,
                "atlas_star_colorway": atlas_star_colorway,
                "atlas_defaults": atlas_defaults,
                "atlas_defaults_saved": atlas_defaults_saved,
                "atlas_defaults_v": ATLAS_DEFAULTS_SCHEMA_VERSION,
                "available_palettes": list(THEME_NAME_TO_KEY.keys()),
            }
        )

    async def ui_preferences_save(self):
        """落盘面板外观、状态条、导览与星图启动偏好。

        单独一个 POST 路由而不是给 ``/ui-preferences`` 加方法：AstrBot 的
        ``register_web_api`` 只在「路由 + 方法列表完全相同」时替换旧条目，改了方法
        列表会在重载后留下旧 GET 条目，请求先命中旧 handler 直接 503。
        """
        payload = await self._json()
        prefs = self._read_ui_preferences()
        updated = False
        result: dict[str, Any] = {}

        if "dark_mode" in payload:
            dark_mode = payload.get("dark_mode")
            if not isinstance(dark_mode, bool):
                return self._err("dark_mode must be a boolean", 400)
            prefs["dark_mode"] = dark_mode
            result["dark_mode"] = dark_mode
            updated = True

        if "density" in payload:
            density = str(payload.get("density") or "").strip().lower()
            if density not in UI_DENSITY_VALUES:
                return self._err("density must be 'comfortable' or 'compact'", 400)
            prefs["density"] = density
            result["density"] = density
            updated = True

        if "custom_css" in payload:
            raw_css = payload.get("custom_css")
            if not isinstance(raw_css, str):
                return self._err("custom_css must be a string", 400)
            sanitized = sanitize_custom_css(raw_css)
            prefs["custom_css"] = sanitized
            result["custom_css"] = sanitized
            result["css_sanitized"] = sanitized != raw_css.strip()
            updated = True

        if "readiness_bar_dismissed" in payload:
            dismissed = payload.get("readiness_bar_dismissed")
            if not isinstance(dismissed, bool):
                return self._err("readiness_bar_dismissed must be a boolean", 400)
            prefs["readiness_bar_dismissed"] = dismissed
            result["readiness_bar_dismissed"] = dismissed
            updated = True

        if "tour_seen" in payload:
            tour_seen = payload.get("tour_seen")
            if not isinstance(tour_seen, bool):
                return self._err("tour_seen must be a boolean", 400)
            prefs["tour_seen"] = tour_seen
            result["tour_seen"] = tour_seen
            updated = True
        reset_atlas_defaults = payload.get("reset_atlas_defaults")
        if "reset_atlas_defaults" in payload:
            if not isinstance(reset_atlas_defaults, bool):
                return self._err("reset_atlas_defaults must be a boolean", 400)
            if reset_atlas_defaults:
                prefs.pop("atlas_defaults", None)
                prefs["atlas_defaults_v"] = ATLAS_DEFAULTS_SCHEMA_VERSION
                prefs["atlas_star_colorway"] = ""
                result["atlas_defaults"] = dict(ATLAS_DISPLAY_FACTORY_DEFAULTS)
                result["atlas_defaults_saved"] = False
                result["atlas_defaults_v"] = ATLAS_DEFAULTS_SCHEMA_VERSION
                result["atlas_star_colorway"] = ""
                updated = True

        if "atlas_defaults" in payload and not reset_atlas_defaults:
            raw_defaults = payload.get("atlas_defaults")
            if raw_defaults is None:
                prefs.pop("atlas_defaults", None)
                prefs["atlas_defaults_v"] = ATLAS_DEFAULTS_SCHEMA_VERSION
                if "atlas_star_colorway" not in payload:
                    prefs["atlas_star_colorway"] = ""
                    result["atlas_star_colorway"] = ""
                result["atlas_defaults"] = dict(ATLAS_DISPLAY_FACTORY_DEFAULTS)
                result["atlas_defaults_saved"] = False
                result["atlas_defaults_v"] = ATLAS_DEFAULTS_SCHEMA_VERSION
                updated = True
            else:
                existing_defaults = prefs.get("atlas_defaults")
                existing_base = dict(existing_defaults) if isinstance(existing_defaults, dict) else None
                raw_saved_v = prefs.get("atlas_defaults_v")
                saved_v = (
                    raw_saved_v
                    if isinstance(raw_saved_v, int) and not isinstance(raw_saved_v, bool)
                    else 1
                )
                if (
                    existing_base is not None
                    and saved_v < ATLAS_DEFAULTS_SCHEMA_VERSION
                    and existing_base.get("show_hulls") is True
                    and (not isinstance(raw_defaults, dict) or "show_hulls" not in raw_defaults)
                ):
                    existing_base["show_hulls"] = False
                normalized, err = normalize_atlas_defaults(
                    raw_defaults,
                    base=existing_base,
                    strict=True,
                )
                if err:
                    return self._err(err, 400)
                prefs["atlas_defaults"] = normalized
                prefs["atlas_defaults_v"] = ATLAS_DEFAULTS_SCHEMA_VERSION
                result["atlas_defaults"] = normalized
                result["atlas_defaults_saved"] = True
                result["atlas_defaults_v"] = ATLAS_DEFAULTS_SCHEMA_VERSION
                if "atlas_star_colorway" not in payload:
                    prefs["atlas_star_colorway"] = normalized["star_colorway"]
                    result["atlas_star_colorway"] = normalized["star_colorway"]
                updated = True

        if "atlas_star_colorway" in payload:
            raw_colorway = payload.get("atlas_star_colorway")
            if not isinstance(raw_colorway, str):
                return self._err("atlas_star_colorway must be a string", 400)
            colorway = raw_colorway.strip().lower()
            if colorway and colorway not in UI_ATLAS_COLORWAY_VALUES:
                return self._err(
                    "atlas_star_colorway must be one of observatory, archival_ivory, spectrum, obsidian_gold, classic, or empty",
                    400,
                )
            prefs["atlas_star_colorway"] = colorway
            result["atlas_star_colorway"] = colorway
            if (
                "atlas_defaults" not in payload
                and not reset_atlas_defaults
                and isinstance(prefs.get("atlas_defaults"), dict)
            ):
                mapped_cw = "observatory" if colorway in {"", "classic"} else colorway
                prefs["atlas_defaults"]["star_colorway"] = mapped_cw
            updated = True

        if not updated:
            return self._err(
                "dark_mode, density, custom_css, readiness_bar_dismissed, tour_seen, atlas_star_colorway, atlas_defaults, or reset_atlas_defaults is required",
                400,
            )

        self._write_ui_preferences(prefs)
        self._search_catalog_cache = None
        if "dark_mode" not in result and isinstance(prefs.get("dark_mode"), bool):
            result["dark_mode"] = prefs["dark_mode"]
        if "density" not in result:
            saved_density = str(prefs.get("density") or "comfortable").strip().lower()
            result["density"] = saved_density if saved_density in UI_DENSITY_VALUES else "comfortable"
        if "custom_css" not in result:
            result["custom_css"] = sanitize_custom_css(prefs.get("custom_css", ""))
        if "readiness_bar_dismissed" not in result:
            result["readiness_bar_dismissed"] = (
                prefs["readiness_bar_dismissed"]
                if isinstance(prefs.get("readiness_bar_dismissed"), bool)
                else False
            )
        if "tour_seen" not in result:
            result["tour_seen"] = (
                prefs["tour_seen"]
                if isinstance(prefs.get("tour_seen"), bool)
                else False
            )
        if "atlas_defaults" not in result:
            raw_saved_def = prefs.get("atlas_defaults")
            clean_def, _ = normalize_atlas_defaults(raw_saved_def, strict=False)
            result["atlas_defaults"] = clean_def
            result["atlas_defaults_saved"] = isinstance(raw_saved_def, dict) and len(raw_saved_def) > 0
        if "atlas_star_colorway" not in result:
            saved_cw = str(prefs.get("atlas_star_colorway") or "").strip().lower()
            result["atlas_star_colorway"] = saved_cw if saved_cw in UI_ATLAS_COLORWAY_VALUES else ""
        return self._ok(result)

    def _search_catalog_cache_key(self) -> tuple[Any, ...]:
        """Compute lightweight cache key for GET /ui-search-catalog (<0.1ms, zero write lock)."""
        cfg = getattr(getattr(self.plugin, "service", None), "config", None)
        raw_cfg = getattr(cfg, "raw", None) if cfg is not None else None
        prefs_mtime = 0
        prefs_path = self._ui_preferences_path()
        if prefs_path is not None:
            try:
                prefs_mtime = prefs_path.stat().st_mtime_ns
            except OSError:
                prefs_mtime = 0
        schema_path = Path(__file__).resolve().parent / "_conf_schema.json"
        try:
            schema_mtime = schema_path.stat().st_mtime_ns
        except OSError:
            schema_mtime = 0
        return (id(raw_cfg), schema_mtime, prefs_mtime)

    @classmethod
    def _walk_schema_leaves_with_depth(
        cls,
        items_obj: dict[str, Any],
        prefix: str = "",
        depth: int = 1,
    ) -> list[tuple[str, str, dict[str, Any], int]]:
        leaves: list[tuple[str, str, dict[str, Any], int]] = []
        for key, val in (items_obj or {}).items():
            if not isinstance(val, dict):
                continue
            if val.get("invisible") is True:
                continue
            rel = f"{prefix}.{key}" if prefix else str(key)
            if val.get("type") == "object" and isinstance(val.get("items"), dict):
                leaves.extend(cls._walk_schema_leaves_with_depth(val["items"], rel, depth + 1))
            else:
                leaves.append((rel, str(key), val, depth))
        return leaves

    def _build_ui_search_catalog_payload(self) -> dict[str, Any]:
        from .core.performance_tuning import PERFORMANCE_GROUPS, PERFORMANCE_PARAM_BY_KEY, PERFORMANCE_PARAMS

        schema = self._load_config_schema()
        raw_prefs = self._read_ui_preferences()
        current_atlas_defaults, _ = normalize_atlas_defaults(raw_prefs.get("atlas_defaults"), strict=False)

        schema_modules: list[dict[str, Any]] = []
        canonical_fields: dict[str, dict[str, Any]] = {}
        canonical_field_order: list[str] = []
        deduplicated_aliases: dict[str, str] = {}
        raw_leaf_count = 0
        max_depth = 1

        # First pass: build all modules and record non-shadow canonical leaves
        shadow_leaves: list[tuple[str, str, str, dict[str, Any], int]] = []
        for mod_id, mod_schema in schema.items():
            if not isinstance(mod_schema, dict):
                continue
            if mod_schema.get("invisible") is True:
                continue
            mod_label = UI_SEARCH_MODULE_LABELS.get(mod_id) or clean_text(mod_schema.get("description"), 80) or mod_id
            mod_hint = clean_text(mod_schema.get("hint") or mod_schema.get("description"), 220)
            items = mod_schema.get("items") if isinstance(mod_schema.get("items"), dict) else {}
            leaves = self._walk_schema_leaves_with_depth(items, "", 1)
            schema_modules.append(
                {
                    "id": mod_id,
                    "label": mod_label,
                    "desc": mod_hint or f"包含 {len(leaves)} 个配置项",
                    "field_count": len(leaves),
                    "protected": mod_id in UI_PROTECTED_CONFIG_MODULES,
                }
            )
            for field_key, leaf_name, meta, depth in leaves:
                raw_leaf_count += 1
                if depth > max_depth:
                    max_depth = depth
                full_key = f"{mod_id}.{field_key}"
                target_canonical = SCHEMA_DUPLICATE_KEY_CANONICAL_MAP.get(full_key)
                if target_canonical and target_canonical != full_key:
                    shadow_leaves.append((full_key, target_canonical, mod_id, meta, depth))
                    continue
                perf_spec = PERFORMANCE_PARAM_BY_KEY.get(full_key)
                protected = self._is_protected_config_key(mod_id, field_key)
                hot_reload = (
                    bool(perf_spec.hot_reload)
                    if perf_spec is not None
                    else (full_key not in UI_SEARCH_RESTART_REQUIRED_KEYS)
                )
                raw_opts = meta.get("options") if isinstance(meta.get("options"), list) else (
                    meta.get("enum") if isinstance(meta.get("enum"), list) else []
                )
                aliases: list[str] = [mod_id, field_key, full_key]
                if leaf_name != field_key:
                    aliases.append(leaf_name)
                if perf_spec is not None:
                    aliases.extend(str(a) for a in perf_spec.search_aliases if str(a).strip())
                extra_al = UI_SEARCH_FIELD_EXTRA_ALIASES.get(full_key)
                if extra_al:
                    aliases.extend(extra_al)
                # Deduplicate aliases case-insensitively while preserving order
                seen_al: set[str] = set()
                clean_aliases: list[str] = []
                for al in aliases:
                    s = clean_text(al, 120)
                    if s and s.lower() not in seen_al:
                        seen_al.add(s.lower())
                        clean_aliases.append(s)

                redirect_view = "performance" if full_key == "performance.profile" else (
                    "performance" if perf_spec is not None else ""
                )
                focus_target = (
                    "perfTierGrid"
                    if full_key == "performance.profile"
                    else (f"param:{full_key}" if perf_spec is not None else "")
                )
                entry: dict[str, Any] = {
                    "key": full_key,
                    "module_id": mod_id,
                    "module_label": mod_label,
                    "field_key": field_key,
                    "title": clean_text(meta.get("description"), 160) or field_key,
                    "desc": clean_text(meta.get("hint"), 320),
                    "type": clean_text(meta.get("type"), 40) or "string",
                    "default": meta.get("default"),
                    "options": [str(o) for o in raw_opts[:24]],
                    "aliases": clean_aliases,
                    "protected": protected,
                    "hot_reload": hot_reload,
                    "perf_param_key": full_key if perf_spec is not None else "",
                    "redirect_view": redirect_view,
                    "focus_target": focus_target,
                    "alias_keys": [],
                    "depth": depth,
                }
                canonical_fields[full_key] = entry
                canonical_field_order.append(full_key)

        # Second pass: merge shadowed duplicate decay keys into their primary maintenance_decay entry
        for shadow_key, target_canonical, shadow_mod, _meta, _depth in shadow_leaves:
            primary = canonical_fields.get(target_canonical)
            if primary is not None:
                if shadow_key not in primary["alias_keys"]:
                    primary["alias_keys"].append(shadow_key)
                if shadow_key not in primary["aliases"]:
                    primary["aliases"].append(shadow_key)
                deduplicated_aliases[shadow_key] = target_canonical
            else:
                # Fallback if primary module was somehow removed
                deduplicated_aliases[shadow_key] = shadow_key

        schema_fields = [canonical_fields[k] for k in canonical_field_order]

        perf_params_out: list[dict[str, Any]] = []
        for spec in PERFORMANCE_PARAMS:
            zero_means_auto = bool(getattr(spec, "zero_means_auto", False))
            perf_params_out.append(
                {
                    "key": spec.key,
                    "module_id": spec.module,
                    "field_key": spec.field,
                    "group": spec.group,
                    "group_label": spec.group_label,
                    "title": spec.label,
                    "desc": spec.summary,
                    "aliases": list(spec.search_aliases) + (["0 跟随档位", "自动预算"] if zero_means_auto else []),
                    "hot_reload": bool(spec.hot_reload),
                    "zero_means_auto": zero_means_auto,
                    "view_id": "performance",
                    "focus_target": f"param:{spec.key}",
                }
            )
        perf_profile_entry = {
            "key": "performance.profile",
            "module_id": "performance",
            "field_key": "profile",
            "group": "profile",
            "group_label": "性能档位",
            "title": "性能档位（5 档一键配置）",
            "desc": "在智能自动、省资源、均衡推荐、高性能、慢盘兼容 5 档间一键切换，可展开微调 19 项底层参数。",
            "aliases": list(UI_SEARCH_FIELD_EXTRA_ALIASES["performance.profile"]),
            "hot_reload": True,
            "view_id": "performance",
            "focus_target": "perfTierGrid",
        }

        atlas_defaults_out: list[dict[str, Any]] = []
        for spec in ATLAS_DEFAULTS_CATALOG_SPECS:
            setting = spec["setting"]
            atlas_defaults_out.append(
                {
                    "key": f"atlas_defaults.{setting}",
                    "setting": setting,
                    "dom_id": spec["dom_id"],
                    "group": f"记忆星图 · {spec['group']}",
                    "section": spec["group"],
                    "title": spec["title"],
                    "desc": spec["desc"],
                    "factory_default": ATLAS_DISPLAY_FACTORY_DEFAULTS[setting],
                    "current_value": current_atlas_defaults.get(setting, ATLAS_DISPLAY_FACTORY_DEFAULTS[setting]),
                    "aliases": list(spec["aliases"]),
                    "view_id": "atlas",
                    "focus_target": spec["dom_id"],
                    "inline_control": "atlas_dim_mode" if spec.get("inline_control") else "",
                    "intent": {
                        "page": "legacy",
                        "view": "atlas",
                        "action": "defaults",
                        "target": {"atlasDefaultKey": setting, "domId": spec["dom_id"]},
                    },
                }
            )

        has_readiness_tour = (
            Path(__file__).resolve().parent / "pages" / "记忆面板" / "companion-tour.js"
        ).is_file()
        actions_out = [
            action
            for action in UI_SEARCH_CORE_ACTIONS_SPEC
            if has_readiness_tour or action.get("key") not in {"overview.readiness", "overview.tour"}
        ]
        inline_controls_out = [
            {"id": "dark_mode", "key": "appearance.dark_mode", "label": "深浅色切换", "safe_ui_only": True},
            {"id": "density", "key": "appearance.density", "label": "舒展 / 紧凑密度", "safe_ui_only": True},
            *(
                [{"id": "readiness_bar", "key": "overview.readiness", "label": "恢复就绪状态条", "safe_ui_only": True}]
                if has_readiness_tour
                else []
            ),
            {"id": "atlas_dim_mode", "key": "atlas_defaults.dim_mode", "label": "星图默认 2D / 3D", "safe_ui_only": True},
        ]

        return {
            "catalog_version": UI_SEARCH_CATALOG_VERSION,
            "schema_module_count": len(schema_modules),
            "schema_leaf_count": raw_leaf_count,
            "schema_canonical_count": len(schema_fields),
            "schema_max_depth": max_depth,
            "deduplicated_aliases": deduplicated_aliases,
            "protected_keys": sorted(UI_PROTECTED_CONFIG_KEYS),
            "protected_modules": sorted(UI_PROTECTED_CONFIG_MODULES),
            "schema_modules": schema_modules,
            "schema_fields": schema_fields,
            "performance_groups": list(PERFORMANCE_GROUPS),
            "performance_param_count": len(perf_params_out),
            "performance_params": perf_params_out,
            "performance_profile": perf_profile_entry,
            "atlas_defaults_count": len(atlas_defaults_out),
            "atlas_defaults": atlas_defaults_out,
            "views": list(UI_SEARCH_VIEWS_SPEC),
            "actions": actions_out,
            "inline_controls": inline_controls_out,
        }

    async def ui_search_catalog(self):
        """SSOT 只读缓存接口：统一返回 Schema 全部叶子键（逻辑去重）、19 项性能参数、14 项星图默认设置、全站视图与动作。"""
        cache_key = self._search_catalog_cache_key()
        cached = self._search_catalog_cache
        if cached is not None and cached[0] == cache_key:
            return self._ok(cached[1])
        try:
            payload = self._build_ui_search_catalog_payload()
        except Exception as exc:
            logger.warning("[MemoryCompanion] /ui-search-catalog 构建失败: %s", exc)
            return self._err(f"搜索目录构建失败: {exc}", 500)
        self._search_catalog_cache = (cache_key, payload)
        return self._ok(payload)

    def _ui_preferences_path(self) -> Path | None:
        data_dir = getattr(self.plugin.service, "data_dir", None)
        if not data_dir:
            return None
        return Path(data_dir) / "ui_preferences.json"

    def _read_ui_preferences(self) -> dict[str, Any]:
        path = self._ui_preferences_path()
        if path is None:
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_ui_preferences(self, prefs: dict[str, Any]) -> None:
        path = self._ui_preferences_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.warning("[MemoryCompanion] 保存面板偏好失败: %s", exc)

    def _decorate_people_bots(self, bots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """为人物面板的 bot 筛选项补充稳定筛选值与新手友好的中文展示名。"""
        persona_name = self._current_persona_name()
        real_bots = [
            clean_text(item.get("bot_id"), 120)
            for item in bots
            if isinstance(item, dict)
            and clean_text(item.get("bot_id"), 120) not in {"", "self"}
        ]
        decorated: list[dict[str, Any]] = []
        for item in bots:
            if not isinstance(item, dict):
                continue
            raw_id = clean_text(item.get("bot_id"), 120)
            people_count = int(item.get("people") or 0)
            if raw_id == "":
                if people_count <= 0:
                    continue
                filter_value = "__empty__"
                label = "未归属历史记录（空来源）"
                legacy = True
            elif raw_id == "self":
                if people_count <= 0:
                    continue
                filter_value = "self"
                label = "旧版默认来源（self）"
                legacy = True
            else:
                filter_value = raw_id
                label = (
                    f"{persona_name}（{raw_id}）"
                    if persona_name and len(real_bots) == 1
                    else raw_id
                )
                legacy = False
            decorated.append(
                {
                    "bot_id": raw_id,
                    "filter_value": filter_value,
                    "label": label,
                    "legacy": legacy,
                    "people": people_count,
                }
            )
        return decorated

    @staticmethod
    def _normalize_person_write_bot_id(raw: Any) -> str:
        bot_id = clean_text(raw, 120)
        return "" if bot_id in {"__all__", "__empty__"} else bot_id

    async def people(self):
        """人物面板：她记得的人。一个人一张卡，带分量和最近记得的事。"""
        args = self._request_args()
        bot_id = clean_text(args.get("bot_id", ""), 120)
        query = clean_text(args.get("q", ""), 120)
        sort = clean_text(args.get("sort", "weight"), 20)
        limit = self._query_int("limit", 24, min_value=1, max_value=120)
        offset = self._query_int("offset", 0, min_value=0, max_value=10000)
        data = await self.plugin.service.store.list_person_cards(
            bot_id=bot_id,
            query=query,
            limit=limit,
            offset=offset,
            sort=sort,
        )
        if isinstance(data, dict):
            data = dict(data)
            data["bots"] = self._decorate_people_bots(data.get("bots") or [])
            service = getattr(self.plugin, "service", None)
            config = getattr(service, "config", None)
            mode_resolver = getattr(service, "resolve_group_capture_mode", None)
            if callable(mode_resolver):
                group_capture_mode = normalize_group_capture_mode(mode_resolver())
            else:
                group_capture_mode = resolve_group_capture_mode(config)
            capture_group_messages = (
                config.bool("conversation_memory.capture_group_messages", True)
                if config is not None and callable(getattr(config, "bool", None))
                else True
            )
            group_capture_enabled = (
                config.bool("scope_control.group_capture_enabled", True)
                if config is not None and callable(getattr(config, "bool", None))
                else True
            )
            has_group_records = False
            store = getattr(service, "store", None)
            group_checker = getattr(store, "has_group_records", None)
            if callable(group_checker):
                try:
                    has_group_records = bool(await group_checker())
                except Exception:
                    has_group_records = False
            data["group_capture_mode"] = group_capture_mode
            data["capture_status"] = {
                "group_capture_mode": group_capture_mode,
                "capture_group_messages": capture_group_messages,
                "group_capture_enabled": group_capture_enabled,
                "has_group_records": has_group_records,
            }
        return self._ok(data)

    async def people_merge_legacy_bots(self):
        """人物面板：将历史空来源或旧版 self 归属合并到指定机器人（支持 dry_run 预览）。"""
        payload = await self._json()
        target_bot_id = clean_text(payload.get("target_bot_id"), 120)
        if not target_bot_id:
            return self._err("missing target_bot_id", 400)
        raw_sources = payload.get("source_bot_ids")
        if raw_sources is None:
            source_bot_ids: list[str] = ["", "self"]
        elif isinstance(raw_sources, list):
            source_bot_ids = [
                "" if clean_text(item, 120) == "__empty__" else clean_text(item, 120)
                for item in raw_sources
            ]
        else:
            return self._err("source_bot_ids 必须是列表", 400)
        raw_dry_run = payload.get("dry_run")
        dry_run = (
            False
            if isinstance(raw_dry_run, str) and not raw_dry_run.strip()
            else self._bool(raw_dry_run, False)
        )
        store = getattr(getattr(self.plugin, "service", None), "store", None)
        merger = getattr(store, "merge_legacy_person_bots", None)
        if not callable(merger):
            return self._err("store 不支持合并历史来源", 501)
        try:
            result = await merger(
                target_bot_id=target_bot_id,
                source_bot_ids=source_bot_ids,
                dry_run=dry_run,
            )
        except ValueError as exc:
            return self._err(str(exc), 400)
        if not dry_run:
            self._invalidate_atlas_policy_cache()
        return self._ok(result)

    async def person(self):
        """人物面板：点开一个人，看档案、分量和她记得的事。"""
        user_id = clean_text(request.args.get("user_id", ""), 120)
        if not user_id:
            return self._err("missing user_id", 400)
        platform = clean_text(request.args.get("platform", ""), 40)
        bot_id = clean_text(request.args.get("bot_id", ""), 120)
        try:
            limit = max(1, min(400, int(request.args.get("limit", "80"))))
        except (TypeError, ValueError):
            limit = 80
        detail = await self.plugin.service.store.person_panel_detail(
            user_id=user_id,
            platform=platform,
            bot_id=bot_id,
            limit=limit,
        )
        return self._ok(detail)

    async def person_card_link(self):
        payload = await self._json()
        try:
            result = await self.plugin.service.store.set_private_card_link(
                user_id=clean_text(payload.get("user_id"), 120),
                source_id=clean_text(payload.get("source_id"), 240),
                target_id=clean_text(payload.get("target_id"), 240),
                bot_id=clean_text(payload.get("bot_id"), 120),
                action=clean_text(payload.get("action"), 12),
            )
        except ValueError as exc:
            return self._err(str(exc), 400)
        return self._ok(result)

    async def person_weight_update(self):
        """人物面板：改称呼、关系，或者干脆纠正她心里的分量。"""
        payload = await self._json()
        user_id = clean_text(payload.get("user_id"), 120)
        if not user_id:
            return self._err("missing user_id", 400)
        platform = clean_text(payload.get("platform"), 40)
        raw_bot_id = clean_text(payload.get("bot_id"), 120)
        bot_id = self._normalize_person_write_bot_id(raw_bot_id)
        store = self.plugin.service.store
        raw_weight = payload.get("weight")
        weight: int | None = None
        if raw_weight not in (None, ""):
            weight = self._strict_weight(raw_weight)
            if weight is None:
                return self._err("weight 必须是 0-100 的整数", 400)
        relation_fields: dict[str, str] = {}
        for key, limit, title in (
            ("label", RELATION_MAX_CHARS, "关系"),
            ("address", ADDRESS_MAX_CHARS, "称呼"),
            ("note", NOTE_MAX_CHARS, "备注"),
        ):
            if payload.get(key) is None:
                continue
            value, error = self._bounded_payload_text(payload, key, limit, title)
            if error:
                return self._err(error, 400)
            relation_fields[f"relation_{key}"] = value
        if weight is not None:
            await store.set_person_weight(
                user_id=user_id,
                weight=weight,
                platform=platform,
                bot_id=bot_id,
            )
        profile_updated = False
        if relation_fields:
            profile_updated = await store.set_person_panel_relation(
                user_id=user_id, platform=platform, fields=relation_fields
            )
        if weight is not None or profile_updated:
            self._invalidate_atlas_policy_cache()
        detail = await store.person_panel_detail(
            user_id=user_id,
            platform=platform,
            bot_id=raw_bot_id,
            limit=20,
        )
        return self._ok(
            {
                "profile_updated": profile_updated,
                "weight": detail.get("weight"),
                "person": {
                    "user_id": user_id,
                    "display_name": detail.get("display_name"),
                    "profile": detail.get("profile"),
                },
            }
        )

    async def person_erase(self):
        """人物面板：擦掉一个人的一切（分量、身份档案、关系与相关记忆）。

        不可撤销，所以只接受 confirm=="ERASE:<user_id>"；真正的删除逻辑在
        store.erase_person_data，页面层只负责确认与审计。
        """
        payload = await self._json()
        user_id = clean_text(payload.get("user_id"), 120)
        if not user_id:
            return self._err("missing user_id", 400)
        platform = clean_text(payload.get("platform"), 40)
        bot_id = clean_text(payload.get("bot_id"), 120)
        store = getattr(getattr(self.plugin, "service", None), "store", None)
        eraser = getattr(store, "erase_person_data", None)
        if not callable(eraser):
            return self._err("store 不支持擦除人物数据", 501)
        result = await eraser(user_id=user_id, platform=platform, bot_id=bot_id)
        if not isinstance(result, dict):
            result = {"ok": bool(result)}
        if not result.get("ok"):
            reason = clean_text(result.get("code") or result.get("error") or "unknown", 160)
            return self._err(f"擦除失败: {reason}", 400)
        self._invalidate_atlas_policy_cache()
        return self._ok({"data": result})

    async def person_unlink(self):
        """人物面板：单人维度解绑/忘掉一条记忆（共享群聊摘要仅解绑该人并记录单人屏蔽，绝不影响其他群友）。"""
        payload = await self._json()
        user_id = clean_text(payload.get("user_id"), 120)
        memory_id = clean_text(payload.get("memory_id") or payload.get("id"), 120)
        if not user_id:
            return self._err("missing user_id", 400)
        if not memory_id:
            return self._err("missing memory_id", 400)
        bot_id = clean_text(payload.get("bot_id"), 120)
        reason = clean_text(payload.get("reason"), 60) or "user_forget"
        store = getattr(getattr(self.plugin, "service", None), "store", None)
        unlinker = getattr(store, "unlink_person_memory", None)
        if not callable(unlinker):
            return self._err("store 不支持单人记忆解绑", 501)
        result = await unlinker(
            user_id=user_id,
            memory_id=memory_id,
            bot_id=bot_id,
            reason=reason,
        )
        if not isinstance(result, dict):
            result = {"ok": bool(result)}
        if not result.get("ok"):
            code = clean_text(result.get("code") or "unlink_failed", 80)
            return self._err(f"解绑失败: {code}", 404 if code == "not_found" else 400)
        self._invalidate_atlas_policy_cache()
        return self._ok(result)

    async def stats(self):
        from .core.panel_diagnostics_api import get_store_wal_health_dict

        stats = await self.plugin.service.store.stats()
        stats.pop("pending_review", None)
        stats["summary_progress"] = await self.plugin.service.store.summary_progress()
        drain = getattr(self.plugin.service, "_summary_drain_status", None)
        if isinstance(drain, dict):
            stats["summary_drain"] = dict(drain)
        return self._ok({"stats": stats, "wal_health": get_store_wal_health_dict(self.plugin.service)})


    async def bots(self):
        """按 Bot 归属列出记忆条数，并尽量带上人格设定里的名字。"""
        store = self.plugin.service.store
        owner_counts_fn = getattr(store, "owner_bot_counts", None)
        if callable(owner_counts_fn):
            owners = await owner_counts_fn()
        else:
            stats = await store.stats()
            owners = stats.get("by_owner_bot") or {}
        persona_name = self._current_persona_name()
        bots: list[dict[str, Any]] = []
        for key, count in owners.items():
            raw_id = "" if key == "<empty>" else clean_text(key, 120)
            name = ""
            if raw_id in {"", "self"} and persona_name:
                name = persona_name
            bots.append({"id": raw_id, "name": name, "count": int(count or 0)})
        bots.sort(key=lambda item: item["count"], reverse=True)
        return self._ok({"bots": bots, "persona": persona_name})

    def _current_persona_name(self) -> str:
        """读当前默认人格的显示名；拿不到就返回空串，由前端兜底。"""
        try:
            manager = getattr(getattr(self.plugin, "context", None), "persona_manager", None)
        except Exception:
            manager = None
        if manager is None:
            return ""
        try:
            default_v3 = getattr(manager, "selected_default_persona_v3", None)
            if isinstance(default_v3, dict):
                name = clean_text(default_v3.get("name"), 80)
                if name:
                    return name
        except Exception:
            pass
        default_id = ""
        try:
            default_id = clean_text(getattr(manager, "default_persona", ""), 80)
        except Exception:
            default_id = ""
        try:
            for item in getattr(manager, "personas_v3", None) or []:
                if not isinstance(item, dict):
                    continue
                name = clean_text(item.get("name"), 80)
                if name and (not default_id or name == default_id):
                    return name
        except Exception:
            pass
        try:
            for persona in getattr(manager, "personas", None) or []:
                persona_id = clean_text(getattr(persona, "persona_id", ""), 80)
                if persona_id and persona_id == default_id and persona_id not in {"default", "系统默认"}:
                    return persona_id
        except Exception:
            pass
        return ""

    async def profiles(self):
        profile = clean_text(request.args.get("profile", ""), 80)
        query = clean_text(request.args.get("query", ""), 240)
        current_date = clean_text(request.args.get("date", ""), 20)
        current_window = clean_text(request.args.get("window", ""), 40)
        try:
            limit = max(1, min(100, int(request.args.get("limit", "10"))))
        except (TypeError, ValueError):
            limit = 10
        result = await self.plugin.service.read_bot_profile(
            profile,
            query=query,
            limit=limit,
            current_date=current_date,
            current_window=current_window,
            authorized=False,
        )
        return self._ok({"data": result})

    async def user_memory_summary(self):
        user_id = clean_text(request.args.get("user_id", ""), 120)
        session_id = clean_text(request.args.get("session_id", ""), 200)
        try:
            limit = max(1, min(8, int(request.args.get("limit", "6"))))
        except (TypeError, ValueError):
            limit = 6
        reader = getattr(getattr(self.plugin, "service", None), "read_user_memory_summary", None)
        if not callable(reader):
            result = {
                "contract": "memory.user_memory_summary.v1",
                "ok": False,
                "read_only": True,
                "state": "degraded",
                "degraded": True,
                "pending": True,
                "user_id": user_id,
                "session_id": session_id,
                "counts": {"profile": 0, "preference": 0, "relationship": 0, "private_conversation": 0, "other": 0, "total": 0},
                "summaries": [],
                "workspace": {"kind": "memory_user_workspace", "route_hint": "user_memory", "user_id": user_id},
                "error_code": "bridge_method_unavailable",
            }
        else:
            try:
                result = await reader(user_id, session_id=session_id, limit=limit)
            except Exception:
                result = {
                    "contract": "memory.user_memory_summary.v1",
                    "ok": False,
                    "read_only": True,
                    "state": "degraded",
                    "degraded": True,
                    "pending": True,
                    "user_id": user_id,
                    "session_id": session_id,
                    "counts": {"profile": 0, "preference": 0, "relationship": 0, "private_conversation": 0, "other": 0, "total": 0},
                    "summaries": [],
                    "workspace": {"kind": "memory_user_workspace", "route_hint": "user_memory", "user_id": user_id},
                    "error_code": "summary_unavailable",
                }
        return self._ok({"data": result})

    async def portrait_profiles(self):
        try:
            limit = max(1, min(500, int(request.args.get("limit", "100"))))
        except (TypeError, ValueError):
            limit = 100
        portraits = getattr(getattr(self.plugin, "service", None), "portraits", None)
        if portraits is None:
            return self._ok({"items": [], "state": "bridge_unavailable"})
        try:
            items = await portraits.list_governance_profiles(limit=limit)
        except Exception:
            logger.exception("统一画像列表读取失败")
            return self._err("统一画像列表读取失败", 500)
        return self._ok({"items": items, "state": "ready"})

    async def portrait_profile(self):
        person_id = clean_text(request.args.get("person_id", ""), 80)
        if not person_id:
            return self._err("缺少 person_id", 400)
        portraits = getattr(getattr(self.plugin, "service", None), "portraits", None)
        if portraits is None:
            return self._ok({"data": {"ok": False, "code": "bridge_unavailable", "person": {}, "facts": [], "suppressions": []}})
        try:
            result = await portraits.governance_detail(person_id)
        except Exception:
            logger.exception("统一画像详情读取失败")
            return self._err("统一画像详情读取失败", 500)
        return self._ok({"data": result})

    async def portrait_govern(self):
        payload = await self._json()
        portraits = getattr(getattr(self.plugin, "service", None), "portraits", None)
        if portraits is None:
            return self._err("统一画像服务不可用", 503)
        try:
            result = await portraits.govern_fact(
                person_id=clean_text(payload.get("person_id"), 80),
                fact_id=clean_text(payload.get("fact_id"), 120),
                action=clean_text(payload.get("action"), 40),
                actor="page_administrator",
                operation_id=clean_text(payload.get("operation_id"), 120),
                expires_at=clean_text(payload.get("expires_at"), 80),
            )
        except Exception:
            logger.exception("统一画像治理失败")
            return self._err("统一画像治理失败", 500)
        return self._ok({"data": result})

    async def portrait_migration(self):
        payload = await self._json()
        mode = clean_text(payload.get("mode"), 40) or "dry_run"
        operation_id = clean_text(payload.get("operation_id"), 120)
        portraits = getattr(getattr(self.plugin, "service", None), "portraits", None)
        if portraits is None:
            return self._err("统一画像服务不可用", 503)
        if not operation_id:
            return self._err("缺少 operation_id", 400)
        try:
            if mode == "dry_run":
                result = await portraits.migrate_legacy(operation_id=operation_id, dry_run=True)
            elif mode == "apply":
                result = await portraits.migrate_legacy(operation_id=operation_id, dry_run=False)
            elif mode == "rollback":
                result = await portraits.rollback_legacy_migration(operation_id=operation_id)
            else:
                return self._err("无效的迁移模式", 400)
        except Exception:
            logger.exception("统一画像迁移操作失败")
            return self._err("统一画像迁移操作失败", 500)
        return self._ok({"data": result})

    async def bot_personal_capabilities(self):
        getter = getattr(self.plugin, "bot_personal_capability_status", None)
        result = getter() if callable(getter) else {
            "available": False,
            "state": "degraded",
            "degraded": True,
            "warnings": ["capability_status_unavailable"],
        }
        return self._ok({"data": result if isinstance(result, dict) else {}})

    async def operations_diagnostics(self):
        try:
            return self._ok({"diagnostics": await self.plugin.service.operational_report()})
        except Exception as exc:
            return self._err(f"运维诊断失败: {exc}", 500)

    async def emotion_trace(self):
        context = self._trusted_emotion_admin_context()
        if context is None:
            return self._err("admin_required", 403)
        trace_id = clean_text(request.args.get("trace_id", ""), 96)
        if not trace_id:
            return self._err("缺少 trace_id", 400)
        bridge = getattr(self.plugin, "memory_companion", None)
        getter = getattr(bridge, "get_emotion_trace_diagnostic", None)
        if not callable(getter):
            return self._ok({"data": {"state": "degraded", "read_only": True, "items": [], "error_code": "bridge_method_unavailable"}})
        return self._ok({"data": await getter(trace_id, context, limit=100)})

    async def emotion_traces(self):
        context = self._trusted_emotion_admin_context()
        if context is None:
            return self._err("admin_required", 403)
        bridge = getattr(self.plugin, "memory_companion", None)
        getter = getattr(bridge, "get_emotion_trace_summary", None)
        if not callable(getter):
            return self._ok({"data": {"state": "degraded", "read_only": True, "items": [], "error_code": "bridge_method_unavailable"}})
        return self._ok({"data": await getter(
            context,
            cursor=clean_text(request.args.get("cursor", ""), 20),
            limit=max(1, min(100, self._int(request.args.get("limit", "20"), 20))),
        )})

    def _trusted_emotion_admin_context(self) -> Any | None:
        """Construct diagnostic authority only from AstrBot's bound dashboard user."""

        if not self._is_bound_dashboard_admin():
            return None
        bridge = getattr(self.plugin, "memory_companion", None)
        creator = getattr(bridge, "create_emotion_admin_context", None)
        if not callable(creator) or self._emotion_page_admin_capability is None:
            return None
        try:
            return creator(
                self._emotion_page_admin_capability,
                bot_id=clean_text(request.args.get("bot_id", ""), 160),
                scope=clean_text(request.args.get("scope", ""), 24),
                session_id=clean_text(request.args.get("session_id", ""), 220),
            )
        except Exception:
            return None

    def _is_bound_dashboard_admin(self) -> bool:
        """Accept only the framework-injected dashboard user, never request claims."""

        bound_request = astrbot_web_request
        if bound_request is None:
            return False
        try:
            username = clean_text(bound_request.username, 160)
        except Exception:
            return False
        context = getattr(self.plugin, "context", None)
        config_getter = getattr(context, "get_config", None)
        if not callable(config_getter):
            return False
        try:
            config = config_getter()
        except Exception:
            return False
        dashboard = config.get("dashboard") if isinstance(config, dict) else None
        expected_username = clean_text(
            dashboard.get("username") if isinstance(dashboard, dict) else "",
            160,
        )
        return bool(username and expected_username and username == expected_username)

    async def coordination_status(self):
        """Expose a fixed, read-only coordination projection."""
        try:
            service = getattr(self.plugin, "service", None)
            p6_raw, bridge = self._companion_p6_status(service)
            status = build_coordination_status(
                config=getattr(service, "config", None),
                runtime={"compatibility_level": self._compatibility_level(bridge)},
                bridge=bridge,
                p6_raw=p6_raw,
            )
        except Exception:
            status = build_coordination_status(
                config=None,
                runtime=None,
                bridge={"health": "unverifiable", "reason_code": "bridge_status_unavailable"},
                p6_raw=None,
            )
        return self._ok({"status": status})

    @staticmethod
    def _compatibility_level(bridge: Any) -> str:
        """兼容等级必须跟着桥接的实际状态走。

        以前这里写死 ``{"compatibility_level": "full"}``，于是不管陪伴插件装没装，
        面板「协调契约 · 兼容等级」恒显「正常 / 契约完全兼容」——和旁边那行
        「桥接状态：无法核实」自相矛盾，也是在替用户宣布一个没验证过的结论。
        桥接真的通了才算完全兼容，其余一律降级。
        """
        health = bridge.get("health") if isinstance(bridge, dict) else ""
        return "full" if health == "ready" else "degraded"

    def _companion_p6_status(self, service: Any) -> tuple[Any, dict[str, str]]:
        config = getattr(service, "config", None)
        getter = getattr(config, "bool", None)
        if not callable(getter):
            return None, {"health": "unverifiable", "reason_code": "bridge_config_unavailable"}
        try:
            enabled = getter("private_companion_bridge.enabled", True)
        except Exception:
            return None, {"health": "unverifiable", "reason_code": "bridge_config_unreadable"}
        if type(enabled) is not bool:
            return None, {"health": "unverifiable", "reason_code": "bridge_config_invalid"}
        if not enabled:
            return None, {"health": "degraded", "reason_code": "bridge_disabled"}
        try:
            p6_raw = self._companion_page_bridge.read_p6_status()
        except CompanionPageBridgeError as exc:
            reason = exc.code
            if reason == "companion_p6_producer_stale":
                reason = "companion_p6_producer_unreadable"
            elif not reason.startswith("companion_p6_"):
                reason = "companion_api_unavailable"
            return None, {"health": "unverifiable", "reason_code": reason}
        p6 = project_p6_status(p6_raw)
        if p6["health"] == "ready":
            return p6_raw, {"health": "ready", "reason_code": "companion_bridge_available"}
        return p6_raw, {"health": "degraded", "reason_code": "companion_p6_unverifiable"}

    async def operations_preset(self):
        if request.method == "GET":
            return self._ok({
                "preset": self.plugin.service.operation_preset_status(),
                "allowed_import_roots": self._allowed_import_roots_payload(),
            })
        payload = await self._json()
        try:
            result = self.plugin.service.apply_operation_preset(clean_text(payload.get("preset"), 40))
            return self._ok({"preset": result})
        except ValueError as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            return self._err(f"应用预设失败: {exc}", 500)

    async def performance_tuning(self):
        """Read or update unified 5-tier performance profile and sparse overrides."""
        if request.method == "GET":
            try:
                snapshot = await self.plugin.service.get_performance_tuning_snapshot()
                return self._ok({"tuning": snapshot})
            except Exception as exc:
                return self._err(f"读取性能调优状态失败: {exc}", 500)
        if self._dashboard_admin_state() == "denied":
            return self._admin_required_response()
        payload = await self._json()
        raw_profile = payload.get("profile")
        profile = clean_text(raw_profile, 32) if raw_profile is not None else None
        raw_overrides = payload.get("overrides")
        if raw_overrides is not None and not isinstance(raw_overrides, dict):
            return self._err("overrides 必须是对象", 400)
        preserve_overrides = bool(payload.get("preserve_overrides", True))
        reset_overrides = bool(payload.get("reset_overrides", False))
        try:
            result = await self.plugin.service.apply_performance_tuning(
                profile=profile,
                overrides=raw_overrides,
                preserve_overrides=preserve_overrides,
                reset_overrides=reset_overrides,
            )
            self._invalidate_atlas_policy_cache()
            return self._ok({"tuning": result})
        except ValueError as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            return self._err(f"应用性能调优失败: {exc}", 500)

    async def performance_auto_tune(self):
        from .core.panel_diagnostics_api import handle_performance_auto_tune

        return await handle_performance_auto_tune(self, getattr(request, "method", "GET"))

    async def memory_lineage(self):
        from .core.memory_lineage import build_memory_lineage_sync

        memory_id = clean_text(request.args.get("id"), 120)
        if not memory_id:
            return self._err("missing id", 400)
        lineage = await self.plugin.service.store._run_sync(
            build_memory_lineage_sync, self.plugin.service.store, memory_id
        )
        return self._err("memory not found", 404) if lineage is None else self._ok(lineage)

    async def recall_traces(self):
        from .core.recall_trace_buffer import get_service_trace_buffer

        buf = get_service_trace_buffer(self.plugin.service)
        if (tid := clean_text(request.args.get("id"), 80)):
            entry = buf.get(tid)
            return self._err("trace not found", 404) if entry is None else self._ok({"trace": entry.as_dict()})
        entries = buf.recent(
            session_id=clean_text(request.args.get("session_id"), 200),
            limit=self._int(request.args.get("limit"), 12),
        )
        return self._ok({"traces": [item.as_dict() for item in entries]})

    async def data_export(self):
        try:
            return self._ok({"data": await self.plugin.service.export_portable_data()})
        except Exception as exc:
            return self._err(f"导出失败: {exc}", 500)

    async def data_import_preview(self):
        path = self._strip_path_input(self._request_args().get("path", ""))
        if not path:
            return self._err("请填写可移植档案路径（path is required）", 400)
        try:
            preview = await asyncio.to_thread(self.plugin.service.preview_portable_data, path)
            return self._ok({"data": preview})
        except (OSError, ValueError) as exc:
            return self._err(str(exc), 400)

    async def data_import_run(self):
        payload = await self._json()
        path = self._strip_path_input(payload.get("path"))
        if not path:
            return self._err("请填写可移植档案路径（path is required）", 400)
        try:
            self._shutdown_atlas_service(clear_disk=True)
            data = await self.plugin.service.import_portable_data(path)
            self._invalidate_atlas_policy_cache()
            return self._ok({"data": data})
        except (OSError, ValueError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            return self._err(f"导入失败: {exc}", 500)

    async def conversation_import_capabilities(self):
        try:
            result = await asyncio.to_thread(self.plugin.service.historical_chat_import_capabilities)
            return self._ok({"data": result})
        except Exception as exc:
            logger.exception("读取历史聊天导入能力失败")
            return self._err(f"读取历史聊天导入能力失败: {exc}", 500)

    def _route_body_size_limit(self, route: str, content_type: str) -> int | None:
        """Return pre-read HTTP body ceiling for large historical-chat upload routes."""
        if route == "/conversation-import/upload":
            importer = getattr(self.plugin.service, "chat_importer", None)
            max_raw_bytes = (
                int(importer.max_upload_bytes())
                if importer is not None and callable(getattr(importer, "max_upload_bytes", None))
                else 32 * 1024 * 1024
            )
            return (max_raw_bytes * 4 // 3) + 256 * 1024
        if route == "/conversation-import/upload/chunk":
            if "application/octet-stream" in content_type:
                return MAX_CHUNK_BYTES
            if "multipart/form-data" in content_type:
                return MAX_CHUNK_BYTES + 256 * 1024
            return (MAX_CHUNK_BYTES * 4 // 3) + 256 * 1024
        return None

    def _check_request_content_length(self, max_bytes: int) -> tuple[bool, Any]:
        """Reject oversized HTTP bodies via Content-Length before reading any payload bytes."""
        raw_cl = self._request_header("Content-Length")
        if not raw_cl:
            cl_attr = getattr(request, "content_length", None)
            if cl_attr is not None:
                raw_cl = str(cl_attr)
        if not raw_cl:
            return True, None
        try:
            length = int(str(raw_cl).strip())
        except (TypeError, ValueError):
            return False, self._err("Content-Length 请求头无效", 400)
        if length < 0:
            return False, self._err("Content-Length 请求头无效", 400)
        if length > max_bytes:
            limit_mib = max(1, round(max_bytes / (1024 * 1024)))
            return False, self._err(f"请求体过大，超过当前接口上限（约 {limit_mib} MiB）", 413)
        return True, None

    async def _read_bounded_request_bytes(self, max_bytes: int) -> bytes:
        """Stream-read request bytes up to ``max_bytes`` and abort immediately on overflow."""
        stream_fn = getattr(request, "stream", None)
        if callable(stream_fn):
            buf = bytearray()
            async for piece in stream_fn():
                if not piece:
                    continue
                buf.extend(piece)
                if len(buf) > max_bytes:
                    raise OverflowError("request_body_too_large")
            return bytes(buf)
        body_obj = getattr(request, "body", None)
        if body_obj is not None and hasattr(body_obj, "__aiter__"):
            buf = bytearray()
            async for piece in body_obj:
                if not piece:
                    continue
                buf.extend(piece)
                if len(buf) > max_bytes:
                    raise OverflowError("request_body_too_large")
            return bytes(buf)
        get_data = getattr(request, "get_data", None)
        if callable(get_data):
            raw = await get_data()
            data = bytes(raw or b"")
            if len(data) > max_bytes:
                raise OverflowError("request_body_too_large")
            return data
        return b""

    async def _read_bounded_uploaded_file(self, uploaded: Any, max_bytes: int) -> bytes:
        """Read a multipart uploaded file object in 64 KiB chunks up to ``max_bytes``."""
        read_fn = getattr(uploaded, "read", None)
        if not callable(read_fn):
            return b""
        buf = bytearray()
        try:
            sig = inspect.signature(read_fn)
            accepts_size = any(
                p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
                for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_size = False
        if accepts_size:
            while True:
                piece = read_fn(65536)
                if inspect.isawaitable(piece):
                    piece = await piece
                if not piece:
                    break
                buf.extend(piece)
                if len(buf) > max_bytes:
                    raise OverflowError("request_body_too_large")
            return bytes(buf)
        raw_part = read_fn()
        if inspect.isawaitable(raw_part):
            raw_part = await raw_part
        data = bytes(raw_part or b"")
        if len(data) > max_bytes:
            raise OverflowError("request_body_too_large")
        return data

    async def _read_bounded_json(self, max_bytes: int) -> tuple[dict[str, Any] | None, Any]:
        cached = _BOUNDED_JSON_CACHE.get()
        if cached is not None and cached[0] is request:
            return cached[1], None
        ok, err_resp = self._check_request_content_length(max_bytes)
        if not ok:
            return None, err_resp
        stream_fn = getattr(request, "stream", None)
        body_obj = getattr(request, "body", None)
        if callable(stream_fn) or (body_obj is not None and hasattr(body_obj, "__aiter__")):
            try:
                raw = await self._read_bounded_request_bytes(max_bytes)
            except OverflowError:
                limit_mib = max(1, round(max_bytes / (1024 * 1024)))
                return None, self._err(f"请求体过大，超过当前接口上限（约 {limit_mib} MiB）", 413)
            if not raw:
                return {}, None
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}, None
            return (parsed if isinstance(parsed, dict) else {}), None
        return await self._json(), None

    async def conversation_import_upload(self):
        importer = getattr(self.plugin.service, "chat_importer", None)
        max_raw_bytes = (
            int(importer.max_upload_bytes())
            if importer is not None and callable(getattr(importer, "max_upload_bytes", None))
            else 32 * 1024 * 1024
        )
        max_json_body = (max_raw_bytes * 4 // 3) + 256 * 1024
        payload, err_resp = await self._read_bounded_json(max_json_body)
        if err_resp is not None:
            return err_resp
        assert payload is not None
        filename = clean_text(payload.get("filename"), 240) or "conversation.txt"
        encoded = str(payload.get("content_base64") or "").strip()
        if not encoded:
            return self._err("content_base64 is required", 400)
        if "," in encoded and encoded.lower().startswith("data:"):
            encoded = encoded.split(",", 1)[1]
        if len(encoded) > math.ceil(max_raw_bytes * 4 / 3) + 16:
            return self._err(
                f"对话文件超过当前上限 {max(1, round(max_raw_bytes / (1024 * 1024)))} MiB，已拒绝解码",
                413,
            )
        try:
            content = base64.b64decode(encoded, validate=True)
            result = await asyncio.to_thread(
                self.plugin.service.preview_historical_chat_upload,
                filename=filename,
                content=content,
                base_year=int(payload.get("base_year") or 0),
                chat_id=clean_text(payload.get("chat_id"), 120),
            )
            return self._ok({"data": result})
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("历史对话预览失败")
            return self._err(f"历史对话预览失败: {exc}", 500)

    async def conversation_import_upload_init(self):
        payload = await self._json()
        try:
            result = await asyncio.to_thread(
                self.plugin.service.init_historical_chat_chunk_upload,
                payload,
            )
            return self._ok({"data": result})
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("历史对话分片上传初始化失败")
            return self._err(f"历史对话分片上传初始化失败: {exc}", 500)

    async def conversation_import_upload_chunk(self):
        content_type = self._request_header("Content-Type").lower()
        session_id = ""
        chunk_index_raw: Any = None
        chunk_sha256 = self._request_header("X-Chunk-Sha256")
        chunk_bytes: bytes = b""
        try:
            if "application/octet-stream" in content_type:
                ok, err_resp = self._check_request_content_length(MAX_CHUNK_BYTES)
                if not ok:
                    return err_resp
                session_id = clean_text(
                    self._request_header("X-Upload-Session-Id") or request.args.get("session_id", ""),
                    120,
                )
                chunk_index_raw = (
                    self._request_header("X-Chunk-Index") or request.args.get("chunk_index", "")
                )
                chunk_bytes = await self._read_bounded_request_bytes(MAX_CHUNK_BYTES)
            elif "multipart/form-data" in content_type:
                ok, err_resp = self._check_request_content_length(MAX_CHUNK_BYTES + 256 * 1024)
                if not ok:
                    return err_resp
                form = getattr(request, "form", None)
                if inspect.isawaitable(form):
                    form = await form
                files = getattr(request, "files", None)
                if inspect.isawaitable(files):
                    files = await files
                form_map = form if isinstance(form, dict) or hasattr(form, "get") else {}
                session_id = clean_text(
                    form_map.get("session_id") or request.args.get("session_id", ""),
                    120,
                )
                chunk_index_raw = form_map.get("chunk_index")
                if chunk_index_raw is None:
                    chunk_index_raw = request.args.get("chunk_index", "")
                chunk_sha256 = clean_text(form_map.get("chunk_sha256") or chunk_sha256, 128)
                uploaded = files.get("chunk") or files.get("file") if hasattr(files, "get") else None
                if uploaded is not None:
                    chunk_bytes = await self._read_bounded_uploaded_file(uploaded, MAX_CHUNK_BYTES)
            else:
                max_json_chunk = (MAX_CHUNK_BYTES * 4 // 3) + 256 * 1024
                payload, err_resp = await self._read_bounded_json(max_json_chunk)
                if err_resp is not None:
                    return err_resp
                assert payload is not None
                session_id = clean_text(payload.get("session_id"), 120)
                chunk_index_raw = payload.get("chunk_index")
                chunk_sha256 = clean_text(payload.get("chunk_sha256") or chunk_sha256, 128)
                encoded = str(payload.get("chunk_base64") or "").strip()
                if not encoded:
                    return self._err("chunk_base64 is required", 400)
                if "," in encoded and encoded.lower().startswith("data:"):
                    encoded = encoded.split(",", 1)[1]
                if len(encoded) > math.ceil(MAX_CHUNK_BYTES * 4 / 3) + 16:
                    return self._err(
                        f"单片大小超出上限（最大 {MAX_CHUNK_BYTES // (1024 * 1024)} MiB）",
                        413,
                    )
                chunk_bytes = base64.b64decode(encoded, validate=True)

            if not session_id:
                return self._err("session_id is required", 400)
            if chunk_index_raw is None or str(chunk_index_raw).strip() == "":
                return self._err("chunk_index is required", 400)
            result = await asyncio.to_thread(
                self.plugin.service.upload_historical_chat_chunk,
                session_id=session_id,
                chunk_index=int(chunk_index_raw),
                chunk_bytes=chunk_bytes,
                chunk_sha256=chunk_sha256,
            )
            return self._ok({"data": result})
        except OverflowError:
            return self._err(
                f"单片大小超出上限（最大 {MAX_CHUNK_BYTES // (1024 * 1024)} MiB）",
                413,
            )
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("历史对话分片写入失败")
            return self._err(f"历史对话分片写入失败: {exc}", 500)

    async def conversation_import_upload_complete(self):
        payload = await self._json()
        try:
            result = await asyncio.to_thread(
                self.plugin.service.complete_historical_chat_chunk_upload,
                payload,
            )
            return self._ok({"data": result})
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("历史对话分片合并解析失败")
            return self._err(f"历史对话分片合并解析失败: {exc}", 500)

    async def conversation_import_upload_abort(self):
        payload = await self._json()
        session_id = clean_text(payload.get("session_id"), 120)
        if not session_id:
            return self._err("session_id is required", 400)
        try:
            result = await asyncio.to_thread(
                self.plugin.service.abort_historical_chat_chunk_upload,
                session_id,
            )
            return self._ok({"data": result})
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("历史对话分片中止清理失败")
            return self._err(f"历史对话分片中止清理失败: {exc}", 500)

    async def conversation_import_local_preview(self):
        payload = await self._json()
        relative_path = payload.get("path")
        if relative_path is None:
            relative_path = payload.get("relative_path")
        try:
            result = await asyncio.to_thread(
                self.plugin.service.preview_local_historical_chat,
                relative_path=str(relative_path or ""),
                base_year=int(payload.get("base_year") or 0),
                chat_id=clean_text(payload.get("chat_id"), 120),
            )
            return self._ok({"data": result})
        except LocalImportSecurityError as exc:
            return self._err(str(exc), 403)
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("本地白名单历史对话直读失败")
            return self._err(f"本地白名单历史对话直读失败: {exc}", 500)

    async def conversation_import_telegram_select(self):
        payload = await self._json()
        try:
            result = await asyncio.to_thread(
                self.plugin.service.select_telegram_historical_chat,
                selection_token=clean_text(payload.get("selection_token"), 120),
                local_path=str(payload.get("local_path") or ""),
                chat_id=clean_text(payload.get("chat_id"), 120),
            )
            return self._ok({"data": result})
        except LocalImportSecurityError as exc:
            return self._err(str(exc), 403)
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("Telegram 多会话选择解析失败")
            return self._err(f"Telegram 多会话选择解析失败: {exc}", 500)

    async def conversation_import_qq_capabilities(self):
        try:
            result = await self.plugin.service.qq_history_capabilities()
            return self._ok({"data": self._declared_payload(result, QQ_HISTORY_CAPABILITY_FIELDS)})
        except Exception as exc:
            logger.exception("QQ 历史读取能力检测失败")
            return self._err(f"QQ 历史读取能力检测失败: {exc}", 500)

    async def conversation_import_qq_preview(self):
        payload = await self._json()
        try:
            result = await self.plugin.service.preview_qq_historical_chat(payload)
            return self._ok({"data": result})
        except ValueError as exc:
            return self._err(str(exc), 400)
        except (RuntimeError, asyncio.TimeoutError) as exc:
            return self._err(str(exc), 502)
        except Exception as exc:
            logger.exception("QQ 历史读取预览失败")
            return self._err(f"QQ 历史读取预览失败: {exc}", 500)

    async def conversation_import_start(self):
        payload = await self._json()
        try:
            result = await self.plugin.service.start_historical_chat_import(payload)
            return self._ok({"data": result})
        except (ValueError, OSError) as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("历史对话导入启动失败")
            return self._err(f"历史对话导入启动失败: {exc}", 500)

    async def conversation_import_status(self):
        batch_id = clean_text(request.args.get("batch_id", ""), 120)
        upgrade_legacy = self._bool(request.args.get("upgrade_legacy"), True)
        try:
            result = await self.plugin.service.historical_chat_import_status(
                batch_id,
                upgrade_legacy=upgrade_legacy,
            )
            return self._ok({"data": result})
        except ValueError as exc:
            return self._err(str(exc), 404)
        except Exception as exc:
            return self._err(f"读取历史对话导入状态失败: {exc}", 500)

    async def conversation_import_targets(self):
        try:
            # 导入目标只接受真实私聊窗口：bot_personal 归档行属于内部合成会话
            # （session_id=bot_personal:<digest>），因此保持默认的排除语义。
            buckets = await self.plugin.service.store.list_memory_buckets(
                limit=None,
                include_raw_events=self.plugin.service.config.bool(
                    "memory_injection.include_raw_events",
                    False,
                ),
            )
            private_buckets = []
            for bucket in buckets:
                if clean_text(bucket.get("scope"), 40) != "private":
                    continue
                item = dict(bucket)
                item.pop("pending_count", None)
                private_buckets.append(item)
            return self._ok({"buckets": private_buckets})
        except Exception as exc:
            return self._err(f"读取历史导入目标私聊失败: {exc}", 500)

    async def conversation_import_pause(self):
        payload = await self._json()
        batch_id = clean_text(payload.get("batch_id"), 120)
        if not batch_id:
            return self._err("batch_id is required", 400)
        try:
            return self._ok({"data": await self.plugin.service.pause_historical_chat_import(batch_id)})
        except ValueError as exc:
            return self._err(str(exc), 404)

    async def conversation_import_resume(self):
        payload = await self._json()
        batch_id = clean_text(payload.get("batch_id"), 120)
        if not batch_id:
            return self._err("batch_id is required", 400)
        try:
            return self._ok({"data": await self.plugin.service.resume_historical_chat_import(batch_id)})
        except ValueError as exc:
            return self._err(str(exc), 404)

    async def conversation_import_rebind(self):
        payload = await self._json()
        try:
            result = await self.plugin.service.rebind_historical_chat_import(payload)
            return self._ok({"data": result})
        except ValueError as exc:
            message = str(exc)
            return self._err(message, 404 if message == "导入批次不存在" else 400)
        except Exception as exc:
            logger.exception("历史对话导入归属修正失败")
            return self._err(f"历史对话导入归属修正失败: {exc}", 500)

    async def conversation_import_rollback(self):
        payload = await self._json()
        batch_id = clean_text(payload.get("batch_id"), 120)
        if not batch_id:
            return self._err("batch_id is required", 400)
        try:
            return self._ok({"data": await self.plugin.service.rollback_historical_chat_import(batch_id)})
        except ValueError as exc:
            return self._err(str(exc), 404)
        except Exception as exc:
            logger.exception("历史对话导入回滚失败")
            return self._err(f"历史对话导入回滚失败: {exc}", 500)

    async def persona_state(self):
        """Return read-only expression coordination and memory-touch diagnostics."""
        try:
            service = self.plugin.service
            touch_trends: list[dict[str, Any]] = []
            phase_state = getattr(service, "_relationship_phase_state", None)
            if isinstance(phase_state, dict):
                for key, state in phase_state.items():
                    if not isinstance(state, dict):
                        continue
                    identity = state.get("_identity") if isinstance(state.get("_identity"), dict) else {}
                    identity_parts = [
                        clean_text(identity.get("platform"), 80),
                        clean_text(identity.get("bot_id"), 120),
                        clean_text(identity.get("scope"), 40),
                        clean_text(identity.get("target_id"), 200),
                    ]
                    member_id = clean_text(identity.get("member_id"), 120)
                    if member_id:
                        identity_parts.append(f"member={member_id}")
                    raw_momentum = state.get("momentum", 0.0)
                    momentum = float(raw_momentum) if type(raw_momentum) in {int, float} else 0.0
                    trend_band = "rising" if momentum >= 0.08 else "cooling" if momentum <= -0.08 else "steady"
                    touch_trends.append({
                        "session_key": key,
                        "session_label": " / ".join(part for part in identity_parts if part) or key,
                        "trend_band": trend_band,
                        "touch_count": state.get("touch_count", 0),
                        "legacy_context": clean_text(state.get("phase"), 40),
                        "updated_at": state.get("updated_at", ""),
                    })
            touch_trends.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
            memory_touch_events: list[dict[str, Any]] = []
            event_queue = getattr(service, "_emotional_event_queue", None)
            if isinstance(event_queue, dict):
                for session_id, queue in event_queue.items():
                    if not isinstance(queue, list):
                        continue
                    for event in queue[-3:]:
                        if not isinstance(event, dict):
                            continue
                        memory_touch_events.append({
                            "session_id": session_id,
                            "event_type": event.get("event_type"),
                            "energy_delta": event.get("energy_delta"),
                            "mood_hint": event.get("mood_hint"),
                            "content_preview": str(event.get("content_preview", ""))[:80],
                            "ts": event.get("ts"),
                        })
            time_of_day = ""
            if hasattr(service, "_compute_time_of_day"):
                time_of_day = service._compute_time_of_day()
            cross_window_state: dict[str, Any] = {"total": 0, "scar_count": 0, "warm_count": 0, "vulnerable_count": 0}
            if hasattr(service, "_get_cross_window_emotional_state"):
                cross_window_state = service._get_cross_window_emotional_state()
            return self._ok({
                "expression_coordination": {
                    "contract": "companion_interaction_expression.v1",
                    "mode": "request_scoped_read_only",
                    "expression_authority": "private_companion",
                    "memory_role": "recall_visibility_and_mention_cap",
                    "persistent": False,
                },
                "memory_touch_trends": touch_trends[:20],
                "memory_touch_events": memory_touch_events[:15],
                "time_of_day": time_of_day,
                "cross_window_emotional_state": cross_window_state,
                "time_of_day_labels": {
                    "late_night": "深夜",
                    "dawn": "凌晨",
                    "early_morning": "清晨",
                    "afternoon": "下午",
                    "evening": "傍晚",
                    "night": "夜间",
                },
                "legacy_context_labels": {
                    "acquaintance": "初识",
                    "familiar": "熟悉",
                    "close": "亲近",
                    "intimate": "亲密",
                    "deeply_bonded": "深伴",
                },
            })
        except Exception as exc:
            return self._err(f"互动协同数据读取失败: {exc}", 500)

    def _acl_visibility_defaults(self) -> dict[str, Any]:
        cfg = self.plugin.service.config
        return {
            "enable_acl_rules": cfg.bool("visibility.enable_acl_rules", True),
            "allow_group_public_in_private": cfg.bool("visibility.allow_group_public_in_private", False),
            "allow_self_timeline_everywhere": cfg.bool("visibility.allow_self_timeline_everywhere", True),
            "hide_pending_review": cfg.bool("visibility.hide_pending_review", True),
            "protected_by_config_file": True,
        }

    def _acl_scope_control(self) -> dict[str, bool]:
        cfg = self.plugin.service.config
        return {
            "private_capture_enabled": cfg.bool("scope_control.private_capture_enabled", True),
            "group_capture_enabled": cfg.bool("scope_control.group_capture_enabled", True),
            "private_recall_enabled": cfg.bool("scope_control.private_recall_enabled", True),
            "group_recall_enabled": cfg.bool("scope_control.group_recall_enabled", True),
            "private_topology_enabled": cfg.bool("scope_control.private_topology_enabled", True),
            "group_topology_enabled": cfg.bool("scope_control.group_topology_enabled", True),
        }

    async def _load_acl_topology_snapshot(self) -> dict[str, Any]:
        store = self.plugin.service.store
        scope_control = self._acl_scope_control()
        visibility_defaults = self._acl_visibility_defaults()
        topology_scopes = {
            scope for scope in ("private", "group")
            if scope_control[f"{scope}_topology_enabled"]
        }
        from .core.webchat_hygiene import collect_configured_webchat_targets, should_promote_referenced_webchat_window
        explicit_webchat_targets = collect_configured_webchat_targets(self.plugin.service.config, self.plugin)
        buckets = await store.list_memory_buckets(
            limit=200,
            include_raw_events=self.plugin.service.config.bool(
                "memory_injection.include_raw_events",
                False,
            ),
            include_archive=True,
            explicit_webchat_targets=explicit_webchat_targets,
        )
        rules = await store.list_acl_rules(enabled_only=False)
        policies = await store.list_acl_policies()
        filtered_rules = [
            {
                "id": clean_text(r.get("id"), 120),
                "owner_scope": clean_text(r.get("owner_scope"), 40),
                "owner_id": clean_text(r.get("owner_id"), 160),
                "reader_scope": clean_text(r.get("reader_scope"), 40),
                "reader_id": clean_text(r.get("reader_id"), 160),
                "effect": r.get("effect") or "allow",
                "enabled": bool(r.get("enabled", True)),
            }
            for r in rules
            if clean_text(r.get("owner_scope"), 40) in topology_scopes
            and clean_text(r.get("reader_scope"), 40) in topology_scopes
        ]
        filtered_policies = [
            {
                "window_scope": clean_text(p.get("window_scope"), 40),
                "window_id": clean_text(p.get("window_id"), 160),
                "read_mode": p.get("read_mode") or ("blacklist" if clean_text(p.get("window_scope"), 40) == "group" else "whitelist"),
                "share_mode": p.get("share_mode") or ("blacklist" if clean_text(p.get("window_scope"), 40) == "group" else "whitelist"),
                "capture_enabled": p.get("capture_enabled"),
                "recall_enabled": p.get("recall_enabled"),
            }
            for p in policies
            if clean_text(p.get("window_scope"), 40) in topology_scopes
        ]
        policy_keys = {(p["window_scope"], p["window_id"]) for p in filtered_policies}
        out_counts: dict[tuple[str, str], int] = {}
        in_counts: dict[tuple[str, str], int] = {}
        referenced_windows: set[tuple[str, str]] = set()
        for r in filtered_rules:
            if r["owner_id"]:
                okey = (r["owner_scope"], r["owner_id"])
                referenced_windows.add(okey)
                out_counts[okey] = out_counts.get(okey, 0) + 1
            if r["reader_id"]:
                rkey = (r["reader_scope"], r["reader_id"])
                referenced_windows.add(rkey)
                in_counts[rkey] = in_counts.get(rkey, 0) + 1
        for p in filtered_policies:
            if p["window_id"]:
                referenced_windows.add((p["window_scope"], p["window_id"]))

        windows: list[dict[str, Any]] = []
        seen_windows: set[tuple[str, str]] = set()
        known_user_names: dict[str, str] = {}
        for b in buckets:
            scope = clean_text(b.get("scope"), 40)
            tid = clean_text(b.get("target_id"), 160)
            if scope == "private" and tid:
                tname = clean_text(b.get("target_name"), 120)
                if tname and tname != tid:
                    known_user_names[tid] = tname
        for b in buckets:
            scope = clean_text(b.get("scope"), 40)
            tid = clean_text(b.get("target_id"), 160)
            if scope not in topology_scopes or not tid:
                continue
            key = (scope, tid)
            is_bot_personal_only = bool(b.get("is_bot_personal_only"))
            category = clean_text(b.get("window_category"), 40)
            if not category:
                category, is_system = store.classify_window_category(
                    scope,
                    tid,
                    clean_text(b.get("sample_session_id"), 200),
                    bot_personal_only=is_bot_personal_only,
                )
            else:
                is_system = bool(b.get("is_system"))
            if (is_bot_personal_only or category == "bot_personal_archive") and key not in referenced_windows:
                continue
            memory_count = int(b.get("memory_count") or 0)
            searchable_count = int(b.get("searchable_count") or 0)
            archived_count = int(b.get("archived_count") or 0)
            display_name = clean_text(b.get("display_name"), 120) or store.friendly_window_display_name(
                scope,
                tid,
                target_name=clean_text(b.get("target_name"), 120),
                label=clean_text(b.get("label"), 120),
                window_category=category,
                known_user_names=known_user_names,
            )
            windows.append({
                "scope": scope,
                "id": tid,
                "label": clean_text(b.get("label"), 120),
                "target_name": clean_text(b.get("target_name"), 120),
                "display_name": display_name,
                "target_kind": clean_text(b.get("target_kind"), 40),
                "window_category": category,
                "is_system": is_system,
                **({"webchat_bound": True} if b.get("webchat_bound") else {}),
                "is_archived": searchable_count == 0 and archived_count > 0,
                "searchable_count": searchable_count,
                "sample_session_id": clean_text(b.get("sample_session_id"), 200),
                "sample_group_id": clean_text(b.get("sample_group_id"), 120),
                "memory_count": memory_count,
                "has_custom_policy": key in policy_keys,
                "rule_out_count": out_counts.get(key, 0),
                "rule_in_count": in_counts.get(key, 0),
            })
            seen_windows.add(key)
        for scope, tid in sorted(referenced_windows - seen_windows):
            key = (scope, tid)
            promote_ref = should_promote_referenced_webchat_window(
                scope, tid, policies=filtered_policies, rules=filtered_rules, explicit_webchat_targets=explicit_webchat_targets,
            )
            category, is_system = store.classify_window_category(scope, tid, promote_webchat=promote_ref)
            windows.append({
                "scope": scope,
                "id": tid,
                "label": "",
                "target_name": "",
                "display_name": store.friendly_window_display_name(
                    scope,
                    tid,
                    window_category=category,
                    known_user_names=known_user_names,
                ),
                "target_kind": store._bucket_target_kind(scope, tid),
                "window_category": category,
                "is_system": is_system,
                "is_archived": False,
                "searchable_count": 0,
                "sample_session_id": "",
                "sample_group_id": tid if scope == "group" else "",
                "memory_count": 0,
                "has_custom_policy": key in policy_keys,
                "rule_out_count": out_counts.get(key, 0),
                "rule_in_count": in_counts.get(key, 0),
            })
        return {
            "scope_control": scope_control,
            "visibility_defaults": visibility_defaults,
            "windows": windows,
            "rules": filtered_rules,
            "policies": filtered_policies,
            "all_rules": rules,
            "all_policies": policies,
        }

    async def acl_matrix(self):
        """Return all windows, ACL rules, policies, effective verdicts and diagnostics in one shot."""
        try:
            snap = await self._load_acl_topology_snapshot()
            eval_ctx = build_evaluation_context(
                scope_control=snap["scope_control"],
                visibility=snap["visibility_defaults"],
                rules=snap["rules"],
                policies=snap["policies"],
                windows=snap["windows"],
            )
            effective_pairs, diagnostics = build_effective_matrix_and_diagnostics(
                snap["windows"],
                eval_ctx,
            )
            return self._ok({
                "scope_control": snap["scope_control"],
                "visibility_defaults": snap["visibility_defaults"],
                "windows": snap["windows"],
                "rules": snap["rules"],
                "policies": snap["policies"],
                "effective_pairs": effective_pairs,
                "diagnostics": diagnostics,
            })
        except Exception as exc:
            return self._err(f"权限矩阵读取失败: {exc}", 500)

    async def buckets(self):
        from .core.webchat_hygiene import collect_configured_webchat_targets
        buckets = await self.plugin.service.store.list_memory_buckets(
            limit=self._query_int("limit", 160, min_value=1, max_value=500),
            include_raw_events=self.plugin.service.config.bool(
                "memory_injection.include_raw_events",
                False,
            ),
            explicit_webchat_targets=collect_configured_webchat_targets(self.plugin.service.config, self.plugin),
        )
        for bucket in buckets:
            bucket.pop("pending_count", None)
        return self._ok({"buckets": buckets})

    async def memories(self):
        # 2.6.0：不做无范围的全量导出。scope 或 entity_id 至少要有一个，
        # "scope=all" 是面板总览显式声明的通配，不代表缺省放开。
        args = self._request_args()
        scope = clean_text(args.get("scope", ""), 40)
        entity_id = clean_text(args.get("entity_id", ""), 120)
        if not scope and not entity_id:
            return self._err(
                "missing scope or entity_id：列表查询必须限定范围（scope 或 entity_id），不接受无范围的全量导出。",
                400,
            )
        limit = self._query_int("limit", 50, min_value=1, max_value=200)
        raw_cursor = clean_text(args.get("cursor", ""), 512)
        parsed_cursor: tuple[str, str, str] | None = None
        if raw_cursor:
            parsed_cursor = decode_time_keyset_cursor(raw_cursor)
            if parsed_cursor is None:
                return self._err("无效的分页游标（cursor）", 400)
        offset = 0 if parsed_cursor is not None else self._query_int("offset", 0, min_value=0, max_value=10000)
        query = clean_text(args.get("q", ""), 200)
        raw_owner_bot = clean_text(args.get("owner_bot", ""), 120)
        owner_bot = "" if raw_owner_bot == "__empty__" else raw_owner_bot
        owner_bot_strict = bool(raw_owner_bot)
        visibility = clean_text(args.get("visibility", ""), 40)
        lifecycle = clean_text(args.get("lifecycle", ""), 40)
        lifecycle_values = MEMORY_LIFECYCLE_FILTERS.get(lifecycle)
        visibility_values = MEMORY_VISIBILITY_FILTERS.get(visibility)
        requested_type = clean_text(args.get("memory_type", ""), 80)
        memory_types = MEMORY_TYPE_FILTERS.get(requested_type)
        if scope == "profile" and not memory_types:
            memory_types = MEMORY_TYPE_FILTERS["profile"] + MEMORY_TYPE_FILTERS["preference"] + MEMORY_TYPE_FILTERS["relationship"]
        # "all" 是面板总览显式声明的通配：在传给 store 前归一为空串（不按 scope 过滤），
        # 与 "profile"/"external" 一样由后续过滤决定实际可见范围。
        if scope == "all":
            scope = ""
        extra_excludes = (PLUGIN_NAME,) if scope == "external" else None
        cursor_kwargs: dict[str, Any] = {"cursor": parsed_cursor} if parsed_cursor is not None else {}
        source_plugin = clean_text(args.get("source_plugin", ""), 120)
        records = await self.plugin.service.store.list_memories(
            limit=limit + 1,
            include_pending=False,
            query=query,
            memory_type="" if memory_types else requested_type,
            memory_types=memory_types,
            scope="" if scope in {"profile", "external"} else scope,
            visibility="" if visibility_values else visibility,
            visibility_values=visibility_values,
            source_plugin=source_plugin,
            source_plugin_exclude="bot_personal_bridge",
            source_plugin_excludes=extra_excludes,
            review_status="",
            lifecycle="" if lifecycle_values else lifecycle,
            lifecycle_values=lifecycle_values,
            session_id=clean_text(args.get("session_id", ""), 200),
            group_id=clean_text(args.get("group_id", ""), 120),
            entity_id=entity_id,
            offset=offset,
            owner_bot_id=owner_bot,
            owner_bot_strict=owner_bot_strict,
            **cursor_kwargs,
        )
        if scope == "external":
            records = [record for record in records if clean_text(getattr(record, "source_plugin", ""), 120) != PLUGIN_NAME]
        records = [
            record
            for record in records
            if clean_text(getattr(record, "source_plugin", ""), 120) != "bot_personal_bridge"
        ]
        has_more = len(records) > limit
        page_records = records[:limit]
        next_cursor = (
            encode_time_keyset_cursor(
                occurred_at=getattr(page_records[-1], "occurred_at", ""),
                created_at=getattr(page_records[-1], "created_at", ""),
                row_id=getattr(page_records[-1], "id", ""),
            )
            if has_more and page_records
            else None
        )
        return self._ok(
            {
                "memories": [serialize_memory(record) for record in page_records],
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
                "next_offset": (offset + len(page_records)) if (has_more and parsed_cursor is None) else None,
                "next_cursor": next_cursor,
            }
        )

    async def memory_detail(self):
        memory_id = clean_text(request.args.get("id", ""), 120)
        if not memory_id:
            return self._err("missing id", 400)
        record = await self.plugin.service.store.get_memory(memory_id)
        if not record:
            return self._err("memory not found", 404)
        payload = serialize_memory(record)
        # 2.6.0：evidence 原文默认不下发，只有显式 include_evidence=1/true 才带。
        if self._bool(request.args.get("include_evidence"), False):
            if self._bool(request.args.get("raw_evidence"), False):
                payload["evidence"] = record.evidence
            else:
                payload["evidence"] = sanitize_evidence_display_text(record.evidence, limit=4000)
        payload["metadata"] = record.metadata
        payload["merged_count"] = record.merged_count
        payload["content_fingerprint"] = record.content_fingerprint
        source_meta = None
        resolver = getattr(self.plugin.service.store, "resolve_memory_source_timeline_rows", None)
        if callable(resolver):
            try:
                source_meta = await resolver(memory_id)
            except Exception:
                source_meta = None
        if isinstance(source_meta, dict):
            payload["resummarize_eligible"] = bool(source_meta.get("resummarize_eligible"))
            payload["source_event_count"] = int(source_meta.get("source_event_count") or 0)
            payload["can_revert_resummarize"] = bool(source_meta.get("can_revert_resummarize"))
            payload["resummarize_history_count"] = int(source_meta.get("resummarize_history_count") or 0)
        else:
            raw_meta = record.metadata if isinstance(record.metadata, dict) else {}
            raw_hist = raw_meta.get("resummarize_history")
            hist_cnt = len(raw_hist) if isinstance(raw_hist, list) else 0
            payload["resummarize_eligible"] = False
            payload["source_event_count"] = 0
            payload["can_revert_resummarize"] = hist_cnt > 0
            payload["resummarize_history_count"] = hist_cnt
        return self._ok({"memory": payload})

    async def memory_resummarize(self):
        """Preview, apply, or revert one-click re-summarization from preserved timeline rows."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        memory_id = clean_text(payload.get("id") or payload.get("memory_id"), 120)
        if not memory_id:
            return self._err("missing id", 400)
        action = clean_text(payload.get("action"), 24).lower() or "preview"
        if action not in {"preview", "apply", "revert"}:
            return self._err("action 必须为 preview（预览）、apply（重新总结）或 revert（撤销回滚）", 400)
        try:
            result = await self.plugin.service.resummarize_memory_from_timeline(
                memory_id,
                action=action,
            )
        except LookupError:
            return self._err("memory not found", 404)
        except MemoryRevisionError as exc:
            return self._err(clean_text(exc, 300), 409)
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        except RuntimeError as exc:
            return self._err(clean_text(exc, 300), 422)
        except Exception as exc:
            logger.exception("基于原文重新总结记忆失败")
            return self._err(f"重新总结失败：{clean_text(exc, 240)}", 500)

        data = dict(result) if isinstance(result, dict) else {"ok": True}
        record = data.pop("memory_record", None)
        if record is not None:
            mem_payload = serialize_memory(record)
            mem_payload["metadata"] = record.metadata
            mem_payload["merged_count"] = record.merged_count
            mem_payload["content_fingerprint"] = record.content_fingerprint
            mem_payload["resummarize_eligible"] = bool(data.get("resummarize_eligible", False))
            mem_payload["source_event_count"] = int(data.get("source_event_count") or 0)
            mem_payload["can_revert_resummarize"] = bool(data.get("can_revert_resummarize", False))
            mem_payload["resummarize_history_count"] = int(data.get("history_count") or 0)
            data["memory"] = mem_payload
        return self._ok({"data": data})

    async def memory_update(self):
        payload = await self._json()
        memory_id = clean_text(payload.get("id"), 120)
        if not memory_id:
            return self._err("missing id", 400)
        current = await self.plugin.service.store.get_memory(memory_id)
        if current is None:
            return self._err("memory not found", 404)
        validity_status = self._optional_choice(payload, "validity_status", VALIDITY_STATUSES)
        durability = self._optional_choice(payload, "durability", DURABILITY_LEVELS)
        sensitivity = self._optional_choice(payload, "sensitivity", SENSITIVITY_LEVELS)
        try:
            valid_from = self._optional_iso_timestamp(payload, "valid_from")
            valid_to = self._optional_iso_timestamp(payload, "valid_to")
            salience = self._optional_unit_score(payload, "salience")
        except ValueError as exc:
            return self._err(clean_text(exc, 240), 400)
        if validity_status is False:
            return self._err("invalid validity_status", 400)
        if durability is False:
            return self._err("invalid durability", 400)
        if sensitivity is False:
            return self._err("invalid sensitivity", 400)
        effective_valid_from = valid_from if valid_from is not None else current.valid_from
        effective_valid_to = valid_to if valid_to is not None else current.valid_to
        if (
            effective_valid_from
            and effective_valid_to
            and self._iso_timestamp_number(effective_valid_from)
            > self._iso_timestamp_number(effective_valid_to)
        ):
            return self._err("valid_from must not be later than valid_to", 400)
        ok = await self.plugin.service.store.update_memory_payload(
            memory_id,
            memory_type=payload.get("memory_type"),
            content=payload.get("content"),
            evidence=payload.get("evidence"),
            importance=payload.get("importance"),
            confidence=payload.get("confidence"),
            visibility=payload.get("visibility"),
            lifecycle=payload.get("lifecycle"),
            validity_status=validity_status,
            valid_from=valid_from,
            valid_to=valid_to,
            salience=salience,
            durability=durability,
            sensitivity=sensitivity,
        )
        if not ok:
            return self._err("memory not found", 404)
        invalidate = getattr(self.plugin.service, "invalidate_retrieval_cache", None)
        if callable(invalidate):
            invalidate()
        return self._ok({"updated": ok})

    async def memory_remediate(self):
        """Audited, reversible one-click remediation for excluded Microscope memories."""
        payload = await self._json()
        memory_id = clean_text(payload.get("id"), 120)
        if not memory_id:
            return self._err("missing id", 400)
        action = clean_text(payload.get("action"), 40).lower()
        if action not in REMEDIATION_ACTIONS:
            return self._err("invalid remediation action", 400)
        store = self.plugin.service.store
        current = await store.get_memory(memory_id)
        if current is None:
            return self._err("memory not found", 404)
        previous_state = payload.get("previous_state")
        if previous_state is not None and not isinstance(previous_state, dict):
            return self._err("invalid previous_state", 400)
        try:
            update_kwargs, captured_prev, summary_zh = plan_memory_remediation(
                current,
                action,
                previous_state=previous_state,
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 240), 400)
        try:
            ok = await store.update_memory_payload(memory_id, **update_kwargs)
        except MemoryStoreUnavailableError as exc:
            return self._err(f"修复失败：{self._database_unavailable_message(exc)}", 503)
        except sqlite3.Error as exc:
            logger.exception("[MemoryCompanion] Microscope 修复写入异常 id=%s action=%s", memory_id, action)
            return self._err(f"修复失败：记忆库写入异常（{clean_text(exc, 240)}）", 503)
        if not ok:
            return self._err("remediation update rejected (conflict or missing memory)", 409)
        invalidate_service = getattr(self.plugin.service, "invalidate_retrieval_cache", None)
        if callable(invalidate_service):
            invalidate_service()
        invalidate_store = getattr(store, "invalidate_registered_caches", None)
        if callable(invalidate_store):
            try:
                invalidate_store(reason="memory_remediate")
            except Exception:
                pass
        updated = await store.get_memory(memory_id)
        logger.info(
            "[MemoryCompanion] Microscope 记忆修复完成 id=%s action=%s reason_code=%s",
            memory_id,
            action,
            clean_text(payload.get("reason_code"), 80) or "-",
        )
        return self._ok(
            {
                "ok": True,
                "id": memory_id,
                "action": action,
                "summary": summary_zh,
                "previous_state": captured_prev,
                "memory": serialize_memory(updated) if updated is not None else None,
            }
        )

    async def memory_rebind_owner(self):
        payload = await self._json()
        try:
            result = await self.plugin.service.rebind_memory_owners(payload)
            return self._ok({"data": result})
        except ValueError as exc:
            return self._err(str(exc), 400)
        except Exception as exc:
            logger.exception("记忆 Bot 归属修正失败")
            return self._err(f"记忆 Bot 归属修正失败: {exc}", 500)

    @staticmethod
    def _database_unavailable_message(exc: BaseException) -> str:
        message = clean_text(exc, 900) or "记忆库暂时无法写入"
        reason = clean_text(getattr(exc, "reason", ""), 80)
        if reason and reason not in message:
            return f"{message}（{reason}）"
        return message

    async def memory_delete(self):
        payload = await self._json()
        memory_id = clean_text(payload.get("id"), 120)
        if not memory_id:
            return self._err("missing id", 400)
        try:
            ok = await self.plugin.service.store.delete_memory(memory_id)
        except MemoryStoreUnavailableError as exc:
            # A bare 500 with no body is what made this look like a random
            # plugin bug: the memory stayed in place and the panel only said
            # "Internal server error".  Report what actually blocked the write
            # and keep the original diagnostic for the operations page.
            logger.warning(
                "[MemoryCompanion] 删除记忆时记忆库不可写 id=%s reason=%s 诊断=%s",
                memory_id,
                exc.reason or "unknown",
                json.dumps(exc.diagnostics, ensure_ascii=False),
            )
            return self._err(
                f"删除失败：{self._database_unavailable_message(exc)}",
                503,
                extra={
                    "code": "database_unavailable",
                    "reason": exc.reason or "database_unavailable",
                    "detail": exc.diagnostics,
                },
            )
        except sqlite3.Error as exc:
            logger.exception("[MemoryCompanion] 删除记忆时 SQLite 写入异常 id=%s", memory_id)
            return self._err(
                f"删除失败：记忆库写入异常（{clean_text(exc, 300)}），原记忆未被删除",
                503,
                extra={"code": "database_error"},
            )
        if not ok:
            return self._err("memory not found", 404)
        return self._ok({"deleted": bool(ok)})

    async def memory_visibility(self):
        payload = await self._json()
        ok = await self.plugin.service.store.update_memory_visibility(
            clean_text(payload.get("id"), 120),
            clean_text(payload.get("visibility"), 40),
        )
        return self._ok({"updated": ok})

    async def memory_lifecycle(self):
        payload = await self._json()
        ok = await self.plugin.service.store.update_memory_lifecycle(
            clean_text(payload.get("id"), 120),
            clean_text(payload.get("lifecycle"), 40),
        )
        return self._ok({"updated": ok})

    def _prompt_override_store(self) -> PromptOverrideStore:
        existing = getattr(self.plugin.service, "prompt_overrides", None)
        if isinstance(existing, PromptOverrideStore):
            return existing
        return PromptOverrideStore(getattr(self.plugin.service, "data_dir", None))

    async def prompt_templates(self):
        """Bridge-safe admin+CSRF endpoint for listing, saving, and resetting prompt templates."""
        payload = await self._json()
        action = clean_text(payload.get("action") or "list", 24).lower()
        store = self._prompt_override_store()
        if action == "list":
            templates = store.list_templates()
            return self._ok(
                {
                    "templates": templates,
                    "overridden_count": sum(1 for item in templates if item["overridden"]),
                    "storage_file": PROMPT_OVERRIDES_FILENAME,
                }
            )
        if action == "save":
            template_id = clean_text(payload.get("template_id"), 64)
            content = payload.get("content")
            try:
                result = store.save_override(template_id, content)
            except ValueError as exc:
                return self._err(str(exc), 400)
            except OSError as exc:
                return self._err(f"保存提示词模板失败：{clean_text(exc, 240)}", 500)
            result["storage_file"] = PROMPT_OVERRIDES_FILENAME
            return self._ok(result)
        if action == "reset":
            template_id = clean_text(payload.get("template_id"), 64)
            reset_all = bool(payload.get("reset_all")) or template_id == "*"
            try:
                result = store.reset_override(
                    None if reset_all else template_id,
                    reset_all=reset_all,
                )
            except ValueError as exc:
                return self._err(str(exc), 400)
            except OSError as exc:
                return self._err(f"恢复默认提示词失败：{clean_text(exc, 240)}", 500)
            result["storage_file"] = PROMPT_OVERRIDES_FILENAME
            return self._ok(result)
        return self._err("action must be 'list', 'save', or 'reset'", 400)

    @staticmethod
    def _format_memories_markdown(records: list[dict[str, Any]], exported_at: str) -> str:
        lines = [
            "# 选中记忆导出",
            "",
            f"- 导出时间：{exported_at}",
            f"- 记忆条数：{len(records)}",
            "",
        ]
        for idx, item in enumerate(records, start=1):
            mid = clean_text(item.get("id"), 120) or f"#{idx}"
            mtype = clean_text(item.get("memory_type"), 40) or "memory"
            scope = clean_text(item.get("scope"), 32) or "-"
            lifecycle = clean_text(item.get("lifecycle"), 32) or "-"
            importance = item.get("importance")
            imp_str = f"{float(importance):.2f}" if isinstance(importance, (int, float)) else "-"
            when = clean_text(item.get("updated_at_local") or item.get("updated_at") or item.get("created_at"), 64) or "-"
            subject = item.get("subject") if isinstance(item.get("subject"), dict) else {}
            subject_name = clean_text(subject.get("name"), 80)
            content = clean_text(item.get("content"), 4000) or "（空）"
            lines.append(f"## {idx}. {mid}")
            meta = [
                f"类型：`{mtype}`",
                f"范围：`{scope}`",
                f"重要度：`{imp_str}`",
                f"生命周期：`{lifecycle}`",
                f"时间：{when}",
            ]
            if subject_name:
                meta.append(f"主体：{subject_name}")
            lines.append("- " + " · ".join(meta))
            lines.append("")
            lines.append(content)
            facts = item.get("key_facts")
            if isinstance(facts, list) and facts:
                lines.append("")
                lines.append("**关键事实**")
                for fact in facts[:12]:
                    text = clean_text(fact, 300)
                    if text:
                        lines.append(f"- {text}")
            topics = item.get("topics")
            if isinstance(topics, list) and topics:
                clean_topics = [clean_text(t, 40) for t in topics[:10] if clean_text(t, 40)]
                if clean_topics:
                    lines.append("")
                    lines.append("标签：" + " / ".join(f"`{t}`" for t in clean_topics))
            lines.append("")
            lines.append("---")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    async def memories_batch(self):
        """Bridge-safe admin+CSRF endpoint for batch archive, importance/tier, export, and delete."""
        payload = await self._json()
        action = clean_text(payload.get("action"), 32).lower()
        if action not in {"archive", "set_importance", "delete", "export"}:
            return self._err("action must be 'archive', 'set_importance', 'delete', or 'export'", 400)

        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return self._err("ids must be a non-empty list", 400)
        ids: list[str] = []
        seen: set[str] = set()
        for raw_id in raw_ids:
            mid = clean_text(raw_id, 120)
            if mid and mid not in seen:
                seen.add(mid)
                ids.append(mid)
        if not ids:
            return self._err("ids must contain at least one valid memory id", 400)
        if len(ids) > MAX_BATCH_MEMORY_IDS:
            return self._err(f"单次批量操作最多支持 {MAX_BATCH_MEMORY_IDS} 条记忆。", 400)

        store = self.plugin.service.store

        if action == "archive":
            updated_ids: list[str] = []
            failed_ids: list[str] = []
            for mid in ids:
                try:
                    ok = await store.update_memory_lifecycle(mid, "archived")
                except (MemoryStoreUnavailableError, sqlite3.Error) as exc:
                    return self._err(f"批量归档失败：{self._database_unavailable_message(exc)}", 503)
                if ok:
                    updated_ids.append(mid)
                else:
                    failed_ids.append(mid)
            if updated_ids:
                invalidate = getattr(store, "invalidate_registered_caches", None)
                if callable(invalidate):
                    await asyncio.to_thread(invalidate, reason="memories_batch_archive")
            return self._ok(
                {
                    "action": "archive",
                    "requested": len(ids),
                    "succeeded": len(updated_ids),
                    "failed": len(failed_ids),
                    "updated_ids": updated_ids,
                    "failed_ids": failed_ids,
                }
            )

        if action == "set_importance":
            importance: float | None = None
            if "importance" in payload and payload.get("importance") not in (None, ""):
                try:
                    importance = float(payload.get("importance"))
                except (TypeError, ValueError):
                    return self._err("importance must be a number between 0 and 1", 400)
                if not (0.0 <= importance <= 1.0):
                    return self._err("importance must be between 0.0 and 1.0", 400)
                importance = round(importance, 3)

            lifecycle: str | None = None
            if "lifecycle" in payload and clean_text(payload.get("lifecycle"), 40):
                lc = clean_text(payload.get("lifecycle"), 40)
                if lc not in BATCH_LIFECYCLE_VALUES:
                    return self._err("invalid lifecycle value", 400)
                lifecycle = lc

            durability = self._optional_choice(payload, "durability", DURABILITY_LEVELS)
            if durability is False:
                return self._err("invalid durability value", 400)

            if importance is None and lifecycle is None and durability is None:
                return self._err("请至少提供 importance、lifecycle 或 durability 之一。", 400)

            updated_ids = []
            failed_ids = []
            for mid in ids:
                try:
                    ok = await store.update_memory_payload(
                        mid,
                        importance=importance,
                        lifecycle=lifecycle,
                        durability=durability,
                    )
                except (MemoryStoreUnavailableError, sqlite3.Error) as exc:
                    return self._err(f"批量调整失败：{self._database_unavailable_message(exc)}", 503)
                if ok:
                    updated_ids.append(mid)
                else:
                    failed_ids.append(mid)
            if updated_ids:
                invalidate = getattr(store, "invalidate_registered_caches", None)
                if callable(invalidate):
                    await asyncio.to_thread(invalidate, reason="memories_batch_set_importance")
            return self._ok(
                {
                    "action": "set_importance",
                    "requested": len(ids),
                    "succeeded": len(updated_ids),
                    "failed": len(failed_ids),
                    "importance": importance,
                    "lifecycle": lifecycle,
                    "durability": durability,
                    "updated_ids": updated_ids,
                    "failed_ids": failed_ids,
                }
            )

        if action == "delete":
            if payload.get("confirm_delete") is not True:
                return self._err("批量删除需要显式二次确认（confirm_delete=true）。", 400)
            try:
                confirm_count = int(payload.get("confirm_count") or 0)
            except (TypeError, ValueError):
                confirm_count = 0
            if confirm_count != len(ids):
                return self._err(f"二次确认数量不匹配：预期 {len(ids)} 条。", 400)

            deleted_ids: list[str] = []
            failed_ids = []
            for mid in ids:
                try:
                    ok = await store.delete_memory(mid)
                except MemoryStoreUnavailableError as exc:
                    return self._err(
                        f"批量删除中断：{self._database_unavailable_message(exc)}",
                        503,
                        extra={"deleted_ids": deleted_ids, "failed_ids": failed_ids},
                    )
                except sqlite3.Error as exc:
                    return self._err(
                        f"批量删除时 SQLite 写入异常（{clean_text(exc, 240)}）",
                        503,
                        extra={"deleted_ids": deleted_ids, "failed_ids": failed_ids},
                    )
                if ok:
                    deleted_ids.append(mid)
                else:
                    failed_ids.append(mid)
            if deleted_ids:
                invalidate = getattr(store, "invalidate_registered_caches", None)
                if callable(invalidate):
                    await asyncio.to_thread(invalidate, reason="memories_batch_delete")
            return self._ok(
                {
                    "action": "delete",
                    "requested": len(ids),
                    "succeeded": len(deleted_ids),
                    "failed": len(failed_ids),
                    "deleted_ids": deleted_ids,
                    "failed_ids": failed_ids,
                }
            )

        # action == "export"
        fmt = clean_text(payload.get("format") or "json", 20).lower()
        if fmt in {"md", "markdown"}:
            fmt = "markdown"
        elif fmt != "json":
            return self._err("format must be 'json' or 'markdown'", 400)

        exported: list[dict[str, Any]] = []
        missing_ids: list[str] = []
        for mid in ids:
            record = await store.get_memory(mid)
            if record is None:
                missing_ids.append(mid)
                continue
            item = serialize_memory(record)
            item["metadata"] = record.metadata
            exported.append(item)

        now_local = datetime.now(local_tz())
        exported_at = now_local.isoformat(timespec="seconds")
        stamp = now_local.strftime("%Y%m%d-%H%M%S")
        if fmt == "markdown":
            content = self._format_memories_markdown(exported, exported_at)
            filename = f"memories-selected-{stamp}.md"
            mime = "text/markdown;charset=utf-8"
        else:
            bundle = {
                "schema": "memory_companion.memories_export.v1",
                "exported_at": exported_at,
                "count": len(exported),
                "memories": exported,
            }
            content = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
            filename = f"memories-selected-{stamp}.json"
            mime = "application/json;charset=utf-8"
        return self._ok(
            {
                "action": "export",
                "format": fmt,
                "requested": len(ids),
                "count": len(exported),
                "missing_ids": missing_ids,
                "filename": filename,
                "mime": mime,
                "content": content,
                "memories": exported,
            }
        )

    @staticmethod
    def _core_memory_time_flags(record: Any) -> tuple[bool, bool]:
        """Return ``(expired, not_yet_active)`` from valid_from / valid_to / expires_at."""
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        now = datetime.now(timezone.utc)
        expired = False
        not_yet_active = False
        for raw, is_end in (
            (getattr(record, "valid_from", ""), False),
            (getattr(record, "valid_to", ""), True),
            (metadata.get("expires_at", ""), True),
        ):
            text = clean_text(raw, 80)
            if not text:
                continue
            try:
                bound = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                continue
            if bound.tzinfo is None:
                bound = bound.replace(tzinfo=timezone.utc)
            if is_end and now >= bound:
                expired = True
            elif not is_end and now < bound:
                not_yet_active = True
        return expired, not_yet_active

    @classmethod
    def _core_memory_payload(cls, record: Any) -> dict[str, Any]:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        owner_bot_id = clean_text(metadata.get("owner_bot_id") or record.owner_bot_id, 120)
        try:
            priority = max(0, min(100, int(metadata.get("core_priority", 50))))
        except (TypeError, ValueError):
            priority = 50
        try:
            revision = max(0, int(metadata.get("core_revision") or 0))
        except (TypeError, ValueError):
            revision = 0
        expired, not_yet_active = cls._core_memory_time_flags(record)
        return {
            "id": clean_text(record.id, 120),
            "label": clean_text(metadata.get("core_label"), 80),
            "content": record.content,
            "kind": clean_text(metadata.get("core_kind"), 32) or "fact",
            "scope": clean_text(metadata.get("core_scope"), 24) or "global",
            "target_id": clean_text(metadata.get("target_id"), 160),
            "target_name": clean_text(getattr(record.subject, "name", ""), 80),
            "bot_id": "" if owner_bot_id == "self" else owner_bot_id,
            "persona_id": clean_text(metadata.get("persona_id"), 120),
            "platform": clean_text(record.platform, 80),
            "session_id": clean_text(record.session_id, 220),
            "priority": priority,
            "enabled": metadata.get("core_enabled", True) is True,
            "revision": revision,
            "managed_by": clean_text(metadata.get("managed_by"), 48),
            "source_plugin": clean_text(getattr(record, "source_plugin", ""), 80),
            "expired": expired,
            "not_yet_active": not_yet_active,
            "valid_from": clean_text(record.valid_from, 80),
            "valid_to": clean_text(record.valid_to, 80),
            "updated_at": clean_text(record.updated_at, 80),
        }

    async def core_memory_list(self):
        try:
            records = await self.plugin.service.list_core_memory_blocks(include_expired=True)
        except TypeError:
            records = await self.plugin.service.list_core_memory_blocks()
        scope = clean_text(request.args.get("scope", ""), 24).lower()
        target_id = clean_text(request.args.get("target_id", ""), 160)
        blocks = [self._core_memory_payload(record) for record in records]
        if scope:
            blocks = [block for block in blocks if block["scope"] == scope]
        if target_id:
            blocks = [block for block in blocks if block["target_id"] == target_id]
        return self._ok({"blocks": blocks})

    async def core_memory_distill_preview(self):
        raw_max = request.args.get("max_blocks", "") if hasattr(request, "args") else ""
        raw_sal = request.args.get("min_salience", "") if hasattr(request, "args") else ""
        kwargs: dict[str, Any] = {}
        if clean_text(raw_max, 16):
            try:
                kwargs["max_blocks"] = max(1, min(50, int(raw_max)))
            except (TypeError, ValueError):
                return self._err("invalid_max_blocks", 400)
        if clean_text(raw_sal, 16):
            try:
                kwargs["min_salience"] = max(0.0, min(1.0, float(raw_sal)))
            except (TypeError, ValueError):
                return self._err("invalid_min_salience", 400)
        try:
            result = await self.plugin.service.preview_core_memory_distillation(**kwargs)
        except MemoryStoreUnavailableError as exc:
            logger.warning(
                "[MemoryCompanion] 预览核心记忆提炼时记忆库不可读 reason=%s",
                exc.reason or "unknown",
            )
            return self._err(
                f"预览失败：{self._database_unavailable_message(exc)}",
                503,
                extra={
                    "code": "database_unavailable",
                    "reason": exc.reason or "database_unavailable",
                    "detail": exc.diagnostics,
                },
            )
        except sqlite3.Error as exc:
            logger.exception("[MemoryCompanion] 预览核心记忆提炼时 SQLite 读取异常")
            return self._err(
                f"预览失败：记忆库读取异常（{clean_text(exc, 300)}）",
                503,
                extra={"code": "database_error"},
            )
        if result.get("ok"):
            return self._ok(result)
        code = clean_text(result.get("code"), 80) or "core_memory_distill_preview_failed"
        return self._err(code, 400)

    async def core_memory_distill(self):
        payload = await self._json()
        kwargs: dict[str, Any] = {}
        if isinstance(payload, dict):
            if payload.get("max_blocks") not in (None, ""):
                try:
                    kwargs["max_blocks"] = max(1, min(50, int(payload.get("max_blocks"))))
                except (TypeError, ValueError):
                    return self._err("invalid_max_blocks", 400)
            if payload.get("min_salience") not in (None, ""):
                try:
                    kwargs["min_salience"] = max(0.0, min(1.0, float(payload.get("min_salience"))))
                except (TypeError, ValueError):
                    return self._err("invalid_min_salience", 400)
        try:
            result = await self.plugin.service.distill_core_memory_blocks(**kwargs)
        except MemoryStoreUnavailableError as exc:
            logger.warning(
                "[MemoryCompanion] 提炼核心记忆时记忆库不可写 reason=%s",
                exc.reason or "unknown",
            )
            return self._err(
                f"提炼失败：{self._database_unavailable_message(exc)}",
                503,
                extra={
                    "code": "database_unavailable",
                    "reason": exc.reason or "database_unavailable",
                    "detail": exc.diagnostics,
                },
            )
        except sqlite3.Error as exc:
            logger.exception("[MemoryCompanion] 提炼核心记忆时 SQLite 写入异常")
            return self._err(
                f"提炼失败：记忆库写入异常（{clean_text(exc, 300)}）",
                503,
                extra={"code": "database_error"},
            )
        if result.get("ok"):
            return self._ok(result)
        code = clean_text(result.get("code"), 80) or "core_memory_distill_failed"
        status = 409 if code in {"revision_conflict", "memory_type_conflict", "label_conflict"} else 400
        return self._err(code, status)

    async def core_memory_upsert(self):
        payload = await self._json()
        if isinstance(payload, dict):
            payload = dict(payload)
            payload["managed_by"] = "memory_panel"
        try:
            result = await self.plugin.service.save_core_memory_block(payload)
        except MemoryStoreUnavailableError as exc:
            logger.warning(
                "[MemoryCompanion] 保存核心记忆时记忆库不可写 reason=%s",
                exc.reason or "unknown",
            )
            return self._err(
                f"保存失败：{self._database_unavailable_message(exc)}",
                503,
                extra={
                    "code": "database_unavailable",
                    "reason": exc.reason or "database_unavailable",
                    "detail": exc.diagnostics,
                },
            )
        except sqlite3.Error as exc:
            logger.exception("[MemoryCompanion] 保存核心记忆时 SQLite 写入异常")
            return self._err(
                f"保存失败：记忆库写入异常（{clean_text(exc, 300)}）",
                503,
                extra={"code": "database_error"},
            )
        if result.get("ok"):
            return self._ok(result)
        code = clean_text(result.get("code"), 80) or "core_memory_save_failed"
        status = 409 if code in {"revision_conflict", "memory_type_conflict", "label_conflict"} else 400
        return self._err(code, status)

    async def core_memory_delete(self):
        payload = await self._json()
        memory_id = clean_text(payload.get("id"), 120)
        if not memory_id:
            return self._err("missing id", 400)
        try:
            result = await self.plugin.service.delete_core_memory_block(memory_id)
        except MemoryStoreUnavailableError as exc:
            logger.warning(
                "[MemoryCompanion] 删除核心记忆时记忆库不可写 id=%s reason=%s",
                memory_id,
                exc.reason or "unknown",
            )
            return self._err(
                f"删除失败：{self._database_unavailable_message(exc)}",
                503,
                extra={
                    "code": "database_unavailable",
                    "reason": exc.reason or "database_unavailable",
                    "detail": exc.diagnostics,
                },
            )
        except sqlite3.Error as exc:
            logger.exception("[MemoryCompanion] 删除核心记忆时 SQLite 写入异常 id=%s", memory_id)
            return self._err(
                f"删除失败：记忆库写入异常（{clean_text(exc, 300)}）",
                503,
                extra={"code": "database_error"},
            )
        if result.get("ok"):
            return self._ok({"deleted": True})
        code = clean_text(result.get("code"), 80) or "core_memory_delete_failed"
        status = 404 if code == "not_found" else 409
        return self._err(code, status)

    async def acl(self):
        owner_scope = clean_text(request.args.get("scope", ""), 40)
        owner_id = clean_text(request.args.get("id", ""), 160)
        error = self._acl_window_error(owner_scope, owner_id)
        if error:
            return self._err(error, 400)
        can_read = await self.plugin.service.store.list_acl_rules(
            reader_scope=owner_scope,
            reader_id=owner_id,
            enabled_only=True,
        )
        can_be_read_by = await self.plugin.service.store.list_acl_rules(
            owner_scope=owner_scope,
            owner_id=owner_id,
            enabled_only=True,
        )
        policy = await self.plugin.service.store.get_acl_policy(owner_scope, owner_id)
        return self._ok(
            {
                "owner": {"scope": owner_scope, "id": owner_id},
                "policy": policy,
                "can_read": can_read,
                "can_be_read_by": can_be_read_by,
            }
        )

    async def acl_upsert(self):
        payload = await self._json()
        owner_scope = clean_text(payload.get("owner_scope"), 40)
        owner_id = clean_text(payload.get("owner_id"), 160)
        reader_scope = clean_text(payload.get("reader_scope"), 40)
        reader_id = clean_text(payload.get("reader_id"), 160)
        error = self._acl_window_error(owner_scope, owner_id) or self._acl_window_error(reader_scope, reader_id)
        if error:
            return self._err(error, 400)
        if owner_scope == reader_scope and owner_id == reader_id:
            return self._err("same window does not need ACL", 400)
        rule = await self.plugin.service.store.upsert_acl_rule(
            owner_scope=owner_scope,
            owner_id=owner_id,
            reader_scope=reader_scope,
            reader_id=reader_id,
            effect=self._acl_effect(payload.get("effect")),
            enabled=self._bool(payload.get("enabled"), True),
            note=clean_text(payload.get("note"), 300),
        )
        return self._ok({"rule": rule})

    async def acl_policy(self):
        payload = await self._json()
        window_scope = clean_text(payload.get("scope") or payload.get("window_scope"), 40)
        window_id = clean_text(payload.get("id") or payload.get("window_id"), 160)
        error = self._acl_window_error(window_scope, window_id)
        if error:
            return self._err(error, 400)
        policy_values: dict[str, Any] = {
            "window_scope": window_scope,
            "window_id": window_id,
            "read_mode": self._acl_mode(payload.get("read_mode")),
            "share_mode": self._acl_mode(payload.get("share_mode")),
        }
        for key in ("capture_enabled", "recall_enabled"):
            if key in payload:
                value = payload.get(key)
                if value is not None and not isinstance(value, (bool, int, str)):
                    return self._err(f"{key} must be a boolean or null", 400)
                policy_values[key] = value
        policy = await self.plugin.service.store.upsert_acl_policy(**policy_values)
        return self._ok({"policy": policy})

    async def acl_delete(self):
        payload = await self._json()
        ok = await self.plugin.service.store.delete_acl_rule(clean_text(payload.get("id"), 120))
        return self._ok({"deleted": ok})

    async def acl_explain(self):
        """Explain step-by-step why reader can or cannot read memories from owner."""
        owner_scope = clean_text(request.args.get("owner_scope", ""), 40)
        owner_id = clean_text(request.args.get("owner_id", ""), 160)
        reader_scope = clean_text(request.args.get("reader_scope", ""), 40)
        reader_id = clean_text(request.args.get("reader_id", ""), 160)
        error = self._acl_window_error(owner_scope, owner_id) or self._acl_window_error(reader_scope, reader_id)
        if error:
            return self._err(error, 400)
        snap = await self._load_acl_topology_snapshot()
        eval_ctx = build_evaluation_context(
            scope_control=snap["scope_control"],
            visibility=snap["visibility_defaults"],
            rules=snap["all_rules"],
            policies=snap["all_policies"],
            windows=snap["windows"],
        )
        verdict = evaluate_window_access(owner_scope, owner_id, reader_scope, reader_id, eval_ctx)
        return self._ok(verdict.as_explain_dict())

    async def acl_policy_delete(self):
        """Delete a custom per-window ACL policy so the window inherits scope defaults again."""
        payload = await self._json()
        window_scope = clean_text(payload.get("scope") or payload.get("window_scope"), 40)
        window_id = clean_text(payload.get("id") or payload.get("window_id"), 160)
        error = self._acl_window_error(window_scope, window_id)
        if error:
            return self._err(error, 400)
        deleted = await self.plugin.service.store.delete_acl_policy(window_scope, window_id)
        return self._ok({"deleted": deleted, "window_scope": window_scope, "window_id": window_id})

    async def acl_batch(self):
        """Preview (dry_run=true) or atomically apply a batch of ACL rule/policy mutations."""
        payload = await self._json()
        dry_run = self._bool(payload.get("dry_run"), True)
        raw_upserts = payload.get("upsert_rules") or []
        raw_deletes = payload.get("delete_rule_ids") or []
        raw_pol_upserts = payload.get("upsert_policies") or []
        raw_pol_deletes = payload.get("delete_policies") or []
        if not all(isinstance(x, list) for x in (raw_upserts, raw_deletes, raw_pol_upserts, raw_pol_deletes)):
            return self._err("batch fields must be arrays", 400)
        if len(raw_upserts) + len(raw_deletes) + len(raw_pol_upserts) + len(raw_pol_deletes) > 200:
            return self._err("batch size exceeds 200 operations", 400)

        upsert_rules: list[dict[str, Any]] = []
        for item in raw_upserts:
            if not isinstance(item, dict):
                return self._err("invalid upsert_rules item", 400)
            os_ = clean_text(item.get("owner_scope"), 40)
            oid = clean_text(item.get("owner_id"), 160)
            rs_ = clean_text(item.get("reader_scope"), 40)
            rid = clean_text(item.get("reader_id"), 160)
            error = self._acl_window_error(os_, oid) or self._acl_window_error(rs_, rid)
            if error:
                return self._err(error, 400)
            if os_ == rs_ and oid == rid:
                return self._err("same window does not need ACL", 400)
            upsert_rules.append({
                "owner_scope": os_,
                "owner_id": oid,
                "reader_scope": rs_,
                "reader_id": rid,
                "effect": self._acl_effect(item.get("effect")),
                "enabled": self._bool(item.get("enabled"), True),
                "note": clean_text(item.get("note"), 300),
            })

        delete_rule_ids = [clean_text(rid, 120) for rid in raw_deletes if clean_text(rid, 120)]

        upsert_policies: list[dict[str, Any]] = []
        for item in raw_pol_upserts:
            if not isinstance(item, dict):
                return self._err("invalid upsert_policies item", 400)
            ws = clean_text(item.get("window_scope") or item.get("scope"), 40)
            wid = clean_text(item.get("window_id") or item.get("id"), 160)
            error = self._acl_window_error(ws, wid)
            if error:
                return self._err(error, 400)
            pol_item: dict[str, Any] = {
                "window_scope": ws,
                "window_id": wid,
                "read_mode": self._acl_mode(item.get("read_mode")),
                "share_mode": self._acl_mode(item.get("share_mode")),
            }
            for key in ("capture_enabled", "recall_enabled"):
                if key in item:
                    value = item.get(key)
                    if value is not None and not isinstance(value, (bool, int, str)):
                        return self._err(f"{key} must be a boolean or null", 400)
                    pol_item[key] = value
            upsert_policies.append(pol_item)

        delete_policies: list[dict[str, str]] = []
        for item in raw_pol_deletes:
            if not isinstance(item, dict):
                return self._err("invalid delete_policies item", 400)
            ws = clean_text(item.get("window_scope") or item.get("scope"), 40)
            wid = clean_text(item.get("window_id") or item.get("id"), 160)
            error = self._acl_window_error(ws, wid)
            if error:
                return self._err(error, 400)
            delete_policies.append({"window_scope": ws, "window_id": wid})

        snap = await self._load_acl_topology_snapshot()
        before_ctx = build_evaluation_context(
            scope_control=snap["scope_control"],
            visibility=snap["visibility_defaults"],
            rules=snap["all_rules"],
            policies=snap["all_policies"],
            windows=snap["windows"],
        )

        # Simulate post-batch rules & policies in memory to compute exact effective diff.
        del_id_set = set(delete_rule_ids)
        sim_rules_by_pair: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        deleted_rule_details: list[dict[str, Any]] = []
        for existing in snap["all_rules"]:
            rid_str = clean_text(existing.get("id"), 120)
            if rid_str in del_id_set:
                deleted_rule_details.append(existing)
                continue
            key = (
                clean_text(existing.get("owner_scope"), 40),
                clean_text(existing.get("owner_id"), 160),
                clean_text(existing.get("reader_scope"), 40),
                clean_text(existing.get("reader_id"), 160),
            )
            sim_rules_by_pair[key] = dict(existing)
        for item in upsert_rules:
            key = (item["owner_scope"], item["owner_id"], item["reader_scope"], item["reader_id"])
            prev = sim_rules_by_pair.get(key)
            sim_rules_by_pair[key] = {**item, "id": (prev or {}).get("id", "preview")}

        sim_pol_by_key: dict[tuple[str, str], dict[str, Any]] = {
            (clean_text(p.get("window_scope"), 40), clean_text(p.get("window_id"), 160)): dict(p)
            for p in snap["all_policies"]
        }
        for item in delete_policies:
            sim_pol_by_key.pop((item["window_scope"], item["window_id"]), None)
        for item in upsert_policies:
            key = (item["window_scope"], item["window_id"])
            base = sim_pol_by_key.get(key) or self.plugin.service.store._default_acl_policy(key[0], key[1])
            merged = dict(base)
            if item.get("read_mode"):
                merged["read_mode"] = item["read_mode"]
            if item.get("share_mode"):
                merged["share_mode"] = item["share_mode"]
            if "capture_enabled" in item:
                merged["capture_enabled"] = self.plugin.service.store._normalize_acl_feature_override(item["capture_enabled"])
            if "recall_enabled" in item:
                merged["recall_enabled"] = self.plugin.service.store._normalize_acl_feature_override(item["recall_enabled"])
            sim_pol_by_key[key] = merged

        after_ctx = build_evaluation_context(
            scope_control=snap["scope_control"],
            visibility=snap["visibility_defaults"],
            rules=list(sim_rules_by_pair.values()),
            policies=list(sim_pol_by_key.values()),
            windows=snap["windows"],
        )

        # Compute before/after affected pairs across all real windows + touched windows.
        win_name_map = {
            (w["scope"], w["id"]): w.get("display_name") or w.get("target_name") or w["id"]
            for w in snap["windows"]
        }
        candidate_windows: set[tuple[str, str]] = {
            (w["scope"], w["id"]) for w in snap["windows"] if not w.get("is_system")
        }
        for item in upsert_rules:
            candidate_windows.add((item["owner_scope"], item["owner_id"]))
            candidate_windows.add((item["reader_scope"], item["reader_id"]))
        for item in deleted_rule_details:
            candidate_windows.add((clean_text(item.get("owner_scope"), 40), clean_text(item.get("owner_id"), 160)))
            candidate_windows.add((clean_text(item.get("reader_scope"), 40), clean_text(item.get("reader_id"), 160)))
        for item in upsert_policies:
            candidate_windows.add((item["window_scope"], item["window_id"]))
        for item in delete_policies:
            candidate_windows.add((item["window_scope"], item["window_id"]))

        affected_pairs: list[dict[str, Any]] = []
        cand_list = sorted(candidate_windows)
        for os_, oid in cand_list:
            for rs_, rid in cand_list:
                if (os_, oid) == (rs_, rid):
                    continue
                vb = evaluate_window_access(os_, oid, rs_, rid, before_ctx)
                va = evaluate_window_access(os_, oid, rs_, rid, after_ctx)
                if vb.effective_allowed != va.effective_allowed or vb.effective_state != va.effective_state:
                    affected_pairs.append({
                        "owner_scope": os_,
                        "owner_id": oid,
                        "owner_name": win_name_map.get((os_, oid), oid),
                        "reader_scope": rs_,
                        "reader_id": rid,
                        "reader_name": win_name_map.get((rs_, rid), rid),
                        "before_allowed": vb.effective_allowed,
                        "after_allowed": va.effective_allowed,
                        "before_state": vb.effective_state,
                        "after_state": va.effective_state,
                        "before_reason_zh": vb.reason_zh,
                        "after_reason_zh": va.reason_zh,
                    })

        preview = {
            "dry_run": dry_run,
            "applied": False,
            "summary": {
                "upsert_rules": len(upsert_rules),
                "delete_rules": len(deleted_rule_details),
                "upsert_policies": len(upsert_policies),
                "delete_policies": len(delete_policies),
                "effective_access_changes": sum(
                    1 for item in affected_pairs if item["before_allowed"] != item["after_allowed"]
                ),
                "affected_pair_count": len(affected_pairs),
            },
            "affected_pairs": affected_pairs[:80],
        }
        if dry_run:
            return self._ok(preview)

        applied = await self.plugin.service.store.apply_acl_batch(
            upsert_rules=upsert_rules,
            delete_rule_ids=delete_rule_ids,
            upsert_policies=upsert_policies,
            delete_policies=delete_policies,
        )
        preview["applied"] = True
        preview["result"] = applied
        return self._ok(preview)

    async def search_unified(self):
        """只读轻联邦实时搜索（零写锁）：精确 #ID 快查 + FTS5 BM25/多词分词 LIKE + 全量人物（突破 48 人上限）+ 星图节点。"""
        args = self._request_args()
        query = clean_text(args.get("q") or args.get("query") or "", 200)
        scope = clean_text(args.get("scope", ""), 40).lower()
        if scope not in {"", "all", "private", "group"}:
            scope = ""
        bot_id = clean_text(args.get("bot_id", ""), 120)
        raw_types = clean_text(args.get("types", "memory,person,node"), 80).lower()
        allowed_types = {"memory", "person", "node"}
        parsed_types = tuple(
            t.strip() for t in raw_types.split(",") if t.strip() in allowed_types
        ) or ("memory", "person", "node")
        limit = max(1, min(20, self._query_int("limit", 8)))
        if not query:
            return self._ok(
                {
                    "query": "",
                    "mode": "empty",
                    "exact_id_hit": False,
                    "memories": [],
                    "people": [],
                    "people_pinyin_candidates": [],
                    "nodes": [],
                    "elapsed_ms": 0.0,
                }
            )
        store = getattr(getattr(self.plugin, "service", None), "store", None)
        searcher = getattr(store, "unified_search", None)
        if not callable(searcher):
            return self._ok(
                {
                    "query": query,
                    "mode": "unavailable",
                    "exact_id_hit": False,
                    "memories": [],
                    "people": [],
                    "people_pinyin_candidates": [],
                    "nodes": [],
                    "elapsed_ms": 0.0,
                }
            )
        try:
            data = await searcher(
                query=query,
                scope=scope,
                bot_id=bot_id,
                types=parsed_types,
                limit=limit,
            )
            return self._no_store(self._ok(data))
        except Exception as exc:
            logger.warning("[MemoryCompanion] /search/unified 查询异常: %s", exc)
            return self._no_store(
                self._ok(
                    {
                        "query": query,
                        "mode": "degraded",
                        "exact_id_hit": False,
                        "memories": [],
                        "people": [],
                        "people_pinyin_candidates": [],
                        "nodes": [],
                        "elapsed_ms": 0.0,
                    }
                )
            )

    async def search(self):
        payload = await self._json()
        query = clean_text(payload.get("query"), 500)
        if not query:
            return self._err("missing query", 400)
        raw_context = {
            "session_id": clean_text(payload.get("session_id"), 200),
            "scope": clean_text(payload.get("scope"), 40).lower() or "unknown",
            "platform": clean_text(payload.get("platform"), 80),
            "user_id": clean_text(payload.get("user_id"), 120),
            "group_id": clean_text(payload.get("group_id"), 120),
        }
        requested_bot_id = clean_text(payload.get("bot_id"), 120)
        if requested_bot_id == "__all__":
            requested_bot_id = ""
        requested_persona_id = clean_text(payload.get("persona_id"), 96)
        if requested_persona_id == "__all__":
            requested_persona_id = ""
        context_mode = clean_text(
            payload.get("context_mode") or payload.get("search_mode"),
            20,
        ).lower() or "auto"
        context_mode = {"context": "session", "window": "session"}.get(context_mode, context_mode)
        if context_mode not in {"auto", "all", "session"}:
            return self._err("invalid context_mode", 400)
        parsed_scope, parsed_target = parse_scope_from_session(raw_context["session_id"])
        has_context_intent = (
            raw_context["scope"] in {"private", "group"}
            or any(raw_context[key] for key in ("session_id", "user_id", "group_id"))
            or bool(requested_bot_id)
        )
        if context_mode != "all":
            if raw_context["scope"] not in {"unknown", "private", "group"}:
                return self._err("invalid search scope", 400)
            if (
                parsed_scope in {"private", "group"}
                and raw_context["scope"] in {"private", "group"}
                and raw_context["scope"] != parsed_scope
            ):
                return self._err("search scope conflicts with session_id", 400)
            if (
                parsed_scope == "private"
                and parsed_target
                and raw_context["user_id"]
                and raw_context["user_id"] != parsed_target
            ):
                return self._err("private search target conflicts with session_id", 400)
            if (
                parsed_scope == "group"
                and parsed_target
                and raw_context["group_id"]
                and raw_context["group_id"] != parsed_target
            ):
                return self._err("group search target conflicts with session_id", 400)
            if raw_context["user_id"] and raw_context["group_id"]:
                return self._err("search context cannot contain both user_id and group_id", 400)
            if raw_context["scope"] == "private" and raw_context["group_id"]:
                return self._err("private search context cannot contain group_id", 400)
            if raw_context["scope"] == "group" and raw_context["user_id"]:
                return self._err("group search context cannot contain user_id", 400)
        normalized = normalize_session_context_fields(**raw_context)
        if context_mode != "all":
            if normalized["scope"] == "private" and normalized["group_id"]:
                return self._err("private search context cannot contain group_id", 400)
            if normalized["scope"] == "group" and normalized["user_id"]:
                return self._err("group search context cannot contain user_id", 400)
        has_session_context = bool(normalized["session_id"]) or (
            normalized["scope"] == "private" and bool(normalized["user_id"])
        ) or (
            normalized["scope"] == "group" and bool(normalized["group_id"])
        )
        if context_mode == "session" and not has_session_context:
            return self._err("missing valid private or group search context", 400)
        if context_mode == "auto" and has_context_intent and not has_session_context:
            return self._err("incomplete private or group search context", 400)
        admin_read_all = context_mode == "all" or (
            context_mode == "auto" and not has_context_intent
        )
        effective_bot_id = requested_bot_id
        effective_persona_id = requested_persona_id
        auto_resolved_fields: list[str] = []
        if admin_read_all:
            normalized = {
                "session_id": "",
                "scope": "unknown",
                "platform": "",
                "user_id": "",
                "group_id": "",
            }
        elif not effective_bot_id or not effective_persona_id:
            store = getattr(self.plugin.service, "store", None)
            resolver = getattr(store, "resolve_search_window_context", None)
            if callable(resolver):
                try:
                    resolved = await resolver(
                        scope=normalized["scope"],
                        session_id=normalized["session_id"],
                        user_id=normalized["user_id"],
                        group_id=normalized["group_id"],
                        bot_id=effective_bot_id,
                    )
                except Exception:
                    resolved = {}
                if isinstance(resolved, dict):
                    if not effective_bot_id and clean_text(resolved.get("bot_id"), 120):
                        effective_bot_id = clean_text(resolved.get("bot_id"), 120)
                        auto_resolved_fields.append("bot_id")
                    if not effective_persona_id and clean_text(resolved.get("persona_id"), 96):
                        effective_persona_id = clean_text(resolved.get("persona_id"), 96)
                        auto_resolved_fields.append("persona_id")
        ctx = SessionContext(
            session_id=normalized["session_id"],
            scope=normalized["scope"],
            platform=normalized["platform"],
            user_id=normalized["user_id"],
            user_name=clean_text(payload.get("user_name"), 80),
            group_id=normalized["group_id"],
            group_name=clean_text(payload.get("group_name"), 80),
            bot_id=effective_bot_id,
            persona_id=effective_persona_id,
            message_text=query,
        )
        top_k = max(1, min(50, self._int(payload.get("top_k"), 8)))
        raw_temporal_scope = payload.get("temporal_recall_scope")
        explicit_temporal_scope = (
            clean_text(raw_temporal_scope, 40).lower()
            if isinstance(raw_temporal_scope, str) and raw_temporal_scope.strip()
            else None
        )
        parsed_now = None
        raw_now = clean_text(payload.get("now"), 80)
        if raw_now:
            try:
                parsed_now = datetime.fromisoformat(raw_now.replace("Z", "+00:00"))
            except Exception:
                parsed_now = None
        time_intent = None
        resolve_ti = getattr(self.plugin.service, "_resolve_turn_time_intent", None)
        if callable(resolve_ti):
            time_intent = await resolve_ti(
                ctx,
                query,
                now=parsed_now,
                explicit_temporal_scope=explicit_temporal_scope,
                allow_standalone_laya=False,
                allow_aux_llm=False,
            )
        else:
            from .core.time_intent import parse_time_intent as _parse_ti

            time_intent = _parse_ti(
                query,
                now=parsed_now,
                temporal_recall_scope=explicit_temporal_scope,
            )
        query_for_ti = getattr(self.plugin.service, "_query_for_time_intent", None)
        retrieval_query = (
            query_for_ti(query, time_intent)
            if callable(query_for_ti) and time_intent is not None
            else query
        )
        slot_map: dict[str, list[Any]] = {}
        search_context_slots = getattr(self.plugin.service, "search_context_slots", None)
        backoff_search = getattr(self.plugin.service, "_search_time_window_with_backoff", None)
        if time_intent is not None and time_intent.active and callable(backoff_search):
            results, blocked, slot_map, time_intent = await backoff_search(
                ctx,
                retrieval_query,
                top_k,
                time_intent,
                admin_read_all=admin_read_all,
                now=parsed_now,
            )
        elif callable(search_context_slots):
            results, blocked, slot_map = await search_context_slots(
                retrieval_query,
                ctx,
                top_k,
                admin_read_all=admin_read_all,
                time_intent=time_intent if (time_intent is not None and time_intent.active) else None,
            )
        else:
            results, blocked = await self.plugin.service.search_with_diagnostics(
                retrieval_query,
                ctx,
                top_k,
                admin_read_all=admin_read_all,
            )
            slot_map = {"stable_memory": results} if results else {}
        slot_limits: dict[str, int] = {}
        slot_limit_builder = getattr(self.plugin.service, "_slot_limits", None)
        if callable(slot_limit_builder):
            slot_limits = slot_limit_builder(
                top_k,
                query=query,
                time_intent=time_intent if (time_intent is not None and time_intent.active) else None,
            )
        capped_slots: set[str] = set()
        cap_builder = getattr(self.plugin.service, "_slot_capped_slots", None)
        if callable(cap_builder):
            capped_slots = set(cap_builder(query, bot_id=effective_bot_id) or set())
        orchestration_enabled = callable(search_context_slots)
        config = getattr(self.plugin.service, "config", None)
        config_bool = getattr(config, "bool", None)
        if callable(config_bool):
            orchestration_enabled = orchestration_enabled and bool(
                config_bool("context_orchestration.enabled", True)
            )
        raw_index = getattr(self.plugin.service, "_last_blocked_index", None)
        blocked_index = self._collect_blocked_index(raw_index, blocked)
        search_id = self._store_blocked_snapshot(
            query=query,
            blocked_index=blocked_index,
            search_context={
                "mode": "all" if admin_read_all else "session",
                "scope": normalized["scope"],
                "session_id": normalized["session_id"],
                "user_id": normalized["user_id"],
                "group_id": normalized["group_id"],
                "bot_id": effective_bot_id,
                "persona_id": effective_persona_id,
            },
        )
        enriched_blocked = self._enrich_blocked_rows(blocked[:30], blocked_index)
        focus_memory_id = clean_text(payload.get("focus_memory_id"), 120)
        focus_status = (
            await self._resolve_focus_status(focus_memory_id, results, blocked_index)
            if focus_memory_id
            else None
        )
        path_info = getattr(self.plugin.service, "_last_retrieval_path_info", None)
        path_info_dict = path_info if isinstance(path_info, dict) else {}
        raw_timings = (
            path_info_dict.get("stage_timings_ms")
            or getattr(self.plugin.service, "_last_stage_timings_ms", None)
            or {}
        )
        stage_timings_ms = dict(raw_timings) if isinstance(raw_timings, dict) else {}
        raw_intent = (
            path_info_dict.get("intent_profile")
            or getattr(self.plugin.service, "_last_intent_profile", None)
            or {}
        )
        intent_profile = dict(raw_intent) if isinstance(raw_intent, dict) else {}

        def _serialize_hit(item: Any) -> dict[str, Any]:
            row = serialize_memory(item.memory, item.score, item.reason)
            breakdown = getattr(item, "score_breakdown", None)
            if isinstance(breakdown, dict) and breakdown:
                row["score_breakdown"] = dict(breakdown)
            return row

        time_intent_dict = (
            time_intent.to_dict()
            if time_intent is not None and hasattr(time_intent, "to_dict")
            else {"active": False, "temporal_scope": "none"}
        )
        chat_guard_simulation: dict[str, Any] | None = None
        if bool(payload.get("simulate_chat_guards")):
            route_fn = getattr(self.plugin.service, "_memory_route_decision", None)
            if callable(route_fn):
                from .core.turn_signal import analyze_turn_signal as _analyze_turn_signal

                sim_signal = _analyze_turn_signal(query)
                sim_decision = route_fn(ctx, sim_signal, time_intent, route_text=query)
                chat_guard_simulation = {
                    "layer": clean_text(getattr(sim_decision, "layer", ""), 60),
                    "suppress_long_memory": bool(getattr(sim_decision, "suppress_long_memory", False)),
                    "suppress_reason": clean_text(getattr(sim_decision, "suppress_reason", ""), 120),
                    "guard_lines": list(getattr(sim_decision, "guard_lines", ()) or ()),
                }

        response_payload: dict[str, Any] = {
            "search_id": search_id,
            "results": [_serialize_hit(item) for item in results],
            "blocked": enriched_blocked,
            "blocked_index_counts": {
                code: len(entries) for code, entries in blocked_index.items() if entries
            },
            "stage_timings_ms": stage_timings_ms,
            "time_intent": time_intent_dict,
            "retrieval": {
                "top_k": top_k,
                "orchestration_enabled": orchestration_enabled,
                "slot_counts": {
                    clean_text(slot, 60): len(items)
                    for slot, items in slot_map.items()
                    if isinstance(items, list) and items
                },
                "slot_limits": slot_limits if orchestration_enabled else {},
                "capped_slots": sorted(capped_slots) if orchestration_enabled else [],
                "stage_timings_ms": stage_timings_ms,
                "intent_profile": intent_profile,
                "time_intent": time_intent_dict,
                "cache": clean_text(path_info_dict.get("cache"), 24),
            },
            "search_context": {
                "mode": "all" if admin_read_all else "session",
                "scope": normalized["scope"],
                "session_id": normalized["session_id"],
                "user_id": normalized["user_id"],
                "group_id": normalized["group_id"],
                "bot_id": effective_bot_id,
                "persona_id": effective_persona_id,
                "auto_resolved": bool(auto_resolved_fields),
                "auto_resolved_fields": auto_resolved_fields,
            },
        }
        if chat_guard_simulation is not None:
            response_payload["chat_guard_simulation"] = chat_guard_simulation
        if focus_status is not None:
            response_payload["focus_status"] = focus_status
        return self._ok(response_payload)

    _SEARCH_BLOCKED_SNAPSHOT_MAX = 24
    _SEARCH_BLOCKED_SNAPSHOT_TTL = 600.0

    @staticmethod
    def _collect_blocked_index(
        raw_index: Any,
        blocked_rows: list[Any],
    ) -> dict[str, list[dict[str, str]]]:
        index: dict[str, list[dict[str, str]]] = {}
        seen_by_code: dict[str, set[str]] = {}
        if isinstance(raw_index, dict):
            for raw_code, raw_entries in raw_index.items():
                code = clean_text(raw_code, 180)
                if not code or not isinstance(raw_entries, list):
                    continue
                bucket = index.setdefault(code, [])
                seen = seen_by_code.setdefault(code, set())
                for entry in raw_entries:
                    if not isinstance(entry, dict):
                        continue
                    mid = clean_text(entry.get("id"), 120)
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    bucket.append(
                        {
                            "id": mid,
                            "reason": clean_text(entry.get("reason") or code, 280),
                            "stage": clean_text(entry.get("stage") or "prefilter", 40),
                        }
                    )
        for row in blocked_rows or ():
            if not isinstance(row, dict):
                continue
            mid = clean_text(row.get("id"), 120)
            if not mid:
                continue
            reason = clean_text(row.get("reason"), 280)
            code = clean_text(row.get("rule_code"), 180) or clean_text(reason.split(";", 1)[0], 180) or "blocked"
            stage = clean_text(row.get("stage") or "scoring", 40)
            bucket = index.setdefault(code, [])
            seen = seen_by_code.setdefault(code, set())
            if mid not in seen:
                seen.add(mid)
                bucket.append({"id": mid, "reason": reason or code, "stage": stage})
        return index

    @staticmethod
    def _enrich_blocked_rows(
        rows: list[Any],
        blocked_index: dict[str, list[dict[str, str]]],
    ) -> list[Any]:
        enriched: list[Any] = []
        for item in rows or ():
            if not isinstance(item, dict):
                enriched.append(item)
                continue
            copy_item = dict(item)
            breakdown = copy_item.get("breakdown")
            if isinstance(breakdown, list):
                next_bd = []
                for entry in breakdown:
                    if not isinstance(entry, dict):
                        next_bd.append(entry)
                        continue
                    code = clean_text(entry.get("code") or entry.get("reason"), 180)
                    indexed_count = len(blocked_index.get(code, ()))
                    bd_copy = dict(entry)
                    bd_copy["indexed_count"] = indexed_count
                    bd_copy["drillable"] = indexed_count > 0
                    bd_copy["remediation_category"] = classify_remediation(
                        code, stage=clean_text(entry.get("stage"), 40)
                    )["category"]
                    next_bd.append(bd_copy)
                copy_item["breakdown"] = next_bd
            else:
                rule_code = clean_text(copy_item.get("rule_code") or copy_item.get("reason"), 180)
                if rule_code:
                    rem = classify_remediation(
                        rule_code, stage=clean_text(copy_item.get("stage"), 40)
                    )
                    copy_item.setdefault("remediation_category", rem["category"])
                    copy_item.setdefault("suggested_actions", rem["actions"])
                    indexed_count = len(blocked_index.get(rule_code, ()))
                    if indexed_count:
                        copy_item["indexed_count"] = indexed_count
                        copy_item["drillable"] = True
            enriched.append(copy_item)
        return enriched

    def _prune_blocked_snapshots(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, snap in self._search_blocked_snapshots.items()
            if now - float(snap.get("ts") or 0.0) > self._SEARCH_BLOCKED_SNAPSHOT_TTL
        ]
        for key in expired:
            self._search_blocked_snapshots.pop(key, None)
        if len(self._search_blocked_snapshots) <= self._SEARCH_BLOCKED_SNAPSHOT_MAX:
            return
        oldest = sorted(
            self._search_blocked_snapshots.items(),
            key=lambda pair: float((pair[1] or {}).get("last_hit") or 0.0),
        )
        for key, _snap in oldest[: len(self._search_blocked_snapshots) - self._SEARCH_BLOCKED_SNAPSHOT_MAX]:
            self._search_blocked_snapshots.pop(key, None)

    def _store_blocked_snapshot(
        self,
        *,
        query: str,
        blocked_index: dict[str, list[dict[str, str]]],
        search_context: dict[str, Any],
    ) -> str:
        self._prune_blocked_snapshots()
        now = time.monotonic()
        search_id = f"ms_{secrets.token_hex(8)}"
        self._search_blocked_snapshots[search_id] = {
            "ts": now,
            "last_hit": now,
            "query": clean_text(query, 400),
            "search_context": dict(search_context),
            "index": blocked_index,
        }
        return search_id

    def _get_blocked_snapshot(self, search_id: str) -> dict[str, Any] | None:
        self._prune_blocked_snapshots()
        key = clean_text(search_id, 64)
        snap = self._search_blocked_snapshots.get(key)
        if not isinstance(snap, dict):
            return None
        snap["last_hit"] = time.monotonic()
        return snap

    async def _resolve_focus_status(
        self,
        focus_memory_id: str,
        results: list[Any],
        blocked_index: dict[str, list[dict[str, str]]],
    ) -> dict[str, Any]:
        for idx, item in enumerate(results or (), start=1):
            mid = clean_text(getattr(getattr(item, "memory", None), "id", ""), 120)
            if mid == focus_memory_id:
                return {
                    "memory_id": focus_memory_id,
                    "outcome": "hit",
                    "rank": idx,
                    "score": round(float(getattr(item, "score", 0.0) or 0.0), 4),
                    "reason": clean_text(getattr(item, "reason", ""), 240),
                }
        for code, entries in blocked_index.items():
            for entry in entries:
                if entry.get("id") == focus_memory_id:
                    store = getattr(self.plugin.service, "store", None)
                    memory = None
                    if store is not None and callable(getattr(store, "get_memory", None)):
                        try:
                            memory = await store.get_memory(focus_memory_id)
                        except Exception:
                            memory = None
                    payload: dict[str, Any] = {
                        "memory_id": focus_memory_id,
                        "outcome": "blocked",
                        "rule_code": code,
                        "reason": clean_text(entry.get("reason") or code, 280),
                        "stage": clean_text(entry.get("stage") or "prefilter", 40),
                    }
                    if memory is not None:
                        payload["item"] = build_blocked_item_payload(
                            memory,
                            rule_code=code,
                            reason=payload["reason"],
                            stage=payload["stage"],
                        )
                    return payload
        store = getattr(self.plugin.service, "store", None)
        memory = None
        if store is not None and callable(getattr(store, "get_memory", None)):
            try:
                memory = await store.get_memory(focus_memory_id)
            except Exception:
                memory = None
        status: dict[str, Any] = {
            "memory_id": focus_memory_id,
            "outcome": "not_in_candidates",
        }
        if memory is not None:
            status["item"] = build_blocked_item_payload(
                memory,
                rule_code="not_in_candidates",
                reason="not_in_candidates",
                stage="scoring",
            )
        return status

    async def search_blocked_items(self):
        """Lazy-loaded, paginated drill-down for any excluded Microscope reason bucket."""
        payload = await self._json()
        search_id = clean_text(payload.get("search_id"), 64)
        rule_code = clean_text(payload.get("rule_code"), 180)
        offset = max(0, self._int(payload.get("offset"), 0))
        limit = max(1, min(50, self._int(payload.get("limit"), 20)))
        q = clean_text(payload.get("q"), 120)
        if not search_id:
            return self._err("missing search_id", 400)
        if not rule_code:
            return self._err("missing rule_code", 400)

        snap = self._get_blocked_snapshot(search_id)
        if snap is None:
            return self._ok(
                {
                    "search_id": search_id,
                    "rule_code": rule_code,
                    "items": [],
                    "total": 0,
                    "matched_total": 0,
                    "offset": offset,
                    "limit": limit,
                    "has_more": False,
                    "expired_snapshot": True,
                }
            )

        index = snap.get("index") if isinstance(snap.get("index"), dict) else {}
        if rule_code == "*":
            entries = [
                {**entry, "rule_code": code}
                for code, bucket in index.items()
                for entry in bucket
            ]
        elif rule_code in index:
            entries = [{**entry, "rule_code": rule_code} for entry in index[rule_code]]
        elif rule_code == "slot_capped":
            entries = [
                {**entry, "rule_code": code}
                for code, bucket in index.items()
                if code.startswith("slot_capped")
                for entry in bucket
            ]
        else:
            entries = []

        total = len(entries)
        store = getattr(self.plugin.service, "store", None)
        batch_getter = getattr(store, "get_memories_by_ids", None)
        single_getter = getattr(store, "get_memory", None)

        async def _load_map(ids: list[str]) -> dict[str, Any]:
            if not ids:
                return {}
            if callable(batch_getter):
                return await batch_getter(ids)
            loaded: dict[str, Any] = {}
            if callable(single_getter):
                for mid in ids:
                    rec = await single_getter(mid)
                    if rec is not None:
                        loaded[mid] = rec
            return loaded

        items: list[dict[str, Any]] = []
        if not q:
            page_entries = entries[offset : offset + limit]
            mem_map = await _load_map([e["id"] for e in page_entries if e.get("id")])
            for entry in page_entries:
                rec = mem_map.get(entry["id"])
                if rec is None:
                    continue
                items.append(
                    build_blocked_item_payload(
                        rec,
                        rule_code=entry["rule_code"],
                        reason=entry.get("reason", ""),
                        stage=entry.get("stage", ""),
                    )
                )
            matched_total = total
            has_more = (offset + limit) < total
        else:
            matched_total = 0
            chunk_size = 400
            for start in range(0, total, chunk_size):
                chunk = entries[start : start + chunk_size]
                mem_map = await _load_map([e["id"] for e in chunk if e.get("id")])
                for entry in chunk:
                    rec = mem_map.get(entry["id"])
                    if rec is None or not matches_blocked_item_query(rec, q):
                        continue
                    if matched_total >= offset and len(items) < limit:
                        items.append(
                            build_blocked_item_payload(
                                rec,
                                rule_code=entry["rule_code"],
                                reason=entry.get("reason", ""),
                                stage=entry.get("stage", ""),
                            )
                        )
                    matched_total += 1
            has_more = (offset + len(items)) < matched_total

        return self._ok(
            {
                "search_id": search_id,
                "rule_code": rule_code,
                "items": items,
                "total": total,
                "matched_total": matched_total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
                "expired_snapshot": False,
            }
        )

    async def timeline(self):
        try:
            args = self._request_args()
            limit = self._query_int("limit", 30, min_value=1, max_value=500)
            raw_cursor = clean_text(args.get("cursor", ""), 512)
            parsed_cursor: tuple[str, str, str] | None = None
            if raw_cursor:
                parsed_cursor = decode_time_keyset_cursor(raw_cursor)
                if parsed_cursor is None:
                    return self._err("无效的分页游标（cursor）", 400)
            offset = 0 if parsed_cursor is not None else self._query_int("offset", 0, min_value=0, max_value=10000)
            timeline_kwargs: dict[str, Any] = {
                "limit": limit + 1,
                "scope": clean_text(args.get("scope", ""), 40),
                "session_id": clean_text(args.get("session_id", ""), 200),
                "entity_id": clean_text(args.get("entity_id", ""), 120),
            }
            if offset > 0:
                timeline_kwargs["offset"] = offset
            if parsed_cursor is not None:
                timeline_kwargs["cursor"] = parsed_cursor
            rows = await self.plugin.service.store.recent_timeline(**timeline_kwargs)
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            next_cursor = (
                encode_time_keyset_cursor(
                    occurred_at=str(page_rows[-1].get("occurred_at") or ""),
                    created_at=str(page_rows[-1].get("created_at") or ""),
                    row_id=str(page_rows[-1].get("id") or ""),
                )
                if has_more and page_rows and isinstance(page_rows[-1], dict)
                else None
            )
            return self._ok(
                {
                    "items": page_rows,
                    "limit": limit,
                    "offset": offset,
                    "has_more": has_more,
                    "next_offset": (offset + len(page_rows)) if (has_more and parsed_cursor is None) else None,
                    "next_cursor": next_cursor,
                }
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] timeline 端点异常: %s", exc, exc_info=True)
            return self._err("timeline_unavailable", 500)

    async def relations(self):
        try:
            args = self._request_args()
            rows = await self.plugin.service.store.list_relationships(
                limit=self._query_int("limit", 50, min_value=1, max_value=500),
                entity_id=clean_text(args.get("entity_id", ""), 120),
                scope=clean_text(args.get("scope", ""), 40),
                session_id=clean_text(args.get("session_id", ""), 200),
                group_id=clean_text(args.get("group_id", ""), 120),
            )
            return self._ok({"items": rows})
        except Exception as exc:
            logger.warning("[MemoryCompanion] relations 端点异常: %s", exc, exc_info=True)
            return self._err("relations_unavailable", 500)

    async def graph(self):
        try:
            args = self._request_args()
            rows = await self.plugin.service.store.list_knowledge_edges(
                limit=self._query_int("limit", 50, min_value=1, max_value=500),
                scope=clean_text(args.get("scope", ""), 40),
                session_id=clean_text(args.get("session_id", ""), 200),
                group_id=clean_text(args.get("group_id", ""), 120),
                node=clean_text(args.get("node") or args.get("q"), 160),
            )
            return self._ok({"items": rows})
        except Exception as exc:
            logger.warning("[MemoryCompanion] graph 端点异常: %s", exc, exc_info=True)
            return self._err("graph_unavailable", 500)

    def _invalidate_atlas_policy_cache(self) -> None:
        cached = getattr(self, "_atlas_service_cache", None)
        if cached is not None and hasattr(cached[1], "invalidate_policy_cache"):
            try:
                cached[1].invalidate_policy_cache()
            except Exception:
                pass

    def _shutdown_atlas_service(self, *, clear_disk: bool = False) -> None:
        cached = getattr(self, "_atlas_service_cache", None)
        if cached is not None:
            self._atlas_service_cache = None
            inst = cached[1]
            if clear_disk:
                sidecar = getattr(inst, "_sidecar", None)
                if sidecar is not None and hasattr(sidecar, "clear"):
                    try:
                        sidecar.clear()
                    except Exception:
                        pass
            if hasattr(inst, "shutdown"):
                try:
                    inst.shutdown()
                except Exception:
                    pass

    def _atlas_service(self) -> AtlasService:
        service = self.plugin.service
        store = service.store
        cached = getattr(self, "_atlas_service_cache", None)
        if cached is not None and cached[0] == id(store):
            return cached[1]
        if cached is not None and hasattr(cached[1], "shutdown"):
            try:
                cached[1].shutdown()
            except Exception:
                pass
        data_dir = self._page_data_dir()
        cache_path = (data_dir / "atlas_cache.db") if data_dir is not None else None
        instance = AtlasService(store, service=service, cache_path=cache_path)
        self._atlas_service_cache = (id(store), instance)
        return instance

    @staticmethod
    def _atlas_scope_param(raw: Any) -> str:
        value = clean_text(raw, 40).lower()
        return value if value in {"private", "group", "personal", "unknown"} else ""

    def _query_bool(self, key: str, default: bool = False) -> bool:
        raw = self._request_args().get(key)
        if raw is None or str(raw).strip() == "":
            return default
        return self._bool(raw, default)

    async def atlas_overview(self):
        try:
            data = await self._atlas_service().get_overview()
            return self._no_store(self._ok(self._declared_payload(data, ATLAS_OVERVIEW_FIELDS)))
        except MemoryStoreUnavailableError:
            return self._err("memory_store_unavailable", 503)
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/overview 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_overview_unavailable", 500)

    async def atlas_vector_space(self):
        mode = clean_text(request.args.get("mode", "manifold"), 20).lower()
        if mode not in {"manifold", "pca"}:
            mode = "manifold"
        scope = self._atlas_scope_param(request.args.get("scope", ""))
        bot_id = clean_text(request.args.get("bot_id", ""), 120)
        provider_id = clean_text(request.args.get("provider_id", ""), 120)
        include_archived = self._query_bool("include_archived", False)
        allow_stale = self._query_bool("allow_stale", True)
        compact = self._query_bool("compact", False)
        raw_known_rev = request.args.get("known_revision")
        known_revision = self._int(raw_known_rev, -1) if raw_known_rev not in (None, "") else None
        if known_revision is not None and known_revision < 0:
            known_revision = None
        known_policy = clean_text(request.args.get("known_policy", ""), 128)
        accepts_gzip = self._client_accepts_gzip()
        try:
            atlas = self._atlas_service()
            if accepts_gzip and known_revision is None:
                wire_hit = await atlas.try_get_vector_space_wire_gzip(
                    mode=mode,
                    scope=scope,
                    bot_id=bot_id,
                    provider_id=provider_id,
                    include_archived=include_archived,
                    compact=compact,
                )
                if wire_hit is not None:
                    gz_bytes, raw_size = wire_hit
                    if raw_size > HTTP_GZIP_MIN_BYTES:
                        return self._no_store(self._gzip_json_response(gz_bytes, cache_status="hit"))

            data = await atlas.get_vector_space(
                mode=mode,
                scope=scope,
                bot_id=bot_id,
                provider_id=provider_id,
                include_archived=include_archived,
                known_revision=known_revision,
                known_policy=known_policy,
                allow_stale=allow_stale,
                compact=compact,
            )
            declared = self._declared_payload(data, ATLAS_VECTOR_SPACE_FIELDS)
            if accepts_gzip and not declared.get("not_modified"):
                body = {"success": True, **declared}
                raw_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if len(raw_bytes) > HTTP_GZIP_MIN_BYTES:
                    gz_bytes = gzip.compress(raw_bytes, compresslevel=5)
                    if (
                        not declared.get("is_stale")
                        and not declared.get("revalidating")
                        and declared.get("revision") is not None
                    ):
                        if declared.get("cache_hit"):
                            cached_gz = gz_bytes
                            cached_raw_size = len(raw_bytes)
                        else:
                            cached_body = dict(body, cache_hit=True)
                            cached_raw = json.dumps(cached_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                            cached_gz = gzip.compress(cached_raw, compresslevel=5)
                            cached_raw_size = len(cached_raw)
                        await atlas.put_vector_space_wire_gzip(
                            mode=mode,
                            scope=scope,
                            bot_id=bot_id,
                            provider_id=provider_id,
                            include_archived=include_archived,
                            compact=compact,
                            revision=int(declared["revision"]),
                            gz_bytes=cached_gz,
                            raw_size=cached_raw_size,
                        )
                    return self._no_store(self._gzip_json_response(gz_bytes, cache_status="miss"))
            return self._no_store(self._ok(declared))
        except MemoryStoreUnavailableError:
            return self._err("memory_store_unavailable", 503)
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/vector-space 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_vector_space_unavailable", 500)

    async def atlas_graph(self):
        tier = clean_text(request.args.get("tier", "macro"), 20).lower()
        if tier not in {"macro", "full"}:
            tier = "macro"
        scope = self._atlas_scope_param(request.args.get("scope", ""))
        bot_id = clean_text(request.args.get("bot_id", ""), 120)
        min_degree = max(0, min(50, self._query_int("min_degree", 2)))
        include_cues = self._query_bool("include_cues", False)
        allow_stale = self._query_bool("allow_stale", True)
        compact = self._query_bool("compact", False)
        raw_known_rev = request.args.get("known_revision")
        known_revision = self._int(raw_known_rev, -1) if raw_known_rev not in (None, "") else None
        if known_revision is not None and known_revision < 0:
            known_revision = None
        known_policy = clean_text(request.args.get("known_policy", ""), 128)
        raw_max_nodes = self._request_args().get("max_nodes")
        raw_max_edges = self._request_args().get("max_edges")
        max_nodes = (
            max(10, min(20000, self._int(raw_max_nodes, 0)))
            if raw_max_nodes not in (None, "") and self._int(raw_max_nodes, 0) > 0
            else None
        )
        max_edges = (
            max(20, min(40000, self._int(raw_max_edges, 0)))
            if raw_max_edges not in (None, "") and self._int(raw_max_edges, 0) > 0
            else None
        )
        resolved_max_nodes = max_nodes if (max_nodes and max_nodes > 0) else None
        resolved_max_edges = max_edges if (max_edges and max_edges > 0) else None
        accepts_gzip = self._client_accepts_gzip()
        try:
            atlas = self._atlas_service()
            if accepts_gzip and known_revision is None:
                wire_hit = await atlas.try_get_graph_wire_gzip(
                    tier=tier,
                    scope=scope,
                    bot_id=bot_id,
                    min_degree=min_degree,
                    include_cues=include_cues,
                    max_nodes=resolved_max_nodes,
                    max_edges=resolved_max_edges,
                    compact=compact,
                )
                if wire_hit is not None:
                    gz_bytes, raw_size = wire_hit
                    if raw_size > HTTP_GZIP_MIN_BYTES:
                        return self._no_store(self._gzip_json_response(gz_bytes, cache_status="hit"))

            data = await atlas.get_graph(
                tier=tier,
                scope=scope,
                bot_id=bot_id,
                min_degree=min_degree,
                include_cues=include_cues,
                max_nodes=resolved_max_nodes,
                max_edges=resolved_max_edges,
                known_revision=known_revision,
                known_policy=known_policy,
                allow_stale=allow_stale,
                compact=compact,
            )
            declared = self._declared_payload(data, ATLAS_GRAPH_FIELDS)
            if accepts_gzip and not declared.get("not_modified"):
                body = {"success": True, **declared}
                raw_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if len(raw_bytes) > HTTP_GZIP_MIN_BYTES:
                    gz_bytes = gzip.compress(raw_bytes, compresslevel=5)
                    if (
                        not declared.get("is_stale")
                        and not declared.get("revalidating")
                        and declared.get("revision") is not None
                    ):
                        if declared.get("cache_hit"):
                            cached_gz = gz_bytes
                            cached_raw_size = len(raw_bytes)
                        else:
                            cached_body = dict(body, cache_hit=True)
                            cached_raw = json.dumps(cached_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                            cached_gz = gzip.compress(cached_raw, compresslevel=5)
                            cached_raw_size = len(cached_raw)
                        await atlas.put_graph_wire_gzip(
                            tier=tier,
                            scope=scope,
                            bot_id=bot_id,
                            min_degree=min_degree,
                            include_cues=include_cues,
                            max_nodes=resolved_max_nodes,
                            max_edges=resolved_max_edges,
                            compact=compact,
                            revision=int(declared["revision"]),
                            gz_bytes=cached_gz,
                            raw_size=cached_raw_size,
                        )
                    return self._no_store(self._gzip_json_response(gz_bytes, cache_status="miss"))
            return self._no_store(self._ok(declared))
        except MemoryStoreUnavailableError:
            return self._err("memory_store_unavailable", 503)
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/graph 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_graph_unavailable", 500)

    async def atlas_ego(self):
        node_id = clean_text(request.args.get("node_id", ""), 160)
        person_id = clean_text(request.args.get("person_id", ""), 160)
        memory_id = clean_text(request.args.get("memory_id", ""), 160)
        if not (node_id or person_id or memory_id):
            return self._err("atlas_ego requires node_id, person_id, or memory_id", 400)
        hops = 2 if self._query_int("hops", 1) >= 2 else 1
        include_cues = self._query_bool("include_cues", False)
        max_nodes = max(10, min(600, self._query_int("max_nodes", 320)))
        max_edges = max(20, min(1200, self._query_int("max_edges", 600)))
        try:
            data = await self._atlas_service().get_ego(
                node_id=node_id,
                person_id=person_id,
                memory_id=memory_id,
                hops=hops,
                include_cues=include_cues,
                max_nodes=max_nodes,
                max_edges=max_edges,
            )
            return self._no_store(self._ok(self._declared_payload(data, ATLAS_EGO_FIELDS)))
        except MemoryStoreUnavailableError:
            return self._err("memory_store_unavailable", 503)
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/ego 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_ego_unavailable", 500)

    async def atlas_probe(self):
        query = clean_text(request.args.get("q") or request.args.get("query") or "", 400)
        if not query:
            return self._err("missing probe query", 400)
        top_k = max(1, min(50, self._query_int("top_k", 12)))
        scope = self._atlas_scope_param(request.args.get("scope", ""))
        bot_id = clean_text(request.args.get("bot_id", ""), 120)
        mode = clean_text(request.args.get("mode", "manifold"), 20).lower()
        if mode not in {"manifold", "pca"}:
            mode = "manifold"
        try:
            data = await self._atlas_service().probe(
                query,
                top_k=top_k,
                scope=scope,
                bot_id=bot_id,
                mode=mode,
            )
            return self._no_store(self._ok(self._declared_payload(data, ATLAS_PROBE_FIELDS)))
        except MemoryStoreUnavailableError:
            return self._err("memory_store_unavailable", 503)
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/probe 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_probe_unavailable", 500)

    async def atlas_preview(self):
        raw_ids = clean_text(request.args.get("ids", ""), 2400)
        memory_ids = [clean_text(item, 120) for item in raw_ids.split(",") if clean_text(item, 120)][:24]
        raw_edge_ids = clean_text(request.args.get("edge_ids", ""), 3200)
        edge_ids = [clean_text(item, 120) for item in raw_edge_ids.split(",") if clean_text(item, 120)][:48]
        try:
            data = await self._atlas_service().get_preview(memory_ids, edge_ids=edge_ids or None)
            return self._no_store(self._ok(self._declared_payload(data, ATLAS_PREVIEW_FIELDS)))
        except MemoryStoreUnavailableError:
            return self._err("memory_store_unavailable", 503)
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/preview 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_preview_unavailable", 500)

    async def atlas_pending_intent(self):
        peek_only = self._query_bool("peek", False)
        try:
            from .core.atlas_intent import get_pending_atlas_intent_store

            intent_store = get_pending_atlas_intent_store(self.plugin.service)
            intent = intent_store.peek_intent() if peek_only else intent_store.consume_intent()
            return self._no_store(
                self._ok(
                    self._declared_payload(
                        {"pending": intent is not None, "intent": intent},
                        ATLAS_PENDING_INTENT_FIELDS,
                    )
                )
            )
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/pending-intent 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_pending_intent_unavailable", 500)

    async def atlas_rebuild(self):
        payload = await self._json()
        clear_cache = self._bool(payload.get("clear_cache"), True)
        try:
            data = await self._atlas_service().rebuild(clear_cache=clear_cache)
            return self._no_store(self._ok(self._declared_payload(data, ATLAS_REBUILD_FIELDS)))
        except MemoryStoreUnavailableError:
            return self._err("memory_store_unavailable", 503)
        except Exception as exc:
            logger.warning("[MemoryCompanion] atlas/rebuild 端点异常: %s", exc, exc_info=True)
            return self._err("atlas_rebuild_unavailable", 500)

    async def threads(self):
        try:
            args = self._request_args()
            rows = await self.plugin.service.store.list_cross_window_threads(
                status=clean_text(args.get("status", "open"), 40) or "open",
                limit=self._query_int("limit", 30, min_value=1, max_value=200),
                session_id=clean_text(args.get("session_id", ""), 200),
            )
            return self._ok({"items": rows})
        except Exception as exc:
            logger.warning("[MemoryCompanion] threads 端点异常: %s", exc, exc_info=True)
            return self._err("threads_unavailable", 500)

    async def thread_status(self):
        payload = await self._json()
        thread_id = clean_text(payload.get("id"), 120)
        status = clean_text(payload.get("status"), 40).lower()
        if not thread_id:
            return self._err("missing thread id", 400)
        if status not in {"open", "closed"}:
            return self._err("thread status must be open or closed", 400)
        ok = await self.plugin.service.store.update_cross_window_thread_status(
            thread_id,
            status,
        )
        return self._ok({"updated": ok})

    async def logs(self):
        try:
            args = self._request_args()
            rows = await self.plugin.service.store.recent_injection_logs(
                limit=self._query_int("limit", 20, min_value=1, max_value=200),
                scope=clean_text(args.get("scope", ""), 40),
                session_id=clean_text(args.get("session_id", ""), 200),
            )
            all_ids: list[str] = []
            for row in rows:
                all_ids.extend(clean_text(mid, 120) for mid in (row.get("selected_memory_ids") or [])[:12])
            records_map = await self.plugin.service.store.get_memories_by_ids(all_ids) if all_ids else {}
            for row in rows:
                selected = []
                for memory_id in (row.get("selected_memory_ids") or [])[:12]:
                    record = records_map.get(clean_text(memory_id, 120))
                    if record:
                        selected.append(serialize_memory(record))
                row["selected_memories"] = selected
            return self._ok({"items": rows})
        except Exception as exc:
            logger.warning("[MemoryCompanion] logs 端点异常: %s", exc, exc_info=True)
            return self._err("logs_unavailable", 500)

    async def context_config(self):
        config = self.plugin.service.config
        theme_name = str(config.get("appearance.theme", DEFAULT_THEME_NAME))
        return self._ok(
            {
                "appearance": {
                    "theme": theme_name,
                    "theme_key": self._theme_key(theme_name),
                    "available_themes": list(THEME_NAME_TO_KEY.keys()),
                },
                "conversation_memory": {
                    "enabled": config.bool("conversation_memory.enabled", True),
                    "capture_group_messages": config.bool("conversation_memory.capture_group_messages", True),
                    "capture_private_messages": config.bool("conversation_memory.capture_private_messages", True),
                    "group_capture_mode": resolve_group_capture_mode(config),
                    "group_capture_engagement_only": (
                        resolve_group_capture_mode(config) == GROUP_CAPTURE_MODE_DIRECTED_ONLY
                    ),
                    "group_capture_keywords": _split_capture_keywords(
                        config.get("conversation_memory.group_capture_keywords", "")
                    ),
                    "idle_gap_minutes": config.int("conversation_memory.idle_gap_minutes", 20),
                    "recent_events_for_followup": config.int("conversation_memory.recent_events_for_followup", 12),
                    "time_window_timeline_limit": config.int("conversation_memory.time_window_timeline_limit", 12),
                    "recent_fact_guard_enabled": config.bool(
                        "conversation_memory.recent_fact_guard_enabled", True
                    ),
                    "recent_fact_guard_hours": config.int("conversation_memory.recent_fact_guard_hours", 3),
                    "recent_fact_guard_event_limit": config.int(
                        "conversation_memory.recent_fact_guard_event_limit", 24
                    ),
                    "recent_fact_guard_max_items": config.int(
                        "conversation_memory.recent_fact_guard_max_items", 4
                    ),
                    "low_information_guard_enabled": config.bool("conversation_memory.low_information_guard_enabled", True),
                    "low_information_gap_minutes": config.int("conversation_memory.low_information_gap_minutes", 20),
                    "suppress_memory_on_low_information": config.bool(
                        "conversation_memory.suppress_memory_on_low_information", True
                    ),
                    "topic_shift_guard_enabled": config.bool("conversation_memory.topic_shift_guard_enabled", True),
                    "suppress_memory_on_topic_shift": config.bool(
                        "conversation_memory.suppress_memory_on_topic_shift", True
                    ),
                    "topic_shift_guard_recent_events": config.int(
                        "conversation_memory.topic_shift_guard_recent_events", 6
                    ),
                    "group_actor_relevance_guard_enabled": config.bool(
                        "conversation_memory.group_actor_relevance_guard_enabled", True
                    ),
                },
                "scope_control": {
                    "private_capture_enabled": config.bool("scope_control.private_capture_enabled", True),
                    "group_capture_enabled": config.bool("scope_control.group_capture_enabled", True),
                    "private_recall_enabled": config.bool("scope_control.private_recall_enabled", True),
                    "group_recall_enabled": config.bool("scope_control.group_recall_enabled", True),
                    "private_topology_enabled": config.bool("scope_control.private_topology_enabled", True),
                    "group_topology_enabled": config.bool("scope_control.group_topology_enabled", True),
                },
                "provider_options": self._provider_options(),
                "rerank_provider_options": await self._rerank_provider_options(),
                "embedding_provider_options": await self._embedding_provider_options(),
                "retrieval": {
                    "mode": str(config.get("retrieval.mode", "auto") or "auto"),
                    "rerank_provider_id": str(config.get("retrieval.rerank_provider_id", "") or ""),
                    "rerank_candidate_multiplier": config.int("retrieval.rerank_candidate_multiplier", 5),
                    "rerank_candidate_limit": config.int("retrieval.rerank_candidate_limit", 32),
                    "rerank_timeout_ms": config.int("retrieval.rerank_timeout_ms", 2000),
                    "embedding_enabled": config.bool("retrieval.embedding_enabled", False),
                    "embedding_provider_id": str(config.get("retrieval.embedding_provider_id", "") or ""),
                    "embedding_candidate_limit": config.int("retrieval.embedding_candidate_limit", 1200),
                    "embedding_top_k": config.int("retrieval.embedding_top_k", 32),
                    "embedding_score_threshold": config.float("retrieval.embedding_score_threshold", 0.30),
                    "embedding_weight": config.float("retrieval.embedding_weight", 0.55),
                    "embedding_timeout_ms": config.int("retrieval.embedding_timeout_ms", 2000),
                    "embedding_max_text_chars": config.int("retrieval.embedding_max_text_chars", 1200),
                    "embedding_backfill_enabled": config.bool("retrieval.embedding_backfill_enabled", True),
                    "embedding_backfill_batch_size": config.int("retrieval.embedding_backfill_batch_size", 50),
                    "embedding_backfill_interval_seconds": config.int(
                        "retrieval.embedding_backfill_interval_seconds", 300
                    ),
                    "embedding_background_concurrency": config.int(
                        "retrieval.embedding_background_concurrency", 2
                    ),
                    "current_window_candidate_limit": config.int(
                        "retrieval.current_window_candidate_limit", 600
                    ),
                    "keyword_fallback_min_fts_candidates": config.int(
                        "retrieval.keyword_fallback_min_fts_candidates", 80
                    ),
                    "multi_turn_window_enabled": config.bool(
                        "retrieval.multi_turn_window_enabled", True
                    ),
                    "csls_hubness_enabled": config.bool(
                        "retrieval.csls_hubness_enabled", True
                    ),
                    "fuzzy_correction_enabled": config.bool(
                        "retrieval.fuzzy_correction_enabled", True
                    ),
                },
                "knowledge_graph": {
                    "enabled": config.bool("knowledge_graph.enabled", True),
                    "retrieval_expansion_enabled": config.bool(
                        "knowledge_graph.retrieval_expansion_enabled",
                        True,
                    ),
                    "expansion_limit": config.int("knowledge_graph.expansion_limit", 12),
                    "backfill_limit": config.int("knowledge_graph.backfill_limit", 300),
                },
                "memory_injection": {
                    "enabled": config.bool("memory_injection.enabled", True),
                    "features_removed": False,
                    "top_k": config.int("memory_injection.top_k", 10),
                    "max_chars": config.int("memory_injection.max_chars", 4000),
                    "temporal_aggregate_max_chars": config.int(
                        "memory_injection.temporal_aggregate_max_chars",
                        3600,
                    ),
                    "include_raw_events": config.bool("memory_injection.include_raw_events", False),
                    "enable_injection_logs": config.bool("memory_injection.enable_injection_logs", True),
                    "debug_log_injection_enabled": config.bool(
                        "memory_injection.debug_log_injection_enabled",
                        False,
                    ),
                    "debug_log_max_chars": config.int("memory_injection.debug_log_max_chars", 12000),
                },
                "context_orchestration": {
                    "enabled": config.bool("context_orchestration.enabled", True),
                    "features_removed": False,
                    "query_mode": str(config.get("context_orchestration.query_mode", "current_message") or "current_message"),
                    "include_intent_context": config.bool("context_orchestration.include_intent_context", True),
                    "intent_max_chars": config.int("context_orchestration.intent_max_chars", 520),
                    "self_timeline_limit": config.int("context_orchestration.self_timeline_limit", 2),
                    "user_profile_limit": config.int("context_orchestration.user_profile_limit", 2),
                    "current_window_limit": config.int("context_orchestration.current_window_limit", 3),
                    "conversation_summary_limit": config.int("context_orchestration.conversation_summary_limit", 2),
                    "stable_memory_limit": config.int("context_orchestration.stable_memory_limit", 3),
                },
                "memory_summary": {
                    "enabled": config.bool("memory_summary.enabled", True),
                    "provider_id": str(config.get("memory_summary.provider_id", "") or ""),
                    "fallback_provider_id": str(config.get("memory_summary.fallback_provider_id", "") or ""),
                    "private_provider_id": str(config.get("memory_summary.private_provider_id", "") or ""),
                    "private_fallback_provider_id": str(
                        config.get("memory_summary.private_fallback_provider_id", "") or ""
                    ),
                    "group_provider_id": str(config.get("memory_summary.group_provider_id", "") or ""),
                    "group_fallback_provider_id": str(
                        config.get("memory_summary.group_fallback_provider_id", "") or ""
                    ),
                    "min_events": config.int("memory_summary.min_events", 20),
                    "trigger_event_count": config.int("memory_summary.trigger_event_count", 20),
                    "trigger_interval_minutes": config.int("memory_summary.trigger_interval_minutes", 60),
                    "max_events_per_summary": config.int("memory_summary.max_events_per_summary", 40),
                    "max_retries": config.int("memory_summary.max_retries", 3),
                    "retry_backoff_seconds": config.int("memory_summary.retry_backoff_seconds", 60),
                    "transient_retry_cooldown_minutes": config.int(
                        "memory_summary.transient_retry_cooldown_minutes", 10
                    ),
                    "structured_output_mode": normalize_structured_output_mode(
                        config.get("memory_summary.structured_output_mode", "auto")
                    ),
                    "thinking_mode": normalize_thinking_mode(
                        config.get("memory_summary.thinking_mode", DEFAULT_SUMMARY_THINKING_MODE),
                        default=DEFAULT_SUMMARY_THINKING_MODE,
                    ),
                },
                "memory_capture": {
                    "write_gate_engine": normalize_write_gate_engine(
                        config.get("memory_capture.write_gate_engine", "auto_jev")
                    ),
                    "write_gate_async_timeout_seconds": resolve_write_gate_async_timeout_seconds(
                        config
                    ),
                },
                "memory_tools": {
                    "enable_recall_tool": config.bool("memory_tools.enable_recall_tool", True),
                    "enable_remember_tool": config.bool("memory_tools.enable_remember_tool", True),
                    "enable_note_tools": config.bool("memory_tools.enable_note_tools", True),
                },
                "private_companion_bridge": {
                    "enabled": config.bool("private_companion_bridge.enabled", True),
                    "accept_external_records": config.bool("private_companion_bridge.accept_external_records", True),
                    "cross_window_emotional_continuity_enabled": config.bool(
                        "private_companion_bridge.cross_window_emotional_continuity_enabled",
                        False,
                    ),
                    "dedupe_prompt_context": config.bool("private_companion_bridge.dedupe_prompt_context", True),
                    "prefer_memory_companion_memory": config.bool(
                        "private_companion_bridge.prefer_memory_companion_memory",
                        True,
                    ),
                    "clean_proactive_history": config.bool("private_companion_bridge.clean_proactive_history", False),
                    "suppress_self_timeline_when_companion_seen": config.bool(
                        "private_companion_bridge.suppress_self_timeline_when_companion_seen",
                        True,
                    ),
                    "suppress_user_context_when_companion_seen": config.bool(
                        "private_companion_bridge.suppress_user_context_when_companion_seen",
                        True,
                    ),
                    "context_features_removed": False,
                },
                "visibility": {
                    "allow_self_timeline_everywhere": config.bool("visibility.allow_self_timeline_everywhere", True),
                    "allow_group_public_in_private": config.bool("visibility.allow_group_public_in_private", False),
                    "enable_acl_rules": config.bool("visibility.enable_acl_rules", True),
                },
                "maintenance": {
                    "retention_raw_event_days": config.int("maintenance.retention_raw_event_days", 30),
                    "retention_raw_event_limit": config.int("maintenance.retention_raw_event_limit", 1000),
                    "retention_summarized_timeline_days": config.int(
                        "maintenance.retention_summarized_timeline_days", 30
                    ),
                    "retention_injection_log_days": config.int(
                        "maintenance.retention_injection_log_days", 14
                    ),
                    "retention_cleanup_limit": config.int("maintenance.retention_cleanup_limit", 2000),
                    "memory_decay_enabled": config.bool("maintenance.memory_decay_enabled", True),
                    "memory_decay_after_days": config.int("maintenance.memory_decay_after_days", 180),
                    "memory_decay_idle_days": config.int("maintenance.memory_decay_idle_days", 90),
                    "memory_decay_max_importance_percent": config.int(
                        "maintenance.memory_decay_max_importance_percent",
                        74,
                    ),
                    "memory_decay_score_threshold_percent": config.int(
                        "maintenance.memory_decay_score_threshold_percent",
                        75,
                    ),
                    "memory_decay_max_candidates": config.int("maintenance.memory_decay_max_candidates", 120),
                    "memory_decay_max_groups": config.int("maintenance.memory_decay_max_groups", 8),
                    "memory_decay_min_items_per_summary": config.int(
                        "maintenance.memory_decay_min_items_per_summary",
                        4,
                    ),
                    "memory_decay_max_items_per_summary": config.int(
                        "maintenance.memory_decay_max_items_per_summary",
                        24,
                    ),
                    "memory_decay_timeout_seconds": config.int(
                        "maintenance.memory_decay_timeout_seconds",
                        120,
                    ),
                },
                "structured_output_status": self._structured_output_status_snapshot(),
                "sleep_maintenance": self.plugin.service.sleep_status(),
            }
        )

    async def retrieval_config_update(self):
        payload = await self._json()
        raw = self.plugin.service.config.raw
        if not isinstance(raw, dict):
            return self._err("runtime config is not writable", 500)
        mode = clean_text(payload.get("mode"), 40).lower()
        if mode not in {"auto", "basic", "rerank"}:
            mode = "auto"
        core_values = {
            "mode": mode,
            "rerank_provider_id": clean_text(payload.get("rerank_provider_id"), 160),
            "rerank_candidate_multiplier": max(1, self._int(payload.get("rerank_candidate_multiplier"), 5)),
            "rerank_candidate_limit": max(1, self._int(payload.get("rerank_candidate_limit"), 32)),
            "embedding_enabled": bool(payload.get("embedding_enabled")),
            "embedding_provider_id": clean_text(payload.get("embedding_provider_id"), 160),
            "multi_turn_window_enabled": (
                bool(payload.get("multi_turn_window_enabled"))
                if "multi_turn_window_enabled" in payload
                else self.plugin.service.config.bool("retrieval.multi_turn_window_enabled", True)
            ),
            "csls_hubness_enabled": (
                bool(payload.get("csls_hubness_enabled"))
                if "csls_hubness_enabled" in payload
                else self.plugin.service.config.bool("retrieval.csls_hubness_enabled", True)
            ),
            "fuzzy_correction_enabled": (
                bool(payload.get("fuzzy_correction_enabled"))
                if "fuzzy_correction_enabled" in payload
                else self.plugin.service.config.bool("retrieval.fuzzy_correction_enabled", True)
            ),
        }
        advanced_values = {
            "rerank_timeout_ms": max(0, self._int(payload.get("rerank_timeout_ms"), 2000)),
            "embedding_candidate_limit": max(1, self._int(payload.get("embedding_candidate_limit"), 1200)),
            "embedding_top_k": max(1, self._int(payload.get("embedding_top_k"), 32)),
            "embedding_score_threshold": max(0.0, min(1.0, self._float(payload.get("embedding_score_threshold"), 0.30))),
            "embedding_weight": max(0.0, min(2.0, self._float(payload.get("embedding_weight"), 0.55))),
            "embedding_timeout_ms": max(0, self._int(payload.get("embedding_timeout_ms"), 2000)),
            "embedding_max_text_chars": max(200, self._int(payload.get("embedding_max_text_chars"), 1200)),
            "embedding_backfill_enabled": bool(payload.get("embedding_backfill_enabled", True)),
            "embedding_backfill_batch_size": max(1, self._int(payload.get("embedding_backfill_batch_size"), 50)),
        }
        retrieval = raw.get("retrieval")
        retrieval_advanced = raw.get("retrieval_advanced")
        await self._write_plugin_config_async(
            {
                "retrieval": (retrieval if isinstance(retrieval, dict) else {}) | core_values,
                "retrieval_advanced": (retrieval_advanced if isinstance(retrieval_advanced, dict) else {})
                | advanced_values,
            }
        )
        return self._ok(
            {
                "retrieval": {
                    "mode": str(self.plugin.service.config.get("retrieval.mode", core_values["mode"]) or core_values["mode"]),
                    "rerank_provider_id": str(
                        self.plugin.service.config.get("retrieval.rerank_provider_id", core_values["rerank_provider_id"])
                        or core_values["rerank_provider_id"]
                    ),
                    "rerank_candidate_multiplier": self.plugin.service.config.int(
                        "retrieval.rerank_candidate_multiplier",
                        core_values["rerank_candidate_multiplier"],
                    ),
                    "rerank_candidate_limit": self.plugin.service.config.int(
                        "retrieval.rerank_candidate_limit",
                        core_values["rerank_candidate_limit"],
                    ),
                    "rerank_timeout_ms": self.plugin.service.config.int(
                        "retrieval.rerank_timeout_ms",
                        advanced_values["rerank_timeout_ms"],
                    ),
                    "embedding_enabled": self.plugin.service.config.bool(
                        "retrieval.embedding_enabled",
                        core_values["embedding_enabled"],
                    ),
                    "embedding_provider_id": str(
                        self.plugin.service.config.get("retrieval.embedding_provider_id", core_values["embedding_provider_id"])
                        or core_values["embedding_provider_id"]
                    ),
                    "embedding_candidate_limit": self.plugin.service.config.int(
                        "retrieval.embedding_candidate_limit",
                        advanced_values["embedding_candidate_limit"],
                    ),
                    "embedding_top_k": self.plugin.service.config.int(
                        "retrieval.embedding_top_k",
                        advanced_values["embedding_top_k"],
                    ),
                    "embedding_score_threshold": self.plugin.service.config.float(
                        "retrieval.embedding_score_threshold",
                        advanced_values["embedding_score_threshold"],
                    ),
                    "embedding_weight": self.plugin.service.config.float(
                        "retrieval.embedding_weight",
                        advanced_values["embedding_weight"],
                    ),
                    "embedding_timeout_ms": self.plugin.service.config.int(
                        "retrieval.embedding_timeout_ms",
                        advanced_values["embedding_timeout_ms"],
                    ),
                    "embedding_max_text_chars": self.plugin.service.config.int(
                        "retrieval.embedding_max_text_chars",
                        advanced_values["embedding_max_text_chars"],
                    ),
                    "embedding_backfill_enabled": self.plugin.service.config.bool(
                        "retrieval.embedding_backfill_enabled",
                        advanced_values["embedding_backfill_enabled"],
                    ),
                    "embedding_backfill_batch_size": self.plugin.service.config.int(
                        "retrieval.embedding_backfill_batch_size",
                        advanced_values["embedding_backfill_batch_size"],
                    ),
                    "multi_turn_window_enabled": self.plugin.service.config.bool(
                        "retrieval.multi_turn_window_enabled",
                        core_values["multi_turn_window_enabled"],
                    ),
                    "csls_hubness_enabled": self.plugin.service.config.bool(
                        "retrieval.csls_hubness_enabled",
                        core_values["csls_hubness_enabled"],
                    ),
                    "fuzzy_correction_enabled": self.plugin.service.config.bool(
                        "retrieval.fuzzy_correction_enabled",
                        core_values["fuzzy_correction_enabled"],
                    ),
                },
                "rerank_provider_options": await self._rerank_provider_options(),
                "embedding_provider_options": await self._embedding_provider_options(),
            }
        )

    def _structured_output_status_snapshot(self) -> dict[str, Any]:
        """Build a secret-free live per-provider structured-output tier snapshot."""
        service = getattr(self.plugin, "service", None)
        config = getattr(service, "config", None)
        getter = getattr(config, "get", None)
        mode = (
            normalize_structured_output_mode(getter("memory_summary.structured_output_mode", "auto"))
            if callable(getter)
            else "auto"
        )
        cached = DEFAULT_CAPABILITY_CACHE.snapshot()
        by_pid: dict[str, dict[str, Any]] = {}
        for row in cached:
            pid = clean_text(row.get("provider_id"), 160)
            if pid and pid not in by_pid:
                by_pid[pid] = dict(row)

        configured_ids: list[str] = []
        if callable(getter):
            for key in (
                "memory_summary.provider_id",
                "memory_summary.fallback_provider_id",
                "memory_summary.private_provider_id",
                "memory_summary.private_fallback_provider_id",
                "memory_summary.group_provider_id",
                "memory_summary.group_fallback_provider_id",
            ):
                pid = clean_text(getter(key, ""), 160)
                if pid and pid not in configured_ids:
                    configured_ids.append(pid)

        providers: list[dict[str, Any]] = []
        seen: set[str] = set()
        for pid in configured_ids:
            seen.add(pid)
            if pid in by_pid:
                providers.append(by_pid[pid])
            else:
                providers.append(
                    {
                        "provider_id": pid,
                        "model": "",
                        "dialect": "compat",
                        "resolved_tier": "pending",
                        "tier_label": tier_label_zh("pending"),
                        "downgraded": False,
                        "downgraded_tiers": [],
                        "last_error": "",
                        "updated_at": 0.0,
                    }
                )
        for row in cached:
            pid = clean_text(row.get("provider_id"), 160)
            if pid and pid not in seen:
                seen.add(pid)
                providers.append(row)

        return {
            "mode": mode,
            "providers": providers[:16],
        }

    async def config_schema(self):
        try:
            schema = self._load_config_schema()
            visible_schema = {
                module: {
                    **definition,
                    "items": {
                        key: item
                        for key, item in definition["items"].items()
                        if not (isinstance(item, dict) and item.get("invisible"))
                    },
                }
                if isinstance(definition, dict) and isinstance(definition.get("items"), dict)
                else definition
                for module, definition in schema.items()
            }
            return self._ok(
                {
                    "schema": visible_schema,
                    "values": self._schema_config_values(visible_schema),
                    # P8：前端据此把安全键渲染成只读，不再随保存提交。
                    "protected_keys": sorted(UI_PROTECTED_CONFIG_KEYS),
                    "protected_modules": sorted(UI_PROTECTED_CONFIG_MODULES),
                    "provider_options": self._provider_options(),
                    "rerank_provider_options": await self._rerank_provider_options(),
                    "embedding_provider_options": await self._embedding_provider_options(),
                    "structured_output_status": self._structured_output_status_snapshot(),
                }
            )
        except Exception as exc:
            return self._err(f"配置 schema 读取失败: {exc}", 500)

    async def config_module_update(self):
        payload = await self._json()
        module = clean_text(payload.get("module"), 80)
        values = payload.get("values")
        if not isinstance(values, dict):
            return self._err("values must be an object", 400)
        raw = self.plugin.service.config.raw
        if not isinstance(raw, dict):
            return self._err("runtime config is not writable", 500)
        schema = self._load_config_schema()
        module_schema = schema.get(module)
        if not isinstance(module_schema, dict):
            return self._err("unknown config module", 400)
        items = module_schema.get("items")
        if not isinstance(items, dict):
            return self._err("invalid config module", 400)

        # P8：安全键（可见性/桥接闸门/凭据类）不允许经面板写入，
        # 其余键照常保存，避免一次越权请求把整份配置写坏。
        blocked = sorted(
            key
            for key in values
            if self._is_protected_config_key(module, str(key))
        )
        if blocked:
            return self._err(
                "protected_config_key: " + ", ".join(blocked[:5]) + " 只能在插件配置文件里手工修改",
                403,
            )

        current = raw.get(module)
        target = dict(current) if isinstance(current, dict) else {}
        clamped_keys: set[str] = set()
        if module == "maintenance":
            clamped_keys.update({"backup_max_total_mb", "backup_retention_days"})
        elif module == "atlas":
            from .core.performance_tuning import PERFORMANCE_PARAM_BY_KEY

            for key in values:
                if f"atlas.{key}" in PERFORMANCE_PARAM_BY_KEY:
                    clamped_keys.add(str(key))
        for key, item_schema in items.items():
            if key not in values or not isinstance(item_schema, dict):
                continue
            try:
                target[key] = self._coerce_config_value(
                    values.get(key),
                    item_schema,
                    key=key,
                    enforce_bounds=key not in clamped_keys,
                )
            except ValueError as exc:
                return self._err(str(exc), 400)
        if module == "historical_chat_import" and "max_upload_mb" in values:
            try:
                target["max_upload_mb"] = validate_max_upload_mb(values.get("max_upload_mb"))
            except ValueError as exc:
                return self._err(str(exc), 400)
        if module == "memory_summary":
            if "structured_output_mode" in target:
                target["structured_output_mode"] = normalize_structured_output_mode(
                    target.get("structured_output_mode")
                )
            if "thinking_mode" in target:
                target["thinking_mode"] = normalize_thinking_mode(
                    target.get("thinking_mode"),
                    default=DEFAULT_SUMMARY_THINKING_MODE,
                )
        if module == "memory_capture":
            if "write_gate_engine" in target:
                target["write_gate_engine"] = normalize_write_gate_engine(
                    target.get("write_gate_engine")
                )
            if "write_gate_async_timeout_seconds" in target:
                target["write_gate_async_timeout_seconds"] = (
                    normalize_write_gate_async_timeout_seconds(
                        target.get("write_gate_async_timeout_seconds")
                    )
                )
        if module == "conversation_memory":
            if (
                "group_capture_mode" in values
                and target["group_capture_mode"] != "auto"
                and target.get("group_capture_engagement_only") is not None
            ):
                target["group_capture_engagement_only"] = (
                    target["group_capture_mode"] == GROUP_CAPTURE_MODE_DIRECTED_ONLY
                )
            effective_mode = resolve_group_capture_mode({"conversation_memory": target})
            if effective_mode != GROUP_CAPTURE_MODE_ENGAGED_WINDOW or target.get("capture_group_messages") is False:
                window = getattr(self.plugin.service, "_group_capture_window", None)
                if window is not None and callable(getattr(window, "clear", None)):
                    window.clear()
        if module == "maintenance":
            from .core.backup_manager import (
                clamp_backup_max_total_mb,
                clamp_backup_retention_days,
                validate_custom_backup_dir,
            )

            if "backup_max_total_mb" in target:
                target["backup_max_total_mb"] = clamp_backup_max_total_mb(target.get("backup_max_total_mb"))
            if "backup_retention_days" in target:
                target["backup_retention_days"] = clamp_backup_retention_days(target.get("backup_retention_days"))
            if "backup_dir" in values:
                raw_backup_dir = values.get("backup_dir")
                store = getattr(self.plugin.service, "store", None)
                try:
                    validated_dir = validate_custom_backup_dir(
                        raw_backup_dir,
                        db_path=getattr(store, "db_path", None),
                        check_writable=True,
                    )
                except ValueError as exc:
                    return self._err(str(exc), 400)
                target["backup_dir"] = "" if validated_dir is None else str(validated_dir)
        if module == "performance":
            from .core.performance_tuning import (
                SQLITE_SENTINELS,
                build_performance_config_updates,
            )

            next_profile = clean_text(target.get("profile"), 32).lower() or None
            sqlite_overrides: dict[str, Any] = {}
            for full_key in SQLITE_SENTINELS:
                field_name = full_key.split(".", 1)[1]
                if field_name in values:
                    sqlite_overrides[full_key] = target.get(field_name)
            try:
                updated_full, _plan = build_performance_config_updates(
                    raw,
                    profile=next_profile,
                    overrides=sqlite_overrides if sqlite_overrides else None,
                    preserve_overrides=True,
                )
            except ValueError as exc:
                return self._err(str(exc), 400)
            changed_sections = {
                sec: updated_full[sec]
                for sec in ("performance", "retrieval_advanced", "memory_injection", "maintenance", "startup", "atlas")
                if sec in updated_full
            }
            await self._write_plugin_config_async(changed_sections)
        elif module == "atlas":
            from .core.performance_tuning import (
                PERFORMANCE_PARAM_BY_KEY,
                build_performance_config_updates,
            )

            atlas_overrides: dict[str, Any] = {}
            for key in values:
                dotted = f"atlas.{key}"
                if dotted in PERFORMANCE_PARAM_BY_KEY and key in target:
                    atlas_overrides[dotted] = target.get(key)
            try:
                updated_full, _plan = build_performance_config_updates(
                    raw,
                    overrides=atlas_overrides,
                    preserve_overrides=True,
                )
            except ValueError as exc:
                return self._err(str(exc), 400)
            atlas_section = dict(updated_full.get("atlas") or {})
            for key, val in target.items():
                if f"atlas.{key}" not in PERFORMANCE_PARAM_BY_KEY:
                    atlas_section[key] = val
            updated_full["atlas"] = atlas_section
            changed_sections = {
                sec: updated_full[sec]
                for sec in ("performance", "atlas")
                if sec in updated_full
            }
            await self._write_plugin_config_async(changed_sections)
        else:
            await self._write_plugin_config_async({module: target})
        self._search_catalog_cache = None
        if module in {"performance", "retrieval_advanced", "memory_injection", "maintenance", "startup", "atlas"}:
            refresher = getattr(self.plugin.service, "refresh_performance_tuning", None)
            if callable(refresher):
                try:
                    refresher()
                except Exception:
                    pass
            self._invalidate_atlas_policy_cache()
        if module == "maintenance":
            policy_sync = getattr(self.plugin.service, "backup_policy", None)
            if callable(policy_sync):
                try:
                    policy_sync()
                except Exception:
                    pass
        if module == "memory_summary" and "structured_output_mode" in values:
            DEFAULT_CAPABILITY_CACHE.clear()
        return self._ok(
            {
                "module": module,
                "values": self._schema_config_values(schema).get(module, {}),
                "structured_output_status": self._structured_output_status_snapshot(),
            }
        )

    def _theme_key(self, theme: str) -> str:
        value = clean_text(theme, 40)
        if value in THEME_NAME_TO_KEY:
            return THEME_NAME_TO_KEY[value]
        if value in THEME_KEYS:
            return value
        return DEFAULT_THEME_KEY

    async def companion_personal_memory(self):
        limit = max(1, min(300, self._query_int("limit", 80)))
        selected_date = clean_text(request.args.get("date", ""), 16)
        query = clean_text(request.args.get("q", ""), 200)
        try:
            companion = await self._companion_page_bridge.export_snapshot(selected_date)
        except CompanionPageBridgeError as exc:
            if exc.code == "memory_page_companion_unavailable":
                return self._no_store(
                    self._ok(self._declared_payload(self._companion_page_unavailable(exc.code), COMPANION_PERSONAL_FIELDS))
                )
            return self._no_store(self._err(exc.code, self._companion_page_error_status(exc.code)))
        records = await self._personal_memory_records(
            limit=limit,
            query=query,
            selected_date=companion.payload["selected_date"],
        )

        payload = self._project_companion_page(companion, records)
        selected = payload["selected_date"]
        filtered = [record for record in records if self._memory_date_key(record) == selected] if selected else records
        payload["actions"] = [
            self._personal_action_projection(record)
            for record in filtered
            if self._is_personal_action(record)
        ][:limit]
        return self._no_store(self._ok(self._declared_payload(payload, COMPANION_PERSONAL_FIELDS)))

    async def companion_personal_photo(self):
        resolved = await self._read_companion_photo_from_request()
        if isinstance(resolved, dict):
            return self._no_store(self._err(str(resolved.get("error") or "memory_page_photo_unavailable"), int(resolved.get("status") or 404)))
        return self._no_store(await send_file(BytesIO(resolved.content), mimetype=resolved.mime_type))

    async def companion_personal_photo_data(self):
        resolved = await self._read_companion_photo_from_request()
        if isinstance(resolved, dict):
            return self._no_store(self._err(str(resolved.get("error") or "memory_page_photo_unavailable"), int(resolved.get("status") or 404)))
        return self._no_store(self._ok({
            "mime": resolved.mime_type,
            "size": resolved.size,
            "data_url": f"data:{resolved.mime_type};base64,{resolved.content_base64}",
        }))

    async def _read_companion_photo_from_request(self) -> CompanionPagePhoto | dict[str, Any]:
        photo_ref = clean_text(request.args.get("ref", ""), 64)
        selected_date = clean_text(request.args.get("date", ""), 16)
        photo_id = clean_text(request.args.get("id"), 120)
        expected_mode = clean_text(request.args.get("mode", ""), 16)
        if expected_mode not in {"", "formal", "legacy"}:
            return {"error": "memory_page_photo_ref_invalid", "status": 400}

        async def refresh_photo_ref() -> str | dict[str, Any]:
            dates = [selected_date]
            if photo_id and selected_date:
                dates.append("")
            last_error = "memory_page_photo_unavailable"
            for lookup_date in dates:
                try:
                    snapshot = await self._companion_page_bridge.export_snapshot(
                        lookup_date,
                        expected_mode=expected_mode or None,
                    )
                except CompanionPageBridgeError as exc:
                    last_error = exc.code
                    continue
                for item in snapshot.payload["day"]["photos"]:
                    if item["id"] == photo_id and item["available"] is True:
                        return item["photo_ref"]
            if last_error != "memory_page_photo_unavailable":
                return self._companion_photo_error(last_error)
            return {"error": "memory_page_photo_unavailable", "status": 404}

        if not photo_ref and photo_id:
            refreshed = await refresh_photo_ref()
            if isinstance(refreshed, dict):
                return refreshed
            photo_ref = refreshed
        if not photo_ref:
            return {"error": "memory_page_photo_ref_invalid", "status": 400}
        try:
            return await self._companion_page_bridge.read_photo(photo_ref, expected_mode=expected_mode or None)
        except CompanionPageBridgeError as exc:
            if photo_id and exc.code in {"memory_page_photo_ref_stale", "memory_page_photo_ref_expired", "memory_page_photo_changed"}:
                refreshed = await refresh_photo_ref()
                if isinstance(refreshed, dict):
                    return refreshed
                try:
                    return await self._companion_page_bridge.read_photo(refreshed, expected_mode=expected_mode or None)
                except CompanionPageBridgeError as refreshed_exc:
                    return self._companion_photo_error(refreshed_exc.code)
            return self._companion_photo_error(exc.code)

    @staticmethod
    def _companion_page_unavailable(code: str) -> dict[str, Any]:
        return {"available": False, "plugin_name": COMPANION_PLUGIN_ID, "reason": clean_text(code, 120) or "memory_page_companion_unavailable"}

    @staticmethod
    def _companion_photo_error(code: str) -> dict[str, Any]:
        if code in {"memory_page_photo_ref_stale", "memory_page_photo_ref_expired", "memory_page_contract_downgrade"}:
            status = 410
        elif code in {"memory_page_photo_ref_invalid", "memory_page_snapshot_invalid_date"}:
            status = 400
        elif code == "memory_page_photo_unavailable":
            status = 404
        elif code in {"memory_page_photo_too_large", "memory_page_snapshot_too_large"}:
            status = 413
        elif code == "memory_page_photo_unsupported":
            status = 415
        elif code.startswith("memory_page_"):
            status = 503
        else:
            status = 409
        return {"error": clean_text(code, 120), "status": status}

    @staticmethod
    def _companion_page_error_status(code: str) -> int:
        if code == "memory_page_snapshot_invalid_date":
            return 400
        if code == "memory_page_snapshot_too_large":
            return 413
        return 503

    @staticmethod
    def _no_store(response: Any) -> Any:
        headers = getattr(response, "headers", None)
        if headers is not None:
            headers["Cache-Control"] = "private, no-store"
            headers["Pragma"] = "no-cache"
            headers["X-Content-Type-Options"] = "nosniff"
        return response

    async def _personal_memory_records(self, *, limit: int, query: str, selected_date: str) -> list[Any]:
        try:
            records = await self.plugin.service.store.list_memories(
                limit=max(limit * 12, 1200), include_pending=False, query=query, visibility="bot_self"
            )
            if selected_date:
                date_records = await self.plugin.service.store.list_memories(
                    limit=240, include_pending=False, query=selected_date, visibility="bot_self"
                )
                records = self._merge_records_by_id(records, date_records)
            return records
        except Exception:
            return []

    def _project_companion_page(self, snapshot: CompanionPageSnapshot, records: list[Any]) -> dict[str, Any]:
        value = snapshot.payload
        dates = self._personal_dates(value["available_dates"], records)
        selected_date = value["selected_date"] or (dates[0] if dates else "")
        if selected_date and selected_date not in dates:
            dates.insert(0, selected_date)
        day = value["day"]
        plan = copy.deepcopy(day["plan"])
        current_item = copy.deepcopy(day["current_item"])
        memory_plan = self._schedule_memory_plan_for_date(records, selected_date)
        if memory_plan and (plan.get("source") == "none" or not plan.get("items")):
            plan = memory_plan
            current_item = {"index": None, "time": "", "activity": "", "mood": "", "message_seed": ""}
        formal_details = [
            {"key": item["id"], "index": "" if item["index"] is None else item["index"], "status": item["status"], "time": item["time"], "summary": item["summary"], "today_events": list(item["today_events"]), "proactive_events": list(item["proactive_events"]), "state_variables": list(item["state_variables"])}
            for item in day["details"]
        ]
        details = self._merge_companion_details(formal_details, self._schedule_memory_details(records, selected_date, plan))
        album = [self._project_companion_photo(item, snapshot.mode) for item in day["photos"]]
        subjective = self._merge_personal_subjective_memories(day["diaries"], selected_date, records)
        return {
            "available": True,
            "plugin_name": COMPANION_PLUGIN_ID,
            "daily_plan_enabled": value["features"]["daily_plan_enabled"],
            "detail_enabled": value["features"]["detail_enhancement_enabled"],
            "role_state_managed": snapshot.role_state_managed,
            "bridge_available": value["coordination"]["available"],
            "bridge_state": value["coordination"]["state"],
            "bridge_reason": value["coordination"]["reason_code"],
            "selected_date": selected_date,
            "dates": dates,
            "snapshot": {"bot_name": day["bot_name"], "plan": plan, "current_item": current_item, "daily_state": copy.deepcopy(day["daily_state"]), "details": details, "album": album, "subjective_memories": subjective},
        }

    def _project_companion_photo(self, item: dict[str, Any], mode: str) -> dict[str, Any]:
        title = {"daily_outfit": "每日穿搭图", "recent_photo": "近期自拍", "life_photo": "生活分享图"}.get(item["kind"], "近期照片")
        query_parts = [
            f"ref={quote(item['photo_ref'], safe='')}",
            f"date={quote(item['date'], safe='')}",
            f"id={quote(item['id'], safe='')}",
        ] if item.get("photo_ref") else []
        if query_parts:
            query_parts.append(f"mode={quote(mode, safe='')}")
        query = "&".join(query_parts)
        return {"id": item["id"], "date": item["date"], "kind": item["kind"], "title": title, "url": f"{PAGE_API_PREFIXES[0]}/companion/personal-photo?{query}" if query else "", "image_data_url": f"/companion/personal-photo-data?{query}" if query else "", "exists": item["available"], "backend": "", "prompt": "", "note": "", "error": item["error_code"], "generated_at": self._timestamp_label(item["generated_at"])}

    def _personal_dates(self, companion_dates: list[str], records: list[Any]) -> list[str]:
        dates = set(companion_dates)
        for record in records:
            if self._is_personal_action(record) or self._is_personal_schedule_memory(record) or self._is_personal_subjective_memory(record):
                value = self._memory_date_key(record)
                if value:
                    dates.add(value)
        return sorted(dates, reverse=True)[:180]

    @staticmethod
    def _personal_action_projection(record: Any) -> dict[str, Any]:
        metadata = getattr(record, "metadata", {}) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        try:
            image_count = max(0, min(8, int(metadata.get("image_count") or 0)))
        except (TypeError, ValueError):
            image_count = 0
        return {"id": clean_text(getattr(record, "id", ""), 160), "memory_type": clean_text(getattr(record, "memory_type", ""), 80), "visibility": "bot_self", "reality_level": clean_text(getattr(record, "reality_level", ""), 40), "content": clean_text(getattr(record, "content", ""), 520), "tags": [clean_text(tag, 80) for tag in (getattr(record, "tags", []) or []) if clean_text(tag, 80)][:8], "created_at": clean_text(getattr(record, "created_at", ""), 80), "occurred_at": clean_text(getattr(record, "occurred_at", ""), 80), "metadata": {"action_label": clean_text(metadata.get("action_label"), 80), "image_count": image_count, "text": clean_text(metadata.get("text"), 220)}}

    def _merge_personal_subjective_memories(self, companion_diaries: list[dict[str, Any]], selected_date: str, records: list[Any]) -> list[dict[str, Any]]:
        rows = [copy.deepcopy(item) for item in companion_diaries]
        seen = {(clean_text(item.get("date"), 16), clean_text(item.get("summary"), 220), clean_text(item.get("body"), 520)) for item in rows}
        for record in records:
            if not self._is_personal_subjective_memory(record):
                continue
            record_date = self._memory_date_key(record)
            if selected_date and record_date != selected_date:
                continue
            metadata = getattr(record, "metadata", {}) or {}
            if not isinstance(metadata, dict):
                metadata = {}
            body = clean_text(getattr(record, "content", ""), 520)
            key = (record_date, "梦境碎片", body)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"date": record_date, "summary": "梦境碎片", "body": body, "share_seed": "", "tags": [value for value in ("梦境碎片", clean_text(metadata.get("dream_type"), 40), clean_text(metadata.get("dream_mood"), 40)) if value][:8], "today_events": [], "proactive_events": [], "long_term_events": []})
            if len(rows) >= 6:
                break
        return rows[:6]

    @staticmethod
    def _merge_records_by_id(primary: list[Any], extra: list[Any]) -> list[Any]:
        rows: list[Any] = []
        seen: set[str] = set()
        for record in [*(primary or []), *(extra or [])]:
            record_id = clean_text(getattr(record, "id", ""), 160)
            key = record_id or f"{getattr(record, 'memory_type', '')}:{getattr(record, 'content', '')}"
            if key in seen:
                continue
            seen.add(key)
            rows.append(record)
        return rows
    def _private_companion_snapshot(
        self,
        plugin: Any,
        selected_date: str = "",
        records: list[Any] | None = None,
    ) -> dict[str, Any]:
        if plugin is None:
            return {}
        data = getattr(plugin, "data", {})
        if not isinstance(data, dict):
            data = {}
        plan = self._private_companion_plan_for_date(data, selected_date)
        if not isinstance(plan, dict):
            plan = {}
        memory_plan = self._schedule_memory_plan_for_date(records or [], selected_date)
        if memory_plan and len(memory_plan.get("items", []) or []) > len(plan.get("items", []) or []):
            plan = memory_plan
        state = data.get("daily_state", {})
        if not isinstance(state, dict):
            state = {}
        enhanced = self._private_companion_detail_segments_for_date(data, selected_date)
        current_item = None
        getter = getattr(plugin, "_get_current_plan_item", None)
        if callable(getter) and (not selected_date or selected_date == clean_text(plan.get("date"), 16)):
            try:
                current_item = getter(plan)
            except Exception:
                current_item = None
        if not isinstance(current_item, dict):
            current_item = {}
        details = self._merge_companion_details(
            self._compact_details(enhanced),
            self._story_plan_details_for_date(data, selected_date, plan),
            self._schedule_memory_details(records or [], selected_date, plan),
        )
        return {
            "bot_name": str(getattr(plugin, "bot_name", "") or ""),
            "plan": self._compact_plan(plan),
            "current_item": self._compact_plan_item(current_item),
            "daily_state": {
                "date": clean_text(state.get("date"), 40),
                "energy": state.get("energy", ""),
                "mood_bias": clean_text(state.get("mood_bias"), 80),
                "sleep": clean_text(state.get("sleep"), 120),
                "weather": clean_text(state.get("weather"), 160),
                "note": clean_text(state.get("note"), 240),
            },
            "details": details,
            "album": self._private_companion_album(data, selected_date, records or [], plugin=plugin),
            "subjective_memories": self._private_companion_subjective_memories(data, selected_date, records or []),
        }

    def _private_companion_album(
        self,
        data: dict[str, Any],
        selected_date: str,
        records: list[Any] | None = None,
        limit: int = 8,
        *,
        plugin: Any = None,
        include_local_path: bool = False,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(raw: Any, source: str) -> None:
            if not isinstance(raw, dict):
                return
            date = clean_text(raw.get("date"), 16)
            generated_at = raw.get("generated_at") or raw.get("ts")
            if not date and generated_at:
                date = self._timestamp_date_key(generated_at)
            if selected_date and date and date != selected_date:
                return
            path = clean_text(raw.get("path"), 500)
            error = clean_text(raw.get("error"), 240)
            if not path and not error:
                return
            item_id = clean_text(raw.get("trace"), 80)
            if not item_id:
                item_id = hashlib.sha1(f"{source}:{date}:{path or error}".encode("utf-8", errors="ignore")).hexdigest()[:16]
            if item_id in seen:
                return
            seen.add(item_id)
            safe_path = self._safe_companion_photo_path(path, plugin) if path else None
            exists = safe_path is not None
            query = f"date={quote(date, safe='')}&id={quote(item_id, safe='')}"
            row = {
                    "id": item_id,
                    "date": date,
                    "kind": clean_text(raw.get("kind"), 40) or ("daily_outfit" if source == "daily_outfit_photo" else source),
                    "title": {
                        "daily_outfit_photo": "每日穿搭图",
                        "recent_photo": "近期自拍",
                        "life_photo": "生活分享图",
                    }.get(source, "近期照片"),
                    "url": f"{PAGE_API_PREFIXES[0]}/companion/personal-photo?{query}",
                    "image_data_url": f"/companion/personal-photo-data?{query}",
                    "exists": exists,
                    "backend": clean_text(raw.get("backend"), 80),
                    "prompt": clean_text(raw.get("prompt"), 360),
                    "note": clean_text(raw.get("note"), 220),
                    "error": error if not exists else "",
                    "generated_at": self._timestamp_label(generated_at),
                }
            if include_local_path and safe_path is not None:
                row["_local_path"] = str(safe_path)
            rows.append(row)

        add(data.get("daily_outfit_photo"), "daily_outfit_photo")
        recent = data.get("recent_photo_generations", [])
        if isinstance(recent, list):
            for item in recent[:12]:
                if not isinstance(item, dict):
                    continue
                ok = bool(item.get("ok"))
                path = clean_text(item.get("path"), 500)
                if not ok or not path:
                    continue
                session = clean_text(item.get("session"), 100)
                kind = clean_text(item.get("kind"), 30)
                if session == "daily_outfit" or kind == "selfie":
                    add(item, "recent_photo")
                elif session.startswith("natural_photo") or kind == "text2img":
                    add(item, "life_photo")

        for record in records or []:
            if not self._is_personal_album_memory(record):
                continue
            metadata = getattr(record, "metadata", {}) or {}
            if not isinstance(metadata, dict):
                continue
            tags = {clean_text(tag, 80) for tag in (getattr(record, "tags", []) or []) if clean_text(tag, 80)}
            memory_type = clean_text(getattr(record, "memory_type", ""), 80)
            payload = metadata.get("payload") if isinstance(metadata.get("payload"), dict) else {}
            path = clean_text(
                metadata.get("image_path") or metadata.get("path")
                or payload.get("image_path") or payload.get("path"),
                500,
            )
            if not path:
                continue
            date = self._memory_date_key(record)
            if selected_date and date and date != selected_date:
                continue
            source = "memory_photo"
            if "daily_outfit" in tags or "outfit" in tags:
                source = "daily_outfit_photo"
            elif memory_type == "image_action" or "life_photo" in tags:
                source = "life_photo"
            item_id = clean_text(getattr(record, "id", ""), 120)
            if not item_id:
                item_id = hashlib.sha1(f"memory:{date}:{path}".encode("utf-8", errors="ignore")).hexdigest()[:16]
            if item_id in seen:
                continue
            seen.add(item_id)
            safe_path = self._safe_companion_photo_path(path, plugin) if path else None
            exists = safe_path is not None
            query = f"date={quote(date, safe='')}&id={quote(item_id, safe='')}"
            row = {
                    "id": item_id,
                    "date": date,
                    "kind": "daily_outfit" if source == "daily_outfit_photo" else source,
                    "title": {
                        "daily_outfit_photo": "每日穿搭图",
                        "life_photo": "生活分享图",
                    }.get(source, "记忆照片"),
                    "url": f"{PAGE_API_PREFIXES[0]}/companion/personal-photo?{query}",
                    "image_data_url": f"/companion/personal-photo-data?{query}",
                    "exists": exists,
                    "backend": clean_text(metadata.get("backend") or payload.get("backend"), 80),
                    "prompt": clean_text(metadata.get("prompt_preview") or metadata.get("prompt") or payload.get("prompt"), 360),
                    "note": clean_text(metadata.get("note") or payload.get("note") or getattr(record, "content", ""), 220),
                    "error": "" if exists else "图片文件不可用",
                    "generated_at": self._timestamp_label(getattr(record, "occurred_at", "") or getattr(record, "created_at", "")),
                }
            if include_local_path and safe_path is not None:
                row["_local_path"] = str(safe_path)
            rows.append(row)
        safe_limit = max(1, min(2000, int(limit or 8)))
        return rows[:safe_limit]

    def _safe_companion_photo_path(self, raw_path: Any, plugin: Any = None) -> Path | None:
        text = clean_text(raw_path, 1000)
        if not text:
            return None
        roots: list[Path] = []
        candidates = [
            getattr(plugin, "data_dir", "") if plugin is not None else "",
            getattr(plugin, "plugin_data_dir", "") if plugin is not None else "",
            getattr(getattr(self.plugin, "service", None), "data_dir", ""),
        ]
        data_file = getattr(plugin, "data_file", "") if plugin is not None else ""
        if data_file:
            candidates.append(Path(str(data_file)).parent)
        for candidate in candidates:
            if not candidate:
                continue
            try:
                root = Path(str(candidate)).expanduser().resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if root not in roots:
                roots.append(root)
        if not roots:
            return None
        source = Path(text).expanduser()
        paths = [source] if source.is_absolute() else [root / source for root in roots]
        allowed_extensions = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
        max_bytes = 20 * 1024 * 1024
        for candidate in paths:
            try:
                resolved = candidate.resolve()
                if not any(resolved.is_relative_to(root) for root in roots):
                    continue
                mime = mimetypes.guess_type(str(resolved))[0] or ""
                if resolved.suffix.lower() not in allowed_extensions or not mime.startswith("image/"):
                    continue
                stat = resolved.stat()
                if not resolved.is_file() or stat.st_size <= 0 or stat.st_size > max_bytes:
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            return resolved
        return None

    def _private_companion_subjective_memories(
        self,
        data: dict[str, Any],
        selected_date: str,
        records: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        diaries = data.get("bot_diaries", [])
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        if isinstance(diaries, list):
            for diary in reversed(diaries):
                if not isinstance(diary, dict):
                    continue
                date = clean_text(diary.get("date"), 16)
                if selected_date and date != selected_date:
                    continue
                story_plan = diary.get("story_plan") if isinstance(diary.get("story_plan"), dict) else {}
                row_key = f"diary:{date}:{clean_text(diary.get('summary'), 120)}"
                seen.add(row_key)
                rows.append(
                    {
                        "date": date,
                        "summary": clean_text(diary.get("summary"), 220),
                        "body": clean_text(diary.get("body"), 520),
                        "share_seed": clean_text(diary.get("share_seed"), 180),
                        "tags": [clean_text(tag, 40) for tag in (diary.get("tags") or []) if clean_text(tag, 40)][:8]
                        if isinstance(diary.get("tags"), list)
                        else [],
                        "today_events": self._compact_detail_events(story_plan.get("today_events")) if story_plan else [],
                        "proactive_events": self._compact_detail_events(story_plan.get("proactive_events")) if story_plan else [],
                        "long_term_events": self._compact_detail_events(story_plan.get("long_term_events")) if story_plan else [],
                    }
                )
                if len(rows) >= 4:
                    break
        for record in records or []:
            if not self._is_personal_subjective_memory(record):
                continue
            date = self._memory_date_key(record)
            if selected_date and date != selected_date:
                continue
            record_id = clean_text(getattr(record, "id", ""), 120)
            if record_id in seen:
                continue
            seen.add(record_id)
            metadata = getattr(record, "metadata", {}) or {}
            if not isinstance(metadata, dict):
                metadata = {}
            rows.append(
                {
                    "date": date,
                    "summary": "梦境碎片",
                    "body": clean_text(getattr(record, "content", ""), 520),
                    "share_seed": "",
                    "tags": [
                        tag
                        for tag in ["梦境碎片", clean_text(metadata.get("dream_type"), 40), clean_text(metadata.get("dream_mood"), 40)]
                        if tag
                    ],
                    "today_events": [],
                    "proactive_events": [],
                    "long_term_events": [],
                }
            )
            if len(rows) >= 6:
                break
        return rows

    def _private_companion_plan_for_date(self, data: dict[str, Any], selected_date: str) -> dict[str, Any]:
        plan = data.get("daily_plan", {})
        if isinstance(plan, dict) and (not selected_date or clean_text(plan.get("date"), 16) == selected_date):
            return plan
        history = data.get("daily_plan_history", [])
        if isinstance(history, list):
            for entry in reversed(history):
                if not isinstance(entry, dict):
                    continue
                if clean_text(entry.get("date"), 16) != selected_date:
                    continue
                items = entry.get("items")
                if isinstance(items, list) and items:
                    return {
                        "date": selected_date,
                        "source": entry.get("source") or "history",
                        "items": [
                            self._compact_plan_item(item, index=index)
                            for index, item in enumerate(items)
                            if isinstance(item, dict)
                        ][:18],
                    }
                return {
                    "date": selected_date,
                    "source": entry.get("source") or "history",
                    "items": self._history_samples_to_plan_items(entry.get("sample")),
                }
        return plan if isinstance(plan, dict) else {}

    def _private_companion_detail_segments_for_date(self, data: dict[str, Any], selected_date: str) -> dict[str, Any]:
        current_day = clean_text(data.get("detail_enhanced_day"), 16)
        current = data.get("detail_enhanced_segments", {})
        if isinstance(current, dict) and (not selected_date or current_day == selected_date):
            return current
        history = data.get("detail_enhanced_history", [])
        if isinstance(history, list):
            for entry in reversed(history):
                if not isinstance(entry, dict):
                    continue
                if clean_text(entry.get("date"), 16) != selected_date:
                    continue
                segments = entry.get("segments")
                return segments if isinstance(segments, dict) else {}
        return {}

    def _history_samples_to_plan_items(self, samples: Any) -> list[dict[str, Any]]:
        if not isinstance(samples, list):
            return []
        rows = []
        for sample in samples:
            text = clean_text(sample, 180)
            if not text:
                continue
            parts = text.split(maxsplit=1)
            if parts and ":" in parts[0]:
                rows.append({"index": len(rows), "time": parts[0], "activity": parts[1] if len(parts) > 1 else ""})
            else:
                rows.append({"index": len(rows), "time": "", "activity": text})
        return rows

    def _private_companion_dates(self, plugin: Any, records: list[Any]) -> list[str]:
        dates: set[str] = set()
        if plugin is not None:
            data = getattr(plugin, "data", {})
            if isinstance(data, dict):
                plan = data.get("daily_plan", {})
                if isinstance(plan, dict) and clean_text(plan.get("date"), 16):
                    dates.add(clean_text(plan.get("date"), 16))
                history = data.get("daily_plan_history", [])
                if isinstance(history, list):
                    for entry in history:
                        if isinstance(entry, dict) and clean_text(entry.get("date"), 16):
                            dates.add(clean_text(entry.get("date"), 16))
                detail_history = data.get("detail_enhanced_history", [])
                if isinstance(detail_history, list):
                    for entry in detail_history:
                        if isinstance(entry, dict) and clean_text(entry.get("date"), 16):
                            dates.add(clean_text(entry.get("date"), 16))
                story_history = data.get("daily_story_plan_history", [])
                if isinstance(story_history, list):
                    for entry in story_history:
                        if isinstance(entry, dict) and clean_text(entry.get("date"), 16):
                            dates.add(clean_text(entry.get("date"), 16))
                if clean_text(data.get("detail_enhanced_day"), 16):
                    dates.add(clean_text(data.get("detail_enhanced_day"), 16))
                diaries = data.get("bot_diaries", [])
                if isinstance(diaries, list):
                    for diary in diaries:
                        if isinstance(diary, dict) and clean_text(diary.get("date"), 16):
                            dates.add(clean_text(diary.get("date"), 16))
        for record in records:
            key = self._memory_date_key(record)
            if key and (
                self._is_personal_action(record)
                or self._is_personal_schedule_memory(record)
                or self._is_personal_album_memory(record)
                or self._is_personal_subjective_memory(record)
            ):
                dates.add(key)
        return sorted(dates, reverse=True)

    def _memory_date_key(self, record: Any) -> str:
        metadata = getattr(record, "metadata", {}) or {}
        if isinstance(metadata, dict):
            payload = metadata.get("payload") if isinstance(metadata.get("payload"), dict) else {}
            date = (
                clean_text(metadata.get("local_date"), 16)
                or clean_text(metadata.get("date"), 16)
                or clean_text(payload.get("local_date"), 16)
                or clean_text(payload.get("date"), 16)
            )
            if date:
                return date
        return self._date_key(getattr(record, "occurred_at", "") or getattr(record, "created_at", ""))

    def _date_key(self, value: Any) -> str:
        text = clean_text(value, 80)
        if not text:
            return ""
        try:
            normalized = text.replace("Z", "+00:00")
            dt = datetime.fromisoformat(normalized)
            if dt.tzinfo is not None:
                dt = dt.astimezone(local_tz())
            return dt.date().isoformat()
        except Exception:
            return text[:10] if len(text) >= 10 else ""

    def _timestamp_date_key(self, value: Any) -> str:
        try:
            ts = float(value or 0)
        except Exception:
            return self._date_key(value)
        if ts <= 0:
            return ""
        return datetime.fromtimestamp(ts, local_tz()).date().isoformat()

    def _timestamp_label(self, value: Any) -> str:
        try:
            ts = float(value or 0)
        except Exception:
            return clean_text(value, 40)
        if ts <= 0:
            return ""
        return datetime.fromtimestamp(ts, local_tz()).strftime("%Y-%m-%d %H:%M")

    def _is_personal_action(self, record: Any) -> bool:
        tags = getattr(record, "tags", []) or []
        tag_set = {clean_text(tag, 80) for tag in tags if clean_text(tag, 80)}
        action_types = {
            "self_action",
            "proactive_message",
            "search_action",
            "creative_work",
            "image_action",
            "qzone_action",
            "reading_memory",
        }
        non_action_tags = {
            "schedule",
            "daily_plan",
            "daily_detail",
            "daily_outfit",
            "outfit",
            "dream",
            "dream_fragment",
        }
        positive_action_tags = {
            "bot_action",
            "qzone",
            "qzone_publish",
            "proactive",
            "proactive_message",
            "search",
            "creative_work",
            "image_action",
            "reading",
            "self_meal",
        }
        memory_type = getattr(record, "memory_type", "")
        return (
            getattr(record, "visibility", "") == "bot_self"
            and (
                memory_type in action_types
                or bool(tag_set & positive_action_tags)
                or (
                    getattr(record, "source_plugin", "") == "private_companion"
                    and memory_type != "schedule_fragment"
                    and not bool(tag_set & non_action_tags)
                )
            )
        )

    def _is_personal_schedule_memory(self, record: Any) -> bool:
        tags = getattr(record, "tags", []) or []
        tag_set = {clean_text(tag, 80) for tag in tags if clean_text(tag, 80)}
        metadata = getattr(record, "metadata", {}) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        content = clean_text(getattr(record, "content", ""), 360)
        payload = metadata.get("payload") if isinstance(metadata.get("payload"), dict) else {}
        memory_type = clean_text(getattr(record, "memory_type", ""), 80)
        return (
            getattr(record, "visibility", "") == "bot_self"
            and (
                memory_type in {"schedule_fragment", "bot_schedule_plan", "bot_detail_fragment", "bot_calendar_event"}
                or "schedule" in tag_set
                or "daily_plan" in tag_set
                or "daily_detail" in tag_set
                or bool(clean_text(metadata.get("start"), 20) or clean_text(metadata.get("end"), 20))
                or bool(
                    clean_text(payload.get("local_date") or payload.get("date"), 16)
                    and (
                        clean_text(payload.get("summary"), 180)
                        or isinstance(payload.get("items"), list)
                        or isinstance(payload.get("events"), list)
                        or isinstance(payload.get("today_events"), list)
                    )
                )
                or "当日生活日程" in content
                or "日程细化" in content
            )
        )

    def _is_personal_album_memory(self, record: Any) -> bool:
        if getattr(record, "visibility", "") != "bot_self":
            return False
        metadata = getattr(record, "metadata", {}) or {}
        if not isinstance(metadata, dict):
            return False
        payload = metadata.get("payload") if isinstance(metadata.get("payload"), dict) else {}
        if not clean_text(metadata.get("image_path") or metadata.get("path") or payload.get("image_path") or payload.get("path"), 500):
            return False
        tags = {clean_text(tag, 80) for tag in (getattr(record, "tags", []) or []) if clean_text(tag, 80)}
        return (
            getattr(record, "memory_type", "") in {"image_action", "persona_life", "bot_media_memory"}
            or bool(tags & {"daily_outfit", "outfit", "life_photo", "image", "current_state"})
            or getattr(record, "source_plugin", "") == "private_companion"
        )

    def _is_personal_subjective_memory(self, record: Any) -> bool:
        if getattr(record, "visibility", "") != "bot_self":
            return False
        tags = {clean_text(tag, 80) for tag in (getattr(record, "tags", []) or []) if clean_text(tag, 80)}
        return bool(tags & {"dream", "dream_fragment", "subjective_memory", "bot_diary"})

    def _compact_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        items = plan.get("items", [])
        if not isinstance(items, list):
            items = []
        return {
            "date": clean_text(plan.get("date"), 40),
            "source": clean_text(plan.get("source"), 40),
            "items": [
                self._compact_plan_item(item, index=index)
                for index, item in enumerate(items)
                if isinstance(item, dict)
            ][:18],
        }

    def _compact_plan_item(self, item: dict[str, Any], index: int | None = None) -> dict[str, Any]:
        return {
            "index": index if index is not None else "",
            "time": clean_text(item.get("time"), 20),
            "activity": clean_text(item.get("activity") or item.get("title"), 180),
            "mood": clean_text(item.get("mood"), 80),
            "message_seed": clean_text(item.get("message_seed"), 220),
        }

    def _compact_details(self, enhanced: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        for key, item in enhanced.items():
            if not isinstance(item, dict):
                continue
            key_text = clean_text(key, 80)
            rows.append(
                {
                    "key": key_text,
                    "index": self._detail_index_from_key(key_text),
                    "status": clean_text(item.get("status"), 40),
                    "time": clean_text(item.get("time") or self._detail_time_from_key(key_text) or item.get("started_at"), 40),
                    "summary": clean_text(item.get("summary"), 180),
                    "today_events": self._compact_detail_events(item.get("today_events")),
                    "proactive_events": self._compact_detail_events(item.get("proactive_events")),
                    "state_variables": self._compact_detail_events(item.get("state_variables")),
                }
            )
        return rows[-12:]

    def _merge_companion_details(self, *sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for source in sources:
            if not isinstance(source, list):
                continue
            for item in source:
                if not isinstance(item, dict):
                    continue
                key = clean_text(item.get("key"), 120) or f"{item.get('index')}:{item.get('time')}"
                if key in seen:
                    continue
                seen.add(key)
                rows.append(item)
        return rows[-18:]

    def _story_plan_details_for_date(
        self,
        data: dict[str, Any],
        selected_date: str,
        plan: dict[str, Any],
    ) -> list[dict[str, Any]]:
        story = self._story_plan_for_date(data, selected_date)
        if not story:
            return []
        grouped: dict[str, dict[str, Any]] = {}

        def ensure(window: str) -> dict[str, Any]:
            key = clean_text(window, 40) or "story"
            row = grouped.setdefault(
                key,
                {
                    "key": f"story:{selected_date}:{key}",
                    "index": self._schedule_detail_index_for_time(plan, key.split("-", 1)[0].strip()),
                    "status": "story_plan",
                    "time": key,
                    "summary": "",
                    "today_events": [],
                    "proactive_events": [],
                    "state_variables": [],
                },
            )
            return row

        for item in story.get("today_events") if isinstance(story.get("today_events"), list) else []:
            if not isinstance(item, dict):
                continue
            window = clean_text(item.get("window") or item.get("time") or item.get("range"), 40)
            row = ensure(window)
            text = clean_text(item.get("event") or item.get("content") or item.get("text"), 180)
            if text and text not in row["today_events"]:
                row["today_events"].append(text)
            if not row["summary"]:
                row["summary"] = text

        for item in story.get("proactive_events") if isinstance(story.get("proactive_events"), list) else []:
            if not isinstance(item, dict):
                continue
            window = clean_text(item.get("window") or item.get("time") or item.get("range"), 40)
            row = ensure(window)
            text = clean_text(
                item.get("topic") or item.get("why") or item.get("motive") or item.get("reason") or item.get("action"),
                180,
            )
            if text and text not in row["proactive_events"]:
                row["proactive_events"].append(text)

        rows = [row for row in grouped.values() if row["summary"] or row["today_events"] or row["proactive_events"]]
        rows.sort(key=lambda item: clean_text(item.get("time"), 40))
        return rows[-18:]

    def _story_plan_for_date(self, data: dict[str, Any], selected_date: str) -> dict[str, Any]:
        current = data.get("daily_story_plan", {})
        if isinstance(current, dict) and (not selected_date or clean_text(current.get("date"), 16) == selected_date):
            return current
        history = data.get("daily_story_plan_history", [])
        if isinstance(history, list):
            for entry in reversed(history):
                if isinstance(entry, dict) and clean_text(entry.get("date"), 16) == selected_date:
                    return entry
        return {}

    def _schedule_memory_details(
        self,
        records: list[Any],
        selected_date: str,
        plan: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if not selected_date:
            return []
        rows: list[dict[str, Any]] = []
        for record in records:
            if not self._is_personal_schedule_memory(record):
                continue
            metadata = getattr(record, "metadata", {}) or {}
            if not isinstance(metadata, dict):
                metadata = {}
            payload = metadata.get("payload") if isinstance(metadata.get("payload"), dict) else {}
            date = self._memory_date_key(record)
            if date != selected_date:
                continue
            start = clean_text(metadata.get("start"), 20) or clean_text(payload.get("start"), 20)
            end = clean_text(metadata.get("end"), 20) or clean_text(payload.get("end"), 20)
            summary = clean_text(metadata.get("summary"), 180) or clean_text(payload.get("summary"), 180)
            content = str(getattr(record, "content", "") or "")[:1600]
            if not summary:
                summary = self._schedule_detail_summary_from_content(content)
            today_events = self._schedule_detail_lines_from_content(content, "生活片段：")
            proactive_events = self._schedule_detail_lines_from_content(content, "可能主动念头：")
            if not today_events:
                today_events = self._schedule_detail_payload_lines(payload.get("events") or payload.get("today_events"))
            if not proactive_events:
                proactive_events = self._schedule_detail_payload_lines(payload.get("proactive_events"))
            if not summary and not today_events and not proactive_events:
                continue
            index = self._schedule_detail_index_for_time(plan, start)
            rows.append(
                {
                    "key": clean_text(getattr(record, "id", ""), 120) or f"memory:{selected_date}:{start}:{end}",
                    "index": index,
                    "status": "memory",
                    "time": f"{start}-{end}" if start and end else start,
                    "summary": summary,
                    "today_events": today_events,
                    "proactive_events": proactive_events,
                    "state_variables": [],
                }
            )
        rows.sort(key=lambda item: clean_text(item.get("time"), 40))
        return rows[-18:]

    @staticmethod
    def _schedule_detail_payload_lines(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        rows: list[str] = []
        for item in value[:8]:
            if isinstance(item, dict):
                text = clean_text(item.get("event") or item.get("topic") or item.get("text") or item.get("summary"), 180)
            else:
                text = clean_text(item, 180)
            if text and text not in rows:
                rows.append(text)
        return rows[:6]

    def _schedule_memory_plan_for_date(self, records: list[Any], selected_date: str) -> dict[str, Any]:
        if not selected_date:
            return {}
        best_items: list[dict[str, Any]] = []
        for record in records:
            if not self._is_personal_schedule_memory(record):
                continue
            metadata = getattr(record, "metadata", {}) or {}
            if not isinstance(metadata, dict):
                metadata = {}
            payload = metadata.get("payload") if isinstance(metadata.get("payload"), dict) else {}
            date = self._memory_date_key(record)
            if date != selected_date:
                continue
            content = str(getattr(record, "content", "") or "")
            items = payload.get("items") if isinstance(payload.get("items"), list) else []
            if "当日生活日程" not in content and not items and clean_text(getattr(record, "memory_type", ""), 80) not in {"schedule_fragment", "bot_schedule_plan"}:
                continue
            if not items:
                items = self._schedule_plan_items_from_content(content)
            else:
                items = [
                    self._compact_plan_item(item, index=index)
                    for index, item in enumerate(items)
                    if isinstance(item, dict)
                ]
            if len(items) > len(best_items):
                best_items = items
        if not best_items:
            return {}
        return {"date": selected_date, "source": "memory_companion", "items": best_items[:18]}

    def _schedule_plan_items_from_content(self, content: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for line in str(content or "").splitlines():
            text = clean_text(line.strip("- "), 260)
            if not text:
                continue
            if "日程细化" in text or text.startswith("生活片段：") or text.startswith("可能主动念头："):
                continue
            match = re.match(r"^(\d{1,2}:\d{2})(?:\s*[-~—至]\s*(\d{1,2}:\d{2}))?\s*(.+)$", text)
            if not match:
                continue
            activity = clean_text(match.group(3), 220)
            mood = ""
            seed = ""
            mood_match = re.search(r"情绪[:：]([^可]+)", activity)
            if mood_match:
                mood = clean_text(mood_match.group(1), 80)
                activity = clean_text(activity[: mood_match.start()], 180)
            seed_match = re.search(r"可分享[:：](.+)$", text)
            if seed_match:
                seed = clean_text(seed_match.group(1), 220)
            rows.append(
                {
                    "index": len(rows),
                    "time": clean_text(match.group(1), 20),
                    "activity": activity,
                    "mood": mood,
                    "message_seed": seed,
                }
            )
        return rows

    def _schedule_detail_index_for_time(self, plan: dict[str, Any], start: str) -> Any:
        if not start or not isinstance(plan, dict):
            return ""
        items = plan.get("items", [])
        if not isinstance(items, list):
            return ""
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            time_text = clean_text(item.get("time"), 40)
            if time_text and (time_text.startswith(start) or start in time_text):
                return index
        return ""

    def _schedule_detail_summary_from_content(self, content: str) -> str:
        for line in content.splitlines()[1:]:
            text = clean_text(line, 180)
            if text and not text.startswith("生活片段：") and not text.startswith("可能主动念头："):
                return text
        return ""

    def _schedule_detail_lines_from_content(self, content: str, prefix: str) -> list[str]:
        for line in content.splitlines():
            text = clean_text(line, 500)
            if not text.startswith(prefix):
                continue
            payload = text[len(prefix):].strip()
            return [clean_text(part, 180) for part in payload.split("；") if clean_text(part, 180)][:5]
        return []

    def _detail_time_from_key(self, key: Any) -> str:
        parts = clean_text(key, 80).split(":")
        if len(parts) >= 4:
            return f"{parts[2]}:{parts[3]}"
        if len(parts) >= 3:
            return parts[2]
        return ""

    def _detail_index_from_key(self, key: Any) -> Any:
        parts = clean_text(key, 80).split(":")
        if len(parts) >= 2:
            try:
                return int(parts[1])
            except Exception:
                return ""
        return ""

    def _compact_detail_events(self, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        rows = []
        for item in value[:5]:
            if isinstance(item, dict):
                window = clean_text(
                    item.get("window")
                    or item.get("time")
                    or item.get("range")
                    or item.get("when"),
                    40,
                )
                text = (
                    item.get("event")
                    or item.get("content")
                    or item.get("detail")
                    or item.get("description")
                    or item.get("text")
                    or item.get("topic")
                    or item.get("why")
                    or item.get("motive")
                    or item.get("reason")
                    or item.get("action")
                    or item.get("label")
                    or item.get("title")
                )
            else:
                window = ""
                text = item
            cleaned = clean_text(text, 180)
            if cleaned:
                rows.append(f"{window} {cleaned}".strip() if window else cleaned)
        return rows

    async def summary_status(self):
        if not self._is_bound_dashboard_admin():
            return self._admin_required_response()
        return self._ok(
            {
                "status": await self.plugin.service.summary_recovery_status(),
                "structured_output_status": self._structured_output_status_snapshot(),
            }
        )

    async def summary_orphans_preview(self):
        if not self._is_bound_dashboard_admin():
            return self._admin_required_response()
        return self._ok({"preview": await self.plugin.service.preview_summary_orphan_windows()})

    async def summary_orphans_resolve(self):
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        action = clean_text(payload.get("action"), 24).lower()
        raw_tokens = payload.get("window_tokens")
        tokens = [
            clean_text(item, 32)
            for item in (raw_tokens if isinstance(raw_tokens, list) else [])
            if clean_text(item, 32)
        ][:100]
        raw_all = payload.get("all")
        all_windows = (
            False
            if isinstance(raw_all, str) and not raw_all.strip()
            else self._bool(raw_all, False)
        )
        raw_dry_run = payload.get("dry_run")
        dry_run = (
            False
            if isinstance(raw_dry_run, str) and not raw_dry_run.strip()
            else self._bool(raw_dry_run, False)
        )
        try:
            result = await self.plugin.service.resolve_summary_orphan_windows(
                action=action,
                window_tokens=tokens,
                all_windows=all_windows,
                dry_run=dry_run,
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 240), 400)
        return self._ok({"data": result})

    async def summary_admission(self):
        """Operate on the live service through the existing admin/CSRF guard."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        action = payload.get("action")
        service = self.plugin.service
        if action == "pause":
            state = await service.pause_summary_admission()
        elif action == "trial":
            # This transport deliberately exposes only the reviewed five-ID
            # operation, never caller-provided IDs, force or budget overrides.
            state = await service.run_summary_recovery_trial(limit=5)
        elif action == "resume":
            await service.resume_summary_admission()
            state = service._summary_admission.state
        else:
            return self._err("action 必须为 pause（暂停）、trial（最多五批试跑）或 resume（恢复）", 400)
        return self._ok({"data": {
            "mode": state["mode"],
            "selected_batches": len(state.get("batches", [])),
            "attempted_batches": len(state.get("results", [])),
            "stop_reason": state.get("stop_reason", ""),
        }})

    async def db_health(self):
        """Return read-only database size, vector precision, FTS, and vacuum health."""
        if not self._is_bound_dashboard_admin():
            return self._admin_required_response()
        health = await self.plugin.service.database_health_snapshot()
        return self._ok({"health": health})

    async def db_optimize(self):
        """Run one-click database slimming: precision transcode, orphan cleanup, vacuum, optimize."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        raw_precision = clean_text(payload.get("target_precision") or payload.get("vector_precision"), 32).lower()
        if raw_precision and raw_precision not in {"float32", "float16"}:
            return self._err("target_precision 必须为 float32 或 float16", 400)
        transcode_limit = max(0, min(100000, self._int(payload.get("transcode_limit"), 20000)))
        run_full_vacuum = bool(payload.get("run_full_vacuum", False))
        result = await self.plugin.service.optimize_and_shrink_database(
            target_precision=raw_precision,
            transcode_limit=transcode_limit,
            run_full_vacuum=run_full_vacuum,
        )
        if isinstance(result, dict) and result.get("ok") is False:
            error_code = str(result.get("error_code") or "db_optimize_failed")
            status = 409 if error_code == "db_optimize_in_progress" else 400
            return self._err(
                str(result.get("error") or "数据库瘦身未能完成"),
                status,
                extra={
                    "error_code": error_code,
                    "disk_preflight": result.get("disk_preflight"),
                    "data": result,
                },
            )
        return self._ok({"data": result})

    async def health_clinic_scan(self):
        """Run fast read-only Memory Health Clinic diagnostic scan across all 6 probes."""
        if not self._is_bound_dashboard_admin():
            return self._admin_required_response()
        service = self.plugin.service
        try:
            scan = await run_health_clinic_scan(service.store, service=service)
        except Exception as exc:
            logger.warning("健康诊所扫描失败: %s", exc, exc_info=True)
            return self._err("健康诊所扫描失败，请查看服务端日志", 500)
        return self._ok({"scan": scan, "data": scan})

    async def health_clinic_preview(self):
        """Admin + CSRF guarded pure read-only dry-run preview for a health clinic probe."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        probe_id = clean_text(payload.get("probe_id"), 80)
        if not probe_id:
            return self._err("probe_id 不能为空", 400)
        service = self.plugin.service
        try:
            preview = await preview_health_clinic_fix(service.store, probe_id, service=service)
        except ValueError as exc:
            return self._err(clean_text(exc, 240), 400)
        except Exception as exc:
            logger.warning("健康诊所预览失败: probe=%s error=%s", probe_id, exc, exc_info=True)
            return self._err("健康诊所预览失败，请查看服务端日志", 500)
        return self._ok({"preview": preview, "data": preview})

    async def health_clinic_repair(self):
        """Admin + CSRF guarded automatic cold-backup + idempotent one-click repair."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        probe_id = clean_text(payload.get("probe_id"), 80)
        if not probe_id:
            return self._err("probe_id 不能为空", 400)
        service = self.plugin.service
        try:
            result = await apply_health_clinic_fix(service.store, service, probe_id)
        except ValueError as exc:
            return self._err(clean_text(exc, 240), 400)
        except Exception as exc:
            logger.warning("健康诊所自愈失败: probe=%s error=%s", probe_id, exc, exc_info=True)
            return self._err("健康诊所自愈未能完成，请查看服务端日志", 500)
        if isinstance(result, dict) and result.get("ok") is False:
            error_code = str(result.get("error_code") or "health_clinic_repair_failed")
            status = 409 if error_code in {"health_clinic_in_progress", "backup_in_progress"} else 500
            return self._err(
                clean_text(result.get("error") or "健康诊所自愈未能完成", 240),
                status,
                extra={"error_code": error_code, "data": result},
            )
        return self._ok({"result": result, "data": result})

    async def maintenance_backups(self):
        """Manage consistent SQLite snapshots inside <data_dir>/backups/ (list/create/verify/delete)."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        action = clean_text(payload.get("action"), 32).lower() or "list"
        if action not in {"list", "create", "verify", "delete"}:
            return self._err("action 必须为 list、create、verify 或 delete", 400)
        try:
            if action == "list":
                listing = await self.plugin.service.list_backups()
                return self._ok({"data": listing})
            if action == "create":
                note = clean_text(payload.get("note"), 160)
                pinned = bool(payload.get("pinned", False))
                created = await self.plugin.service.create_backup(
                    trigger="manual",
                    note=note,
                    pinned=pinned,
                )
                listing = await self.plugin.service.list_backups()
                return self._ok({"data": {**listing, "created": created}})
            raw_id = payload.get("backup_id") if "backup_id" in payload else payload.get("id")
            if raw_id is None:
                return self._err("backup_id 不能为空", 400)
            if not isinstance(raw_id, str) or "\x00" in raw_id or "\n" in raw_id or "\r" in raw_id:
                return self._err("备份标识不合法，仅允许操作 backups 目录内的受控快照文件", 400)
            backup_id = raw_id.strip()
            if not backup_id:
                return self._err("backup_id 不能为空", 400)
            if action == "verify":
                verification = await self.plugin.service.verify_backup(backup_id)
                listing = await self.plugin.service.list_backups()
                return self._ok({"data": {**listing, "verification": verification}})
            deleted = await self.plugin.service.delete_backup(backup_id)
            listing = await self.plugin.service.list_backups()
            return self._ok({"data": {**listing, "deleted": deleted}})
        except ValueError as exc:
            code = str(exc) or "invalid_backup_id"
            msg = "备份标识不合法，仅允许操作 backups 目录内的受控快照文件" if code == "invalid_backup_id" else clean_text(exc, 240)
            return self._err(msg, 400)
        except FileNotFoundError:
            return self._err("未找到指定的备份快照文件", 404)
        except RuntimeError as exc:
            if str(exc) == "backup_in_progress":
                return self._err("已有备份任务正在运行中，请稍后再试", 409)
            if getattr(exc, "code", "") == "backup_integrity_failed":
                logger.warning("备份快照完整性校验失败 (action=%s): %s", action, exc)
                return self._err("备份完整性校验失败，快照未落盘", 500)
            logger.warning("备份操作失败 (action=%s): %s", action, exc)
            return self._err("备份操作失败，请检查服务端日志", 500)
        except Exception as exc:
            logger.warning("备份操作异常 (action=%s): %s", action, exc)
            return self._err("备份操作失败，请检查服务端日志", 500)

    async def shadow_embedding_maintenance(self):
        """Manage embedding model fingerprint verification and generational shadow rebuild."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        action = clean_text(payload.get("action"), 32).lower() or "status"
        if action not in {"status", "start", "pause", "resume", "cancel"}:
            return self._err("action 必须为 status、start、pause、resume 或 cancel", 400)
        raw_batch_size = payload.get("batch_size")
        raw_batch_delay_ms = payload.get("batch_delay_ms")
        batch_size = (
            self._int(raw_batch_size, 0)
            if raw_batch_size not in (None, "")
            else None
        )
        batch_delay_ms = (
            self._int(raw_batch_delay_ms, 0)
            if raw_batch_delay_ms not in (None, "")
            else None
        )
        result = await self.plugin.service.control_shadow_embedding(
            action,
            batch_size=batch_size,
            batch_delay_ms=batch_delay_ms,
        )
        if isinstance(result, dict) and result.get("ok") is False:
            error_code = str(result.get("error_code") or "shadow_embedding_failed")
            status = 409 if error_code == "shadow_rebuild_in_progress" else 400
            return self._err(
                str(result.get("error") or "影子索引重建操作失败"),
                status,
                extra={"error_code": error_code, "data": result},
            )
        return self._ok({"data": result})

    async def maintenance(self):
        result = await self.plugin.service.sleep_maintenance(reason="page_maintenance")
        return self._ok({"data": result})

    async def sleep_maintenance(self):
        if request.method == "POST":
            result = await self.plugin.service.sleep_maintenance(reason="page_sleep")
        else:
            result = self.plugin.service.sleep_status()
        return self._ok({"data": result})

    async def audit_preview(self):
        payload = await self._json()
        try:
            result = await self.plugin.service.preview_memory_audit(
                limit=max(0, min(100, self._int(payload.get("limit"), 0)))
            )
        except (ValueError, RuntimeError) as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def audit_status(self):
        try:
            result = await self.plugin.service.memory_audit_status(
                clean_text(request.args.get("batch_id"), 80)
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def audit_apply(self):
        payload = await self._json()
        try:
            # 面板的 confirm 由 _wrap_route 统一校验；service 只认自己的确认词。
            result = await self.plugin.service.apply_memory_audit(
                clean_text(payload.get("batch_id"), 80),
                AUDIT_CONFIRM_TEXT,
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def audit_rollback(self):
        payload = await self._json()
        try:
            result = await self.plugin.service.rollback_memory_audit(
                clean_text(payload.get("batch_id"), 80),
                AUDIT_CONFIRM_TEXT,
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def maintenance_mutation_ledger(self):
        """Return recent 30-day Time Machine mutation ledger timeline entries."""
        if not self._is_bound_dashboard_admin():
            return self._admin_required_response()
        limit = max(1, min(200, self._int(request.args.get("limit", "50"), 50)))
        op_kind = clean_text(request.args.get("op_kind", ""), 60)
        include_rolled_back = self._bool(request.args.get("include_rolled_back"), True)
        try:
            result = await self.plugin.service.list_mutation_ledger(
                limit=limit,
                op_kind=op_kind,
                include_rolled_back=include_rolled_back,
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def maintenance_mutation_ledger_rollback(self):
        """Idempotently roll back a Time Machine mutation ledger batch."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        batch_id = clean_text(payload.get("batch_id"), 120)
        if not batch_id:
            return self._err("缺少要回滚的批次编号（batch_id）", 400)
        force = self._bool(payload.get("force"), False)
        from .core.mutation_ledger import MutationRollbackConflictError

        try:
            result = await self.plugin.service.rollback_mutation_batch(
                batch_id,
                actor="panel_admin",
                force=force,
            )
        except MutationRollbackConflictError as exc:
            return self._err(clean_text(exc, 300), 409, extra=exc.to_dict())
        except LookupError as exc:
            return self._err(clean_text(exc, 300), 404)
        except PermissionError as exc:
            return self._err(clean_text(exc, 300), 403)
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def repair_livingmemory_content(self):
        payload = await self._json()
        resolved, error = self._resolve_page_path(payload.get("path"))
        if error:
            return self._err(error, 400)
        result = await self.plugin.service.migrator.repair_imported_content(
            configured_path=str(resolved) if resolved else ""
        )
        return self._ok({"data": result})

    async def repair_group_names(self):
        """Preview (dry_run=true) or safely backfill legacy stringified Group display names."""
        payload = await self._json()
        dry_run = self._bool(payload.get("dry_run"), True)
        store = self.plugin.service.store
        if dry_run:
            result = await store.repair_dirty_group_names(dry_run=True)
            return self._ok({"data": result})
        preview = await store.repair_dirty_group_names(dry_run=True)
        if int(preview.get("total_candidates") or 0) <= 0:
            return self._ok(
                {
                    "data": {
                        **preview,
                        "dry_run": False,
                        "applied": False,
                        "updated_total": 0,
                    }
                }
            )
        backup_file = ""
        if self._bool(payload.get("backup"), True):
            backup_fn = getattr(store, "backup_async", None)
            if callable(backup_fn):
                raw_backup = str(await backup_fn() or "").strip()
                if raw_backup:
                    backup_file = Path(raw_backup).name
        result = await store.repair_dirty_group_names(dry_run=False)
        if backup_file:
            result["backup_file"] = backup_file
        return self._ok({"data": result})

    async def repair_proactive_identity(self):
        """Preview, apply, or revert lossless proactive identity & unknown-memory repair."""
        if self._dashboard_admin_state() != "allowed":
            return self._admin_required_response()
        payload = await self._json()
        raw_action = clean_text(payload.get("action"), 32).lower()
        if not raw_action:
            if "dry_run" in payload:
                raw_action = "preview" if self._bool(payload.get("dry_run"), True) else "apply"
            else:
                raw_action = "preview"
        if raw_action not in {"preview", "apply", "revert"}:
            return self._err("action 必须为 preview（预览）、apply（无损修复）或 revert（回滚）", 400)
        try:
            result = await self.plugin.service.repair_synthetic_proactive_unknown_records(
                action=raw_action,
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def clear_all(self):
        payload = await self._json()
        # 统一确认口径：CLEAR:all（_wrap_route 已校验一次，这里防止直调绕过）。
        # _confirmation_text 会剥掉一次性 nonce 后缀，直调时传 canonical 串也成立。
        if self._confirmation_text(payload) != "CLEAR:all":
            return self._err("confirmation mismatch", 400)
        lock_getter = getattr(self.plugin.service, "_get_clear_memory_lock", None)
        clear_lock = lock_getter() if callable(lock_getter) else None
        if clear_lock is not None and clear_lock.locked():
            return self._err("已有清空任务正在执行，请勿重复提交", 409)
        try:
            if clear_lock is not None:
                async with clear_lock:
                    self._shutdown_atlas_service(clear_disk=True)
                    result = await self.plugin.service.clear_all_memory_data()
            else:
                self._shutdown_atlas_service(clear_disk=True)
                result = await self.plugin.service.clear_all_memory_data()
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        return self._ok({"data": result})

    async def clear_scope(self):
        payload = await self._json()
        target_type = clean_text(payload.get("target_type") or payload.get("type"), 40)
        group_id = clean_text(payload.get("group_id"), 120)
        user_id = clean_text(payload.get("user_id"), 120)
        preview = self._bool(payload.get("preview"), False)
        try:
            if preview:
                result = await self.plugin.service.store.preview_scoped_memory_clear(
                    target_type=target_type,
                    group_id=group_id,
                    user_id=user_id,
                )
            else:
                # 统一确认口径：CLEAR:<scope>（_wrap_route 已校验，这里防直调绕过）。
                if self._confirmation_text(payload) != f"CLEAR:{target_type}":
                    return self._err("confirmation mismatch", 400)
                lock_getter = getattr(self.plugin.service, "_get_clear_memory_lock", None)
                clear_lock = lock_getter() if callable(lock_getter) else None
                if clear_lock is not None and clear_lock.locked():
                    return self._err("已有清空任务正在执行，请勿重复提交", 409)
                if clear_lock is not None:
                    async with clear_lock:
                        result = await self.plugin.service.clear_scoped_memory(
                            target_type=target_type,
                            group_id=group_id,
                            user_id=user_id,
                        )
                else:
                    result = await self.plugin.service.clear_scoped_memory(
                        target_type=target_type,
                        group_id=group_id,
                        user_id=user_id,
                    )
        except ValueError as exc:
            return self._err(str(exc), 400)
        return self._ok({"data": result})

    async def release_summary_batch(self):
        """End the quarantine freeze of one summary batch after human review.

        Without this the events a quarantined batch owns stay excluded from the
        pending window forever, so those messages never become long-term memory
        and nothing tells the administrator that they will not.
        """
        payload = await self._json()
        batch_id = clean_text(payload.get("batch_id"), 160)
        mode = clean_text(payload.get("mode"), 20).lower() or "retry"
        if not batch_id:
            return self._err("batch_id is required", 400)
        result = await self.plugin.service.store.release_summary_batch(batch_id, mode=mode)
        if not result.get("ok"):
            return self._err(clean_text(result.get("error"), 120) or "release failed", 400)
        logger.info(
            "[MemoryCompanion] 阶段总结批次已释放: batch=%s mode=%s released_events=%s state=%s",
            batch_id,
            clean_text(result.get("mode"), 20) or mode,
            int(result.get("released_events") or 0),
            clean_text(result.get("state"), 40),
        )
        return self._ok({"data": result})

    async def summary_batches(self):
        """List the quarantined batches a human is asked to review.

        The overview only showed a count and the release endpoint needs a batch
        id, so without this read side the freeze was effectively unactionable.
        """
        state = clean_text(request.args.get("state", "quarantined"), 40) or "quarantined"
        limit = max(1, min(500, self._int(request.args.get("limit"), 50)))
        offset = max(0, self._int(request.args.get("offset"), 0))
        if state == "quarantined":
            result = await self.plugin.service.store.list_quarantined_batches(limit=limit, offset=offset)
        elif state == "pending":
            result = await self.plugin.service.store.list_pending_batches(limit=limit, offset=offset)
        elif state == "processed":
            result = await self.plugin.service.store.list_processed_batches(limit=limit, offset=offset)
        else:
            return self._err("unsupported_state", 400)
        return self._ok({"data": result})

    async def release_summary_batches(self):
        """Release a whole backlog of quarantined batches in one request."""
        payload = await self._json()
        mode = clean_text(payload.get("mode"), 20).lower() or "retry"
        raw_ids = payload.get("batch_ids")
        batch_ids = [clean_text(item, 160) for item in raw_ids] if isinstance(raw_ids, list) else []
        batch_ids = [item for item in batch_ids if item]
        all_quarantined = self._bool(payload.get("all"), False)
        if not all_quarantined and not batch_ids:
            return self._err("batch_ids or all is required", 400)
        raw_limit = payload.get("limit")
        limit = None
        if raw_limit not in (None, ""):
            try:
                limit = max(1, min(2000, int(raw_limit)))
            except (TypeError, ValueError):
                limit = None
        result = await self.plugin.service.store.release_quarantined_batches(
            mode=mode, batch_ids=batch_ids, all_quarantined=all_quarantined, limit=limit
        )
        if not result.get("ok"):
            return self._err(clean_text(result.get("error"), 120) or "release failed", 400)
        return self._ok({"data": result})

    def _page_allowed_roots(self) -> tuple[Path, ...]:
        """P4：页面接口允许读取的根目录。

        只允许插件数据目录及其父目录（plugin_data，LivingMemory 的库就在这一层
        的兄弟插件目录里）。插件自身目录也放进来，便于导入随包样例；其余位置一律
        拒绝，避免 ?path= 变成任意文件读取/写入。
        """
        roots: list[Path] = []
        data_dir = self._page_data_dir()
        if data_dir is not None:
            roots.append(data_dir)
            roots.append(data_dir.parent)
        roots.append(Path(__file__).resolve().parent)
        return tuple(roots)

    @staticmethod
    def _strip_path_input(raw: Any) -> str:
        text = clean_text(raw, 1000)
        while len(text) >= 2 and (
            (text[0] == text[-1] and text[0] in {'"', "'"})
            or (text[0] == "“" and text[-1] == "”")
            or (text[0] == "‘" and text[-1] == "’")
        ):
            text = text[1:-1].strip()
        if text.lower().startswith("file:///"):
            rest = text[8:]
            text = rest if _WINDOWS_ABSOLUTE_PATH.match(rest) else ("/" + rest.lstrip("/"))
        elif text.lower().startswith("file://"):
            text = text[7:]
        return text.strip()

    def _allowed_root_display_paths(self) -> list[str]:
        display: list[str] = []
        for root in self._page_allowed_roots():
            try:
                label = str(root.expanduser().resolve(strict=False))
            except OSError:
                continue
            if label not in display:
                display.append(label)
        return display

    def _allowed_import_roots_payload(self) -> dict[str, Any]:
        data_dir = self._page_data_dir()
        resolved_data: Path | None = None
        if data_dir is not None:
            try:
                resolved_data = data_dir.expanduser().resolve(strict=False)
            except OSError:
                resolved_data = data_dir
        return {
            "memory_data_dir": str(resolved_data) if resolved_data is not None else "",
            "portable_export_dir": str(resolved_data / "exports") if resolved_data is not None else "",
            "plugin_data_dir": str(resolved_data.parent) if resolved_data is not None else "",
            "roots": self._allowed_root_display_paths(),
        }

    def _resolve_page_path(self, raw: Any) -> tuple[Path | None, str]:
        """把调用方给的路径解析成允许根内的绝对路径。

        返回 (路径, 错误说明)：空输入返回 (None, "")，表示"用插件自己的默认配置"，
        其余任何越界、含 ".."、解析失败的情况都返回包含允许目录指引的错误说明。
        """
        text = self._strip_path_input(raw)
        if not text:
            return None, ""
        allowed_hint = "；".join(self._allowed_root_display_paths()[:2]) or "插件数据目录"
        if sys.platform != "win32" and _WINDOWS_ABSOLUTE_PATH.match(text):
            # 非 Windows 平台上 Path("C:\\...") 会被当成相对路径拼到当前目录，
            # 绕过允许根检查；Windows 绝对路径一律按"逃逸出数据目录"拒绝。
            return (
                None,
                f"路径（path）为 Windows 本地路径，超出当前服务器允许的插件数据目录范围；请先将文件上传到以下目录后重试：{allowed_hint}",
            )
        normalized = text.replace(chr(92), "/")
        if ".." in Path(normalized).parts:
            return None, "路径（path）不能包含上级目录跳转（..），请填写允许目录内的完整路径"
        try:
            resolved = Path(text).expanduser().resolve(strict=False)
        except OSError as exc:
            return None, f"路径（path）无法解析：{clean_text(exc, 120)}"
        for root in self._page_allowed_roots():
            try:
                base = root.expanduser().resolve(strict=False)
            except OSError:
                continue
            if resolved == base or base in resolved.parents:
                return resolved, ""
        return (
            None,
            f"路径（path）超出允许的插件数据目录范围，请将文件放到以下目录后再填写路径：{allowed_hint}",
        )

    async def livingmemory_orphans_status(self):
        """Return read-only LivingMemory orphan health, target dropdown catalog, and claim batches."""
        if self._dashboard_admin_state() == "denied":
            return self._admin_required_response()
        sample_limit = max(0, min(30, self._int(request.args.get("sample_limit"), 8)))
        batch_limit = max(1, min(30, self._int(request.args.get("batch_limit"), 12)))
        try:
            data = await self.plugin.service.livingmemory_orphan_status(
                sample_limit=sample_limit,
                batch_limit=batch_limit,
            )
        except Exception as exc:
            logger.exception("读取 LivingMemory 孤儿体检状态失败")
            return self._err(f"读取孤儿记忆体检状态失败：{clean_text(exc, 200)}", 500)
        return self._ok({"data": data})

    async def livingmemory_orphans_claim(self):
        """Preview (dry_run=True) or apply reversible LivingMemory orphan claim."""
        if self._dashboard_admin_state() == "denied":
            return self._admin_required_response()
        payload = await self._json()
        dry_run = self._bool(payload.get("dry_run"), True)
        create_backup = self._bool(payload.get("create_backup"), True)
        import_batch_id = clean_text(payload.get("import_batch_id"), 120)
        sample_limit = max(0, min(30, self._int(payload.get("sample_limit"), 10)))
        note = clean_text(payload.get("note"), 200)
        raw_target = payload.get("target") or payload.get("binding_target") or payload
        try:
            result = await self.plugin.service.claim_livingmemory_orphans(
                raw_target,
                dry_run=dry_run,
                create_backup=create_backup,
                import_batch_id=import_batch_id,
                sample_limit=sample_limit,
                note=note,
            )
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        except Exception as exc:
            logger.exception("LivingMemory 孤儿记忆认领失败")
            return self._err(f"认领处理失败：{clean_text(exc, 200)}", 500)
        return self._ok({"data": result})

    async def livingmemory_orphans_undo(self):
        """Atomically revert one reversible LivingMemory orphan claim batch."""
        if self._dashboard_admin_state() == "denied":
            return self._admin_required_response()
        payload = await self._json()
        batch_id = clean_text(payload.get("batch_id"), 120)
        if not batch_id:
            return self._err("请提供要撤销的认领批次编号", 400)
        try:
            result = await self.plugin.service.undo_livingmemory_claim(batch_id)
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        except Exception as exc:
            logger.exception("撤销 LivingMemory 孤儿认领批次失败")
            return self._err(f"撤销批次失败：{clean_text(exc, 200)}", 500)
        return self._ok({"data": result})

    async def import_preview(self):
        resolved, error = self._resolve_page_path(self._request_args().get("path", ""))
        if error:
            return self._err(error, 400)
        report = await asyncio.to_thread(
            self.plugin.service.migrator.preview,
            str(resolved) if resolved else "",
        )
        return self._ok({"report": report})

    async def import_run(self):
        payload = await self._json()
        resolved, error = self._resolve_page_path(payload.get("path"))
        if error:
            return self._err(error, 400)
        raw_binding = payload.get("binding_target") or payload.get("target")
        if raw_binding is None:
            flat_keys = (
                "target_user_id",
                "target_identity_id",
                "target_session_id",
                "target_platform",
                "target_persona_id",
                "target_owner_bot_id",
                "target_scope",
                "target_visibility",
                "target_group_id",
            )
            if any(clean_text(payload.get(k), 200) for k in flat_keys):
                raw_binding = payload
        try:
            binding_target = BindingTarget.from_mapping(raw_binding) if raw_binding is not None else None
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        try:
            if binding_target is not None:
                result = await self.plugin.service.import_livingmemory(
                    configured_path=str(resolved) if resolved else "",
                    binding_target=binding_target,
                )
            else:
                result = await self.plugin.service.import_livingmemory(
                    configured_path=str(resolved) if resolved else "",
                )
        except ValueError as exc:
            return self._err(clean_text(exc, 300), 400)
        except (sqlite3.DatabaseError, OSError):
            return self._err("所选 LivingMemory 数据库文件已损坏或无法读取，请确认文件完整后重试。", 400)
        return self._ok({"data": result})

    @classmethod
    def _client_accepts_gzip(cls) -> bool:
        return _client_accepts_gzip()

    @staticmethod
    def _gzip_json_response(gz_bytes: bytes, *, cache_status: str = ""):
        """Return a gzip-compressed JSON response matching the active host (never Starlette under Quart)."""
        extra_headers = {"X-Atlas-Wire-Cache": cache_status} if cache_status else None
        return _gzip_json_response(precompressed=gz_bytes, headers=extra_headers)

    @classmethod
    def _ok(cls, data: dict[str, Any] | None = None):
        """单一响应信封：业务负载整体放在 `data` 键下。

        前端 `pages/记忆面板/app.js` 按 `data.data !== undefined ? data.data : data`
        解包，因此扁平端点（业务字段平铺在顶层）与包裹端点共用同一条解包规则；
        `result` 键不属于信封，不得再引入。
        当客户端声明 `Accept-Encoding: gzip` 且响应体超过 16KB 时自动透明 gzip 压缩。
        """
        body = {"success": True}
        if data:
            body.update(data)
        if cls._client_accepts_gzip():
            try:
                raw_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError):
                raw_bytes = b""
            if len(raw_bytes) > HTTP_GZIP_MIN_BYTES:
                return cls._gzip_json_response(gzip.compress(raw_bytes, compresslevel=5))
        return jsonify(body)

    @staticmethod
    def _declared_payload(payload: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
        """按字段归属契约裁剪负载，契约外的字段不会到达页面。"""

        return {key: payload[key] for key in fields if key in payload}

    @staticmethod
    def _err(message: str, status: int = 500, extra: dict[str, Any] | None = None):
        body: dict[str, Any] = {"success": False, "error": message}
        if extra:
            body.update(extra)
        response = jsonify(body)
        response.status_code = status
        return response

    @staticmethod
    def _ext_err(
        code: str,
        message: str,
        status: int = 500,
        *,
        extra: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ):
        """Structured error envelope for /external/v1/* endpoints with optional HTTP headers."""
        body: dict[str, Any] = {
            "ok": False,
            "success": False,
            "code": code,
            "error": {"code": code, "message": message},
            "message": message,
        }
        if extra:
            body.update(extra)
        response = jsonify(body)
        response.status_code = status
        if headers and hasattr(response, "headers"):
            for hdr_name, hdr_val in headers.items():
                response.headers[hdr_name] = hdr_val
        return response

    async def _json(self) -> dict[str, Any]:
        get_json_fn = getattr(request, "get_json", None)
        if callable(get_json_fn):
            payload = get_json_fn(silent=True)
            if inspect.isawaitable(payload):
                payload = await payload
            return payload if isinstance(payload, dict) else {}
        web_json_fn = getattr(request, "json", None)
        if callable(web_json_fn):
            try:
                payload = web_json_fn(default=None)
            except TypeError:
                payload = web_json_fn()
            if inspect.isawaitable(payload):
                payload = await payload
            return payload if isinstance(payload, dict) else {}
        return {}

    @staticmethod
    def _strict_weight(raw: Any) -> int | None:
        """0-100 的整数才接受；浮点、布尔、越界与乱码一律拒绝。"""
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            value = raw
        elif isinstance(raw, str) and raw.strip().isdigit():
            value = int(raw.strip())
        else:
            return None
        if value < 0 or value > 100:
            return None
        return value

    @staticmethod
    def _bounded_payload_text(
        payload: dict[str, Any], key: str, limit: int, label: str
    ) -> tuple[str, str]:
        """超长不再静默截断：超限直接报错，返回 (文本, 错误信息)。"""
        raw = payload.get(key)
        if raw is None:
            return "", ""
        if not isinstance(raw, (str, int, float)):
            return "", f"{label}（{key}）必须是文本"
        text = str(raw).strip()
        if len(text) > limit:
            return "", f"{label}（{key}）最长 {limit} 个字符"
        return clean_text(text, limit), ""

    def _write_plugin_config(self, updates: dict[str, Any]) -> None:
        persist_runtime_config(self.plugin.service.config.raw, updates)

    async def _write_plugin_config_async(self, updates: dict[str, Any]) -> None:
        """异步保存插件配置：优先 save_config_async()，其次 asyncio.to_thread，同时兼容单测覆写。"""
        bound_sync = getattr(self, "_write_plugin_config", None)
        if (
            callable(bound_sync)
            and getattr(bound_sync, "__func__", None) is not PluginPageApi._write_plugin_config
        ):
            result = bound_sync(updates)
            if inspect.isawaitable(result):
                await result
            return
        await persist_runtime_config_async(self.plugin.service.config.raw, updates)

    def _load_config_schema(self) -> dict[str, Any]:
        path = Path(__file__).with_name("_conf_schema.json")
        try:
            stat = path.stat()
            cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            cache_key = None
        cached = getattr(self, "_config_schema_cache", None)
        if cache_key is not None and isinstance(cached, tuple) and cached[0] == cache_key:
            return cached[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        result = data if isinstance(data, dict) else {}
        if cache_key is not None:
            self._config_schema_cache = (cache_key, result)
        return result

    def _schema_config_values(self, schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for module, module_schema in schema.items():
            if not isinstance(module_schema, dict):
                continue
            items = module_schema.get("items")
            if not isinstance(items, dict):
                continue
            result[module] = {}
            for key, item_schema in items.items():
                if not isinstance(item_schema, dict):
                    continue
                dotted = f"{module}.{key}"
                default = item_schema.get("default")
                if dotted == "conversation_memory.group_capture_mode":
                    config = self.plugin.service.config
                    value = config.get(dotted) or resolve_group_capture_mode(config)
                else:
                    value = self._config_value_with_reverse_alias(dotted, default)
                result[module][key] = value
        return result

    def _config_value_with_reverse_alias(self, dotted: str, default: Any = None) -> Any:
        config = self.plugin.service.config
        marker = object()
        exact = getattr(config, "_get_exact", None)
        aliases = getattr(config, "ALIASES", {}) or {}
        if callable(exact):
            value = exact(dotted, marker)
            if value is not marker:
                return value
            for canonical, alias_list in aliases.items():
                if dotted in alias_list:
                    value = exact(canonical, marker)
                    if value is not marker:
                        return value
        return config.get(dotted, default)

    @staticmethod
    def _schema_numeric_bounds(item_schema: dict[str, Any]) -> tuple[float | None, float | None]:
        slider = item_schema.get("slider") if isinstance(item_schema.get("slider"), dict) else {}
        raw_min = item_schema.get("min")
        if raw_min is None:
            raw_min = slider.get("min")
        raw_max = item_schema.get("max")
        if raw_max is None:
            raw_max = slider.get("max")
        min_bound: float | None = None
        max_bound: float | None = None
        if raw_min is not None and not isinstance(raw_min, bool):
            try:
                parsed = float(raw_min)
                if math.isfinite(parsed):
                    min_bound = parsed
            except (TypeError, ValueError):
                pass
        if raw_max is not None and not isinstance(raw_max, bool):
            try:
                parsed = float(raw_max)
                if math.isfinite(parsed):
                    max_bound = parsed
            except (TypeError, ValueError):
                pass
        return min_bound, max_bound

    @staticmethod
    def _format_bound_num(value: float, *, as_int: bool = False) -> str:
        if as_int and float(value).is_integer():
            return str(int(value))
        if float(value).is_integer():
            return str(int(value))
        return f"{value:g}"

    def _coerce_config_value(
        self,
        value: Any,
        item_schema: dict[str, Any],
        *,
        key: str = "",
        enforce_bounds: bool = True,
    ) -> Any:
        value_type = clean_text(item_schema.get("type"), 40)
        label = clean_text(item_schema.get("description"), 80) or clean_text(key, 80) or "数值配置项"
        if value_type == "bool":
            return self._bool(value, bool(item_schema.get("default", False)))
        if value_type in {"int", "float"}:
            as_int = value_type == "int"
            if value is None or (isinstance(value, str) and value.strip() == ""):
                default_val = item_schema.get("default", 0 if as_int else 0.0)
                num = float(default_val or 0)
            elif isinstance(value, bool):
                raise ValueError(f"「{label}」必须是有限数值，不能填写布尔值")
            else:
                try:
                    num = float(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"「{label}」必须是有效数值") from exc
            if not math.isfinite(num):
                raise ValueError(f"「{label}」必须是有限数值，不能为 NaN 或无穷大")
            if as_int:
                if not num.is_integer():
                    raise ValueError(f"「{label}」必须是整数（当前值：{value}）")
                parsed_value: int | float = int(num)
            else:
                parsed_value = float(num)
            if enforce_bounds:
                min_bound, max_bound = self._schema_numeric_bounds(item_schema)
                if min_bound is not None and max_bound is not None and (num < min_bound or num > max_bound):
                    raise ValueError(
                        f"「{label}」需在 {self._format_bound_num(min_bound, as_int=as_int)} ~ "
                        f"{self._format_bound_num(max_bound, as_int=as_int)} 之间（当前值："
                        f"{self._format_bound_num(num, as_int=as_int)}）"
                    )
                if min_bound is not None and num < min_bound:
                    raise ValueError(
                        f"「{label}」不能小于 {self._format_bound_num(min_bound, as_int=as_int)}"
                        f"（当前值：{self._format_bound_num(num, as_int=as_int)}）"
                    )
                if max_bound is not None and num > max_bound:
                    raise ValueError(
                        f"「{label}」不能大于 {self._format_bound_num(max_bound, as_int=as_int)}"
                        f"（当前值：{self._format_bound_num(num, as_int=as_int)}）"
                    )
            return parsed_value
        text = clean_text(value, 2000)
        options = item_schema.get("options")
        if isinstance(options, list) and options and text not in {str(option) for option in options}:
            default = item_schema.get("default", "")
            return clean_text(default, 2000)
        return text

    def _provider_options(self) -> list[dict[str, str]]:
        options = [{"id": "", "label": "不使用 LLM 压缩"}]
        context = getattr(self.plugin, "context", None)
        getter = getattr(context, "get_all_providers", None)
        if not callable(getter):
            return options
        try:
            providers = getter()
        except Exception:
            return options
        for provider in providers or []:
            try:
                meta = provider.meta()
            except Exception:
                meta = None
            provider_id = str(getattr(meta, "id", "") or "")
            if not provider_id:
                continue
            provider_type = str(getattr(meta, "type", "") or "").strip()
            model_name = str(getattr(meta, "model", "") or getattr(provider, "model_name", "") or "").strip()
            label = provider_id
            if provider_type:
                label = f"{provider_type} ({provider_id})"
            if model_name and model_name not in label:
                label = f"{label} - {model_name}"
            options.append({"id": provider_id, "label": label})
        return options

    async def _rerank_provider_options(self) -> list[dict[str, str]]:
        options = [{"id": "", "label": "自动探测 / 不指定"}]
        seen = {""}
        context = getattr(self.plugin, "context", None)
        manager = getattr(context, "provider_manager", None)
        for provider_config in self._configured_rerank_providers(manager):
            provider_id = clean_text(provider_config.get("id"), 160)
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            provider_type = clean_text(provider_config.get("type"), 80)
            model_name = clean_text(
                provider_config.get("rerank_model")
                or provider_config.get("model")
                or provider_config.get("model_name"),
                160,
            )
            enabled = provider_config.get("enable", True)
            label = provider_id
            if provider_type:
                label = f"{provider_type} ({provider_id})"
            if model_name and model_name not in label:
                label = f"{label} - {model_name}"
            if not enabled:
                label = f"{label} - 未启用"
            options.append({"id": provider_id, "label": label})
        service = getattr(self.plugin, "service", None)
        catalog_fn = getattr(service, "_live_providers_catalog", None)
        live_entries: list[tuple[str, Any]] = []
        if callable(catalog_fn):
            try:
                live_entries = list(await catalog_fn(kind="rerank"))
            except Exception:
                live_entries = []
        else:
            inst_map = getattr(manager, "inst_map", None) if manager is not None else None
            has_non_empty_map = isinstance(inst_map, dict) and len(inst_map) > 0
            live_ids = {id(v) for v in inst_map.values()} if isinstance(inst_map, dict) else set()
            seen_objs: set[int] = set()
            if isinstance(inst_map, dict):
                for map_id, provider in inst_map.items():
                    if callable(getattr(provider, "rerank", None)) and id(provider) not in seen_objs:
                        seen_objs.add(id(provider))
                        live_entries.append((clean_text(map_id, 160), provider))
            for getter_name in ("get_all_rerank_providers", "get_all_providers"):
                getter = getattr(context, getter_name, None)
                if not callable(getter):
                    continue
                try:
                    result = getter()
                    if inspect.isawaitable(result):
                        result = await result
                except Exception:
                    continue
                for provider in result or []:
                    if not callable(getattr(provider, "rerank", None)) or id(provider) in seen_objs:
                        continue
                    if has_non_empty_map and id(provider) not in live_ids:
                        continue
                    seen_objs.add(id(provider))
                    live_entries.append(("", provider))
            for provider in getattr(manager, "rerank_provider_insts", []) or []:
                if not callable(getattr(provider, "rerank", None)) or id(provider) in seen_objs:
                    continue
                if has_non_empty_map and id(provider) not in live_ids:
                    continue
                seen_objs.add(id(provider))
                live_entries.append(("", provider))
        for mapped_id, provider in live_entries:
            try:
                meta = provider.meta()
            except Exception:
                meta = None
            provider_id = clean_text(mapped_id, 160) or clean_text(getattr(meta, "id", ""), 160)
            if not provider_id:
                provider_id = clean_text(getattr(provider, "id", "") or getattr(provider, "provider_id", ""), 160)
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            provider_type = clean_text(getattr(meta, "type", ""), 80)
            model_name = clean_text(getattr(meta, "model", "") or getattr(provider, "model", ""), 160)
            label = provider_id
            if provider_type:
                label = f"{provider_type} ({provider_id})"
            if model_name and model_name not in label:
                label = f"{label} - {model_name}"
            options.append({"id": provider_id, "label": label})
        return options

    async def _embedding_provider_options(self) -> list[dict[str, str]]:
        options = [{"id": "", "label": "自动探测 / 不指定"}]
        seen = {""}
        context = getattr(self.plugin, "context", None)
        manager = getattr(context, "provider_manager", None)
        for provider_config in self._configured_embedding_providers(manager):
            provider_id = clean_text(provider_config.get("id"), 160)
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            provider_type = clean_text(provider_config.get("type"), 80)
            model_name = clean_text(
                provider_config.get("embedding_model")
                or provider_config.get("model")
                or provider_config.get("model_name"),
                160,
            )
            enabled = provider_config.get("enable", True)
            label = provider_id
            if provider_type:
                label = f"{provider_type} ({provider_id})"
            if model_name and model_name not in label:
                label = f"{label} - {model_name}"
            if not enabled:
                label = f"{label} - 未启用"
            options.append({"id": provider_id, "label": label})

        service = getattr(self.plugin, "service", None)
        catalog_fn = getattr(service, "_live_providers_catalog", None)
        live_entries: list[tuple[str, Any]] = []
        if callable(catalog_fn):
            try:
                live_entries = list(await catalog_fn(kind="embedding"))
            except Exception:
                live_entries = []
        else:
            inst_map = getattr(manager, "inst_map", None) if manager is not None else None
            has_non_empty_map = isinstance(inst_map, dict) and len(inst_map) > 0
            live_ids = {id(v) for v in inst_map.values()} if isinstance(inst_map, dict) else set()
            seen_objs: set[int] = set()
            if isinstance(inst_map, dict):
                for map_id, provider in inst_map.items():
                    if self._is_embedding_provider(provider) and id(provider) not in seen_objs:
                        seen_objs.add(id(provider))
                        live_entries.append((clean_text(map_id, 160), provider))
            for getter_name in ("get_all_embedding_providers", "get_all_providers"):
                getter = getattr(context, getter_name, None)
                if not callable(getter):
                    continue
                try:
                    result = getter()
                    if inspect.isawaitable(result):
                        result = await result
                except Exception:
                    continue
                for provider in result or []:
                    if not self._is_embedding_provider(provider) or id(provider) in seen_objs:
                        continue
                    if has_non_empty_map and id(provider) not in live_ids:
                        continue
                    seen_objs.add(id(provider))
                    live_entries.append(("", provider))
            for provider in getattr(manager, "embedding_provider_insts", []) or []:
                if not self._is_embedding_provider(provider) or id(provider) in seen_objs:
                    continue
                if has_non_empty_map and id(provider) not in live_ids:
                    continue
                seen_objs.add(id(provider))
                live_entries.append(("", provider))

        for mapped_id, provider in live_entries:
            provider_id, label = self._provider_option_identity(provider)
            provider_id = clean_text(mapped_id, 160) or provider_id
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            options.append({"id": provider_id, "label": label or provider_id})
        return options

    def _configured_rerank_providers(self, manager: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(provider_config: Any) -> None:
            if not isinstance(provider_config, dict):
                return
            provider_id = clean_text(provider_config.get("id"), 160)
            if not provider_id or provider_id in seen:
                return
            provider_type = clean_text(provider_config.get("type"), 80).lower()
            provider_task = clean_text(provider_config.get("provider_type"), 80).lower()
            if provider_task != "rerank" and not provider_type.endswith("_rerank"):
                return
            seen.add(provider_id)
            rows.append(dict(provider_config))

        for provider_config in getattr(manager, "providers_config", []) or []:
            merged = None
            getter = getattr(manager, "get_merged_provider_config", None)
            if callable(getter):
                try:
                    merged = getter(provider_config)
                except Exception:
                    merged = None
            add(merged or provider_config)

        for provider_config in self._cmd_config_provider_configs():
            add(provider_config)
        return rows

    def _configured_embedding_providers(self, manager: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(provider_config: Any) -> None:
            if not isinstance(provider_config, dict):
                return
            provider_id = clean_text(provider_config.get("id"), 160)
            if not provider_id or provider_id in seen:
                return
            provider_type = clean_text(provider_config.get("type"), 80).lower()
            provider_task = clean_text(provider_config.get("provider_type"), 80).lower()
            if (
                provider_task != "embedding"
                and "embedding" not in provider_type
                and "embed" not in provider_type
            ):
                return
            seen.add(provider_id)
            rows.append(dict(provider_config))

        for provider_config in getattr(manager, "providers_config", []) or []:
            merged = None
            getter = getattr(manager, "get_merged_provider_config", None)
            if callable(getter):
                try:
                    merged = getter(provider_config)
                except Exception:
                    merged = None
            add(merged or provider_config)

        for provider_config in self._cmd_config_provider_configs():
            add(provider_config)
        return rows

    def _cmd_config_provider_configs(self) -> list[dict[str, Any]]:
        config_path = self._astrbot_cmd_config_path()
        if not config_path.exists():
            return []
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return []
        if not isinstance(data, dict):
            return []

        source_configs = data.get("provider_sources")
        if not isinstance(source_configs, list):
            source_configs = []
        provider_configs = data.get("provider")
        if not isinstance(provider_configs, list):
            return []

        sources = {
            clean_text(source.get("id"), 160): source
            for source in source_configs
            if isinstance(source, dict) and clean_text(source.get("id"), 160)
        }
        rows: list[dict[str, Any]] = []
        for provider in provider_configs:
            if not isinstance(provider, dict):
                continue
            source = sources.get(clean_text(provider.get("provider_source_id"), 160))
            rows.append({**(source or {}), **provider})
        return rows

    @staticmethod
    def _is_embedding_provider(provider: Any) -> bool:
        return any(
            callable(getattr(provider, name, None))
            for name in ("get_embedding", "get_embeddings", "get_embeddings_batch")
        )

    @staticmethod
    def _provider_option_identity(provider: Any) -> tuple[str, str]:
        try:
            meta = provider.meta()
        except Exception:
            meta = None
        provider_id = clean_text(getattr(meta, "id", ""), 160)
        provider_type = clean_text(getattr(meta, "type", ""), 80)
        model_name = clean_text(getattr(meta, "model", "") or getattr(provider, "model", ""), 160)
        provider_config = getattr(provider, "provider_config", None)
        if not provider_id and isinstance(provider_config, dict):
            provider_id = clean_text(provider_config.get("id"), 160)
            provider_type = provider_type or clean_text(provider_config.get("type"), 80)
            model_name = model_name or clean_text(
                provider_config.get("embedding_model")
                or provider_config.get("rerank_model")
                or provider_config.get("model")
                or provider_config.get("model_name"),
                160,
            )
        if not provider_id and provider_config is not None:
            provider_id = clean_text(getattr(provider_config, "id", ""), 160)
        if not provider_id:
            provider_id = clean_text(getattr(provider, "id", "") or getattr(provider, "provider_id", ""), 160)
        label = provider_id
        if provider_type:
            label = f"{provider_type} ({provider_id})"
        if model_name and model_name not in label:
            label = f"{label} - {model_name}"
        return provider_id, label

    def _astrbot_cmd_config_path(self) -> Path:
        data_dir = Path(getattr(self.plugin.service, "data_dir", ""))
        root = data_dir.parent.parent if data_dir.parent.name == "plugin_data" else data_dir.parent
        return root / "cmd_config.json"

    @staticmethod
    def _request_args() -> Any:
        args = getattr(request, "args", None)
        if args is not None:
            return args
        query = getattr(request, "query", None)
        return query if query is not None else {}

    def _query_int(
        self,
        key: str,
        default: int,
        *,
        min_value: int | None = None,
        max_value: int | None = None,
    ) -> int:
        value = self._int(self._request_args().get(key), default)
        if min_value is not None:
            value = max(min_value, value)
        if max_value is not None:
            value = min(max_value, value)
        return value

    @staticmethod
    def _optional_choice(payload: dict[str, Any], key: str, allowed: set[str] | frozenset[str]) -> Any:
        if key not in payload:
            return None
        value = clean_text(payload.get(key), 40).lower()
        return value if value in allowed else False

    @staticmethod
    def _optional_iso_timestamp(payload: dict[str, Any], key: str) -> str | None:
        if key not in payload:
            return None
        value = clean_text(payload.get(key), 80)
        if not value:
            return ""
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{key} must be an ISO-8601 timestamp") from exc
        return value

    @staticmethod
    def _optional_unit_score(payload: dict[str, Any], key: str) -> float | None:
        if key not in payload:
            return None
        try:
            value = float(payload.get(key))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be a number between 0 and 1") from exc
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"{key} must be a number between 0 and 1")
        return value

    @staticmethod
    def _iso_timestamp_number(value: str) -> float:
        parsed = datetime.fromisoformat(clean_text(value, 80).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=local_tz())
        return parsed.timestamp()

    # ---- 外部记忆 HTTP API 与本机 MCP 桥接 -------------------------------
    def _external_api_store(self) -> ExternalApiStore:
        store = self.plugin.service.store
        cached = getattr(self, "_external_api_store_cache", None)
        if cached is not None and cached[0] is store:
            return cached[1]
        manager = get_shared_external_api_store(self.plugin.service)
        self._external_api_store_cache = (store, manager)
        return manager

    def _external_listener_snapshot(self, cfg: Any) -> dict[str, Any]:
        ext_server = getattr(self.plugin, "external_http_server", None)
        if ext_server is not None and callable(getattr(ext_server, "status_snapshot", None)):
            try:
                snap = ext_server.status_snapshot()
                if isinstance(snap, dict):
                    return snap
            except Exception:
                pass
        return {
            "listener_state": "running" if cfg.enabled else "disabled",
            "listener_host": cfg.listen_host,
            "listener_port": cfg.listen_port,
            "listener_url": format_external_api_base_url(cfg.listen_host, cfg.listen_port),
            "mcp_http_url": format_external_mcp_url(cfg.listen_host, cfg.listen_port),
            "openapi_url": format_external_openapi_url(cfg.listen_host, cfg.listen_port),
            "listener_error": "",
            "enabled": cfg.enabled,
            "allow_remote": cfg.allow_remote,
        }

    @staticmethod
    def _request_remote_addr() -> str:
        remote = clean_text(getattr(request, "remote_addr", ""), 120)
        if remote:
            return remote
        environ = getattr(request, "environ", None)
        if isinstance(environ, dict):
            return clean_text(environ.get("REMOTE_ADDR"), 120)
        return ""

    def _request_headers_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        raw_headers = getattr(request, "headers", None)
        for name in (
            "Authorization",
            "X-API-Key",
            "X-Memory-Api-Key",
            "Idempotency-Key",
        ):
            val = self._request_header(name)
            if val:
                out[name] = val
        for proxy_name in ("X-Forwarded-For", "X-Real-IP"):
            vals: list[str] = []
            if raw_headers is not None:
                getlist = getattr(raw_headers, "getlist", None) or getattr(raw_headers, "getall", None)
                if callable(getlist):
                    try:
                        vals = [str(v).strip() for v in getlist(proxy_name) if str(v or "").strip()]
                    except Exception:
                        vals = []
                elif hasattr(raw_headers, "items"):
                    target = proxy_name.lower()
                    vals = [
                        str(v).strip()
                        for k, v in raw_headers.items()
                        if str(k).lower() == target and str(v or "").strip()
                    ]
            if vals:
                out[proxy_name] = ", ".join(vals)
            else:
                val = self._request_header(proxy_name)
                if val:
                    out[proxy_name] = val
        return out

    async def _dispatch_external(self, endpoint: str, method: str):
        payload = {} if method.upper() == "GET" else await self._json()
        res = await dispatch_external_api_request(
            self.plugin.service,
            self._external_api_store(),
            endpoint=endpoint,
            method=method,
            payload=payload,
            headers=self._request_headers_dict(),
            remote_addr=self._request_remote_addr(),
            plugin_name=PLUGIN_NAME,
        )
        response = jsonify(res.body)
        response.status_code = res.status_code
        if res.headers and hasattr(response, "headers"):
            for hdr_name, hdr_val in res.headers.items():
                response.headers[hdr_name] = hdr_val
        return response

    async def external_v1_health(self):
        return await self._dispatch_external("/external/v1/health", "GET")

    async def external_v1_scopes(self):
        return await self._dispatch_external("/external/v1/scopes", "GET")

    async def external_v1_recall(self):
        return await self._dispatch_external("/external/v1/recall", "POST")

    async def external_v1_context(self):
        return await self._dispatch_external("/external/v1/context", "POST")

    async def external_v1_timeline(self):
        return await self._dispatch_external("/external/v1/timeline", "POST")

    async def external_v1_memory_get(self):
        return await self._dispatch_external("/external/v1/memory/get", "POST")

    async def external_v1_memory_update(self):
        return await self._dispatch_external("/external/v1/memory/update", "POST")

    async def external_v1_people(self):
        return await self._dispatch_external("/external/v1/people", "POST")

    async def external_v1_core_memory(self):
        return await self._dispatch_external("/external/v1/core-memory", "POST")

    async def external_v1_remember(self):
        return await self._dispatch_external("/external/v1/remember", "POST")

    async def external_v1_openapi(self):
        return await self._dispatch_external("/external/v1/openapi.json", "GET")

    async def _reconcile_external_listener_if_available(self) -> dict[str, Any] | None:
        ext_server = getattr(self.plugin, "external_http_server", None)
        reconcile_fn = getattr(ext_server, "reconcile", None) if ext_server is not None else None
        if callable(reconcile_fn):
            try:
                res = await reconcile_fn()
                if isinstance(res, dict):
                    return res
            except Exception as exc:  # pragma: no cover - 同步异常不阻断面板查询
                logger.warning("[MemoryCompanion] external loopback server reconcile failed: %s", exc)
        return None

    async def external_api_keys_manage(self):
        """Admin + CSRF guarded bridge-safe POST endpoint for managing scoped external API keys."""
        payload = await self._json()
        action = clean_text(payload.get("action"), 30).lower() or "list"
        cfg = read_external_api_config(getattr(self.plugin.service, "config", None))
        api_store = self._external_api_store()
        reconcile_result: dict[str, Any] | None = None
        if action in {"reconcile", "list", "status", "self_test"}:
            reconcile_result = await self._reconcile_external_listener_if_available()
        listener = self._external_listener_snapshot(cfg)
        endpoint_path = f"/api/plug/{PLUGIN_NAME}/page/external/v1"
        endpoint_url = str(listener.get("listener_url") or format_external_api_base_url(cfg.listen_host, cfg.listen_port))
        mcp_http_url = str(listener.get("mcp_http_url") or format_external_mcp_url(cfg.listen_host, cfg.listen_port))
        openapi_url = str(listener.get("openapi_url") or format_external_openapi_url(cfg.listen_host, cfg.listen_port))
        script_path = (Path(__file__).resolve().parent / "scripts" / "memory_mcp_server.py").as_posix()
        plugin_version = read_plugin_version()

        if action == "reconcile":
            return self._ok(
                {
                    "action": str((reconcile_result or {}).get("action") or "unchanged"),
                    "enabled": cfg.enabled,
                    "listen_host": cfg.listen_host,
                    "listen_port": cfg.listen_port,
                    "allow_remote": cfg.allow_remote,
                    "listener_state": listener["listener_state"],
                    "listener_host": listener["listener_host"],
                    "listener_port": listener["listener_port"],
                    "listener_url": endpoint_url,
                    "mcp_http_url": mcp_http_url,
                    "openapi_url": openapi_url,
                    "listener_error": listener["listener_error"],
                }
            )

        if action in {"list", "status"}:
            keys = await api_store.list_keys(include_revoked=True)
            audit_limit = max(1, min(100, self._int(payload.get("audit_limit"), 30)))
            audit_logs = await api_store.list_audit_logs(limit=audit_limit)
            return self._ok(
                {
                    "enabled": cfg.enabled,
                    "listen_host": cfg.listen_host,
                    "listen_port": cfg.listen_port,
                    "allow_remote": cfg.allow_remote,
                    "listener_state": listener["listener_state"],
                    "listener_host": listener["listener_host"],
                    "listener_port": listener["listener_port"],
                    "listener_url": endpoint_url,
                    "mcp_http_url": mcp_http_url,
                    "openapi_url": openapi_url,
                    "listener_error": listener["listener_error"],
                    "default_rate_limit_rpm": cfg.default_rate_limit_rpm,
                    "default_write_limit_rpm": cfg.default_write_limit_rpm,
                    "default_max_results_cap": DEFAULT_MAX_RESULTS_CAP,
                    "audit_retention_days": cfg.audit_retention_days,
                    "endpoint_url": endpoint_url,
                    "endpoint_path": endpoint_path,
                    "script_path": script_path,
                    "plugin_version": plugin_version,
                    "keys": keys,
                    "audit_logs": audit_logs,
                }
            )

        if action == "self_test":
            report = await run_external_api_self_test(
                self.plugin.service,
                api_store,
                cfg,
                endpoint_path=endpoint_path,
                listener_snapshot=listener,
            )
            return self._ok(
                {
                    **report,
                    "mcp_http_url": mcp_http_url,
                    "openapi_url": openapi_url,
                    "script_path": script_path,
                }
            )

        if action == "create":
            scopes = payload.get("scopes")
            if scopes is None:
                scopes = ["read"]
            rpm = self._int(payload.get("rate_limit_rpm"), cfg.default_rate_limit_rpm)
            write_rpm = self._int(payload.get("write_limit_rpm"), cfg.default_write_limit_rpm or DEFAULT_WRITE_LIMIT_RPM)
            cap = self._int(payload.get("max_results_cap"), DEFAULT_MAX_RESULTS_CAP)
            try:
                key_obj, plaintext = await api_store.create_key(
                    name=clean_text(payload.get("name"), 80),
                    scopes=scopes,
                    allowed_personas=payload.get("allowed_personas"),
                    allowed_scopes=payload.get("allowed_scopes"),
                    allowed_user_ids=payload.get("allowed_user_ids"),
                    rate_limit_rpm=rpm,
                    write_limit_rpm=write_rpm,
                    max_results_cap=cap,
                    expires_in_days=payload.get("expires_in_days"),
                )
            except ValueError as exc:
                return self._err("invalid_key_params", 400, extra={"message": str(exc)})
            return self._ok(
                {
                    "key": key_obj.to_public_dict(),
                    "plaintext_key": plaintext,
                    "endpoint_url": endpoint_url,
                    "endpoint_path": endpoint_path,
                    "mcp_http_url": mcp_http_url,
                    "openapi_url": openapi_url,
                    "listener_state": listener["listener_state"],
                    "listener_url": endpoint_url,
                    "script_path": script_path,
                    "plugin_version": plugin_version,
                    "warning": "明文 API Key 仅此一次显示，数据库仅保存 SHA-256 哈希，关闭窗口后无法找回。",
                }
            )

        if action == "revoke":
            key_id = clean_text(payload.get("key_id") or payload.get("id"), 80)
            if not key_id:
                return self._err("missing_key_id", 400, extra={"message": "缺少 key_id"})
            revoked = await api_store.revoke_key(key_id)
            if not revoked:
                return self._err("key_not_found", 404, extra={"message": "未找到该有效 API Key 或已被吊销"})
            return self._ok({"revoked": True, "key_id": key_id})

        if action == "audit":
            limit = max(1, min(200, self._int(payload.get("limit"), 50)))
            key_id = clean_text(payload.get("key_id"), 80)
            items = await api_store.list_audit_logs(limit=limit, key_id=key_id)
            return self._ok({"items": items, "count": len(items)})

        return self._err("invalid_action", 400, extra={"message": f"不支持的操作: {action}"})

    @staticmethod
    def _acl_window_error(scope: str, window_id: str) -> str:
        if scope not in {"private", "group"}:
            return "ACL scope must be private or group"
        if not window_id:
            return "ACL window id is required"
        return ""

    @staticmethod
    def _acl_effect(value: Any) -> str:
        return "deny" if clean_text(value, 20).lower() in {"deny", "block", "blacklist"} else "allow"

    @staticmethod
    def _acl_mode(value: Any) -> str:
        text = clean_text(value, 20).lower()
        if not text:
            return ""
        return "blacklist" if text in {"blacklist", "deny", "block"} else "whitelist"

    @staticmethod
    def _int(value: Any, default: int) -> int:
        try:
            return int(value)
        except Exception:
            return default

    @staticmethod
    def _float(value: Any, default: float) -> float:
        try:
            parsed = float(value)
            return parsed if math.isfinite(parsed) else default
        except Exception:
            return default

    @staticmethod
    def _bool(value: Any, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() not in {"0", "false", "off", "no", "否", "关"}
        return bool(value)

    def _cmd_config_provider_configs(self) -> list[dict[str, Any]]:
        config_path = self._astrbot_cmd_config_path()
        if not config_path.exists():
            return []
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return []
        if not isinstance(data, dict):
            return []

        source_configs = data.get("provider_sources")
        if not isinstance(source_configs, list):
            source_configs = []
        provider_configs = data.get("provider")
        if not isinstance(provider_configs, list):
            return []

        sources = {
            clean_text(source.get("id"), 160): source
            for source in source_configs
            if isinstance(source, dict) and clean_text(source.get("id"), 160)
        }
        rows: list[dict[str, Any]] = []
        for provider in provider_configs:
            if not isinstance(provider, dict):
                continue
            source = sources.get(clean_text(provider.get("provider_source_id"), 160))
            rows.append({**(source or {}), **provider})
        return rows

    # ---- 自定义面板左上角图标（/brand-icon/meta & /brand-icon） ----------
    def _brand_icon_store(self) -> BrandIconStore | None:
        data_dir = self._page_data_dir()
        if data_dir is None:
            return None
        return BrandIconStore(data_dir)

    @staticmethod
    def _brand_icon_url_base() -> str:
        return f"/api/plug/{PLUGIN_NAME}/page/brand-icon"

    async def brand_icon_meta(self):
        store = self._brand_icon_store()
        if store is None:
            return self._no_store(
                self._ok(
                    {
                        "custom": False,
                        "updated_at": "",
                        "mime": "",
                        "size": 0,
                        "url": "",
                    }
                )
            )
        include_data = self._bool(request.args.get("include_data"), False)
        meta = await asyncio.to_thread(
            store.read_meta,
            self._brand_icon_url_base(),
            include_data=include_data,
        )
        return self._no_store(self._ok(meta))

    async def brand_icon(self):
        method = str(getattr(request, "method", "GET") or "GET").upper()
        store = self._brand_icon_store()
        if store is None:
            return self._no_store(self._err("brand_icon_storage_unavailable", 503))

        if method == "GET":
            stored = await asyncio.to_thread(store.read_binary)
            if stored is None:
                return self._no_store(self._err("brand_icon_not_set", 404))
            if_none_match = self._request_header("If-None-Match")
            if if_none_match and if_none_match == stored.etag:
                resp = _build_binary_response(b"", status=304)
            else:
                resp = _build_binary_response(stored.data, status=200, mimetype=stored.mime)
            headers = getattr(resp, "headers", None)
            if headers is not None:
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Cache-Control"] = "private, max-age=0, must-revalidate"
                headers["ETag"] = stored.etag
            return resp

        if method == "DELETE":
            result = await asyncio.to_thread(store.delete)
            return self._no_store(self._ok(result))

        if method == "POST":
            payload = await self._json()
            if clean_text(payload.get("action"), 24).lower() in {"delete", "reset"}:
                result = await asyncio.to_thread(store.delete)
                return self._no_store(self._ok(result))
            raw_bytes: bytes | None = None
            data_url = payload.get("data_url")
            if isinstance(data_url, str) and data_url.strip():
                try:
                    raw_bytes = decode_brand_icon_data_url(data_url)
                except BrandIconValidationError as exc:
                    return self._no_store(
                        self._err(exc.message, exc.status, {"code": exc.code})
                    )
            else:
                files = getattr(request, "files", None)
                if files is not None:
                    if callable(files):
                        files = files()
                    if inspect.isawaitable(files):
                        files = await files
                    uploaded = files.get("file") or files.get("icon") if files is not None else None
                    if uploaded is not None:
                        read_fn = getattr(uploaded, "read", None)
                        if callable(read_fn):
                            chunk = read_fn()
                            if inspect.isawaitable(chunk):
                                chunk = await chunk
                            if isinstance(chunk, (bytes, bytearray)):
                                raw_bytes = bytes(chunk)
            if raw_bytes is None:
                return self._no_store(
                    self._err(
                        "请提供 data_url 或图片文件。",
                        400,
                        {"code": "brand_icon_empty"},
                    )
                )
            try:
                saved = await asyncio.to_thread(
                    store.save_bytes,
                    raw_bytes,
                    icon_url_base=self._brand_icon_url_base(),
                )
            except BrandIconValidationError as exc:
                return self._no_store(
                    self._err(exc.message, exc.status, {"code": exc.code})
                )
            return self._no_store(self._ok(saved))

        return self._no_store(self._err("method_not_allowed", 405))
