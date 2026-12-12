"""Offline retrieval parameter evaluator & auto-tuner (MIT Clean-Room).

Evaluates ``RetrievalEngine`` against either a labeled JSONL dataset + read-only
SQLite snapshot (``--db <path> --cases <jsonl>``) or a built-in synthetic
multi-topic recall suite (default when ``--db`` is omitted).

Supports:
  - ``--eval-only``: measures baseline Recall@K, MRR, and p95 latency without
    modifying parameters.
  - ``--tune``: coordinate search over retrieval hyperparameters
    (``bm25_k1``, ``bm25_b``, ``mmr_redundancy_weight``, ``scope_bonus_scale``,
    plus ``graph_ppr_damping``, ``graph_ppr_coverage_threshold``, and
    ``mad_rrf_blend`` whenever available on ``RetrievalEngine``).
  - Emits reproducible JSON with baseline metrics, best parameters, delta vs
    baseline, and a ``rollback_snapshot`` of the starting parameter vector.

Usage::

    python scripts/tune_retrieval.py --eval-only
    python scripts/tune_retrieval.py --tune --out tuning_report.json
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import math
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.models import EntityRef, MemoryRecord, SessionContext  # noqa: E402
from core.retrieval import RetrievalEngine  # noqa: E402
from core.store import MemoryStore  # noqa: E402
from core.visibility import VisibilityPolicy  # noqa: E402


class _ReadOnlyStore(MemoryStore):
    """Ensure offline evaluation never mutates access counts on a live snapshot."""

    async def mark_accessed(self, memory_ids: list[str]) -> None:
        return None


def supported_tunable_params() -> dict[str, dict[str, Any]]:
    """Introspect RetrievalEngine.__init__ so PR-MC2 params are auto-detected."""
    sig = inspect.signature(RetrievalEngine.__init__)
    params = sig.parameters
    space: dict[str, dict[str, Any]] = {
        "bm25_k1": {"default": 1.2, "grid": [0.9, 1.2, 1.5]},
        "bm25_b": {"default": 0.75, "grid": [0.55, 0.75, 0.85]},
        "mmr_redundancy_weight": {"default": 0.35, "grid": [0.25, 0.35, 0.50]},
        "scope_bonus_scale": {"default": 0.2, "grid": [0.1, 0.2, 0.35]},
    }
    optional_space = {
        "graph_ppr_damping": {"default": 0.85, "grid": [0.75, 0.85, 0.90]},
        "graph_ppr_coverage_threshold": {"default": 0.85, "grid": [0.75, 0.85, 0.95]},
        "mad_rrf_blend": {"default": 0.35, "grid": [0.20, 0.35, 0.50]},
    }
    for name, spec in optional_space.items():
        if name in params:
            space[name] = spec
    return space


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(float(ordered[idx]), 3)


async def _build_synthetic_store_and_cases(
    tmp_dir: Path,
) -> tuple[MemoryStore, list[dict[str, Any]]]:
    store = _ReadOnlyStore(tmp_dir / "synthetic_tune.db")
    store.initialize()
    ctx_kwargs = {
        "session_id": "qq:FriendMessage:u_bench",
        "platform": "qq",
        "scope": "private",
        "user_id": "u_bench",
        "bot_id": "bot_bench",
        "persona_id": "persona_bench",
    }

    records = [
        MemoryRecord(
            id="mem_syn_1",
            scope="private",
            session_id=ctx_kwargs["session_id"],
            platform="qq",
            owner_bot_id="bot_bench",
            visibility="private_pair",
            sensitivity="internal",
            lifecycle="summary",
            memory_type="conversation_summary",
            content="User prefers unsweetened oat latte before morning cello practice.",
            subject=EntityRef(kind="user", id="u_bench", name="Alex"),
            metadata={"persona_id": "persona_bench"},
            importance=0.8,
            confidence=0.9,
        ),
        MemoryRecord(
            id="mem_syn_2",
            scope="private",
            session_id=ctx_kwargs["session_id"],
            platform="qq",
            owner_bot_id="bot_bench",
            visibility="private_pair",
            sensitivity="internal",
            lifecycle="summary",
            memory_type="conversation_summary",
            content="Scheduled Wednesday 15:00 dentist checkup near Riverside Station.",
            subject=EntityRef(kind="user", id="u_bench", name="Alex"),
            metadata={"persona_id": "persona_bench"},
            importance=0.85,
            confidence=0.9,
        ),
        MemoryRecord(
            id="mem_syn_3",
            scope="private",
            session_id=ctx_kwargs["session_id"],
            platform="qq",
            owner_bot_id="bot_bench",
            visibility="private_pair",
            sensitivity="internal",
            lifecycle="summary",
            memory_type="conversation_summary",
            content="Planning an October sunrise photography trip to Kyoto cedar forest.",
            subject=EntityRef(kind="user", id="u_bench", name="Alex"),
            metadata={"persona_id": "persona_bench"},
            importance=0.75,
            confidence=0.85,
        ),
        MemoryRecord(
            id="mem_syn_4",
            scope="private",
            session_id=ctx_kwargs["session_id"],
            platform="qq",
            owner_bot_id="bot_bench",
            visibility="private_pair",
            sensitivity="internal",
            lifecycle="summary",
            memory_type="conversation_summary",
            content="Allergic to shellfish and avoids shrimp in hotpot broth.",
            subject=EntityRef(kind="user", id="u_bench", name="Alex"),
            metadata={"persona_id": "persona_bench"},
            importance=0.9,
            confidence=0.95,
        ),
    ]
    # Add decoy memories to exercise ranking & MMR separation
    for idx in range(1, 13):
        records.append(
            MemoryRecord(
                id=f"mem_decoy_{idx}",
                scope="private",
                session_id=ctx_kwargs["session_id"],
                platform="qq",
                owner_bot_id="bot_bench",
                visibility="private_pair",
                sensitivity="internal",
                lifecycle="summary",
                memory_type="conversation_summary",
                content=f"Routine daily check-in note number {idx} about weather and traffic updates.",
                subject=EntityRef(kind="user", id="u_bench", name="Alex"),
                metadata={"persona_id": "persona_bench"},
                importance=0.5,
                confidence=0.7,
            )
        )
    for rec in records:
        await store.insert_memory(rec)

    cases = [
        {"query": "oat latte cello practice", "relevant_ids": ["mem_syn_1"], "ctx": ctx_kwargs},
        {"query": "dentist checkup Riverside", "relevant_ids": ["mem_syn_2"], "ctx": ctx_kwargs},
        {"query": "Kyoto cedar forest photography trip", "relevant_ids": ["mem_syn_3"], "ctx": ctx_kwargs},
        {"query": "shellfish shrimp allergy hotpot", "relevant_ids": ["mem_syn_4"], "ctx": ctx_kwargs},
    ]
    return store, cases


def _load_cases_jsonl(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        if item.get("query") and item.get("relevant_ids"):
            cases.append(item)
    return cases


async def evaluate_params(
    store: MemoryStore,
    cases: list[dict[str, Any]],
    params: dict[str, Any],
    *,
    top_k: int = 5,
) -> dict[str, Any]:
    """Run all eval cases under ``params`` and return Recall@K, MRR, and latency."""
    sig_params = inspect.signature(RetrievalEngine.__init__).parameters
    filtered_kwargs = {k: v for k, v in params.items() if k in sig_params}
    engine = RetrievalEngine(store, VisibilityPolicy(), **filtered_kwargs)

    hits = 0
    mrr_sum = 0.0
    latencies_ms: list[float] = []
    valid_cases = 0

    for case in cases:
        query = str(case.get("query") or "").strip()
        rel_ids = {str(x).strip() for x in (case.get("relevant_ids") or ()) if str(x).strip()}
        if not query or not rel_ids or rel_ids == {"__none__"}:
            continue
        valid_cases += 1
        ctx_raw = case.get("ctx") if isinstance(case.get("ctx"), dict) else {}
        ctx = SessionContext(
            session_id=str(ctx_raw.get("session_id") or case.get("session_id") or "eval:session"),
            platform=str(ctx_raw.get("platform") or case.get("platform") or "qq"),
            scope=str(ctx_raw.get("scope") or case.get("scope") or "private"),
            user_id=str(ctx_raw.get("user_id") or case.get("user_id") or ""),
            group_id=str(ctx_raw.get("group_id") or case.get("group_id") or ""),
            bot_id=str(ctx_raw.get("bot_id") or case.get("bot_id") or ""),
            persona_id=str(ctx_raw.get("persona_id") or case.get("persona_id") or ""),
        )
        t0 = time.perf_counter()
        results = await engine.search(query, ctx, top_k=top_k)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        returned_ids = [r.memory.id for r in results[:top_k]]
        if any(mid in rel_ids for mid in returned_ids):
            hits += 1
        for rank, mid in enumerate(returned_ids, start=1):
            if mid in rel_ids:
                mrr_sum += 1.0 / float(rank)
                break

    recall_at_k = round(hits / float(valid_cases), 4) if valid_cases else 0.0
    mrr = round(mrr_sum / float(valid_cases), 4) if valid_cases else 0.0
    p50_ms = _percentile(latencies_ms, 50.0)
    p95_ms = _percentile(latencies_ms, 95.0)
    # Composite objective: prioritize MRR + Recall@K with mild latency tie-breaker
    objective = round(0.6 * mrr + 0.4 * recall_at_k - min(0.05, p95_ms / 10000.0), 6)
    return {
        "cases": valid_cases,
        "top_k": top_k,
        f"recall_at_{top_k}": recall_at_k,
        "recall_at_5": recall_at_k if top_k == 5 else recall_at_k,
        "mrr": mrr,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "objective": objective,
    }


async def run_tuner(
    *,
    db_path: Path | None = None,
    cases_path: Path | None = None,
    eval_only: bool = True,
    top_k: int = 5,
) -> dict[str, Any]:
    space = supported_tunable_params()
    baseline_params = {k: v["default"] for k, v in space.items()}

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    store: MemoryStore | None = None
    try:
        if db_path is not None and cases_path is not None:
            store = _ReadOnlyStore(db_path)
            store.initialize()
            cases = _load_cases_jsonl(cases_path)
            dataset_mode = "external_jsonl"
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="mc_tune_")
            store, cases = await _build_synthetic_store_and_cases(Path(tmp_ctx.name))
            dataset_mode = "synthetic_builtin"

        baseline_metrics = await evaluate_params(store, cases, baseline_params, top_k=top_k)
        best_params = dict(baseline_params)
        best_metrics = dict(baseline_metrics)
        trials: list[dict[str, Any]] = [
            {"params": dict(baseline_params), "metrics": dict(baseline_metrics), "tag": "baseline"}
        ]

        if not eval_only:
            # Coordinate search: optimize one parameter at a time, keeping strictly better objective
            for param_name, spec in space.items():
                current_val = best_params[param_name]
                for cand_val in spec["grid"]:
                    if cand_val == current_val:
                        continue
                    trial_params = {**best_params, param_name: cand_val}
                    metrics = await evaluate_params(store, cases, trial_params, top_k=top_k)
                    trials.append({"params": trial_params, "metrics": metrics, "tag": f"tune:{param_name}"})
                    if metrics["objective"] > best_metrics["objective"] + 1e-6:
                        best_params = trial_params
                        best_metrics = metrics
                        current_val = cand_val

        return {
            "mode": "eval_only" if eval_only else "coordinate_tune",
            "dataset": dataset_mode,
            "tunable_keys": sorted(space.keys()),
            "baseline_params": baseline_params,
            "baseline_metrics": baseline_metrics,
            "best_params": best_params,
            "best_metrics": best_metrics,
            "delta_vs_baseline": {
                "recall_at_5": round(best_metrics["recall_at_5"] - baseline_metrics["recall_at_5"], 4),
                "mrr": round(best_metrics["mrr"] - baseline_metrics["mrr"], 4),
                "p95_ms": round(best_metrics["p95_ms"] - baseline_metrics["p95_ms"], 3),
            },
            "trials_evaluated": len(trials),
            "rollback_snapshot": {
                "params": baseline_params,
                "note": "Restore these values to revert any tuned retrieval overrides.",
            },
        }
    finally:
        if store is not None:
            store.close()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MemoryCompanion Offline Retrieval Auto-Tuner")
    parser.add_argument("--db", type=Path, default=None, help="Optional SQLite DB snapshot path")
    parser.add_argument("--cases", type=Path, default=None, help="Optional labeled JSONL cases path")
    parser.add_argument("--eval-only", action="store_true", help="Evaluate baseline only (no search)")
    parser.add_argument("--tune", action="store_true", help="Run coordinate hyperparameter search")
    parser.add_argument("--top-k", type=int, default=5, help="Top-K cutoff for Recall@K & MRR")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output file path")
    args = parser.parse_args(argv)

    eval_only = True if args.eval_only or not args.tune else False
    report = asyncio.run(
        run_tuner(
            db_path=args.db,
            cases_path=args.cases,
            eval_only=eval_only,
            top_k=max(1, int(args.top_k or 5)),
        )
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
