# -*- coding: utf-8 -*-
"""Shared MCP 2025-06-18 JSON-RPC protocol engine for Memory Companion.

Clean-room MIT implementation powering the native Streamable HTTP ``POST /mcp``
endpoint on ``ExternalApiHttpServer``. Delegates every tool call and resource
read through ``dispatch_external_api_request`` so API key scopes, ACLs,
independent read/write rate limits, redaction, idempotency, and audit logging
remain 100% unified across REST and MCP transports.
"""
from __future__ import annotations

import json
import urllib.parse
import uuid
from typing import Any, Mapping

from .external_api import (
    ExternalApiKey,
    ExternalApiStore,
    dispatch_external_api_request,
    read_plugin_version,
)

MCP_SERVER_NAME = "memory-companion-mcp"
MCP_SERVER_VERSION = "1.3.0"
DEFAULT_MCP_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_MCP_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})

MCP_SERVER_INSTRUCTIONS = (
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

MCP_STATIC_RESOURCES: tuple[dict[str, Any], ...] = (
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
    """Build all 10 MCP tool schemas with standard safety annotations (hiding write tools when read_only)."""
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
                    "session_id": {"type": "string", "description": "Optional AstrBot session ID filter."},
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
                "description": "Persist a new long-term memory with automatic secret redaction, idempotency, and near-duplicate suppression (requires write scope).",
                "annotations": dict(_IDEMPOTENT_WRITE_ANNOTATIONS),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "description": "Memory content to store (1-2000 characters)."},
                        "idempotency_key": {"type": "string", "description": "Unique idempotency key (4-128 chars); auto-generated if omitted."},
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
                "description": "Update an authorized memory's content/importance/durability/tags/metadata, mark an open loop resolved, or soft-archive it (requires write scope; homomorphic 404 on unauthorized IDs).",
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


def format_mcp_tool_result(
    payload: Mapping[str, Any],
    *,
    is_error: bool = False,
) -> dict[str, Any]:
    """Token-optimal MCP 2025-06-18 tool result: unescaped prompt_block in content[0].text + structuredContent."""
    structured = dict(payload)
    prompt_block = structured.get("prompt_block")
    if not is_error and isinstance(prompt_block, str) and prompt_block.strip():
        text_out = prompt_block
    else:
        text_out = json.dumps(structured, ensure_ascii=False, indent=2)
    return {
        "content": [{"type": "text", "text": text_out}],
        "structuredContent": structured,
        "isError": bool(is_error),
    }


def resolve_resource_uri(uri: str) -> tuple[str, str, dict[str, Any]] | None:
    """Resolve static and dynamic memory:// resource URIs to (method, endpoint, payload)."""
    raw = str(uri or "").strip()
    if raw == "memory://health":
        return "GET", "/external/v1/health", {}
    if raw == "memory://scopes":
        return "GET", "/external/v1/scopes", {}
    if raw == "memory://core-memory":
        return "POST", "/external/v1/core-memory", {"action": "list"}
    if raw == "memory://people":
        return "POST", "/external/v1/people", {}
    if raw.startswith("memory://memory/"):
        encoded = raw[len("memory://memory/") :]
        if encoded and "/" not in encoded:
            memory_id = urllib.parse.unquote(encoded).strip()
            if memory_id:
                return "POST", "/external/v1/memory/get", {"memory_id": memory_id}
    if raw.startswith("memory://person/"):
        encoded = raw[len("memory://person/") :]
        if encoded and "/" not in encoded:
            user_id = urllib.parse.unquote(encoded).strip()
            if user_id:
                return "POST", "/external/v1/people", {"user_id": user_id}
    return None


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


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _is_dispatch_error(status: int, body: Mapping[str, Any]) -> bool:
    return status >= 400 or body.get("success") is False or body.get("ok") is False


_MCP_TOOL_ROUTES: dict[str, tuple[str, str]] = {
    "memory_health": ("GET", "/external/v1/health"),
    "memory_scopes": ("GET", "/external/v1/scopes"),
    "memory_context": ("POST", "/external/v1/context"),
    "memory_recall": ("POST", "/external/v1/recall"),
    "memory_timeline": ("POST", "/external/v1/timeline"),
    "memory_get": ("POST", "/external/v1/memory/get"),
    "memory_people": ("POST", "/external/v1/people"),
    "memory_core_blocks": ("POST", "/external/v1/core-memory"),
    "memory_remember": ("POST", "/external/v1/remember"),
    "memory_update": ("POST", "/external/v1/memory/update"),
}


def mcp_message_uses_external_dispatch(message: Any) -> bool:
    """Return True only when ``handle_mcp_http_message`` will delegate to ``dispatch_external_api_request``."""
    if not isinstance(message, Mapping) or "id" not in message:
        return False
    method = message.get("method")
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        return False
    if method == "resources/read":
        uri = str(params.get("uri") or "").strip()
        return resolve_resource_uri(uri) is not None
    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if arguments is not None and not isinstance(arguments, Mapping):
            return False
        return tool_name in _MCP_TOOL_ROUTES
    return False


async def handle_mcp_http_message(
    service: Any,
    api_store: ExternalApiStore,
    message: Any,
    *,
    authenticated_key: ExternalApiKey,
    headers: Mapping[str, str],
    remote_addr: str,
    plugin_name: str = "astrbot_plugin_memory_companion",
    server_origin: str = "",
    enforce_control_rate_limit: bool = True,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message over Streamable HTTP POST /mcp.

    Returns ``None`` for JSON-RPC notifications (HTTP 202 Accepted).
    """
    if enforce_control_rate_limit and not mcp_message_uses_external_dispatch(message):
        allowed, _remaining, retry_after = api_store.limiter.consume(
            authenticated_key.id,
            authenticated_key.rate_limit_rpm,
        )
        if not allowed:
            if isinstance(message, Mapping) and "id" not in message:
                return None
            req_id = message.get("id") if isinstance(message, Mapping) else None
            return _jsonrpc_error(
                req_id,
                -32029,
                "请求过于频繁，已触发该 API Key 的令牌桶限流。",
                data={
                    "http_status": 429,
                    "code": "rate_limited",
                    "retry_after": retry_after,
                    "bucket": "read",
                },
            )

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

    read_only = not authenticated_key.has_scope("write")

    if method == "initialize":
        requested_version = str(params.get("protocolVersion") or "").strip()
        protocol_version = (
            requested_version
            if requested_version in SUPPORTED_MCP_PROTOCOL_VERSIONS
            else DEFAULT_MCP_PROTOCOL_VERSION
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
                "serverInfo": {
                    "name": MCP_SERVER_NAME,
                    "version": MCP_SERVER_VERSION,
                    "pluginVersion": read_plugin_version(),
                },
                "instructions": MCP_SERVER_INSTRUCTIONS,
            },
        )

    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None

    if method == "ping":
        return None if is_notification else _jsonrpc_result(req_id, {})

    if method == "logging/setLevel":
        return None if is_notification else _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return None if is_notification else _jsonrpc_result(req_id, {"tools": build_mcp_tools(read_only=read_only)})

    if method == "resources/list":
        return None if is_notification else _jsonrpc_result(req_id, {"resources": list(MCP_STATIC_RESOURCES)})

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

    async def _dispatch(
        http_method: str,
        endpoint: str,
        body: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        merged_headers = dict(headers)
        if extra_headers:
            merged_headers.update(extra_headers)
        res = await dispatch_external_api_request(
            service,
            api_store,
            endpoint=endpoint,
            method=http_method,
            payload=body or {},
            headers=merged_headers,
            remote_addr=remote_addr,
            plugin_name=plugin_name,
            server_origin=server_origin,
        )
        return res.status_code, res.body

    if method == "resources/read":
        if is_notification:
            return None
        uri = str(params.get("uri") or "").strip()
        resolved = resolve_resource_uri(uri)
        if resolved is None:
            return _jsonrpc_error(req_id, -32602, f"Unknown resource URI: {uri}")
        http_method, endpoint, body = resolved
        status, res_body = await _dispatch(http_method, endpoint, body)
        if _is_dispatch_error(status, res_body):
            err_msg = str(res_body.get("message") or f"Failed to read resource {uri} (HTTP {status})")
            return _jsonrpc_error(req_id, -32000, err_msg, data={"http_status": status, **res_body})
        return _jsonrpc_result(
            req_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(res_body, ensure_ascii=False, indent=2),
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

        route = _MCP_TOOL_ROUTES.get(tool_name)
        if route is None:
            return _jsonrpc_error(req_id, -32601, f"Unknown tool: {tool_name}")

        http_method, endpoint = route
        body_dict = dict(arguments)
        extra_headers: dict[str, str] = {}

        if tool_name == "memory_remember":
            idem = str(body_dict.get("idempotency_key") or "").strip()
            if not idem:
                idem = f"mcp-{uuid.uuid4().hex[:20]}"
                body_dict["idempotency_key"] = idem
            extra_headers["Idempotency-Key"] = idem
        elif tool_name in {"memory_core_blocks", "memory_update"}:
            idem = str(body_dict.get("idempotency_key") or "").strip()
            if idem:
                extra_headers["Idempotency-Key"] = idem

        status, res_body = await _dispatch(http_method, endpoint, body_dict, extra_headers=extra_headers)
        payload = {"http_status": status, **res_body}
        return _jsonrpc_result(
            req_id,
            format_mcp_tool_result(payload, is_error=_is_dispatch_error(status, res_body)),
        )

    if is_notification:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


__all__ = [
    "DEFAULT_MCP_PROTOCOL_VERSION",
    "MCP_PROMPTS",
    "MCP_RESOURCE_TEMPLATES",
    "MCP_SERVER_INSTRUCTIONS",
    "MCP_SERVER_NAME",
    "MCP_SERVER_VERSION",
    "MCP_STATIC_RESOURCES",
    "SUPPORTED_MCP_PROTOCOL_VERSIONS",
    "build_mcp_tools",
    "format_mcp_tool_result",
    "handle_mcp_http_message",
    "mcp_message_uses_external_dispatch",
    "render_mcp_prompt",
    "resolve_resource_uri",
]
