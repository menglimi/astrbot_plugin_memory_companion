#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-dependency Python 3 stdlib MCP stdio bridge for Memory Companion.

Clean-room MIT implementation. Speaks JSON-RPC 2.0 MCP (2025-06-18 / 2025-03-26 /
2024-11-05) over stdin/stdout (supporting both NDJSON and Content-Length/LSP
framing, Windows UTF-8 safe, zero stdout pollution) and forwards scoped requests
exclusively to the configured loopback Memory Companion external HTTP API.

Environment variables:
    MEMORY_COMPANION_API_URL      Base URL of /external/v1 (alias: MEMORY_COMPANION_URL)
                                  default: http://127.0.0.1:18765/external/v1
    MEMORY_COMPANION_API_KEY      Scoped API key (mc_sk_...) created in Memory Companion panel
                                  (or custom env var specified by --api-key-env)
    ASTRBOT_API_KEY               Optional outer AstrBot OpenAPI key for proxied mode
                                  (or custom env var specified by --astrbot-api-key-env)
    MEMORY_COMPANION_TIMEOUT      HTTP request timeout in seconds (default: 15)
    MEMORY_COMPANION_ALLOW_REMOTE Set to "1" to permit non-loopback target URLs (default: 0)
    MEMORY_COMPANION_READ_ONLY    Set to "1" to disable write tools client-side (default: 0)
    MEMORY_COMPANION_SOURCE_HARNESS Optional default harness attribution (e.g. antigravity, claude_code, codex)
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, BinaryIO, Mapping

SERVER_NAME = "memory-companion-mcp"
SERVER_VERSION = "1.3.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
DEFAULT_BASE_URL = "http://127.0.0.1:18765/external/v1"
DEFAULT_API_KEY_ENV = "MEMORY_COMPANION_API_KEY"
DEFAULT_ASTRBOT_API_KEY_ENV = "ASTRBOT_API_KEY"
DEFAULT_TIMEOUT_SECONDS = 15.0

SERVER_INSTRUCTIONS = (
    "Memory Companion provides scoped long-term memory for local AI harnesses. "
    "Recommended workflow: "
    "(1) Call memory_context at turn start to load a char-budgeted <memory_companion_context> pack "
    "with core memory blocks, people assertions, unresolved open loops, and top recalled memories. "
    "(2) Use memory_scopes to discover which personas, scopes, users, and groups your API key can access. "
    "(3) Use memory_recall for targeted queries, memory_timeline for recent verbatim turns, and "
    "memory_get when you need full detail or verbatim evidence for a specific memory ID. "
    "(4) When authorized with write scope, save durable facts/preferences/commitments with "
    "memory_remember (provide a stable idempotency_key), update/resolve open loops or soft-archive "
    "stale items with memory_update, and manage persistent rules with memory_core_blocks. "
    "Never store plaintext secrets or credentials; sensitive patterns are automatically redacted."
)

_READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_IDEMPOTENT_WRITE_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

MCP_RESOURCES: tuple[dict[str, Any], ...] = (
    {
        "uri": "memory://health",
        "name": "Memory Companion Health & Permissions",
        "description": "Live plugin version, capabilities, provider readiness, and effective ACL permissions for the active API key.",
        "mimeType": "application/json",
    },
    {
        "uri": "memory://scopes",
        "name": "Authorized Personas, Scopes & Users",
        "description": "Discovery snapshot of personas, memory scopes, users, and groups visible to the active API key.",
        "mimeType": "application/json",
    },
    {
        "uri": "memory://core-memory",
        "name": "Authorized Core Memory Blocks",
        "description": "Authorized persistent <core_memory> rules, boundaries, profiles, and facts accessible to the active API key.",
        "mimeType": "application/json",
    },
    {
        "uri": "memory://people",
        "name": "Authorized People Profiles & Assertions",
        "description": "ACL-filtered people profiles and active portrait assertions accessible to the active API key.",
        "mimeType": "application/json",
    },
)

MCP_RESOURCE_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "uriTemplate": "memory://memory/{memory_id}",
        "name": "Memory Detail & Evidence",
        "description": "Fetch full detail and redacted verbatim timeline excerpts for a specific memory ID.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "memory://person/{user_id}",
        "name": "Person Profile & Assertions",
        "description": "Fetch ACL-filtered profile and active portrait assertions for a specific user ID.",
        "mimeType": "application/json",
    },
)

MCP_PROMPTS: tuple[dict[str, Any], ...] = (
    {
        "name": "load_turn_context",
        "description": "Load a char-budgeted turn-start memory context pack before answering the user.",
        "arguments": [
            {"name": "query", "description": "Current user prompt or topic focus.", "required": False},
            {"name": "user_id", "description": "Optional target user ID.", "required": False},
            {"name": "scope", "description": "Optional scope: private or group.", "required": False},
            {"name": "max_chars", "description": "Optional character budget (400-24000).", "required": False},
        ],
    },
    {
        "name": "brief_person",
        "description": "Compile a grounded relationship and portrait briefing for a specific person.",
        "arguments": [
            {"name": "user_id", "description": "Target user ID to brief.", "required": True},
            {"name": "persona_id", "description": "Optional persona ID filter.", "required": False},
        ],
    },
    {
        "name": "review_open_loops",
        "description": "Inspect unresolved commitments and open loops and propose updates or resolutions.",
        "arguments": [
            {"name": "user_id", "description": "Optional user ID filter.", "required": False},
            {"name": "scope", "description": "Optional scope: private or group.", "required": False},
            {"name": "persona_id", "description": "Optional persona ID filter.", "required": False},
        ],
    },
)


def build_mcp_tools(*, read_only: bool = False) -> list[dict[str, Any]]:
    """Build all 10 MCP tool definitions with standard safety annotations."""
    tools: list[dict[str, Any]] = [
        {
            "name": "memory_health",
            "description": "Check Memory Companion external API connectivity, plugin version, capabilities, provider readiness, and key ACL permissions.",
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_scopes",
            "description": "Discover which personas, scopes, users, and groups are visible to the active API key.",
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_context",
            "description": "Fetch a single low-latency budgeted turn-start context pack combining authorized <core_memory> blocks, people assertions, open loops, and top recalled memories.",
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional current turn query for targeted memory recall."},
                    "max_chars": {"type": "integer", "description": "Strict character budget for prompt_block (400-24000, default 4000).", "minimum": 400, "maximum": 24000},
                    "top_k": {"type": "integer", "description": "Maximum recalled memories to include (clamped by key's max_results_cap).", "minimum": 1, "maximum": 50},
                    "scope": {"type": "string", "description": "Optional scope filter: 'private' or 'group'.", "enum": ["private", "group"]},
                    "user_id": {"type": "string", "description": "Optional user ID filter."},
                    "group_id": {"type": "string", "description": "Optional group ID filter."},
                    "persona_id": {"type": "string", "description": "Optional persona ID filter."},
                    "session_id": {"type": "string", "description": "Optional session ID filter."},
                    "bot_id": {"type": "string", "description": "Optional owner bot ID filter."},
                    "include_core_memory": {"type": "boolean", "description": "Include <core_memory> blocks (default true)."},
                    "include_people": {"type": "boolean", "description": "Include people assertions (default true)."},
                    "include_open_loops": {"type": "boolean", "description": "Include unresolved open loops (default true)."},
                    "format": {"type": "string", "description": "Response format: 'both' (default), 'structured', or 'prompt'.", "enum": ["structured", "prompt", "both"]},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_recall",
            "description": "Recall scoped long-term memories within the API key's allowed scopes, personas, and users. Supports time ranges, type filters, evidence, and prompt-ready formatting.",
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural-language recall query."},
                    "top_k": {"type": "integer", "description": "Maximum number of memories to return (clamped by key's max_results_cap, 1-50).", "minimum": 1, "maximum": 50},
                    "scope": {"type": "string", "description": "Optional scope filter: 'private' or 'group'.", "enum": ["private", "group"]},
                    "user_id": {"type": "string", "description": "Optional user ID filter (must be allowed by key ACL)."},
                    "group_id": {"type": "string", "description": "Optional group ID filter."},
                    "persona_id": {"type": "string", "description": "Optional persona ID filter (must be allowed by key ACL)."},
                    "session_id": {"type": "string", "description": "Optional AstrBot session ID filter."},
                    "bot_id": {"type": "string", "description": "Optional owner bot ID filter."},
                    "after": {"type": "string", "description": "Optional ISO-8601 lower bound timestamp for occurred_at/created_at."},
                    "before": {"type": "string", "description": "Optional ISO-8601 upper bound timestamp for occurred_at/created_at."},
                    "memory_types": {"type": "array", "items": {"type": "string"}, "description": "Optional list of memory types to include."},
                    "include_evidence": {"type": "boolean", "description": "Include redacted evidence text on each result (default false)."},
                    "min_score": {"type": "number", "description": "Optional minimum relevance score filter (0.0-1.0).", "minimum": 0.0, "maximum": 1.0},
                    "format": {"type": "string", "description": "Response format: 'structured' (default), 'prompt', or 'both'.", "enum": ["structured", "prompt", "both"]},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_timeline",
            "description": "Read ACL-filtered, redacted verbatim conversation timeline events within allowed scopes, personas, and users.",
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "description": "Optional scope filter: 'private' or 'group'.", "enum": ["private", "group"]},
                    "session_id": {"type": "string", "description": "Optional session ID filter."},
                    "user_id": {"type": "string", "description": "Optional user ID filter."},
                    "group_id": {"type": "string", "description": "Optional group ID filter."},
                    "persona_id": {"type": "string", "description": "Optional persona ID filter."},
                    "bot_id": {"type": "string", "description": "Optional owner bot ID filter."},
                    "after": {"type": "string", "description": "Optional ISO-8601 lower bound timestamp."},
                    "before": {"type": "string", "description": "Optional ISO-8601 upper bound timestamp."},
                    "event_types": {"type": "array", "items": {"type": "string"}, "description": "Optional event type filter."},
                    "limit": {"type": "integer", "description": "Maximum events to return (1-50, clamped by key cap).", "minimum": 1, "maximum": 50},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_get",
            "description": "Fetch full detail and redacted verbatim timeline excerpts for a specific memory ID (homomorphic fail-closed 404 on missing or unauthorized IDs).",
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "Memory ID to fetch."},
                    "include_evidence": {"type": "boolean", "description": "Include redacted evidence and timeline excerpts (default true)."},
                    "evidence_limit": {"type": "integer", "description": "Maximum number of verbatim timeline excerpts (1-20, default 5).", "minimum": 1, "maximum": 20},
                },
                "required": ["memory_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_people",
            "description": "List ACL-filtered people profiles and active assertions known to Memory Companion.",
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional search keyword across names, aliases, relations, and assertions."},
                    "scope": {"type": "string", "description": "Optional scope filter: 'private' or 'group'.", "enum": ["private", "group"]},
                    "group_id": {"type": "string", "description": "Optional group ID filter."},
                    "user_id": {"type": "string", "description": "Optional specific user ID (must be allowed by key ACL)."},
                    "persona_id": {"type": "string", "description": "Optional persona ID filter."},
                    "bot_id": {"type": "string", "description": "Optional owner bot ID filter."},
                    "limit": {"type": "integer", "description": "Maximum number of people to return.", "minimum": 1, "maximum": 50},
                    "include_assertions": {"type": "boolean", "description": "Include top active assertions per person (default true)."},
                    "assertions_limit": {"type": "integer", "description": "Maximum assertions per person (1-20, default 6).", "minimum": 1, "maximum": 20},
                },
                "additionalProperties": False,
            },
        },
    ]

    core_properties: dict[str, Any] = {
        "action": {
            "type": "string",
            "description": "Operation: 'list' to read blocks"
            + ("" if read_only else " or 'upsert' to create/update a block (requires write scope)."),
            "enum": ["list"] if read_only else ["list", "upsert"],
        },
        "scope": {"type": "string", "description": "Core memory scope: 'global', 'private', or 'group'.", "enum": ["global", "private", "group"]},
        "target_id": {"type": "string", "description": "Target user_id (for private) or group_id (for group)."},
        "persona_id": {"type": "string", "description": "Optional persona ID."},
        "enabled_only": {"type": "boolean", "description": "For list: return only enabled blocks (default true)."},
    }
    if not read_only:
        core_properties.update(
            {
                "id": {"type": "string", "description": "Optional existing core block ID when updating an owned block."},
                "label": {"type": "string", "description": "For upsert: unique block label (1-80 chars)."},
                "content": {"type": "string", "description": "For upsert: core memory content (secrets redacted automatically)."},
                "kind": {
                    "type": "string",
                    "description": "For upsert: block kind (rule, boundary, preference, profile, fact, state).",
                    "enum": ["rule", "boundary", "preference", "profile", "fact", "state"],
                },
                "priority": {"type": "integer", "description": "For upsert: priority 0-100 (default 50).", "minimum": 0, "maximum": 100},
                "enabled": {"type": "boolean", "description": "For upsert: whether block is enabled (default true)."},
                "idempotency_key": {"type": "string", "description": "Optional idempotency key for upsert replay safety."},
            }
        )

    tools.append(
        {
            "name": "memory_core_blocks",
            "description": (
                "Read authorized <core_memory> blocks."
                if read_only
                else "Read or upsert authorized <core_memory> blocks (upsert requires a write-scoped key and automatically redacts secrets)."
            ),
            "annotations": dict(_READ_ONLY_ANNOTATIONS if read_only else _IDEMPOTENT_WRITE_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": core_properties,
                "additionalProperties": False,
            },
        }
    )

    if not read_only:
        tools.append(
            {
                "name": "memory_remember",
                "description": "Persist a new long-term memory through the Memory Companion external API (requires a write-scoped key; secrets are redacted automatically).",
                "annotations": dict(_IDEMPOTENT_WRITE_ANNOTATIONS),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "description": "Memory content to store (1-2000 characters)."},
                        "idempotency_key": {"type": "string", "description": "Unique idempotency key (4-128 chars) to prevent duplicate writes on retry; auto-generated if omitted."},
                        "memory_type": {"type": "string", "description": "Optional memory type (e.g. explicit_memory, fact, preference, event, promise, note)."},
                        "scope": {"type": "string", "description": "Target memory scope: 'private' or 'group'.", "enum": ["private", "group"]},
                        "user_id": {"type": "string", "description": "Target user ID for private memories."},
                        "group_id": {"type": "string", "description": "Target group ID for group memories."},
                        "persona_id": {"type": "string", "description": "Target persona ID."},
                        "session_id": {"type": "string", "description": "Optional session ID."},
                        "source_harness": {"type": "string", "description": "Optional source client attribution (e.g. antigravity, claude_code, codex, dsh, cursor, windsurf)."},
                        "durability": {"type": "string", "description": "Retention tier: ephemeral, short, normal, or durable.", "enum": ["ephemeral", "short", "normal", "durable"]},
                        "importance": {"type": "number", "description": "Importance score between 0.1 and 0.9.", "minimum": 0.1, "maximum": 0.9},
                        "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional string tags."},
                        "allow_duplicate": {"type": "boolean", "description": "Bypass normalized near-duplicate suppression (default false)."},
                    },
                    "required": ["content"],
                    "additionalProperties": False,
                },
            }
        )
        tools.append(
            {
                "name": "memory_update",
                "description": "Update an authorized memory's content/importance/durability/tags/metadata, resolve an open loop, or soft-archive it (requires write scope; homomorphic 404 on unauthorized IDs).",
                "annotations": dict(_IDEMPOTENT_WRITE_ANNOTATIONS),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "string", "description": "Target memory ID to update."},
                        "content": {"type": "string", "description": "Corrected memory content (secrets redacted automatically)."},
                        "importance": {"type": "number", "description": "Updated importance score between 0.1 and 0.9.", "minimum": 0.1, "maximum": 0.9},
                        "durability": {"type": "string", "description": "Updated durability tier.", "enum": ["ephemeral", "short", "normal", "durable"]},
                        "tags": {"type": "array", "items": {"type": "string"}, "description": "Replacement string tags."},
                        "metadata": {"type": "object", "description": "Additional safe metadata fields to merge (control keys are stripped)."},
                        "resolve_open_loop": {"type": "boolean", "description": "Mark an open loop/promise as resolved."},
                        "archive": {"type": "boolean", "description": "Soft-archive the memory (never hard-deletes)."},
                        "idempotency_key": {"type": "string", "description": "Optional idempotency key for safe retries."},
                    },
                    "required": ["memory_id"],
                    "additionalProperties": False,
                },
            }
        )
    return tools


MCP_TOOLS: tuple[dict[str, Any], ...] = tuple(build_mcp_tools(read_only=False))


def render_mcp_prompt(name: str, arguments: Mapping[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
    """Render one of the 3 built-in MCP prompts. Returns (prompt_result, error_message)."""
    args = dict(arguments or {})
    prompt_name = str(name or "").strip()
    if prompt_name == "load_turn_context":
        query = str(args.get("query") or "").strip()
        user_id = str(args.get("user_id") or "").strip()
        scope = str(args.get("scope") or "").strip()
        max_chars = str(args.get("max_chars") or "4000").strip()
        hints: list[str] = [f"max_chars={max_chars}", "format='both'"]
        if query:
            hints.append(f"query={query!r}")
        if user_id:
            hints.append(f"user_id={user_id!r}")
        if scope:
            hints.append(f"scope={scope!r}")
        return (
            {
                "description": "Load a budgeted turn-start context pack from Memory Companion.",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                "Before replying, call the `memory_context` tool with "
                                + ", ".join(hints)
                                + ". Ground your response in the returned <memory_companion_context> "
                                "without exposing raw internal metadata or unverified assumptions."
                            ),
                        },
                    }
                ],
            },
            "",
        )

    if prompt_name == "brief_person":
        user_id = str(args.get("user_id") or "").strip()
        if not user_id:
            return None, "Missing required prompt argument: user_id"
        persona_id = str(args.get("persona_id") or "").strip()
        persona_clause = f" and persona_id={persona_id!r}" if persona_id else ""
        return (
            {
                "description": f"Compile a concise relationship and portrait briefing for user {user_id}.",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                f"Call `memory_people` with user_id={user_id!r}{persona_clause} and "
                                f"`memory_context` with user_id={user_id!r}{persona_clause}, then summarize "
                                "this person's preferences, relationship context, key facts, and any active open loops. "
                                "Cite memory IDs via `memory_get` if verbatim evidence is needed."
                            ),
                        },
                    }
                ],
            },
            "",
        )

    if prompt_name == "review_open_loops":
        user_id = str(args.get("user_id") or "").strip()
        scope = str(args.get("scope") or "").strip()
        persona_id = str(args.get("persona_id") or "").strip()
        filters = [
            f"{k}={v!r}"
            for k, v in (("user_id", user_id), ("scope", scope), ("persona_id", persona_id))
            if v
        ]
        filter_clause = f" with {', '.join(filters)}" if filters else ""
        return (
            {
                "description": "Review unresolved open loops and commitments.",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                f"Call `memory_context`{filter_clause} (with include_open_loops=true) to inspect "
                                "all unresolved promises and open loops. List each active item with its memory ID "
                                "and suggest whether to follow up or call `memory_update(resolve_open_loop=true)`."
                            ),
                        },
                    }
                ],
            },
            "",
        )

    return None, f"Unknown prompt: {prompt_name}"


def is_loopback_host(host: str) -> bool:
    cleaned = str(host or "").strip().strip("[]").lower()
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return False


def validate_target_url(url: str, *, allow_remote: bool = False) -> str:
    """Validate and normalize the external API base URL (loopback-only by default)."""
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        raise ValueError("MEMORY_COMPANION_API_URL / MEMORY_COMPANION_URL must not be empty")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r} (expected http or https)")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")
    if not allow_remote and not is_loopback_host(parsed.hostname):
        raise ValueError(
            f"Refusing non-loopback host {parsed.hostname!r}; "
            "pass --allow-remote or set MEMORY_COMPANION_ALLOW_REMOTE=1 to explicitly allow remote URLs"
        )
    return raw


def _structured_client_error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "success": False,
        "code": code,
        "error": {"code": code, "message": message},
        "message": message,
    }
    out.update(extra)
    return out


class ExternalMemoryClient:
    """Minimal stdlib HTTP client for Memory Companion's /external/v1 endpoints."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        api_key_env: str = DEFAULT_API_KEY_ENV,
        astrbot_api_key: str = "",
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        allow_remote: bool = False,
        read_only: bool = False,
        source_harness: str = "",
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self.base_url = validate_target_url(base_url, allow_remote=allow_remote)
        self.api_key = str(api_key or "").strip()
        self.api_key_env = str(api_key_env or DEFAULT_API_KEY_ENV).strip() or DEFAULT_API_KEY_ENV
        self.astrbot_api_key = str(astrbot_api_key or "").strip()
        self.timeout = max(1.0, min(120.0, float(timeout or DEFAULT_TIMEOUT_SECONDS)))
        self.allow_remote = bool(allow_remote)
        self.read_only = bool(read_only)
        self.source_harness = str(source_harness or "").strip()
        parsed = urllib.parse.urlparse(self.base_url)
        if opener is not None:
            self._opener = opener
        elif is_loopback_host(parsed.hostname or ""):
            # Bypass system HTTP proxies for local loopback traffic.
            self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            self._opener = urllib.request.build_opener()

    def request_json(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not self.api_key:
            return 401, _structured_client_error(
                "missing_api_key",
                f"Environment variable {self.api_key_env} is not set. Create a scoped mc_sk_... key in Memory Companion WebUI and export {self.api_key_env}.",
            )
        url = f"{self.base_url}/{path.lstrip('/')}"
        auth_header = (
            f"ApiKey {self.astrbot_api_key}"
            if self.astrbot_api_key
            else f"Bearer {self.api_key}"
        )
        headers = {
            "Authorization": auth_header,
            "X-API-Key": self.api_key,
            "Accept": "application/json",
            "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}",
        }
        if extra_headers:
            for k, v in extra_headers.items():
                if k and v:
                    headers[str(k)] = str(v)

        data: bytes | None = None
        if payload is not None:
            data = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                raw_body = resp.read().decode("utf-8", errors="replace")
                return status, _decode_json_body(raw_body)
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 500) or 500)
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_body = ""
            parsed = _decode_json_body(raw_body)
            retry_after = ""
            if getattr(exc, "headers", None) is not None:
                retry_after = str(exc.headers.get("Retry-After") or "").strip()
            parsed.setdefault("ok", False)
            parsed.setdefault("success", False)
            if "error" not in parsed:
                parsed["error"] = {"code": f"http_{status}", "message": f"HTTP {status} from {url}"}
            if status == 401 and "hint" not in parsed:
                parsed["hint"] = f"Check {self.api_key_env}: the API key may be missing, expired, or revoked."
            elif status == 403 and "hint" not in parsed:
                parsed["hint"] = "Check that external_api.enabled is true and this key grants the required scope/ACL."
            if retry_after:
                parsed.setdefault("retry_after_header", retry_after)
            return status, parsed
        except urllib.error.URLError as exc:
            return 503, _structured_client_error(
                "connection_failed",
                f"Cannot reach Memory Companion API at {url}: {exc.reason}. Ensure AstrBot is running locally and external_api.enabled is true.",
            )
        except Exception as exc:
            return 500, _structured_client_error("client_error", str(exc))

    def health(self) -> tuple[int, dict[str, Any]]:
        return self.request_json("GET", "/health")

    def scopes(self) -> tuple[int, dict[str, Any]]:
        return self.request_json("GET", "/scopes")

    def recall(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        return self.request_json("POST", "/recall", dict(arguments))

    def context(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        return self.request_json("POST", "/context", dict(arguments))

    def timeline(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        return self.request_json("POST", "/timeline", dict(arguments))

    def memory_get(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        return self.request_json("POST", "/memory/get", dict(arguments))

    def memory_update(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        body = dict(arguments)
        extra_headers: dict[str, str] = {}
        idem = str(body.get("idempotency_key") or "").strip()
        if idem:
            extra_headers["Idempotency-Key"] = idem
        return self.request_json("POST", "/memory/update", body, extra_headers=extra_headers)

    def people(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        return self.request_json("POST", "/people", dict(arguments))

    def core_blocks(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        body = dict(arguments)
        extra_headers: dict[str, str] = {}
        idem = str(body.get("idempotency_key") or "").strip()
        if idem:
            extra_headers["Idempotency-Key"] = idem
        return self.request_json("POST", "/core-memory", body, extra_headers=extra_headers)

    def remember(self, arguments: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        body = dict(arguments)
        idem = str(body.get("idempotency_key") or "").strip()
        if not idem:
            idem = f"mcp-{uuid.uuid4().hex[:20]}"
            body["idempotency_key"] = idem
        if not body.get("source_harness") and self.source_harness:
            body["source_harness"] = self.source_harness
        return self.request_json(
            "POST",
            "/remember",
            body,
            extra_headers={"Idempotency-Key": idem},
        )


def _decode_json_body(raw: str) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"raw": text[:500]}
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_result(payload: Mapping[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    """Token-optimal MCP 2025-06-18 result: raw unescaped prompt_block in content[0].text + structuredContent."""
    structured = dict(payload)
    prompt_block = structured.get("prompt_block")
    if not is_error and isinstance(prompt_block, str) and prompt_block.strip():
        text_out = prompt_block
    else:
        text_out = json.dumps(structured, ensure_ascii=False, indent=2)
    return {
        "content": [
            {
                "type": "text",
                "text": text_out,
            }
        ],
        "structuredContent": structured,
        "isError": bool(is_error),
    }


def _is_response_error(status: int, body: Mapping[str, Any]) -> bool:
    return status >= 400 or body.get("success") is False or body.get("ok") is False


def handle_jsonrpc_message(
    message: Any,
    client: ExternalMemoryClient,
) -> dict[str, Any] | None:
    """Process one parsed JSON-RPC 2.0 message. Returns None for notifications."""
    if not isinstance(message, Mapping):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

    req_id = message.get("id")
    is_notification = "id" not in message
    method = message.get("method")
    if not isinstance(method, str) or not method:
        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

    params = message.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, Mapping):
        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")

    if method == "initialize":
        requested_version = str(params.get("protocolVersion") or "").strip()
        protocol_version = (
            requested_version if requested_version in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        )
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": {
                    "tools": {},
                    "resources": {},
                    "prompts": {},
                    "logging": {},
                },
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": SERVER_INSTRUCTIONS,
            },
        )

    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None

    if method == "ping":
        return None if is_notification else _jsonrpc_result(req_id, {})

    if method == "logging/setLevel":
        return None if is_notification else _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return (
            None
            if is_notification
            else _jsonrpc_result(req_id, {"tools": build_mcp_tools(read_only=client.read_only)})
        )

    if method == "resources/list":
        return None if is_notification else _jsonrpc_result(req_id, {"resources": list(MCP_RESOURCES)})

    if method == "resources/templates/list":
        return (
            None
            if is_notification
            else _jsonrpc_result(req_id, {"resourceTemplates": list(MCP_RESOURCE_TEMPLATES)})
        )

    if method == "prompts/list":
        return None if is_notification else _jsonrpc_result(req_id, {"prompts": list(MCP_PROMPTS)})

    if method == "prompts/get":
        if is_notification:
            return None
        prompt_name = str(params.get("name") or "").strip()
        prompt_args = params.get("arguments")
        if prompt_args is not None and not isinstance(prompt_args, Mapping):
            return _jsonrpc_error(req_id, -32602, "Invalid params: prompt arguments must be an object")
        prompt_result, err_msg = render_mcp_prompt(prompt_name, prompt_args)
        if prompt_result is None:
            return _jsonrpc_error(req_id, -32602, err_msg)
        return _jsonrpc_result(req_id, prompt_result)

    if method == "resources/read":
        if is_notification:
            return None
        uri = str(params.get("uri") or "").strip()
        if uri == "memory://health":
            status, body = client.health()
        elif uri == "memory://scopes":
            status, body = client.scopes()
        elif uri == "memory://core-memory":
            status, body = client.core_blocks({"action": "list"})
        elif uri == "memory://people":
            status, body = client.people({})
        elif uri.startswith("memory://memory/") and "/" not in uri[len("memory://memory/") :]:
            memory_id = urllib.parse.unquote(uri[len("memory://memory/") :]).strip()
            if not memory_id:
                return _jsonrpc_error(req_id, -32602, f"Unknown resource URI: {uri}")
            status, body = client.memory_get({"memory_id": memory_id})
        elif uri.startswith("memory://person/") and "/" not in uri[len("memory://person/") :]:
            user_id = urllib.parse.unquote(uri[len("memory://person/") :]).strip()
            if not user_id:
                return _jsonrpc_error(req_id, -32602, f"Unknown resource URI: {uri}")
            status, body = client.people({"user_id": user_id})
        else:
            return _jsonrpc_error(req_id, -32602, f"Unknown resource URI: {uri}")
        if _is_response_error(status, body):
            err_msg = str(body.get("message") or f"Failed to read resource {uri} (HTTP {status})")
            return _jsonrpc_error(req_id, -32000, err_msg, data={"http_status": status, **body})
        return _jsonrpc_result(
            req_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(body, ensure_ascii=False, indent=2),
                    }
                ]
            },
        )

    if method == "tools/call":
        if is_notification:
            return None
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            return _jsonrpc_error(req_id, -32602, "Invalid params: tool arguments must be an object")

        if tool_name == "memory_health":
            status, body = client.health()
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_scopes":
            status, body = client.scopes()
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_recall":
            query = str(arguments.get("query") or "").strip()
            if not query:
                return _jsonrpc_result(
                    req_id,
                    _tool_result(_structured_client_error("missing_query", "query is required"), is_error=True),
                )
            status, body = client.recall(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_context":
            status, body = client.context(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_timeline":
            status, body = client.timeline(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_get":
            memory_id = str(arguments.get("memory_id") or arguments.get("id") or "").strip()
            if not memory_id:
                return _jsonrpc_result(
                    req_id,
                    _tool_result(_structured_client_error("missing_memory_id", "memory_id is required"), is_error=True),
                )
            status, body = client.memory_get(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_people":
            status, body = client.people(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_core_blocks":
            action = str(arguments.get("action") or "list").strip().lower()
            if client.read_only and action != "list":
                return _jsonrpc_result(
                    req_id,
                    _tool_result(
                        _structured_client_error(
                            "read_only_mode",
                            "MCP server is running with --read-only; core memory upsert is disabled.",
                        ),
                        is_error=True,
                    ),
                )
            status, body = client.core_blocks(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_remember":
            if client.read_only:
                return _jsonrpc_result(
                    req_id,
                    _tool_result(
                        _structured_client_error(
                            "read_only_mode",
                            "MCP server is running with --read-only; memory_remember is disabled.",
                        ),
                        is_error=True,
                    ),
                )
            content = str(arguments.get("content") or "").strip()
            if not content:
                return _jsonrpc_result(
                    req_id,
                    _tool_result(_structured_client_error("missing_content", "content is required"), is_error=True),
                )
            status, body = client.remember(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        if tool_name == "memory_update":
            if client.read_only:
                return _jsonrpc_result(
                    req_id,
                    _tool_result(
                        _structured_client_error(
                            "read_only_mode",
                            "MCP server is running with --read-only; memory_update is disabled.",
                        ),
                        is_error=True,
                    ),
                )
            memory_id = str(arguments.get("memory_id") or arguments.get("id") or "").strip()
            if not memory_id:
                return _jsonrpc_result(
                    req_id,
                    _tool_result(_structured_client_error("missing_memory_id", "memory_id is required"), is_error=True),
                )
            status, body = client.memory_update(arguments)
            return _jsonrpc_result(
                req_id,
                _tool_result({"http_status": status, **body}, is_error=_is_response_error(status, body)),
            )

        return _jsonrpc_error(req_id, -32601, f"Unknown tool: {tool_name}")

    if is_notification:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


MAX_MCP_FRAME_BYTES = 10 * 1024 * 1024  # 10 MiB hard cap on framed JSON-RPC payload


class _FramedJSONDecodeError(json.JSONDecodeError):
    """JSONDecodeError subclass preserving detected wire framing ('lsp' vs 'ndjson')."""

    def __init__(self, msg: str, doc: str, pos: int, *, framing: str = "ndjson") -> None:
        super().__init__(msg, doc, pos)
        self.framing = framing


def _read_exact_bytes(stream: BinaryIO, length: int) -> bytes:
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_framed_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str, bool]:
    """Read one JSON-RPC message supporting both NDJSON and Content-Length/LSP framing.

    Supports any standard LSP header ordering (e.g. Content-Type before Content-Length),
    validates 0 < Content-Length <= MAX_MCP_FRAME_BYTES, and returns
    (parsed_or_none, framing_mode['ndjson'|'lsp'], eof).
    """
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson", True
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if lowered.startswith(b"content-length:") or lowered.startswith(b"content-type:"):
            headers: dict[str, str] = {}
            header_lines = [stripped]
            while True:
                hdr = stream.readline()
                if not hdr or hdr in {b"\r\n", b"\n"}:
                    break
                hdr_stripped = hdr.strip()
                if hdr_stripped:
                    header_lines.append(hdr_stripped)
            for raw_hdr in header_lines:
                decoded_hdr = raw_hdr.decode("ascii", errors="replace")
                if ":" not in decoded_hdr:
                    raise _FramedJSONDecodeError("Malformed LSP header line", decoded_hdr, 0, framing="lsp")
                h_name, h_val = decoded_hdr.split(":", 1)
                headers[h_name.strip().lower()] = h_val.strip()
            raw_len = headers.get("content-length", "")
            if not raw_len:
                raise _FramedJSONDecodeError("Missing Content-Length header", "", 0, framing="lsp")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise _FramedJSONDecodeError("Invalid Content-Length header", raw_len, 0, framing="lsp") from exc
            if length <= 0 or length > MAX_MCP_FRAME_BYTES:
                raise _FramedJSONDecodeError(
                    f"Content-Length out of bounds (must be 1..{MAX_MCP_FRAME_BYTES})",
                    raw_len,
                    0,
                    framing="lsp",
                )
            body = _read_exact_bytes(stream, length)
            if not body:
                return None, "lsp", True
            if len(body) < length:
                raise _FramedJSONDecodeError("Truncated LSP frame body", "", 0, framing="lsp")
            try:
                decoded_body = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _FramedJSONDecodeError(f"Invalid UTF-8: {exc.reason}", "", 0, framing="lsp") from exc
            try:
                return json.loads(decoded_body), "lsp", False
            except json.JSONDecodeError as exc:
                raise _FramedJSONDecodeError(exc.msg, exc.doc, exc.pos, framing="lsp") from exc
        return json.loads(stripped.decode("utf-8")), "ndjson", False


def write_framed_message(stream: BinaryIO, payload: Mapping[str, Any], *, framing: str = "ndjson") -> None:
    encoded = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(
    client: ExternalMemoryClient,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    last_framing = "ndjson"
    while True:
        try:
            message, framing, eof = read_framed_message(in_stream)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            err_framing = getattr(exc, "framing", last_framing) or last_framing
            if err_framing == "lsp":
                last_framing = "lsp"
            detail = exc.msg if isinstance(exc, json.JSONDecodeError) else f"Invalid UTF-8: {exc.reason}"
            write_framed_message(
                out_stream,
                _jsonrpc_error(None, -32700, f"Parse error: {detail}"),
                framing=err_framing,
            )
            continue
        if eof:
            return 0
        last_framing = framing
        response = handle_jsonrpc_message(message, client)
        if response is not None:
            write_framed_message(out_stream, response, framing=framing)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def build_client_from_env(
    *,
    url_override: str = "",
    api_key_env: str = DEFAULT_API_KEY_ENV,
    astrbot_api_key_env: str = DEFAULT_ASTRBOT_API_KEY_ENV,
    timeout_override: float | None = None,
    read_only: bool = False,
    allow_remote: bool = False,
) -> ExternalMemoryClient:
    url = str(
        url_override
        or os.environ.get("MEMORY_COMPANION_API_URL")
        or os.environ.get("MEMORY_COMPANION_URL")
        or DEFAULT_BASE_URL
    ).strip()
    key_env_name = str(api_key_env or DEFAULT_API_KEY_ENV).strip() or DEFAULT_API_KEY_ENV
    api_key = os.environ.get(key_env_name, "").strip()
    outer_env_name = str(astrbot_api_key_env or DEFAULT_ASTRBOT_API_KEY_ENV).strip() or DEFAULT_ASTRBOT_API_KEY_ENV
    astrbot_api_key = os.environ.get(outer_env_name, "").strip()
    eff_allow_remote = bool(allow_remote) or _env_bool("MEMORY_COMPANION_ALLOW_REMOTE", False)
    eff_read_only = bool(read_only) or _env_bool("MEMORY_COMPANION_READ_ONLY", False)
    source_harness = os.environ.get("MEMORY_COMPANION_SOURCE_HARNESS", "").strip()
    if timeout_override is not None:
        timeout = float(timeout_override)
    else:
        try:
            timeout = float(os.environ.get("MEMORY_COMPANION_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS)))
        except ValueError:
            timeout = DEFAULT_TIMEOUT_SECONDS
    return ExternalMemoryClient(
        base_url=url,
        api_key=api_key,
        api_key_env=key_env_name,
        astrbot_api_key=astrbot_api_key,
        timeout=timeout,
        allow_remote=eff_allow_remote,
        read_only=eff_read_only,
        source_harness=source_harness,
    )


def main(argv: list[str] | None = None) -> int:
    # Ensure Windows UTF-8 safe diagnostics strictly on stderr (zero stdout pollution).
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Zero-dependency MCP stdio bridge for Memory Companion external HTTP API."
    )
    parser.add_argument(
        "--url",
        default="",
        help="Override MEMORY_COMPANION_API_URL / MEMORY_COMPANION_URL (defaults to http://127.0.0.1:18765/external/v1).",
    )
    parser.add_argument(
        "--api-key-env",
        default=DEFAULT_API_KEY_ENV,
        help="Environment variable name storing the mc_sk_... API key (default: MEMORY_COMPANION_API_KEY).",
    )
    parser.add_argument(
        "--astrbot-api-key-env",
        default=DEFAULT_ASTRBOT_API_KEY_ENV,
        help="Optional env var storing outer AstrBot OpenAPI key for proxied mode (default: ASTRBOT_API_KEY).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="HTTP request timeout in seconds (1-120, default: 15).",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Expose read-only tools only and refuse write calls client-side.",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Permit connecting to a non-loopback URL (off by default).",
    )
    args = parser.parse_args(argv)
    try:
        client = build_client_from_env(
            url_override=args.url,
            api_key_env=args.api_key_env,
            astrbot_api_key_env=args.astrbot_api_key_env,
            timeout_override=args.timeout,
            read_only=args.read_only,
            allow_remote=args.allow_remote,
        )
    except ValueError as exc:
        sys.stderr.write(f"[{SERVER_NAME}] configuration error: {exc}\n")
        sys.stderr.flush()
        return 2
    return serve_stdio(client)


if __name__ == "__main__":
    raise SystemExit(main())
