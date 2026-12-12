# -*- coding: utf-8 -*-
"""Scoped external memory HTTP API core: key store, loopback guard, ACL, rate limit, idempotency, and audit.

Clean-room MIT implementation for Memory Companion. Strictly disabled by default
and fail-closed on network origin, authentication, authorization, and sensitive data.
"""
from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import hmac
import ipaddress
import math
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .astrbot_compat import logger

from .identity import normalize_session_context_fields, parse_scope_from_session
from .models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    clamp_float,
    clean_text,
    is_memory_placeholder,
    json_dumps,
    json_loads,
    new_id,
    stable_fingerprint,
    utc_now,
)
from .sensitive_data import redact_sensitive_text, redact_sensitive_value

KEY_PREFIX_TAG = "mc_sk_"
KEY_DISPLAY_PREFIX_LEN = 14
VALID_KEY_SCOPES = frozenset({"read", "write"})
VALID_MEMORY_SCOPES = frozenset({"private", "group"})
VALID_CORE_MEMORY_SCOPES = frozenset({"global", "private", "group"})
VALID_CORE_MEMORY_KINDS = frozenset({"rule", "boundary", "preference", "profile", "fact", "state"})
VALID_REMEMBER_DURABILITIES = frozenset({"ephemeral", "short", "normal", "durable"})
VALID_OUTPUT_FORMATS = frozenset({"structured", "prompt", "both"})
ALLOWED_EXTERNAL_MEMORY_TYPES = frozenset(
    {
        "fact",
        "stable_fact",
        "user_fact",
        "manual_memory",
        "explicit_memory",
        "preference",
        "user_preference",
        "event",
        "important_event",
        "promise",
        "schedule",
        "note",
        "memory",
    }
)
FORBIDDEN_EXTERNAL_VISIBILITIES = frozenset({"internal", "restricted", "bot_self"})
FORBIDDEN_EXTERNAL_SENSITIVITIES = frozenset({"secret", "restricted"})
FORBIDDEN_EXTERNAL_SCOPES = frozenset({"bot_personal", "internal", "system"})
FORBIDDEN_EXTERNAL_SESSION_PREFIXES = ("bot_personal:", "internal:", "system:")
FORBIDDEN_EXTERNAL_METADATA_KEYS = frozenset(
    {
        "owner_bot_id",
        "persona_id",
        "external_api_key_prefix",
        "idempotency_key",
        "source_harness",
        "user_id",
        "target_user_id",
        "sender_id",
        "core_scope",
        "core_memory",
        "core_label",
        "core_enabled",
        "core_priority",
        "core_revision",
        "core_kind",
        "target_id",
        "group_id",
        "session_id",
        "scope",
        "visibility",
        "sensitivity",
        "review_status",
        "validity_status",
        "lifecycle",
        "source_plugin",
    }
)
EXTERNAL_API_ENDPOINTS: tuple[str, ...] = (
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
)
MCP_HTTP_ENDPOINT = "/mcp"

DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 18765
MIN_LISTEN_PORT = 1024
MAX_LISTEN_PORT = 65535
DEFAULT_RATE_LIMIT_RPM = 60
MIN_RATE_LIMIT_RPM = 1
MAX_RATE_LIMIT_RPM = 600
DEFAULT_WRITE_LIMIT_RPM = 20
MIN_WRITE_LIMIT_RPM = 1
MAX_WRITE_LIMIT_RPM = 600
DEFAULT_MAX_RESULTS_CAP = 20
MIN_MAX_RESULTS_CAP = 1
MAX_MAX_RESULTS_CAP = 50
DEFAULT_AUDIT_RETENTION_DAYS = 30
DEFAULT_LAST_USED_DEBOUNCE_SECONDS = 60.0
AUDIT_FLUSH_BATCH_SIZE = 16
AUDIT_FLUSH_DELAY_SECONDS = 0.05
MAX_PENDING_AUDITS = 4096
IDEMPOTENCY_TTL_DAYS = 7
MAX_IDEMPOTENCY_ROWS = 5000
MAX_AUDIT_FETCH_LIMIT = 200
MAX_RECALL_TOP_K = 50
MAX_TIMELINE_LIMIT = 50
DEFAULT_CONTEXT_MAX_CHARS = 4000
MIN_CONTEXT_MAX_CHARS = 400
MAX_CONTEXT_MAX_CHARS = 24000

_DEDUP_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)

_PLUGIN_VERSION_CACHE: str | None = None
_VERSION_LINE_RE = re.compile(r"^\s*version\s*:\s*['\"]?([^'\"#\s]+)")


def read_plugin_version() -> str:
    """Read plugin version from metadata.yaml once (stdlib only)."""
    global _PLUGIN_VERSION_CACHE
    if _PLUGIN_VERSION_CACHE is not None:
        return _PLUGIN_VERSION_CACHE
    meta_path = Path(__file__).resolve().parent.parent / "metadata.yaml"
    version = "0.0.0"
    try:
        if meta_path.is_file():
            for line in meta_path.read_text(encoding="utf-8").splitlines():
                match = _VERSION_LINE_RE.match(line)
                if match:
                    version = clean_text(match.group(1), 40) or version
                    break
    except Exception:
        version = "0.0.0"
    _PLUGIN_VERSION_CACHE = version
    return version


def initialize(connection: sqlite3.Connection) -> None:
    """Create external API key, idempotency, and audit tables idempotently."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS external_api_keys (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            key_prefix TEXT NOT NULL,
            key_hash TEXT NOT NULL UNIQUE,
            scopes_json TEXT NOT NULL DEFAULT '["read"]',
            allowed_personas_json TEXT NOT NULL DEFAULT '[]',
            allowed_scopes_json TEXT NOT NULL DEFAULT '[]',
            allowed_user_ids_json TEXT NOT NULL DEFAULT '[]',
            rate_limit_rpm INTEGER NOT NULL DEFAULT 60,
            write_limit_rpm INTEGER NOT NULL DEFAULT 20,
            max_results_cap INTEGER NOT NULL DEFAULT 20,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            last_used_at TEXT NOT NULL DEFAULT '',
            revoked_at TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_external_api_keys_hash
            ON external_api_keys(key_hash);
        CREATE INDEX IF NOT EXISTS idx_external_api_keys_status
            ON external_api_keys(status, created_at DESC);

        CREATE TABLE IF NOT EXISTS external_api_idempotency (
            key_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            response_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (key_id, idempotency_key)
        );
        CREATE INDEX IF NOT EXISTS idx_external_api_idem_created
            ON external_api_idempotency(created_at DESC);

        CREATE TABLE IF NOT EXISTS external_api_audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id TEXT NOT NULL DEFAULT '',
            key_prefix TEXT NOT NULL DEFAULT '',
            endpoint TEXT NOT NULL,
            method TEXT NOT NULL DEFAULT 'POST',
            status_code INTEGER NOT NULL,
            outcome TEXT NOT NULL DEFAULT '',
            latency_ms REAL NOT NULL DEFAULT 0.0,
            remote_addr TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_external_api_audit_created
            ON external_api_audit_logs(created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_external_api_audit_key
            ON external_api_audit_logs(key_id, id DESC);
        """
    )
    # Idempotent schema upgrade for existing databases created before max_results_cap / write_limit_rpm.
    cols = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(external_api_keys)").fetchall()
    }
    if "max_results_cap" not in cols:
        connection.execute(
            f"ALTER TABLE external_api_keys ADD COLUMN max_results_cap INTEGER NOT NULL DEFAULT {DEFAULT_MAX_RESULTS_CAP}"
        )
    if "write_limit_rpm" not in cols:
        connection.execute(
            f"ALTER TABLE external_api_keys ADD COLUMN write_limit_rpm INTEGER NOT NULL DEFAULT {DEFAULT_WRITE_LIMIT_RPM}"
        )


@dataclass(frozen=True, slots=True)
class ExternalApiConfig:
    enabled: bool = False
    listen_host: str = DEFAULT_LISTEN_HOST
    listen_port: int = DEFAULT_LISTEN_PORT
    allow_remote: bool = False
    default_rate_limit_rpm: int = DEFAULT_RATE_LIMIT_RPM
    default_write_limit_rpm: int = DEFAULT_WRITE_LIMIT_RPM
    audit_retention_days: int = DEFAULT_AUDIT_RETENTION_DAYS


def format_external_api_origin(host: str = DEFAULT_LISTEN_HOST, port: int = DEFAULT_LISTEN_PORT) -> str:
    """Format canonical http://<host>:<port> origin safely for IPv4/IPv6/hostname."""
    cleaned = clean_text(host, 120) or DEFAULT_LISTEN_HOST
    if cleaned in {"0.0.0.0", "*"}:
        display = DEFAULT_LISTEN_HOST
    elif cleaned in {"::", "[::]"}:
        display = "::1"
    else:
        display = cleaned.strip("[]")
    if ":" in display and not display.startswith("["):
        display = f"[{display}]"
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        port_num = DEFAULT_LISTEN_PORT
    return f"http://{display}:{port_num}"


def format_external_api_base_url(host: str = DEFAULT_LISTEN_HOST, port: int = DEFAULT_LISTEN_PORT) -> str:
    """Format canonical http://<host>:<port>/external/v1 URL safely for IPv4/IPv6/hostname."""
    return f"{format_external_api_origin(host, port)}/external/v1"


def format_external_mcp_url(host: str = DEFAULT_LISTEN_HOST, port: int = DEFAULT_LISTEN_PORT) -> str:
    """Format canonical Streamable HTTP MCP endpoint http://<host>:<port>/mcp."""
    return f"{format_external_api_origin(host, port)}{MCP_HTTP_ENDPOINT}"


def format_external_openapi_url(host: str = DEFAULT_LISTEN_HOST, port: int = DEFAULT_LISTEN_PORT) -> str:
    """Format canonical OpenAPI 3.1 endpoint http://<host>:<port>/external/v1/openapi.json."""
    return f"{format_external_api_base_url(host, port)}/openapi.json"


def _config_bool(config: Any, key: str, default: bool) -> bool:
    if config is None:
        return default
    getter = getattr(config, "bool", None)
    if callable(getter):
        try:
            return bool(getter(key, default))
        except Exception:
            return default
    raw = getattr(config, "raw", config)
    if isinstance(raw, Mapping):
        group, _, leaf = key.partition(".")
        section = raw.get(group)
        if isinstance(section, Mapping) and leaf in section:
            val = section[leaf]
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                return val.strip().lower() in {"1", "true", "yes", "on"}
            return bool(val)
    return default


def _config_int(config: Any, key: str, default: int, low: int, high: int) -> int:
    value: Any = default
    if config is not None:
        getter = getattr(config, "int", None)
        if callable(getter):
            try:
                value = getter(key, default)
            except Exception:
                value = default
        else:
            raw = getattr(config, "raw", config)
            if isinstance(raw, Mapping):
                group, _, leaf = key.partition(".")
                section = raw.get(group)
                if isinstance(section, Mapping) and leaf in section:
                    value = section[leaf]
    try:
        parsed = int(value)
    except Exception:
        parsed = default
    return max(low, min(high, parsed))


def _config_str(config: Any, key: str, default: str = "") -> str:
    if config is None:
        return default
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            return clean_text(getter(key, default), 120)
        except Exception:
            return default
    raw = getattr(config, "raw", config)
    if isinstance(raw, Mapping):
        group, _, leaf = key.partition(".")
        section = raw.get(group)
        if isinstance(section, Mapping) and leaf in section:
            return clean_text(section[leaf], 120)
    return default


def read_external_api_config(config: Any, *, allow_ephemeral_port: bool = False) -> ExternalApiConfig:
    """Read external_api settings fail-closed from ConfigView or raw dict."""
    if config is None:
        return ExternalApiConfig()
    listen_host = _config_str(config, "external_api.listen_host", DEFAULT_LISTEN_HOST) or DEFAULT_LISTEN_HOST
    raw_port = _config_int(
        config,
        "external_api.listen_port",
        DEFAULT_LISTEN_PORT,
        0 if allow_ephemeral_port else MIN_LISTEN_PORT,
        MAX_LISTEN_PORT,
    )
    if not allow_ephemeral_port and raw_port < MIN_LISTEN_PORT:
        raw_port = DEFAULT_LISTEN_PORT
    return ExternalApiConfig(
        enabled=_config_bool(config, "external_api.enabled", False),
        listen_host=listen_host,
        listen_port=raw_port,
        allow_remote=_config_bool(config, "external_api.allow_remote", False),
        default_rate_limit_rpm=_config_int(
            config,
            "external_api.default_rate_limit_rpm",
            DEFAULT_RATE_LIMIT_RPM,
            MIN_RATE_LIMIT_RPM,
            MAX_RATE_LIMIT_RPM,
        ),
        default_write_limit_rpm=_config_int(
            config,
            "external_api.default_write_limit_rpm",
            DEFAULT_WRITE_LIMIT_RPM,
            MIN_WRITE_LIMIT_RPM,
            MAX_WRITE_LIMIT_RPM,
        ),
        audit_retention_days=_config_int(
            config,
            "external_api.audit_retention_days",
            DEFAULT_AUDIT_RETENTION_DAYS,
            1,
            365,
        ),
    )


@dataclass(frozen=True, slots=True)
class ExternalApiKey:
    id: str
    name: str
    key_prefix: str
    key_hash: str
    scopes: tuple[str, ...]
    allowed_personas: tuple[str, ...] = ()
    allowed_scopes: tuple[str, ...] = ()
    allowed_user_ids: tuple[str, ...] = ()
    rate_limit_rpm: int = DEFAULT_RATE_LIMIT_RPM
    write_limit_rpm: int = DEFAULT_WRITE_LIMIT_RPM
    max_results_cap: int = DEFAULT_MAX_RESULTS_CAP
    status: str = "active"
    created_at: str = ""
    last_used_at: str = ""
    revoked_at: str = ""
    expires_at: str = ""

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def is_expired(self, now_iso: str = "") -> bool:
        if not self.expires_at:
            return False
        now_dt = _parse_iso_utc(now_iso or utc_now())
        exp_dt = _parse_iso_utc(self.expires_at)
        if now_dt is None or exp_dt is None:
            return True
        return exp_dt <= now_dt

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize safe metadata only; NEVER includes plaintext or full hash."""
        effective_status = self.status
        if effective_status == "active" and self.is_expired():
            effective_status = "expired"
        return {
            "id": self.id,
            "name": self.name,
            "key_prefix": self.key_prefix,
            "scopes": list(self.scopes),
            "allowed_personas": list(self.allowed_personas),
            "allowed_scopes": list(self.allowed_scopes),
            "allowed_user_ids": list(self.allowed_user_ids),
            "rate_limit_rpm": self.rate_limit_rpm,
            "write_limit_rpm": self.write_limit_rpm,
            "max_results_cap": self.max_results_cap,
            "status": effective_status,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "revoked_at": self.revoked_at,
            "expires_at": self.expires_at,
        }


def _parse_iso_utc(raw: str) -> datetime | None:
    text = clean_text(raw, 80)
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_bool_flag(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in {"1", "true", "yes", "on"}:
            return True
        if val in {"0", "false", "no", "off"}:
            return False
    return bool(raw)


def hash_api_key(plaintext_key: str) -> str:
    return hashlib.sha256(plaintext_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Return (plaintext_key, non_secret_prefix, sha256_hash)."""
    plaintext = f"{KEY_PREFIX_TAG}{secrets.token_urlsafe(32)}"
    prefix = plaintext[:KEY_DISPLAY_PREFIX_LEN]
    return plaintext, prefix, hash_api_key(plaintext)


def _normalize_string_list(
    raw: Any,
    *,
    max_items: int = 64,
    max_len: int = 120,
    allowed: frozenset[str] | None = None,
    lower: bool = False,
) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items: list[Any] = [part for part in raw.replace("，", ",").replace(";", ",").split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []
    out: list[str] = []
    for item in items:
        text = clean_text(item, max_len)
        if lower:
            text = text.lower()
        if not text:
            continue
        if allowed is not None and text not in allowed:
            continue
        if text not in out:
            out.append(text)
        if len(out) >= max_items:
            break
    return out


def _strip_host_port(raw_addr: str) -> str:
    text = clean_text(raw_addr, 120)
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end > 1:
            return text[1:end].strip()
    if text.count(":") == 1 and "." in text:
        return text.split(":", 1)[0].strip()
    if "%" in text:
        text = text.split("%", 1)[0].strip()
    return text


def is_loopback_address(raw_addr: Any) -> bool:
    """Strictly verify whether raw_addr resolves to a loopback address (fail-closed)."""
    host = _strip_host_port(str(raw_addr or ""))
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return False


def check_client_network(
    remote_addr: Any,
    *,
    allow_remote: bool,
    forwarded_for: str = "",
    real_ip: str = "",
) -> tuple[bool, str]:
    """Enforce loopback-only access unless allow_remote is explicitly enabled.

    Strictly checks socket remote_addr first (never trusts X-Forwarded-For to claim
    loopback), and also rejects non-loopback X-Forwarded-For / X-Real-IP headers
    forwarded over 127.0.0.1 when loopback-only mode is active.
    """
    raw_remote = clean_text(remote_addr, 120)
    if allow_remote:
        effective = clean_text(forwarded_for.split(",")[0] if forwarded_for else (real_ip or raw_remote), 120)
        return True, effective or raw_remote or "unknown"
    if not is_loopback_address(raw_remote):
        return False, raw_remote or "unknown"
    if forwarded_for:
        hops = [clean_text(part, 120) for part in str(forwarded_for).split(",") if clean_text(part, 120)]
        if not hops:
            return False, "invalid_forwarded_for"
        for hop in hops:
            if not is_loopback_address(hop):
                return False, hop
    if real_ip:
        real_hops = [clean_text(part, 120) for part in str(real_ip).split(",") if clean_text(part, 120)]
        if not real_hops:
            return False, "invalid_real_ip"
        for hop in real_hops:
            if not is_loopback_address(hop):
                return False, hop
    return True, raw_remote


def extract_bearer_api_key(
    authorization: str = "",
    x_api_key: str = "",
    x_memory_api_key: str = "",
) -> str:
    """Extract raw API key with deterministic priority:
    X-Memory-Api-Key -> X-API-Key -> Authorization: Bearer <token>.

    Checking X-Memory-Api-Key / X-API-Key first ensures dual-header proxied
    callers (e.g. Authorization: ApiKey <astrbot_key> + X-API-Key: mc_sk_...)
    authenticate cleanly against the scoped memory API key.
    """
    for dedicated in (x_memory_api_key, x_api_key):
        candidate = str(dedicated or "").strip()
        if candidate:
            return candidate
    auth = str(authorization or "").strip()
    if auth:
        parts = auth.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            candidate = parts[1].strip()
            if candidate:
                return candidate
    return ""


def get_shared_external_api_store(service: Any) -> "ExternalApiStore":
    """Return one shared ExternalApiStore per MemoryStore across HTTP & Page API transports."""
    store = getattr(service, "store", None)
    cached = getattr(service, "_shared_external_api_store", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] is store:
        return cached[1]
    api_store = ExternalApiStore(store)
    try:
        setattr(service, "_shared_external_api_store", (store, api_store))
    except Exception:
        pass
    return api_store


class TokenBucketLimiter:
    """Thread-safe per-key token-bucket rate limiter."""

    def __init__(self, *, clock: Callable[[], float] | None = None, max_buckets: int = 4096) -> None:
        self._clock = clock or time.monotonic
        self._max_buckets = max(64, int(max_buckets))
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float, int]] = {}

    def consume(self, key_id: str, rate_limit_rpm: int) -> tuple[bool, int, float]:
        """Attempt to consume 1 token. Returns (allowed, remaining, retry_after_seconds)."""
        capacity = max(MIN_RATE_LIMIT_RPM, min(MAX_RATE_LIMIT_RPM, int(rate_limit_rpm or DEFAULT_RATE_LIMIT_RPM)))
        refill_per_sec = capacity / 60.0
        now = float(self._clock())
        with self._lock:
            entry = self._buckets.get(key_id)
            if entry is None:
                if len(self._buckets) >= self._max_buckets:
                    oldest = min(self._buckets.items(), key=lambda item: item[1][1])[0]
                    self._buckets.pop(oldest, None)
                tokens = float(capacity)
                last_ts = now
            else:
                prev_tokens, last_ts, prev_cap = entry
                elapsed = max(0.0, now - last_ts)
                tokens = min(float(capacity), prev_tokens + elapsed * refill_per_sec)
                if prev_cap != capacity:
                    tokens = min(tokens, float(capacity))
                last_ts = now

            if tokens >= 1.0:
                tokens -= 1.0
                self._buckets[key_id] = (tokens, last_ts, capacity)
                return True, int(tokens), 0.0

            deficit = 1.0 - tokens
            retry_after = max(0.1, round(deficit / refill_per_sec, 2))
            self._buckets[key_id] = (tokens, last_ts, capacity)
            return False, 0, retry_after

    def reset(self, key_id: str = "") -> None:
        with self._lock:
            if key_id:
                self._buckets.pop(key_id, None)
            else:
                self._buckets.clear()


def _row_to_key(row: Any) -> ExternalApiKey:
    scopes = tuple(
        _normalize_string_list(
            json_loads(row["scopes_json"], ["read"]),
            allowed=VALID_KEY_SCOPES,
            lower=True,
        )
        or ["read"]
    )
    row_keys = set(row.keys()) if hasattr(row, "keys") else set()
    raw_cap = row["max_results_cap"] if "max_results_cap" in row_keys else DEFAULT_MAX_RESULTS_CAP
    try:
        cap = max(MIN_MAX_RESULTS_CAP, min(MAX_MAX_RESULTS_CAP, int(raw_cap or DEFAULT_MAX_RESULTS_CAP)))
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_RESULTS_CAP
    raw_write_rpm = row["write_limit_rpm"] if "write_limit_rpm" in row_keys else DEFAULT_WRITE_LIMIT_RPM
    try:
        write_rpm = max(
            MIN_WRITE_LIMIT_RPM,
            min(MAX_WRITE_LIMIT_RPM, int(raw_write_rpm or DEFAULT_WRITE_LIMIT_RPM)),
        )
    except (TypeError, ValueError):
        write_rpm = DEFAULT_WRITE_LIMIT_RPM
    return ExternalApiKey(
        id=str(row["id"]),
        name=str(row["name"]),
        key_prefix=str(row["key_prefix"]),
        key_hash=str(row["key_hash"]),
        scopes=scopes,
        allowed_personas=tuple(_normalize_string_list(json_loads(row["allowed_personas_json"], []))),
        allowed_scopes=tuple(
            _normalize_string_list(
                json_loads(row["allowed_scopes_json"], []),
                allowed=VALID_MEMORY_SCOPES,
                lower=True,
            )
        ),
        allowed_user_ids=tuple(_normalize_string_list(json_loads(row["allowed_user_ids_json"], []))),
        rate_limit_rpm=max(
            MIN_RATE_LIMIT_RPM,
            min(MAX_RATE_LIMIT_RPM, int(row["rate_limit_rpm"] or DEFAULT_RATE_LIMIT_RPM)),
        ),
        write_limit_rpm=write_rpm,
        max_results_cap=cap,
        status=str(row["status"] or "revoked"),
        created_at=str(row["created_at"] or ""),
        last_used_at=str(row["last_used_at"] or ""),
        revoked_at=str(row["revoked_at"] or ""),
        expires_at=str(row["expires_at"] or ""),
    )


async def _run_store_sync(store: Any, operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run synchronous MemoryStore operations through store._run_sync when available."""
    runner = getattr(store, "_run_sync", None)
    if callable(runner):
        return await runner(operation, *args, **kwargs)
    return await asyncio.to_thread(operation, *args, **kwargs)


class ExternalApiStore:
    """SQLite-backed store for scoped external API keys, idempotency, and audit logs.

    Optimized for zero read-path SQLite write contention:
    - Key authentication is read-only; ``last_used_at`` updates are debounced in memory
      (default 60s) and flushed in batches.
    - Request audit records are buffered in memory via ``enqueue_audit`` and flushed
      asynchronously in coalesced transactions (explicitly drained before admin reads
      and plugin shutdown).
    """

    def __init__(
        self,
        memory_store: Any,
        *,
        clock: Callable[[], float] | None = None,
        last_used_debounce_seconds: float = DEFAULT_LAST_USED_DEBOUNCE_SECONDS,
    ) -> None:
        self._store = memory_store
        self._clock = clock or time.monotonic
        self.limiter = TokenBucketLimiter(clock=self._clock)
        self.write_limiter = TokenBucketLimiter(clock=self._clock)
        self._last_used_debounce_seconds = max(0.0, float(last_used_debounce_seconds))
        self._pending_lock = threading.Lock()
        self._pending_last_used: dict[str, str] = {}
        self._last_used_flushed_mono: dict[str, float] = {}
        self._pending_audits: deque[tuple[str, str, str, str, int, str, float, str, str, str, int]] = deque(
            maxlen=MAX_PENDING_AUDITS
        )
        self._flush_task: asyncio.Task[Any] | None = None
        self._audit_writes = 0
        self._last_used_db_writes = 0
        self._audit_db_flushes = 0
        self._initialized_conn_id: int = 0

    def _ensure_tables_sync(self) -> None:
        conn = getattr(self._store, "_conn", None)
        if conn is None:
            raise RuntimeError("MemoryStore SQLite connection unavailable")
        conn_id = id(conn)
        if self._initialized_conn_id != conn_id:
            initialize(conn)
            self._initialized_conn_id = conn_id

    def create_key_sync(
        self,
        *,
        name: str,
        scopes: Any = ("read",),
        allowed_personas: Any = (),
        allowed_scopes: Any = (),
        allowed_user_ids: Any = (),
        rate_limit_rpm: int = DEFAULT_RATE_LIMIT_RPM,
        write_limit_rpm: int = DEFAULT_WRITE_LIMIT_RPM,
        max_results_cap: int = DEFAULT_MAX_RESULTS_CAP,
        expires_in_days: int | None = None,
    ) -> tuple[ExternalApiKey, str]:
        clean_name = clean_text(name, 80)
        if not clean_name:
            raise ValueError("API Key 名称不能为空")
        norm_scopes = _normalize_string_list(scopes, allowed=VALID_KEY_SCOPES, lower=True)
        if not norm_scopes:
            raise ValueError("至少需要勾选一个权限范围（read 或 write）")
        norm_personas = _normalize_string_list(allowed_personas, max_items=32)
        norm_mem_scopes = _normalize_string_list(
            allowed_scopes, max_items=4, allowed=VALID_MEMORY_SCOPES, lower=True
        )
        norm_users = _normalize_string_list(allowed_user_ids, max_items=64)
        rpm = max(MIN_RATE_LIMIT_RPM, min(MAX_RATE_LIMIT_RPM, int(rate_limit_rpm or DEFAULT_RATE_LIMIT_RPM)))
        try:
            write_rpm = max(
                MIN_WRITE_LIMIT_RPM,
                min(MAX_WRITE_LIMIT_RPM, int(write_limit_rpm or DEFAULT_WRITE_LIMIT_RPM)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("每分钟写入上限必须是 1 到 600 的整数") from exc
        try:
            cap = max(
                MIN_MAX_RESULTS_CAP,
                min(MAX_MAX_RESULTS_CAP, int(max_results_cap or DEFAULT_MAX_RESULTS_CAP)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("单次最多返回条数必须是 1 到 50 的整数") from exc

        created_at = utc_now()
        expires_at = ""
        if expires_in_days is not None and str(expires_in_days).strip() != "":
            try:
                days = int(expires_in_days)
            except (TypeError, ValueError) as exc:
                raise ValueError("有效期天数必须是正整数") from exc
            if days < 1 or days > 3650:
                raise ValueError("有效期天数必须在 1 到 3650 之间")
            expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")

        key_id = new_id("ek")
        plaintext, prefix, key_hash = generate_api_key()

        with self._store._lock, self._store._transaction_sync():
            self._ensure_tables_sync()
            self._store._conn.execute(
                """
                INSERT INTO external_api_keys (
                    id, name, key_prefix, key_hash,
                    scopes_json, allowed_personas_json, allowed_scopes_json, allowed_user_ids_json,
                    rate_limit_rpm, write_limit_rpm, max_results_cap, status, created_at, last_used_at, revoked_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, '', '', ?)
                """,
                (
                    key_id,
                    clean_name,
                    prefix,
                    key_hash,
                    json_dumps(norm_scopes),
                    json_dumps(norm_personas),
                    json_dumps(norm_mem_scopes),
                    json_dumps(norm_users),
                    rpm,
                    write_rpm,
                    cap,
                    created_at,
                    expires_at,
                ),
            )
            row = self._store._conn.execute(
                "SELECT * FROM external_api_keys WHERE id = ?",
                (key_id,),
            ).fetchone()
        return _row_to_key(row), plaintext

    async def create_key(self, **kwargs: Any) -> tuple[ExternalApiKey, str]:
        return await _run_store_sync(self._store, self.create_key_sync, **kwargs)

    def list_keys_sync(self, *, include_revoked: bool = True) -> list[dict[str, Any]]:
        with self._store._lock:
            self._ensure_tables_sync()
            if include_revoked:
                rows = self._store._conn.execute(
                    "SELECT * FROM external_api_keys ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, created_at DESC"
                ).fetchall()
            else:
                rows = self._store._conn.execute(
                    "SELECT * FROM external_api_keys WHERE status = 'active' ORDER BY created_at DESC"
                ).fetchall()
        with self._pending_lock:
            pending_overlay = dict(self._pending_last_used)
        out: list[dict[str, Any]] = []
        for row in rows:
            item = _row_to_key(row).to_public_dict()
            pending_ts = pending_overlay.get(item["id"])
            if pending_ts and pending_ts > str(item.get("last_used_at") or ""):
                item["last_used_at"] = pending_ts
            out.append(item)
        return out

    async def list_keys(self, *, include_revoked: bool = True) -> list[dict[str, Any]]:
        return await _run_store_sync(self._store, self.list_keys_sync, include_revoked=include_revoked)

    def revoke_key_sync(self, key_id: str) -> bool:
        target = clean_text(key_id, 80)
        if not target:
            return False
        now = utc_now()
        with self._store._lock, self._store._transaction_sync():
            self._ensure_tables_sync()
            cur = self._store._conn.execute(
                "UPDATE external_api_keys SET status = 'revoked', revoked_at = ? WHERE id = ? AND status != 'revoked'",
                (now, target),
            )
            changed = cur.rowcount > 0
        if changed:
            self.limiter.reset(target)
            self.write_limiter.reset(target)
        return changed

    async def revoke_key(self, key_id: str) -> bool:
        return await _run_store_sync(self._store, self.revoke_key_sync, key_id)

    def authenticate_key_sync(self, plaintext_key: str) -> ExternalApiKey | None:
        raw = str(plaintext_key or "").strip()
        if not raw or not raw.startswith(KEY_PREFIX_TAG) or len(raw) < 24 or len(raw) > 256:
            return None
        incoming_hash = hash_api_key(raw)
        now = utc_now()
        with self._store._lock:
            self._ensure_tables_sync()
            row = self._store._conn.execute(
                "SELECT * FROM external_api_keys WHERE key_hash = ?",
                (incoming_hash,),
            ).fetchone()
            if row is None:
                return None
            if not hmac.compare_digest(str(row["key_hash"]), incoming_hash):
                return None
            key = _row_to_key(row)
            if key.status != "active" or key.is_expired(now):
                return None
        with self._pending_lock:
            self._pending_last_used[key.id] = now
        return key

    async def authenticate_key(self, plaintext_key: str) -> ExternalApiKey | None:
        key = await _run_store_sync(self._store, self.authenticate_key_sync, plaintext_key)
        if key is not None:
            now_mono = float(self._clock())
            with self._pending_lock:
                last_flushed = self._last_used_flushed_mono.get(key.id, -1e9)
            if (now_mono - last_flushed) >= self._last_used_debounce_seconds:
                self._schedule_async_flush(immediate=False)
        return key

    def enqueue_audit(
        self,
        *,
        key_id: str = "",
        key_prefix: str = "",
        endpoint: str,
        method: str = "POST",
        status_code: int,
        outcome: str = "",
        latency_ms: float = 0.0,
        remote_addr: str = "",
        detail: str = "",
        retention_days: int = DEFAULT_AUDIT_RETENTION_DAYS,
    ) -> None:
        """Buffer an audit entry in memory and schedule a coalesced background SQLite flush."""
        safe_detail = clean_text(redact_sensitive_text(detail), 300)
        safe_prefix = clean_text(key_prefix, 24)
        entry = (
            clean_text(key_id, 80),
            safe_prefix,
            clean_text(endpoint, 120),
            clean_text(method, 16).upper() or "POST",
            int(status_code),
            clean_text(outcome, 60),
            round(max(0.0, float(latency_ms or 0.0)), 2),
            clean_text(remote_addr, 80),
            safe_detail,
            utc_now(),
            max(1, int(retention_days or DEFAULT_AUDIT_RETENTION_DAYS)),
        )
        with self._pending_lock:
            self._pending_audits.append(entry)
            queue_len = len(self._pending_audits)
        self._schedule_async_flush(immediate=queue_len >= AUDIT_FLUSH_BATCH_SIZE)

    def _schedule_async_flush(self, *, immediate: bool = False) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._flush_task is not None and not self._flush_task.done():
            return
        self._flush_task = loop.create_task(self._background_flush_loop(immediate=immediate))

    async def _background_flush_loop(self, *, immediate: bool = False) -> None:
        try:
            if not immediate and AUDIT_FLUSH_DELAY_SECONDS > 0:
                await asyncio.sleep(AUDIT_FLUSH_DELAY_SECONDS)
            while True:
                flushed = await _run_store_sync(self._store, self.flush_pending_sync, force=False)
                with self._pending_lock:
                    more_audits = bool(self._pending_audits)
                if not more_audits or (flushed["audits"] == 0 and flushed["last_used"] == 0):
                    break
        except asyncio.CancelledError:
            return
        except Exception as exc:  # pragma: no cover - 后台刷新不阻断主链路
            logger.warning("[MemoryCompanion] 外部 API 异步审计刷新失败: %s", exc)

    def flush_pending_sync(self, *, force: bool = False) -> dict[str, int]:
        """Flush buffered audit logs and due debounced ``last_used_at`` timestamps in one transaction."""
        now_mono = float(self._clock())
        with self._pending_lock:
            audits: list[tuple[str, str, str, str, int, str, float, str, str, str, int]] = []
            while self._pending_audits:
                audits.append(self._pending_audits.popleft())
            due_last_used: list[tuple[str, str]] = []
            for kid, ts in list(self._pending_last_used.items()):
                last_flushed = self._last_used_flushed_mono.get(kid, -1e9)
                if force or (now_mono - last_flushed) >= self._last_used_debounce_seconds:
                    due_last_used.append((kid, ts))
                    self._pending_last_used.pop(kid, None)
                    self._last_used_flushed_mono[kid] = now_mono
        if not audits and not due_last_used:
            return {"audits": 0, "last_used": 0}
        if getattr(self._store, "_conn", None) is None:
            return {"audits": 0, "last_used": 0}

        with self._store._lock, self._store._transaction_sync():
            if getattr(self._store, "_conn", None) is None:
                return {"audits": 0, "last_used": 0}
            self._ensure_tables_sync()
            if due_last_used:
                self._store._conn.executemany(
                    "UPDATE external_api_keys SET last_used_at = ? WHERE id = ?",
                    [(ts, kid) for kid, ts in due_last_used],
                )
                self._last_used_db_writes += len(due_last_used)
            if audits:
                self._store._conn.executemany(
                    """
                    INSERT INTO external_api_audit_logs (
                        key_id, key_prefix, endpoint, method, status_code,
                        outcome, latency_ms, remote_addr, detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [row[:10] for row in audits],
                )
                prev_bucket = self._audit_writes // 50
                self._audit_writes += len(audits)
                self._audit_db_flushes += 1
                if (self._audit_writes // 50) > prev_bucket:
                    retention_days = audits[-1][10]
                    cutoff = (
                        datetime.now(timezone.utc)
                        - timedelta(days=max(1, int(retention_days or DEFAULT_AUDIT_RETENTION_DAYS)))
                    ).isoformat(timespec="seconds")
                    self._store._conn.execute(
                        "DELETE FROM external_api_audit_logs WHERE created_at < ?",
                        (cutoff,),
                    )
        return {"audits": len(audits), "last_used": len(due_last_used)}

    async def flush_pending(self, *, force: bool = True) -> dict[str, int]:
        """Await any scheduled flush and commit remaining buffered entries cleanly."""
        task = self._flush_task
        if task is not None and not task.done():
            try:
                await task
            except Exception:
                pass
        return await _run_store_sync(self._store, self.flush_pending_sync, force=force)

    def record_audit_sync(
        self,
        *,
        key_id: str = "",
        key_prefix: str = "",
        endpoint: str,
        method: str = "POST",
        status_code: int,
        outcome: str = "",
        latency_ms: float = 0.0,
        remote_addr: str = "",
        detail: str = "",
        retention_days: int = DEFAULT_AUDIT_RETENTION_DAYS,
    ) -> None:
        self.enqueue_audit(
            key_id=key_id,
            key_prefix=key_prefix,
            endpoint=endpoint,
            method=method,
            status_code=status_code,
            outcome=outcome,
            latency_ms=latency_ms,
            remote_addr=remote_addr,
            detail=detail,
            retention_days=retention_days,
        )
        self.flush_pending_sync(force=False)

    async def record_audit(self, **kwargs: Any) -> None:
        await _run_store_sync(self._store, self.record_audit_sync, **kwargs)

    def list_audit_logs_sync(self, *, limit: int = 50, key_id: str = "") -> list[dict[str, Any]]:
        # Always drain buffered audit rows before admin reads (without forcing debounced last_used_at).
        self.flush_pending_sync(force=False)
        bounded = max(1, min(MAX_AUDIT_FETCH_LIMIT, int(limit or 50)))
        target_key = clean_text(key_id, 80)
        with self._store._lock:
            self._ensure_tables_sync()
            if target_key:
                rows = self._store._conn.execute(
                    "SELECT * FROM external_api_audit_logs WHERE key_id = ? ORDER BY id DESC LIMIT ?",
                    (target_key, bounded),
                ).fetchall()
            else:
                rows = self._store._conn.execute(
                    "SELECT * FROM external_api_audit_logs ORDER BY id DESC LIMIT ?",
                    (bounded,),
                ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "key_id": str(row["key_id"] or ""),
                "key_prefix": str(row["key_prefix"] or ""),
                "endpoint": str(row["endpoint"] or ""),
                "method": str(row["method"] or ""),
                "status_code": int(row["status_code"]),
                "outcome": str(row["outcome"] or ""),
                "latency_ms": float(row["latency_ms"] or 0.0),
                "remote_addr": str(row["remote_addr"] or ""),
                "detail": str(row["detail"] or ""),
                "created_at": str(row["created_at"] or ""),
            }
            for row in rows
        ]

    async def list_audit_logs(self, *, limit: int = 50, key_id: str = "") -> list[dict[str, Any]]:
        return await _run_store_sync(self._store, self.list_audit_logs_sync, limit=limit, key_id=key_id)

    def check_idempotency_sync(
        self,
        *,
        key_id: str,
        idempotency_key: str,
        request_hash: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Return ('new', None), ('replay', cached_response), or ('conflict', None)."""
        with self._store._lock:
            self._ensure_tables_sync()
            row = self._store._conn.execute(
                "SELECT request_hash, response_json FROM external_api_idempotency WHERE key_id = ? AND idempotency_key = ?",
                (key_id, idempotency_key),
            ).fetchone()
        if row is None:
            return "new", None
        if not hmac.compare_digest(str(row["request_hash"]), request_hash):
            return "conflict", None
        cached = json_loads(row["response_json"], {})
        return "replay", cached if isinstance(cached, dict) else {}

    async def check_idempotency(
        self,
        *,
        key_id: str,
        idempotency_key: str,
        request_hash: str,
    ) -> tuple[str, dict[str, Any] | None]:
        return await _run_store_sync(
            self._store,
            self.check_idempotency_sync,
            key_id=key_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )

    def save_idempotency_sync(
        self,
        *,
        key_id: str,
        idempotency_key: str,
        request_hash: str,
        memory_id: str,
        response_payload: Mapping[str, Any],
    ) -> None:
        now = utc_now()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=IDEMPOTENCY_TTL_DAYS)).isoformat(
            timespec="seconds"
        )
        with self._store._lock, self._store._transaction_sync():
            self._ensure_tables_sync()
            self._store._conn.execute(
                """
                INSERT OR REPLACE INTO external_api_idempotency (
                    key_id, idempotency_key, request_hash, memory_id, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    key_id,
                    idempotency_key,
                    request_hash,
                    memory_id,
                    json_dumps(dict(response_payload)),
                    now,
                ),
            )
            self._store._conn.execute(
                "DELETE FROM external_api_idempotency WHERE created_at < ?",
                (cutoff,),
            )
            count_row = self._store._conn.execute(
                "SELECT COUNT(*) AS cnt FROM external_api_idempotency"
            ).fetchone()
            if count_row is not None and int(count_row["cnt"]) > MAX_IDEMPOTENCY_ROWS:
                overflow = int(count_row["cnt"]) - MAX_IDEMPOTENCY_ROWS
                self._store._conn.execute(
                    """
                    DELETE FROM external_api_idempotency
                    WHERE rowid IN (
                        SELECT rowid FROM external_api_idempotency
                        ORDER BY created_at ASC, rowid ASC
                        LIMIT ?
                    )
                    """,
                    (overflow,),
                )

    async def save_idempotency(self, **kwargs: Any) -> None:
        await _run_store_sync(self._store, self.save_idempotency_sync, **kwargs)


# ---------------------------------------------------------------------------
# Health & Self-Test Diagnostics
# ---------------------------------------------------------------------------

def _provider_health_snapshot(service: Any) -> dict[str, Any]:
    cfg = getattr(service, "config", None)
    embedding_enabled = _config_bool(cfg, "retrieval.embedding_enabled", False) or _config_bool(
        cfg, "embedding.enabled", False
    )
    embedding_provider = (
        _config_str(cfg, "retrieval.embedding_provider_id", "")
        or _config_str(cfg, "embedding.provider_id", "")
        or _config_str(cfg, "embedding.api_base", "")
    )
    raw_retrieval_mode = _config_str(cfg, "retrieval.mode", "").lower()
    rerank_provider = _config_str(cfg, "retrieval.rerank_provider_id", "")
    if raw_retrieval_mode in {"basic", "auto", "rerank"}:
        rerank_mode = raw_retrieval_mode
        rerank_enabled = raw_retrieval_mode in {"auto", "rerank"}
    else:
        legacy_rerank = _config_bool(cfg, "retrieval.rerank_enabled", False) or _config_bool(
            cfg, "rerank.enabled", False
        )
        rerank_enabled = legacy_rerank
        rerank_mode = "auto" if legacy_rerank else "basic"
    summary_enabled = _config_bool(cfg, "summary.enabled", True)
    store = getattr(service, "store", None)
    store_ready = getattr(store, "_conn", None) is not None
    return {
        "store_ready": store_ready,
        "embedding_enabled": embedding_enabled,
        "embedding_configured": bool(embedding_enabled and embedding_provider),
        "rerank_enabled": rerank_enabled,
        "rerank_mode": rerank_mode,
        "rerank_provider_configured": bool(rerank_provider),
        "summary_enabled": summary_enabled,
    }


def build_health_payload(
    service: Any,
    key: ExternalApiKey,
    *,
    remaining: int,
    cfg: ExternalApiConfig,
    plugin_name: str,
    memories_count: int | None = None,
) -> dict[str, Any]:
    """Assemble rich /external/v1/health payload with version, capabilities, and ACL bounds."""
    providers = _provider_health_snapshot(service)
    return {
        "ok": True,
        "status": "healthy" if providers["store_ready"] else "degraded",
        "plugin_name": plugin_name,
        "plugin_version": read_plugin_version(),
        "api_version": "v1",
        "loopback_only": not cfg.allow_remote,
        "capabilities": {
            "endpoints": list(EXTERNAL_API_ENDPOINTS),
            "mcp_http_endpoint": MCP_HTTP_ENDPOINT,
            "mcp_protocol_versions": ["2025-06-18", "2025-03-26", "2024-11-05"],
            "openapi_spec": "/external/v1/openapi.json",
            "recall_formats": ["structured", "prompt", "both"],
            "scopes_discovery": key.has_scope("read"),
            "context_pack": True,
            "timeline_read": key.has_scope("read"),
            "homomorphic_memory_get": True,
            "memory_update": key.has_scope("write"),
            "people_profiles": True,
            "core_memory_read": key.has_scope("read"),
            "core_memory_write": key.has_scope("write"),
            "remember_write": key.has_scope("write"),
            "near_duplicate_guard": True,
            "independent_write_rate_limit": True,
            "idempotent_writes": True,
            "sensitive_redaction": True,
        },
        "providers": providers,
        "key": key.to_public_dict(),
        "permissions": {
            "scopes": list(key.scopes),
            "can_read": key.has_scope("read"),
            "can_write": key.has_scope("write"),
            "allowed_scopes": list(key.allowed_scopes),
            "allowed_personas": list(key.allowed_personas),
            "allowed_user_ids": list(key.allowed_user_ids),
            "max_results_cap": key.max_results_cap,
            "rate_limit_rpm": key.rate_limit_rpm,
            "write_limit_rpm": key.write_limit_rpm,
        },
        "rate_limit": {
            "limit_rpm": key.rate_limit_rpm,
            "write_limit_rpm": key.write_limit_rpm,
            "remaining": remaining,
        },
        "rate_limit_remaining": remaining,
        "memories_count": memories_count,
    }


async def run_external_api_self_test(
    service: Any,
    api_store: ExternalApiStore,
    cfg: ExternalApiConfig,
    *,
    endpoint_path: str,
    listener_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run live local readiness & latency checks for the WebUI self-test button."""
    started = time.perf_counter()
    checks: list[dict[str, Any]] = []

    snap = dict(listener_snapshot or {})
    listener_state = clean_text(snap.get("listener_state"), 30) or ("running" if cfg.enabled else "disabled")
    listener_host = clean_text(snap.get("listener_host"), 120) or cfg.listen_host
    try:
        listener_port = int(snap.get("listener_port") if snap.get("listener_port") is not None else cfg.listen_port)
    except (TypeError, ValueError):
        listener_port = cfg.listen_port
    listener_url = clean_text(snap.get("listener_url"), 240) or format_external_api_base_url(listener_host, listener_port)
    mcp_http_url = clean_text(snap.get("mcp_http_url"), 240) or format_external_mcp_url(listener_host, listener_port)
    openapi_url = clean_text(snap.get("openapi_url"), 240) or format_external_openapi_url(listener_host, listener_port)
    listener_error = clean_text(snap.get("listener_error"), 300)

    checks.append(
        {
            "id": "feature_switch",
            "label": "接口总开关 (external_api.enabled)",
            "status": "ok" if cfg.enabled else "warn",
            "detail": (
                "已启用，外部客户端可凭有效 API Key 访问"
                if cfg.enabled
                else "当前关闭（默认安全模式），请到「外部记忆接口」配置中开启后生效"
            ),
        }
    )
    if listener_state == "running":
        listener_check_status = "ok"
        listener_check_detail = f"独立本机回环 HTTP 服务监听中：{listener_host}:{listener_port}（直连无需 AstrBot Dashboard JWT）"
    elif listener_state == "error":
        listener_check_status = "error"
        listener_check_detail = listener_error or f"独立回环服务启动失败（{listener_host}:{listener_port}）"
    else:
        listener_check_status = "warn"
        listener_check_detail = (
            f"当前未监听任何端口（计划监听 {listener_host}:{listener_port}，开启 external_api.enabled 后生效）"
        )
    checks.append(
        {
            "id": "loopback_listener",
            "label": "独立本机回环服务",
            "status": listener_check_status,
            "detail": listener_check_detail,
        }
    )
    checks.append(
        {
            "id": "network_policy",
            "label": "网络访问边界",
            "status": "ok" if not cfg.allow_remote else "warn",
            "detail": (
                "仅允许本机回环地址 (127.0.0.1 / ::1)，拒绝远程与代理伪造请求"
                if not cfg.allow_remote
                else "已开启允许远程访问，请确保外层反向代理具备 HTTPS 与防火墙保护"
            ),
        }
    )

    db_ready = False
    active_keys = 0
    total_keys = 0
    try:
        keys = await api_store.list_keys(include_revoked=True)
        db_ready = True
        total_keys = len(keys)
        active_keys = sum(1 for item in keys if item.get("status") == "active")
        checks.append(
            {
                "id": "key_store",
                "label": "密钥与审计数据表",
                "status": "ok" if active_keys > 0 else "warn",
                "detail": (
                    f"SQLite 外部接口表正常（有效 Key {active_keys} 个 / 共 {total_keys} 个）"
                    if active_keys > 0
                    else "数据表就绪，但尚未创建有效 API Key，请先点击「+ 创建 API Key」"
                ),
            }
        )
    except Exception as exc:
        checks.append(
            {
                "id": "key_store",
                "label": "密钥与审计数据表",
                "status": "error",
                "detail": f"外部密钥存储检测失败：{type(exc).__name__}",
            }
        )

    memories_count: int | None = None
    stats_fn = getattr(getattr(service, "store", None), "stats", None)
    if callable(stats_fn):
        try:
            stats_data = await stats_fn()
            if isinstance(stats_data, dict):
                memories_count = int(stats_data.get("memories", 0) or 0)
        except Exception:
            memories_count = None

    providers = _provider_health_snapshot(service)
    checks.append(
        {
            "id": "memory_store",
            "label": "记忆库与检索引擎",
            "status": "ok" if providers["store_ready"] else "error",
            "detail": (
                f"记忆库连接正常（当前记忆 {memories_count if memories_count is not None else '-'} 条 · "
                f"向量检索{'已开启' if providers['embedding_enabled'] else '使用关键词/词法召回'}）"
                if providers["store_ready"]
                else "记忆库 SQLite 连接不可用"
            ),
        }
    )

    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
    listener_ok = listener_state != "error"
    ready = bool(cfg.enabled and listener_ok and db_ready and providers["store_ready"] and active_keys > 0)
    if ready:
        summary = f"本机外部记忆接口就绪（{latency_ms}ms · {listener_url} · {active_keys} 个有效密钥）"
    elif not cfg.enabled:
        summary = f"后端连通正常（{latency_ms}ms），但 external_api.enabled 尚未开启"
    elif listener_state == "error":
        summary = f"独立监听启动失败（{latency_ms}ms）：{listener_error or '端口被占用或绑定地址受拒'}"
    elif active_keys == 0:
        summary = f"后端连通正常（{latency_ms}ms），创建一个 API Key 即可接入"
    else:
        summary = f"检测到异常项（{latency_ms}ms），请按下方提示排查"

    return {
        "ok": True,
        "ready": ready,
        "enabled": cfg.enabled,
        "loopback_only": not cfg.allow_remote,
        "listener_state": listener_state,
        "listener_host": listener_host,
        "listener_port": listener_port,
        "listener_url": listener_url,
        "mcp_http_url": mcp_http_url,
        "openapi_url": openapi_url,
        "listener_error": listener_error,
        "db_ready": db_ready,
        "active_keys": active_keys,
        "total_keys": total_keys,
        "memories_count": memories_count,
        "plugin_version": read_plugin_version(),
        "endpoint_path": endpoint_path,
        "endpoint_url": listener_url,
        "endpoints_count": len(EXTERNAL_API_ENDPOINTS),
        "providers": providers,
        "latency_ms": latency_ms,
        "summary": summary,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# Scoped ACL & Memory Projection Helpers
# ---------------------------------------------------------------------------

def _memory_owner_user_ids(memory: Any) -> set[str]:
    ids: set[str] = set()
    for ref in (getattr(memory, "object", None), getattr(memory, "subject", None)):
        if ref is None:
            continue
        kind = clean_text(getattr(ref, "kind", ""), 40).lower()
        ident = clean_text(getattr(ref, "id", ""), 120)
        if ident and kind in {"user", "person", ""}:
            ids.add(ident)
    session_id = clean_text(getattr(memory, "session_id", ""), 200)
    parsed_scope, parsed_target = parse_scope_from_session(session_id)
    if parsed_scope == "private" and parsed_target:
        ids.add(parsed_target)
    meta = getattr(memory, "metadata", None)
    if isinstance(meta, Mapping):
        for k in ("user_id", "target_user_id", "sender_id"):
            val = clean_text(meta.get(k), 120)
            if val:
                ids.add(val)
        if clean_text(meta.get("core_scope"), 24).lower() == "private":
            target_id = clean_text(meta.get("target_id"), 120)
            if target_id:
                ids.add(target_id)
    return ids


def _memory_persona_id(memory: Any) -> str:
    meta = getattr(memory, "metadata", None)
    if isinstance(meta, Mapping):
        return clean_text(meta.get("persona_id"), 120)
    return ""


def _memory_owner_bot_id(memory: Any) -> str:
    meta = getattr(memory, "metadata", None)
    if isinstance(meta, Mapping):
        bot_id = clean_text(meta.get("owner_bot_id"), 120)
        if bot_id:
            return bot_id
    return clean_text(getattr(memory, "owner_bot_id", ""), 120)


def _memory_timestamp(memory: Any) -> datetime | None:
    raw = clean_text(getattr(memory, "occurred_at", ""), 80) or clean_text(
        getattr(memory, "created_at", ""), 80
    )
    return _parse_iso_utc(raw) if raw else None


def is_memory_accessible_by_key(
    key: ExternalApiKey,
    mem: Any,
    *,
    req_scope: str = "",
    req_persona: str = "",
    req_user: str = "",
    req_group: str = "",
    req_bot: str = "",
) -> bool:
    """Fail-closed single-record ACL gate shared by recall, context, memory/get, and people."""
    if mem is None or is_memory_placeholder(mem):
        return False
    validity = clean_text(getattr(mem, "validity_status", "active"), 40).lower()
    if validity in {"expired", "superseded", "retracted", "deleted", "invalid"}:
        return False
    lifecycle = clean_text(getattr(mem, "lifecycle", ""), 40).lower()
    if lifecycle in {"archived", "expired", "deleted"}:
        return False
    review_status = clean_text(getattr(mem, "review_status", "auto"), 40).lower()
    if review_status in {"rejected", "quarantined", "pending"}:
        return False
    visibility = clean_text(getattr(mem, "visibility", ""), 40).lower()
    if visibility in FORBIDDEN_EXTERNAL_VISIBILITIES:
        return False
    sensitivity = clean_text(getattr(mem, "sensitivity", ""), 40).lower()
    if sensitivity in FORBIDDEN_EXTERNAL_SENSITIVITIES:
        return False

    mem_scope = clean_text(getattr(mem, "scope", ""), 40).lower()
    mem_session = clean_text(getattr(mem, "session_id", ""), 200).lower()
    if mem_scope in FORBIDDEN_EXTERNAL_SCOPES or mem_scope not in VALID_MEMORY_SCOPES:
        return False
    if mem_session.startswith(FORBIDDEN_EXTERNAL_SESSION_PREFIXES):
        return False

    allowed_scopes = set(key.allowed_scopes)
    if req_scope:
        allowed_scopes = {req_scope} if not allowed_scopes else (allowed_scopes & {req_scope})
    if allowed_scopes and mem_scope not in allowed_scopes:
        return False

    allowed_personas = set(key.allowed_personas)
    if req_persona:
        allowed_personas = {req_persona} if not allowed_personas else (allowed_personas & {req_persona})
    mem_persona = _memory_persona_id(mem)
    if allowed_personas and mem_persona not in allowed_personas:
        return False

    allowed_users = set(key.allowed_user_ids)
    if req_user:
        allowed_users = {req_user} if not allowed_users else (allowed_users & {req_user})
    if allowed_users:
        owners = _memory_owner_user_ids(mem)
        if not (owners & allowed_users):
            return False

    if req_group and clean_text(getattr(mem, "group_id", ""), 120) != req_group:
        return False
    if req_bot and _memory_owner_bot_id(mem) != req_bot:
        return False
    return True


def _resolve_scope_acl_bindings(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, str]]:
    """Shared read-path ACL binding validator for recall and context endpoints."""
    req_scope = clean_text(payload.get("scope"), 40).lower()
    req_persona = clean_text(payload.get("persona_id"), 120)
    req_user = clean_text(payload.get("user_id"), 120)
    req_group = clean_text(payload.get("group_id"), 120)
    req_session = clean_text(payload.get("session_id"), 200)
    req_bot = clean_text(payload.get("bot_id"), 120)
    req_platform = clean_text(payload.get("platform"), 80)

    if req_scope and req_scope not in VALID_MEMORY_SCOPES:
        return False, 422, "invalid_scope", "scope 仅支持 private 或 group", {}

    if req_session:
        parsed_scope, parsed_target = parse_scope_from_session(req_session)
        if parsed_scope in VALID_MEMORY_SCOPES:
            if req_scope and req_scope != parsed_scope:
                return False, 422, "scope_conflict", "scope 与 session_id 冲突", {}
            req_scope = req_scope or parsed_scope
        if parsed_scope == "private" and parsed_target:
            if req_user and req_user != parsed_target:
                return False, 422, "user_conflict", "user_id 与 session_id 冲突", {}
            req_user = req_user or parsed_target
        elif parsed_scope == "group" and parsed_target:
            if req_group and req_group != parsed_target:
                return False, 422, "group_conflict", "group_id 与 session_id 冲突", {}
            req_group = req_group or parsed_target

    if key.allowed_scopes:
        if req_scope and req_scope not in key.allowed_scopes:
            return False, 403, "forbidden_scope", f"该 API Key 不允许访问范围 {req_scope}", {}
        if not req_scope and len(key.allowed_scopes) == 1:
            req_scope = key.allowed_scopes[0]

    if key.allowed_personas:
        if req_persona and req_persona not in key.allowed_personas:
            return False, 403, "forbidden_persona", f"该 API Key 不允许访问人设 {req_persona}", {}
        if not req_persona and len(key.allowed_personas) == 1:
            req_persona = key.allowed_personas[0]

    if key.allowed_user_ids:
        if req_user and req_user not in key.allowed_user_ids:
            return False, 403, "forbidden_user", f"该 API Key 不允许访问用户 {req_user}", {}
        if not req_user and len(key.allowed_user_ids) == 1:
            req_user = key.allowed_user_ids[0]

    if req_scope == "private" and req_group:
        return False, 422, "scope_conflict", "private 范围不能指定 group_id", {}

    return (
        True,
        200,
        "ok",
        "",
        {
            "scope": req_scope,
            "persona_id": req_persona,
            "user_id": req_user,
            "group_id": req_group,
            "session_id": req_session,
            "bot_id": req_bot,
            "platform": req_platform,
        },
    )


def format_recall_prompt_block(results: list[dict[str, Any]]) -> str:
    """Format recalled memories as a compact, injection-ready XML prompt block."""
    if not results:
        return '<memory_recall count="0"></memory_recall>'
    lines = [f'<memory_recall count="{len(results)}">']
    for idx, item in enumerate(results, start=1):
        mtype = clean_text(item.get("memory_type"), 40) or "memory"
        ts = clean_text(item.get("occurred_at") or item.get("created_at"), 32)
        content = clean_text(item.get("content"), 400)
        prefix = f"{idx}. [{mtype}" + (f" | {ts[:10]}" if ts else "") + "] "
        lines.append(prefix + content)
    lines.append("</memory_recall>")
    return "\n".join(lines)


def resolve_recall_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, Any]]:
    """Validate recall request against key scopes, ACL bindings, filters, and max_results_cap."""
    if not key.has_scope("read"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}

    query = clean_text(payload.get("query"), 500)
    if not query:
        return False, 422, "missing_query", "query 不能为空", {}

    effective_cap = max(MIN_MAX_RESULTS_CAP, min(MAX_RECALL_TOP_K, key.max_results_cap))
    try:
        requested_k = int(payload.get("top_k", min(8, effective_cap)))
    except (TypeError, ValueError):
        requested_k = min(8, effective_cap)
    top_k = max(1, min(effective_cap, requested_k))

    acl_ok, status, code, message, bindings = _resolve_scope_acl_bindings(key, payload)
    if not acl_ok:
        return False, status, code, message, {}

    after_raw = clean_text(payload.get("after"), 80)
    before_raw = clean_text(payload.get("before"), 80)
    after_dt: datetime | None = None
    before_dt: datetime | None = None
    if after_raw:
        after_dt = _parse_iso_utc(after_raw)
        if after_dt is None:
            return False, 422, "invalid_time_range", "after 必须是有效的 ISO-8601 时间戳", {}
    if before_raw:
        before_dt = _parse_iso_utc(before_raw)
        if before_dt is None:
            return False, 422, "invalid_time_range", "before 必须是有效的 ISO-8601 时间戳", {}
    if after_dt is not None and before_dt is not None and after_dt > before_dt:
        return False, 422, "invalid_time_range", "after 不能晚于 before", {}

    memory_types = _normalize_string_list(payload.get("memory_types"), max_items=24, max_len=60, lower=True)
    include_evidence = _parse_bool_flag(payload.get("include_evidence"), False)

    min_score: float | None = None
    if payload.get("min_score") is not None and str(payload.get("min_score")).strip() != "":
        try:
            min_score = clamp_float(payload.get("min_score"), 0.0, 1.0, 0.0)
        except Exception:
            return False, 422, "invalid_min_score", "min_score 必须是 0.0 到 1.0 之间的数字", {}

    fmt = clean_text(payload.get("format"), 20).lower() or "structured"
    if fmt not in VALID_OUTPUT_FORMATS:
        return False, 422, "invalid_format", "format 仅支持 structured、prompt 或 both", {}

    return (
        True,
        200,
        "ok",
        "",
        {
            "query": query,
            "top_k": top_k,
            **bindings,
            "after": after_raw,
            "before": before_raw,
            "after_dt": after_dt,
            "before_dt": before_dt,
            "memory_types": memory_types,
            "include_evidence": include_evidence,
            "min_score": min_score,
            "format": fmt,
        },
    )


def filter_and_serialize_recall_results(
    key: ExternalApiKey,
    items: list[Any],
    params: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Defense-in-depth post-filter & redacted projection for external recall."""
    req_scope = clean_text(params.get("scope"), 40).lower()
    req_persona = clean_text(params.get("persona_id"), 120)
    req_user = clean_text(params.get("user_id"), 120)
    req_group = clean_text(params.get("group_id"), 120)
    req_bot = clean_text(params.get("bot_id"), 120)
    effective_cap = max(MIN_MAX_RESULTS_CAP, min(MAX_RECALL_TOP_K, key.max_results_cap))
    top_k = max(1, min(effective_cap, int(params.get("top_k", min(8, effective_cap)))))

    after_dt = params.get("after_dt")
    if after_dt is None and params.get("after"):
        after_dt = _parse_iso_utc(str(params.get("after")))
    before_dt = params.get("before_dt")
    if before_dt is None and params.get("before"):
        before_dt = _parse_iso_utc(str(params.get("before")))
    allowed_types = {
        clean_text(t, 60).lower()
        for t in (params.get("memory_types") or ())
        if clean_text(t, 60)
    }
    include_evidence = bool(params.get("include_evidence", False))
    min_score = params.get("min_score")

    serialized: list[dict[str, Any]] = []
    for item in items:
        mem = getattr(item, "memory", item)
        if not is_memory_accessible_by_key(
            key,
            mem,
            req_scope=req_scope,
            req_persona=req_persona,
            req_user=req_user,
            req_group=req_group,
            req_bot=req_bot,
        ):
            continue

        mem_type = clean_text(getattr(mem, "memory_type", ""), 60)
        if allowed_types and mem_type.lower() not in allowed_types:
            continue

        score = getattr(item, "score", None)
        numeric_score = float(score) if isinstance(score, (int, float)) else None
        if isinstance(min_score, (int, float)):
            if numeric_score is None or numeric_score < float(min_score):
                continue

        if after_dt is not None or before_dt is not None:
            mem_dt = _memory_timestamp(mem)
            if mem_dt is None:
                continue
            if after_dt is not None and mem_dt < after_dt:
                continue
            if before_dt is not None and mem_dt > before_dt:
                continue

        content = redact_sensitive_text(getattr(mem, "content", ""))
        tags = [
            clean_text(redact_sensitive_text(tag), 60)
            for tag in (getattr(mem, "tags", None) or ())
            if clean_text(tag, 60)
        ]
        reason = clean_text(getattr(item, "reason", ""), 200)
        entry: dict[str, Any] = {
            "id": clean_text(getattr(mem, "id", ""), 120),
            "memory_type": mem_type,
            "content": content,
            "scope": clean_text(getattr(mem, "scope", ""), 40).lower(),
            "visibility": clean_text(getattr(mem, "visibility", ""), 40).lower(),
            "persona_id": _memory_persona_id(mem),
            "importance": float(getattr(mem, "importance", 0.5) or 0.5),
            "confidence": float(getattr(mem, "confidence", 0.7) or 0.7),
            "durability": clean_text(getattr(mem, "durability", ""), 40),
            "tags": tags[:16],
            "occurred_at": clean_text(getattr(mem, "occurred_at", ""), 80),
            "created_at": clean_text(getattr(mem, "created_at", ""), 80),
            "score": round(numeric_score, 4) if numeric_score is not None else None,
            "reason": reason,
        }
        if include_evidence:
            entry["evidence"] = clean_text(
                redact_sensitive_text(getattr(mem, "evidence", "") or ""),
                500,
            )
        serialized.append(entry)
        if len(serialized) >= top_k:
            break
    return serialized


def resolve_remember_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
    *,
    header_idempotency_key: str = "",
) -> tuple[bool, int, str, str, dict[str, Any]]:
    """Validate remember write request against key scopes, ACL, idempotency, and redaction."""
    if not key.has_scope("write"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 write 权限", {}

    idem_key = clean_text(header_idempotency_key or payload.get("idempotency_key"), 128)
    if not idem_key or len(idem_key) < 4:
        return (
            False,
            422,
            "idempotency_key_required",
            "写入记忆必须提供 4–128 字符的 idempotency_key（请求体字段或 Idempotency-Key 头）",
            {},
        )

    raw_content = clean_text(payload.get("content"), 2000)
    if not raw_content:
        return False, 422, "missing_content", "content 不能为空", {}
    redacted_content = clean_text(redact_sensitive_text(raw_content), 2000)
    was_redacted = redacted_content != raw_content

    req_scope = clean_text(payload.get("scope"), 40).lower()
    req_persona = clean_text(payload.get("persona_id"), 120)
    req_user = clean_text(payload.get("user_id"), 120)
    req_group = clean_text(payload.get("group_id"), 120)
    req_session = clean_text(payload.get("session_id"), 200)
    req_bot = clean_text(payload.get("bot_id"), 120)
    req_platform = clean_text(payload.get("platform"), 80) or "external_api"
    req_user_name = clean_text(redact_sensitive_text(payload.get("user_name") or ""), 80)
    source_harness = clean_text(payload.get("source_harness"), 60).lower()

    if req_session:
        parsed_scope, parsed_target = parse_scope_from_session(req_session)
        if parsed_scope in VALID_MEMORY_SCOPES:
            if req_scope and req_scope != parsed_scope:
                return False, 422, "scope_conflict", "scope 与 session_id 冲突", {}
            req_scope = req_scope or parsed_scope
        if parsed_scope == "private" and parsed_target:
            if req_user and req_user != parsed_target:
                return False, 422, "user_conflict", "user_id 与 session_id 冲突", {}
            req_user = req_user or parsed_target
        elif parsed_scope == "group" and parsed_target:
            if req_group and req_group != parsed_target:
                return False, 422, "group_conflict", "group_id 与 session_id 冲突", {}
            req_group = req_group or parsed_target

    if not req_scope:
        if len(key.allowed_scopes) == 1:
            req_scope = key.allowed_scopes[0]
        elif req_group and not req_user:
            req_scope = "group"
        else:
            req_scope = "private"

    if req_scope not in VALID_MEMORY_SCOPES:
        return False, 422, "invalid_scope", "scope 仅支持 private 或 group", {}

    if key.allowed_scopes and req_scope not in key.allowed_scopes:
        return False, 403, "forbidden_scope", f"该 API Key 不允许写入范围 {req_scope}", {}

    if key.allowed_personas:
        if req_persona:
            if req_persona not in key.allowed_personas:
                return False, 403, "forbidden_persona", f"该 API Key 不允许写入人设 {req_persona}", {}
        elif len(key.allowed_personas) == 1:
            req_persona = key.allowed_personas[0]
        else:
            return False, 422, "persona_id_required", "多个人设白名单下写入必须显式指定 persona_id", {}

    if key.allowed_user_ids:
        if req_user:
            if req_user not in key.allowed_user_ids:
                return False, 403, "forbidden_user", f"该 API Key 不允许写入用户 {req_user}", {}
        elif len(key.allowed_user_ids) == 1:
            req_user = key.allowed_user_ids[0]
        else:
            return False, 422, "user_id_required", "多个用户白名单下写入必须显式指定 user_id", {}

    if req_scope == "private" and req_group:
        return False, 422, "scope_conflict", "private 范围写入不能指定 group_id", {}
    if req_scope == "group" and not req_group:
        return False, 422, "group_id_required", "group 范围写入必须指定 group_id", {}

    if not req_session:
        if req_scope == "private":
            req_session = f"{req_platform}:FriendMessage:{req_user or 'external'}"
        else:
            req_session = f"{req_platform}:GroupMessage:{req_group}"

    memory_type = clean_text(payload.get("memory_type"), 40).lower() or "explicit_memory"
    if memory_type not in ALLOWED_EXTERNAL_MEMORY_TYPES:
        memory_type = "explicit_memory"

    durability = clean_text(payload.get("durability"), 30).lower() or "normal"
    if durability not in VALID_REMEMBER_DURABILITIES:
        durability = "normal"

    importance = clamp_float(payload.get("importance"), 0.1, 0.9, 0.65)
    confidence = clamp_float(payload.get("confidence"), 0.3, 1.0, 0.8)

    raw_tags = _normalize_string_list(payload.get("tags"), max_items=12, max_len=40)
    tags = [clean_text(redact_sensitive_text(t), 40) for t in raw_tags]
    for base_tag in ("external_api", memory_type, req_scope):
        if base_tag not in tags:
            tags.append(base_tag)
    if source_harness:
        harness_tag = clean_text(f"harness:{source_harness}", 40)
        if harness_tag and harness_tag not in tags:
            tags.append(harness_tag)

    raw_meta = payload.get("metadata")
    extra_meta: dict[str, Any] = {}
    if isinstance(raw_meta, Mapping):
        redacted_meta = redact_sensitive_value(dict(raw_meta))
        if redacted_meta != dict(raw_meta):
            was_redacted = True
        for k, v in redacted_meta.items():
            key_name = clean_text(k, 60)
            if key_name and key_name.lower() not in FORBIDDEN_EXTERNAL_METADATA_KEYS:
                extra_meta[key_name] = v

    canonical_req = {
        "content": redacted_content,
        "memory_type": memory_type,
        "scope": req_scope,
        "user_id": req_user,
        "group_id": req_group,
        "persona_id": req_persona,
        "durability": durability,
        "importance": round(importance, 3),
        "source_harness": source_harness,
        "tags": sorted(tags),
    }
    request_hash = hashlib.sha256(json_dumps(canonical_req).encode("utf-8")).hexdigest()
    allow_duplicate = _parse_bool_flag(payload.get("allow_duplicate"), False)

    return (
        True,
        200,
        "ok",
        "",
        {
            "idempotency_key": idem_key,
            "request_hash": request_hash,
            "content": redacted_content,
            "redacted": was_redacted,
            "allow_duplicate": allow_duplicate,
            "memory_type": memory_type,
            "scope": req_scope,
            "user_id": req_user,
            "user_name": req_user_name,
            "group_id": req_group,
            "session_id": req_session,
            "persona_id": req_persona,
            "bot_id": req_bot,
            "platform": req_platform,
            "source_harness": source_harness,
            "durability": durability,
            "importance": importance,
            "confidence": confidence,
            "tags": tags[:16],
            "metadata": extra_meta,
        },
    )


async def execute_external_recall(
    service: Any,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Run scoped recall via MemoryService with defense-in-depth ACL filtering."""
    query = str(params["query"])
    top_k = int(params["top_k"])
    req_scope = str(params.get("scope") or "")
    req_user = str(params.get("user_id") or "")
    req_group = str(params.get("group_id") or "")
    req_session = str(params.get("session_id") or "")
    req_persona = str(params.get("persona_id") or "")
    req_bot = str(params.get("bot_id") or "")
    req_platform = str(params.get("platform") or "")
    fmt = str(params.get("format") or "structured")

    normalized = normalize_session_context_fields(
        session_id=req_session,
        scope=req_scope or "unknown",
        platform=req_platform,
        user_id=req_user,
        group_id=req_group,
    )
    fetch_k = min(MAX_RECALL_TOP_K, max(top_k * 4, top_k + 16))

    ctx = SessionContext(
        session_id=normalized["session_id"],
        scope=normalized["scope"],
        platform=normalized["platform"],
        user_id=normalized["user_id"],
        group_id=normalized["group_id"],
        bot_id=req_bot,
        persona_id=req_persona,
        message_text=query,
    )

    search_fn = getattr(service, "search_with_diagnostics", None)
    if callable(search_fn):
        raw_results, _blocked = await search_fn(
            query,
            ctx,
            fetch_k,
            admin_read_all=True,
        )
    else:
        plain_search = getattr(service, "search", None)
        raw_results = await plain_search(query, ctx, fetch_k) if callable(plain_search) else []

    filtered = filter_and_serialize_recall_results(key, list(raw_results or []), params)
    out: dict[str, Any] = {
        "ok": True,
        "format": fmt,
        "count": len(filtered),
        "key_prefix": key.key_prefix,
        "applied_filters": {
            "scope": req_scope or (list(key.allowed_scopes) if key.allowed_scopes else "any"),
            "persona_id": req_persona or (list(key.allowed_personas) if key.allowed_personas else "any"),
            "user_id": req_user or (list(key.allowed_user_ids) if key.allowed_user_ids else "any"),
            "top_k": top_k,
            "after": str(params.get("after") or ""),
            "before": str(params.get("before") or ""),
            "memory_types": list(params.get("memory_types") or ()),
            "min_score": params.get("min_score"),
            "include_evidence": bool(params.get("include_evidence", False)),
        },
    }
    if fmt in {"structured", "both"}:
        out["results"] = filtered
    if fmt in {"prompt", "both"}:
        out["prompt_block"] = format_recall_prompt_block(filtered)
    return out


def _normalize_dedup_text(text: Any) -> str:
    """Normalize text for exact/near-duplicate write suppression (case, whitespace & punctuation insensitive)."""
    cleaned = clean_text(text, 2000).casefold()
    if not cleaned:
        return ""
    return _DEDUP_STRIP_RE.sub("", cleaned)


async def _find_near_duplicate_memory(
    service: Any,
    key: ExternalApiKey,
    *,
    content: str,
    scope: str,
    persona_id: str,
    user_id: str,
    group_id: str,
    bot_id: str,
) -> Any | None:
    norm_target = _normalize_dedup_text(content)
    if not norm_target:
        return None
    list_mem_fn = getattr(getattr(service, "store", None), "list_memories", None)
    if not callable(list_mem_fn):
        return None
    try:
        candidates = await list_mem_fn(
            limit=120,
            include_pending=False,
            scope=scope,
            entity_id=user_id if scope == "private" else "",
            group_id=group_id if scope == "group" else "",
            owner_bot_id=bot_id,
        )
    except Exception:
        return None
    for mem in candidates or ():
        if clean_text(getattr(mem, "memory_type", ""), 40).lower() == "core_memory":
            continue
        if not is_memory_accessible_by_key(
            key,
            mem,
            req_scope=scope,
            req_persona=persona_id,
            req_user=user_id if scope == "private" else "",
            req_group=group_id if scope == "group" else "",
            req_bot=bot_id,
        ):
            continue
        # Ensure exact persona & scope match so different personas/scopes don't suppress each other.
        if _memory_persona_id(mem) != persona_id:
            continue
        if scope == "private" and user_id and user_id not in _memory_owner_user_ids(mem):
            continue
        if scope == "group" and group_id and clean_text(getattr(mem, "group_id", ""), 120) != group_id:
            continue
        if _normalize_dedup_text(getattr(mem, "content", "")) == norm_target:
            return mem
    return None


def _schedule_post_write_hooks(service: Any, memory_id: str, record: Any) -> None:
    """Trigger non-blocking embedding, optional graph/index hook, and cache invalidation."""
    for hook_name in ("_schedule_memory_embedding", "_schedule_graph_sync", "on_external_memory_written"):
        hook = getattr(service, hook_name, None)
        if callable(hook):
            try:
                hook(memory_id, record)
            except Exception:
                pass
    invalidator = getattr(service, "invalidate_retrieval_cache", None)
    if callable(invalidator):
        try:
            invalidator()
        except Exception:
            pass


async def execute_external_remember(
    service: Any,
    api_store: ExternalApiStore,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Persist a redacted, near-duplicate-guarded, idempotent memory record from an authorized key."""
    idem_key = str(params["idempotency_key"])
    req_hash = str(params["request_hash"])

    status, cached = await api_store.check_idempotency(
        key_id=key.id,
        idempotency_key=idem_key,
        request_hash=req_hash,
    )
    if status == "conflict":
        return 409, {
            "ok": False,
            "success": False,
            "code": "idempotency_conflict",
            "error": {
                "code": "idempotency_conflict",
                "message": "相同的 idempotency_key 已用于不同内容的写入请求",
            },
            "message": "相同的 idempotency_key 已用于不同内容的写入请求",
        }
    if status == "replay" and cached is not None:
        replayed = dict(cached)
        replayed["replayed"] = True
        replayed["deduplicated"] = True
        return 200, replayed

    scope = str(params["scope"])
    visibility = "private_pair" if scope == "private" else "group_public"
    content = str(params["content"])
    memory_type = str(params["memory_type"])
    user_id = str(params["user_id"])
    group_id = str(params["group_id"])
    session_id = str(params["session_id"])
    persona_id = str(params["persona_id"])
    bot_id = str(params["bot_id"])
    platform = str(params["platform"])
    source_harness = str(params.get("source_harness") or "")

    if not params.get("allow_duplicate", False):
        existing_dup = await _find_near_duplicate_memory(
            service,
            key,
            content=content,
            scope=scope,
            persona_id=persona_id,
            user_id=user_id,
            group_id=group_id,
            bot_id=bot_id,
        )
        if existing_dup is not None:
            dup_id = clean_text(getattr(existing_dup, "id", ""), 120)
            dup_payload = {
                "ok": True,
                "memory_id": dup_id,
                "duplicate_of": dup_id,
                "replayed": False,
                "deduplicated": True,
                "redacted": bool(params["redacted"]),
                "scope": scope,
                "visibility": clean_text(getattr(existing_dup, "visibility", ""), 40) or visibility,
                "durability": clean_text(getattr(existing_dup, "durability", ""), 40) or str(params["durability"]),
                "review_status": clean_text(getattr(existing_dup, "review_status", ""), 40) or "auto",
                "source_harness": source_harness,
                "key_prefix": key.key_prefix,
            }
            await api_store.save_idempotency(
                key_id=key.id,
                idempotency_key=idem_key,
                request_hash=req_hash,
                memory_id=dup_id,
                response_payload=dup_payload,
            )
            return 200, dup_payload

    record_id = f"ext_{stable_fingerprint(key.id, idem_key, session_id, content)[:20]}"
    metadata: dict[str, Any] = {
        **dict(params.get("metadata") or {}),
        "external_api_key_prefix": key.key_prefix,
        "idempotency_key": idem_key,
    }
    if source_harness:
        metadata["source_harness"] = source_harness
    if persona_id:
        metadata["persona_id"] = persona_id
    if bot_id:
        metadata["owner_bot_id"] = bot_id
    if user_id:
        metadata["user_id"] = user_id

    record = MemoryRecord(
        id=record_id,
        memory_type=memory_type,
        subject=EntityRef.bot_self(bot_id=bot_id or "external_api"),
        object=EntityRef(
            kind="user" if scope == "private" else "group",
            id=user_id if scope == "private" else group_id,
            name=str(params.get("user_name") or ""),
            role="conversation_partner" if scope == "private" else "group",
        ),
        scope=scope,
        session_id=session_id,
        platform=platform,
        group_id=group_id,
        visibility=visibility,
        sensitivity="private" if scope == "private" else "public",
        sayability="indirect",
        reality_level="external_api_assertion",
        content=content,
        evidence="",
        confidence=float(params["confidence"]),
        importance=float(params["importance"]),
        review_status="auto",
        tags=list(params["tags"]),
        durability=str(params["durability"]),
        validity_status="active",
        lifecycle="stable_memory",
        source_plugin="external_api",
        metadata=metadata,
    )

    memory_id = await service.store.insert_memory(record)
    _schedule_post_write_hooks(service, memory_id, record)

    response_payload = {
        "ok": True,
        "memory_id": memory_id,
        "replayed": False,
        "deduplicated": False,
        "redacted": bool(params["redacted"]),
        "scope": scope,
        "visibility": visibility,
        "durability": record.durability,
        "review_status": record.review_status,
        "source_harness": source_harness,
        "key_prefix": key.key_prefix,
    }
    await api_store.save_idempotency(
        key_id=key.id,
        idempotency_key=idem_key,
        request_hash=req_hash,
        memory_id=memory_id,
        response_payload=response_payload,
    )
    return 200, response_payload


# ---------------------------------------------------------------------------
# Endpoint 4: POST /external/v1/memory/get (Homomorphic Fail-Closed ACL)
# ---------------------------------------------------------------------------

def resolve_memory_get_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, Any]]:
    if not key.has_scope("read"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}
    memory_id = clean_text(payload.get("memory_id") or payload.get("id"), 120)
    if not memory_id:
        return False, 422, "missing_memory_id", "memory_id 不能为空", {}
    include_evidence = _parse_bool_flag(payload.get("include_evidence"), True)
    try:
        evidence_limit = max(1, min(20, int(payload.get("evidence_limit", 5))))
    except (TypeError, ValueError):
        evidence_limit = 5
    return (
        True,
        200,
        "ok",
        "",
        {
            "memory_id": memory_id,
            "include_evidence": include_evidence,
            "evidence_limit": evidence_limit,
        },
    )


async def execute_external_memory_get(
    service: Any,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Fetch full memory detail + redacted verbatim timeline evidence with homomorphic 404 ACL."""
    memory_id = str(params["memory_id"])
    include_evidence = bool(params.get("include_evidence", True))
    evidence_limit = int(params.get("evidence_limit", 5))

    record = await service.store.get_memory(memory_id)
    if record is None or not is_memory_accessible_by_key(key, record):
        # Homomorphic fail-closed 404: missing, forbidden, secret, or out-of-scope
        # memories return the exact same response without leaking existence.
        return 404, {
            "ok": False,
            "success": False,
            "code": "not_found",
            "error": {"code": "not_found", "message": "未找到指定记忆"},
            "message": "未找到指定记忆",
        }

    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    safe_meta: dict[str, Any] = {}
    for k, v in redact_sensitive_value(dict(meta)).items():
        k_clean = clean_text(k, 60)
        if k_clean and k_clean not in {"external_api_key_prefix", "idempotency_key"}:
            safe_meta[k_clean] = v

    tags = [
        clean_text(redact_sensitive_text(tag), 60)
        for tag in (getattr(record, "tags", None) or ())
        if clean_text(tag, 60)
    ]

    timeline_excerpts: list[dict[str, Any]] = []
    if include_evidence and clean_text(getattr(record, "session_id", ""), 200):
        timeline_fn = getattr(service.store, "recent_timeline", None)
        if callable(timeline_fn):
            fetch_limit = min(60, max(evidence_limit * 4, evidence_limit))
            try:
                rows = await timeline_fn(
                    limit=fetch_limit,
                    scope=clean_text(record.scope, 40),
                    session_id=clean_text(record.session_id, 200),
                )
            except Exception:
                rows = []
            rec_scope = clean_text(getattr(record, "scope", ""), 40).lower()
            allowed_users = set(key.allowed_user_ids)
            allowed_personas = set(key.allowed_personas)
            for row in rows or ():
                if not isinstance(row, Mapping):
                    continue
                row_meta = row.get("metadata")
                if isinstance(row_meta, str):
                    row_meta = json_loads(row_meta, {})
                if not isinstance(row_meta, Mapping):
                    row_meta = {}
                if clean_text(row_meta.get("sensitivity"), 40).lower() in FORBIDDEN_EXTERNAL_SENSITIVITIES:
                    continue
                if clean_text(row_meta.get("visibility"), 40).lower() in FORBIDDEN_EXTERNAL_VISIBILITIES:
                    continue
                if allowed_personas:
                    row_persona = clean_text(row_meta.get("persona_id"), 120)
                    if row_persona and row_persona not in allowed_personas:
                        continue
                if allowed_users:
                    speaker_ids = {
                        clean_text(val, 120)
                        for val in (
                            row.get("subject_id"),
                            row_meta.get("sender_id"),
                            row_meta.get("user_id"),
                            row_meta.get("author_id"),
                        )
                        if clean_text(val, 120)
                    }
                    obj_id = clean_text(row.get("object_id"), 120)
                    row_role = clean_text(row.get("role") or row_meta.get("role") or row.get("event_type"), 40).lower()
                    if rec_scope == "group":
                        # In group sessions, a user-bound key may only see excerpts authored by
                        # (or directly addressed to, for bot replies) its allowed_user_ids.
                        is_bot_speaker = (not speaker_ids) or speaker_ids.issubset({"self", "bot", "assistant"}) or row_role in {"assistant", "bot", "bot_reply"}
                        if is_bot_speaker:
                            if obj_id not in allowed_users:
                                continue
                        elif not (speaker_ids & allowed_users):
                            continue
                    else:
                        participants = set(speaker_ids)
                        if obj_id:
                            participants.add(obj_id)
                        if not (participants & allowed_users):
                            continue
                row_content = clean_text(
                    redact_sensitive_text(row.get("content") or row.get("text") or ""),
                    400,
                )
                if not row_content:
                    continue
                timeline_excerpts.append(
                    {
                        "id": clean_text(row.get("id"), 120),
                        "event_type": clean_text(row.get("event_type"), 40),
                        "role": clean_text(
                            row.get("role") or row_meta.get("role") or row.get("event_type") or "",
                            40,
                        ),
                        "sender_name": clean_text(
                            redact_sensitive_text(
                                row.get("sender_name")
                                or row_meta.get("sender_name")
                                or row_meta.get("user_name")
                                or row.get("subject_id")
                                or ""
                            ),
                            80,
                        ),
                        "content": row_content,
                        "occurred_at": clean_text(row.get("occurred_at") or row.get("created_at"), 80),
                    }
                )
                if len(timeline_excerpts) >= evidence_limit:
                    break

    memory_detail = {
        "id": clean_text(record.id, 120),
        "memory_type": clean_text(record.memory_type, 60),
        "content": redact_sensitive_text(record.content),
        "evidence": clean_text(redact_sensitive_text(getattr(record, "evidence", "") or ""), 1000)
        if include_evidence
        else "",
        "scope": clean_text(record.scope, 40).lower(),
        "visibility": clean_text(record.visibility, 40).lower(),
        "persona_id": _memory_persona_id(record),
        "user_ids": sorted(_memory_owner_user_ids(record)),
        "group_id": clean_text(getattr(record, "group_id", ""), 120),
        "importance": float(getattr(record, "importance", 0.5) or 0.5),
        "confidence": float(getattr(record, "confidence", 0.7) or 0.7),
        "durability": clean_text(getattr(record, "durability", ""), 40),
        "lifecycle": clean_text(getattr(record, "lifecycle", ""), 40),
        "tags": tags[:16],
        "occurred_at": clean_text(getattr(record, "occurred_at", ""), 80),
        "created_at": clean_text(getattr(record, "created_at", ""), 80),
        "updated_at": clean_text(getattr(record, "updated_at", ""), 80),
        "source_plugin": clean_text(getattr(record, "source_plugin", ""), 80),
        "metadata": safe_meta,
    }
    return 200, {
        "ok": True,
        "memory": memory_detail,
        "timeline_excerpts": timeline_excerpts,
        "key_prefix": key.key_prefix,
    }


# ---------------------------------------------------------------------------
# Endpoint 5: POST /external/v1/people (Pre-Query ACL Filtered Profiles)
# ---------------------------------------------------------------------------

def resolve_people_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, Any]]:
    if not key.has_scope("read"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}

    query = clean_text(payload.get("query"), 200)
    req_scope = clean_text(payload.get("scope"), 40).lower()
    req_group = clean_text(payload.get("group_id"), 120)
    req_user = clean_text(payload.get("user_id"), 120)
    req_persona = clean_text(payload.get("persona_id"), 120)
    req_bot = clean_text(payload.get("bot_id"), 120)

    if req_scope and req_scope not in VALID_MEMORY_SCOPES:
        return False, 422, "invalid_scope", "scope 仅支持 private 或 group", {}

    if key.allowed_scopes:
        if req_scope and req_scope not in key.allowed_scopes:
            return False, 403, "forbidden_scope", f"该 API Key 不允许访问范围 {req_scope}", {}
        if not req_scope and len(key.allowed_scopes) == 1:
            req_scope = key.allowed_scopes[0]

    if req_scope == "private" and req_group:
        return False, 422, "scope_conflict", "private 范围不能指定 group_id", {}

    if key.allowed_user_ids:
        if req_user and req_user not in key.allowed_user_ids:
            return False, 403, "forbidden_user", f"该 API Key 不允许访问用户 {req_user}", {}
        if not req_user and len(key.allowed_user_ids) == 1:
            req_user = key.allowed_user_ids[0]

    if key.allowed_personas:
        if req_persona and req_persona not in key.allowed_personas:
            return False, 403, "forbidden_persona", f"该 API Key 不允许访问人设 {req_persona}", {}
        if not req_persona and len(key.allowed_personas) == 1:
            req_persona = key.allowed_personas[0]

    effective_cap = max(MIN_MAX_RESULTS_CAP, min(MAX_MAX_RESULTS_CAP, key.max_results_cap))
    try:
        limit = max(1, min(effective_cap, int(payload.get("limit", min(10, effective_cap)))))
    except (TypeError, ValueError):
        limit = min(10, effective_cap)

    include_assertions = _parse_bool_flag(payload.get("include_assertions"), True)
    try:
        assertions_limit = max(1, min(20, int(payload.get("assertions_limit", 6))))
    except (TypeError, ValueError):
        assertions_limit = 6

    return (
        True,
        200,
        "ok",
        "",
        {
            "query": query,
            "scope": req_scope,
            "group_id": req_group,
            "user_id": req_user,
            "persona_id": req_persona,
            "bot_id": req_bot,
            "limit": limit,
            "include_assertions": include_assertions,
            "assertions_limit": assertions_limit,
        },
    )


async def execute_external_people(
    service: Any,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Return pre-query ACL-filtered people profiles and active assertions."""
    query = str(params.get("query") or "")
    req_scope = clean_text(params.get("scope"), 40).lower()
    req_group = clean_text(params.get("group_id"), 120)
    req_user = str(params.get("user_id") or "")
    req_persona = str(params.get("persona_id") or "")
    req_bot = str(params.get("bot_id") or "")
    limit = int(params.get("limit") or 10)
    include_assertions = bool(params.get("include_assertions", True))
    assertions_limit = int(params.get("assertions_limit") or 6)

    # Pre-query user allowlist: narrow candidate users BEFORE fetching assertions.
    allowed_user_set: set[str] | None = None
    if req_user:
        allowed_user_set = {req_user}
    elif key.allowed_user_ids:
        allowed_user_set = set(key.allowed_user_ids)

    # Pull authorized memories first when persona/scope/group/user filtering is active so
    # persona & scope isolation holds strictly and newly-created users without person_weights still appear.
    list_mem_fn = getattr(service.store, "list_memories", None)
    authorized_by_user: dict[str, list[dict[str, Any]]] = {}
    discovered_names: dict[str, str] = {}
    effective_scope = req_scope or (key.allowed_scopes[0] if len(key.allowed_scopes) == 1 else "")
    if callable(list_mem_fn):
        try:
            mem_rows = await list_mem_fn(
                limit=300,
                include_pending=False,
                scope=effective_scope,
                group_id=req_group,
                entity_id=req_user,
                owner_bot_id=req_bot,
            )
        except Exception:
            mem_rows = []
        for mem in mem_rows or ():
            if not is_memory_accessible_by_key(
                key,
                mem,
                req_scope=req_scope,
                req_persona=req_persona,
                req_user=req_user,
                req_group=req_group,
                req_bot=req_bot,
            ):
                continue
            if clean_text(getattr(mem, "memory_type", ""), 40).lower() == "core_memory":
                continue
            owners = _memory_owner_user_ids(mem)
            if allowed_user_set is not None:
                owners = owners & allowed_user_set
            if not owners:
                continue
            for ref in (getattr(mem, "subject", None), getattr(mem, "object", None)):
                if ref is not None and clean_text(getattr(ref, "id", ""), 120) in owners:
                    rname = clean_text(redact_sensitive_text(getattr(ref, "name", "") or ""), 80)
                    if rname:
                        discovered_names.setdefault(clean_text(ref.id, 120), rname)
            assertion_item = {
                "id": clean_text(getattr(mem, "id", ""), 120),
                "memory_type": clean_text(getattr(mem, "memory_type", ""), 60),
                "content": redact_sensitive_text(getattr(mem, "content", "")),
                "importance": float(getattr(mem, "importance", 0.5) or 0.5),
                "confidence": float(getattr(mem, "confidence", 0.7) or 0.7),
                "occurred_at": clean_text(getattr(mem, "occurred_at", "") or getattr(mem, "created_at", ""), 80),
            }
            for uid in owners:
                authorized_by_user.setdefault(uid, []).append(assertion_item)

    cards_by_user: dict[str, dict[str, Any]] = {}
    list_cards_fn = getattr(service.store, "list_person_cards", None)
    if callable(list_cards_fn):
        try:
            card_resp = await list_cards_fn(
                bot_id=req_bot,
                query=query if allowed_user_set is None else "",
                limit=max(limit * 4, 60),
                offset=0,
            )
            raw_cards = card_resp.get("items") if isinstance(card_resp, Mapping) else []
        except Exception:
            raw_cards = []
        for card in raw_cards or ():
            if not isinstance(card, Mapping):
                continue
            uid = clean_text(card.get("user_id"), 120)
            if not uid:
                continue
            # Pre-query / strict ACL check on user ID.
            if allowed_user_set is not None and uid not in allowed_user_set:
                continue
            cards_by_user[uid] = dict(card)

    candidate_uids: list[str] = []
    if allowed_user_set is not None:
        for uid in sorted(allowed_user_set):
            if uid in cards_by_user or uid in authorized_by_user:
                candidate_uids.append(uid)
    else:
        seen: set[str] = set()
        for uid in list(cards_by_user.keys()) + list(authorized_by_user.keys()):
            if uid not in seen:
                seen.add(uid)
                candidate_uids.append(uid)

    needle = query.casefold()
    people_items: list[dict[str, Any]] = []
    persona_restricted = bool(key.allowed_personas or req_persona)
    scope_restricted = bool(key.allowed_scopes or req_scope or req_group)

    for uid in candidate_uids:
        card = cards_by_user.get(uid, {})
        assertions = authorized_by_user.get(uid, [])
        # When persona or scope ACL is set, only surface people who actually have
        # at least one authorized memory under those bindings (unless explicitly allowed by user_id + card).
        if (persona_restricted or scope_restricted) and not assertions:
            continue

        display_name = clean_text(
            redact_sensitive_text(card.get("display_name") or discovered_names.get(uid) or uid),
            80,
        )
        address = clean_text(redact_sensitive_text(card.get("address") or ""), 80)
        relation_label = clean_text(redact_sensitive_text(card.get("relation_label") or ""), 80)
        relation_note = clean_text(redact_sensitive_text(card.get("relation_note") or ""), 200)
        aliases = [
            clean_text(redact_sensitive_text(alias), 40)
            for alias in (card.get("aliases") or ())
            if clean_text(alias, 40)
        ]

        if needle:
            haystack = " ".join(
                part.casefold()
                for part in (
                    uid,
                    display_name,
                    address,
                    relation_label,
                    relation_note,
                    " ".join(aliases),
                    " ".join(a["content"] for a in assertions[:assertions_limit]),
                )
                if part
            )
            if needle not in haystack:
                continue

        # Sort assertions: profile/preference/fact first, then importance desc.
        def _assertion_rank(item: dict[str, Any]) -> tuple[int, float]:
            mtype = str(item.get("memory_type") or "").lower()
            is_portrait = 1 if mtype in {"profile", "user_profile", "preference", "user_preference", "fact", "stable_fact", "user_fact"} else 0
            return (is_portrait, float(item.get("importance") or 0.0))

        ranked_assertions = sorted(assertions, key=_assertion_rank, reverse=True)
        entry: dict[str, Any] = {
            "user_id": uid,
            "display_name": display_name,
            "address": address,
            "relation_label": relation_label,
            "relation_note": relation_note,
            "aliases": aliases[:10],
            "weight": card.get("weight"),
            "band": clean_text(card.get("band"), 30),
            "memory_count": len(assertions) if (persona_restricted or scope_restricted) else int(card.get("memory_count") or len(assertions)),
            "last_seen": clean_text(card.get("last_seen"), 80),
        }
        if include_assertions:
            entry["assertions"] = ranked_assertions[:assertions_limit]
        people_items.append(entry)
        if len(people_items) >= limit:
            break

    return {
        "ok": True,
        "people": people_items,
        "count": len(people_items),
        "key_prefix": key.key_prefix,
        "applied_filters": {
            "query": query,
            "scope": req_scope or (list(key.allowed_scopes) if key.allowed_scopes else "any"),
            "group_id": req_group or "any",
            "user_id": req_user or (list(key.allowed_user_ids) if key.allowed_user_ids else "any"),
            "persona_id": req_persona or (list(key.allowed_personas) if key.allowed_personas else "any"),
            "limit": limit,
        },
    }


# ---------------------------------------------------------------------------
# Endpoint 6: POST /external/v1/core-memory (Read + Scoped Write Upsert)
# ---------------------------------------------------------------------------

def _serialize_core_memory_record(record: Any) -> dict[str, Any]:
    metadata = record.metadata if isinstance(record.metadata, Mapping) else {}
    owner_bot_id = clean_text(metadata.get("owner_bot_id") or getattr(record, "owner_bot_id", ""), 120)
    try:
        priority = max(0, min(100, int(metadata.get("core_priority", 50))))
    except (TypeError, ValueError):
        priority = 50
    try:
        revision = max(0, int(metadata.get("core_revision") or 0))
    except (TypeError, ValueError):
        revision = 0
    return {
        "id": clean_text(getattr(record, "id", ""), 120),
        "label": clean_text(redact_sensitive_text(metadata.get("core_label") or ""), 80),
        "content": redact_sensitive_text(getattr(record, "content", "")),
        "kind": clean_text(metadata.get("core_kind"), 32) or "fact",
        "scope": clean_text(metadata.get("core_scope"), 24).lower() or "global",
        "target_id": clean_text(metadata.get("target_id"), 160),
        "persona_id": clean_text(metadata.get("persona_id"), 120),
        "bot_id": "" if owner_bot_id == "self" else owner_bot_id,
        "priority": priority,
        "enabled": metadata.get("core_enabled", True) is True,
        "revision": revision,
        "valid_from": clean_text(getattr(record, "valid_from", ""), 80),
        "valid_to": clean_text(getattr(record, "valid_to", ""), 80),
        "updated_at": clean_text(getattr(record, "updated_at", "") or getattr(record, "created_at", ""), 80),
    }


def _is_core_block_accessible_by_key(
    key: ExternalApiKey,
    record: Any,
    *,
    req_scope: str = "",
    req_target_id: str = "",
    req_persona: str = "",
    enabled_only: bool = True,
    include_global: bool = False,
) -> bool:
    if record is None or is_memory_placeholder(record):
        return False
    sensitivity = clean_text(getattr(record, "sensitivity", ""), 40).lower()
    if sensitivity in FORBIDDEN_EXTERNAL_SENSITIVITIES:
        return False
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    if enabled_only and meta.get("core_enabled", True) is not True:
        return False
    core_scope = clean_text(meta.get("core_scope"), 24).lower() or "global"
    target_id = clean_text(meta.get("target_id"), 160)
    persona_id = clean_text(meta.get("persona_id"), 120)

    if core_scope == "global":
        if req_persona and persona_id and persona_id != req_persona:
            return False
        if key.allowed_personas and persona_id and persona_id not in key.allowed_personas:
            return False
        if req_scope and req_scope != "global" and not include_global:
            return False
        if req_target_id and not include_global:
            return False
        return True

    # Non-global core blocks MUST strictly match persona ACL (never bypass with empty persona_id).
    allowed_personas = set(key.allowed_personas)
    if req_persona:
        allowed_personas = {req_persona} if not allowed_personas else (allowed_personas & {req_persona})
    if allowed_personas and persona_id not in allowed_personas:
        return False

    if req_scope and core_scope != req_scope:
        return False
    if req_target_id and target_id != req_target_id:
        return False

    if core_scope == "private":
        if key.allowed_scopes and "private" not in key.allowed_scopes:
            return False
        if key.allowed_user_ids and target_id not in key.allowed_user_ids:
            return False
    elif core_scope == "group":
        if key.allowed_scopes and "group" not in key.allowed_scopes:
            return False
        if key.allowed_user_ids:
            # User-bound keys must not read group-level core blocks.
            return False
    return True


def resolve_core_memory_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
    *,
    header_idempotency_key: str = "",
) -> tuple[bool, int, str, str, dict[str, Any]]:
    action = clean_text(payload.get("action"), 20).lower() or "list"
    if action not in {"list", "upsert"}:
        return False, 422, "invalid_action", "action 仅支持 list 或 upsert", {}

    if action == "list":
        if not key.has_scope("read"):
            return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}
        req_scope = clean_text(payload.get("scope"), 24).lower()
        if req_scope and req_scope not in VALID_CORE_MEMORY_SCOPES:
            return False, 422, "invalid_scope", "scope 仅支持 global、private 或 group", {}
        if req_scope in VALID_MEMORY_SCOPES and key.allowed_scopes and req_scope not in key.allowed_scopes:
            return False, 403, "forbidden_scope", f"该 API Key 不允许访问范围 {req_scope}", {}
        req_target = clean_text(payload.get("target_id") or payload.get("user_id"), 160)
        if req_target and req_scope in {"", "private"} and key.allowed_user_ids and req_target not in key.allowed_user_ids:
            return False, 403, "forbidden_user", f"该 API Key 不允许访问用户 {req_target}", {}
        req_persona = clean_text(payload.get("persona_id"), 120)
        if req_persona and key.allowed_personas and req_persona not in key.allowed_personas:
            return False, 403, "forbidden_persona", f"该 API Key 不允许访问人设 {req_persona}", {}
        enabled_only = _parse_bool_flag(payload.get("enabled_only"), True)
        return (
            True,
            200,
            "ok",
            "",
            {
                "action": "list",
                "scope": req_scope,
                "target_id": req_target,
                "persona_id": req_persona,
                "enabled_only": enabled_only,
            },
        )

    # action == "upsert"
    if not key.has_scope("write"):
        return False, 403, "insufficient_scope", "写入核心记忆块需要 write 权限", {}

    raw_label = clean_text(payload.get("label"), 80)
    if not raw_label:
        return False, 422, "missing_label", "label 不能为空", {}
    raw_content = clean_text(payload.get("content"), 4000)
    if not raw_content:
        return False, 422, "missing_content", "content 不能为空", {}

    redacted_label = clean_text(redact_sensitive_text(raw_label), 80)
    redacted_content = clean_text(redact_sensitive_text(raw_content), 4000)
    was_redacted = (redacted_label != raw_label) or (redacted_content != raw_content)

    req_scope = clean_text(payload.get("scope"), 24).lower()
    if not req_scope:
        if key.allowed_scopes:
            req_scope = key.allowed_scopes[0]
        elif key.allowed_user_ids or clean_text(payload.get("target_id") or payload.get("user_id"), 160):
            req_scope = "private"
        else:
            req_scope = "global"
    if req_scope not in VALID_CORE_MEMORY_SCOPES:
        return False, 422, "invalid_scope", "scope 仅支持 global、private 或 group", {}

    # Scoped/user/persona-bound keys are NEVER allowed to mutate global core blocks.
    if req_scope == "global" and (key.allowed_scopes or key.allowed_user_ids or key.allowed_personas):
        return False, 403, "forbidden_scope", "受限 API Key 不允许写入 global 级核心记忆块", {}
    if req_scope in VALID_MEMORY_SCOPES and key.allowed_scopes and req_scope not in key.allowed_scopes:
        return False, 403, "forbidden_scope", f"该 API Key 不允许写入范围 {req_scope}", {}

    target_id = clean_text(payload.get("target_id") or payload.get("user_id") or payload.get("group_id"), 160)
    if req_scope == "private":
        if key.allowed_user_ids:
            if target_id:
                if target_id not in key.allowed_user_ids:
                    return False, 403, "forbidden_user", f"该 API Key 不允许写入用户 {target_id}", {}
            elif len(key.allowed_user_ids) == 1:
                target_id = key.allowed_user_ids[0]
            else:
                return False, 422, "missing_target_id", "多个用户白名单下必须指定 target_id", {}
        if not target_id:
            return False, 422, "missing_target_id", "private 范围核心记忆块必须提供 target_id", {}
    elif req_scope == "group":
        if key.allowed_user_ids:
            return False, 403, "forbidden_scope", "限定用户的 API Key 不允许写入 group 核心记忆块", {}
        if not target_id:
            return False, 422, "missing_target_id", "group 范围核心记忆块必须提供 target_id", {}

    persona_id = clean_text(payload.get("persona_id"), 120)
    if key.allowed_personas:
        if persona_id:
            if persona_id not in key.allowed_personas:
                return False, 403, "forbidden_persona", f"该 API Key 不允许写入人设 {persona_id}", {}
        elif len(key.allowed_personas) == 1:
            persona_id = key.allowed_personas[0]
        else:
            return False, 422, "persona_id_required", "多个人设白名单下写入必须显式指定 persona_id", {}

    kind = clean_text(payload.get("kind"), 32).lower() or "fact"
    if kind not in VALID_CORE_MEMORY_KINDS:
        return False, 422, "invalid_kind", "kind 仅支持 rule、boundary、preference、profile、fact 或 state", {}

    try:
        priority = max(0, min(100, int(payload.get("priority", 50))))
    except (TypeError, ValueError):
        return False, 422, "invalid_priority", "priority 必须是 0 到 100 的整数", {}

    enabled = _parse_bool_flag(payload.get("enabled"), True)
    valid_from = clean_text(payload.get("valid_from"), 80)
    valid_to = clean_text(payload.get("valid_to") or payload.get("expires_at"), 80)
    idem_key = clean_text(header_idempotency_key or payload.get("idempotency_key"), 128)
    canonical = {
        "action": "core_upsert",
        "label": redacted_label,
        "content": redacted_content,
        "scope": req_scope,
        "target_id": target_id,
        "persona_id": persona_id,
        "kind": kind,
        "priority": priority,
        "enabled": enabled,
    }
    if valid_from:
        canonical["valid_from"] = valid_from
    if valid_to:
        canonical["valid_to"] = valid_to
    request_hash = hashlib.sha256(json_dumps(canonical).encode("utf-8")).hexdigest()

    return (
        True,
        200,
        "ok",
        "",
        {
            "action": "upsert",
            "id": clean_text(payload.get("id"), 120),
            "label": redacted_label,
            "content": redacted_content,
            "redacted": was_redacted,
            "scope": req_scope,
            "target_id": target_id,
            "target_name": clean_text(redact_sensitive_text(payload.get("target_name") or ""), 80),
            "persona_id": persona_id,
            "bot_id": clean_text(payload.get("bot_id"), 120),
            "kind": kind,
            "priority": priority,
            "enabled": enabled,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "expected_revision": payload.get("expected_revision"),
            "idempotency_key": idem_key,
            "request_hash": request_hash,
        },
    )


async def execute_external_core_memory(
    service: Any,
    api_store: ExternalApiStore,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Read or upsert authorized <core_memory> blocks."""
    action = str(params.get("action") or "list")
    if action == "list":
        records = await service.list_core_memory_blocks()
        blocks = [
            _serialize_core_memory_record(rec)
            for rec in (records or ())
            if _is_core_block_accessible_by_key(
                key,
                rec,
                req_scope=str(params.get("scope") or ""),
                req_target_id=str(params.get("target_id") or ""),
                req_persona=str(params.get("persona_id") or ""),
                enabled_only=bool(params.get("enabled_only", True)),
            )
        ]
        blocks.sort(key=lambda b: (-int(b.get("priority") or 0), str(b.get("label") or "")))
        return 200, {
            "ok": True,
            "action": "list",
            "blocks": blocks,
            "count": len(blocks),
            "key_prefix": key.key_prefix,
        }

    # action == "upsert"
    idem_key = str(params.get("idempotency_key") or "")
    req_hash = str(params.get("request_hash") or "")
    if idem_key:
        idem_status, cached = await api_store.check_idempotency(
            key_id=key.id,
            idempotency_key=f"core:{idem_key}",
            request_hash=req_hash,
        )
        if idem_status == "conflict":
            return 409, {
                "ok": False,
                "success": False,
                "code": "idempotency_conflict",
                "error": {
                    "code": "idempotency_conflict",
                    "message": "相同的 idempotency_key 已用于不同内容的核心记忆写入请求",
                },
                "message": "相同的 idempotency_key 已用于不同内容的核心记忆写入请求",
            }
        if idem_status == "replay" and cached is not None:
            replayed = dict(cached)
            replayed["replayed"] = True
            replayed["deduplicated"] = True
            return 200, replayed

    save_payload: dict[str, Any] = {
        "label": params["label"],
        "content": params["content"],
        "scope": params["scope"],
        "target_id": params["target_id"],
        "target_name": params.get("target_name", ""),
        "persona_id": params["persona_id"],
        "bot_id": params.get("bot_id", ""),
        "kind": params["kind"],
        "priority": params["priority"],
        "enabled": params["enabled"],
        "valid_from": params.get("valid_from", ""),
        "valid_to": params.get("valid_to", ""),
    }
    requested_id = clean_text(params.get("id"), 120)
    if requested_id:
        # Fail-closed IDOR protection: callers may ONLY update an existing core_memory
        # block that they own & are authorized to mutate; never overwrite global/other-user/
        # non-core records or pre-claim arbitrary caller-chosen IDs.
        existing = await service.store.get_memory(requested_id)
        is_scoped_key = bool(key.allowed_scopes or key.allowed_user_ids or key.allowed_personas)
        if existing is None:
            return 404, {
                "ok": False,
                "success": False,
                "code": "not_found",
                "error": {"code": "not_found", "message": "未找到指定核心记忆块"},
                "message": "未找到指定核心记忆块",
            }
        existing_meta = existing.metadata if isinstance(existing.metadata, Mapping) else {}
        existing_scope = clean_text(existing_meta.get("core_scope"), 24).lower() or "global"
        if (
            clean_text(getattr(existing, "memory_type", ""), 40).lower() != "core_memory"
            or (existing_scope == "global" and is_scoped_key)
            or not _is_core_block_accessible_by_key(key, existing, enabled_only=False)
        ):
            return 404, {
                "ok": False,
                "success": False,
                "code": "not_found",
                "error": {"code": "not_found", "message": "未找到指定核心记忆块"},
                "message": "未找到指定核心记忆块",
            }
        save_payload["id"] = requested_id

    if params.get("expected_revision") is not None:
        save_payload["expected_revision"] = params["expected_revision"]
    elif not requested_id:
        # True upsert semantics: if an authorized block with the same key already
        # exists and caller did not pin expected_revision, target it cleanly.
        list_core_fn = getattr(service, "list_core_memory_blocks", None)
        if callable(list_core_fn):
            try:
                try:
                    existing_records = await list_core_fn(include_expired=True)
                except TypeError:
                    existing_records = await list_core_fn()
            except Exception:
                existing_records = []
            target_bot = clean_text(params.get("bot_id"), 120) or "self"
            is_scoped_key = bool(key.allowed_scopes or key.allowed_user_ids or key.allowed_personas)
            for rec in existing_records or ():
                if not _is_core_block_accessible_by_key(key, rec, enabled_only=False):
                    continue
                meta = rec.metadata if isinstance(rec.metadata, Mapping) else {}
                rec_scope = clean_text(meta.get("core_scope"), 24).lower() or "global"
                if rec_scope == "global" and is_scoped_key:
                    continue
                if (
                    clean_text(meta.get("core_label"), 80).casefold() == str(params["label"]).casefold()
                    and rec_scope == str(params["scope"])
                    and clean_text(meta.get("target_id"), 160) == str(params["target_id"])
                    and clean_text(meta.get("persona_id"), 120) == str(params["persona_id"])
                    and (clean_text(meta.get("owner_bot_id"), 120) or "self") == target_bot
                ):
                    save_payload["id"] = clean_text(rec.id, 120)
                    try:
                        save_payload["expected_revision"] = max(0, int(meta.get("core_revision") or 0))
                    except (TypeError, ValueError):
                        save_payload["expected_revision"] = 0
                    break

    result = await service.save_core_memory_block(save_payload)
    if not result.get("ok"):
        code = clean_text(result.get("code"), 80) or "core_memory_save_failed"
        http_status = 409 if code in {"revision_conflict", "memory_type_conflict", "label_conflict"} else 422
        return http_status, {
            "ok": False,
            "success": False,
            "code": code,
            "error": {"code": code, "message": f"核心记忆块写入失败：{code}"},
            "message": f"核心记忆块写入失败：{code}",
        }

    saved_id = clean_text(result.get("id"), 120)
    saved_record = await service.store.get_memory(saved_id) if saved_id else None
    block_payload = (
        _serialize_core_memory_record(saved_record)
        if saved_record is not None
        else {
            "id": saved_id,
            "label": params["label"],
            "content": params["content"],
            "scope": params["scope"],
            "target_id": params["target_id"],
            "persona_id": params["persona_id"],
            "kind": params["kind"],
            "priority": params["priority"],
            "enabled": params["enabled"],
        }
    )
    response_payload = {
        "ok": True,
        "action": "upsert",
        "block": block_payload,
        "redacted": bool(params.get("redacted", False)),
        "replayed": False,
        "deduplicated": False,
        "key_prefix": key.key_prefix,
    }
    if idem_key:
        await api_store.save_idempotency(
            key_id=key.id,
            idempotency_key=f"core:{idem_key}",
            request_hash=req_hash,
            memory_id=saved_id,
            response_payload=response_payload,
        )
    return 200, response_payload


# ---------------------------------------------------------------------------
# Endpoint 7: POST /external/v1/context (Harness Turn-Start Context Pack)
# ---------------------------------------------------------------------------

def resolve_context_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, Any]]:
    if not key.has_scope("read"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}

    acl_ok, status, code, message, bindings = _resolve_scope_acl_bindings(key, payload)
    if not acl_ok:
        return False, status, code, message, {}

    query = clean_text(payload.get("query"), 500)
    try:
        max_chars = max(
            MIN_CONTEXT_MAX_CHARS,
            min(MAX_CONTEXT_MAX_CHARS, int(payload.get("max_chars", DEFAULT_CONTEXT_MAX_CHARS))),
        )
    except (TypeError, ValueError):
        max_chars = DEFAULT_CONTEXT_MAX_CHARS

    effective_cap = max(MIN_MAX_RESULTS_CAP, min(MAX_RECALL_TOP_K, key.max_results_cap))
    try:
        top_k = max(1, min(effective_cap, int(payload.get("top_k", min(8, effective_cap)))))
    except (TypeError, ValueError):
        top_k = min(8, effective_cap)

    fmt = clean_text(payload.get("format"), 20).lower() or "both"
    if fmt not in VALID_OUTPUT_FORMATS:
        return False, 422, "invalid_format", "format 仅支持 structured、prompt 或 both", {}

    return (
        True,
        200,
        "ok",
        "",
        {
            "query": query,
            "max_chars": max_chars,
            "top_k": top_k,
            "include_core_memory": _parse_bool_flag(payload.get("include_core_memory"), True),
            "include_people": _parse_bool_flag(payload.get("include_people"), True),
            "include_open_loops": _parse_bool_flag(payload.get("include_open_loops"), True),
            "format": fmt,
            **bindings,
        },
    )


def _render_context_prompt_pack(
    *,
    core_blocks: list[dict[str, Any]],
    people: list[dict[str, Any]],
    open_loops: list[dict[str, Any]],
    memories: list[dict[str, Any]],
    max_chars: int,
) -> tuple[str, dict[str, Any]]:
    """Build a strictly char-budgeted <memory_companion_context> prompt block."""
    open_tag = "<memory_companion_context>\n"
    close_tag = "\n</memory_companion_context>"
    overhead = len(open_tag) + len(close_tag)
    remaining = max(0, max_chars - overhead)
    sections: list[str] = []
    truncated = False

    def _try_append_section(tag: str, lines: list[str]) -> None:
        nonlocal remaining, truncated
        if not lines:
            return
        header = f"<{tag}>\n"
        footer = f"\n</{tag}>"
        sep = "\n" if sections else ""
        min_needed = len(sep) + len(header) + len(footer)
        if remaining <= min_needed + 8:
            truncated = True
            return
        avail = remaining - min_needed
        kept: list[str] = []
        used = 0
        for line in lines:
            piece = (("\n" if kept else "") + line)
            if used + len(piece) <= avail:
                kept.append(line)
                used += len(piece)
            else:
                # Truncate single long line if nothing kept yet so section isn't lost.
                if not kept and avail > 20:
                    kept.append(line[: avail - 1].rstrip() + "…")
                    used = len(kept[0])
                truncated = True
                break
        if kept:
            block = sep + header + "\n".join(kept) + footer
            sections.append(block)
            remaining -= len(block)

    if core_blocks:
        core_lines = [
            f"- [{b.get('kind', 'fact')}:{b.get('label', '')}] {clean_text(b.get('content'), 260)}"
            for b in core_blocks
        ]
        _try_append_section("core_memory", core_lines)

    if people:
        people_lines: list[str] = []
        for p in people:
            name = clean_text(p.get("display_name") or p.get("user_id"), 60)
            rel = clean_text(p.get("relation_label"), 40)
            head = f"- {name}" + (f" ({rel})" if rel else "")
            assertions = p.get("assertions") or []
            if assertions:
                brief = "；".join(clean_text(a.get("content"), 100) for a in assertions[:3])
                people_lines.append(f"{head}: {brief}")
            else:
                people_lines.append(head)
        _try_append_section("people_assertions", people_lines)

    if open_loops:
        loop_lines = [
            f"- {clean_text(loop.get('content'), 220)}"
            + (f" ({str(loop.get('occurred_at') or '')[:10]})" if loop.get("occurred_at") else "")
            for loop in open_loops
        ]
        _try_append_section("open_loops", loop_lines)

    if memories:
        mem_lines = [
            f"- [{clean_text(m.get('memory_type'), 30) or 'memory'}] {clean_text(m.get('content'), 240)}"
            for m in memories
        ]
        _try_append_section("recalled_memories", mem_lines)

    body = "".join(sections)
    prompt_block = f"{open_tag}{body}{close_tag}" if body else "<memory_companion_context></memory_companion_context>"
    if len(prompt_block) > max_chars:
        prompt_block = prompt_block[: max(0, max_chars - 1)] + "…"
        truncated = True
    return prompt_block, {
        "max_chars": max_chars,
        "used_chars": len(prompt_block),
        "truncated": truncated,
    }


def _query_open_loop_candidates_sync(
    store: Any,
    *,
    scope: str = "",
    group_id: str = "",
    limit: int = 120,
) -> list[Any] | None:
    """Dedicated SQLite query for unresolved open_loop/promise memories so recent chatter never crowds them out."""
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is None or lock is None:
        return None
    sql = [
        "SELECT * FROM memories WHERE COALESCE(validity_status, 'active') = 'active'",
        "AND COALESCE(lifecycle, '') NOT IN ('archived', 'expired', 'deleted')",
        "AND COALESCE(review_status, 'auto') NOT IN ('rejected', 'quarantined', 'pending')",
        "AND (",
        "  lower(COALESCE(lifecycle, '')) = 'open_loop'",
        "  OR lower(COALESCE(memory_type, '')) IN ('promise', 'promise_memory')",
        "  OR metadata LIKE '%open_loop_weight%'",
        "  OR metadata LIKE '%promise_weight%'",
        ")",
    ]
    args: list[Any] = []
    if scope:
        sql.append("AND lower(COALESCE(scope, '')) = ?")
        args.append(scope.lower())
    if group_id:
        sql.append("AND group_id = ?")
        args.append(group_id)
    sql.append("ORDER BY importance DESC, COALESCE(NULLIF(occurred_at, ''), created_at) DESC LIMIT ?")
    args.append(max(1, min(300, int(limit or 120))))
    with lock:
        rows = conn.execute(" ".join(sql), tuple(args)).fetchall()
    return [MemoryRecord.from_row(row) for row in rows]


async def execute_external_context(
    service: Any,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble a single low-latency budgeted turn-start context pack for AI harnesses."""
    started = time.perf_counter()
    query = str(params.get("query") or "")
    max_chars = int(params.get("max_chars") or DEFAULT_CONTEXT_MAX_CHARS)
    top_k = int(params.get("top_k") or 8)
    req_scope = str(params.get("scope") or "")
    req_user = str(params.get("user_id") or "")
    req_group = str(params.get("group_id") or "")
    req_persona = str(params.get("persona_id") or "")
    req_bot = str(params.get("bot_id") or "")
    fmt = str(params.get("format") or "both")

    core_blocks: list[dict[str, Any]] = []
    if params.get("include_core_memory", True):
        list_core_fn = getattr(service, "list_core_memory_blocks", None)
        if callable(list_core_fn):
            try:
                records = await list_core_fn()
            except Exception:
                records = []
            core_blocks = [
                _serialize_core_memory_record(rec)
                for rec in (records or ())
                if _is_core_block_accessible_by_key(
                    key,
                    rec,
                    req_scope=req_scope if req_scope in VALID_MEMORY_SCOPES else "",
                    req_target_id=req_user or req_group,
                    req_persona=req_persona,
                    enabled_only=True,
                    include_global=True,
                )
            ]
            core_blocks.sort(key=lambda b: (-int(b.get("priority") or 0), str(b.get("label") or "")))
            core_blocks = core_blocks[:12]

    people: list[dict[str, Any]] = []
    if params.get("include_people", True):
        people_res = await execute_external_people(
            service,
            key,
            {
                "query": "",
                "scope": req_scope,
                "group_id": req_group,
                "user_id": req_user,
                "persona_id": req_persona,
                "bot_id": req_bot,
                "limit": min(5, key.max_results_cap),
                "include_assertions": True,
                "assertions_limit": 4,
            },
        )
        people = list(people_res.get("people") or [])

    open_loops: list[dict[str, Any]] = []
    if params.get("include_open_loops", True):
        candidate_loops: list[Any] = []
        try:
            direct_loops = await _run_store_sync(
                service.store,
                _query_open_loop_candidates_sync,
                service.store,
                scope=req_scope,
                group_id=req_group,
                limit=120,
            )
        except Exception:
            direct_loops = None
        if direct_loops is not None:
            candidate_loops = direct_loops
        else:
            list_mem_fn = getattr(service.store, "list_memories", None)
            if callable(list_mem_fn):
                try:
                    candidate_loops = list(
                        await list_mem_fn(
                            limit=200,
                            include_pending=False,
                            scope=req_scope,
                            entity_id=req_user,
                            group_id=req_group,
                            owner_bot_id=req_bot,
                        )
                        or []
                    )
                except Exception:
                    candidate_loops = []
        for mem in candidate_loops or ():
            if not is_memory_accessible_by_key(
                key,
                mem,
                req_scope=req_scope,
                req_persona=req_persona,
                req_user=req_user,
                req_group=req_group,
                req_bot=req_bot,
            ):
                continue
            meta = mem.metadata if isinstance(mem.metadata, Mapping) else {}
            if meta.get("resolved_at"):
                continue
            is_loop = (
                clean_text(getattr(mem, "lifecycle", ""), 40).lower() == "open_loop"
                or clean_text(getattr(mem, "memory_type", ""), 40).lower() in {"promise", "promise_memory"}
                or float(meta.get("open_loop_weight") or 0.0) >= 0.30
                or float(meta.get("promise_weight") or 0.0) >= 0.30
            )
            if not is_loop:
                continue
            open_loops.append(
                {
                    "id": clean_text(mem.id, 120),
                    "memory_type": clean_text(mem.memory_type, 60),
                    "content": redact_sensitive_text(mem.content),
                    "occurred_at": clean_text(mem.occurred_at or mem.created_at, 80),
                    "importance": float(getattr(mem, "importance", 0.5) or 0.5),
                }
            )
            if len(open_loops) >= 6:
                break

    memories: list[dict[str, Any]] = []
    if query:
        recall_out = await execute_external_recall(
            service,
            key,
            {
                **params,
                "format": "structured",
            },
        )
        memories = list(recall_out.get("results") or [])
    else:
        list_mem_fn = getattr(service.store, "list_memories", None)
        if callable(list_mem_fn):
            try:
                recent_rows = await list_mem_fn(
                    limit=max(top_k * 4, 32),
                    include_pending=False,
                    scope=req_scope,
                    entity_id=req_user,
                    group_id=req_group,
                    owner_bot_id=req_bot,
                )
            except Exception:
                recent_rows = []
            # Rank recent authorized memories by importance then recency.
            sorted_rows = sorted(
                list(recent_rows or []),
                key=lambda r: (
                    float(getattr(r, "importance", 0.5) or 0.5),
                    clean_text(getattr(r, "occurred_at", "") or getattr(r, "created_at", ""), 40),
                ),
                reverse=True,
            )
            memories = filter_and_serialize_recall_results(key, sorted_rows, params)

    prompt_block, budget = _render_context_prompt_pack(
        core_blocks=core_blocks,
        people=people,
        open_loops=open_loops,
        memories=memories,
        max_chars=max_chars,
    )
    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)

    out: dict[str, Any] = {
        "ok": True,
        "format": fmt,
        "budget": budget,
        "counts": {
            "core_memory": len(core_blocks),
            "people": len(people),
            "open_loops": len(open_loops),
            "memories": len(memories),
        },
        "latency_ms": latency_ms,
        "key_prefix": key.key_prefix,
    }
    if fmt in {"structured", "both"}:
        out["core_memory"] = core_blocks
        out["people"] = people
        out["open_loops"] = open_loops
        out["memories"] = memories
    if fmt in {"prompt", "both"}:
        out["prompt_block"] = prompt_block
    return out


# ---------------------------------------------------------------------------
# Endpoint 8b: GET /ext/memory/summary (Read-Only Scoped Companion Summary)
# ---------------------------------------------------------------------------

def _image_asset_owner_user_ids(asset: Mapping[str, Any]) -> set[str]:
    ids: set[str] = set()
    direct = clean_text(asset.get("user_id"), 120)
    if direct:
        ids.add(direct)
    parsed_scope, parsed_target = parse_scope_from_session(
        clean_text(asset.get("session_id"), 200)
    )
    if parsed_scope == "private" and parsed_target:
        ids.add(parsed_target)
    return ids


def is_image_asset_accessible_by_key(
    key: ExternalApiKey,
    asset: Mapping[str, Any] | None,
    *,
    req_scope: str = "",
    req_persona: str = "",
    req_user: str = "",
    req_group: str = "",
    req_session: str = "",
    req_bot: str = "",
) -> bool:
    """Fail-closed single-asset ACL gate mirroring is_memory_accessible_by_key()."""
    if not isinstance(asset, Mapping):
        return False
    visibility = clean_text(asset.get("visibility"), 40).lower()
    if visibility in FORBIDDEN_EXTERNAL_VISIBILITIES:
        return False
    asset_scope = clean_text(asset.get("scope"), 40).lower()
    asset_session = clean_text(asset.get("session_id"), 200)
    if asset_scope in FORBIDDEN_EXTERNAL_SCOPES or asset_scope not in VALID_MEMORY_SCOPES:
        return False
    if asset_session.lower().startswith(FORBIDDEN_EXTERNAL_SESSION_PREFIXES):
        return False

    if key.allowed_scopes and asset_scope not in key.allowed_scopes:
        return False
    if req_scope and asset_scope != req_scope:
        return False
    if req_scope == "group" and visibility == "private_pair":
        return False

    asset_persona = clean_text(asset.get("persona_id"), 120)
    if key.allowed_personas and asset_persona not in key.allowed_personas:
        return False
    if req_persona and asset_persona != req_persona:
        return False

    if key.allowed_user_ids or req_user:
        owners = _image_asset_owner_user_ids(asset)
        if key.allowed_user_ids and not (owners & set(key.allowed_user_ids)):
            return False
        if req_user and req_user not in owners:
            return False

    if req_group and clean_text(asset.get("group_id"), 120) != req_group:
        return False
    if req_session and asset_session != req_session:
        return False
    if req_bot and clean_text(asset.get("owner_bot_id"), 120) != req_bot:
        return False
    return True


def resolve_ext_memory_summary_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, Any]]:
    if not key.has_scope("read"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}
    acl_payload = dict(payload)
    if not clean_text(acl_payload.get("bot_id"), 120):
        owner_bot = clean_text(acl_payload.get("owner_bot_id"), 120)
        if owner_bot:
            acl_payload["bot_id"] = owner_bot
    ok, status, err_code, err_msg, bound = _resolve_scope_acl_bindings(key, acl_payload)
    if not ok:
        return False, status, err_code, err_msg, {}
    try:
        limit = max(1, min(20, int(payload.get("limit") or 6)))
    except (TypeError, ValueError):
        limit = 6
    return True, 200, "ok", "", {
        "scope": bound["scope"],
        "persona_id": bound["persona_id"],
        "user_id": bound["user_id"],
        "group_id": bound["group_id"],
        "session_id": bound["session_id"],
        "owner_bot_id": bound["bot_id"],
        "limit": limit,
    }


async def execute_external_memory_summary(
    service: Any,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a compact read-only memory summary strictly respecting API key ACL & ScopeEnvelope."""
    from .scope_envelope import ScopeEnvelope

    req_scope = clean_text(params.get("scope"), 32).lower()
    if not req_scope and len(key.allowed_scopes) == 1:
        req_scope = key.allowed_scopes[0]
    req_persona = clean_text(params.get("persona_id"), 120)
    if not req_persona and len(key.allowed_personas) == 1:
        req_persona = key.allowed_personas[0]
    req_user = clean_text(params.get("user_id"), 120)
    if not req_user and len(key.allowed_user_ids) == 1:
        req_user = key.allowed_user_ids[0]
    req_group = clean_text(params.get("group_id"), 120)
    req_session = clean_text(params.get("session_id"), 160)
    req_bot = clean_text(params.get("owner_bot_id") or params.get("bot_id"), 120)
    limit = max(1, min(20, int(params.get("limit") or 6)))

    env = (
        ScopeEnvelope.from_fields(
            owner_bot_id=req_bot,
            persona_id=req_persona,
            scope=req_scope,
            group_id=req_group,
            session_id=req_session,
            user_id=req_user,
        )
        if req_scope
        else None
    )

    records: list[Any] = []
    try:
        direct = await _run_store_sync(
            service.store,
            _fetch_active_memories_for_scopes_sync,
            service.store,
            limit=1000,
        )
    except Exception:
        direct = None
    if direct is not None:
        records = direct
    else:
        list_mem_fn = getattr(service.store, "list_memories", None)
        if callable(list_mem_fn):
            try:
                records = list(await list_mem_fn(limit=500, include_pending=False) or [])
            except Exception:
                records = []

    recent: list[dict[str, Any]] = []
    scope_counts: dict[str, int] = {}
    recent_topics: list[str] = []
    seen_topics: set[str] = set()
    open_loops_count = 0
    total_accessible = 0

    for mem in records:
        if not is_memory_accessible_by_key(key, mem):
            continue
        mtype = clean_text(getattr(mem, "memory_type", ""), 60).lower()
        if mtype == "core_memory":
            continue
        mvis = clean_text(getattr(mem, "visibility", ""), 32).lower()
        msens = clean_text(getattr(mem, "sensitivity", ""), 32).lower()
        if mvis == "internal" or msens == "restricted":
            continue
        mscope = clean_text(getattr(mem, "scope", ""), 32).lower()
        mpersona = _memory_persona_id(mem)
        mbot = _memory_owner_bot_id(mem)
        mgroup = clean_text(getattr(mem, "group_id", ""), 120)
        msession = clean_text(getattr(mem, "session_id", ""), 160)
        mowners = _memory_owner_user_ids(mem)

        # Strict caller-requested ScopeEnvelope / filter enforcement
        if req_scope and mscope != req_scope:
            continue
        if req_scope == "group" and mvis == "private_pair":
            continue
        if req_persona and mpersona != req_persona:
            continue
        if req_bot and mbot != req_bot:
            continue
        if req_group and mgroup != req_group:
            continue
        if req_session and msession != req_session:
            continue
        if req_user and req_user not in mowners:
            continue
        if env is not None and not env.has_attribution_conflict and req_bot:
            mem_env = ScopeEnvelope.from_record(mem)
            if not env.allows_knowledge_node(
                mem_env,
                allow_group_public_in_private=False,
                allow_shared_seed=False,
            ):
                continue

        total_accessible += 1
        if mscope:
            scope_counts[mscope] = scope_counts.get(mscope, 0) + 1
        if mtype == "open_loop":
            open_loops_count += 1
        for tag in getattr(mem, "tags", None) or ():
            ctag = clean_text(tag, 40)
            if ctag and ctag not in seen_topics and len(recent_topics) < 8:
                seen_topics.add(ctag)
                recent_topics.append(ctag)
        if len(recent) < limit:
            recent.append(
                {
                    "id": clean_text(getattr(mem, "id", ""), 120),
                    "memory_type": mtype,
                    "scope": mscope,
                    "visibility": mvis,
                    "content": clean_text(getattr(mem, "content", ""), 220),
                    "occurred_at": clean_text(
                        getattr(mem, "occurred_at", "") or getattr(mem, "created_at", ""), 64
                    ),
                }
            )

    image_assets_count = 0
    list_img_fn = getattr(service.store, "list_scoped_image_assets", None)
    if callable(list_img_fn) and req_scope and req_bot:
        try:
            assets = await list_img_fn(
                scope=req_scope,
                session_id=req_session,
                group_id=req_group,
                owner_bot_id=req_bot,
                persona_id=req_persona,
                user_id=req_user,
                limit=1000,
            )
            image_assets_count = sum(
                1
                for asset in (assets or ())
                if is_image_asset_accessible_by_key(
                    key,
                    asset,
                    req_scope=req_scope,
                    req_persona=req_persona,
                    req_user=req_user,
                    req_group=req_group,
                    req_session=req_session,
                    req_bot=req_bot,
                )
            )
        except Exception:
            image_assets_count = 0

    return {
        "available": True,
        "read_only": True,
        "total_memories": total_accessible,
        "highlights": recent,
        "recent_topics": recent_topics,
        "updated_at": round(time.time(), 3),
        "filter": {
            "scope": req_scope,
            "persona_id": req_persona,
            "group_id": req_group,
            "session_id": req_session,
            "user_id": req_user,
        },
        "counts": {
            "accessible_memories": total_accessible,
            "open_loops": open_loops_count,
            "image_assets": image_assets_count,
            "by_scope": scope_counts,
        },
        "recent_memories": recent,
    }


# ---------------------------------------------------------------------------
# Endpoint 8: GET /external/v1/scopes (ACL-Bounded Discovery)
# ---------------------------------------------------------------------------

def resolve_scopes_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, Any]]:
    if not key.has_scope("read"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}
    return True, 200, "ok", "", {}


def _fetch_active_memories_for_scopes_sync(store: Any, *, limit: int = 2000) -> list[Any] | None:
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is None or lock is None:
        return None
    with lock:
        rows = conn.execute(
            """
            SELECT * FROM memories
            WHERE COALESCE(validity_status, 'active') = 'active'
              AND COALESCE(lifecycle, '') NOT IN ('archived', 'expired', 'deleted')
              AND COALESCE(review_status, 'auto') NOT IN ('rejected', 'quarantined', 'pending')
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (max(1, min(4000, int(limit or 2000))),),
        ).fetchall()
    return [MemoryRecord.from_row(row) for row in rows]


async def execute_external_scopes(
    service: Any,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """List authorized personas, scopes, users, and groups visible to this API key."""
    records: list[Any] = []
    try:
        direct = await _run_store_sync(
            service.store,
            _fetch_active_memories_for_scopes_sync,
            service.store,
            limit=2000,
        )
    except Exception:
        direct = None
    if direct is not None:
        records = direct
    else:
        list_mem_fn = getattr(service.store, "list_memories", None)
        if callable(list_mem_fn):
            try:
                records = list(await list_mem_fn(limit=500, include_pending=False) or [])
            except Exception:
                records = []

    persona_counts: dict[str, int] = {}
    scope_counts: dict[str, int] = {}
    user_counts: dict[str, int] = {}
    user_names: dict[str, str] = {}
    group_counts: dict[str, int] = {}
    total_accessible = 0
    allowed_user_set = set(key.allowed_user_ids) if key.allowed_user_ids else None

    for mem in records:
        if not is_memory_accessible_by_key(key, mem):
            continue
        if clean_text(getattr(mem, "memory_type", ""), 40).lower() == "core_memory":
            continue
        total_accessible += 1
        mscope = clean_text(getattr(mem, "scope", ""), 40).lower()
        if mscope in VALID_MEMORY_SCOPES:
            scope_counts[mscope] = scope_counts.get(mscope, 0) + 1
        pid = _memory_persona_id(mem)
        if pid:
            persona_counts[pid] = persona_counts.get(pid, 0) + 1
        owners = _memory_owner_user_ids(mem)
        if allowed_user_set is not None:
            owners = owners & allowed_user_set
        for uid in owners:
            user_counts[uid] = user_counts.get(uid, 0) + 1
        for ref in (getattr(mem, "subject", None), getattr(mem, "object", None)):
            if ref is not None:
                rid = clean_text(getattr(ref, "id", ""), 120)
                if rid and rid in owners:
                    rname = clean_text(redact_sensitive_text(getattr(ref, "name", "") or ""), 80)
                    if rname:
                        user_names.setdefault(rid, rname)
        gid = clean_text(getattr(mem, "group_id", ""), 120)
        if mscope == "group" and gid:
            group_counts[gid] = group_counts.get(gid, 0) + 1

    # Enrich authorized user display names from person cards (NEVER adding unauthorized users).
    if user_counts:
        list_cards_fn = getattr(service.store, "list_person_cards", None)
        if callable(list_cards_fn):
            try:
                card_resp = await list_cards_fn(limit=200, offset=0)
                raw_cards = card_resp.get("items") if isinstance(card_resp, Mapping) else []
            except Exception:
                raw_cards = []
            for card in raw_cards or ():
                if not isinstance(card, Mapping):
                    continue
                uid = clean_text(card.get("user_id"), 120)
                if uid in user_counts:
                    dname = clean_text(redact_sensitive_text(card.get("display_name") or ""), 80)
                    if dname:
                        user_names[uid] = dname

    personas = [
        {"id": pid, "count": cnt}
        for pid, cnt in sorted(persona_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    scopes = [
        {"scope": sc, "count": cnt}
        for sc, cnt in sorted(scope_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    users = [
        {
            "user_id": uid,
            "display_name": user_names.get(uid) or uid,
            "count": cnt,
        }
        for uid, cnt in sorted(user_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    groups = [
        {"group_id": gid, "count": cnt}
        for gid, cnt in sorted(group_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "ok": True,
        "personas": personas,
        "scopes": scopes,
        "users": users,
        "groups": groups,
        "total_accessible_memories": total_accessible,
        "key_restrictions": {
            "allowed_personas": list(key.allowed_personas),
            "allowed_scopes": list(key.allowed_scopes),
            "allowed_user_ids": list(key.allowed_user_ids),
        },
        "key_prefix": key.key_prefix,
    }


# ---------------------------------------------------------------------------
# Endpoint 9: POST /external/v1/memory/update (Scoped Correction / Resolve / Soft Archive)
# ---------------------------------------------------------------------------

def resolve_memory_update_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
    *,
    header_idempotency_key: str = "",
) -> tuple[bool, int, str, str, dict[str, Any]]:
    if not key.has_scope("write"):
        return False, 403, "insufficient_scope", "修改记忆需要 write 权限", {}

    memory_id = clean_text(payload.get("memory_id") or payload.get("id"), 120)
    if not memory_id:
        return False, 422, "missing_memory_id", "memory_id 不能为空", {}

    was_redacted = False
    updates: dict[str, Any] = {}

    if "content" in payload and payload.get("content") is not None:
        raw_content = clean_text(payload.get("content"), 2000)
        if not raw_content:
            return False, 422, "invalid_content", "content 不能为空字符串", {}
        redacted_content = clean_text(redact_sensitive_text(raw_content), 2000)
        if redacted_content != raw_content:
            was_redacted = True
        updates["content"] = redacted_content

    if "importance" in payload and payload.get("importance") is not None:
        try:
            imp_val = float(payload.get("importance"))
        except (TypeError, ValueError):
            return False, 422, "invalid_importance", "importance 必须是 0.1 到 0.9 之间的数字", {}
        updates["importance"] = clamp_float(imp_val, 0.1, 0.9, 0.65)

    if "durability" in payload and payload.get("durability") is not None:
        dur = clean_text(payload.get("durability"), 30).lower()
        if dur not in VALID_REMEMBER_DURABILITIES:
            return False, 422, "invalid_durability", "durability 仅支持 ephemeral、short、normal 或 durable", {}
        updates["durability"] = dur

    if "tags" in payload and payload.get("tags") is not None:
        raw_tags = _normalize_string_list(payload.get("tags"), max_items=16, max_len=40)
        redacted_tags: list[str] = []
        for t in raw_tags:
            rt = clean_text(redact_sensitive_text(t), 40)
            if rt != t:
                was_redacted = True
            if rt and rt not in redacted_tags:
                redacted_tags.append(rt)
        updates["tags"] = redacted_tags

    if "metadata" in payload and payload.get("metadata") is not None:
        raw_meta = payload.get("metadata")
        if not isinstance(raw_meta, Mapping):
            return False, 422, "invalid_metadata", "metadata 必须是 JSON 对象", {}
        redacted_meta = redact_sensitive_value(dict(raw_meta))
        if redacted_meta != dict(raw_meta):
            was_redacted = True
        safe_meta: dict[str, Any] = {}
        for k, v in redacted_meta.items():
            key_name = clean_text(k, 60)
            if key_name and key_name.lower() not in FORBIDDEN_EXTERNAL_METADATA_KEYS:
                safe_meta[key_name] = v
        updates["metadata"] = safe_meta

    resolve_open_loop = _parse_bool_flag(payload.get("resolve_open_loop"), False)
    archive = _parse_bool_flag(payload.get("archive"), False)

    if not updates and not resolve_open_loop and not archive:
        return (
            False,
            422,
            "no_updates_specified",
            "至少需要提供一项可更新字段（content、importance、durability、tags、metadata、resolve_open_loop 或 archive）",
            {},
        )

    idem_key = clean_text(header_idempotency_key or payload.get("idempotency_key"), 128)
    canonical = {
        "action": "memory_update",
        "memory_id": memory_id,
        "updates": updates,
        "resolve_open_loop": resolve_open_loop,
        "archive": archive,
    }
    request_hash = hashlib.sha256(json_dumps(canonical).encode("utf-8")).hexdigest()

    return (
        True,
        200,
        "ok",
        "",
        {
            "memory_id": memory_id,
            "updates": updates,
            "resolve_open_loop": resolve_open_loop,
            "archive": archive,
            "redacted": was_redacted,
            "idempotency_key": idem_key,
            "request_hash": request_hash,
        },
    )


def _update_memory_tags_sync(store: Any, memory_id: str, tags: list[str]) -> None:
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is None or lock is None:
        return
    with lock, store._transaction_sync():
        conn.execute(
            "UPDATE memories SET tags = ?, updated_at = ? WHERE id = ?",
            (json_dumps(tags), utc_now(), memory_id),
        )
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        upsert_fts = getattr(store, "_upsert_memory_fts_row", None)
        if callable(upsert_fts):
            upsert_fts(row)


async def execute_external_memory_update(
    service: Any,
    api_store: ExternalApiStore,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Update, resolve open_loop, or soft-archive an authorized memory (homomorphic 404 on unauthorized/missing)."""
    memory_id = str(params["memory_id"])
    idem_key = str(params.get("idempotency_key") or "")
    req_hash = str(params.get("request_hash") or "")

    if idem_key:
        idem_status, cached = await api_store.check_idempotency(
            key_id=key.id,
            idempotency_key=f"upd:{idem_key}",
            request_hash=req_hash,
        )
        if idem_status == "conflict":
            return 409, {
                "ok": False,
                "success": False,
                "code": "idempotency_conflict",
                "error": {
                    "code": "idempotency_conflict",
                    "message": "相同的 idempotency_key 已用于不同内容的记忆更新请求",
                },
                "message": "相同的 idempotency_key 已用于不同内容的记忆更新请求",
            }
        if idem_status == "replay" and cached is not None:
            replayed = dict(cached)
            replayed["replayed"] = True
            replayed["deduplicated"] = True
            return 200, replayed

    record = await service.store.get_memory(memory_id)
    if (
        record is None
        or clean_text(getattr(record, "memory_type", ""), 40).lower() == "core_memory"
        or not is_memory_accessible_by_key(key, record)
    ):
        return 404, {
            "ok": False,
            "success": False,
            "code": "not_found",
            "error": {"code": "not_found", "message": "未找到指定记忆"},
            "message": "未找到指定记忆",
        }

    updates: Mapping[str, Any] = params.get("updates") or {}
    resolve_open_loop = bool(params.get("resolve_open_loop", False))
    archive = bool(params.get("archive", False))

    existing_meta = dict(record.metadata) if isinstance(record.metadata, Mapping) else {}
    merged_meta = dict(existing_meta)
    meta_changed = False

    extra_meta = updates.get("metadata")
    if isinstance(extra_meta, Mapping) and extra_meta:
        for k, v in extra_meta.items():
            if clean_text(k, 60).lower() not in FORBIDDEN_EXTERNAL_METADATA_KEYS:
                merged_meta[k] = v
                meta_changed = True

    next_lifecycle: str | None = None
    next_validity: str | None = None

    if resolve_open_loop:
        merged_meta["resolved_at"] = utc_now()
        merged_meta["resolved_by_external_key"] = key.key_prefix
        meta_changed = True
        if clean_text(getattr(record, "lifecycle", ""), 40).lower() == "open_loop":
            next_lifecycle = "stable_memory"

    if archive:
        next_validity = "archived"
        next_lifecycle = "archived"
        merged_meta["archived_by_external_key"] = key.key_prefix
        merged_meta["archived_at"] = utc_now()
        meta_changed = True

    update_kwargs: dict[str, Any] = {}
    if "content" in updates:
        update_kwargs["content"] = str(updates["content"])
    if "importance" in updates:
        update_kwargs["importance"] = float(updates["importance"])
    if "durability" in updates:
        update_kwargs["durability"] = str(updates["durability"])
    if next_lifecycle is not None:
        update_kwargs["lifecycle"] = next_lifecycle
    if next_validity is not None:
        update_kwargs["validity_status"] = next_validity
    if meta_changed:
        update_kwargs["metadata"] = merged_meta

    if update_kwargs:
        ok = await service.store.update_memory_payload(memory_id, **update_kwargs)
        if not ok:
            return 404, {
                "ok": False,
                "success": False,
                "code": "not_found",
                "error": {"code": "not_found", "message": "未找到指定记忆"},
                "message": "未找到指定记忆",
            }

    if "tags" in updates:
        await _run_store_sync(
            service.store,
            _update_memory_tags_sync,
            service.store,
            memory_id,
            list(updates["tags"]),
        )

    updated_record = await service.store.get_memory(memory_id)
    if not archive and updated_record is not None and ("content" in updates or "tags" in updates):
        _schedule_post_write_hooks(service, memory_id, updated_record)
    else:
        invalidator = getattr(service, "invalidate_retrieval_cache", None)
        if callable(invalidator):
            try:
                invalidator()
            except Exception:
                pass

    rec_for_resp = updated_record or record
    rec_meta = rec_for_resp.metadata if isinstance(rec_for_resp.metadata, Mapping) else {}
    safe_resp_meta: dict[str, Any] = {}
    for k, v in redact_sensitive_value(dict(rec_meta)).items():
        k_clean = clean_text(k, 60)
        if k_clean and k_clean not in {"external_api_key_prefix", "idempotency_key"}:
            safe_resp_meta[k_clean] = v

    response_payload = {
        "ok": True,
        "memory_id": memory_id,
        "updated": True,
        "archived": archive,
        "resolved_open_loop": resolve_open_loop,
        "redacted": bool(params.get("redacted", False)),
        "replayed": False,
        "deduplicated": False,
        "memory": {
            "id": clean_text(rec_for_resp.id, 120),
            "memory_type": clean_text(rec_for_resp.memory_type, 60),
            "content": redact_sensitive_text(rec_for_resp.content),
            "scope": clean_text(rec_for_resp.scope, 40).lower(),
            "importance": float(getattr(rec_for_resp, "importance", 0.5) or 0.5),
            "durability": clean_text(getattr(rec_for_resp, "durability", ""), 40),
            "lifecycle": clean_text(getattr(rec_for_resp, "lifecycle", ""), 40),
            "validity_status": clean_text(getattr(rec_for_resp, "validity_status", ""), 40),
            "tags": [
                clean_text(redact_sensitive_text(t), 40)
                for t in (getattr(rec_for_resp, "tags", None) or ())
                if clean_text(t, 40)
            ][:16],
            "updated_at": clean_text(getattr(rec_for_resp, "updated_at", ""), 80),
            "metadata": safe_resp_meta,
        },
        "key_prefix": key.key_prefix,
    }
    if idem_key:
        await api_store.save_idempotency(
            key_id=key.id,
            idempotency_key=f"upd:{idem_key}",
            request_hash=req_hash,
            memory_id=memory_id,
            response_payload=response_payload,
        )
    return 200, response_payload


# ---------------------------------------------------------------------------
# Endpoint 10: POST /external/v1/timeline (ACL-Filtered Redacted Timeline)
# ---------------------------------------------------------------------------

def resolve_timeline_params(
    key: ExternalApiKey,
    payload: Mapping[str, Any],
) -> tuple[bool, int, str, str, dict[str, Any]]:
    if not key.has_scope("read"):
        return False, 403, "insufficient_scope", "该 API Key 不具备 read 权限", {}

    acl_ok, status, code, message, bindings = _resolve_scope_acl_bindings(key, payload)
    if not acl_ok:
        return False, status, code, message, {}

    after_raw = clean_text(payload.get("after"), 80)
    before_raw = clean_text(payload.get("before"), 80)
    after_dt: datetime | None = None
    before_dt: datetime | None = None
    if after_raw:
        after_dt = _parse_iso_utc(after_raw)
        if after_dt is None:
            return False, 422, "invalid_time_range", "after 必须是有效的 ISO-8601 时间戳", {}
    if before_raw:
        before_dt = _parse_iso_utc(before_raw)
        if before_dt is None:
            return False, 422, "invalid_time_range", "before 必须是有效的 ISO-8601 时间戳", {}
    if after_dt is not None and before_dt is not None and after_dt > before_dt:
        return False, 422, "invalid_time_range", "after 不能晚于 before", {}

    effective_cap = max(MIN_MAX_RESULTS_CAP, min(MAX_TIMELINE_LIMIT, key.max_results_cap))
    try:
        requested_limit = int(payload.get("limit", min(20, effective_cap)))
    except (TypeError, ValueError):
        requested_limit = min(20, effective_cap)
    limit = max(1, min(effective_cap, requested_limit))

    event_types = _normalize_string_list(payload.get("event_types"), max_items=16, max_len=40, lower=True)

    return (
        True,
        200,
        "ok",
        "",
        {
            **bindings,
            "after": after_raw,
            "before": before_raw,
            "after_dt": after_dt,
            "before_dt": before_dt,
            "limit": limit,
            "event_types": event_types,
        },
    )


def _timeline_has_discarded_column_sync(store: Any, conn: sqlite3.Connection) -> bool:
    """Detect whether timeline.checkpoint_discarded_at exists; only caches positive True on store."""
    if getattr(store, "_ext_timeline_has_discarded_col", False) is True:
        return True
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(timeline)").fetchall()}
    except Exception:
        cols = set()
    has_col = "checkpoint_discarded_at" in cols
    if has_col:
        try:
            setattr(store, "_ext_timeline_has_discarded_col", True)
        except Exception:
            pass
    return has_col


def _query_timeline_rows_sync(
    store: Any,
    *,
    scope: str = "",
    session_id: str = "",
    bot_id: str = "",
    limit: int = 120,
) -> list[dict[str, Any]] | None:
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is None or lock is None:
        return None
    with lock:
        has_discarded = _timeline_has_discarded_column_sync(store, conn)
        clauses = ["1=1"]
        args: list[Any] = []
        if has_discarded:
            clauses.append("COALESCE(checkpoint_discarded_at, '') = ''")
        if scope:
            clauses.append("lower(COALESCE(scope, '')) = ?")
            args.append(scope.lower())
        else:
            clauses.append("lower(COALESCE(scope, '')) IN ('private', 'group', '')")
        if session_id:
            clauses.append("session_id = ?")
            args.append(session_id)
        if bot_id:
            clauses.append("(bot_id = ? OR bot_id = '')")
            args.append(bot_id)
        sql = (
            "SELECT * FROM timeline WHERE "
            + " AND ".join(clauses)
            + " ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) DESC, id DESC LIMIT ?"
        )
        args.append(max(1, min(500, int(limit or 120))))
        rows = conn.execute(sql, tuple(args)).fetchall()
    return [dict(r) for r in rows]


async def execute_external_timeline(
    service: Any,
    key: ExternalApiKey,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Return ACL-filtered, redacted, checkpoint-discard-excluded verbatim timeline events."""
    req_scope = str(params.get("scope") or "")
    req_persona = str(params.get("persona_id") or "")
    req_user = str(params.get("user_id") or "")
    req_group = str(params.get("group_id") or "")
    req_session = str(params.get("session_id") or "")
    req_bot = str(params.get("bot_id") or "")
    after_dt = params.get("after_dt")
    before_dt = params.get("before_dt")
    limit = int(params.get("limit") or 20)
    allowed_event_types = set(params.get("event_types") or ())

    fetch_limit = min(400, max(limit * 6, 80))
    effective_scope = req_scope or (key.allowed_scopes[0] if len(key.allowed_scopes) == 1 else "")
    raw_rows: list[dict[str, Any]] = []
    try:
        direct = await _run_store_sync(
            service.store,
            _query_timeline_rows_sync,
            service.store,
            scope=effective_scope,
            session_id=req_session,
            bot_id=req_bot,
            limit=fetch_limit,
        )
    except Exception:
        direct = None
    if direct is not None:
        raw_rows = direct
    else:
        timeline_fn = getattr(service.store, "recent_timeline", None)
        if callable(timeline_fn):
            try:
                raw_rows = [
                    dict(r)
                    for r in (
                        await timeline_fn(
                            limit=fetch_limit,
                            scope=effective_scope,
                            session_id=req_session,
                            bot_id=req_bot,
                        )
                        or ()
                    )
                    if isinstance(r, Mapping)
                ]
            except Exception:
                raw_rows = []

    allowed_scopes = set(key.allowed_scopes)
    if req_scope:
        allowed_scopes = {req_scope} if not allowed_scopes else (allowed_scopes & {req_scope})
    allowed_personas = set(key.allowed_personas)
    if req_persona:
        allowed_personas = {req_persona} if not allowed_personas else (allowed_personas & {req_persona})
    allowed_users = set(key.allowed_user_ids)
    if req_user:
        allowed_users = {req_user} if not allowed_users else (allowed_users & {req_user})

    items: list[dict[str, Any]] = []
    for row in raw_rows:
        if clean_text(row.get("checkpoint_discarded_at"), 80):
            continue
        row_meta = row.get("metadata")
        if isinstance(row_meta, str):
            row_meta = json_loads(row_meta, {})
        if not isinstance(row_meta, Mapping):
            row_meta = {}
        if clean_text(row_meta.get("sensitivity"), 40).lower() in FORBIDDEN_EXTERNAL_SENSITIVITIES:
            continue
        if clean_text(row_meta.get("visibility"), 40).lower() in FORBIDDEN_EXTERNAL_VISIBILITIES:
            continue

        row_scope = clean_text(row.get("scope"), 40).lower()
        row_session = clean_text(row.get("session_id"), 200)
        if row_session.lower().startswith(FORBIDDEN_EXTERNAL_SESSION_PREFIXES):
            continue
        parsed_scope, parsed_target = parse_scope_from_session(row_session)
        if not row_scope and parsed_scope in VALID_MEMORY_SCOPES:
            row_scope = parsed_scope
        if row_scope not in VALID_MEMORY_SCOPES:
            continue
        if allowed_scopes and row_scope not in allowed_scopes:
            continue

        if req_group:
            row_group = (
                clean_text(row_meta.get("group_id"), 120)
                or (parsed_target if parsed_scope == "group" else "")
                or (clean_text(row.get("object_id"), 120) if row_scope == "group" else "")
            )
            if row_group != req_group:
                continue

        if allowed_personas:
            row_persona = clean_text(row_meta.get("persona_id"), 120)
            if not row_persona or row_persona not in allowed_personas:
                continue

        if allowed_users:
            speaker_ids = {
                clean_text(val, 120)
                for val in (
                    row.get("subject_id"),
                    row_meta.get("sender_id"),
                    row_meta.get("user_id"),
                    row_meta.get("author_id"),
                )
                if clean_text(val, 120)
            }
            obj_id = clean_text(row.get("object_id"), 120)
            row_role = clean_text(row.get("role") or row_meta.get("role") or row.get("event_type"), 40).lower()
            if row_scope == "group":
                is_bot_speaker = (
                    (not speaker_ids)
                    or speaker_ids.issubset({"self", "bot", "assistant"})
                    or row_role in {"assistant", "bot", "bot_reply"}
                )
                if is_bot_speaker:
                    if obj_id not in allowed_users:
                        continue
                elif not (speaker_ids & allowed_users):
                    continue
            else:
                participants = set(speaker_ids)
                if obj_id:
                    participants.add(obj_id)
                if parsed_scope == "private" and parsed_target:
                    participants.add(parsed_target)
                if not (participants & allowed_users):
                    continue

        event_type = clean_text(row.get("event_type"), 40).lower()
        if allowed_event_types and event_type not in allowed_event_types:
            continue

        ts_raw = clean_text(row.get("occurred_at") or row.get("created_at"), 80)
        if after_dt is not None or before_dt is not None:
            row_dt = _parse_iso_utc(ts_raw)
            if row_dt is None:
                continue
            if after_dt is not None and row_dt < after_dt:
                continue
            if before_dt is not None and row_dt > before_dt:
                continue

        content = clean_text(redact_sensitive_text(row.get("content") or row.get("text") or ""), 800)
        if not content:
            continue
        items.append(
            {
                "id": clean_text(row.get("id"), 120),
                "event_type": event_type or "message",
                "scope": row_scope,
                "session_id": row_session,
                "role": clean_text(row.get("role") or row_meta.get("role") or event_type, 40),
                "sender_name": clean_text(
                    redact_sensitive_text(
                        row.get("sender_name")
                        or row_meta.get("sender_name")
                        or row_meta.get("user_name")
                        or row.get("subject_id")
                        or ""
                    ),
                    80,
                ),
                "content": content,
                "occurred_at": ts_raw,
            }
        )
        if len(items) >= limit:
            break

    return {
        "ok": True,
        "items": items,
        "count": len(items),
        "key_prefix": key.key_prefix,
        "applied_filters": {
            "scope": req_scope or (list(key.allowed_scopes) if key.allowed_scopes else "any"),
            "persona_id": req_persona or (list(key.allowed_personas) if key.allowed_personas else "any"),
            "user_id": req_user or (list(key.allowed_user_ids) if key.allowed_user_ids else "any"),
            "group_id": req_group or "any",
            "session_id": req_session or "any",
            "after": str(params.get("after") or ""),
            "before": str(params.get("before") or ""),
            "limit": limit,
        },
    }


# ---------------------------------------------------------------------------
# Endpoint 11: GET /external/v1/openapi.json (OpenAPI 3.1.0 Contract)
# ---------------------------------------------------------------------------

def build_external_openapi_spec(
    *,
    base_url: str = "",
    plugin_name: str = "astrbot_plugin_memory_companion",
) -> dict[str, Any]:
    """Build a concise, clean-room OpenAPI 3.1.0 specification covering all external endpoints + /mcp."""
    server_origin = (base_url or format_external_api_origin()).rstrip("/")
    if server_origin.endswith("/external/v1"):
        server_origin = server_origin[: -len("/external/v1")]
    auth_req = [{"BearerAuth": []}, {"ApiKeyHeader": []}, {"MemoryApiKeyHeader": []}]

    def _json_op(
        summary: str,
        *,
        method_has_body: bool = True,
        props: dict[str, Any] | None = None,
        required: list[str] | None = None,
    ) -> dict[str, Any]:
        op: dict[str, Any] = {
            "summary": summary,
            "security": auth_req,
            "responses": {
                "200": {"description": "Success JSON payload"},
                "401": {"description": "Invalid or missing API key (includes WWW-Authenticate: Bearer)"},
                "403": {"description": "Disabled, non-loopback, forbidden origin, or insufficient scope/ACL"},
                "429": {"description": "Rate limit exceeded (includes Retry-After header)"},
            },
        }
        if method_has_body:
            schema: dict[str, Any] = {"type": "object", "properties": props or {}}
            if required:
                schema["required"] = required
            op["requestBody"] = {
                "required": bool(required),
                "content": {"application/json": {"schema": schema}},
            }
        return op

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Memory Companion Scoped External API & Streamable HTTP MCP",
            "version": read_plugin_version(),
            "description": (
                f"Scoped local memory API and native MCP (2025-06-18) endpoint for {plugin_name}. "
                "Disabled by default; loopback-only unless allow_remote is explicitly enabled."
            ),
            "license": {"name": "MIT"},
        },
        "servers": [{"url": server_origin}],
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "mc_sk_..."},
                "ApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                "MemoryApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-Memory-Api-Key"},
            }
        },
        "paths": {
            "/external/v1/health": {
                "get": _json_op("Health, capabilities, provider readiness, and key permissions", method_has_body=False)
            },
            "/external/v1/scopes": {
                "get": _json_op("Discover authorized personas, scopes, users, and groups", method_has_body=False)
            },
            "/external/v1/context": {
                "post": _json_op(
                    "Fetch a single char-budgeted turn-start context pack",
                    props={
                        "query": {"type": "string"},
                        "max_chars": {"type": "integer", "minimum": 400, "maximum": 24000},
                        "top_k": {"type": "integer", "minimum": 1, "maximum": 50},
                        "scope": {"type": "string", "enum": ["private", "group"]},
                        "user_id": {"type": "string"},
                        "group_id": {"type": "string"},
                        "persona_id": {"type": "string"},
                        "format": {"type": "string", "enum": ["structured", "prompt", "both"]},
                    },
                )
            },
            "/external/v1/recall": {
                "post": _json_op(
                    "Recall scoped long-term memories with ACL and time/type filters",
                    required=["query"],
                    props={
                        "query": {"type": "string"},
                        "top_k": {"type": "integer", "minimum": 1, "maximum": 50},
                        "scope": {"type": "string", "enum": ["private", "group"]},
                        "user_id": {"type": "string"},
                        "group_id": {"type": "string"},
                        "persona_id": {"type": "string"},
                        "after": {"type": "string"},
                        "before": {"type": "string"},
                        "memory_types": {"type": "array", "items": {"type": "string"}},
                        "include_evidence": {"type": "boolean"},
                        "min_score": {"type": "number"},
                        "format": {"type": "string", "enum": ["structured", "prompt", "both"]},
                    },
                )
            },
            "/external/v1/timeline": {
                "post": _json_op(
                    "Read ACL-filtered, redacted verbatim conversation timeline events",
                    props={
                        "scope": {"type": "string", "enum": ["private", "group"]},
                        "session_id": {"type": "string"},
                        "user_id": {"type": "string"},
                        "group_id": {"type": "string"},
                        "persona_id": {"type": "string"},
                        "after": {"type": "string"},
                        "before": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                )
            },
            "/external/v1/memory/get": {
                "post": _json_op(
                    "Fetch full memory detail and redacted verbatim timeline excerpts (homomorphic 404)",
                    required=["memory_id"],
                    props={
                        "memory_id": {"type": "string"},
                        "include_evidence": {"type": "boolean"},
                        "evidence_limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    },
                )
            },
            "/external/v1/memory/update": {
                "post": _json_op(
                    "Update memory fields, resolve open loops, or soft-archive (write scope; homomorphic 404)",
                    required=["memory_id"],
                    props={
                        "memory_id": {"type": "string"},
                        "content": {"type": "string"},
                        "importance": {"type": "number", "minimum": 0.1, "maximum": 0.9},
                        "durability": {"type": "string", "enum": ["ephemeral", "short", "normal", "durable"]},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "metadata": {"type": "object"},
                        "resolve_open_loop": {"type": "boolean"},
                        "archive": {"type": "boolean"},
                        "idempotency_key": {"type": "string"},
                    },
                )
            },
            "/external/v1/people": {
                "post": _json_op(
                    "List ACL-filtered people profiles and active portrait assertions",
                    props={
                        "query": {"type": "string"},
                        "scope": {"type": "string", "enum": ["private", "group"]},
                        "user_id": {"type": "string"},
                        "persona_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                )
            },
            "/external/v1/core-memory": {
                "post": _json_op(
                    "List or upsert authorized <core_memory> blocks (upsert requires write scope)",
                    props={
                        "action": {"type": "string", "enum": ["list", "upsert"]},
                        "scope": {"type": "string", "enum": ["global", "private", "group"]},
                        "target_id": {"type": "string"},
                        "persona_id": {"type": "string"},
                        "label": {"type": "string"},
                        "content": {"type": "string"},
                        "kind": {"type": "string"},
                        "priority": {"type": "integer", "minimum": 0, "maximum": 100},
                    },
                )
            },
            "/external/v1/remember": {
                "post": _json_op(
                    "Persist an idempotent, redacted, near-duplicate-guarded long-term memory (write scope)",
                    required=["content", "idempotency_key"],
                    props={
                        "content": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                        "memory_type": {"type": "string"},
                        "scope": {"type": "string", "enum": ["private", "group"]},
                        "user_id": {"type": "string"},
                        "group_id": {"type": "string"},
                        "persona_id": {"type": "string"},
                        "source_harness": {"type": "string"},
                        "durability": {"type": "string", "enum": ["ephemeral", "short", "normal", "durable"]},
                        "importance": {"type": "number", "minimum": 0.1, "maximum": 0.9},
                        "allow_duplicate": {"type": "boolean"},
                    },
                )
            },
            "/external/v1/openapi.json": {
                "get": _json_op("OpenAPI 3.1.0 machine-readable schema", method_has_body=False)
            },
            "/ext/memory/summary": {
                "get": _json_op(
                    "Read-only ACL & ScopeEnvelope-bounded memory summary for companion linkage",
                    method_has_body=False,
                )
            },
            "/mcp": {
                "post": _json_op(
                    "Native Streamable HTTP MCP (2025-06-18) JSON-RPC 2.0 endpoint",
                    props={
                        "jsonrpc": {"type": "string", "enum": ["2.0"]},
                        "id": {},
                        "method": {"type": "string"},
                        "params": {"type": "object"},
                    },
                )
            },
        },
    }


# ---------------------------------------------------------------------------
# Single-Source-of-Truth Request Dispatcher (Shared by Loopback Server & Page API)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ExternalApiDispatchResult:
    status_code: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


def _ext_error_body(
    code: str,
    message: str,
    *,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ok": False,
        "success": False,
        "code": code,
        "error": {"code": code, "message": message},
        "message": message,
    }
    if extra:
        body.update(extra)
    return body


def _header_get(headers: Mapping[str, str] | None, name: str, *, join_all: bool = False) -> str:
    if not headers:
        return ""
    if join_all:
        getall = getattr(headers, "getall", None)
        if callable(getall):
            try:
                vals = [str(v).strip() for v in getall(name, ()) if str(v or "").strip()]
                return ", ".join(vals)
            except Exception:
                pass
        getlist = getattr(headers, "getlist", None)
        if callable(getlist):
            try:
                vals = [str(v).strip() for v in getlist(name) if str(v or "").strip()]
                if vals:
                    return ", ".join(vals)
            except Exception:
                pass
        target = name.lower()
        vals = [str(v).strip() for k, v in headers.items() if str(k).lower() == target and str(v or "").strip()]
        return ", ".join(vals)
    direct = headers.get(name)
    if direct is not None:
        return str(direct).strip()
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v or "").strip()
    return ""


def _is_store_unavailable(exc: BaseException) -> bool:
    return type(exc).__name__ == "MemoryStoreUnavailableError"


def _enqueue_audit(
    api_store: ExternalApiStore,
    *,
    cfg: ExternalApiConfig,
    endpoint: str,
    method: str,
    status_code: int,
    outcome: str,
    started: float,
    remote_addr: str = "",
    key_id: str = "",
    key_prefix: str = "",
    detail: str = "",
) -> None:
    latency_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    try:
        api_store.enqueue_audit(
            key_id=key_id,
            key_prefix=key_prefix,
            endpoint=endpoint,
            method=method,
            status_code=status_code,
            outcome=outcome,
            latency_ms=latency_ms,
            remote_addr=remote_addr,
            detail=detail,
            retention_days=getattr(cfg, "audit_retention_days", DEFAULT_AUDIT_RETENTION_DAYS),
        )
    except Exception as exc:  # pragma: no cover - 审计异常不阻断主响应
        logger.warning("[MemoryCompanion] 外部 API 审计入队失败: %s", exc)


async def _safe_record_audit(
    api_store: ExternalApiStore,
    *,
    cfg: ExternalApiConfig,
    endpoint: str,
    method: str,
    status_code: int,
    outcome: str,
    started: float,
    remote_addr: str = "",
    key_id: str = "",
    key_prefix: str = "",
    detail: str = "",
) -> None:
    _enqueue_audit(
        api_store,
        cfg=cfg,
        endpoint=endpoint,
        method=method,
        status_code=status_code,
        outcome=outcome,
        started=started,
        remote_addr=remote_addr,
        key_id=key_id,
        key_prefix=key_prefix,
        detail=detail,
    )


def _is_write_operation(endpoint: str, payload: Mapping[str, Any]) -> bool:
    if endpoint in {"/external/v1/remember", "/external/v1/memory/update"}:
        return True
    if endpoint == "/external/v1/core-memory":
        return clean_text(payload.get("action"), 20).lower() == "upsert"
    return False


async def dispatch_external_api_request(
    service: Any,
    api_store: ExternalApiStore,
    *,
    endpoint: str,
    method: str,
    payload: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    remote_addr: str = "",
    plugin_name: str = "astrbot_plugin_memory_companion",
    server_origin: str = "",
) -> ExternalApiDispatchResult:
    """Unified fail-closed external API handler shared across loopback HTTP, Streamable MCP & Page API."""
    started = time.perf_counter()
    verb = clean_text(method, 16).upper() or "POST"
    cfg = read_external_api_config(getattr(service, "config", None))
    forwarded_for = _header_get(headers, "X-Forwarded-For", join_all=True)
    real_ip = _header_get(headers, "X-Real-IP", join_all=True)
    raw_key = extract_bearer_api_key(
        _header_get(headers, "Authorization"),
        _header_get(headers, "X-API-Key"),
        _header_get(headers, "X-Memory-Api-Key"),
    )
    attempted_prefix = clean_text(raw_key[:KEY_DISPLAY_PREFIX_LEN], 24) if raw_key.startswith(KEY_PREFIX_TAG) else ""

    if not cfg.enabled:
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=403,
            outcome="disabled",
            started=started,
            remote_addr=remote_addr,
            key_prefix=attempted_prefix,
            detail="external_api_disabled",
        )
        return ExternalApiDispatchResult(
            403,
            _ext_error_body(
                "external_api_disabled",
                "外部记忆 API 默认关闭，请在插件配置中开启 external_api.enabled。",
            ),
        )

    net_ok, effective_addr = check_client_network(
        remote_addr,
        allow_remote=cfg.allow_remote,
        forwarded_for=forwarded_for,
        real_ip=real_ip,
    )
    if not net_ok:
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=403,
            outcome="remote_denied",
            started=started,
            remote_addr=effective_addr,
            key_prefix=attempted_prefix,
            detail="loopback_only",
        )
        return ExternalApiDispatchResult(
            403,
            _ext_error_body(
                "loopback_only",
                "外部记忆 API 仅允许本机回环地址（127.0.0.1 / ::1）访问。",
            ),
        )

    key = await api_store.authenticate_key(raw_key)
    if key is None:
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=401,
            outcome="unauthorized",
            started=started,
            remote_addr=effective_addr,
            key_prefix=attempted_prefix,
            detail="invalid_or_revoked_api_key",
        )
        return ExternalApiDispatchResult(
            401,
            _ext_error_body(
                "invalid_api_key",
                "缺少或无效的 API Key（请在 X-API-Key 或 Authorization: Bearer <key> 提供有效密钥）。",
            ),
            headers={"WWW-Authenticate": "Bearer"},
        )

    body_payload: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    header_idem = _header_get(headers, "Idempotency-Key")
    is_write_op = _is_write_operation(endpoint, body_payload)

    if is_write_op and not key.has_scope("write"):
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=403,
            outcome="insufficient_scope",
            started=started,
            remote_addr=effective_addr,
            key_id=key.id,
            key_prefix=key.key_prefix,
            detail="missing_write_scope",
        )
        return ExternalApiDispatchResult(
            403,
            _ext_error_body("insufficient_scope", "该 API Key 不具备 write 权限"),
        )

    if is_write_op:
        allowed, remaining, retry_after = api_store.write_limiter.consume(key.id, key.write_limit_rpm)
        bucket_name = "write"
    else:
        allowed, remaining, retry_after = api_store.limiter.consume(key.id, key.rate_limit_rpm)
        bucket_name = "read"

    if not allowed:
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=429,
            outcome="rate_limited",
            started=started,
            remote_addr=effective_addr,
            key_id=key.id,
            key_prefix=key.key_prefix,
            detail=f"bucket={bucket_name} retry_after={retry_after}s",
        )
        return ExternalApiDispatchResult(
            429,
            _ext_error_body(
                "rate_limited",
                (
                    "写入过于频繁，已触发该 API Key 的独立写入令牌桶限流（读取接口不受影响）。"
                    if bucket_name == "write"
                    else "请求过于频繁，已触发该 API Key 的令牌桶限流。"
                ),
                extra={"retry_after": retry_after, "bucket": bucket_name},
            ),
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
        )

    if endpoint == "/external/v1/health":
        memories_count: int | None = None
        stats_fn = getattr(getattr(service, "store", None), "stats", None)
        if callable(stats_fn):
            try:
                stats_data = await stats_fn()
                if isinstance(stats_data, dict):
                    memories_count = int(stats_data.get("memories", 0) or 0)
            except Exception:
                memories_count = None
        health_payload = build_health_payload(
            service,
            key,
            remaining=remaining,
            cfg=cfg,
            plugin_name=plugin_name,
            memories_count=memories_count,
        )
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=200,
            outcome="ok",
            started=started,
            remote_addr=effective_addr,
            key_id=key.id,
            key_prefix=key.key_prefix,
        )
        return ExternalApiDispatchResult(200, {"success": True, **health_payload})

    if endpoint == "/external/v1/openapi.json":
        origin = server_origin or format_external_api_origin(cfg.listen_host, cfg.listen_port)
        spec = build_external_openapi_spec(base_url=origin, plugin_name=plugin_name)
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=200,
            outcome="ok",
            started=started,
            remote_addr=effective_addr,
            key_id=key.id,
            key_prefix=key.key_prefix,
            detail="openapi=3.1.0",
        )
        return ExternalApiDispatchResult(200, spec)

    async def _run_simple(
        resolver: Callable[[ExternalApiKey, Mapping[str, Any]], tuple[bool, int, str, str, dict[str, Any]]],
        executor: Callable[..., Any],
        *,
        err_code: str,
        err_msg: str,
        detail_fn: Callable[[dict[str, Any]], str],
    ) -> ExternalApiDispatchResult:
        ok, status_code, code, message, params = resolver(key, body_payload)
        if not ok:
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=status_code,
                outcome=code,
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=message,
            )
            return ExternalApiDispatchResult(status_code, _ext_error_body(code, message))
        try:
            result = await executor(service, key, params)
        except Exception as exc:
            if _is_store_unavailable(exc):
                _enqueue_audit(
                    api_store,
                    cfg=cfg,
                    endpoint=endpoint,
                    method=verb,
                    status_code=503,
                    outcome="store_unavailable",
                    started=started,
                    remote_addr=effective_addr,
                    key_id=key.id,
                    key_prefix=key.key_prefix,
                )
                return ExternalApiDispatchResult(
                    503, _ext_error_body("store_unavailable", "记忆库暂时不可用，请稍后重试")
                )
            logger.warning("[MemoryCompanion] 外部 API %s 失败: %s", endpoint, exc, exc_info=True)
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=500,
                outcome="error",
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=type(exc).__name__,
            )
            return ExternalApiDispatchResult(500, _ext_error_body(err_code, err_msg))
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=200,
            outcome="ok",
            started=started,
            remote_addr=effective_addr,
            key_id=key.id,
            key_prefix=key.key_prefix,
            detail=detail_fn(result),
        )
        return ExternalApiDispatchResult(200, {"success": True, **result, "rate_limit_remaining": remaining})

    if endpoint in {"/ext/memory/summary", "/external/v1/memory/summary"}:
        return await _run_simple(
            resolve_ext_memory_summary_params,
            execute_external_memory_summary,
            err_code="memory_summary_failed",
            err_msg="外部只读记忆摘要查询失败",
            detail_fn=lambda r: (
                f"accessible={(r.get('counts') or {}).get('accessible_memories', 0)} "
                f"recent={len(r.get('recent_memories') or ())}"
            ),
        )

    if endpoint == "/external/v1/scopes":
        return await _run_simple(
            resolve_scopes_params,
            execute_external_scopes,
            err_code="scopes_failed",
            err_msg="外部可用作用域查询失败",
            detail_fn=lambda r: (
                f"personas={len(r.get('personas') or ())} users={len(r.get('users') or ())}"
            ),
        )

    if endpoint == "/external/v1/recall":
        return await _run_simple(
            resolve_recall_params,
            execute_external_recall,
            err_code="recall_failed",
            err_msg="外部记忆召回失败",
            detail_fn=lambda r: f"count={r['count']} format={r.get('format', 'structured')}",
        )

    if endpoint == "/external/v1/context":
        return await _run_simple(
            resolve_context_params,
            execute_external_context,
            err_code="context_failed",
            err_msg="外部上下文包构建失败",
            detail_fn=lambda r: (
                f"chars={(r.get('budget') or {}).get('used_chars', 0)}/{(r.get('budget') or {}).get('max_chars', 0)}"
            ),
        )

    if endpoint == "/external/v1/timeline":
        return await _run_simple(
            resolve_timeline_params,
            execute_external_timeline,
            err_code="timeline_failed",
            err_msg="外部时间线查询失败",
            detail_fn=lambda r: f"count={r['count']}",
        )

    if endpoint == "/external/v1/people":
        return await _run_simple(
            resolve_people_params,
            execute_external_people,
            err_code="people_failed",
            err_msg="外部人物档案查询失败",
            detail_fn=lambda r: f"count={r['count']}",
        )

    if endpoint == "/external/v1/memory/get":
        ok, status_code, code, message, params = resolve_memory_get_params(key, body_payload)
        if not ok:
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=status_code,
                outcome=code,
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=message,
            )
            return ExternalApiDispatchResult(status_code, _ext_error_body(code, message))
        try:
            http_status, body = await execute_external_memory_get(service, key, params)
        except Exception as exc:
            if _is_store_unavailable(exc):
                _enqueue_audit(
                    api_store,
                    cfg=cfg,
                    endpoint=endpoint,
                    method=verb,
                    status_code=503,
                    outcome="store_unavailable",
                    started=started,
                    remote_addr=effective_addr,
                    key_id=key.id,
                    key_prefix=key.key_prefix,
                )
                return ExternalApiDispatchResult(
                    503, _ext_error_body("store_unavailable", "记忆库暂时不可用，请稍后重试")
                )
            logger.warning("[MemoryCompanion] 外部 API memory/get 失败: %s", exc, exc_info=True)
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=500,
                outcome="error",
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=type(exc).__name__,
            )
            return ExternalApiDispatchResult(500, _ext_error_body("memory_get_failed", "外部记忆详情读取失败"))
        if http_status >= 400:
            err_code = clean_text(body.get("code"), 60) or "not_found"
            err_msg = clean_text(body.get("message"), 200) or "未找到指定记忆"
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=http_status,
                outcome=err_code,
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=f"id={params['memory_id']}",
            )
            return ExternalApiDispatchResult(http_status, _ext_error_body(err_code, err_msg))
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=200,
            outcome="ok",
            started=started,
            remote_addr=effective_addr,
            key_id=key.id,
            key_prefix=key.key_prefix,
            detail=f"id={params['memory_id']}",
        )
        return ExternalApiDispatchResult(200, {"success": True, **body, "rate_limit_remaining": remaining})

    if endpoint in {"/external/v1/core-memory", "/external/v1/remember", "/external/v1/memory/update"}:
        if endpoint == "/external/v1/core-memory":
            resolver_fn = resolve_core_memory_params
            exec_fn = execute_external_core_memory
            fail_code, fail_msg = "core_memory_failed", "外部核心记忆操作失败"
            rej_code, rej_msg = "core_memory_rejected", "核心记忆操作被拒绝"
        elif endpoint == "/external/v1/memory/update":
            resolver_fn = resolve_memory_update_params
            exec_fn = execute_external_memory_update
            fail_code, fail_msg = "memory_update_failed", "外部记忆更新失败"
            rej_code, rej_msg = "memory_update_rejected", "记忆更新被拒绝"
        else:
            resolver_fn = resolve_remember_params
            exec_fn = execute_external_remember
            fail_code, fail_msg = "remember_failed", "外部记忆写入失败"
            rej_code, rej_msg = "remember_rejected", "写入被拒绝"

        ok, status_code, code, message, params = resolver_fn(
            key, body_payload, header_idempotency_key=header_idem
        )
        if not ok:
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=status_code,
                outcome=code,
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=message,
            )
            return ExternalApiDispatchResult(status_code, _ext_error_body(code, message))
        try:
            http_status, body = await exec_fn(service, api_store, key, params)
        except Exception as exc:
            if _is_store_unavailable(exc):
                _enqueue_audit(
                    api_store,
                    cfg=cfg,
                    endpoint=endpoint,
                    method=verb,
                    status_code=503,
                    outcome="store_unavailable",
                    started=started,
                    remote_addr=effective_addr,
                    key_id=key.id,
                    key_prefix=key.key_prefix,
                )
                return ExternalApiDispatchResult(
                    503, _ext_error_body("store_unavailable", "记忆库暂时不可用，请稍后重试")
                )
            logger.warning("[MemoryCompanion] 外部 API %s 失败: %s", endpoint, exc, exc_info=True)
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=500,
                outcome="error",
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=type(exc).__name__,
            )
            return ExternalApiDispatchResult(500, _ext_error_body(fail_code, fail_msg))
        if http_status >= 400:
            err_code = clean_text(body.get("code"), 60) or rej_code
            err_msg = clean_text(body.get("message"), 200) or rej_msg
            _enqueue_audit(
                api_store,
                cfg=cfg,
                endpoint=endpoint,
                method=verb,
                status_code=http_status,
                outcome=err_code,
                started=started,
                remote_addr=effective_addr,
                key_id=key.id,
                key_prefix=key.key_prefix,
                detail=err_msg,
            )
            return ExternalApiDispatchResult(http_status, _ext_error_body(err_code, err_msg))
        if endpoint == "/external/v1/core-memory":
            outcome = "replayed" if body.get("replayed") else f"ok:{params.get('action', 'list')}"
            detail = f"action={params.get('action', 'list')}"
        elif endpoint == "/external/v1/memory/update":
            if body.get("replayed"):
                outcome = "replayed"
            elif body.get("archived"):
                outcome = "ok:archived"
            elif body.get("resolved_open_loop"):
                outcome = "ok:resolved"
            else:
                outcome = "ok:updated"
            detail = f"memory_id={body.get('memory_id', '')}"
        else:
            outcome = (
                "replayed"
                if body.get("replayed")
                else ("deduplicated" if body.get("deduplicated") else "ok")
            )
            detail = f"memory_id={body.get('memory_id', '')}"
        _enqueue_audit(
            api_store,
            cfg=cfg,
            endpoint=endpoint,
            method=verb,
            status_code=200,
            outcome=outcome,
            started=started,
            remote_addr=effective_addr,
            key_id=key.id,
            key_prefix=key.key_prefix,
            detail=detail,
        )
        quota_fields = (
            {"write_rate_limit_remaining": remaining, "rate_limit_remaining": remaining}
            if is_write_op
            else {"rate_limit_remaining": remaining}
        )
        return ExternalApiDispatchResult(200, {"success": True, **body, **quota_fields})

    return ExternalApiDispatchResult(404, _ext_error_body("not_found", f"未知外部接口路径: {endpoint}"))


__all__ = [
    "DEFAULT_AUDIT_RETENTION_DAYS",
    "DEFAULT_CONTEXT_MAX_CHARS",
    "DEFAULT_LAST_USED_DEBOUNCE_SECONDS",
    "DEFAULT_LISTEN_HOST",
    "DEFAULT_LISTEN_PORT",
    "DEFAULT_MAX_RESULTS_CAP",
    "DEFAULT_RATE_LIMIT_RPM",
    "DEFAULT_WRITE_LIMIT_RPM",
    "EXTERNAL_API_ENDPOINTS",
    "ExternalApiConfig",
    "ExternalApiDispatchResult",
    "ExternalApiKey",
    "ExternalApiStore",
    "KEY_PREFIX_TAG",
    "MAX_LISTEN_PORT",
    "MCP_HTTP_ENDPOINT",
    "MIN_LISTEN_PORT",
    "TokenBucketLimiter",
    "VALID_KEY_SCOPES",
    "VALID_MEMORY_SCOPES",
    "build_external_openapi_spec",
    "build_health_payload",
    "check_client_network",
    "dispatch_external_api_request",
    "execute_external_context",
    "execute_external_core_memory",
    "execute_external_memory_get",
    "execute_external_memory_update",
    "execute_external_people",
    "execute_external_recall",
    "execute_external_remember",
    "execute_external_scopes",
    "execute_external_timeline",
    "extract_bearer_api_key",
    "filter_and_serialize_recall_results",
    "format_external_api_base_url",
    "format_external_api_origin",
    "format_external_mcp_url",
    "format_external_openapi_url",
    "format_recall_prompt_block",
    "generate_api_key",
    "get_shared_external_api_store",
    "hash_api_key",
    "initialize",
    "is_loopback_address",
    "is_memory_accessible_by_key",
    "read_external_api_config",
    "read_plugin_version",
    "resolve_context_params",
    "resolve_core_memory_params",
    "resolve_memory_get_params",
    "resolve_memory_update_params",
    "resolve_people_params",
    "resolve_recall_params",
    "resolve_remember_params",
    "resolve_scopes_params",
    "resolve_timeline_params",
    "run_external_api_self_test",
]
