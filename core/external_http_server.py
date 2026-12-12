# -*- coding: utf-8 -*-
"""Opt-in dedicated localhost loopback HTTP & Streamable MCP server for Memory Companion.

Clean-room MIT implementation using aiohttp.web. Strictly binds ZERO sockets
when ``external_api.enabled`` is false, refuses non-loopback bind addresses when
``external_api.allow_remote`` is false, enforces a 1 MiB body limit, zero
wildcard CORS, DNS-rebinding Origin protection, hot config reconciliation,
native Streamable HTTP ``POST /mcp`` (MCP 2025-06-18), and routes all
``/external/v1/*`` endpoints through the single shared dispatcher in
``core/external_api.py``.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
import urllib.parse
from typing import Any

from aiohttp import web

from .astrbot_compat import logger
from .external_api import (
    DEFAULT_LISTEN_HOST,
    DEFAULT_LISTEN_PORT,
    MCP_HTTP_ENDPOINT,
    ExternalApiStore,
    check_client_network,
    dispatch_external_api_request,
    extract_bearer_api_key,
    format_external_api_base_url,
    format_external_api_origin,
    format_external_mcp_url,
    format_external_openapi_url,
    get_shared_external_api_store,
    is_loopback_address,
    read_external_api_config,
)
from .external_mcp import handle_mcp_http_message, mcp_message_uses_external_dispatch
from .models import clean_text

MAX_REQUEST_BODY_BYTES = 1_048_576  # 1 MiB hard payload cap


def _json_response(
    status: int,
    body: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> web.Response:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    resp_headers = {"Cache-Control": "no-store"}
    if headers:
        resp_headers.update(headers)
    return web.Response(
        status=int(status),
        body=raw,
        content_type="application/json",
        charset="utf-8",
        headers=resp_headers,
    )


def _error_response(
    code: str,
    message: str,
    status: int,
    *,
    headers: dict[str, str] | None = None,
) -> web.Response:
    return _json_response(
        status,
        {
            "ok": False,
            "success": False,
            "code": code,
            "error": {"code": code, "message": message},
            "message": message,
        },
        headers=headers,
    )


def _extract_peer_socket_addr(request: web.Request) -> str:
    """Strictly read peer IP from the underlying TCP socket, ignoring X-Forwarded-For."""
    transport = getattr(request, "transport", None)
    if transport is not None:
        try:
            peername = transport.get_extra_info("peername")
        except Exception:
            peername = None
        if isinstance(peername, (tuple, list)) and peername:
            return clean_text(peername[0], 120)
        if isinstance(peername, str):
            return clean_text(peername, 120)
    return clean_text(getattr(request, "remote", ""), 120)


_MULTI_VALUE_PROXY_HEADERS = frozenset({"x-forwarded-for", "x-real-ip"})


def _normalize_request_headers(raw_headers: Any) -> dict[str, str]:
    """Flatten HTTP headers case-insensitively, preserving all RFC 9110 proxy header values."""
    if not raw_headers:
        return {}
    grouped: dict[str, list[str]] = {}
    items = raw_headers.items() if hasattr(raw_headers, "items") else ()
    for k, v in items:
        key_lower = str(k or "").strip().lower()
        if not key_lower:
            continue
        grouped.setdefault(key_lower, []).append(str(v or "").strip())
    out: dict[str, str] = {}
    for key_lower, vals in grouped.items():
        if key_lower in _MULTI_VALUE_PROXY_HEADERS:
            out[key_lower] = ", ".join(vals)
        else:
            first_non_empty = next((val for val in vals if val), "")
            if first_non_empty:
                out[key_lower] = first_non_empty
    return out


def is_allowed_browser_origin(origin: str, *, allow_remote: bool) -> bool:
    """DNS-rebinding Origin guard: allow only loopback origins when allow_remote is False."""
    cleaned = str(origin or "").strip()
    if allow_remote:
        return True
    if not cleaned:
        return False
    if cleaned.lower() == "null":
        return False
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return False
    return is_loopback_address(parsed.hostname)


class ExternalApiHttpServer:
    """Dedicated opt-in aiohttp.web loopback listener for /external/v1/* and POST /mcp."""

    def __init__(
        self,
        service: Any,
        *,
        api_store: ExternalApiStore | None = None,
        plugin_name: str = "astrbot_plugin_memory_companion",
        listen_host_override: str | None = None,
        listen_port_override: int | None = None,
        allow_ephemeral_port: bool = False,
    ) -> None:
        self._service = service
        self._api_store_override = api_store
        self._plugin_name = clean_text(plugin_name, 120) or "astrbot_plugin_memory_companion"
        self._listen_host_override = listen_host_override
        self._listen_port_override = listen_port_override
        self._allow_ephemeral_port = bool(allow_ephemeral_port)

        self._lifecycle_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._state: str = "disabled"
        self._bound_host: str = DEFAULT_LISTEN_HOST
        self._bound_port: int = DEFAULT_LISTEN_PORT
        self._active_target: tuple[str, int, bool] | None = None
        self._last_error: str = ""

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_running(self) -> bool:
        return self._state == "running" and self._site is not None

    @property
    def bound_host(self) -> str:
        return self._bound_host

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def server_origin(self) -> str:
        return format_external_api_origin(self._bound_host, self._bound_port)

    @property
    def base_url(self) -> str:
        return format_external_api_base_url(self._bound_host, self._bound_port)

    @property
    def mcp_url(self) -> str:
        return format_external_mcp_url(self._bound_host, self._bound_port)

    @property
    def openapi_url(self) -> str:
        return format_external_openapi_url(self._bound_host, self._bound_port)

    def _effective_api_store(self) -> ExternalApiStore:
        if self._api_store_override is not None:
            return self._api_store_override
        return get_shared_external_api_store(self._service)

    def _resolve_bind_target(self) -> tuple[Any, str, int]:
        cfg = read_external_api_config(
            getattr(self._service, "config", None),
            allow_ephemeral_port=self._allow_ephemeral_port or (self._listen_port_override == 0),
        )
        host = (
            clean_text(self._listen_host_override, 120)
            if self._listen_host_override is not None
            else cfg.listen_host
        ) or DEFAULT_LISTEN_HOST
        port = int(self._listen_port_override) if self._listen_port_override is not None else cfg.listen_port
        return cfg, host, port

    def status_snapshot(self) -> dict[str, Any]:
        cfg, target_host, target_port = self._resolve_bind_target()
        if self.is_running:
            host = self._bound_host
            port = self._bound_port
            state = "running"
            err = ""
        elif self._state == "error":
            host = self._bound_host or target_host
            port = self._bound_port or target_port
            state = "error"
            err = self._last_error
        else:
            host = target_host
            port = target_port
            state = "disabled"
            err = ""
        return {
            "listener_state": state,
            "listener_host": host,
            "listener_port": port,
            "listener_url": format_external_api_base_url(host, port),
            "mcp_http_url": format_external_mcp_url(host, port),
            "openapi_url": format_external_openapi_url(host, port),
            "listener_error": err,
            "enabled": cfg.enabled,
            "allow_remote": cfg.allow_remote,
        }

    def _build_app(self) -> web.Application:
        @web.middleware
        async def _guard_and_error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
            raw_origins = list(request.headers.getall("Origin", ()))
            if raw_origins:
                cfg = read_external_api_config(getattr(self._service, "config", None))
                if not cfg.allow_remote:
                    origin_ok = len(raw_origins) == 1 and is_allowed_browser_origin(
                        str(raw_origins[0] or "").strip(),
                        allow_remote=False,
                    )
                    if not origin_ok:
                        peer_addr = _extract_peer_socket_addr(request)
                        joined_origin = ", ".join(str(o or "").strip() or "<empty>" for o in raw_origins)
                        try:
                            self._effective_api_store().enqueue_audit(
                                endpoint=clean_text(request.path, 120),
                                method=request.method,
                                status_code=403,
                                outcome="forbidden_origin",
                                remote_addr=peer_addr,
                                detail=f"origin={clean_text(joined_origin, 120)}",
                                retention_days=cfg.audit_retention_days,
                            )
                        except Exception:
                            pass
                        return _error_response(
                            "forbidden_origin",
                            "拒绝来自非回环、空白或重复 Origin 的跨站/DNS 重绑定请求。",
                            403,
                        )
            try:
                return await handler(request)
            except web.HTTPRequestEntityTooLarge:
                return _error_response("payload_too_large", "请求体超过 1 MiB 上限", 413)
            except web.HTTPMethodNotAllowed as exc:
                allowed = sorted(str(m).upper() for m in (exc.allowed_methods or ()))
                hdrs = {"Allow": ", ".join(allowed)} if allowed else None
                return _error_response("method_not_allowed", "不支持的 HTTP 方法", 405, headers=hdrs)
            except web.HTTPNotFound:
                return _error_response("not_found", "未找到对应的外部记忆接口路径", 404)
            except web.HTTPException as exc:
                return _error_response("http_error", clean_text(exc.reason, 200) or "HTTP 请求错误", exc.status)

        app = web.Application(
            client_max_size=MAX_REQUEST_BODY_BYTES,
            middlewares=[_guard_and_error_middleware],
        )

        async def _handle(endpoint: str, request: web.Request) -> web.Response:
            payload: dict[str, Any] = {}
            if request.method.upper() == "GET":
                for qk, qv in request.query.items():
                    if qk:
                        payload[str(qk)] = str(qv)
            else:
                raw_bytes = await request.read()
                if raw_bytes:
                    try:
                        parsed = json.loads(raw_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        return _error_response("invalid_json", "请求体必须是合法的 UTF-8 JSON 对象", 422)
                    if not isinstance(parsed, dict):
                        return _error_response("invalid_json", "请求体必须是 JSON 对象", 422)
                    payload = parsed

            peer_addr = _extract_peer_socket_addr(request)
            req_headers = _normalize_request_headers(request.headers)
            res = await dispatch_external_api_request(
                self._service,
                self._effective_api_store(),
                endpoint=endpoint,
                method=request.method,
                payload=payload,
                headers=req_headers,
                remote_addr=peer_addr,
                plugin_name=self._plugin_name,
                server_origin=self.server_origin,
            )
            return _json_response(res.status_code, res.body, headers=res.headers)

        async def _handle_mcp_post(request: web.Request) -> web.Response:
            started = time.perf_counter()
            cfg = read_external_api_config(getattr(self._service, "config", None))
            api_store = self._effective_api_store()
            peer_addr = _extract_peer_socket_addr(request)
            req_headers = _normalize_request_headers(request.headers)
            raw_key = extract_bearer_api_key(
                req_headers.get("authorization", ""),
                req_headers.get("x-api-key", ""),
                req_headers.get("x-memory-api-key", ""),
            )
            attempted_prefix = clean_text(raw_key[:14], 24) if raw_key.startswith("mc_sk_") else ""

            if not cfg.enabled:
                api_store.enqueue_audit(
                    endpoint=MCP_HTTP_ENDPOINT,
                    method="POST",
                    status_code=403,
                    outcome="disabled",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    remote_addr=peer_addr,
                    key_prefix=attempted_prefix,
                    detail="external_api_disabled",
                    retention_days=cfg.audit_retention_days,
                )
                return _error_response(
                    "external_api_disabled",
                    "外部记忆 API 默认关闭，请在插件配置中开启 external_api.enabled。",
                    403,
                )

            net_ok, effective_addr = check_client_network(
                peer_addr,
                allow_remote=cfg.allow_remote,
                forwarded_for=req_headers.get("x-forwarded-for", ""),
                real_ip=req_headers.get("x-real-ip", ""),
            )
            if not net_ok:
                api_store.enqueue_audit(
                    endpoint=MCP_HTTP_ENDPOINT,
                    method="POST",
                    status_code=403,
                    outcome="remote_denied",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    remote_addr=effective_addr,
                    key_prefix=attempted_prefix,
                    detail="loopback_only",
                    retention_days=cfg.audit_retention_days,
                )
                return _error_response(
                    "loopback_only",
                    "外部记忆 MCP 端点仅允许本机回环地址（127.0.0.1 / ::1）访问。",
                    403,
                )

            key = await api_store.authenticate_key(raw_key)
            if key is None:
                api_store.enqueue_audit(
                    endpoint=MCP_HTTP_ENDPOINT,
                    method="POST",
                    status_code=401,
                    outcome="unauthorized",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    remote_addr=effective_addr,
                    key_prefix=attempted_prefix,
                    detail="invalid_or_revoked_api_key",
                    retention_days=cfg.audit_retention_days,
                )
                return _error_response(
                    "invalid_api_key",
                    "缺少或无效的 API Key（请在 X-API-Key 或 Authorization: Bearer <key> 提供有效密钥）。",
                    401,
                    headers={"WWW-Authenticate": "Bearer"},
                )

            raw_bytes = await request.read()
            if not raw_bytes:
                return _json_response(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error: empty request body"},
                    },
                )
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                return _json_response(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    },
                )

            if not mcp_message_uses_external_dispatch(parsed):
                allowed, _remaining, retry_after = api_store.limiter.consume(key.id, key.rate_limit_rpm)
                if not allowed:
                    api_store.enqueue_audit(
                        endpoint=MCP_HTTP_ENDPOINT,
                        method="POST",
                        status_code=429,
                        outcome="rate_limited",
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        remote_addr=effective_addr,
                        key_id=key.id,
                        key_prefix=key.key_prefix,
                        detail=f"bucket=read retry_after={retry_after}s",
                        retention_days=cfg.audit_retention_days,
                    )
                    return _error_response(
                        "rate_limited",
                        "请求过于频繁，已触发该 API Key 的令牌桶限流。",
                        429,
                        headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
                    )

            response_msg = await handle_mcp_http_message(
                self._service,
                api_store,
                parsed,
                authenticated_key=key,
                headers=req_headers,
                remote_addr=peer_addr,
                plugin_name=self._plugin_name,
                server_origin=self.server_origin,
                enforce_control_rate_limit=False,
            )
            if response_msg is None:
                return web.Response(status=202, headers={"Cache-Control": "no-store"})
            return _json_response(200, response_msg)

        async def _handle_mcp_get(_request: web.Request) -> web.Response:
            return _error_response(
                "method_not_allowed",
                "Streamable HTTP MCP 仅支持 POST /mcp（不支持 GET SSE 流）。",
                405,
                headers={"Allow": "POST"},
            )

        async def _health(req: web.Request) -> web.Response:
            return await _handle("/external/v1/health", req)

        async def _scopes(req: web.Request) -> web.Response:
            return await _handle("/external/v1/scopes", req)

        async def _recall(req: web.Request) -> web.Response:
            return await _handle("/external/v1/recall", req)

        async def _context(req: web.Request) -> web.Response:
            return await _handle("/external/v1/context", req)

        async def _timeline(req: web.Request) -> web.Response:
            return await _handle("/external/v1/timeline", req)

        async def _memory_get(req: web.Request) -> web.Response:
            return await _handle("/external/v1/memory/get", req)

        async def _memory_update(req: web.Request) -> web.Response:
            return await _handle("/external/v1/memory/update", req)

        async def _people(req: web.Request) -> web.Response:
            return await _handle("/external/v1/people", req)

        async def _core_memory(req: web.Request) -> web.Response:
            return await _handle("/external/v1/core-memory", req)

        async def _remember(req: web.Request) -> web.Response:
            return await _handle("/external/v1/remember", req)

        async def _ext_memory_summary(req: web.Request) -> web.Response:
            return await _handle("/ext/memory/summary", req)

        async def _openapi(req: web.Request) -> web.Response:
            return await _handle("/external/v1/openapi.json", req)

        app.router.add_get("/external/v1/health", _health)
        app.router.add_get("/external/v1/scopes", _scopes)
        app.router.add_get("/ext/memory/summary", _ext_memory_summary)
        app.router.add_get("/external/v1/memory/summary", _ext_memory_summary)
        app.router.add_post("/external/v1/recall", _recall)
        app.router.add_post("/external/v1/context", _context)
        app.router.add_post("/external/v1/timeline", _timeline)
        app.router.add_post("/external/v1/memory/get", _memory_get)
        app.router.add_post("/external/v1/memory/update", _memory_update)
        app.router.add_post("/external/v1/people", _people)
        app.router.add_post("/external/v1/core-memory", _core_memory)
        app.router.add_post("/external/v1/remember", _remember)
        app.router.add_get("/external/v1/openapi.json", _openapi)
        app.router.add_post(MCP_HTTP_ENDPOINT, _handle_mcp_post)
        app.router.add_get(MCP_HTTP_ENDPOINT, _handle_mcp_get)
        return app

    async def _start_locked(self) -> bool:
        if self.is_running:
            return True
        cfg, host, port = self._resolve_bind_target()
        self._bound_host = host
        self._bound_port = port
        self._last_error = ""

        if not cfg.enabled:
            self._state = "disabled"
            self._active_target = None
            return False

        # Fail closed: never bind a non-loopback address when allow_remote is False!
        if not cfg.allow_remote and not is_loopback_address(host):
            self._state = "error"
            self._active_target = None
            self._last_error = (
                f"拒绝绑定非回环地址 {host}（external_api.allow_remote=false；"
                "请将 listen_host 设为 127.0.0.1 / ::1 或显式开启 allow_remote）"
            )
            logger.warning("[MemoryCompanion] 外部记忆独立 HTTP 服务启动受拒: %s", self._last_error)
            return False

        app = self._build_app()
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            site = web.TCPSite(runner, host=host, port=port, reuse_address=True)
            await site.start()
        except OSError as exc:
            self._state = "error"
            self._active_target = None
            self._last_error = f"无法监听 {host}:{port}（端口可能已被占用或无权限）：{exc}"
            logger.warning("[MemoryCompanion] 外部记忆独立 HTTP 服务启动失败: %s", self._last_error)
            try:
                await runner.cleanup()
            except Exception:
                pass
            return False
        except Exception as exc:
            self._state = "error"
            self._active_target = None
            self._last_error = f"外部记忆独立 HTTP 服务启动异常：{type(exc).__name__}: {exc}"
            logger.warning("[MemoryCompanion] %s", self._last_error)
            try:
                await runner.cleanup()
            except Exception:
                pass
            return False

        # Resolve OS-assigned ephemeral port when listen_port == 0 (tests).
        resolved_port = port
        try:
            server = getattr(site, "_server", None)
            sockets = getattr(server, "sockets", None) or ()
            if sockets:
                sockname = sockets[0].getsockname()
                if isinstance(sockname, (tuple, list)) and len(sockname) >= 2:
                    resolved_port = int(sockname[1])
        except Exception:
            resolved_port = port

        self._runner = runner
        self._site = site
        self._bound_host = host
        self._bound_port = resolved_port
        self._active_target = (host, port, bool(cfg.allow_remote))
        self._state = "running"
        self._last_error = ""
        logger.info(
            "[MemoryCompanion] 外部记忆独立回环 HTTP & MCP 服务已启动: %s | %s (allow_remote=%s)",
            self.base_url,
            self.mcp_url,
            cfg.allow_remote,
        )
        return True

    async def _stop_locked(self) -> None:
        runner = self._runner
        self._runner = None
        self._site = None
        self._active_target = None
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception as exc:
                logger.warning("[MemoryCompanion] 停止外部记忆独立 HTTP 服务异常: %s", exc)
        if self._state == "running":
            self._state = "disabled"
        self._last_error = ""

    async def start(self) -> bool:
        """Start the dedicated loopback HTTP & MCP server iff external_api.enabled is True."""
        async with self._lifecycle_lock:
            return await self._start_locked()

    async def stop(self) -> None:
        """Stop the dedicated HTTP listener cleanly with zero leaked sockets or tasks."""
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def reconcile(self) -> dict[str, Any]:
        """Hot-sync listener lifecycle with live config changes without restarting AstrBot."""
        async with self._lifecycle_lock:
            cfg, host, port = self._resolve_bind_target()
            desired_target = (host, port, bool(cfg.allow_remote))
            if not cfg.enabled:
                if self.is_running or self._state == "error":
                    await self._stop_locked()
                    self._state = "disabled"
                    return {"action": "stopped", **self.status_snapshot()}
                return {"action": "unchanged", **self.status_snapshot()}

            if not self.is_running:
                started = await self._start_locked()
                return {
                    "action": "started" if started else "error",
                    **self.status_snapshot(),
                }

            if self._active_target != desired_target:
                await self._stop_locked()
                started = await self._start_locked()
                return {
                    "action": "restarted" if started else "error",
                    **self.status_snapshot(),
                }

            return {"action": "unchanged", **self.status_snapshot()}


__all__ = [
    "ExternalApiHttpServer",
    "MAX_REQUEST_BODY_BYTES",
    "is_allowed_browser_origin",
]
