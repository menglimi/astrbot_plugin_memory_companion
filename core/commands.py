from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any

from .migration_livingmemory import BindingTarget
from .models import clean_text
from .service import MemoryCompanionService


# A10: read-only commands are safe for ordinary group members; everything that
# mutates memory, config or diagnostics stays admin-only.  main.py consumes
# command_permission() instead of hard-coding @permission_type on every entry.
COMMAND_PERMISSION_MEMBER = "member"
COMMAND_PERMISSION_ADMIN = "admin"
READ_ONLY_COMMANDS = frozenset(
    {
        "status",
        "search",
        "explain",
        "trace",
        "recent",
        "timeline",
        "relations",
        "people",
        "logs",
        "diagnostics",
        "help",
    }
)


def command_permission(name: str) -> str:
    """Return the minimum permission level for one mcomp sub-command."""
    return (
        COMMAND_PERMISSION_MEMBER
        if clean_text(name, 40).strip().lower() in READ_ONLY_COMMANDS
        else COMMAND_PERMISSION_ADMIN
    )


def read_only_commands() -> frozenset[str]:
    """Expose the read-only command set for main.py and the release report."""
    return READ_ONLY_COMMANDS


class MemoryCompanionCommandHandler:
    # A10: destructive commands need an explicit second step.
    DELETE_CONFIRM_TTL_SECONDS = 120
    DELETE_CONFIRM_WORDS = frozenset({"确认", "delete", "yes", "y"})

    def __init__(self, service: MemoryCompanionService, version: str):
        self.service = service
        self.version = version
        self._pending_deletes: dict[str, float] = {}

    async def status(self) -> str:
        stats = await self.service.store.stats()
        sleep = self.service.sleep_status()
        by_scope = ", ".join(f"{key or 'unknown'}={value}" for key, value in stats["by_scope"].items()) or "none"
        return (
            "我会牢牢记住你：运行中\n"
            f"版本：{self.version}\n"
            f"记忆：{stats['total_memories']} 条，稳定 {stats['stable_memories']} 条\n"
            f"身份：{stats['identities']} 个；关系边：{stats['relationships']} 条；自我时间线：{stats['timeline_events']} 条\n"
            f"跨窗口线程：{stats['open_threads']} 条；注入日志：{stats['injection_logs']} 条\n"
            f"睡眠维护：{sleep.get('ran_at') or sleep.get('message') or '-'}\n"
            f"范围：{by_scope}\n"
            f"数据库：{stats['db_path']}"
        )

    async def search(self, event: Any, query: str = "", k: int = 6) -> str:
        if not query.strip():
            return "用法：/mcomp search 关键词"
        results = await self.service.search_for_event(event, query, k)
        if not results:
            return "没有检索到当前会话可见的记忆。"
        lines = [f"检索结果：{len(results)} 条"]
        for item in results:
            memory = item.memory
            lines.append(
                f"- {memory.id}｜{memory.memory_type}｜{memory.visibility}｜{memory.reality_level}｜{memory.content[:180]}｜score={item.score:.2f}｜{item.reason}"
            )
        return "\n".join(lines)

    async def explain(self, event: Any, query: str = "", k: int = 6) -> str:
        if not query.strip():
            return "用法：/mcomp explain 关键词"
        intent, selected, blocked, slot_map = await self.service.explain_context_for_event(event, query, k)
        lines = [
            f"召回解释：选中 {len(selected)} 条，过滤 {len(blocked)} 条",
            f"检索来源：{intent.source}｜检索词：{clean_text(intent.query, 180)}",
        ]
        # R12：诊断入口显式要求遥测（检索模式/关键词/Bot 心理能量），注入路径不输出。
        intent_hint = intent.format_for_injection(320, include_diagnostics=True)
        if intent_hint:
            lines.append("【检索意图】")
            lines.append(intent_hint)
        if selected:
            lines.append("【选中】")
            for slot, items in slot_map.items():
                lines.append(f"[{slot}]")
                for item in items:
                    lines.append(
                        f"- {item.memory.id}｜{item.memory.visibility}｜score={item.score:.2f}｜{item.reason}｜{item.memory.content[:120]}"
                    )
        if blocked:
            lines.append("【过滤示例】")
            for item in blocked[:10]:
                lines.append(f"- {item.get('id')}｜{item.get('reason')}｜{item.get('content')}")
        return "\n".join(lines)

    @staticmethod
    def _is_bot_admin_event(event: Any) -> bool:
        """Strictly verify AstrBot bot-level admin privilege (never trusts group admin role)."""
        if event is None:
            return False
        is_admin_attr = getattr(event, "is_admin", None)
        if callable(is_admin_attr):
            try:
                return bool(is_admin_attr())
            except Exception:
                return False
        if isinstance(is_admin_attr, bool):
            return is_admin_attr
        return str(getattr(event, "role", "") or "").strip().casefold() == "admin"

    async def trace(self, event: Any, trace_id: str = "") -> str:
        from .recall_trace_buffer import format_trace_for_cli, get_service_trace_buffer

        ctx = await self.service.identity.resolve_event_context(event)
        buf = get_service_trace_buffer(self.service)
        return format_trace_for_cli(
            buf,
            trace_id=trace_id,
            session_id=clean_text(getattr(ctx, "session_id", ""), 200),
            is_admin=self._is_bot_admin_event(event),
        )

    async def recent(self, limit: int = 10) -> str:
        memories = await self.service.store.recent_memories(limit=limit, include_pending=False)
        if not memories:
            return "还没有记忆。"
        lines = [f"最近记忆：{len(memories)} 条"]
        for memory in memories:
            lines.append(
                f"- {memory.id}｜{memory.scope}｜{memory.visibility}｜{memory.content[:180]}"
            )
        return "\n".join(lines)

    async def people(self, event: Any, query: str = "") -> str:
        """Read-only group member & regulars lookup: /mcomp people [query|--admins|--muted|--fresh]."""
        raw_tokens = [tok for tok in str(query or "").split() if tok]
        fresh = False
        admins_only = False
        muted_only = False
        regulars_only = False
        search_terms: list[str] = []
        for tok in raw_tokens:
            low = tok.casefold()
            if low == "--fresh":
                fresh = True
            elif low in {"--admins", "--admin", "--staff"}:
                admins_only = True
            elif low == "--muted":
                muted_only = True
            elif low == "--regulars":
                regulars_only = True
            else:
                search_terms.append(tok)
        needle = " ".join(search_terms).strip()

        started = time.perf_counter()
        if needle:
            res = await self.service.tool_people(
                event,
                action="search",
                query=needle,
                role="staff" if admins_only else "",
                filter="muted" if muted_only else "",
                limit=15,
                fresh=fresh,
            )
        elif admins_only:
            res = await self.service.tool_people(
                event,
                action="list",
                role="staff",
                sort="role",
                limit=20,
                fresh=fresh,
            )
        elif muted_only:
            res = await self.service.tool_people(
                event,
                action="list",
                filter="muted",
                limit=20,
                fresh=fresh,
            )
        elif regulars_only:
            res = await self.service.tool_people(
                event,
                action="regulars",
                limit=15,
                fresh=fresh,
            )
        else:
            res = await self.service.tool_people(
                event,
                action="summary",
                fresh=fresh,
            )
        elapsed_ms = int(round((time.perf_counter() - started) * 1000))

        if not res.get("ok"):
            err = clean_text(res.get("error"), 80)
            if err == "group_scope_required":
                return "该命令仅支持在群聊中使用：/mcomp people [关键词|--admins|--muted|--regulars|--fresh]"
            return f"群成员查询不可用：{err or 'unknown'}"

        header_meta = f"来源={res.get('source') or 'local'}｜完整度={res.get('completeness') or 'unknown'}｜耗时={elapsed_ms}ms"
        if not needle and not admins_only and not muted_only and not regulars_only:
            gname = res.get("group_name") or res.get("group_id") or "当前群"
            count = res.get("member_count")
            max_cnt = res.get("max_member_count")
            count_text = (
                f"{count}/{max_cnt}" if (count is not None and max_cnt) else (str(count) if count is not None else "未知")
            )
            lines = [
                f"群名录概况：{gname}（人数：{count_text}｜本群熟人：{res.get('regulars_count', 0)}｜禁言中：{res.get('muted_count', 0)}）",
                header_meta,
            ]
            owner = res.get("owner")
            if isinstance(owner, dict) and owner.get("uid"):
                lines.append(f"群主：{owner.get('name') or owner.get('uid')}（{owner.get('uid')}）")
            admins = res.get("admins") if isinstance(res.get("admins"), list) else []
            if admins:
                admin_labels = [
                    f"{a.get('name') or a.get('uid')}({a.get('uid')})"
                    for a in admins[:10]
                    if isinstance(a, dict)
                ]
                suffix = f" 等 {len(admins)} 人" if len(admins) > 10 else ""
                lines.append(f"管理员：{'、'.join(admin_labels)}{suffix}")
            lines.append("用法：/mcomp people 关键词｜--admins｜--muted｜--regulars｜--fresh")
            return "\n".join(lines)

        items = res.get("items") if isinstance(res.get("items"), list) else []
        if not items:
            return f"未找到匹配群成员。\n{header_meta}"
        title = "群成员搜索" if needle else ("群主与管理员" if admins_only else ("当前禁言成员" if muted_only else "本群常见熟人"))
        lines = [f"{title}（展示 {len(items)} 人，共匹配 {res.get('total_matched', res.get('total', len(items)))} 人）：", header_meta]
        for item in items[:15]:
            if not isinstance(item, dict):
                continue
            uid = item.get("uid") or ""
            name = item.get("name") or uid
            nick = item.get("nick") or ""
            role = item.get("role") or ""
            role_zh = "群主" if role == "owner" else ("管理" if role == "admin" else "")
            tags = [t for t in (role_zh, item.get("title") or "", item.get("band") or "", "禁言中" if item.get("muted") else "") if t]
            nick_part = f"({nick})" if (nick and nick != name) else ""
            tag_part = f"[{'/'.join(tags)}]" if tags else ""
            lines.append(f"- {name}{nick_part} ({uid}) {tag_part}".rstrip())
        if res.get("has_more"):
            lines.append("…更多结果已分页截断，请加关键词精确查找。")
        return "\n".join(lines)

    async def add(self, event: Any, content: str = "") -> str:
        content = clean_text(content, 3000)
        if not content:
            return "用法：/mcomp add 要记住的内容"
        memory_id = await self.service.add_manual_memory(event, content)
        return f"记住了：{memory_id}"

    async def summarize(self, event: Any) -> str:
        ctx = await self.service.identity.resolve_event_context(event)
        memory_id = await self.service.maybe_summarize_session(ctx, force=True)
        if not memory_id:
            return "本次未生成新记忆：可能无新增内容、模型暂不可用或批次仍待修复。原文已保留，可在面板总览查看处理进度。"
        return f"已生成阶段性长期记忆：{memory_id}"

    async def delete(self, memory_id: str = "", confirm: str = "") -> str:
        """Delete one memory after an explicit second confirmation (A10).

        The chat channel cannot render a modal, so the first call only arms a
        short-lived pending confirmation for that id and repeats the command
        text; sending the same command again inside the TTL (or passing
        confirm="确认") performs the delete.  This mirrors the two-step
        preview/清空 flow of clear_scope instead of deleting on first touch.
        """
        memory_id = clean_text(memory_id, 120)
        if not memory_id:
            return "用法：/mcomp delete <memory_id>"
        explicit = clean_text(confirm, 20).casefold() in self.DELETE_CONFIRM_WORDS
        if not explicit and not self._consume_delete_confirmation(memory_id):
            self._pending_deletes[memory_id] = (
                time.monotonic() + self.DELETE_CONFIRM_TTL_SECONDS
            )
            return (
                f"将要删除记忆：{memory_id}（不可恢复）。\n"
                f"请在 {self.DELETE_CONFIRM_TTL_SECONDS} 秒内再次执行同一条命令确认，"
                "或使用 /mcomp delete <memory_id> 确认。"
            )
        self._pending_deletes.pop(memory_id, None)
        try:
            ok = await self.service.store.delete_memory(memory_id)
        except sqlite3.OperationalError as exc:
            # Keep the memory instead of implying success: the row is still
            # there and the user needs to know why the write was refused.
            return (
                "删除失败：记忆库暂时无法写入，这条记忆仍然保留。\n"
                f"原因：{clean_text(exc, 400)}\n"
                "可在面板「运维诊断」查看库文件路径与最近一次连接重建失败详情。"
            )
        return "已删除。" if ok else "没有找到这条记忆。"

    def _consume_delete_confirmation(self, memory_id: str) -> bool:
        """Consume a still-valid pending delete confirmation for one id."""
        expires_at = self._pending_deletes.pop(memory_id, None)
        if expires_at is None:
            return False
        return expires_at >= time.monotonic()

    async def clear_scope(
        self,
        target_type: str = "",
        first_id: str = "",
        second_id: str = "",
        confirm: str = "",
    ) -> str:
        target_type = clean_text(target_type, 40).lower()
        first_id = clean_text(first_id, 120)
        second_id = clean_text(second_id, 120)
        confirm = clean_text(confirm, 20)
        if target_type in {"group", "private"} and second_id == "清空" and not confirm:
            confirm = second_id
            second_id = ""
        if target_type not in {"group", "private", "group_member"}:
            return (
                "用法：\n"
                "/mcomp clear_scope group <群号> [清空]\n"
                "/mcomp clear_scope private <QQ> [清空]\n"
                "/mcomp clear_scope group_member <群号> <QQ> [清空]\n"
                "不带“清空”只预览数量，带“清空”才执行。"
            )
        group_id = first_id if target_type in {"group", "group_member"} else ""
        user_id = first_id if target_type == "private" else second_id
        try:
            if confirm == "清空":
                result = await self.service.clear_scoped_memory(
                    target_type=target_type,
                    group_id=group_id,
                    user_id=user_id,
                )
                action = "已清空"
            else:
                result = await self.service.store.preview_scoped_memory_clear(
                    target_type=target_type,
                    group_id=group_id,
                    user_id=user_id,
                )
                action = "预览"
        except ValueError as exc:
            return f"参数错误：{exc}"
        counts = result.get("deleted") if confirm == "清空" else result.get("counts")
        counts = counts or {}
        lines = [
            f"{action}范围：{self._clear_scope_label(target_type, group_id, user_id)}",
            "影响数量："
        ]
        for key in ["memories", "timeline", "relationship_edges", "knowledge_nodes", "knowledge_edges", "injection_logs", "summary_failures", "cross_window_threads"]:
            lines.append(f"- {key}: {counts.get(key, 0)}")
        if confirm != "清空":
            lines.append("确认执行请在命令末尾加：清空")
        elif result.get("backup"):
            lines.append(f"备份：{result.get('backup')}")
        return "\n".join(lines)

    @staticmethod
    def _clear_scope_label(target_type: str, group_id: str, user_id: str) -> str:
        if target_type == "group":
            return f"群聊 {group_id}"
        if target_type == "private":
            return f"私聊 {user_id}"
        return f"群聊 {group_id} 中的用户 {user_id}"

    async def visibility(self, memory_id: str = "", visibility: str = "") -> str:
        if not memory_id or not visibility:
            return "用法：/mcomp visibility <memory_id> private_pair|group_public|bot_self|shareable|internal"
        ok = await self.service.store.update_memory_visibility(memory_id, visibility)
        return f"已改为 {visibility}。" if ok else "没有找到这条记忆。"

    async def promote(self, memory_id: str = "") -> str:
        if not memory_id:
            return "用法：/mcomp promote <memory_id>"
        ok = await self.service.store.update_review_status(memory_id, "auto")
        return "已提升为稳定记忆。" if ok else "没有找到这条记忆。"

    async def archive(self, memory_id: str = "") -> str:
        if not memory_id:
            return "用法：/mcomp archive <memory_id>"
        ok = await self.service.store.update_memory_lifecycle(memory_id, "archived")
        return "已归档。" if ok else "没有找到这条记忆。"

    async def timeline(self, limit: int = 10) -> str:
        rows = await self.service.store.recent_timeline(limit)
        if not rows:
            return "还没有自我时间线事件。"
        lines = [f"最近自我时间线：{len(rows)} 条"]
        for row in rows:
            lines.append(
                f"- {row.get('occurred_at')}｜{row.get('event_type')}｜{row.get('scope')}｜{clean_text(row.get('content'), 160)}"
            )
        return "\n".join(lines)

    async def relations(self, limit: int = 20, entity_id: str = "") -> str:
        rows = await self.service.store.list_relationships(limit=limit, entity_id=entity_id)
        if not rows:
            return "还没有关系边。"
        lines = [f"关系边：{len(rows)} 条"]
        for row in rows:
            lines.append(
                f"- {row.get('subject_name') or row.get('subject_id')} --{row.get('relation_type')}--> "
                f"{row.get('object_name') or row.get('object_id')}｜{row.get('scope')}｜{clean_text(row.get('evidence'), 80)}"
            )
        return "\n".join(lines)

    async def threads(self, action: str = "list", thread_id: str = "") -> str:
        action = (action or "list").lower()
        if action in {"list", "ls"}:
            rows = await self.service.store.list_cross_window_threads(status="open", limit=20)
            if not rows:
                return "没有打开的跨窗口线程。"
            lines = [f"跨窗口线程：{len(rows)} 条"]
            for row in rows:
                lines.append(
                    f"- {row.get('id')}｜{row.get('from_session')} -> {row.get('to_session')}｜{row.get('topic')}｜{clean_text(row.get('content'), 120)}"
                )
            return "\n".join(lines)
        if action in {"close", "done"}:
            if not thread_id:
                return "用法：/mcomp threads close <thread_id>"
            ok = await self.service.store.update_cross_window_thread_status(thread_id, "closed")
            return "已关闭线程。" if ok else "没有找到这个线程。"
        return "用法：/mcomp threads list|close <thread_id>"

    async def logs(self, limit: int = 5) -> str:
        rows = await self.service.store.recent_injection_logs(limit)
        if not rows:
            return "还没有注入日志。"
        lines = [f"最近注入日志：{len(rows)} 条"]
        for row in rows:
            selected = row.get("selected_memory_ids") or []
            blocked = row.get("blocked_reasons") or []
            lines.append(
                f"- {row.get('created_at')}｜{row.get('scope')}｜选中 {len(selected)}｜过滤 {len(blocked)}｜chars={row.get('injection_chars')}｜{clean_text(row.get('query'), 100)}"
            )
        return "\n".join(lines)

    async def maintenance(self) -> str:
        state = await self.service.sleep_maintenance(reason="command_maintenance")
        result = state.get("repair", {})
        raw = state.get("raw_retention", {})
        decay = state.get("decay", {})
        wal = state.get("wal", {})
        return (
            "维护完成："
            f"可见性修正 {result.get('manual_visibility_fixed', 0)}，"
            f"原始话语修正 {result.get('utterance_reality_fixed', 0)}，"
            f"指纹补齐 {result.get('fingerprint_fixed', 0)}，"
            f"重复归档 {result.get('duplicates_archived', 0)}，"
            f"全文索引 {result.get('fts_rebuilt', 0)}；"
            f"原始事件归档 {raw.get('archived', 0)}；"
            f"衰减总结 {decay.get('summaries', 0)}，衰减归档 {decay.get('archived', 0)}；"
            f"WAL checkpoint busy={wal.get('checkpoint_busy', '-')} "
            f"frames={wal.get('checkpointed_frames', '-')}/{wal.get('checkpoint_log_frames', '-')}；"
            f"睡眠维护时间 {state.get('ran_at', '-')}"
        )

    async def audit(
        self,
        event: Any,
        action: str = "preview",
        batch_id: str = "",
        confirm: str = "",
        limit: int = 0,
    ) -> str:
        action = clean_text(action, 24).lower() or "preview"
        try:
            if action in {"preview", "check"}:
                result = await self.service.preview_memory_audit(event, limit)
            elif action == "status":
                if not clean_text(batch_id, 80):
                    return "用法：/mcomp audit status <batch_id>"
                result = await self.service.memory_audit_status(batch_id)
            elif action == "apply":
                if not clean_text(batch_id, 80):
                    return "用法：/mcomp audit apply <batch_id> 确认"
                result = await self.service.apply_memory_audit(batch_id, confirm)
            elif action == "rollback":
                if not clean_text(batch_id, 80):
                    return "用法：/mcomp audit rollback <batch_id> 确认"
                result = await self.service.rollback_memory_audit(batch_id, confirm)
            else:
                return self._audit_usage()
        except (ValueError, RuntimeError) as exc:
            return f"记忆审计未执行：{clean_text(exc, 300)}"
        return self._format_audit_result(result)

    @staticmethod
    def _format_audit_result(result: dict[str, Any]) -> str:
        items = result.get("items") if isinstance(result.get("items"), list) else []
        applied = result.get("applied_results") if isinstance(result.get("applied_results"), list) else []
        rolled_back = result.get("rollback_results") if isinstance(result.get("rollback_results"), list) else []
        lines = [
            f"记忆审计批次：{result.get('batch_id', '-')}",
            f"状态：{result.get('status', '-')}｜候选 {result.get('candidate_count', 0)}｜建议 {len(items)}",
        ]
        for item in items[:10]:
            lines.append(
                f"- {item.get('memory_id')}｜{item.get('action')}｜{clean_text(item.get('reason'), 120)}"
            )
        if applied:
            lines.append("应用结果：" + "，".join(f"{item.get('memory_id')}={item.get('status')}" for item in applied))
        if rolled_back:
            lines.append("回滚结果：" + "，".join(f"{item.get('memory_id')}={item.get('status')}" for item in rolled_back))
        if result.get("status") == "preview" and items:
            lines.append(f"确认应用：/mcomp audit apply {result.get('batch_id')} 确认")
        return "\n".join(lines)

    @staticmethod
    def _audit_usage() -> str:
        return (
            "/mcomp audit preview [数量]\n"
            "/mcomp audit status <batch_id>\n"
            "/mcomp audit apply <batch_id> 确认\n"
            "/mcomp audit rollback <batch_id> 确认"
        )

    async def diagnostics(self) -> str:
        report = await self.service.operational_report()
        cache = report.get("cache") or {}
        usage = report.get("model_usage") or {}
        retrieval = report.get("retrieval") or {}
        conflicts = report.get("conflicts") or []
        hit_rate = cache.get("hit_rate")
        hit_label = f"{float(hit_rate) * 100:.1f}%" if hit_rate is not None else "暂无样本"
        avg_ms = usage.get("average_elapsed_ms")
        avg_label = f"{float(avg_ms):.1f}ms" if avg_ms is not None else "暂无样本"
        lines = [
            "记忆运维诊断：",
            f"配置预设：{report.get('preset_label')} ({report.get('preset')})",
            f"检索：mode={retrieval.get('mode')}｜Embedding={retrieval.get('embedding_enabled')}｜零外部检索调用={retrieval.get('zero_external_retrieval_calls')}",
            f"缓存：命中 {cache.get('hits', 0)}｜未命中 {cache.get('misses', 0)}｜命中率 {hit_label}｜当前 {cache.get('entries', 0)} 项",
            f"模型消耗：调用 {usage.get('calls', 0)}｜已确认 Token {usage.get('reported_tokens', 0)}｜估算 Token {usage.get('estimated_tokens', 0)}｜合计 {usage.get('total_tokens', 0)}｜失败 {usage.get('errors', 0)}｜平均耗时 {avg_label}",
        ]
        if conflicts:
            lines.append("插件共存：")
            for item in conflicts:
                lines.append(
                    f"- {item.get('label')}｜{item.get('level')}｜{item.get('reason')}"
                )
        else:
            lines.append("插件共存：未检测到已知记忆插件目录。")
        warnings = report.get("warnings") or []
        if warnings:
            lines.append("注意：")
            lines.extend(f"- {warning}" for warning in warnings)
        lines.append(str(report.get("benchmark_note") or ""))
        return "\n".join(line for line in lines if line)

    def preset(self, action: str = "status", name: str = "") -> str:
        action = clean_text(action, 40).lower() or "status"
        name = clean_text(name, 40).lower()
        if action in {"light", "standard", "companion"} and not name:
            name = action
            action = "apply"
        if action in {"status", "show", "current"}:
            status = self.service.operation_preset_status()
            return (
                f"当前配置预设：{status.get('label')} ({status.get('preset')})\n"
                "可用：light（轻量）、standard（标准）、companion（陪伴）\n"
                "应用：/mcomp preset apply <名称>"
            )
        if action in {"apply", "use", "set"} and name in {"light", "standard", "companion"}:
            result = self.service.apply_operation_preset(name)
            return (
                f"已应用{result.get('label')}预设。\n"
                f"修改 {len(result.get('changed') or {})} 项；模型 Provider 选择保持不变。\n"
                f"配置：{result.get('config_path')}"
            )
        return "用法：/mcomp preset status|apply light|standard|companion"

    async def portable_data(self, action: str = "help", path: str = "") -> str:
        action = clean_text(action, 40).lower() or "help"
        path = str(path or "").strip()
        try:
            if action in {"export", "backup"}:
                result = await self.service.export_portable_data()
                counts = result.get("counts") or {}
                return (
                    "UTF-8 JSONL 导出完成：\n"
                    f"路径：{result.get('path')}\n"
                    f"记忆 {counts.get('memory', 0)}｜身份 {counts.get('identity', 0)}｜关系 {counts.get('relationship', 0)}｜"
                    f"时间线 {counts.get('timeline', 0)}｜ACL {counts.get('acl_rule', 0) + counts.get('acl_policy', 0)}"
                )
            if action in {"preview", "check"}:
                if not path:
                    return "用法：/mcomp data preview <jsonl_path>"
                result = self.service.preview_portable_data(path)
                return (
                    "可移植档案预览：\n"
                    f"路径：{result.get('path')}\n"
                    f"格式：{result.get('format')} v{result.get('version')}｜记录 {result.get('total_records', 0)}\n"
                    f"分类：{result.get('counts')}"
                )
            if action in {"import", "restore"}:
                if not path:
                    return "用法：/mcomp data import <jsonl_path>"
                result = await self.service.import_portable_data(path)
                return (
                    "可移植档案导入完成：\n"
                    f"导入：{result.get('imported')}\n"
                    f"跳过：{result.get('skipped')}\n"
                    f"导入前备份：{result.get('backup')}\n"
                    f"错误示例：{result.get('errors') or '无'}"
                )
        except (OSError, ValueError, RuntimeError) as exc:
            return f"数据操作失败：{exc}"
        return (
            "可移植数据命令：\n"
            "/mcomp data export\n"
            "/mcomp data preview <jsonl_path>\n"
            "/mcomp data import <jsonl_path>"
        )

    async def sleep(self, action: str = "status") -> str:
        action = (action or "status").lower()
        if action in {"run", "maintenance", "now"}:
            state = await self.service.sleep_maintenance(reason="command_sleep")
            repair = state.get("repair", {})
            raw = state.get("raw_retention", {})
            decay = state.get("decay", {})
            wal = state.get("wal", {})
            return (
                "睡眠维护完成："
                f"{state.get('ran_at', '-')}｜"
                f"指纹补齐 {repair.get('fingerprint_fixed', 0)}｜"
                f"重复归档 {repair.get('duplicates_archived', 0)}｜"
                f"全文索引 {repair.get('fts_rebuilt', 0)}｜"
                f"原始事件归档 {raw.get('archived', 0)}｜"
                f"衰减总结 {decay.get('summaries', 0)}｜"
                f"衰减归档 {decay.get('archived', 0)}｜"
                f"WAL {wal.get('checkpointed_frames', '-')}/{wal.get('checkpoint_log_frames', '-')}"
            )
        if action in {"status", "state", "last"}:
            state = self.service.sleep_status()
            return (
                "睡眠维护状态："
                f"{state.get('ran_at') or state.get('message') or '-'}"
            )
        return "用法：/mcomp sleep status|run"

    @staticmethod
    def _tokenize_cli_args(raw: str) -> list[str]:
        """Split CLI arguments preserving Windows backslashes while respecting quotes."""
        text = str(raw or "").strip()
        if not text:
            return []
        tokens: list[str] = []
        buf: list[str] = []
        quote = ""
        close_quote = {'"': '"', "'": "'", "“": "”", "‘": "’"}
        for ch in text:
            if quote:
                if ch == close_quote[quote]:
                    quote = ""
                else:
                    buf.append(ch)
            elif ch in close_quote:
                quote = ch
            elif ch.isspace():
                if buf:
                    tokens.append("".join(buf))
                    buf = []
            else:
                buf.append(ch)
        if buf:
            tokens.append("".join(buf))
        return tokens

    @classmethod
    def _extract_event_command_tail(cls, event: Any, command_name: str) -> list[str]:
        if event is None:
            return []
        raw_msg = ""
        getter = getattr(event, "get_message_str", None)
        if callable(getter):
            try:
                raw_msg = str(getter() or "")
            except Exception:
                raw_msg = ""
        if not raw_msg:
            raw_msg = str(getattr(event, "message_str", "") or "")
        if not raw_msg:
            return []
        lowered = raw_msg.casefold()
        marker = command_name.casefold()
        idx = lowered.find(marker)
        if idx < 0:
            return []
        tail = raw_msg[idx + len(marker) :].strip()
        return cls._tokenize_cli_args(tail)

    @classmethod
    def _parse_livingmemory_args(cls, tokens: list[str]) -> tuple[dict[str, Any], str]:
        known_modes = {
            "preview",
            "dry",
            "check",
            "detail",
            "details",
            "scan",
            "run",
            "import",
            "exec",
            "start",
            "status",
            "orphans",
            "claim_status",
            "claim_preview",
            "repair_preview",
            "claim",
            "claim_apply",
            "repair",
            "repair_apply",
            "undo",
            "claim_undo",
            "rollback",
            "repair_revert",
            "help",
            "?",
            "usage",
        }
        value_flags = {
            "--scope": "scope",
            "--visibility": "visibility",
            "--user": "user_id",
            "--user-id": "user_id",
            "--target-user": "user_id",
            "--identity": "identity_id",
            "--identity-id": "identity_id",
            "--group": "group_id",
            "--group-id": "group_id",
            "--persona": "persona_id",
            "--persona-id": "persona_id",
            "--bot": "owner_bot_id",
            "--bot-id": "owner_bot_id",
            "--owner-bot": "owner_bot_id",
            "--owner-bot-id": "owner_bot_id",
            "--platform": "platform",
            "--session": "session_id",
            "--session-id": "session_id",
            "--db": "source_db",
            "--path": "source_db",
            "--source-db": "source_db",
            "--batch": "batch_id",
            "--batch-id": "batch_id",
        }
        bool_flags = {
            "--bind-current": "bind_current",
            "--current-session": "bind_current",
            "--here": "bind_current",
            "--dry-run": "dry_run",
            "--dryrun": "dry_run",
            "-n": "dry_run",
            "--no-backup": "no_backup",
        }
        parsed: dict[str, Any] = {
            "mode": "",
            "source_db": "",
            "batch_id": "",
            "scope": "",
            "visibility": "",
            "user_id": "",
            "identity_id": "",
            "group_id": "",
            "owner_bot_id": "",
            "persona_id": "",
            "platform": "",
            "session_id": "",
            "bind_current": False,
            "dry_run": False,
            "no_backup": False,
        }
        positionals: list[str] = []
        idx = 0
        while idx < len(tokens):
            tok = str(tokens[idx] or "").strip()
            idx += 1
            if not tok:
                continue
            if tok in {"-h", "--help"}:
                parsed["mode"] = "help"
                return parsed, ""
            if tok.startswith("-"):
                flag_name, has_eq, eq_val = tok.partition("=")
                flag_key = flag_name.casefold()
                if flag_key in bool_flags:
                    parsed[bool_flags[flag_key]] = True
                    continue
                if flag_key in value_flags:
                    if has_eq:
                        val = eq_val.strip()
                    elif idx < len(tokens):
                        val = str(tokens[idx] or "").strip()
                        idx += 1
                    else:
                        return parsed, f"参数 {flag_name} 缺少取值，请检查命令格式。"
                    parsed[value_flags[flag_key]] = val
                    continue
                return parsed, f"不认识的参数：{flag_name}。可发送 /mcomp import_livingmemory help 查看用法。"
            positionals.append(tok)

        if positionals:
            first = positionals[0]
            first_lower = first.lower()
            if first_lower in known_modes:
                parsed["mode"] = first_lower
                rest = positionals[1:]
            elif first.endswith(".db") or "\\" in first or "/" in first:
                parsed["mode"] = "preview"
                parsed["source_db"] = first
                rest = positionals[1:]
            else:
                parsed["mode"] = first_lower
                rest = positionals[1:]
            if rest:
                if parsed["mode"] in {"undo", "claim_undo", "rollback", "repair_revert"}:
                    if not parsed["batch_id"]:
                        parsed["batch_id"] = rest[0]
                elif not parsed["source_db"]:
                    parsed["source_db"] = " ".join(rest)
        if not parsed["mode"]:
            parsed["mode"] = "preview"
        return parsed, ""

    async def _resolve_cli_binding_target(
        self,
        parsed: dict[str, Any],
        event: Any = None,
    ) -> BindingTarget | None:
        base_map: dict[str, Any] = {}
        if parsed.get("bind_current"):
            if event is None:
                raise ValueError("无法读取当前聊天窗口：请直接在目标私聊窗口中发送 --bind-current 命令")
            ctx = await self.service.identity.resolve_event_context(event)
            if not getattr(ctx, "persona_id", "") and hasattr(self.service.identity, "resolve_persona_id"):
                try:
                    ctx.persona_id = await self.service.identity.resolve_persona_id(event)
                except Exception:
                    pass
            base_map.update(BindingTarget.from_session_context(ctx).to_dict())

        explicit_fields = (
            "scope",
            "visibility",
            "user_id",
            "identity_id",
            "group_id",
            "owner_bot_id",
            "persona_id",
            "platform",
            "session_id",
        )
        for field_name in explicit_fields:
            val = clean_text(parsed.get(field_name), 200)
            if val:
                base_map[field_name] = val

        if not base_map:
            return None
        return BindingTarget.from_mapping(base_map)

    async def import_livingmemory(
        self,
        mode: str = "preview",
        path: str = "",
        *,
        event: Any = None,
    ) -> str:
        tokens = self._extract_event_command_tail(event, "import_livingmemory")
        if not tokens:
            tokens = self._tokenize_cli_args(mode) + self._tokenize_cli_args(path)
        parsed, parse_error = self._parse_livingmemory_args(tokens)
        if parse_error:
            return parse_error

        action = parsed["mode"]
        configured = parsed["source_db"] or str(
            self.service.config.get("livingmemory_migration.livingmemory_db_path", "") or ""
        )

        if action in {"help", "?", "usage"}:
            return self._livingmemory_usage()
        if action in {"preview", "dry", "check"}:
            return self._format_livingmemory_preview(
                await asyncio.to_thread(self.service.migrator.preview, configured)
            )
        if action in {"detail", "details", "scan"}:
            return self._format_livingmemory_preview(
                await asyncio.to_thread(self.service.migrator.preview, configured), verbose=True
            )
        if action in {"run", "import", "exec", "start"}:
            try:
                binding_target = await self._resolve_cli_binding_target(parsed, event=event)
                result = await self.service.import_livingmemory(
                    configured_path=configured,
                    binding_target=binding_target,
                )
            except ValueError as exc:
                return f"导入参数有误：{exc}"
            except (sqlite3.DatabaseError, OSError) as exc:
                return f"LivingMemory 数据库读取失败：{clean_text(exc, 240)}"
            return self._format_livingmemory_import_result(result)
        if action in {"status", "orphans", "claim_status"}:
            status = await self.service.livingmemory_orphan_status(sample_limit=5, batch_limit=5)
            return self._format_livingmemory_orphan_status(status)
        if action in {"claim_preview", "repair_preview"} or (
            action in {"claim", "claim_apply", "repair", "repair_apply"} and parsed.get("dry_run")
        ):
            try:
                binding_target = await self._resolve_cli_binding_target(parsed, event=event)
                if binding_target is None:
                    return (
                        "请指定认领目标后再预览：\n"
                        "- 在目标私聊发送：/mcomp import_livingmemory claim_preview --bind-current\n"
                        "- 或显式指定：/mcomp import_livingmemory claim_preview --user <用户ID> --platform <平台>"
                    )
                result = await self.service.claim_livingmemory_orphans(
                    binding_target,
                    dry_run=True,
                )
            except ValueError as exc:
                return f"认领预览未执行：{exc}"
            return self._format_livingmemory_claim_result(result)
        if action in {"claim", "claim_apply", "repair", "repair_apply"}:
            try:
                binding_target = await self._resolve_cli_binding_target(parsed, event=event)
                if binding_target is None:
                    return (
                        "请指定认领目标后再执行：\n"
                        "- 推荐先预览：/mcomp import_livingmemory claim_preview --bind-current\n"
                        "- 确认后认领：/mcomp import_livingmemory claim --bind-current"
                    )
                result = await self.service.claim_livingmemory_orphans(
                    binding_target,
                    dry_run=False,
                    create_backup=not bool(parsed.get("no_backup")),
                )
            except ValueError as exc:
                return f"批量认领未执行：{exc}"
            return self._format_livingmemory_claim_result(result)
        if action in {"undo", "claim_undo", "rollback", "repair_revert"}:
            batch_id = clean_text(parsed.get("batch_id"), 120)
            if not batch_id:
                status = await self.service.livingmemory_orphan_status(sample_limit=0, batch_limit=5)
                batches = [
                    b for b in (status.get("orphan_status", {}).get("claimed_batches") or [])
                    if b.get("status") == "applied"
                ]
                if not batches:
                    return "当前没有可撤销的 LivingMemory 认领批次。"
                lines = ["请提供要撤销的批次编号，例如：/mcomp import_livingmemory undo <batch_id>", "当前可撤销批次："]
                for b in batches[:5]:
                    lines.append(
                        f"- {b.get('batch_id')}｜{b.get('claimed_count', 0)} 条｜目标：{b.get('target_summary') or '-'}"
                    )
                return "\n".join(lines)
            try:
                result = await self.service.undo_livingmemory_claim(batch_id)
            except ValueError as exc:
                return f"撤销未执行：{exc}"
            return self._format_livingmemory_undo_result(result)
        return self._livingmemory_usage()

    def help(self) -> str:
        return (
            "我会牢牢记住你命令：\n"
            "主入口 /mcomp。\n"
            "/mcomp status\n"
            "/mcomp search 关键词\n"
            "/mcomp explain 关键词\n"
            "/mcomp recent 10\n"
            "/mcomp add 要记住的内容\n"
            "/mcomp summarize\n"
            "/mcomp visibility <memory_id> <visibility>\n"
            "/mcomp promote <memory_id>\n"
            "/mcomp archive <memory_id>\n"
            "/mcomp timeline 10\n"
            "/mcomp relations [数量] [用户或群ID]\n"
            "/mcomp people [关键词|--admins|--muted|--regulars|--fresh]\n"
            "/mcomp threads list|close <thread_id>\n"
            "/mcomp logs 5\n"
            "/mcomp maintenance\n"
            "/mcomp audit preview|status|apply|rollback\n"
            "/mcomp diagnostics\n"
            "/mcomp preset status|apply light|standard|companion\n"
            "/mcomp data export|preview|import [jsonl_path]\n"
            "/mcomp sleep status|run\n"
            "/mcomp delete <memory_id>\n"
            "/mcomp import_livingmemory preview|run|claim_preview|claim|undo [参数]"
        )

    def _format_livingmemory_preview(self, report: dict[str, Any], *, verbose: bool = False) -> str:
        if not report["candidates"]:
            return (
                "没找到 LivingMemory 数据库。\n"
                "可在配置页填写 livingmemory_db_path，或执行：\n"
                "/mcomp import_livingmemory preview <livingmemory.db>"
            )

        first = report["candidates"][0]
        if first.get("error"):
            return f"LivingMemory 读取失败：{first.get('error')}"

        importable_rows = sum(int(table.get("count") or 0) for table in first.get("tables", []) if table.get("importable"))
        skipped_rows = sum(int(table.get("count") or 0) for table in first.get("tables", []) if not table.get("importable"))
        orphan_rows = int(first.get("orphan_or_global_rows") or 0)
        lines = [
            "LivingMemory 预览：",
            f"将导入 {importable_rows} 条完整记忆，跳过 {skipped_rows} 条碎片。",
            f"来源：{first.get('path')}",
        ]
        if orphan_rows > 0:
            lines.append(
                f"检测到 {orphan_rows} 条 global/无归属记忆：在目标私聊执行 /mcomp import_livingmemory run --bind-current 可直接归属生效。"
            )
        lines.append("执行：/mcomp import_livingmemory run [--bind-current]")
        if verbose:
            lines.insert(1, "策略：只导入 documents，跳过派生碎片。")
            lines.append("表：")
            for table in first.get("tables", [])[:10]:
                lines.append(f"- {self._format_livingmemory_table(table)}")
            if len(report["candidates"]) > 1:
                lines.append("其他候选：")
                for item in report["candidates"][1:5]:
                    summary = self._candidate_summary(item)
                    lines.append(f"- {item.get('path')}｜{summary}")
        else:
            lines.append("详情：/mcomp import_livingmemory detail")
        return "\n".join(lines)

    def _format_livingmemory_import_result(self, result: dict[str, Any]) -> str:
        if result.get("reason") and not result.get("source_path"):
            return (
                f"导入未执行：{result.get('reason')}\n"
                "先试：/mcomp import_livingmemory preview"
            )
        imported = int(result.get("imported") or 0)
        skipped = int(result.get("skipped") or 0)
        bound_orphans = int(result.get("bound_orphans") or 0)
        unbound_orphans = int(result.get("unbound_orphans") or 0)
        binding = result.get("binding_target") if isinstance(result.get("binding_target"), dict) else None
        lines = [
            f"LivingMemory 导入完成：{imported} 条。",
            f"来源：{result.get('source_path') or '-'}",
        ]
        if bound_orphans > 0 and binding:
            lines.append(
                f"已将 {bound_orphans} 条 global/无归属记忆绑定至：{binding.get('summary') or binding.get('session_id') or '-'}"
            )
        if unbound_orphans > 0:
            lines.append(
                f"另有 {unbound_orphans} 条无归属记忆暂存为隐藏状态，可在目标私聊执行 /mcomp import_livingmemory claim_preview --bind-current 认领。"
            )
        if skipped:
            lines.append(f"跳过异常行：{skipped} 条")
        if imported == 0:
            lines.append("没有新增内容，可能是旧库没有 documents 完整摘要。")
        elif result.get("fts_enabled"):
            lines.append(f"本地检索索引已重建：{int(result.get('fts_rebuilt') or 0)} 条。")
        else:
            lines.append("本地检索索引未启用，建议检查 SQLite FTS5 支持。")
        lines.append("可在记忆面板或 /mcomp search 中查看。")
        return "\n".join(lines)

    def _format_livingmemory_orphan_status(self, payload: dict[str, Any]) -> str:
        st = payload.get("orphan_status") if isinstance(payload.get("orphan_status"), dict) else payload
        total = int(st.get("total_livingmemory") or 0)
        orphans = int(st.get("orphan_total") or 0)
        global_orphans = int(st.get("global_orphan_total") or 0)
        batches = [b for b in (st.get("claimed_batches") or []) if b.get("status") == "applied"]
        lines = [
            "LivingMemory 孤儿记忆体检：",
            f"总计 {total} 条 LivingMemory 记忆，待认领孤儿 {orphans} 条（其中 global 来源 {global_orphans} 条）。",
        ]
        if orphans > 0:
            lines.append("下一步（推荐在目标私聊窗口执行）：")
            lines.append("- 先预览：/mcomp import_livingmemory claim_preview --bind-current")
            lines.append("- 再认领：/mcomp import_livingmemory claim --bind-current")
        else:
            lines.append("全部已导入记忆都已有清晰归属，无需认领。")
        if batches:
            lines.append(f"可撤销认领批次（{len(batches)} 个）：")
            for item in batches[:5]:
                lines.append(
                    f"- {item.get('batch_id')}｜{item.get('claimed_count', 0)} 条｜{item.get('target_summary') or '-'}"
                )
        return "\n".join(lines)

    def _format_livingmemory_claim_result(self, result: dict[str, Any]) -> str:
        target = result.get("target") if isinstance(result.get("target"), dict) else {}
        summary = target.get("summary") or target.get("session_id") or "-"
        if result.get("dry_run"):
            count = int(result.get("candidate_count") or 0)
            unaffected = int(result.get("unaffected_count") or 0)
            lines = [
                "LivingMemory 孤儿认领预览（未写库）：",
                f"预计认领 {count} 条孤儿/全局记忆 → {summary}",
                f"已有归属记忆 {unaffected} 条将原样保留，绝不改动。",
            ]
            for sample in (result.get("samples") or [])[:3]:
                lines.append(f"- {sample.get('id')}｜{clean_text(sample.get('content_preview'), 60)}")
            if count > 0:
                lines.append("确认无误后执行：/mcomp import_livingmemory claim --bind-current")
            return "\n".join(lines)

        claimed = int(result.get("claimed") or 0)
        if claimed <= 0:
            return "当前没有需要认领的 LivingMemory 孤儿或全局记忆。"
        batch_id = clean_text(result.get("batch_id"), 120)
        backup_file = clean_text(result.get("backup_file"), 160)
        lines = [
            f"LivingMemory 孤儿认领完成：已认领 {claimed} 条 → {summary}",
            f"认领批次号：{batch_id}",
        ]
        if backup_file:
            lines.append(f"自动备份：{backup_file}")
        if result.get("fts_enabled"):
            lines.append(f"检索索引与召回可见性已同步刷新（FTS {int(result.get('fts_synced') or 0)} 条）。")
        lines.append(f"如需完整回滚：/mcomp import_livingmemory undo {batch_id}")
        return "\n".join(lines)

    def _format_livingmemory_undo_result(self, result: dict[str, Any]) -> str:
        reverted = int(result.get("reverted") or 0)
        batch_id = clean_text(result.get("batch_id"), 120)
        return (
            f"已撤销认领批次 {batch_id}：共将 {reverted} 条记忆完整还原回认领前状态，"
            f"检索索引与缓存已同步刷新。"
        )

    def _format_livingmemory_table(self, table: dict[str, Any]) -> str:
        name = table.get("name")
        count = table.get("count", 0)
        if table.get("importable"):
            return f"{name}｜{count} 行｜将导入完整记忆"
        return f"{name}｜{count} 行｜跳过：{self._livingmemory_note(table.get('note'))}"

    def _candidate_summary(self, item: dict[str, Any]) -> str:
        if item.get("error"):
            return f"读取失败：{item.get('error')}"
        importable_rows = sum(int(table.get("count") or 0) for table in item.get("tables", []) if table.get("importable"))
        skipped_rows = sum(int(table.get("count") or 0) for table in item.get("tables", []) if not table.get("importable"))
        return f"可导入 {importable_rows}，跳过 {skipped_rows}"

    def _livingmemory_note(self, note: Any) -> str:
        text = clean_text(note, 80)
        mapping = {
            "derived_fragment_not_imported": "派生事实碎片",
            "not_importable": "没有可导入正文",
        }
        return mapping.get(text, text or "不是完整记忆")

    def _livingmemory_usage(self) -> str:
        return (
            "LivingMemory 迁移与孤儿认领：\n"
            "/mcomp import_livingmemory preview [db_path]             预览旧库\n"
            "/mcomp import_livingmemory run [db_path] --bind-current  导入并将 global/孤儿记忆绑定到当前私聊\n"
            "/mcomp import_livingmemory claim_status                  查看待认领孤儿条数与可撤销批次\n"
            "/mcomp import_livingmemory claim_preview --bind-current  预览批量认领影响（零写库）\n"
            "/mcomp import_livingmemory claim --bind-current          自动备份并一键认领存量孤儿记忆\n"
            "/mcomp import_livingmemory undo <batch_id>               按批次完整无损撤销认领\n"
            "/mcomp import_livingmemory detail [db_path]              查看表结构详情"
        )
