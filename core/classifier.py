from __future__ import annotations

import re
from typing import Any

from .forward_extractor import strip_forward_digest_segments
from .identity import entity_for_current_target, entity_for_user, looks_like_command
from .models import EntityRef, MemoryRecord, SessionContext, clean_text
from .profile_quality import (
    extract_profile_candidates,
    profile_candidate_metadata,
    profile_rejection_reason,
)


class MemoryClassifier:
    def __init__(self, capture_min_chars: int = 2):
        self.capture_min_chars = max(1, int(capture_min_chars or 1))

    def from_user_message(self, ctx: SessionContext) -> MemoryRecord | None:
        text = clean_text(strip_forward_digest_segments(ctx.message_text), 1800)
        if len(text) < self.capture_min_chars or looks_like_command(text):
            return None

        visibility = "group_public" if ctx.scope == "group" else "private_pair"
        content = self._format_user_content(ctx, text)
        importance = self._importance_for_text(text)
        return MemoryRecord(
            memory_type="conversation_event",
            subject=entity_for_user(ctx),
            object=entity_for_current_target(ctx),
            scope=ctx.scope,
            session_id=ctx.session_id,
            platform=ctx.platform,
            message_id=ctx.message_id,
            group_id=ctx.group_id,
            visibility=visibility,
            sayability="indirect",
            reality_level="observed_utterance",
            lifecycle="raw_event",
            content=content,
            evidence=text,
            confidence=0.72,
            importance=importance,
            review_status="auto",
            tags=["user_message", ctx.scope],
            metadata={
                "raw_text": text,
                "sender_name": ctx.user_name,
                "sender_id": ctx.user_id,
                "owner_bot_id": clean_text(ctx.bot_id, 120),
            },
        )

    def from_bot_response(self, ctx: SessionContext, response_text: str) -> MemoryRecord | None:
        text = clean_text(response_text, 2000)
        if len(text) < self.capture_min_chars or looks_like_command(text):
            return None
        visibility = "group_public" if ctx.scope == "group" else "private_pair"
        target = entity_for_current_target(ctx)
        content = self._format_bot_content(ctx, text)
        return MemoryRecord(
            memory_type="self_action",
            subject=EntityRef.bot_self(bot_id=ctx.bot_id),
            object=target,
            scope=ctx.scope,
            session_id=ctx.session_id,
            platform=ctx.platform,
            message_id=ctx.message_id,
            group_id=ctx.group_id,
            visibility=visibility,
            sayability="direct",
            reality_level="bot_action",
            lifecycle="raw_event",
            content=content,
            evidence=text,
            confidence=0.9,
            importance=self._importance_for_text(text),
            review_status="auto",
            tags=["bot_response", ctx.scope],
            metadata={"response_text": text, "owner_bot_id": clean_text(ctx.bot_id, 120) or "self"},
        )

    def derived_user_memories(
        self,
        ctx: SessionContext,
        source_memory_id: str = "",
        *,
        llm_summarizer_active: bool = False,
        rules_only: bool = True,
        high_precision_only: bool = False,
    ) -> list[MemoryRecord]:
        own_raw = strip_forward_digest_segments(ctx.message_text)
        text = clean_text(own_raw, 1800)
        if len(text) < self.capture_min_chars or looks_like_command(text):
            return []

        explicit_fastpath_only = bool(llm_summarizer_active and not rules_only)
        records: list[MemoryRecord] = []
        visibility = "group_public" if ctx.scope == "group" else "private_pair"
        base = {
            "subject": entity_for_user(ctx),
            "object": entity_for_current_target(ctx),
            "scope": ctx.scope,
            "session_id": ctx.session_id,
            "platform": ctx.platform,
            "message_id": ctx.message_id,
            "group_id": ctx.group_id,
            "visibility": visibility,
            "sayability": "direct",
            "reality_level": "real_user_fact",
            "source_plugin": "memory_companion",
        }

        if explicit_fastpath_only:
            explicit_fact = self._extract_non_profile_memory(
                ctx, text, high_precision_only=True
            )
            facts = [explicit_fact] if explicit_fact else []
        else:
            profile_facts = self._extract_profile_facts(
                ctx,
                own_raw,
                llm_summarizer_active=llm_summarizer_active,
                rules_only=rules_only,
                high_precision_only=high_precision_only,
            )
            facts = profile_facts or [
                self._extract_non_profile_memory(
                    ctx, text, high_precision_only=high_precision_only
                )
            ]
        for fact in (item for item in facts if item):
            metadata = {
                "source_memory_id": source_memory_id,
                "extractor": "rule_v2",
                "proposal_stage": "explicit_fastpath" if explicit_fastpath_only else "collected",
                "proposal_protocol": "memory_proposal_v1",
                "attribution": "user",
                "owner_bot_id": clean_text(ctx.bot_id, 120),
            }
            if fact.get("profile_dimension"):
                metadata.update(
                    profile_candidate_metadata(fact, source_memory_id=source_memory_id)
                )
                metadata["independent_evidence_count"] = 1
                metadata["evidence_count"] = 1
            profile_state = clean_text(fact.get("profile_state"), 40) or "active"
            records.append(
                MemoryRecord(
                    memory_type=fact["memory_type"],
                    content=fact["content"],
                    evidence=text,
                    tags=fact["tags"],
                    lifecycle="stable_memory"
                    if profile_state == "active"
                    else "raw_event",
                    confidence=float(fact.get("confidence") or 0.82),
                    importance=float(fact.get("importance") or 0.68),
                    review_status="auto" if profile_state == "active" else "pending",
                    metadata=metadata,
                    **base,
                )
            )

        return records

    @staticmethod
    def profile_rejection_reason(text: Any) -> str:
        own_text = strip_forward_digest_segments(text)
        if not own_text:
            return ""
        return profile_rejection_reason(own_text)

    def external_record(
        self,
        *,
        content: str,
        memory_type: str = "external_event",
        subject: EntityRef | None = None,
        object: EntityRef | None = None,
        scope: str = "unknown",
        session_id: str = "",
        platform: str = "",
        message_id: str = "",
        group_id: str = "",
        visibility: str = "bot_self",
        sayability: str = "direct",
        reality_level: str = "bot_action",
        lifecycle: str = "stable_memory",
        confidence: float = 0.85,
        importance: float = 0.5,
        review_status: str = "auto",
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        source_plugin: str = "external",
        occurred_at: str = "",
    ) -> MemoryRecord:
        meta = dict(metadata) if isinstance(metadata, dict) else {}
        if isinstance(subject, EntityRef):
            resolved_subject = subject
        elif isinstance(subject, dict):
            resolved_subject = EntityRef(
                kind=clean_text(subject.get("kind"), 40) or "bot",
                id=clean_text(subject.get("id"), 120) or "self",
                name=clean_text(subject.get("name"), 120),
                role=clean_text(subject.get("role"), 60) or "self",
            )
        else:
            resolved_subject = EntityRef.bot_self()
        if isinstance(object, EntityRef):
            resolved_object = object
        elif isinstance(object, dict):
            resolved_object = EntityRef(
                kind=clean_text(object.get("kind"), 40) or "session",
                id=clean_text(object.get("id"), 120) or session_id,
                name=clean_text(object.get("name"), 120),
                role=clean_text(object.get("role"), 60) or "target_session",
            )
        else:
            resolved_object = EntityRef(kind="session", id=session_id, role="target_session")
        platform_clean = clean_text(platform, 80)
        platform_norm = platform_clean.casefold()
        bot_placeholders = {"", "self", "bot", "bot_self", "unknown", "none", "null"}
        owner_bot_id = ""
        for candidate in (
            resolved_subject.id if resolved_subject.kind == "bot" else "",
            meta.get("owner_bot_id"),
            meta.get("bot_id"),
        ):
            cleaned = clean_text(candidate, 120)
            if cleaned and cleaned.casefold() not in bot_placeholders and cleaned.casefold() != platform_norm:
                owner_bot_id = cleaned
                break
        if owner_bot_id and not clean_text(meta.get("owner_bot_id"), 120):
            meta["owner_bot_id"] = owner_bot_id
        return MemoryRecord(
            memory_type=memory_type,
            subject=resolved_subject,
            object=resolved_object,
            scope=scope,
            session_id=session_id,
            platform=platform_clean,
            message_id=message_id,
            group_id=group_id,
            visibility=visibility,
            sayability=sayability,
            reality_level=reality_level,
            lifecycle=lifecycle,
            content=clean_text(content, 4000),
            evidence=clean_text(content, 4000),
            confidence=confidence,
            importance=importance,
            owner_bot_id=owner_bot_id,
            review_status=review_status,
            tags=tags or ["external"],
            metadata=meta,
            occurred_at=clean_text(occurred_at, 80),
            source_plugin=source_plugin,
        )

    def _format_user_content(self, ctx: SessionContext, text: str) -> str:
        if ctx.scope == "group":
            name = ctx.user_name or ctx.user_id or "某个群成员"
            return f"群 {ctx.group_id or 'unknown'} 中，{name} 说过：{text}"
        name = ctx.user_name or ctx.user_id or "当前私聊用户"
        return f"私聊中，{name} 说过：{text}"

    def _format_bot_content(self, ctx: SessionContext, text: str) -> str:
        if ctx.scope == "group":
            return f"Bot 在群 {ctx.group_id or 'unknown'} 回复过：{text}"
        name = ctx.user_name or ctx.user_id or "当前私聊用户"
        return f"Bot 在与 {name} 的私聊中回复过：{text}"

    def _importance_for_text(self, text: str) -> float:
        score = 0.25
        if len(text) >= 30:
            score += 0.1
        if len(text) >= 80:
            score += 0.1
        important_markers = (
            "记住", "别忘", "喜欢", "讨厌", "生日", "名字", "主人", "朋友", "约定", "以后", "密码", "作品", "写了",
            "承诺", "答应", "保证", "发誓", "过敏", "不能吃", "习惯", "信任", "在意", "害怕", "担心", "难过",
            "叫我", "我是", "职业", "从事", "专业", "别问我", "不喜欢别人", "底线",
            "很重要", "最重要", "特别在意", "舍不得", "不能接受", "雷区", "星座", "血型",
            "在乎", "珍惜", "依赖", "孤独", "焦虑", "压力大",
        )
        if any(marker in text for marker in important_markers):
            score += 0.25
        return min(0.85, score)

    def _extract_preference_or_profile(self, ctx: SessionContext, text: str) -> dict[str, Any] | None:
        facts = self._extract_profile_facts(ctx, text)
        if facts:
            return facts[0]
        return self._extract_non_profile_memory(ctx, text)

    def _extract_profile_facts(
        self,
        ctx: SessionContext,
        text: str,
        *,
        llm_summarizer_active: bool = False,
        rules_only: bool = True,
        high_precision_only: bool = False,
    ) -> list[dict[str, Any]]:
        name = ctx.user_name or ctx.user_id or "当前用户"
        facts: list[dict[str, Any]] = []
        for candidate in extract_profile_candidates(
            text,
            llm_summarizer_active=llm_summarizer_active,
            rules_only=rules_only,
            high_precision_only=high_precision_only,
        ):
            label = clean_text(candidate.get("label"), 40)
            value = clean_text(candidate.get("profile_value"), 80)
            claim_summary = clean_text(candidate.get("claim_summary"), 120)
            content = (
                f"{name}：{claim_summary}"
                if claim_summary
                else f"{name}的{label}：{value}"
            )
            facts.append(
                {
                    **candidate,
                    "content": content,
                    "tags": [
                        "stable_fact",
                        str(candidate["memory_type"]),
                        label,
                        str(candidate["profile_dimension"]),
                    ],
                }
            )
        return facts

    def _extract_non_profile_memory(
        self,
        ctx: SessionContext,
        text: str,
        *,
        high_precision_only: bool = False,
    ) -> dict[str, Any] | None:
        """Keep non-profile legacy facts while requiring a direct full statement."""
        name = ctx.user_name or ctx.user_id or "当前用户"
        patterns = [
            # 明确要求记住 (retained even in high_precision_only mode)
            (
                r"^(?:请)?(?:记住|别忘了?|你要记得|务必记得|一定记得)(.{2,80})$",
                "explicit_memory",
                "明确要求",
                "{name}要求记住：{value}",
            ),
        ]
        if not high_precision_only:
            patterns.extend(
                [
                    # 承诺/约定
                    (
                        r"^(?:我|咱|俺)(?:保证|发誓|答应你|跟你约定|说好了)(.{2,60})$",
                        "explicit_memory",
                        "承诺/约定",
                        "{name}承诺约定：{value}",
                    ),
                    (
                        r"^(?:下次|以后|明天|回头|之后)(?:一定|肯定会|一定会|保证)(.{2,40})$",
                        "explicit_memory",
                        "承诺",
                        "{name}承诺：{value}",
                    ),
                    # 关系表达
                    (
                        r"^(?:你|你呀)(?:是我|是咱)(?:最|特别|很)?(.{2,20})(?:朋友|伙伴|重要的人|信任的人)$",
                        "relationship_claim",
                        "关系定位",
                        "{name}表示关系定位：{value}",
                    ),
                    (
                        r"^(?:我|咱|俺)(?:很|特别|真的|最)?(?:信任|依赖|在意|在乎|珍惜)(.{2,30})$",
                        "relationship_claim",
                        "关系表达",
                        "{name}表达过：{value}",
                    ),
                ]
            )
        for pattern, memory_type, label, template in patterns:
            match = re.fullmatch(pattern, text)
            if not match:
                continue
            value = clean_text(match.group(1).strip(" ，。！？!?.：:"), 80)
            if not value:
                continue
            return {
                "memory_type": memory_type,
                "content": template.format(name=name, value=value),
                "tags": ["stable_fact", memory_type, label],
            }
        return None
