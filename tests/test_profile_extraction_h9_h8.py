from __future__ import annotations

import unittest

from core.classifier import MemoryClassifier
from core.models import SessionContext
from core.profile_quality import (
    extract_profile_candidates,
    normalize_profile_value,
    profile_candidate_metadata,
    profile_quality_activation_check,
    profile_quality_decision,
    profile_quality_gate_passed,
)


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


def sample_candidate(
    *,
    dimension: str = "education",
    value: str = "学生",
    memory_type: str = "user_profile",
    kind: str = "education",
    quality: str = "explicit",
    score: float = 0.9,
    state: str = "active",
) -> dict:
    return {
        "memory_type": memory_type,
        "dimension": dimension,
        "profile_dimension": dimension,
        "value": value,
        "profile_value": value,
        "normalized_value": normalize_profile_value(value),
        "kind": kind,
        "profile_cardinality": "single" if dimension == "education" else "multi",
        "extraction_quality": quality,
        "extraction_quality_score": score,
        "evidence_strength": "direct_statement",
        "profile_state": state,
        "extractor": "rule_v2",
    }


def rule_memory(
    *,
    dimension: str = "education",
    value: str = "学生",
    state: str = "",
) -> dict:
    candidate = sample_candidate(dimension=dimension, value=value)
    metadata = profile_candidate_metadata(candidate, source_memory_id="source-1")
    if state:
        metadata["profile_state"] = state
    metadata["extractor"] = "rule_v2"
    return {"memory_type": candidate["memory_type"], "metadata": metadata}


class H9SchemaFirstRetirementTests(unittest.TestCase):
    """Schema-first retirement: legacy 34-regex rule extraction returns empty; LLM assertions own extraction."""

    def test_legacy_regex_profile_extractor_is_retired_and_noise_free(self) -> None:
        for text in (
            "我是学生",
            "我是大学生",
            "我喜欢的人是周杰伦",
            "我喜欢烤肉",
            "我在学计算机",
            "我喜欢的人不是他",
            "I am a student",
            "My major is computer science",
        ):
            with self.subTest(text=text):
                self.assertEqual([], extract_profile_candidates(text))

    def test_classifier_derived_memories_emits_no_regex_profile_noise(self) -> None:
        classifier = MemoryClassifier()
        for text in ("我是学计算机的", "我喜欢吃苹果", "我是学生"):
            with self.subTest(text=text):
                self.assertEqual(
                    [],
                    classifier.derived_user_memories(context(text), source_memory_id="source-1"),
                )


class H8QualityGateTests(unittest.TestCase):
    """Quality gate invariants remain strict for any rule-produced profile metadata."""

    def test_quality_gate_passed_is_computed_by_metadata_builder(self) -> None:
        metadata = profile_candidate_metadata(sample_candidate(), source_memory_id="source-1")
        self.assertTrue(metadata["quality_gate_passed"])
        self.assertEqual(
            (True, "profile_quality_passed"),
            profile_quality_decision(metadata),
        )

    def test_forged_quality_gate_flag_cannot_pass_the_real_checks(self) -> None:
        metadata = rule_memory()["metadata"]
        self.assertTrue(metadata["quality_gate_passed"])

        forged = {**metadata, "quality_gate_passed": True, "profile_state": "candidate"}
        self.assertEqual(
            (False, "profile_state_candidate"),
            profile_quality_decision(forged),
        )

        forged = {**metadata, "quality_gate_passed": True, "extraction_quality_score": 0.3}
        self.assertEqual(
            (False, "profile_quality_rejected"),
            profile_quality_decision(forged),
        )

        forged = {**metadata, "quality_gate_passed": True, "profile_dimension": ""}
        self.assertEqual(
            (False, "profile_dimension_missing"),
            profile_quality_decision(forged),
        )

        forged = {**metadata, "quality_gate_passed": True, "profile_value": ""}
        self.assertEqual(
            (False, "profile_value_missing"),
            profile_quality_decision(forged),
        )

        forged = {**metadata, "quality_gate_passed": True, "normalized_value": "别的值"}
        self.assertEqual(
            (False, "profile_normalized_value_mismatch"),
            profile_quality_decision(forged),
        )

        forged = {**metadata, "quality_gate_passed": True, "profile_conflict": True}
        self.assertEqual(
            (False, "profile_conflict"),
            profile_quality_decision(forged),
        )

        for score in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(score=score):
                self.assertEqual(
                    (False, "profile_quality_rejected"),
                    profile_quality_decision(
                        {**metadata, "quality_gate_passed": True, "extraction_quality_score": score}
                    ),
                )

    def test_profile_candidate_metadata_recomputes_the_flag(self) -> None:
        valid = sample_candidate()
        forged_low = {**valid, "quality_gate_passed": False, "extraction_quality_score": 0.3}
        metadata = profile_candidate_metadata(forged_low)
        self.assertFalse(metadata["quality_gate_passed"])

        forged_high = {**valid, "quality_gate_passed": False}
        metadata = profile_candidate_metadata(forged_high)
        self.assertTrue(metadata["quality_gate_passed"])

        forged_claim = {**valid, "quality_gate_passed": True, "profile_state": "candidate"}
        metadata = profile_candidate_metadata(forged_claim)
        self.assertEqual("candidate", metadata["profile_state"])
        self.assertTrue(metadata["quality_gate_passed"])
        self.assertEqual(
            (False, "profile_state_candidate"),
            profile_quality_decision(metadata),
        )

    def test_activation_check_reads_the_real_state(self) -> None:
        metadata = rule_memory()["metadata"]
        self.assertEqual(
            (True, "profile_quality_passed"),
            profile_quality_activation_check(metadata),
        )

        candidate = {**metadata, "profile_state": "candidate"}
        self.assertEqual(
            (True, "profile_quality_passed"),
            profile_quality_activation_check(candidate),
        )

        for state in ("rejected", "superseded", "archived", "pending"):
            with self.subTest(state=state):
                self.assertEqual(
                    (False, f"profile_state_{state}"),
                    profile_quality_activation_check({**metadata, "profile_state": state}),
                )

        missing = {key: value for key, value in metadata.items() if key != "profile_state"}
        missing["status"] = ""
        self.assertEqual(
            (False, "profile_state_missing"),
            profile_quality_activation_check(missing),
        )

    def test_boolean_wrapper_matches_the_decision(self) -> None:
        self.assertTrue(profile_quality_gate_passed(rule_memory()))
        self.assertFalse(
            profile_quality_gate_passed(
                {**rule_memory(), "metadata": {**rule_memory()["metadata"], "extraction_quality_score": 0.2}}
            )
        )
        self.assertTrue(profile_quality_gate_passed({"memory_type": "explicit_memory", "metadata": {}}))

    def test_normalized_value_matches_the_clean_value(self) -> None:
        candidate = sample_candidate(dimension="preference", value="  周杰伦  ")
        self.assertEqual(
            normalize_profile_value(candidate["profile_value"]),
            candidate["normalized_value"],
        )


if __name__ == "__main__":
    unittest.main()
