"""Single-source-of-truth ACL & visibility access evaluator for the Topology UI.

This module mirrors the exact precedence enforced at retrieval time by
``core/service.py`` (``_scope_feature_enabled``), ``core/visibility.py``
(``VisibilityPolicy.is_visible``), and ``core/retrieval.py``
(``_search_visibility_reason``, ``_acl_deny_reason``, ``_acl_visibility_reason``,
``_acl_privacy_guard_reason``).

Pure, zero-IO functions so both ``page_api.py`` and parity tests can call it
directly without duplicating implicit-rule logic in frontend JavaScript.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .identity import canonical_user_id, identity_merge_enabled
from .models import clean_text

_VALID_SCOPES = frozenset({"private", "group"})
_BOT_PLACEHOLDER_IDS = frozenset(
    {"", "self", "bot", "bot_self", "unknown", "role", "none", "null"}
)


def normalize_acl_mode(mode: Any, *, scope: str = "") -> str:
    text = clean_text(mode, 20).lower()
    if text in {"blacklist", "deny", "block"}:
        return "blacklist"
    if text in {"whitelist", "allow"}:
        return "whitelist"
    return "blacklist" if clean_text(scope, 40).lower() == "group" else "whitelist"


def normalize_acl_effect(effect: Any) -> str:
    return "deny" if clean_text(effect, 20).lower() in {"deny", "block", "blacklist"} else "allow"


@dataclass(frozen=True, slots=True)
class AccessDecisionStep:
    layer: int
    title_zh: str
    passed: bool | None
    matched: bool
    code: str
    detail_zh: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "title_zh": self.title_zh,
            "passed": self.passed,
            "matched": self.matched,
            "code": self.code,
            "detail_zh": self.detail_zh,
        }


@dataclass(frozen=True, slots=True)
class WindowAccessVerdict:
    owner_scope: str
    owner_id: str
    reader_scope: str
    reader_id: str
    effective_allowed: bool
    effective_state: str
    explicit_effect: str
    explicit_rule_id: str
    redundant_rule: bool
    conditional_note: str
    reason_code: str
    reason_zh: str
    steps: tuple[AccessDecisionStep, ...] = ()
    suggested_actions: tuple[dict[str, str], ...] = ()

    def as_compact_dict(self) -> dict[str, Any]:
        """Compact payload used inside /acl/matrix effective_pairs."""
        return {
            "owner_scope": self.owner_scope,
            "owner_id": self.owner_id,
            "reader_scope": self.reader_scope,
            "reader_id": self.reader_id,
            "effective_allowed": self.effective_allowed,
            "effective_state": self.effective_state,
            "explicit_effect": self.explicit_effect,
            "explicit_rule_id": self.explicit_rule_id,
            "redundant_rule": self.redundant_rule,
            "conditional_note": self.conditional_note,
            "reason_code": self.reason_code,
            "reason_zh": self.reason_zh,
        }

    def as_explain_dict(self) -> dict[str, Any]:
        """Full explain payload returned by GET /acl/explain."""
        data = self.as_compact_dict()
        data["steps"] = [step.as_dict() for step in self.steps]
        data["suggested_actions"] = [dict(action) for action in self.suggested_actions]
        return data


@dataclass(slots=True)
class AclEvaluationContext:
    scope_control: dict[str, bool] = field(default_factory=dict)
    visibility: dict[str, bool] = field(default_factory=dict)
    rules: list[dict[str, Any]] = field(default_factory=list)
    policies: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    window_categories: dict[tuple[str, str], str] = field(default_factory=dict)
    rule_index: dict[tuple[str, str, str, str], dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.rule_index and self.rules:
            self.rebuild_index()

    def rebuild_index(self) -> None:
        idx: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for rule in self.rules:
            if not bool(rule.get("enabled", True)):
                continue
            o_scope = clean_text(rule.get("owner_scope"), 40).lower()
            o_id = clean_text(rule.get("owner_id"), 160)
            r_scope = clean_text(rule.get("reader_scope"), 40).lower()
            r_id = clean_text(rule.get("reader_id"), 160)
            if o_scope in _VALID_SCOPES and r_scope in _VALID_SCOPES and o_id and r_id:
                idx[(o_scope, o_id, r_scope, r_id)] = rule
        self.rule_index = idx

    def scope_flag(self, scope: str, feature: str, default: bool = True) -> bool:
        return bool(self.scope_control.get(f"{scope}_{feature}_enabled", default))

    def vis_flag(self, key: str, default: bool) -> bool:
        return bool(self.visibility.get(key, default))

    def effective_policy(self, scope: str, window_id: str) -> dict[str, Any]:
        stored = self.policies.get((scope, window_id))
        default_mode = "blacklist" if scope == "group" else "whitelist"
        if isinstance(stored, Mapping):
            return {
                "read_mode": normalize_acl_mode(stored.get("read_mode"), scope=scope),
                "share_mode": normalize_acl_mode(stored.get("share_mode"), scope=scope),
                "capture_enabled": stored.get("capture_enabled"),
                "recall_enabled": stored.get("recall_enabled"),
                "has_custom_policy": True,
            }
        return {
            "read_mode": default_mode,
            "share_mode": default_mode,
            "capture_enabled": None,
            "recall_enabled": None,
            "has_custom_policy": False,
        }

    def effective_recall_enabled(self, scope: str, window_id: str) -> tuple[bool, str]:
        policy = self.effective_policy(scope, window_id)
        override = policy.get("recall_enabled")
        if override is not None:
            return bool(override), "window_override"
        return self.scope_flag(scope, "recall", True), "global_scope"


def build_evaluation_context(
    *,
    scope_control: Mapping[str, Any] | None = None,
    visibility: Mapping[str, Any] | None = None,
    rules: Sequence[Mapping[str, Any]] | None = None,
    policies: Sequence[Mapping[str, Any]] | None = None,
    windows: Sequence[Mapping[str, Any]] | None = None,
) -> AclEvaluationContext:
    sc = {
        "private_capture_enabled": bool((scope_control or {}).get("private_capture_enabled", True)),
        "group_capture_enabled": bool((scope_control or {}).get("group_capture_enabled", True)),
        "private_recall_enabled": bool((scope_control or {}).get("private_recall_enabled", True)),
        "group_recall_enabled": bool((scope_control or {}).get("group_recall_enabled", True)),
        "private_topology_enabled": bool((scope_control or {}).get("private_topology_enabled", True)),
        "group_topology_enabled": bool((scope_control or {}).get("group_topology_enabled", True)),
    }
    vis = {
        "enable_acl_rules": bool((visibility or {}).get("enable_acl_rules", True)),
        "allow_group_public_in_private": bool((visibility or {}).get("allow_group_public_in_private", False)),
        "allow_self_timeline_everywhere": bool((visibility or {}).get("allow_self_timeline_everywhere", True)),
        "hide_pending_review": bool((visibility or {}).get("hide_pending_review", True)),
    }
    policy_map: dict[tuple[str, str], dict[str, Any]] = {}
    for p in policies or ():
        ws = clean_text(p.get("window_scope"), 40).lower()
        wid = clean_text(p.get("window_id"), 160)
        if ws in _VALID_SCOPES and wid:
            policy_map[(ws, wid)] = dict(p)
    cat_map: dict[tuple[str, str], str] = {}
    for w in windows or ():
        ws = clean_text(w.get("scope"), 40).lower()
        wid = clean_text(w.get("id") or w.get("target_id"), 160)
        cat = clean_text(w.get("window_category"), 40)
        if ws in _VALID_SCOPES and wid and cat:
            cat_map[(ws, wid)] = cat
    return AclEvaluationContext(
        scope_control=sc,
        visibility=vis,
        rules=[dict(r) for r in (rules or ())],
        policies=policy_map,
        window_categories=cat_map,
    )


def _mode_zh(mode: str) -> str:
    return "默认开放（黑名单）" if mode == "blacklist" else "默认隔离（白名单）"


def _scope_zh(scope: str) -> str:
    return "群聊" if scope == "group" else "私聊"


def _clean_human_actor_ids(
    actors: Iterable[str] | None,
    *,
    bot_ids: Iterable[str] = (),
    group_id: str = "",
) -> set[str]:
    excluded = {clean_text(bid, 160).casefold() for bid in bot_ids if clean_text(bid, 160)}
    if group_id:
        excluded.add(clean_text(group_id, 160).casefold())
    cleaned: set[str] = set()
    for raw in actors or ():
        uid = clean_text(raw, 160)
        folded = uid.casefold()
        if not uid or folded in _BOT_PLACEHOLDER_IDS or folded in excluded:
            continue
        cleaned.add(uid)
    return cleaned


def _speaker_is_solo_actor(speaker_id: str, human_actors: set[str]) -> bool:
    if not speaker_id or not human_actors:
        return False
    if identity_merge_enabled():
        canon_speaker = canonical_user_id(speaker_id)
        canon_actors = {canonical_user_id(uid) or uid for uid in human_actors}
        return bool(canon_speaker) and canon_actors == {canon_speaker}
    return human_actors == {speaker_id}


def audience_block(
    owner: tuple[str, str] | None,
    reader: tuple[str, str] | None,
    speaker: str,
    actors: Iterable[str],
    *,
    allowed: bool,
    sensitive: bool = False,
    bot_ids: Iterable[str] = (),
    is_multi_speaker_summary: bool = False,
) -> str:
    """Enforce audience-level privacy when a memory crosses windows.

    Window routes decide whether ``owner -> reader`` is permitted at all; this
    guard checks whether *this specific memory* may surface for *this speaker*:
    - Sensitive or restricted memories never cross windows.
    - Explicitly authorized ``private -> group`` memories are strictly scoped
      to the private owner speaking in the group.
    - Cross-group ``group_public`` memories without an explicit ``allow`` rule
      only follow a single solo human speaker (ignoring Bot-self / group container
      IDs); multi-speaker summaries and multi-user memories stay blocked as
      ``other_group_audience`` unless explicitly authorized.
    """
    if not owner or not reader or owner == reader:
        return ""
    if sensitive:
        return "cross_window_sensitive"
    if reader[0] != "group":
        return ""
    excluded_bots = {clean_text(b, 160) for b in bot_ids if clean_text(b, 160)}
    excluded_folded = {b.casefold() for b in excluded_bots}
    speaker_id = clean_text(speaker, 160)
    if speaker_id.casefold() in _BOT_PLACEHOLDER_IDS or speaker_id.casefold() in excluded_folded:
        speaker_id = ""
    if owner[0] == "private" and allowed and owner[1] != speaker_id:
        return "group_private_memory_actor_not_current_sender"
    if owner[0] == "group" and not allowed:
        if is_multi_speaker_summary:
            return "other_group_audience"
        human_actors = _clean_human_actor_ids(
            actors,
            bot_ids=excluded_bots,
            group_id=owner[1],
        )
        if not _speaker_is_solo_actor(speaker_id, human_actors):
            return "other_group_audience"
    return ""


def evaluate_window_access(
    owner_scope: str,
    owner_id: str,
    reader_scope: str,
    reader_id: str,
    ctx: AclEvaluationContext,
    *,
    speaker_id: str | None = None,
    actor_id: str = "",
    actors: Iterable[str] | None = None,
    sensitive: bool = False,
    bot_ids: Iterable[str] = (),
    is_multi_speaker_summary: bool = False,
) -> WindowAccessVerdict:
    """Evaluate whether ``reader`` can read long-term memories originating in ``owner``.

    When ``speaker_id`` is omitted, returns the 4-layer window-route verdict used
    by ``/acl/matrix`` and ``/acl/explain``. When ``speaker_id`` is provided,
    applies the exact same speaker-participation and audience checks enforced by
    ``VisibilityPolicy.is_visible`` and ``RetrievalEngine._search_visibility_reason``.
    """
    route = _evaluate_window_route(owner_scope, owner_id, reader_scope, reader_id, ctx)
    o_scope = route.owner_scope
    o_id = route.owner_id
    r_scope = route.reader_scope
    r_id = route.reader_id

    if (
        (o_scope == r_scope and o_id == r_id)
        or route.effective_state == "non_recallable"
        or route.reason_code in {"reader_recall_disabled", "topology_disabled", "acl_denied"}
    ):
        return route

    if speaker_id is None:
        return route

    if sensitive:
        condition = "敏感或受限内容不会跨窗口召回。"
        step = AccessDecisionStep(
            layer=5,
            title_zh="第 5 层 · 当前发言人与敏感度护栏",
            passed=False,
            matched=True,
            code="cross_window_sensitive",
            detail_zh=condition,
        )
        return replace(
            route,
            effective_allowed=False,
            effective_state="implicit_deny",
            reason_code="cross_window_sensitive",
            reason_zh=condition,
            conditional_note=condition,
            steps=(*route.steps, step),
        )

    actor_pool: Iterable[str] = actors if actors is not None else ((actor_id,) if actor_id else ())
    excluded_bots = {clean_text(b, 160) for b in bot_ids if clean_text(b, 160)}
    excluded_folded = {b.casefold() for b in excluded_bots}
    clean_speaker = clean_text(speaker_id, 160)
    if clean_speaker.casefold() in _BOT_PLACEHOLDER_IDS or clean_speaker.casefold() in excluded_folded:
        clean_speaker = ""
    human_actors = _clean_human_actor_ids(
        actor_pool,
        bot_ids=excluded_bots,
        group_id=o_id if o_scope == "group" else "",
    )

    # Layer 3 parity: non-sensitive group_public memories in which the current
    # speaker directly participated follow the speaker across groups unless
    # vetoed by Layer 1 (topology/recall off) or Layer 2 (explicit deny).
    if (
        o_scope == "group"
        and r_scope == "group"
        and not route.effective_allowed
        and not is_multi_speaker_summary
        and _speaker_is_solo_actor(clean_speaker, human_actors)
    ):
        note = "当前发言人直接参与了原群的非敏感公开互动，可随人跨群召回（显式拒绝除外）。"
        step = AccessDecisionStep(
            layer=5,
            title_zh="第 5 层 · 当前发言人与敏感度护栏",
            passed=True,
            matched=True,
            code="same_person_other_group",
            detail_zh=note,
        )
        return replace(
            route,
            effective_allowed=True,
            effective_state="implicit_allow",
            reason_code="same_person_other_group",
            reason_zh="发言人本人参与的原群公开记忆跨群可见",
            conditional_note=note,
            steps=(*route.steps, step),
        )

    if not route.effective_allowed:
        return route

    explicit_allowed = route.reason_code == "acl_allowed"
    blocked = audience_block(
        (o_scope, o_id),
        (r_scope, r_id),
        clean_speaker,
        human_actors,
        allowed=explicit_allowed,
        sensitive=sensitive,
        bot_ids=excluded_bots,
        is_multi_speaker_summary=is_multi_speaker_summary,
    )
    if not blocked:
        return route

    if blocked == "group_private_memory_actor_not_current_sender":
        condition = "已授权的私聊记忆仅限私聊本人发言时作为候选，不会暴露给群内其他成员。"
    else:
        condition = "未显式授权跨群互通时，仅当前发言人本人参与过的公开群记忆可跨群召回，他人的原群记忆保持隔离。"
    step = AccessDecisionStep(
        layer=5,
        title_zh="第 5 层 · 当前发言人与敏感度护栏",
        passed=False,
        matched=True,
        code=blocked,
        detail_zh=condition,
    )
    return replace(
        route,
        effective_allowed=False,
        effective_state="implicit_deny",
        reason_code=blocked,
        reason_zh=condition,
        conditional_note=condition,
        steps=(*route.steps, step),
    )


def _evaluate_window_route(
    owner_scope: str,
    owner_id: str,
    reader_scope: str,
    reader_id: str,
    ctx: AclEvaluationContext,
) -> WindowAccessVerdict:
    """Evaluate whether ``reader`` can read long-term memories originating in ``owner``."""
    o_scope = clean_text(owner_scope, 40).lower()
    o_id = clean_text(owner_id, 160)
    r_scope = clean_text(reader_scope, 40).lower()
    r_id = clean_text(reader_id, 160)

    pair = (o_scope, o_id, r_scope, r_id)
    rule = ctx.rule_index.get(pair)
    explicit_effect = normalize_acl_effect(rule.get("effect")) if rule else ""
    explicit_rule_id = clean_text(rule.get("id"), 120) if rule else ""

    # 0. Same window
    if o_scope == r_scope and o_id == r_id:
        recall_ok, recall_src = ctx.effective_recall_enabled(r_scope, r_id)
        if not recall_ok:
            src_label = "本窗口单独关闭了召回" if recall_src == "window_override" else f"全局「{_scope_zh(r_scope)}召回」开关已关闭"
            step = AccessDecisionStep(
                layer=1,
                title_zh="全局与单窗总开关",
                passed=False,
                matched=True,
                code="reader_recall_disabled",
                detail_zh=f"当前窗口本身已关闭记忆召回（{src_label}），不会注入任何记忆。",
            )
            return WindowAccessVerdict(
                owner_scope=o_scope,
                owner_id=o_id,
                reader_scope=r_scope,
                reader_id=r_id,
                effective_allowed=False,
                effective_state="blocked_topology",
                explicit_effect="",
                explicit_rule_id="",
                redundant_rule=False,
                conditional_note="",
                reason_code="reader_recall_disabled",
                reason_zh=f"当前窗口已关闭召回（{src_label}）",
                steps=(step,),
            )
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=True,
            effective_state="self",
            explicit_effect="",
            explicit_rule_id="",
            redundant_rule=False,
            conditional_note="",
            reason_code="same_window",
            reason_zh="同窗口自身记忆，无需跨窗授权",
            steps=(
                AccessDecisionStep(
                    layer=1,
                    title_zh="同窗口自身检查",
                    passed=True,
                    matched=True,
                    code="same_window",
                    detail_zh="记忆来源与当前聊天是同一个窗口，默认直接可读。",
                ),
            ),
        )

    # 0.5 Storage-only bot_personal_archive bucket (excluded from recallable_memories view)
    owner_cat = ctx.window_categories.get((o_scope, o_id), "")
    if owner_cat == "bot_personal_archive" or o_id.lower().startswith("bot_personal:"):
        timeline_on = ctx.vis_flag("allow_self_timeline_everywhere", True)
        redundant = bool(explicit_rule_id)
        detail = (
            "该窗口是内部「Bot 自我日程归档」存储引用，已被 recallable_memories 视图排除在普通跨窗检索之外；"
            "Bot 自我时间线由全局配置「共享 Bot 自我时间线（allow_self_timeline_everywhere）」统一控制"
            f"（当前{'已开启' if timeline_on else '已关闭'}），无需添加 ACL 跨窗规则。"
        )
        actions: list[dict[str, str]] = []
        if explicit_rule_id:
            actions.append({"action": "delete_rule", "label": "清理无效旧规则"})
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=False,
            effective_state="non_recallable",
            explicit_effect=explicit_effect,
            explicit_rule_id=explicit_rule_id,
            redundant_rule=redundant,
            conditional_note="内部归档通道不参与普通 ACL 放行，已有规则可安全清理。",
            reason_code="bot_personal_archive_non_recallable",
            reason_zh="内部角色日程归档，不参与普通跨窗召回（无需授权）",
            steps=(
                AccessDecisionStep(
                    layer=1,
                    title_zh="内部归档通道检查",
                    passed=False,
                    matched=True,
                    code="bot_personal_archive_non_recallable",
                    detail_zh=detail,
                ),
            ),
            suggested_actions=tuple(actions),
        )

    steps: list[AccessDecisionStep] = []
    enable_acl = ctx.vis_flag("enable_acl_rules", True)
    allow_g2p = ctx.vis_flag("allow_group_public_in_private", False)

    # Layer 1: Reader recall toggle & topology scope toggles
    recall_ok, recall_src = ctx.effective_recall_enabled(r_scope, r_id)
    if not recall_ok:
        src_label = "本窗口策略关闭了参与召回" if recall_src == "window_override" else f"全局「{_scope_zh(r_scope)}召回」开关已关闭"
        steps.append(
            AccessDecisionStep(
                layer=1,
                title_zh="第 1 层 · 全局与单窗总开关",
                passed=False,
                matched=True,
                code="reader_recall_disabled",
                detail_zh=f"读取方已关闭记忆召回（{src_label}），不会读取任何记忆。",
            )
        )
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=False,
            effective_state="blocked_topology",
            explicit_effect=explicit_effect,
            explicit_rule_id=explicit_rule_id,
            redundant_rule=False,
            conditional_note="",
            reason_code="reader_recall_disabled",
            reason_zh=f"读取方未开启召回（{src_label}）",
            steps=tuple(steps),
        )

    owner_topo = ctx.scope_flag(o_scope, "topology", True)
    reader_topo = ctx.scope_flag(r_scope, "topology", True)
    if enable_acl and (not owner_topo or not reader_topo):
        off_scope = _scope_zh(o_scope) if not owner_topo else _scope_zh(r_scope)
        steps.append(
            AccessDecisionStep(
                layer=1,
                title_zh="第 1 层 · 全局与单窗总开关",
                passed=False,
                matched=True,
                code="topology_disabled",
                detail_zh=f"全局「{off_scope}参与权限拓扑」开关已关闭，所有涉及{off_scope}的跨窗口读取均被拦截。",
            )
        )
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=False,
            effective_state="blocked_topology",
            explicit_effect=explicit_effect,
            explicit_rule_id=explicit_rule_id,
            redundant_rule=False,
            conditional_note="",
            reason_code="topology_disabled",
            reason_zh=f"{off_scope}参与权限拓扑已关闭",
            steps=tuple(steps),
        )

    steps.append(
        AccessDecisionStep(
            layer=1,
            title_zh="第 1 层 · 全局与单窗总开关",
            passed=True,
            matched=False,
            code="switches_enabled",
            detail_zh="读取方召回已开启，且两侧均允许参与权限拓扑。",
        )
    )

    # Layer 2: Explicit deny rule (unconditional veto when enable_acl_rules is on)
    if enable_acl and explicit_effect == "deny":
        steps.append(
            AccessDecisionStep(
                layer=2,
                title_zh="第 2 层 · 显式拒绝规则（一票否决）",
                passed=False,
                matched=True,
                code="acl_denied",
                detail_zh="命中显式「拒绝」规则；拒绝规则优先级最高，会覆盖群间默认互通、私聊可见群等默认放行。",
            )
        )
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=False,
            effective_state="explicit_deny",
            explicit_effect="deny",
            explicit_rule_id=explicit_rule_id,
            redundant_rule=False,
            conditional_note="",
            reason_code="acl_denied",
            reason_zh="已设置显式「拒绝」规则（一票否决）",
            steps=tuple(steps),
            suggested_actions=(
                {"action": "delete_rule", "label": "清除拒绝规则（恢复默认）"},
                {"action": "allow", "label": "改为显式允许"},
            ),
        )

    steps.append(
        AccessDecisionStep(
            layer=2,
            title_zh="第 2 层 · 显式拒绝规则（一票否决）",
            passed=True,
            matched=False,
            code="no_explicit_deny",
            detail_zh="未设置显式拒绝规则，继续检查内容可见性与放行策略。",
        )
    )

    # Layer 3: VisibilityPolicy global defaults
    # group_public -> private when allow_group_public_in_private=True wins BEFORE ACL allow rules.
    if o_scope == "group" and r_scope == "private" and allow_g2p:
        is_redundant = explicit_effect == "allow"
        extra = "（当前还存在一条多余的显式「允许」规则，删掉后依然可读。）" if is_redundant else ""
        steps.append(
            AccessDecisionStep(
                layer=3,
                title_zh="第 3 层 · 内容可见性与全局默认策略",
                passed=True,
                matched=True,
                code="group_public_allowed_in_private",
                detail_zh=f"全局配置「私聊可见群公共记忆（allow_group_public_in_private）」已开启，所有群公共记忆默认对私聊放行。{extra}",
            )
        )
        actions = []
        if is_redundant:
            actions.append({"action": "delete_rule", "label": "清除冗余允许规则"})
        actions.append({"action": "deny", "label": "设为显式拒绝（阻止此群进入私聊）"})
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=True,
            effective_state="explicit_allow_redundant" if is_redundant else "implicit_allow",
            explicit_effect=explicit_effect,
            explicit_rule_id=explicit_rule_id,
            redundant_rule=is_redundant,
            conditional_note="",
            reason_code="group_public_allowed_in_private",
            reason_zh=(
                "全局「私聊可见群公共记忆」已放行（当前允许规则冗余）"
                if is_redundant
                else "全局「私聊可见群公共记忆」默认放行"
            ),
            steps=tuple(steps),
            suggested_actions=tuple(actions),
        )

    steps.append(
        AccessDecisionStep(
            layer=3,
            title_zh="第 3 层 · 内容可见性与全局默认策略",
            passed=None,
            matched=False,
            code="visibility_deferred_to_acl",
            detail_zh=(
                "跨群公共记忆不直接由全局私聊开关放行，交由第 4 层跨窗权限判定；"
                "注：同一发言人本人在他群公开发言的相关记忆默认可随人可见（显式拒绝除外）。"
                if o_scope == "group" and r_scope == "group"
                else "默认可见性未直接放行，交由第 4 层跨窗规则与窗口模式判定。"
            ),
        )
    )

    # Layer 4: ACL allow rules & per-window read/share modes
    # Note: when enable_acl_rules=False, RetrievalEngine passes _empty_acl_state()
    # (no explicit rules, no custom window policies, no disabled topology scopes),
    # so scope defaults still apply (group defaults to blacklist/blacklist -> mutual read;
    # private defaults to whitelist -> isolated).
    if not enable_acl:
        owner_share = "blacklist" if o_scope == "group" else "whitelist"
        reader_read = "blacklist" if r_scope == "group" else "whitelist"
        if owner_share == "blacklist" and reader_read == "blacklist" and not (o_scope == "private" and r_scope == "group"):
            steps.append(
                AccessDecisionStep(
                    layer=4,
                    title_zh="第 4 层 · 跨窗显式规则与窗口默认模式",
                    passed=True,
                    matched=True,
                    code="acl_blacklist_default",
                    detail_zh="全局「启用卡片权限（enable_acl_rules）」已关闭（忽略自定义规则与策略），群聊沿用默认黑名单互通。",
                )
            )
            return WindowAccessVerdict(
                owner_scope=o_scope,
                owner_id=o_id,
                reader_scope=r_scope,
                reader_id=r_id,
                effective_allowed=True,
                effective_state="implicit_allow",
                explicit_effect=explicit_effect,
                explicit_rule_id=explicit_rule_id,
                redundant_rule=bool(explicit_rule_id),
                conditional_note="全局「启用卡片权限」已关闭，自定义规则暂不生效。",
                reason_code="acl_blacklist_default",
                reason_zh="群间默认互通（卡片权限总开关已关闭，按默认黑名单放行）",
                steps=tuple(steps),
            )
        steps.append(
            AccessDecisionStep(
                layer=4,
                title_zh="第 4 层 · 跨窗显式规则与窗口默认模式",
                passed=False,
                matched=True,
                code="acl_rules_disabled",
                detail_zh="全局配置「启用卡片权限（enable_acl_rules）」已关闭，自定义规则与策略不生效，当前方向按默认隔离。",
            )
        )
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=False,
            effective_state="implicit_deny",
            explicit_effect=explicit_effect,
            explicit_rule_id=explicit_rule_id,
            redundant_rule=bool(explicit_rule_id),
            conditional_note="",
            reason_code="acl_rules_disabled",
            reason_zh="全局「启用卡片权限」已关闭，默认隔离",
            steps=tuple(steps),
        )

    owner_pol = ctx.effective_policy(o_scope, o_id)
    reader_pol = ctx.effective_policy(r_scope, r_id)
    owner_share = owner_pol["share_mode"]
    reader_read = reader_pol["read_mode"]
    requires_explicit_allow = o_scope == "private" and r_scope == "group"
    is_group_to_group = o_scope == "group" and r_scope == "group"
    is_private_to_private = o_scope == "private" and r_scope == "private"
    private_to_private_note = (
        "📝 仅共享已生成的长期记忆摘要，不包含对方尚未总结的当天原始聊天记录（timeline）；"
        "建议仅按需授权目标窗口，避免全开导致召回串味。"
    )
    group_default_note = (
        "群间默认仅随人可见当前发言人本人的非敏感公开资料；"
        "如需共享完整群聊摘要或检索其他群友记录，请显式开启「允许跨群共享」。"
    )
    both_blacklist = owner_share == "blacklist" and reader_read == "blacklist"
    # Group-to-group explicit ALLOW unlocks full cross-group summaries and peer memories
    # beyond default solo-speaker recall, so it is never redundant with default blacklist mode.
    would_blacklist_allow = both_blacklist and not requires_explicit_allow and not is_group_to_group

    if explicit_effect == "allow":
        is_redundant = would_blacklist_allow
        if requires_explicit_allow:
            cond_note = "🛡️ 隐私护栏生效：仅当私聊本人发言且问题与该记忆直接相关时作为候选，绝不会泄露给群里其他人。"
        elif is_private_to_private:
            cond_note = private_to_private_note
        elif is_group_to_group:
            cond_note = "已放行该群的完整公共记忆（含群聊摘要与群友公开记录）；敏感与私聊记忆仍保持隔离。"
        else:
            cond_note = ""
        detail = (
            f"命中显式「允许」规则。但注意：来源方共享模式为「{_mode_zh(owner_share)}」且读取方读取模式为「{_mode_zh(reader_read)}」，"
            "删掉此规则后两者依然默认互通（属于冗余规则）。"
            + (f" {cond_note}" if cond_note else "")
            if is_redundant
            else (
                "命中显式「允许」规则，放行该方向跨窗完整公共记忆读取。"
                + (f" {cond_note}" if cond_note else "")
                if is_group_to_group
                else "命中显式「允许」规则，放行该方向跨窗读取。"
                + (f" {cond_note}" if cond_note else "")
            )
        )
        steps.append(
            AccessDecisionStep(
                layer=4,
                title_zh="第 4 层 · 跨窗显式规则与窗口默认模式",
                passed=True,
                matched=True,
                code="acl_allowed",
                detail_zh=detail,
            )
        )
        actions = []
        if is_redundant:
            actions.append({"action": "delete_rule", "label": "清除冗余规则"})
            actions.append({"action": "deny", "label": "改为显式拒绝"})
        else:
            actions.append(
                {
                    "action": "delete_rule",
                    "label": "撤销跨群共享（恢复默认）" if is_group_to_group else "撤销允许（恢复默认隔离）",
                }
            )
            actions.append({"action": "deny", "label": "改为显式拒绝"})
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=True,
            effective_state="explicit_allow_redundant" if is_redundant else "explicit_allow",
            explicit_effect="allow",
            explicit_rule_id=explicit_rule_id,
            redundant_rule=is_redundant,
            conditional_note=cond_note,
            reason_code="acl_allowed",
            reason_zh=(
                "显式允许（但双方默认黑名单已互通，此规则冗余）"
                if is_redundant
                else (
                    "显式允许（仅限私聊本人发言且直接相关）"
                    if requires_explicit_allow
                    else (
                        "已开启显式跨群共享（可读原群摘要与群友公开记忆）"
                        if is_group_to_group
                        else "已设置显式「允许」规则"
                    )
                )
            ),
            steps=tuple(steps),
            suggested_actions=tuple(actions),
        )

    if both_blacklist:
        if requires_explicit_allow:
            steps.append(
                AccessDecisionStep(
                    layer=4,
                    title_zh="第 4 层 · 跨窗显式规则与窗口默认模式",
                    passed=False,
                    matched=True,
                    code="acl_privacy_guard_requires_allow",
                    detail_zh="虽然两侧模式均为「默认开放（黑名单）」，但系统对「私聊 → 群聊」强制启用隐私护栏，必须显式点「允许」才可放行。",
                )
            )
            return WindowAccessVerdict(
                owner_scope=o_scope,
                owner_id=o_id,
                reader_scope=r_scope,
                reader_id=r_id,
                effective_allowed=False,
                effective_state="implicit_deny",
                explicit_effect="",
                explicit_rule_id="",
                redundant_rule=False,
                conditional_note="私聊进入群聊受隐私护栏保护，必须显式允许。",
                reason_code="acl_privacy_guard_requires_allow",
                reason_zh="私聊进群隐私护栏拦截（必须显式允许）",
                steps=tuple(steps),
                suggested_actions=({"action": "allow", "label": "显式允许（仅本人相关时生效）"},),
            )
        cond_note = (
            group_default_note
            if is_group_to_group
            else (private_to_private_note if is_private_to_private else "")
        )
        detail_zh = (
            f"未设显式规则；来源方共享模式为「{_mode_zh(owner_share)}」且读取方读取模式为「{_mode_zh(reader_read)}」。"
            f"{group_default_note}"
            if is_group_to_group
            else (
                f"未设显式规则；来源方共享模式为「{_mode_zh(owner_share)}」且读取方读取模式为「{_mode_zh(reader_read)}」，"
                "双方均默认开放，因此实际互通。"
                + (f" {cond_note}" if cond_note else "")
            )
        )
        steps.append(
            AccessDecisionStep(
                layer=4,
                title_zh="第 4 层 · 跨窗显式规则与窗口默认模式",
                passed=True,
                matched=True,
                code="acl_blacklist_default",
                detail_zh=detail_zh,
            )
        )
        suggested = (
            (
                {"action": "allow", "label": "允许跨群共享（含摘要与群友记录）"},
                {"action": "deny", "label": "设为显式拒绝（阻断此方向）"},
            )
            if is_group_to_group
            else ({"action": "deny", "label": "设为显式拒绝（阻断此方向）"},)
        )
        return WindowAccessVerdict(
            owner_scope=o_scope,
            owner_id=o_id,
            reader_scope=r_scope,
            reader_id=r_id,
            effective_allowed=True,
            effective_state="implicit_allow",
            explicit_effect="",
            explicit_rule_id="",
            redundant_rule=False,
            conditional_note=cond_note,
            reason_code="acl_blacklist_default",
            reason_zh=(
                "群间默认仅随人可见本人公开资料；互通群聊摘要与群友记录需显式开启「允许跨群共享」"
                if is_group_to_group
                else "双方均为默认开放（黑名单）模式"
            ),
            steps=tuple(steps),
            suggested_actions=suggested,
        )

    # Otherwise blocked by whitelist mode on at least one side
    if o_scope == "private" and r_scope == "group":
        code = "private_pair_not_current_private"
        reason_zh = "私聊默认隔离，不会进入群聊"
    elif o_scope == "private" and r_scope == "private":
        code = "other_private_pair"
        reason_zh = "私聊默认隔离（白名单模式）"
    else:
        code = "other_group_public"
        reason_zh = "默认隔离（至少一侧为白名单模式）"

    cond_note = (
        "注：若同一发言人在原群公开发言的内容与其在当前群的问题相关，本人公开记忆仍可能随人可见；如需彻底阻断请点「拒绝」。"
        if o_scope == "group" and r_scope == "group"
        else ""
    )
    steps.append(
        AccessDecisionStep(
            layer=4,
            title_zh="第 4 层 · 跨窗显式规则与窗口默认模式",
            passed=False,
            matched=True,
            code=code,
            detail_zh=(
                f"未设显式允许规则；来源方共享模式为「{_mode_zh(owner_share)}」、读取方读取模式为「{_mode_zh(reader_read)}」，"
                "至少一侧为白名单隔离，因此默认不可读。"
            ),
        )
    )
    return WindowAccessVerdict(
        owner_scope=o_scope,
        owner_id=o_id,
        reader_scope=r_scope,
        reader_id=r_id,
        effective_allowed=False,
        effective_state="implicit_deny",
        explicit_effect="",
        explicit_rule_id="",
        redundant_rule=False,
        conditional_note=cond_note,
        reason_code=code,
        reason_zh=reason_zh,
        steps=tuple(steps),
        suggested_actions=({"action": "allow", "label": "设为显式允许"},),
    )


def build_effective_matrix_and_diagnostics(
    windows: Sequence[Mapping[str, Any]],
    ctx: AclEvaluationContext,
    *,
    full_matrix_limit: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Precompute effective pair verdicts and human-actionable diagnostics for /acl/matrix."""
    win_list = [dict(w) for w in windows]
    real_windows = [w for w in win_list if not bool(w.get("is_system"))]
    win_by_key = {(clean_text(w.get("scope"), 40), clean_text(w.get("id"), 160)): w for w in win_list}

    # Choose pairs to include in effective_pairs:
    # - Small/typical installations (<=30 windows): full all-pairs matrix
    # - Large installations: all real-window pairs + all explicit-rule pairs
    pair_keys: set[tuple[str, str, str, str]] = set()
    target_set = win_list if len(win_list) <= full_matrix_limit else real_windows
    for owner in target_set:
        os_ = clean_text(owner.get("scope"), 40)
        oid = clean_text(owner.get("id"), 160)
        for reader in target_set:
            rs_ = clean_text(reader.get("scope"), 40)
            rid = clean_text(reader.get("id"), 160)
            if (os_, oid) == (rs_, rid):
                continue
            pair_keys.add((os_, oid, rs_, rid))
    for rule in ctx.rules:
        os_ = clean_text(rule.get("owner_scope"), 40)
        oid = clean_text(rule.get("owner_id"), 160)
        rs_ = clean_text(rule.get("reader_scope"), 40)
        rid = clean_text(rule.get("reader_id"), 160)
        if os_ in _VALID_SCOPES and rs_ in _VALID_SCOPES and oid and rid and (os_, oid) != (rs_, rid):
            pair_keys.add((os_, oid, rs_, rid))

    effective_pairs: list[dict[str, Any]] = []
    verdict_by_pair: dict[tuple[str, str, str, str], WindowAccessVerdict] = {}
    for os_, oid, rs_, rid in sorted(pair_keys):
        verdict = evaluate_window_access(os_, oid, rs_, rid, ctx)
        verdict_by_pair[(os_, oid, rs_, rid)] = verdict
        effective_pairs.append(verdict.as_compact_dict())

    # Diagnostics 1: redundant & orphan rules
    redundant_rule_ids: list[str] = []
    redundant_rules: list[dict[str, Any]] = []
    orphan_rule_ids: list[str] = []
    for rule in ctx.rules:
        rid_str = clean_text(rule.get("id"), 120)
        os_ = clean_text(rule.get("owner_scope"), 40)
        oid = clean_text(rule.get("owner_id"), 160)
        rs_ = clean_text(rule.get("reader_scope"), 40)
        rid = clean_text(rule.get("reader_id"), 160)
        owner_win = win_by_key.get((os_, oid), {})
        reader_win = win_by_key.get((rs_, rid), {})
        if (
            int(owner_win.get("memory_count") or 0) == 0
            or int(reader_win.get("memory_count") or 0) == 0
            or owner_win.get("window_category") == "bot_personal_archive"
            or reader_win.get("window_category") == "bot_personal_archive"
        ):
            if rid_str:
                orphan_rule_ids.append(rid_str)
        verdict = verdict_by_pair.get((os_, oid, rs_, rid))
        if verdict is None and os_ in _VALID_SCOPES and rs_ in _VALID_SCOPES and oid and rid:
            verdict = evaluate_window_access(os_, oid, rs_, rid, ctx)
        if verdict and verdict.redundant_rule and rid_str:
            redundant_rule_ids.append(rid_str)
            redundant_rules.append({
                "id": rid_str,
                "owner_scope": os_,
                "owner_id": oid,
                "owner_name": clean_text(owner_win.get("display_name") or owner_win.get("target_name") or oid, 120),
                "reader_scope": rs_,
                "reader_id": rid,
                "reader_name": clean_text(reader_win.get("display_name") or reader_win.get("target_name") or rid, 120),
                "effect": normalize_acl_effect(rule.get("effect")),
                "reason_code": verdict.reason_code,
                "reason_zh": verdict.reason_zh,
            })

    # Diagnostics 2: real-window effective pair stats
    real_keys = {(clean_text(w.get("scope"), 40), clean_text(w.get("id"), 160)) for w in real_windows}
    total_real_pairs = 0
    allowed_real_pairs = 0
    explicit_allow_pairs = 0
    implicit_allow_pairs = 0
    explicit_deny_pairs = 0
    implicit_deny_pairs = 0
    for os_, oid in real_keys:
        for rs_, rid in real_keys:
            if (os_, oid) == (rs_, rid):
                continue
            total_real_pairs += 1
            v = verdict_by_pair.get((os_, oid, rs_, rid))
            if v is None:
                v = evaluate_window_access(os_, oid, rs_, rid, ctx)
            if v.effective_allowed:
                allowed_real_pairs += 1
            if v.effective_state in {"explicit_allow", "explicit_allow_redundant"}:
                explicit_allow_pairs += 1
            elif v.effective_state == "implicit_allow":
                implicit_allow_pairs += 1
            elif v.effective_state == "explicit_deny":
                explicit_deny_pairs += 1
            elif v.effective_state == "implicit_deny":
                implicit_deny_pairs += 1

    # Diagnostics 3: default-open group warnings (especially groups with 0 explicit rules
    # that are silently mutually readable with other groups via acl_blacklist_default)
    real_groups = [w for w in real_windows if clean_text(w.get("scope"), 40) == "group"]
    group_rule_counts: dict[str, int] = {clean_text(g.get("id"), 160): 0 for g in real_groups}
    for rule in ctx.rules:
        if clean_text(rule.get("owner_scope"), 40) == "group":
            gid = clean_text(rule.get("owner_id"), 160)
            if gid in group_rule_counts:
                group_rule_counts[gid] += 1
        if clean_text(rule.get("reader_scope"), 40) == "group":
            gid = clean_text(rule.get("reader_id"), 160)
            if gid in group_rule_counts:
                group_rule_counts[gid] += 1
    any_group_has_rules = any(cnt > 0 for cnt in group_rule_counts.values())

    open_group_warnings: list[dict[str, Any]] = []
    if len(real_groups) >= 2:
        for grp in real_groups:
            gid = clean_text(grp.get("id"), 160)
            implicit_peers: list[str] = []
            for peer in real_groups:
                pid = clean_text(peer.get("id"), 160)
                if pid == gid:
                    continue
                v_out = verdict_by_pair.get(("group", gid, "group", pid)) or evaluate_window_access(
                    "group", gid, "group", pid, ctx
                )
                v_in = verdict_by_pair.get(("group", pid, "group", gid)) or evaluate_window_access(
                    "group", pid, "group", gid, ctx
                )
                if v_out.reason_code == "acl_blacklist_default" or v_in.reason_code == "acl_blacklist_default":
                    implicit_peers.append(clean_text(peer.get("display_name") or peer.get("target_name") or pid, 80))
            if not implicit_peers:
                continue
            has_zero_rules = group_rule_counts.get(gid, 0) == 0
            # Prioritize warning on groups with 0 explicit rules when other groups have explicit rules,
            # or flag broadly if no explicit rules exist at all across groups.
            if has_zero_rules or not any_group_has_rules:
                gname = clean_text(grp.get("display_name") or grp.get("target_name") or gid, 120)
                open_group_warnings.append({
                    "scope": "group",
                    "id": gid,
                    "display_name": gname,
                    "implicit_peer_count": len(implicit_peers),
                    "implicit_peers": implicit_peers[:6],
                    "has_zero_rules": has_zero_rules,
                    "priority": "high" if (has_zero_rules and any_group_has_rules) else "info",
                    "message_zh": (
                        f"「{gname}」尚未设置显式跨群规则，与其余 {len(implicit_peers)} 个群处于默认策略（仅本人公开资料随人可见；如需共享摘要请显式允许，或隔离此群）。"
                    ),
                })
        open_group_warnings.sort(key=lambda item: (0 if item["priority"] == "high" else 1, -item["implicit_peer_count"]))

    diagnostics = {
        "redundant_rule_ids": redundant_rule_ids,
        "redundant_rules": redundant_rules,
        "orphan_rule_ids": orphan_rule_ids,
        "open_group_warnings": open_group_warnings,
        "real_window_count": len(real_windows),
        "system_window_count": len(win_list) - len(real_windows),
        "real_pair_stats": {
            "total_directed_pairs": total_real_pairs,
            "effective_allowed_pairs": allowed_real_pairs,
            "explicit_allow_pairs": explicit_allow_pairs,
            "implicit_allow_pairs": implicit_allow_pairs,
            "explicit_deny_pairs": explicit_deny_pairs,
            "implicit_deny_pairs": implicit_deny_pairs,
        },
    }
    return effective_pairs, diagnostics
