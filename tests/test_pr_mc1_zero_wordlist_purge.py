"""PR-MC1 Zero-Wordlist Purge & Scenario S09 Regression Suite (100% MIT Clean-Room)."""

from __future__ import annotations

from pathlib import Path

from core.laya_turn_bundle import has_explicit_recall_cue
from core.recall_gate import is_obvious_phatic_turn
from core.summary_worthiness_gate import assess_summary_batch_worthiness
from core.target_resolver import TargetRecallFilter
from core.turn_signal import EmbeddingTonePrototypes, analyze_turn_signal
from tools.audit_lexicon_hygiene import scan_repository, summarize_findings

ROOT = Path(__file__).resolve().parents[1]


def test_s09_irony_uses_shared_laya_bundle_not_hardcoded_distress_wordlist():
    """S09: '笑死我真的气哭了' must follow SharedTurnIntentBundle -> playful, never distressed."""
    bundle = {
        "source": "laya_bundle",
        "turn_tone": "playful",
        "turn_posture": "playful",
        "memory_recall_need": "none",
    }
    sig = analyze_turn_signal("笑死我真的气哭了", laya_turn_bundle=bundle)
    assert sig.emotional_tone == "playful"
    assert sig.signal_source == "laya_bundle"

    # Without a bundle or embedding prototype, fail-open cleanly to neutral (never misclassify via wordlist)
    sig_offline = analyze_turn_signal("笑死我真的气哭了")
    assert sig_offline.emotional_tone == "neutral"


def test_s09_short_high_value_life_event_never_dropped_by_summary_worthiness_gate():
    """S09: Short life events without legacy regex keywords ('我刚拿到驾照了！') are NEVER skip_chatter."""
    for text in ("我刚拿到驾照了！", "我阳了", "买房了", "确诊了", "领证了"):
        rows = [
            {"id": "e1", "event_type": "user_message", "subject_id": "u1", "content": text, "metadata": {}},
            {"id": "e2", "event_type": "bot_response", "subject_id": "self", "content": "太棒啦！", "metadata": {}},
        ]
        res = assess_summary_batch_worthiness(rows)
        assert res.tier in {"borderline", "worthy"}, f"{text!r} must never be skip_chatter"


def test_embedding_tone_prototypes_routes_cleanly_and_fails_open():
    router = EmbeddingTonePrototypes(
        {
            "playful": [1.0, 0.0, 0.0],
            "vulnerable": [0.0, 1.0, 0.0],
            "warm": [0.0, 0.0, 1.0],
        },
        min_similarity=0.65,
        min_margin=0.05,
    )
    assert router.ready
    sig = analyze_turn_signal(
        "今天心里空落落的",
        query_vector=[0.05, 0.99, 0.05],
        tone_prototypes=router,
    )
    assert sig.emotional_tone == "vulnerable"
    assert sig.signal_source == "embedding_prototypes"
    assert sig.intimacy_level > 0.0

    # Ambiguous vector equidistant to centroids fails open to neutral
    ambig = analyze_turn_signal(
        "随便聊聊",
        query_vector=[0.57, 0.57, 0.57],
        tone_prototypes=router,
    )
    assert ambig.emotional_tone == "neutral"


def test_target_resolver_open_ended_supports_explicit_flag_and_structural_fallback():
    flt = TargetRecallFilter(
        user_id="u1",
        display_name="小雪",
        scope="private",
        allow_private=True,
        allow_group=False,
        raw_query_target="小雪",
    )
    assert flt.is_open_ended_query("小雪在维也纳学钢琴的细节", open_ended=True) is True
    assert flt.is_open_ended_query("小雪", open_ended=False) is False
    assert flt.is_open_ended_query("小雪 2026-12-01") is True
    assert flt.is_open_ended_query("小雪喜欢喝什么牌子的手冲咖啡") is False


def test_zero_lexicon_hygiene_purged_all_five_hotspots():
    """AST static gate: all 5 purged modules have strictly 0 un-allowlisted CJK lexicon hits."""
    findings = scan_repository(ROOT)
    summary = summarize_findings(findings)
    files = summary["files"]
    for purged in (
        "core/turn_signal.py",
        "core/summary_worthiness_gate.py",
        "core/recall_gate.py",
        "core/laya_turn_bundle.py",
        "core/target_resolver.py",
    ):
        assert purged not in files, f"{purged} still has lexicon violations: {files.get(purged)}"

    # Structural phatic & structural date checks remain fast and deterministic
    assert is_obvious_phatic_turn("嗯嗯") is True
    assert is_obvious_phatic_turn("哈哈哈") is True
    assert is_obvious_phatic_turn("ok") is True
    assert is_obvious_phatic_turn("我刚拿到驾照了！") is False
    assert has_explicit_recall_cue("2026-11-18 的安排") is True
    assert has_explicit_recall_cue("今天天气真好") is False
