"""Git-history zero-token Retrieval Evaluation Benchmark (Recall@K, Precision@K, MRR) (V7-P3)."""

from __future__ import annotations

import time
from pathlib import Path

from pydantic import ConfigDict, Field

from app.benchmark.v7_replay import extract_git_replay_cases
from app.codemap.hybrid_retriever import HybridRetriever
from app.core.types import FrozenModel

__all__ = [
    "RetrievalEvalReport",
    "evaluate_git_retrieval",
]


class RetrievalEvalReport(FrozenModel):
    """Empirical retrieval quality metrics measured against real git commit history."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cases_evaluated: int = 0
    k: int = 5
    recall_at_k: float = 0.0
    precision_at_k: float = 0.0
    mrr: float = 0.0
    avg_latency_ms: float = 0.0
    indexed_files: int = 0
    co_change_edges: int = 0
    notes: list[str] = Field(default_factory=list)


def evaluate_git_retrieval(
    repo_root: Path,
    retriever: HybridRetriever,
    *,
    limit: int = 30,
    k: int = 5,
) -> RetrievalEvalReport:
    """Mine historical git commits and evaluate HybridRetriever recall@k, precision@k, and MRR."""
    delta = retriever.sync_delta()
    cases = extract_git_replay_cases(repo_root, limit=limit, max_files_per_commit=6)
    valid_cases = [
        c for c in cases if any((repo_root / f).is_file() for f in c.expected_files)
    ]
    if not valid_cases:
        return RetrievalEvalReport(
            cases_evaluated=0,
            k=k,
            indexed_files=delta.total_indexed_files,
            co_change_edges=delta.co_change_edges,
            notes=["No eligible historical commits with existing source files found."],
        )

    recalls: list[float] = []
    precisions: list[float] = []
    rrs: list[float] = []
    latencies_ms: list[float] = []

    for case in valid_cases:
        expected = {f for f in case.expected_files if (repo_root / f).is_file()}
        if not expected:
            continue
        t0 = time.monotonic()
        hits = retriever.retrieve(case.query, top_k=k)
        latencies_ms.append((time.monotonic() - t0) * 1000.0)

        hit_paths = [h.path for h in hits]
        matched = expected & set(hit_paths)
        recalls.append(len(matched) / len(expected))
        precisions.append(len(matched) / max(1, len(hit_paths)))

        rr = 0.0
        for idx, p in enumerate(hit_paths, start=1):
            if p in expected:
                rr = 1.0 / idx
                break
        rrs.append(rr)

    n = len(recalls)
    if n == 0:
        return RetrievalEvalReport(
            cases_evaluated=0,
            k=k,
            indexed_files=delta.total_indexed_files,
            co_change_edges=delta.co_change_edges,
        )

    return RetrievalEvalReport(
        cases_evaluated=n,
        k=k,
        recall_at_k=round(sum(recalls) / n, 4),
        precision_at_k=round(sum(precisions) / n, 4),
        mrr=round(sum(rrs) / n, 4),
        avg_latency_ms=round(sum(latencies_ms) / n, 2),
        indexed_files=delta.total_indexed_files,
        co_change_edges=delta.co_change_edges,
    )
