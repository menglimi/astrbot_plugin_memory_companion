from __future__ import annotations

import tempfile
import types
import unittest
from pathlib import Path

from core.classifier import MemoryClassifier
from core.models import SessionContext
from core.portrait import extract_explicit_candidates
from core.portrait_service import PortraitService
from core.profile_quality import (
    extract_profile_candidates,
    normalize_profile_value,
    profile_candidate_metadata,
    profile_quality_decision,
    profile_rejection_reason,
)
from core.store import MemoryStore
from unified_profile_contract import build_profile_dto

PERSON_REF = {
    "person_id": "person_" + "1" * 24,
    "resolved_identity_key": "chat-origin-v1:" + "2" * 64,
    "projection_revision": 1,
    "identity_assurance": "observed",
    "profile_status": "active",
}


class _Config:
    @staticmethod
    def float(_key: str, default: float) -> float:
        return default

    @staticmethod
    def int(_key: str, default: int) -> int:
        return default


def context(text: str) -> SessionContext:
    return SessionContext(
        session_id="onebot:FriendMessage:u1",
        scope="private",
        platform="onebot",
        user_id="u1",
        user_name="小王",
        bot_id="bot-1",
        message_id="message-1",
        message_text=text,
    )


class ProfileNoiseExtractionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.classifier = MemoryClassifier()

    def assert_paths_empty(self, text: str) -> None:
        records = self.classifier.derived_user_memories(
            context(text), source_memory_id="source-1"
        )
        self.assertEqual([], records)
        self.assertEqual([], extract_explicit_candidates(text))
        self.assertEqual([], extract_profile_candidates(text))

    def test_address_noise_and_reported_quotes_never_extract_via_regex(self) -> None:
        for text in (
            "老板娘叫我去跟车呢",
            "他总叫我笨蛋",
            "叫我去上班",
            "不许叫我大色狼",
            "叫我几声宝宝",
            "怎么还叫我小王",
            "她说，我喜欢烤肉",
            "听说，我的生日是八月一日",
            "同事说，‘我通常用简短回复’",
            "我喜欢什么？",
            "我今天很累",
            "我最近喜欢烤肉",
            "我喜欢今天的午饭",
        ):
            with self.subTest(text=text):
                self.assert_paths_empty(text)

    def test_profile_rejection_reason_is_retired_stub(self) -> None:
        self.assertEqual("", profile_rejection_reason("叫我去上班"))
        self.assertEqual("", profile_rejection_reason("今天天气不错"))

    def test_quality_gate_has_stable_state_reasons_and_manual_compatibility(
        self,
    ) -> None:
        candidate = {
            "memory_type": "user_profile",
            "profile_dimension": "preferred_address",
            "profile_value": "宝宝",
            "normalized_value": normalize_profile_value("宝宝"),
            "kind": "address",
            "profile_cardinality": "single",
            "extraction_quality": "explicit",
            "extraction_quality_score": 0.97,
            "evidence_strength": "direct_statement",
            "profile_state": "active",
        }
        metadata = profile_candidate_metadata(candidate, source_memory_id="source-1")
        self.assertEqual(
            (True, "profile_quality_passed"), profile_quality_decision(metadata)
        )

        for state in ("candidate", "rejected", "superseded"):
            with self.subTest(state=state):
                changed = {**metadata, "profile_state": state}
                self.assertEqual(
                    (False, f"profile_state_{state}"), profile_quality_decision(changed)
                )
        self.assertEqual(
            (True, "profile_quality_passed"),
            profile_quality_decision(
                {**metadata, "profile_state": "candidate"}, require_active=False
            ),
        )
        pending = {**metadata, "profile_state": "pending"}
        self.assertEqual(
            (False, "profile_state_pending"), profile_quality_decision(pending)
        )
        low_quality = {**metadata, "extraction_quality_score": 0.3}
        self.assertEqual(
            (False, "profile_quality_rejected"), profile_quality_decision(low_quality)
        )
        for score in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(score=score):
                self.assertEqual(
                    (False, "profile_quality_rejected"),
                    profile_quality_decision(
                        {**metadata, "extraction_quality_score": score}
                    ),
                )
        self.assertEqual(
            (True, "profile_quality_compatible"),
            profile_quality_decision(
                {"memory_type": "user_profile", "metadata": {"tool": "remember"}}
            ),
        )
        self.assertEqual(
            (True, "profile_quality_compatible"),
            profile_quality_decision(
                {"memory_type": "explicit_memory", "metadata": {"extractor": "rule_v2"}}
            ),
        )


class PortraitEvidenceNoiseTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_text_does_not_enter_portrait_evidence(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = MemoryStore(Path(temp.name) / "memory.db")
        store.initialize()
        self.addCleanup(store.close)
        service = PortraitService(store, _Config())
        dto = build_profile_dto(
            person_ref=PERSON_REF,
            capability_summary={
                "private_companion_enabled": True,
                "proactive_private_enabled": False,
                "portrait_mode": "learn_and_use",
                "grant_source": "administrator",
            },
        )
        event = types.SimpleNamespace(private_companion_unified_profile_context=dto)

        result = await service.capture_user_message(
            context("老板娘叫我去跟车呢"), event=event
        )

        self.assertTrue(result["ok"])
        self.assertEqual("portrait_no_candidate", result["code"])
        self.assertEqual(
            [], await store.list_portrait_evidence(PERSON_REF["person_id"])
        )


if __name__ == "__main__":
    unittest.main()
