from __future__ import annotations

import asyncio
import inspect
import json
import os
import tempfile
import threading
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import ConfigView
from .models import EntityRef, MemoryRecord, clean_text, json_loads, utc_now
from .sensitive_data import redact_sensitive_value


PORTABLE_FORMAT = "astrbot-memory-jsonl"
PORTABLE_VERSION = 1
MAX_PORTABLE_BYTES = 64 * 1024 * 1024
MAX_PORTABLE_RECORDS = 200_000
PORTABLE_EXPORT_PAGE_SIZE = 500
PORTABLE_IMPORT_BATCH_SIZE = 200


PRESETS: dict[str, dict[str, Any]] = {
    "light": {
        "retrieval.mode": "basic",
        "retrieval.embedding_enabled": False,
        "retrieval_advanced.embedding_backfill_enabled": False,
        "knowledge_graph.enabled": False,
        "knowledge_graph.retrieval_expansion_enabled": False,
        "memory_injection.top_k": 4,
        "memory_injection.max_chars": 1400,
        "memory_injection.max_item_chars": 240,
        "context_orchestration.query_mode": "current_message",
        "memory_summary.min_events": 12,
        "memory_summary.trigger_event_count": 24,
    },
    "standard": {
        "retrieval.mode": "auto",
        "retrieval.embedding_enabled": False,
        "retrieval_advanced.embedding_backfill_enabled": True,
        "knowledge_graph.enabled": True,
        "knowledge_graph.retrieval_expansion_enabled": True,
        "memory_injection.top_k": 4,
        "memory_injection.max_chars": 1800,
        "memory_injection.max_item_chars": 240,
        "context_orchestration.query_mode": "current_message",
        "memory_summary.min_events": 8,
        "memory_summary.trigger_event_count": 12,
        "maintenance.memory_decay_enabled": True,
    },
    "companion": {
        "retrieval.mode": "auto",
        "retrieval.embedding_enabled": False,
        "retrieval_advanced.embedding_backfill_enabled": True,
        "knowledge_graph.enabled": True,
        "knowledge_graph.retrieval_expansion_enabled": True,
        "memory_injection.top_k": 8,
        "memory_injection.max_chars": 2400,
        "memory_injection.max_item_chars": 240,
        "context_orchestration.query_mode": "current_message",
        "context_orchestration_advanced.self_timeline_limit": 4,
        "context_orchestration_advanced.user_profile_limit": 2,
        "context_orchestration_advanced.current_window_limit": 3,
        "context_orchestration_advanced.conversation_summary_limit": 3,
        "context_orchestration_advanced.stable_memory_limit": 4,
        "memory_summary.min_events": 8,
        "memory_summary.trigger_event_count": 12,
        "private_companion_bridge.enabled": True,
        "private_companion_bridge.schedule_fast_context_enabled": True,
        "private_companion_bridge.outfit_fast_context_enabled": True,
        "private_companion_bridge.dedupe_prompt_context": True,
        "private_companion_bridge.prefer_memory_companion_memory": True,
        "private_companion_bridge.suppress_self_timeline_when_companion_seen": True,
        "private_companion_bridge.suppress_user_context_when_companion_seen": True,
        "maintenance.memory_decay_enabled": True,
    },
}


PRESET_LABELS = {
    "light": "轻量",
    "standard": "标准",
    "companion": "陪伴",
    "custom": "自定义",
}


CONFLICT_PLUGINS: dict[str, dict[str, str]] = {
    "astrbot_plugin_private_companion": {
        "level": "coordinated",
        "label": "PrivateCompanion",
        "reason": "已提供专用桥接和重复上下文抑制。",
    },
    "astrbot_plugin_livingmemory": {
        "level": "high",
        "label": "LivingMemory",
        "reason": "可能重复捕获、检索并注入长期记忆。",
    },
    "astrbot_plugin_memorix": {
        "level": "high",
        "label": "Memorix",
        "reason": "可能重复维护图谱、向量记忆和提示词注入。",
    },
    "astrbot_plugin_iris_memory": {
        "level": "high",
        "label": "Iris Memory",
        "reason": "可能重复生成画像、图谱和长期记忆注入。",
    },
    "astrbot_plugin_iris_chat_memory": {
        "level": "high",
        "label": "Iris 聊天记忆",
        "reason": "可能重复生成群聊画像和陪伴记忆。",
    },
    "astrbot_plugin_simple_memory": {
        "level": "high",
        "label": "LLM 简单记忆",
        "reason": "可能重复总结并注入长、中、短期记忆。",
    },
    "astrbot_plugin_simple_long_memory": {
        "level": "high",
        "label": "简单长期记忆",
        "reason": "可能重复写入和召回 AstrBot 知识库记忆。",
    },
    "astrbot_plugin_mnemosyne": {
        "level": "high",
        "label": "Mnemosyne",
        "reason": "可能重复执行向量召回和长期记忆注入。",
    },
    "astrbot_plugin_memos_integrator": {
        "level": "high",
        "label": "MemOS 集成",
        "reason": "可能重复捕获和注入持久化对话记忆。",
    },
    "astrbot_plugin_openviking_memory": {
        "level": "high",
        "label": "OpenViking Memory",
        "reason": "可能重复自动捕获、语义召回和跨空间注入。",
    },
    "astrbot_plugin_memory": {
        "level": "high",
        "label": "astrbot_plugin_memory",
        "reason": "可能重复维护画像、历史、备忘录和持久记忆。",
    },
    "astrbot_plugin_engram": {
        "level": "high",
        "label": "Engram",
        "reason": "可能重复运行长期记忆捕获和注入链。",
    },
    "astrbot_plugin_livelystate": {
        "level": "medium",
        "label": "角色状态记忆",
        "reason": "角色状态可能与 Bot 自我时间线或当前状态提示重复。",
    },
    "emotionai-pro": {
        "level": "medium",
        "label": "EmotionAI-Pro",
        "reason": "情绪和关系阶段可能被两个插件同时注入。",
    },
    "astrbot_plugin_angel_memory": {
        "level": "medium",
        "label": "天使之魂",
        "reason": "人格演化与自主记忆可能和陪伴记忆重复。",
    },
    "astrbot_plugin_self_evolution": {
        "level": "medium",
        "label": "自我进化",
        "reason": "人格演化和记忆沉淀可能重复进入提示词。",
    },
    "astrbot_plugin_xnbot": {
        "level": "medium",
        "label": "XNBot",
        "reason": "自带聊天流、记忆和状态系统，可能接管同一回复链。",
    },
}


def apply_preset(raw: dict[str, Any], name: str) -> dict[str, Any]:
    preset = clean_text(name, 40).lower()
    values = PRESETS.get(preset)
    if values is None:
        raise ValueError("preset must be light, standard or companion")
    for dotted, value in values.items():
        _set_dotted(raw, dotted, value)
    return {
        "preset": preset,
        "label": PRESET_LABELS[preset],
        "changed": dict(values),
        "preserved": [
            "memory_summary.provider_id",
            "memory_summary.fallback_provider_id",
            "memory_summary.private_provider_id",
            "memory_summary.private_fallback_provider_id",
            "memory_summary.group_provider_id",
            "memory_summary.group_fallback_provider_id",
            "retrieval.embedding_provider_id",
            "retrieval.rerank_provider_id",
        ],
    }


def detect_preset(config: ConfigView) -> str:
    for name, values in PRESETS.items():
        if all(config.get(dotted, object()) == expected for dotted, expected in values.items()):
            return name
    return "custom"


def persist_runtime_config(raw: dict[str, Any], updates: dict[str, Any]) -> str:
    save_config = getattr(raw, "save_config", None)
    if not callable(save_config):
        raise RuntimeError("AstrBot plugin configuration saving is unavailable")

    previous = dict(raw)
    raw.update(updates)
    try:
        save_config()
    except Exception:
        raw.clear()
        raw.update(previous)
        raise
    return str(getattr(raw, "config_path", ""))


async def persist_runtime_config_async(raw: dict[str, Any], updates: dict[str, Any]) -> str:
    """Persist runtime config off the event loop via save_config_async() or asyncio.to_thread()."""
    save_config_async = getattr(raw, "save_config_async", None)
    save_config = getattr(raw, "save_config", None)
    if not callable(save_config_async) and not callable(save_config):
        raise RuntimeError("AstrBot plugin configuration saving is unavailable")

    previous = dict(raw)
    raw.update(updates)
    try:
        if callable(save_config_async):
            await save_config_async()
        else:
            await asyncio.to_thread(save_config)
    except Exception:
        raw.clear()
        raw.update(previous)
        raise
    return str(getattr(raw, "config_path", ""))


def scan_plugin_conflicts(plugin_root: Path) -> list[dict[str, Any]]:
    plugins_dir = Path(plugin_root).resolve().parent
    if not plugins_dir.exists():
        return []
    found: list[dict[str, Any]] = []
    for path in plugins_dir.iterdir():
        if not path.is_dir():
            continue
        key = path.name.lower()
        definition = CONFLICT_PLUGINS.get(key)
        if definition is None:
            continue
        found.append(
            {
                "plugin_dir": path.name,
                "label": definition["label"],
                "level": definition["level"],
                "reason": definition["reason"],
                "enabled": None,
                "note": "检测到插件目录，未确认 AstrBot 运行时是否已启用。",
            }
        )
    rank = {"high": 0, "medium": 1, "coordinated": 2}
    found.sort(key=lambda item: (rank.get(str(item.get("level")), 9), str(item.get("label"))))
    return found


_AUTH_ROLE_LABELS = {"embedding": "Embedding（向量）", "rerank": "Rerank（重排）", "summary": "总结模型（Summary）"}
_AUTH_ERRORS_LOCK = threading.Lock()


def extract_auth_status_code(error: BaseException | None) -> int | None:
    cur: BaseException | None = error
    for _ in range(3):
        if cur is None:
            break
        resp = getattr(cur, "response", None)
        vals = [getattr(cur, a, None) for a in ("status_code", "status", "http_status", "code")] + ([getattr(resp, a, None) for a in ("status_code", "status")] if resp is not None else [])
        for val in vals:
            if isinstance(val, int) and not isinstance(val, bool) and val in (401, 403):
                return val
            if isinstance(val, str) and val.strip() in ("401", "403"):
                return int(val.strip())
        nxt = getattr(cur, "__cause__", None)
        cur = nxt if isinstance(nxt, BaseException) and nxt is not cur else None
    return None


def extract_provider_api_base_host(provider: Any) -> str:
    if provider is None:
        return ""
    cfg = getattr(provider, "provider_config", None)
    urls = ([cfg.get(k) if isinstance(cfg, Mapping) else getattr(cfg, k, None) for k in ("api_base", "base_url", "rerank_api_base", "embedding_api_base")] if cfg is not None else []) + [getattr(provider, "api_base", None), getattr(provider, "base_url", None), getattr(getattr(provider, "client", None), "base_url", None)]
    for raw in urls:
        if text := clean_text(raw, 320):
            try:
                if host := (urlparse(text if "://" in text else f"https://{text}").hostname or "").strip().lower().rstrip("."):
                    return host
            except ValueError:
                pass
    return ""


def is_siliconflow_host(host: str) -> bool:
    norm = clean_text(host, 200).lower().rstrip(".")
    return norm == "siliconflow.cn" or norm.endswith(".siliconflow.cn")


def observe_provider_auth_status(service: Any, role: str, *, provider_id: str = "", provider: Any = None, error: BaseException | None = None, reload_check_only: bool = False) -> dict[str, Any] | None:
    if service is None or role not in _AUTH_ROLE_LABELS or not hasattr(service, "__dict__"):
        return None
    pid, obj_id = clean_text(provider_id, 160) or "<auto>", (id(provider) if provider is not None else None)
    with _AUTH_ERRORS_LOCK:
        bucket = service.__dict__.setdefault("_provider_auth_errors", {})
        old = bucket.get(role)
        if isinstance(old, dict) and obj_id is not None and (old.get("provider_obj_id") not in (None, obj_id) or (pid != "<auto>" and old.get("provider_id") not in ("", "<auto>", pid))):
            bucket.pop(role, None)
        if reload_check_only:
            return None
        if error is None:
            bucket.pop(role, None)
            return None
        if (code := extract_auth_status_code(error)) is None:
            return None
        bucket[role] = {"provider_id": pid, "status_code": code, "api_base_host": extract_provider_api_base_host(provider), "occurred_at": utc_now(), "provider_obj_id": obj_id}
        return dict(bucket[role])


async def _collect_provider_auth_diagnostics(service: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    with _AUTH_ERRORS_LOCK:
        raw = service.__dict__.get("_provider_auth_errors") if hasattr(service, "__dict__") else None
        snap = {k: dict(v) for k, v in raw.items() if isinstance(v, Mapping)} if isinstance(raw, dict) else {}
    active, warnings = {}, []
    for role, label in _AUTH_ROLE_LABELS.items():
        entry = snap.get(role)
        if not entry or entry.get("status_code") not in (401, 403):
            continue
        oid, pid = entry.get("provider_obj_id"), clean_text(entry.get("provider_id"), 160) or "<auto>"
        if oid is not None:
            try:
                res = None
                if role in ("rerank", "embedding"):
                    fn = getattr(service, f"_{role}_provider_by_id" if pid != "<auto>" else f"_first_{role}_provider", None)
                    res = fn(pid) if (pid != "<auto>" and callable(fn)) else (fn() if callable(fn) else None)
                elif pid not in ("<auto>", "<default>", "configured", "current"):
                    ctx = getattr(service, "context", None)
                    imap = getattr(getattr(ctx, "provider_manager", None), "inst_map", None)
                    res = imap[pid] if isinstance(imap, Mapping) and pid in imap else (ctx.get_provider_by_id(pid) if callable(getattr(ctx, "get_provider_by_id", None)) else None)
                val = await res if inspect.isawaitable(res) else res
                live = val[0] if isinstance(val, tuple) and val else val
                alive = getattr(service, "_is_provider_session_alive", None)
                if live is not None and (not callable(alive) or alive(live)) and id(live) != oid:
                    with _AUTH_ERRORS_LOCK:
                        if isinstance(b := service.__dict__.get("_provider_auth_errors"), dict) and b.get(role, {}).get("provider_obj_id") == oid:
                            b.pop(role, None)
                    continue
            except Exception:
                pass
        host, code = str(entry.get("api_base_host") or ""), int(entry["status_code"])
        active[role] = {"provider_id": pid, "status_code": code, "api_base_host": host, "occurred_at": str(entry.get("occurred_at") or "")}
        sf_note = " 提示：硅基流动旧版 API Key 将于 2027-01-01 停用，若仍在使用旧 Key 请及时生成新版 Key 并在 AstrBot 替换。" if is_siliconflow_host(host) else ""
        warnings.append(f"最近一次 {label} 调用鉴权失败（HTTP {code}，Provider：{pid}），请检查 AstrBot 对应供应商的 API Key 有效性、权限与有效期。{sf_note}")
    return active, warnings


async def build_operational_report(service: Any) -> dict[str, Any]:
    stats = await service.store.stats()
    token = service.token_usage_summary()
    totals = token.get("totals") if isinstance(token.get("totals"), dict) else {}
    cache = dict(getattr(service, "_retrieval_result_cache_stats", {}) or {})
    hits = _int(cache.get("hits"))
    misses = _int(cache.get("misses"))
    requests = hits + misses
    calls = _int(totals.get("calls"))
    elapsed_ms = _int(totals.get("elapsed_ms"))
    conflicts = scan_plugin_conflicts(service.plugin_root)
    high_conflicts = [item for item in conflicts if item.get("level") == "high"]
    mode = clean_text(service.config.get("retrieval.mode", "auto"), 40) or "auto"
    embedding_enabled = service.config.bool("retrieval.embedding_enabled", False)
    rerank_diag: dict[str, Any] = {}
    diagnose_rerank = getattr(service, "diagnose_rerank_provider_status", None)
    if callable(diagnose_rerank):
        try:
            rerank_diag = dict(await diagnose_rerank() or {})
        except Exception:
            rerank_diag = {}
    rerank_reason = clean_text(rerank_diag.get("reason"), 60)
    configured_rerank_id = clean_text(service.config.get("retrieval.rerank_provider_id", ""), 160)
    warnings: list[str] = []
    if high_conflicts:
        warnings.append(f"检测到 {len(high_conflicts)} 个高风险记忆插件目录，请确认未重复启用注入。")
    if rerank_reason == "no_rerank_configured":
        warnings.append("当前检索模式启用了 Rerank，但 AstrBot 尚未配置任何可用重排 Provider；召回将回退 basic。")
    elif rerank_reason == "rerank_disabled_in_astrbot":
        warnings.append("指定的 Rerank Provider 在 AstrBot 模型配置中处于未启用状态（enable=false）；召回将回退 basic。")
    elif rerank_reason == "rerank_session_terminated":
        warnings.append("检测到已失效的旧 Rerank Provider 会话（热重载残留），当前无存活重排实例；请检查 AstrBot 重排 Provider 状态。")
    elif rerank_reason == "rerank_id_not_found":
        warnings.append(f"配置的重排 Provider ID（{configured_rerank_id}）未匹配任何存活实例；请在记忆面板下拉列表中选择正式 Provider ID。")
    elif rerank_reason == "rerank_model_ambiguous":
        warnings.append(f"配置的重排标识（{configured_rerank_id}）同时匹配到多个重排模型，请改填唯一的 Provider ID。")
    elif rerank_reason == "ready_via_model_name":
        resolved_id = clean_text(rerank_diag.get("resolved_provider_id"), 160)
        warnings.append(f"当前通过模型名兼容命中了重排 Provider（{resolved_id}），建议将 rerank_provider_id 改为正式 ID。")
    elif mode == "rerank" and not configured_rerank_id and not rerank_diag:
        warnings.append("当前强制 rerank 但未指定 Provider；将尝试自动探测，失败时回退 basic。")
    if embedding_enabled and not clean_text(service.config.get("retrieval.embedding_provider_id", ""), 160):
        warnings.append("Embedding 已启用但未指定 Provider，将依赖自动发现。")
    if calls <= 0:
        warnings.append("还没有模型调用统计，Token 与耗时结论暂无样本。")
    recovery_failure = (stats.get("wal") or {}).get("last_recovery_failure") or {}
    if isinstance(recovery_failure, dict) and recovery_failure:
        diagnostics = recovery_failure.get("diagnostics") or {}
        hint = clean_text(diagnostics.get("hint"), 400)
        reason = clean_text(recovery_failure.get("reason"), 80) or "database_unavailable"
        warnings.append(
            "记忆库最近一次写入被拒绝（原因码：%s）。%s"
            % (reason, hint or "请在面板重试，或检查数据目录权限与占用情况。")
        )
    auth_errors, auth_warnings = await _collect_provider_auth_diagnostics(service)
    warnings.extend(auth_warnings)
    return {
        "preset": detect_preset(service.config),
        "preset_label": PRESET_LABELS[detect_preset(service.config)],
        "retrieval": {
            "mode": mode,
            "embedding_enabled": embedding_enabled,
            "zero_external_retrieval_calls": mode == "basic" and not embedding_enabled,
            "last_path": dict(getattr(service, "_last_retrieval_path_info", {}) or {}),
            "rerank_diagnostics": rerank_diag,
        },
        "cache": {
            **cache,
            "requests": requests,
            "hit_rate": round(hits / requests, 4) if requests else None,
            "entries": len(getattr(service, "_retrieval_result_cache", {}) or {}),
        },
        "model_usage": {
            "calls": calls,
            "success": _int(totals.get("success")),
            "errors": _int(totals.get("errors")),
            "total_tokens": _int(totals.get("total_tokens")),
            "reported_tokens": _int(totals.get("reported_tokens")),
            "estimated_tokens": _int(totals.get("estimated_tokens")),
            "estimated_calls": _int(totals.get("estimated_calls")),
            "average_elapsed_ms": round(elapsed_ms / calls, 2) if calls else None,
            "by_task": token.get("by_task") if isinstance(token.get("by_task"), dict) else {},
        },
        "memory": stats,
        "conflicts": conflicts,
        "auth_errors": auth_errors,
        "warnings": warnings,
        "benchmark_note": "不同插件尚未在同一模型、数据集和硬件下比较。",
    }


class PortableMemoryArchive:
    """Export/import portable JSONL archives.

    P5: import/export entry points accept a caller supplied path.  Until now
    only the config writer constrained paths, so a page API caller could point
    the importer at any file on disk.  allowed_roots keeps archives inside the
    plugin data directory (and its parent, so a backup exported to a sibling
    directory stays importable) while still allowing callers to widen the set
    explicitly.
    """

    def __init__(
        self,
        store: Any,
        data_dir: Path,
        allowed_roots: tuple[Path, ...] | None = None,
    ):
        self.store = store
        self.data_dir = Path(data_dir)
        self.export_dir = self.data_dir / "exports"
        if allowed_roots is None:
            allowed_roots = (self.data_dir, self.data_dir.parent)
        self.allowed_roots = tuple(Path(root).expanduser() for root in allowed_roots)

    def _resolved_root(self, root: Path) -> Path | None:
        try:
            return Path(root).expanduser().resolve(strict=False)
        except OSError:
            return None

    def _is_inside_allowed_roots(self, resolved: Path) -> bool:
        for root in self.allowed_roots:
            base = self._resolved_root(root)
            if base is None:
                continue
            if resolved == base or base in resolved.parents:
                return True
        return False

    @staticmethod
    def _clean_path_input(path: str) -> str:
        raw = clean_text(path, 1024)
        while len(raw) >= 2 and (
            (raw[0] == raw[-1] and raw[0] in {'"', "'"})
            or (raw[0] == "“" and raw[-1] == "”")
            or (raw[0] == "‘" and raw[-1] == "’")
        ):
            raw = raw[1:-1].strip()
        return raw

    def _allowed_roots_hint(self) -> str:
        roots: list[str] = []
        for root in self.allowed_roots:
            resolved = self._resolved_root(root)
            if resolved is None:
                continue
            label = str(resolved)
            if label not in roots:
                roots.append(label)
        return "；".join(roots[:2]) or str(self.data_dir)

    def _resolve_source_path(self, path: str) -> Path:
        """Resolve an archive path and refuse anything outside allowed roots."""
        raw = self._clean_path_input(path)
        if not raw:
            raise ValueError("请填写可移植档案路径（portable archive path is required）")
        if ".." in Path(raw.replace(chr(92), "/")).parts:
            raise ValueError("路径不能包含上级目录跳转（.. / two dots）")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            # Relative archive paths are resolved against the plugin data dir,
            # never against whatever cwd the bot process happens to run in.
            candidate = self.data_dir / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise ValueError(
                f"路径无法解析（portable archive path cannot be resolved）: {clean_text(exc, 120)}"
            ) from exc
        if not self._is_inside_allowed_roots(resolved):
            raise ValueError(
                f"路径超出允许的插件数据目录范围（outside the plugin data directory），请将档案放到以下目录后重试：{self._allowed_roots_hint()}"
            )
        return resolved

    async def export(self) -> dict[str, Any]:
        stats = await self.store.stats()
        acl_rules = await self.store.list_acl_rules()
        acl_policies = await self.store.list_acl_policies()
        counts = {
            "memory": int(stats.get("total_memories") or 0),
            "identity": int(stats.get("identities") or 0),
            "relationship": int(stats.get("relationships") or 0),
            "timeline": int(stats.get("timeline_events") or 0),
            "acl_rule": len(acl_rules),
            "acl_policy": len(acl_policies),
        }
        now = datetime.now(timezone.utc)
        self.export_dir.mkdir(parents=True, exist_ok=True)
        path = self.export_dir / f"memory-companion-{now.strftime('%Y%m%d-%H%M%S')}.jsonl"
        header = {
            "record_type": "header",
            "format": PORTABLE_FORMAT,
            "version": PORTABLE_VERSION,
            "plugin": "astrbot_plugin_memory_companion",
            "exported_at": now.isoformat(timespec="seconds"),
            "encoding": "utf-8",
            "counts": counts,
            "excluded": ["memory_embeddings", "injection_logs", "provider_credentials"],
        }
        fd, temp_name = tempfile.mkstemp(suffix=".tmp", prefix=path.stem, dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                self._write_line(handle, header)
                for record_type, loader, normalizer in (
                    ("memory", self.store.list_memories, self._memory_payload),
                    ("identity", self.store.list_identities, self._normalized_row),
                    ("relationship", self.store.list_relationships, self._normalized_row),
                    ("timeline", self.store.recent_timeline, self._normalized_row),
                ):
                    offset = 0
                    while True:
                        rows = await loader(limit=PORTABLE_EXPORT_PAGE_SIZE, offset=offset)
                        if not rows:
                            break
                        for row in rows:
                            self._write_line(
                                handle,
                                {"record_type": record_type, "data": normalizer(row)},
                            )
                        offset += len(rows)
                        if len(rows) < PORTABLE_EXPORT_PAGE_SIZE:
                            break
                for kind, rows in (("acl_rule", acl_rules), ("acl_policy", acl_policies)):
                    for row in rows:
                        self._write_line(handle, {"record_type": kind, "data": self._normalized_row(row)})
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return {"path": str(path), "counts": counts, "format": PORTABLE_FORMAT, "version": PORTABLE_VERSION}

    def preview(self, path: str) -> dict[str, Any]:
        resolved = self._resolve_source_path(path)
        header, records = self._read(str(resolved))
        counts = Counter(str(item.get("record_type") or "unknown") for item in records)
        return {
            "path": str(resolved),
            "format": header.get("format"),
            "version": header.get("version"),
            "exported_at": header.get("exported_at"),
            "counts": dict(counts),
            "total_records": len(records),
            "valid": True,
        }

    async def import_data(self, path: str) -> dict[str, Any]:
        resolved = self._resolve_source_path(path)
        header, records = self._read(str(resolved))
        preview_counts = Counter(str(item.get("record_type") or "unknown") for item in records)
        backup = await self.store.backup_async(".before_portable_import")
        batch_id = await self.store.add_import_batch(
            source_plugin=clean_text(header.get("plugin"), 120) or "portable_jsonl",
            source_path=str(resolved),
            mode=f"portable_v{PORTABLE_VERSION}",
            stats={"preview_counts": dict(preview_counts)},
        )
        imported: Counter[str] = Counter()
        skipped: Counter[str] = Counter()
        errors: list[str] = []
        ops: list[dict[str, Any]] = []
        for index, item in enumerate(records, start=2):
            kind = clean_text(item.get("record_type"), 40)
            data = item.get("data")
            if not isinstance(data, dict):
                skipped[kind or "unknown"] += 1
                continue
            try:
                op = self._import_operation(kind, data, batch_id)
            except Exception as exc:
                skipped[kind or "unknown"] += 1
                if len(errors) < 20:
                    errors.append(f"line {index}: {type(exc).__name__}: {clean_text(exc, 180)}")
                continue
            if op is None:
                skipped[kind or "unknown"] += 1
                continue
            op["line"] = index
            ops.append(op)
        # 批量写入：分批单事务一次 commit，避免每条记录一个独立事务 + fsync。
        for start in range(0, len(ops), PORTABLE_IMPORT_BATCH_SIZE):
            chunk = ops[start : start + PORTABLE_IMPORT_BATCH_SIZE]
            results = await self.store.import_batch_ops(chunk)
            for op, result in zip(chunk, results):
                op_kind = op["kind"]
                if result.get("ok"):
                    imported[op_kind] += 1
                    continue
                skipped[op_kind] += 1
                if len(errors) < 20:
                    code = result.get("code") or "import_op_error"
                    message = clean_text(result.get("error"), 180)
                    detail = f": {message}" if message else ""
                    errors.append(f"line {op.get('line')}: {code}{detail}")
        return {
            "path": str(resolved),
            "backup": str(backup),
            "batch_id": batch_id,
            "imported": dict(imported),
            "skipped": dict(skipped),
            "errors": errors,
        }

    def _import_operation(
        self, kind: str, data: dict[str, Any], batch_id: str
    ) -> dict[str, Any] | None:
        """把一条导入记录转换为批量写入 op；无法导入的记录返回 None。"""
        if kind == "memory":
            record = self._memory_record(data, batch_id)
            if not record.content:
                return None
            return {"kind": "memory", "record": record}
        if kind == "identity":
            return {
                "kind": "identity",
                "params": {
                    "platform": clean_text(data.get("platform"), 80),
                    "entity": EntityRef(
                        kind=clean_text(data.get("entity_kind"), 40) or "user",
                        id=clean_text(data.get("entity_id"), 120),
                        name=clean_text(data.get("display_name"), 80),
                        role=clean_text(data.get("role"), 80) or "unknown",
                    ),
                    "aliases": self._list(data.get("aliases")),
                    "profile": self._dict(data.get("profile")),
                    "confidence": self._float(data.get("confidence"), 0.6),
                },
            }
        if kind == "relationship":
            return {
                "kind": "relationship",
                "params": {
                    "subject": EntityRef(
                        kind=clean_text(data.get("subject_kind"), 40),
                        id=clean_text(data.get("subject_id"), 120),
                        name=clean_text(data.get("subject_name"), 80),
                    ),
                    "object": EntityRef(
                        kind=clean_text(data.get("object_kind"), 40),
                        id=clean_text(data.get("object_id"), 120),
                        name=clean_text(data.get("object_name"), 80),
                    ),
                    "relation_type": clean_text(data.get("relation_type"), 80),
                    "scope": clean_text(data.get("scope"), 40),
                    "session_id": clean_text(data.get("session_id"), 200),
                    "group_id": clean_text(data.get("group_id"), 120),
                    "visibility": clean_text(data.get("visibility"), 40) or "internal",
                    "evidence": clean_text(data.get("evidence"), 1000),
                    "confidence": self._float(data.get("confidence"), 0.6),
                    "review_status": clean_text(data.get("review_status"), 40) or "auto",
                    "source_memory_id": clean_text(data.get("source_memory_id"), 120),
                    "metadata": self._dict(data.get("metadata")),
                },
            }
        if kind == "timeline":
            metadata = self._dict(data.get("metadata"))
            metadata.setdefault("message_id", clean_text(data.get("message_id") or data.get("id"), 120))
            metadata["portable_import_batch_id"] = batch_id
            return {
                "kind": "timeline",
                "params": {
                    "event_type": clean_text(data.get("event_type"), 80),
                    "session_id": clean_text(data.get("session_id"), 200),
                    "scope": clean_text(data.get("scope"), 40),
                    "subject_id": clean_text(data.get("subject_id"), 120),
                    "object_id": clean_text(data.get("object_id"), 120),
                    "content": clean_text(data.get("content"), 4000),
                    "metadata": metadata,
                    "occurred_at": clean_text(data.get("occurred_at"), 80),
                },
                "summarize": bool(clean_text(data.get("summarized_at"), 80)),
            }
        if kind == "acl_rule":
            return {
                "kind": "acl_rule",
                "params": {
                    "owner_scope": clean_text(data.get("owner_scope"), 40),
                    "owner_id": clean_text(data.get("owner_id"), 160),
                    "reader_scope": clean_text(data.get("reader_scope"), 40),
                    "reader_id": clean_text(data.get("reader_id"), 160),
                    "effect": clean_text(data.get("effect"), 20) or "allow",
                    "enabled": bool(data.get("enabled", True)),
                    "note": clean_text(data.get("note"), 300),
                },
            }
        if kind == "acl_policy":
            policy_values = {
                "window_scope": clean_text(data.get("window_scope"), 40),
                "window_id": clean_text(data.get("window_id"), 160),
                "read_mode": clean_text(data.get("read_mode"), 20),
                "share_mode": clean_text(data.get("share_mode"), 20),
            }
            for feature in ("capture_enabled", "recall_enabled"):
                if feature in data:
                    policy_values[feature] = data.get(feature)
            return {"kind": "acl_policy", "params": policy_values}
        return None

    @staticmethod
    def _write_line(handle: Any, payload: dict[str, Any]) -> None:
        safe_payload = redact_sensitive_value(payload)
        handle.write(json.dumps(safe_payload, ensure_ascii=False, separators=(",", ":")) + "\n")

    @staticmethod
    def _normalized_row(row: dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        for key in ("metadata", "aliases", "profile"):
            if key in result:
                fallback: Any = [] if key == "aliases" else {}
                result[key] = json_loads(result[key], fallback) if isinstance(result[key], str) else result[key]
        return redact_sensitive_value(result)

    @staticmethod
    def _memory_payload(memory: MemoryRecord) -> dict[str, Any]:
        return redact_sensitive_value({
            "id": memory.id,
            "memory_type": memory.memory_type,
            "subject": {"kind": memory.subject.kind, "id": memory.subject.id, "name": memory.subject.name, "role": memory.subject.role},
            "object": {"kind": memory.object.kind, "id": memory.object.id, "name": memory.object.name, "role": memory.object.role},
            "scope": memory.scope,
            "session_id": memory.session_id,
            "platform": memory.platform,
            "message_id": memory.message_id,
            "group_id": memory.group_id,
            "visibility": memory.visibility,
            "sayability": memory.sayability,
            "reality_level": memory.reality_level,
            "lifecycle": memory.lifecycle,
            "content": memory.content,
            "evidence": memory.evidence,
            "confidence": memory.confidence,
            "importance": memory.importance,
            "review_status": memory.review_status,
            "tags": memory.tags,
            "metadata": memory.metadata,
            "created_at": memory.created_at,
            "updated_at": memory.updated_at,
            "occurred_at": memory.occurred_at,
            "last_accessed_at": memory.last_accessed_at,
            "access_count": memory.access_count,
            "last_injected_at": memory.last_injected_at,
            "injection_count": memory.injection_count,
            "reinforcement_score": memory.reinforcement_score,
            "source_plugin": memory.source_plugin,
            "content_fingerprint": memory.content_fingerprint,
            "merged_count": memory.merged_count,
            "supersedes_id": memory.supersedes_id,
        })

    @classmethod
    def _memory_record(cls, data: dict[str, Any], batch_id: str) -> MemoryRecord:
        subject = cls._dict(data.get("subject"))
        object_ = cls._dict(data.get("object"))
        return MemoryRecord(
            id=clean_text(data.get("id"), 120),
            memory_type=clean_text(data.get("memory_type"), 80) or "imported_memory",
            subject=EntityRef(
                kind=clean_text(subject.get("kind"), 40) or "user",
                id=clean_text(subject.get("id"), 120),
                name=clean_text(subject.get("name"), 80),
                role=clean_text(subject.get("role"), 80) or "unknown",
            ),
            object=EntityRef(
                kind=clean_text(object_.get("kind"), 40) or "session",
                id=clean_text(object_.get("id"), 120),
                name=clean_text(object_.get("name"), 80),
                role=clean_text(object_.get("role"), 80) or "unknown",
            ),
            scope=clean_text(data.get("scope"), 40),
            session_id=clean_text(data.get("session_id"), 200),
            platform=clean_text(data.get("platform"), 80),
            message_id=clean_text(data.get("message_id"), 120),
            group_id=clean_text(data.get("group_id"), 120),
            visibility=clean_text(data.get("visibility"), 40) or "internal",
            sayability=clean_text(data.get("sayability"), 40) or "indirect",
            reality_level=clean_text(data.get("reality_level"), 60) or "imported_summary",
            lifecycle=clean_text(data.get("lifecycle"), 60) or "stable_memory",
            content=clean_text(data.get("content"), 4000),
            evidence=clean_text(data.get("evidence"), 4000),
            confidence=cls._float(data.get("confidence"), 0.5),
            importance=cls._float(data.get("importance"), 0.3),
            review_status=clean_text(data.get("review_status"), 40) or "auto",
            tags=cls._list(data.get("tags")),
            metadata=cls._dict(data.get("metadata")),
            created_at=clean_text(data.get("created_at"), 80),
            updated_at=clean_text(data.get("updated_at"), 80),
            occurred_at=clean_text(data.get("occurred_at"), 80),
            last_accessed_at=clean_text(data.get("last_accessed_at"), 80),
            access_count=_int(data.get("access_count")),
            last_injected_at=clean_text(data.get("last_injected_at"), 80),
            injection_count=max(0, _int(data.get("injection_count"))),
            reinforcement_score=cls._float(data.get("reinforcement_score"), 0.0),
            source_plugin=clean_text(data.get("source_plugin"), 120) or "portable_import",
            import_batch_id=batch_id,
            content_fingerprint=clean_text(data.get("content_fingerprint"), 80),
            merged_count=max(1, _int(data.get("merged_count"), 1)),
            supersedes_id=clean_text(data.get("supersedes_id"), 120),
        )

    @staticmethod
    def _list(value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        parsed = json_loads(value, []) if isinstance(value, str) else []
        return parsed if isinstance(parsed, list) else []

    @staticmethod
    def _dict(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        parsed = json_loads(value, {}) if isinstance(value, str) else {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _float(value: Any, default: float) -> float:
        try:
            return max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _read(path: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_file():
            raise ValueError("portable archive not found")
        size = resolved.stat().st_size
        if size <= 0 or size > MAX_PORTABLE_BYTES:
            raise ValueError("portable archive must be between 1 byte and 64 MiB")
        if resolved.suffix.lower() == ".json":
            try:
                candidate = json.loads(resolved.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                candidate = None
            metadata = candidate.get("metadata") if isinstance(candidate, dict) else None
            if (
                isinstance(metadata, dict)
                and clean_text(metadata.get("name"), 80) == "QQChatExporter"
                and isinstance(candidate.get("messages"), list)
            ):
                raise ValueError(
                    "QQChatExporter 聊天记录 JSON 请在“历史聊天导入 → 文件导入”中选择；"
                    "可移植数据只用于本插件导出的 JSONL 档案"
                )
        records: list[dict[str, Any]] = []
        header: dict[str, Any] = {}
        with resolved.open("r", encoding="utf-8-sig") as handle:
            for line_number, raw in enumerate(handle, start=1):
                if not raw.strip():
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"invalid JSON on line {line_number}: {exc.msg}") from exc
                if not isinstance(item, dict):
                    raise ValueError(f"line {line_number} must be an object")
                if not header:
                    header = item
                    if item.get("record_type") != "header" or item.get("format") != PORTABLE_FORMAT:
                        raise ValueError("unsupported portable archive header")
                    if int(item.get("version") or 0) != PORTABLE_VERSION:
                        raise ValueError("unsupported portable archive version")
                    continue
                records.append(item)
                if len(records) > MAX_PORTABLE_RECORDS:
                    raise ValueError(
                        f"portable archive has more than {MAX_PORTABLE_RECORDS} records"
                    )
        if not header:
            raise ValueError("portable archive header is missing")
        declared_counts = header.get("counts")
        if isinstance(declared_counts, dict):
            actual_counts = Counter(str(item.get("record_type") or "unknown") for item in records)
            supported_types = {"memory", "identity", "relationship", "timeline", "acl_rule", "acl_policy"}
            for kind in supported_types.intersection(declared_counts):
                try:
                    expected = int(declared_counts[kind])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"portable archive count for {kind} is invalid") from exc
                actual = int(actual_counts.get(kind) or 0)
                if expected < 0 or actual != expected:
                    raise ValueError(
                        f"portable archive record count mismatch for {kind}: expected {expected}, got {actual}; "
                        "archive may be truncated"
                    )
        return header, records


def _set_dotted(raw: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    target = raw
    for part in parts[:-1]:
        child = target.get(part)
        if not isinstance(child, dict):
            child = {}
            target[part] = child
        target = child
    target[parts[-1]] = value


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
