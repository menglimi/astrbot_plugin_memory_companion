"""Regression tests for memory_companion autonomy, prose-safe redaction, and proactive summary visibility."""

from __future__ import annotations

from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.bridge import MemoryCompanionBridge
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.injection import InjectionComposer
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.portrait import (
    classify_sensitivity,
    cross_scene_whitelisted_fact,
    deterministic_memory_sensitivity,
    escalate_memory_sensitivity,
    escalate_portrait_sensitivity,
    portrait_access_decision,
    portrait_owner_sensitivity_override_enabled,
)
from astrbot_plugin_memory_companion.core.portrait_service import PortraitService
from astrbot_plugin_memory_companion.core.profile_quality import (
    extract_profile_candidates,
    extract_profile_candidates_gated,
)
from astrbot_plugin_memory_companion.core.sensitive_data import (
    REDACTED,
    redact_sensitive_text,
    redact_sensitive_value,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer
from astrbot_plugin_memory_companion.core.turn_signal import (
    EmbeddingTonePrototypes,
    analyze_turn_signal,
)
from astrbot_plugin_memory_companion.unified_profile_contract import (
    build_portrait_request,
    build_profile_dto,
)


class _StaticSummaryProvider:
    async def text_chat(self, **kwargs):
        return SimpleNamespace(
            completion_text=json.dumps({"outcome": "no_memory", "summary_refs": []}, ensure_ascii=False)
        )


class _HealthySummaryContext:
    def __init__(self, provider: object, provider_id: str = "summary-live") -> None:
        self._provider = provider
        self._provider_id = provider_id

    def get_provider_by_id(self, provider_id: str):
        return self._provider if provider_id == self._provider_id else None

    def get_using_provider(self, umo: str = ""):
        return self._provider


class HotPathRegexGatingTests(unittest.IsolatedAsyncioTestCase):
    def test_high_precision_subset_and_summarizer_bypass(self) -> None:
        # When LLM summarizer is active (non rules_only), hot-path regex returns [].
        self.assertEqual(
            [],
            extract_profile_candidates(
                "我对花生过敏。以后叫我阿青。",
                llm_summarizer_active=True,
                rules_only=False,
            ),
        )
        self.assertEqual(
            [],
            extract_profile_candidates_gated(
                "我对花生过敏。",
                llm_summarizer_active=True,
            ),
        )

        # Under schema-first zero-regex extraction, regex extractors are retired even when
        # high_precision_only=True; durable facts are authored by the summarizer LLM or tools.
        self.assertEqual(
            [],
            extract_profile_candidates(
                "我对花生过敏。以后叫我阿青。我喜欢烤肉。",
                high_precision_only=True,
            ),
        )
        self.assertEqual([], extract_profile_candidates("我学人工智能", high_precision_only=True))
        self.assertEqual([], extract_profile_candidates("我喜欢吃烤肉", high_precision_only=True))

    async def test_group_observer_bypasses_regex_portrait_when_summarizer_active_and_uses_high_precision_when_off(self) -> None:
        # 1) Summarizer active & healthy -> handle_group_message bypasses hot-path portrait regex capture.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=_HealthySummaryContext(_StaticSummaryProvider()),
                config={
                    "memory_summary": {"enabled": True, "provider_id": "summary-live"},
                    "memory_capture": {"enabled": True, "proposal_mode": "hybrid"},
                    "conversation_memory": {"enabled": True, "capture_private_messages": True},
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_session_summary = lambda *a, **k: None
            service._schedule_source_semantic_maintenance = lambda *a, **k: None
            portrait_spy = AsyncMock(return_value={"ok": True, "facts": 0})
            service.portraits.capture_user_message = portrait_spy

            ev = SimpleNamespace(
                unified_msg_origin="qq:FriendMessage:u90",
                session_id="qq:FriendMessage:u90",
                get_sender_id=lambda: "u90",
                get_sender_name=lambda: "阿青",
                get_group_id=lambda: "",
                get_self_id=lambda: "b1",
                get_platform_name=lambda: "qq",
                get_message_str=lambda: "我喜欢烤肉",
                message_obj=SimpleNamespace(message_id="msg-hp-1", sender=SimpleNamespace(nickname="阿青")),
            )
            await service.handle_group_message(ev)
            self.assertEqual(0, portrait_spy.await_count)

        # 2) Summarizer explicitly disabled -> high-precision subset only (drops noisy promises).
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None,
                config={
                    "memory_summary": {"enabled": False},
                    "memory_capture": {"enabled": True, "proposal_mode": "hybrid"},
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *a, **k: None
            service._schedule_source_semantic_maintenance = lambda *a, **k: None
            service._schedule_session_summary = lambda *a, **k: None

            for idx, text in enumerate(("明天一定早睡", "我对花生过敏")):
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u91",
                    scope="private",
                    platform="qq",
                    user_id="u91",
                    user_name="阿青",
                    bot_id="b1",
                    message_id=f"m-off-{idx}",
                    message_text=text,
                )
                await service._capture_async(ctx, None, None, None)

            rows = service.store._conn.execute(
                "SELECT memory_type, content FROM memories WHERE subject_id='u91'"
            ).fetchall()
            # Schema-first: hot-path regex profile/fact extraction is retired; messages
            # remain in the timeline without noisy regex memory writes.
            self.assertEqual([], rows)


class TurnSignalAndDeadCodeCleanupTests(unittest.TestCase):
    def test_zero_hardcoded_persona_names_and_dynamic_role_aliases(self) -> None:
        from astrbot_plugin_memory_companion.core import turn_signal

        # PR-MC1 zero-lexicon guarantee: no hardcoded AFFECTION_TARGETS CJK wordlist.
        self.assertFalse(hasattr(turn_signal, "AFFECTION_TARGETS"))

        # Without a semantic bundle or embedding prototype, plain text stays neutral.
        sig_without = analyze_turn_signal("摸摸小晴")
        self.assertNotEqual("affection", sig_without.kind)

        # Tone & intimacy are routed via Laya bundle or embedding prototypes (not wordlists).
        proto = EmbeddingTonePrototypes({"warm": [1.0, 0.0]}, min_similarity=0.5)
        sig_with = analyze_turn_signal(
            "摸摸小晴",
            role_aliases=["小晴", "晴晴"],
            query_vector=[0.99, 0.05],
            tone_prototypes=proto,
        )
        self.assertEqual("warm", sig_with.emotional_tone)
        self.assertEqual("embedding_prototypes", sig_with.signal_source)

    def test_optional_laya_turn_bundle_controls_turn_signal_cleanly(self) -> None:
        # Passing memory_recall_need="none" must only pass through the hint and NEVER
        # force low_information=True, so downstream recall_gate.mode=off/rules_only stays intact.
        sig_none = analyze_turn_signal(
            "哈哈今天天气不错",
            laya_turn_bundle={
                "memory_recall_need": "none",
                "turn_tone": "playful",
                "turn_posture": "casual",
            },
        )
        self.assertFalse(sig_none.low_information)
        self.assertEqual("none", sig_none.memory_recall_need)
        self.assertEqual("playful", sig_none.emotional_tone)
        self.assertEqual("casual", sig_none.turn_posture)

        sig_deep = analyze_turn_signal(
            "那件事后来怎么样了",
            laya_turn_bundle={
                "memory_recall_need": "deep",
                "turn_tone": "warm",
                "turn_posture": "serious",
            },
        )
        self.assertFalse(sig_deep.low_information)
        self.assertEqual("deep", sig_deep.memory_recall_need)
        self.assertEqual("warm", sig_deep.emotional_tone)

    def test_extract_optional_laya_turn_bundle_reads_event_extras_and_fallbacks(self) -> None:
        class _ExtraEvent:
            def __init__(self, extras: dict[str, object]) -> None:
                self._extras = dict(extras)

            def get_extra(self, key: str, default: object = None) -> object:
                return self._extras.get(key, default)

        # Direct _companion_v2_laya_turn_bundle extra (object form produced by private_companion).
        direct_bundle = SimpleNamespace(
            is_laya_bundle=True,
            source="laya_bundle",
            memory_recall_need="deep",
            turn_tone="stressed",
            turn_posture="serious",
        )
        ev_direct = _ExtraEvent({"_companion_v2_laya_turn_bundle": direct_bundle})
        extracted_direct = MemoryCompanionService._extract_optional_laya_turn_bundle(ev_direct)
        self.assertIs(extracted_direct, direct_bundle)

        # Nested _companion_v2_core_reply_context["prepared"]["laya_turn_bundle"].
        prepared_bundle = SimpleNamespace(
            is_laya_bundle=True,
            source="laya_bundle",
            memory_recall_need="light",
            turn_tone="upset",
            turn_posture="casual",
        )
        ev_prepared = _ExtraEvent({
            "_companion_v2_core_reply_context": {"prepared": {"laya_turn_bundle": prepared_bundle}},
        })
        extracted_prepared = MemoryCompanionService._extract_optional_laya_turn_bundle(ev_prepared)
        self.assertIs(extracted_prepared, prepared_bundle)

        # Direct key inside _companion_v2_core_reply_context dict.
        core_dict_bundle = {"memory_recall_need": "none", "turn_tone": "distant", "turn_posture": "casual"}
        ev_core_flat = _ExtraEvent({
            "_companion_v2_core_reply_context": {"laya_turn_bundle": core_dict_bundle},
        })
        self.assertEqual(
            core_dict_bundle,
            MemoryCompanionService._extract_optional_laya_turn_bundle(ev_core_flat),
        )

        # Fallback to event.extra dict when get_extra is absent or raises.
        ev_extra_dict = SimpleNamespace(
            extra={"_companion_v2_laya_turn_bundle": {"memory_recall_need": "deep", "turn_tone": "upset"}},
        )
        self.assertEqual(
            {"memory_recall_need": "deep", "turn_tone": "upset"},
            MemoryCompanionService._extract_optional_laya_turn_bundle(ev_extra_dict),
        )

        class _BrokenGetExtraEvent:
            def __init__(self) -> None:
                self.extra = {
                    "_companion_v2_core_reply_context": {
                        "prepared": {"laya_turn_bundle": {"memory_recall_need": "light", "turn_tone": "stressed"}}
                    }
                }

            def get_extra(self, _key: str) -> object:
                raise RuntimeError("boom")

        self.assertEqual(
            {"memory_recall_need": "light", "turn_tone": "stressed"},
            MemoryCompanionService._extract_optional_laya_turn_bundle(_BrokenGetExtraEvent()),
        )

        # Fallback stub (source="fallback" / is_laya_bundle=False) is skipped so real core bundle wins.
        fallback_stub = SimpleNamespace(
            is_laya_bundle=False,
            source="fallback",
            memory_recall_need="light",
            turn_tone="neutral",
            turn_posture="casual",
        )
        ev_fallback_plus_core = _ExtraEvent({
            "_companion_v2_laya_turn_bundle": fallback_stub,
            "_companion_v2_core_reply_context": {"prepared": {"laya_turn_bundle": prepared_bundle}},
        })
        self.assertIs(
            prepared_bundle,
            MemoryCompanionService._extract_optional_laya_turn_bundle(ev_fallback_plus_core),
        )
        ev_fallback_only = _ExtraEvent({"_companion_v2_laya_turn_bundle": fallback_stub})
        self.assertIsNone(MemoryCompanionService._extract_optional_laya_turn_bundle(ev_fallback_only))

        # Direct attribute fallback on req remains supported.
        req_with_attr = SimpleNamespace(laya_turn_bundle={"memory_recall_need": "deep", "turn_tone": "distant"})
        self.assertEqual(
            {"memory_recall_need": "deep", "turn_tone": "distant"},
            MemoryCompanionService._extract_optional_laya_turn_bundle(None, req_with_attr),
        )

    def test_laya_tones_stressed_upset_distant_preserved_and_handled_downstream(self) -> None:
        expected_intimacy = {
            "stressed": 0.25,
            "upset": 0.3,
            "distant": 0.0,
        }
        seen_hints: set[str] = set()
        for tone, expected_level in expected_intimacy.items():
            with self.subTest(tone=tone):
                sig = analyze_turn_signal(
                    "嗯我知道了",
                    laya_turn_bundle={
                        "memory_recall_need": "light",
                        "turn_tone": tone,
                        "turn_posture": "casual",
                    },
                )
                self.assertEqual(tone, sig.emotional_tone)
                self.assertAlmostEqual(expected_level, sig.intimacy_level)
                hint = InjectionComposer._atmosphere_hint(sig.emotional_tone, sig.intimacy_level)
                self.assertTrue(hint.strip(), f"expected non-empty atmosphere hint for tone={tone}")
                seen_hints.add(hint)
        self.assertEqual(3, len(seen_hints))

    def test_dead_bot_personal_consumer_removed(self) -> None:
        self.assertFalse((ROOT / "core" / "bot_personal_consumer.py").exists())


class CredentialRedactorAndPortraitAutonomyTests(unittest.IsolatedAsyncioTestCase):
    def test_redactor_preserves_normal_chinese_prose_and_redacts_real_secrets(self) -> None:
        prose_cases = (
            "我们的暗号是小星星",
            "这个token是指上下文长度的计费单位",
            "最大token为4096，不会超限",
            "token: 8192",
            "max_token: 4096",
            "api_key: 用于调用模型接口的认证字段",
            "密码是一种常见的身份验证方式",
            "我的密码学课很有趣",
            "密码是我的生日",
            "密码：用于登录系统验证的字段",
        )
        for text in prose_cases:
            with self.subTest(prose=text):
                self.assertEqual(text, redact_sensitive_text(text))

        fake_openai_key = "sk-" + "1234567890abcdef123456"
        fake_gh_pat = "ghp_" + "1234567890abcdefghij123456"
        fake_jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            + "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
            + "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
        )
        fake_pem = (
            "-----BEGIN "
            + "RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END "
            + "RSA PRIVATE KEY-----"
        )
        secret_cases = (
            fake_openai_key,
            fake_gh_pat,
            fake_jwt,
            fake_pem,
            "api_key=my_secret_value_123",
            "password=mysecret",
            "password=中文秘密123",
            "密码是12345678。",
            "密码是: secret123",
            "密码:abcd1234",
            "我的密码是 sunshine",
            "wifi密码是 qwertyui",
            "开机密码是 iloveyou",
            "密码：中文秘密123",
            "口令=我是秘密",
            "Authorization: Bearer abcdefgh12345678",
            "https://alice:supersecret@example.com/path",
        )
        for secret in secret_cases:
            with self.subTest(secret=secret):
                scrubbed = redact_sensitive_text(secret)
                self.assertIn(REDACTED, scrubbed)

        nested = redact_sensitive_value(
            {
                "note": "我们的暗号是小星星",
                "explanation": "这个token是指计费单位",
                "api_key": fake_openai_key,
            }
        )
        self.assertEqual("我们的暗号是小星星", nested["note"])
        self.assertEqual("这个token是指计费单位", nested["explanation"])
        self.assertEqual(REDACTED, nested["api_key"])

    async def test_portrait_owner_sensitivity_override_private_opt_in_and_group_fail_closed(self) -> None:
        # Default False: allergy/medical/address/trip stay hard-locked high/private.
        self.assertEqual("high", classify_sensitivity("对花生过敏", scope="private"))
        self.assertEqual("high", escalate_portrait_sensitivity("low", "家庭住址在上海静安区", scope="private"))
        self.assertEqual("private", deterministic_memory_sensitivity("明天去医院复查", scope="private"))
        self.assertEqual("high", classify_sensitivity("下周去京都出差行程", scope="private"))
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="dietary_restriction",
                claim_summary="对花生过敏",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=True,
            )
        )

        # Private opt-in True: owner can recall allergy/medical/address/trip facts freely.
        for claim in ("对花生过敏", "明天去医院复查", "家庭住址在上海静安区", "下周去京都出差行程"):
            with self.subTest(claim=claim):
                self.assertEqual(
                    "low",
                    classify_sensitivity(
                        claim,
                        scope="private",
                        portrait_allow_owner_sensitivity_override=True,
                    ),
                )
                self.assertEqual(
                    "low",
                    escalate_portrait_sensitivity(
                        "low",
                        claim,
                        scope="private",
                        portrait_allow_owner_sensitivity_override=True,
                    ),
                )
                self.assertEqual(
                    "internal",
                    escalate_memory_sensitivity(
                        "internal",
                        claim,
                        scope="private",
                        portrait_allow_owner_sensitivity_override=True,
                    ),
                )

        # Global cross-scene (empty target_scope -> self_low_global) and group target_scope
        # NEVER receive the private owner override; only an explicit private target_scope does.
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="dietary_restriction",
                claim_summary="对花生过敏",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=True,
                portrait_allow_owner_sensitivity_override=True,
            )
        )
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="medical",
                claim_summary="对青霉素严重过敏",
                sensitivity="low",
                source_scope="private",
                llm_cross_scene_safe=True,
                portrait_allow_owner_sensitivity_override=True,
            )
        )
        self.assertTrue(
            cross_scene_whitelisted_fact(
                dimension="dietary_restriction",
                claim_summary="对花生过敏",
                sensitivity="low",
                source_scope="private",
                target_scope="private",
                llm_cross_scene_safe=True,
                portrait_allow_owner_sensitivity_override=True,
            )
        )

        # Hard safety / credential redlines remain locked even when private override is True.
        self.assertEqual(
            "high",
            classify_sensitivity("他说有自杀念头", scope="private", portrait_allow_owner_sensitivity_override=True),
        )
        self.assertEqual(
            "restricted",
            escalate_memory_sensitivity(
                "internal",
                "他说有轻生念头",
                scope="private",
                portrait_allow_owner_sensitivity_override=True,
            ),
        )
        self.assertEqual(
            "private",
            deterministic_memory_sensitivity(
                "密码是12345678",
                scope="private",
                portrait_allow_owner_sensitivity_override=True,
            ),
        )

        # Group scope ALWAYS stays fail-closed even when override config is True.
        cfg_enabled = ConfigView({"portrait": {"portrait_allow_owner_sensitivity_override": True}})
        self.assertTrue(portrait_owner_sensitivity_override_enabled(cfg_enabled, scope="private"))
        self.assertFalse(portrait_owner_sensitivity_override_enabled(cfg_enabled, scope="group"))
        self.assertFalse(portrait_owner_sensitivity_override_enabled(cfg_enabled, scope="group:qq:123"))
        self.assertEqual(
            "high",
            classify_sensitivity("对花生过敏", scope="group:qq:123", portrait_allow_owner_sensitivity_override=True),
        )
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="dietary_restriction",
                claim_summary="对花生过敏",
                sensitivity="low",
                source_scope="private",
                target_scope="group:qq:123",
                llm_cross_scene_safe=True,
                portrait_allow_owner_sensitivity_override=True,
            )
        )

        # End-to-end PortraitService: recording private medical/allergy/address facts WITH
        # opt_in_svc (portrait_allow_owner_sensitivity_override=True) keeps usable_scope="source_only",
        # allows private owner read_summary, stays fail-closed when override is OFF, and NEVER leaks
        # into group read_summary(scope="group:qq:999") even if a row were tampered to self_low_global.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                person_ref = {
                    "person_id": "person_" + "a" * 24,
                    "resolved_identity_key": "chat-origin-v1:" + "b" * 64,
                    "projection_revision": 1,
                    "identity_assurance": "verified",
                    "profile_status": "active",
                }
                dto = build_profile_dto(
                    person_ref=person_ref,
                    capability_summary={
                        "private_companion_enabled": True,
                        "proactive_private_enabled": False,
                        "portrait_mode": "learn_and_use",
                        "grant_source": "administrator",
                    },
                )
                event = SimpleNamespace(private_companion_unified_profile_context=dto)
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u5",
                    scope="private",
                    platform="qq",
                    user_id="u5",
                    user_name="小禾",
                    bot_id="b1",
                    message_id="m-allergy-1",
                    message_text="我对青霉素严重过敏，对花生过敏，家庭住址在上海静安区",
                )

                default_svc = PortraitService(store, ConfigView({}))
                opt_in_svc = PortraitService(store, cfg_enabled)
                rec_res = await opt_in_svc.record_verified_assertions(
                    ctx,
                    [
                        {
                            "assertion": {
                                "dimension": "medical",
                                "value": "对青霉素严重过敏",
                                "polarity": "avoid",
                                "normalized_value": "对青霉素严重过敏",
                                "epistemic_stance": "direct_fact",
                                "about_who": "speaker_self",
                                "sensitivity": "low",
                                "cross_scene_safe": True,
                            },
                            "evidence": ["我对青霉素严重过敏"],
                        },
                        {
                            "assertion": {
                                "dimension": "dietary_restriction",
                                "value": "对花生过敏",
                                "polarity": "avoid",
                                "normalized_value": "对花生过敏",
                                "epistemic_stance": "direct_fact",
                                "about_who": "speaker_self",
                                "sensitivity": "low",
                                "cross_scene_safe": True,
                            },
                            "evidence": ["我对花生过敏"],
                        },
                        {
                            "assertion": {
                                "dimension": "address",
                                "value": "家庭住址在上海静安区",
                                "polarity": "neutral",
                                "normalized_value": "家庭住址在上海静安区",
                                "epistemic_stance": "direct_fact",
                                "about_who": "speaker_self",
                                "sensitivity": "low",
                                "cross_scene_safe": True,
                            },
                            "evidence": ["家庭住址在上海静安区"],
                        },
                    ],
                    summary_memory_id="sum-allergy-1",
                    event=event,
                )
                self.assertTrue(rec_res["ok"], rec_res)
                self.assertEqual(3, rec_res["facts"])

                # Write-time isolation: all 3 private personal facts MUST stay source_only.
                stored_rows = store._conn.execute(
                    "SELECT dimension, claim_summary, usable_scope, sensitivity FROM portrait_facts WHERE person_id=?",
                    (person_ref["person_id"],),
                ).fetchall()
                self.assertEqual(3, len(stored_rows))
                for row in stored_rows:
                    self.assertEqual("source_only", row["usable_scope"], dict(row))

                read_req = build_portrait_request(
                    person_ref=person_ref,
                    requester_person_id=person_ref["person_id"],
                    target_person_id=person_ref["person_id"],
                    scope="private",
                    purpose="adapt_for_subject",
                )
                # Private owner with override ON recalls low/sensitive/high non-redline facts
                # (fixing the historical double-lock where sensitivity="high" stayed permanently hidden).
                res_opt_in = await opt_in_svc.read_summary(read_req)
                self.assertTrue(res_opt_in["ok"], res_opt_in)
                self.assertEqual("high", res_opt_in["decision"]["max_sensitivity"])
                recalled = {item["summary"] for item in res_opt_in["items"]}
                self.assertTrue(any("青霉素" in s for s in recalled), recalled)
                self.assertTrue(any("花生过敏" in s for s in recalled), recalled)
                self.assertTrue(any("上海静安区" in s for s in recalled), recalled)

                # Explicit sensitivity="high" non-redline personal facts are unlocked ONLY for the
                # private owner (explicit private target_scope), while credentials/crisis stay blocked.
                self.assertTrue(
                    cross_scene_whitelisted_fact(
                        dimension="medical",
                        claim_summary="不愿公开的深层个人隐私经历",
                        sensitivity="high",
                        source_scope="private",
                        target_scope="private",
                        llm_cross_scene_safe=True,
                        portrait_allow_owner_sensitivity_override=True,
                    )
                )
                self.assertFalse(
                    cross_scene_whitelisted_fact(
                        dimension="medical",
                        claim_summary="不愿公开的深层个人隐私经历",
                        sensitivity="high",
                        source_scope="private",
                        target_scope="group:qq:999",
                        llm_cross_scene_safe=True,
                        portrait_allow_owner_sensitivity_override=True,
                    )
                )
                self.assertTrue(
                    cross_scene_whitelisted_fact(
                        dimension="medical",
                        claim_summary="对海鲜轻度过敏",
                        sensitivity="sensitive",
                        source_scope="private",
                        target_scope="private",
                        llm_cross_scene_safe=True,
                        portrait_allow_owner_sensitivity_override=True,
                    )
                )
                high_res = await opt_in_svc.record_verified_assertions(
                    ctx,
                    [
                        {
                            "assertion": {
                                "dimension": "medical",
                                "value": "深层个人隐私创伤倾向",
                                "polarity": "neutral",
                                "normalized_value": "深层个人隐私创伤倾向",
                                "epistemic_stance": "direct_fact",
                                "about_who": "speaker_self",
                                "sensitivity": "high",
                                "cross_scene_safe": True,
                            },
                            "evidence": ["深层个人隐私创伤倾向"],
                        },
                        {
                            "assertion": {
                                "dimension": "allergy",
                                "value": "对海鲜轻度过敏",
                                "polarity": "avoid",
                                "normalized_value": "对海鲜轻度过敏",
                                "epistemic_stance": "direct_fact",
                                "about_who": "speaker_self",
                                "sensitivity": "sensitive",
                                "cross_scene_safe": True,
                            },
                            "evidence": ["我对海鲜轻度过敏"],
                        },
                    ],
                    summary_memory_id="sum-high-vs-sensitive",
                    event=event,
                )
                self.assertTrue(high_res["ok"], high_res)
                res_after_high = await opt_in_svc.read_summary(read_req)
                recalled_after = {item["summary"] for item in res_after_high["items"]}
                self.assertTrue(any("海鲜" in s for s in recalled_after), recalled_after)
                self.assertTrue(any("创伤倾向" in s for s in recalled_after), recalled_after)

                # Turning override OFF (default_svc, low_only=True) stays fail-closed even for
                # rows previously written under opt-in override.
                res_default = await default_svc.read_summary(read_req)
                self.assertTrue(res_default["ok"], res_default)
                self.assertEqual([], res_default["items"])
                self.assertEqual("low", res_default["decision"]["max_sensitivity"])

                # Group scope read_summary MUST return items=[] with opt_in_svc!
                group_req = build_portrait_request(
                    person_ref=person_ref,
                    requester_person_id=person_ref["person_id"],
                    target_person_id=person_ref["person_id"],
                    scope="group:qq:999",
                    purpose="adapt_for_subject",
                )
                res_group = await opt_in_svc.read_summary(group_req)
                self.assertTrue(res_group["ok"], res_group)
                self.assertEqual("low", res_group["decision"]["max_sensitivity"])
                self.assertEqual([], res_group["items"])

                # Read-time defense-in-depth: even if a legacy/corrupted DB row had
                # usable_scope='self_low_global' and sensitivity='low', group read_summary
                # MUST STILL refuse to leak it.
                store._conn.execute(
                    "UPDATE portrait_facts SET usable_scope='self_low_global', sensitivity='low' WHERE person_id=?",
                    (person_ref["person_id"],),
                )
                store._conn.commit()
                res_group_after_tamper = await opt_in_svc.read_summary(group_req)
                self.assertTrue(res_group_after_tamper["ok"], res_group_after_tamper)
                self.assertEqual([], res_group_after_tamper["items"])

                # Benign preference recorded with opt_in_svc still works cross-scene cleanly,
                # while private medical/allergy/address rows stay blocked.
                benign_res = await opt_in_svc.record_verified_assertions(
                    ctx,
                    [
                        {
                            "assertion": {
                                "dimension": "preference",
                                "value": "喜欢吃火锅",
                                "polarity": "prefer",
                                "normalized_value": "喜欢吃火锅",
                                "epistemic_stance": "direct_fact",
                                "about_who": "speaker_self",
                                "sensitivity": "low",
                                "cross_scene_safe": True,
                            },
                            "evidence": ["我喜欢吃火锅"],
                        }
                    ],
                    summary_memory_id="sum-benign-1",
                    event=event,
                )
                self.assertTrue(benign_res["ok"], benign_res)
                res_group_benign = await opt_in_svc.read_summary(group_req)
                self.assertTrue(res_group_benign["ok"], res_group_benign)
                self.assertEqual(1, len(res_group_benign["items"]), res_group_benign["items"])
                self.assertIn("火锅", res_group_benign["items"][0]["summary"])
            finally:
                store.close()

        # Verify MemoryCompanionService._assertion_record keeps cross_scene=False for private
        # sensitive assertions even when portrait_allow_owner_sensitivity_override=True.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            svc = MemoryCompanionService(
                context=None,
                config={
                    "portrait": {"portrait_allow_owner_sensitivity_override": True},
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(svc.close)
            priv_ctx = SessionContext(
                session_id="qq:FriendMessage:u5",
                scope="private",
                platform="qq",
                user_id="u5",
                user_name="小禾",
                bot_id="b1",
                message_id="m-med-1",
                message_text="我对青霉素严重过敏",
            )
            rec = svc._assertion_record(
                priv_ctx,
                {
                    "dimension": "medical",
                    "value": "对青霉素严重过敏",
                    "qualifier": "",
                    "polarity": "avoid",
                    "normalized_value": "对青霉素严重过敏",
                    "durability": "stable",
                    "refs": ["m-med-1"],
                    "epistemic_stance": "direct_fact",
                    "about_who": "speaker_self",
                    "sensitivity": "low",
                    "cross_scene_safe": True,
                    "confidence": 0.9,
                },
                summary_memory_id="sum-med-1",
                evidence=["我对青霉素严重过敏"],
                promotable=True,
            )
            self.assertFalse(bool(rec.metadata.get("assertion_cross_scene")), rec.metadata)
            self.assertEqual("private_pair", rec.visibility)


class ProactiveMessageSummaryVisibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_companion_bot_alias_scopes_new_memories_and_timeline_to_one_instance(self) -> None:
        derived = "bot-" + "a" * 32
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None,
                config={
                    "identity": {"companion_bot_aliases": json.dumps({"电报一": {derived: "real_bot"}})},
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *a, **k: None
            bridge = MemoryCompanionBridge(service)
            source = "astrbot_plugin_private_companion"
            for i, (instance, plugin, owner, expected) in enumerate((
                ("电报一", source, derived, "real_bot"),
                ("电报一", source, "电报一", "real_bot"),
                ("电报二", source, derived, derived),
                ("电报一", "another_plugin", derived, derived),
                ("电报一", source, "other_bot", derived),
            )):
                session_id = f"{instance}:FriendMessage:u{i}"
                mid = await bridge.record_event(
                    content=f"第 {i} 条共同经历",
                    memory_type="shared_experience",
                    platform=instance,
                    scope="private",
                    session_id=session_id,
                    subject={"kind": "bot", "id": derived},
                    metadata={"owner_bot_id": owner, "bot_id": derived, "persona_id": "p"},
                    source_plugin=plugin,
                )
                row = service.store._conn.execute(
                    "SELECT owner_bot_id,subject_id,metadata FROM memories WHERE id=?", (mid,)
                ).fetchone()
                self.assertEqual((expected, expected), tuple(row)[:2])
                timeline = service.store._conn.execute(
                    "SELECT subject_id, metadata FROM timeline WHERE session_id=?", (session_id,)
                ).fetchone()
                self.assertEqual(expected, timeline["subject_id"])
                self.assertEqual(expected, json.loads(timeline["metadata"])["bot_id"])
                if expected == "real_bot":
                    self.assertEqual(derived, json.loads(row["metadata"])["companion_original_bot_id"])

    def test_source_semantic_dimension_slider_matches_backend(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        dimensions = schema["source_semantic"]["items"]["dimensions"]
        self.assertEqual(65536, dimensions["max"])
        self.assertEqual(dimensions["max"], dimensions["slider"]["max"])

    async def test_verified_chat_window_proactive_message_joins_summary_batch_idempotently(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None,
                config={
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *a, **k: None
            bridge = MemoryCompanionBridge(service)

            # 1) Verified private chat-window proactive_message (canonical UMO + platform + bot + persona).
            mem_id_1 = await bridge.record_proactive_message(
                content="雨下大了，下班路上记得带伞呀。",
                session_id="qq:FriendMessage:u_pro_1",
                platform="qq",
                scope="private",
                owner_bot_id="bot_main",
                bot_name="小伴",
                persona_id="persona_main",
                user_id="u_pro_1",
                user_name="阿禾",
                occurred_at="2026-12-05T10:00:00+00:00",
                metadata={"contact_id": "contact-001"},
            )
            # Duplicate push with same contact_id must stay strictly idempotent in timeline.
            mem_id_2 = await bridge.record_proactive_message(
                content="雨下大了，下班路上记得带伞呀。",
                session_id="qq:FriendMessage:u_pro_1",
                platform="qq",
                scope="private",
                owner_bot_id="bot_main",
                bot_name="小伴",
                persona_id="persona_main",
                user_id="u_pro_1",
                user_name="阿禾",
                occurred_at="2026-12-05T10:00:00+00:00",
                metadata={"contact_id": "contact-001"},
            )
            self.assertEqual(mem_id_1, mem_id_2)

            tl_rows = service.store._conn.execute(
                "SELECT * FROM timeline WHERE session_id=?",
                ("qq:FriendMessage:u_pro_1",),
            ).fetchall()
            self.assertEqual(1, len(tl_rows))
            self.assertEqual("proactive_message", tl_rows[0]["event_type"])
            self.assertEqual("", tl_rows[0]["summarized_at"])

            # Standalone proactive message must NOT trigger orphan summary backlog on its own.
            self.assertEqual([], await service.store.list_summary_backlog_sessions(limit=10))

            # Once the user replies in the same canonical window, unsummarized timeline window
            # includes BOTH the proactive opener and the user reply in chronological order.
            await service.store.add_timeline_event(
                event_type="user_message",
                session_id="qq:FriendMessage:u_pro_1",
                scope="private",
                subject_id="u_pro_1",
                object_id="bot_main",
                content="谢谢提醒！我已经带好折叠伞啦。",
                occurred_at="2026-12-05T10:01:00+00:00",
                metadata={
                    "platform": "qq",
                    "owner_bot_id": "bot_main",
                    "persona_id": "persona_main",
                    "sender_name": "阿禾",
                    "message_id": "msg-reply-1",
                },
            )
            window = await service.store.unsummarized_timeline_window(
                session_id="qq:FriendMessage:u_pro_1",
                scope="private",
                limit=20,
                bot_id="bot_main",
            )
            self.assertEqual(2, window["total"])
            event_types = [row["event_type"] for row in window["rows"]]
            self.assertEqual(["proactive_message", "user_message"], event_types)

            # Summarizer renders proactive_message as Bot speaker, never as user message.
            summarizer = MemorySummarizer()
            lines, consumed = summarizer._transcript_lines_and_rows(window["rows"])
            self.assertEqual(2, len(consumed))
            first_item = json.loads(lines[0])
            second_item = json.loads(lines[1])
            self.assertEqual("Bot: 小伴", first_item["speaker"])
            self.assertEqual("proactive_message", first_item["event_type"])
            self.assertEqual("阿禾", second_item["speaker"])

            # Interaction-event grounding must never accept proactive_message row as a user row.
            proactive_row_id = window["rows"][0]["id"]
            self.assertEqual(
                [],
                summarizer._normalize_interaction_events(
                    [{"event_type": "comfort", "evidence_event_id": proactive_row_id}],
                    window["rows"],
                ),
            )

            # Verified group chat-window proactive_message also participates cleanly in its group window.
            group_mem_id = await bridge.record_proactive_message(
                content="大家晚上好，别忘了今晚八点一起看电影。",
                session_id="qq:GroupMessage:g_pro_1",
                platform="qq",
                scope="group",
                group_id="g_pro_1",
                owner_bot_id="bot_main",
                bot_name="小伴",
                persona_id="persona_main",
                metadata={"contact_id": "group-contact-001"},
            )
            self.assertTrue(group_mem_id)
            g_row = service.store._conn.execute(
                "SELECT summarized_at FROM timeline WHERE session_id=?",
                ("qq:GroupMessage:g_pro_1",),
            ).fetchone()
            self.assertIsNotNone(g_row)
            self.assertEqual("", g_row["summarized_at"])

    async def test_unverified_synthetic_or_mismatched_proactive_stays_presettled(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=None,
                config={
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *a, **k: None

            cases = (
                (
                    "synthetic_session",
                    {
                        "content": "想偷吃个布丁",
                        "memory_type": "proactive_message",
                        "scope": "private",
                        "session_id": "private_companion_v2:proactive:u_syn_1",
                        "platform": "qq",
                        "reality_level": "bot_action",
                        "metadata": {"owner_bot_id": "bot_main", "persona_id": "persona_main"},
                    },
                ),
                (
                    "missing_persona",
                    {
                        "content": "缺 persona_id 的主动消息",
                        "memory_type": "proactive_message",
                        "scope": "private",
                        "session_id": "qq:FriendMessage:u_nopersona",
                        "platform": "qq",
                        "reality_level": "bot_action",
                        "metadata": {"owner_bot_id": "bot_main"},
                    },
                ),
                (
                    "scope_umo_mismatch",
                    {
                        "content": "跨 scope 的主动消息",
                        "memory_type": "proactive_message",
                        "scope": "private",
                        "session_id": "qq:GroupMessage:g_mismatch",
                        "platform": "qq",
                        "reality_level": "bot_action",
                        "metadata": {"owner_bot_id": "bot_main", "persona_id": "persona_main"},
                    },
                ),
                (
                    "persona_life_still_presettled",
                    {
                        "content": "今天去公园画了速写",
                        "memory_type": "persona_life",
                        "scope": "private",
                        "session_id": "qq:FriendMessage:u_life",
                        "platform": "qq",
                        "reality_level": "bot_action",
                        "metadata": {"owner_bot_id": "bot_main", "persona_id": "persona_main"},
                    },
                ),
            )
            for label, kwargs in cases:
                with self.subTest(case=label):
                    mem_id = await service.record_external_event(**kwargs)
                    row = service.store._conn.execute(
                        "SELECT summarized_at FROM timeline WHERE session_id=?",
                        (kwargs["session_id"],),
                    ).fetchone()
                    self.assertIsNotNone(row)
                    self.assertEqual(f"external:{mem_id}", row["summarized_at"])

    async def test_hybrid_explicit_memory_fastpath_and_summary_provider_probe_cache(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, ExitStack() as cleanup:
            service = MemoryCompanionService(
                context=_HealthySummaryContext(_StaticSummaryProvider()),
                config={
                    "memory_summary": {"enabled": True, "provider_id": "summary-live"},
                    "memory_capture": {"enabled": True, "proposal_mode": "hybrid"},
                    "conversation_memory": {"enabled": True, "capture_private_messages": True},
                    "retrieval": {"embedding_enabled": False},
                    "source_semantic": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            cleanup.callback(service.close)
            service._schedule_memory_embedding = lambda *a, **k: None
            service._schedule_source_semantic_maintenance = lambda *a, **k: None
            service._schedule_session_summary = lambda *a, **k: None

            # 1) Explicit "请记住..." command is immediately captured via fast-path even when
            #    LLM summarizer is active & healthy, while casual self-statements are still skipped.
            for idx, text in enumerate(("请记住我芒果过敏", "我好像挺喜欢吃芒果", "我对花生过敏")):
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u92",
                    scope="private",
                    platform="qq",
                    user_id="u92",
                    user_name="阿青",
                    bot_id="b1",
                    message_id=f"m-fast-{idx}",
                    message_text=text,
                )
                await service._capture_async(ctx, None, None, None)

            rows = service.store._conn.execute(
                "SELECT memory_type, content, metadata FROM memories WHERE subject_id='u92'"
            ).fetchall()
            # Schema-first: hot-path regex extraction (both profile and explicit_memory) is
            # retired; durable writes flow through summarizer assertions or explicit tools.
            self.assertEqual([], rows)

            # 2) Repeated hot-path checks cache _summary_provider_attempts instead of re-probing every message.
            probe_calls = 0
            orig_attempts = service._summary_provider_attempts

            async def _counted_attempts(ctx_arg: SessionContext):
                nonlocal probe_calls
                probe_calls += 1
                return await orig_attempts(ctx_arg)

            service._summary_provider_attempts = _counted_attempts  # type: ignore[method-assign]
            service._summary_provider_probe_cache.clear()
            probe_ctx = SessionContext(
                session_id="qq:GroupMessage:g92",
                scope="group",
                platform="qq",
                user_id="u92",
                group_id="g92",
                bot_id="b1",
                message_text="哈哈",
            )
            for _ in range(25):
                mode, allow_regex, _hp = await service._hot_path_regex_extraction_policy(probe_ctx)
                self.assertEqual("hybrid", mode)
                self.assertFalse(allow_regex)
            self.assertEqual(1, probe_calls)

            # Health flag flip bypasses cache immediately without waiting for TTL.
            service._summary_provider_unhealthy = True
            _mode2, allow_regex2, _hp2 = await service._hot_path_regex_extraction_policy(probe_ctx)
            self.assertTrue(allow_regex2)

    def test_quoted_passphrase_with_spaces_redacted_and_portrait_checks_2000_chars(self) -> None:
        # P1-14: structured quoted assignments with internal spaces must be redacted.
        quoted_secrets = (
            'password="correct horse battery"',
            "password='correct horse battery staple'",
            'passwd="my secret phrase 2026"',
            'api_key="secret multi word token"',
            '密码："hello world 123"',
            '密码="中文 秘密 口令"',
            '密码是 "correct horse battery"',
        )
        for sample in quoted_secrets:
            with self.subTest(secret=sample):
                scrubbed = redact_sensitive_text(sample)
                self.assertIn(REDACTED, scrubbed)
                self.assertNotIn("correct horse battery", scrubbed)
                self.assertNotIn("hello world 123", scrubbed)
                self.assertNotIn("中文 秘密 口令", scrubbed)

        # Quoted prose definitions / placeholders remain preserved.
        for prose in (
            'api_key: "用于调用模型接口的认证字段"',
            '密码："一种常见的身份验证方式"',
            'password="placeholder"',
        ):
            with self.subTest(prose=prose):
                self.assertEqual(prose, redact_sensitive_text(prose))

        # P1-14: portrait sensitivity check must inspect up to 2000 chars (not truncate at 160).
        filler = "今天在咖啡馆整理笔记，记录了一些日常习惯和天气感受。" * 10  # > 220 chars
        self.assertGreater(len(filler), 200)
        long_redline = filler + " 后面提到了密码=secret12345"
        self.assertEqual(
            "high",
            classify_sensitivity(
                long_redline,
                scope="private",
                portrait_allow_owner_sensitivity_override=True,
            ),
        )
        long_crisis = filler + " 他曾经说过有自杀念头"
        self.assertEqual(
            "high",
            classify_sensitivity(
                long_crisis,
                scope="private",
                portrait_allow_owner_sensitivity_override=True,
            ),
        )
        long_redacted_token = filler + " token是[REDACTED]"
        self.assertEqual(
            "high",
            classify_sensitivity(
                long_redacted_token,
                scope="private",
                portrait_allow_owner_sensitivity_override=True,
            ),
        )
        self.assertFalse(
            cross_scene_whitelisted_fact(
                dimension="preference",
                claim_summary=long_redline,
                sensitivity="low",
                source_scope="private",
                target_scope="private",
                llm_cross_scene_safe=True,
                portrait_allow_owner_sensitivity_override=True,
            )
        )

        # Monotonic fail-closed invariant: override=False and group scopes must NEVER be weaker
        # than override=True on hard credential / [REDACTED] redlines.
        for redline_sample in ("api_key=[REDACTED]", "token是[REDACTED]", 'password="my pass phrase"'):
            with self.subTest(redline_sample=redline_sample):
                self.assertEqual(
                    "high",
                    classify_sensitivity(
                        redline_sample,
                        scope="private",
                        portrait_allow_owner_sensitivity_override=False,
                    ),
                )
                self.assertEqual(
                    "high",
                    classify_sensitivity(
                        redline_sample,
                        scope="group",
                        portrait_allow_owner_sensitivity_override=False,
                    ),
                )
                self.assertEqual(
                    "high",
                    classify_sensitivity(
                        redline_sample,
                        scope="private",
                        portrait_allow_owner_sensitivity_override=True,
                    ),
                )
                self.assertEqual(
                    "private",
                    deterministic_memory_sensitivity(
                        redline_sample,
                        scope="private",
                        portrait_allow_owner_sensitivity_override=False,
                    ),
                )
                self.assertEqual(
                    "private",
                    deterministic_memory_sensitivity(
                        redline_sample,
                        scope="group",
                        portrait_allow_owner_sensitivity_override=False,
                    ),
                )
                self.assertFalse(
                    cross_scene_whitelisted_fact(
                        dimension="preference",
                        claim_summary=f"喜欢咖啡 {redline_sample}",
                        sensitivity="low",
                        source_scope="private",
                        target_scope="group",
                        llm_cross_scene_safe=True,
                        portrait_allow_owner_sensitivity_override=False,
                    )
                )

    def test_laya_turn_bundle_rejects_rules_only_and_non_authoritative_sources(self) -> None:
        # P1-13: align with #197 HybridRecallGate — reject source="rules_only" / heuristic / degraded.
        for bad_source in ("rules_only", "fallback", "heuristic", "degraded", "local_rules"):
            with self.subTest(source=bad_source):
                dict_bundle = {
                    "source": bad_source,
                    "memory_recall_need": "none",
                    "turn_tone": "distant",
                    "turn_posture": "casual",
                }
                obj_bundle = SimpleNamespace(
                    is_laya_bundle=True,
                    source=bad_source,
                    memory_recall_need="none",
                    turn_tone="distant",
                    turn_posture="casual",
                )
                ev_dict = SimpleNamespace(extra={"_companion_v2_laya_turn_bundle": dict_bundle})
                ev_obj = SimpleNamespace(extra={"_companion_v2_laya_turn_bundle": obj_bundle})
                self.assertIsNone(MemoryCompanionService._extract_optional_laya_turn_bundle(ev_dict))
                self.assertIsNone(MemoryCompanionService._extract_optional_laya_turn_bundle(ev_obj))

                sig_dict = analyze_turn_signal("今天天气不错", laya_turn_bundle=dict_bundle)
                sig_obj = analyze_turn_signal("今天天气不错", laya_turn_bundle=obj_bundle)
                self.assertEqual("", sig_dict.memory_recall_need)
                self.assertEqual("", sig_obj.memory_recall_need)
                self.assertNotEqual("laya_bundle", sig_dict.signal_source)
                self.assertNotEqual("laya_bundle", sig_obj.signal_source)

        # Authoritative source="laya_bundle" with evaluated_heads omitting memory_recall_need drops recall_need.
        partial_bundle = {
            "source": "laya_bundle",
            "evaluated_heads": ["turn_tone"],
            "memory_recall_need": "deep",
            "turn_tone": "stressed",
        }
        sig_partial = analyze_turn_signal("嗯", laya_turn_bundle=partial_bundle)
        self.assertEqual("", sig_partial.memory_recall_need)
        self.assertEqual("stressed", sig_partial.emotional_tone)


if __name__ == "__main__":
    unittest.main()
