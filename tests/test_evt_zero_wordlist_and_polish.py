from __future__ import annotations

import ast
from datetime import datetime, timezone
import random
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.astrbot_compat import _sanitize_context_content
from core.models import EntityRef, MemoryRecord, SessionContext
from core.recall_trace import (
    detect_query_intent,
    estimate_null_distribution,
    evaluate_evt_small_talk_gate,
    gumbel_evt_threshold,
)
from core.retrieval import RetrievalEngine, memory_embedding_text_hash
from core.store import MemoryStore
from core.visibility import VisibilityPolicy


ROOT = Path(__file__).resolve().parents[1]


def test_recall_trace_contains_zero_hardcoded_intent_wordlists() -> None:
    source = (ROOT / "core" / "recall_trace.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_names = {
        "_PERSON_RELATION_MARKERS",
        "_TIME_EVENT_MARKERS",
        "_CONCEPTUAL_MARKERS",
    }
    defined_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defined_names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined_names.add(node.target.id)
    assert forbidden_names.isdisjoint(defined_names)

    # Raw natural-language marker words alone must NOT shift intent away from balanced
    for raw_query in (
        "朋友 关系 同事 同学 喜欢谁",
        "昨天 上周 什么时候 发生 经历",
        "为什么 原理 方案 偏好 习惯 概念",
        "who is my colleague and what happened yesterday why do I prefer this",
    ):
        profile = detect_query_intent(raw_query)
        assert profile.kind == "balanced"


def test_detect_query_intent_embedding_confidence_gating_and_margin() -> None:
    centroids = {
        "person_relation": [1.0, 0.0, 0.0, 0.0],
        "time_event": [0.0, 1.0, 0.0, 0.0],
        "conceptual": [0.0, 0.0, 1.0, 0.0],
    }
    # Clear match with healthy top-2 margin
    person = detect_query_intent(
        "multilingual query",
        query_embedding=[0.95, 0.15, 0.05, 0.0],
        intent_centroids=centroids,
    )
    assert person.kind == "person_relation"

    # Ambiguous tie between two centroids -> fail-open to balanced
    ambiguous = detect_query_intent(
        "ambiguous query",
        query_embedding=[0.71, 0.70, 0.0, 0.0],
        intent_centroids=centroids,
    )
    assert ambiguous.kind == "balanced"

    # Low similarity below confidence floor -> fail-open to balanced
    low_sim = detect_query_intent(
        "unrelated small talk",
        query_embedding=[0.20, 0.10, 0.05, 0.97],
        intent_centroids=centroids,
    )
    assert low_sim.kind == "balanced"

    # Explicit upstream structured focus takes priority over everything except temporal
    focused = detect_query_intent(
        "any text",
        memory_query_focus="relationship",
        query_embedding=[0.0, 0.0, 1.0, 0.0],
        intent_centroids=centroids,
    )
    assert focused.kind == "person_relation"


def test_gumbel_evt_small_talk_rejection_accuracy_and_latency() -> None:
    rng = random.Random(20261211)
    n_candidates = 24
    false_alarms = 0
    hits_accepted = 0
    trials = 100

    # 1) Flat noise (small talk): max draw from N(0.37, 0.03) across 24 memories
    for _ in range(trials):
        noise_scores = [rng.gauss(0.37, 0.03) for _ in range(n_candidates)]
        decision = evaluate_evt_small_talk_gate(noise_scores, effective_n=n_candidates)
        if decision.allow:
            false_alarms += 1

    # 2) Peaked semantic signal: genuine hit around 0.62..0.78 over N(0.35, 0.03) background
    for _ in range(trials):
        bg_scores = [rng.gauss(0.35, 0.03) for _ in range(n_candidates - 1)]
        peak = rng.uniform(0.60, 0.78)
        decision = evaluate_evt_small_talk_gate([peak, *bg_scores], effective_n=n_candidates)
        if decision.allow:
            hits_accepted += 1

    assert false_alarms <= 8, f"Expected low small-talk false-alarm rate, got {false_alarms}/{trials}"
    assert hits_accepted >= 98, f"Expected high peaked-signal recall, got {hits_accepted}/{trials}"

    # 3) Dense multi-hit cluster (all top hits genuinely strong cosine similarity >= 0.72)
    dense_cluster = evaluate_evt_small_talk_gate([0.82, 0.80, 0.79, 0.78, 0.76, 0.75], effective_n=6)
    assert dense_cluster.allow is True
    assert dense_cluster.reason == "embedding_high_confidence"

    # 4) Null-probe estimation + Gumbel threshold sanity
    q_vec = [1.0, 0.0, 0.0, 0.0]
    probes = [
        [0.10, 0.99, 0.0, 0.0],
        [-0.05, 0.0, 0.99, 0.0],
        [0.08, 0.0, 0.0, 0.99],
        [0.02, 0.70, 0.70, 0.0],
        [-0.03, 0.0, 0.70, 0.70],
    ]
    null_mean, null_std = estimate_null_distribution(query_embedding=q_vec, probe_vectors=probes)
    tau, a_n, b_n = gumbel_evt_threshold(null_mean, null_std, 50)
    assert tau > null_mean + 2.0 * null_std
    assert a_n > 0.0 and b_n > 0.0

    # 5) Sub-millisecond latency budget (< 0.5 ms per call)
    sample_scores = [0.64, 0.40, 0.39, 0.38, 0.37, 0.36, 0.35, 0.34, 0.33, 0.32]
    started = time.perf_counter()
    for _ in range(1000):
        evaluate_evt_small_talk_gate(sample_scores, effective_n=40)
    per_call_ms = ((time.perf_counter() - started) * 1000.0) / 1000.0
    assert per_call_ms < 0.5, f"EVT gate latency {per_call_ms:.4f}ms exceeded 0.5ms budget"


@pytest.mark.asyncio
async def test_retrieval_engine_evt_gate_rejects_flat_vector_small_talk_and_accepts_peak() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = MemoryStore(Path(tmp) / "evt.db")
        store.initialize()
        now_iso = datetime.now(timezone.utc).isoformat()
        session_id = "qq:FriendMessage:u_evt"
        # 6 memories with orthogonal-ish vectors; query without lexical overlap tests pure vector path
        memories = [
            ("mem_evt_1", "喜欢周末去城东植物园写生", [0.40, 0.91, 0.0, 0.0]),
            ("mem_evt_2", "习惯每天晚上十点读历史书", [0.39, 0.0, 0.92, 0.0]),
            ("mem_evt_3", "去年秋天在青岛吃过海鲜面", [0.38, 0.0, 0.0, 0.92]),
            ("mem_evt_4", "养了一只橘猫名字叫年糕", [0.37, 0.65, 0.65, 0.0]),
            ("mem_evt_5", "计划明年春天去大理骑行", [0.36, 0.0, 0.66, 0.66]),
            ("mem_evt_6", "书桌角落放着一盏暖光台灯", [0.35, 0.66, 0.0, 0.66]),
        ]
        for mid, content, vec in memories:
            rec = MemoryRecord(
                id=mid,
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_evt", name="Tester"),
                scope="private",
                session_id=session_id,
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content=content,
                importance=0.8,
                confidence=0.85,
                occurred_at=now_iso,
                created_at=now_iso,
            ).ensure_defaults()
            await store.insert_memory(rec)
            stored = await store.get_memory(mid)
            assert stored is not None
            await store.upsert_memory_embedding(
                memory_id=mid,
                provider_id="stub-embed",
                vector=vec,
                text_hash=memory_embedding_text_hash(stored),
            )

        ctx = SessionContext(
            scope="private",
            user_id="u_evt",
            session_id=session_id,
            platform="qq",
            message_text="哈哈嗯嗯好的呀",
        )

        class _StaticEmbedProvider:
            def __init__(self, vec: list[float]) -> None:
                self._vec = list(vec)

            async def get_embedding(self, _text: str) -> list[float]:
                return list(self._vec)

        # 1) Flat small-talk query vector [1, 0, 0, 0] produces flat cosines 0.40..0.35 -> rejected by EVT gate
        engine_flat = RetrievalEngine(
            store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=_StaticEmbedProvider([1.0, 0.0, 0.0, 0.0]),
            embedding_provider_id="stub-embed",
            embedding_score_threshold=0.30,
        )
        flat_results, flat_blocked = await engine_flat.search_with_diagnostics(
            "哈哈嗯嗯好的呀",
            ctx,
            top_k=4,
        )
        assert flat_results == []
        assert any(item.get("stage") == "evt_gate" for item in flat_blocked)
        assert engine_flat.last_evt_gate["allow"] is False

        # 2) Peaked semantic vector closely aligned with mem_evt_1 while keeping >=4 candidates above threshold -> EVT accepts!
        engine_peak = RetrievalEngine(
            store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=_StaticEmbedProvider([0.91, 0.41, 0.0, 0.0]),
            embedding_provider_id="stub-embed",
            embedding_score_threshold=0.30,
        )
        peak_results, _peak_blocked = await engine_peak.search_with_diagnostics(
            "周末画画的好地方",
            ctx,
            top_k=4,
        )
        assert peak_results
        assert peak_results[0].memory.id == "mem_evt_1"
        assert engine_peak.last_evt_gate["allow"] is True


def test_astrbot_compat_sanitize_context_content_shallow_copies_without_mutating_original() -> None:
    original_text = "普通对话正文 [[PCTTS:calm]]"
    part = SimpleNamespace(text=original_text)
    sanitized, changed, drop_entire = _sanitize_context_content(part)
    assert changed is True
    assert drop_entire is False
    assert sanitized is not part
    assert "[[PCTTS:calm]]" not in sanitized.text
    assert "普通对话正文" in sanitized.text
    # Original object MUST remain completely unmutated!
    assert part.text == original_text


def test_panel_js_polish_syntax_aliases_geo_fallback_and_abort_signal() -> None:
    panel_dir = ROOT / "pages" / "记忆面板"
    atlas_js = panel_dir / "atlas-view.js"
    search_js = panel_dir / "search-engine.js"
    app_js = panel_dir / "app.js"

    # Verify JS syntax validity for all three edited panel scripts
    for js_file in (atlas_js, search_js, app_js):
        res = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"node --check failed for {js_file.name}: {res.stderr}"

    atlas_src = atlas_js.read_text(encoding="utf-8")
    assert "memGeoPlaceId || memGeoPlaceName || memGeoCity" in atlas_src

    search_src = search_js.read_text(encoding="utf-8")
    for alias in ("人物关联", "人物-群聊记忆关联", "群聊记忆回溯", "分量新鲜度"):
        assert f'"{alias}"' in search_src

    # Verify withRequestTimeout aborts cleanly when passed an AbortSignal
    node_probe = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("function withRequestTimeout(");
const end = src.indexOf("function isAbortError(");
const makeAbortStart = src.indexOf("function makeAbortError(");
const makeAbortEnd = src.indexOf("function createScopedApiGet(");
const snippet = src.slice(start, end) + "\n" + src.slice(makeAbortStart, makeAbortEnd) + "\nmodule.exports = { withRequestTimeout };";
const mod = { exports: {} };
vm.runInNewContext(snippet, { module: mod, setTimeout, clearTimeout, Promise, Error });
(async () => {
  const ac = new AbortController();
  const never = new Promise(() => {});
  const raced = mod.exports.withRequestTimeout(never, 60000, null, ac.signal);
  setTimeout(() => ac.abort(), 15);
  try {
    await raced;
    process.exit(2);
  } catch (err) {
    if (err && err.name === "AbortError") {
      process.exit(0);
    }
    console.error("unexpected error:", err);
    process.exit(3);
  }
})();
"""
    probe = subprocess.run(["node", "-e", node_probe, str(app_js)], capture_output=True, text=True, check=False)
    assert probe.returncode == 0, f"withRequestTimeout AbortSignal probe failed: {probe.stderr}"
