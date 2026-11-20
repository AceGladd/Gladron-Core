"""Deterministic offline tests for diff risk classification and cross-model diff reviewer."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path

from app.harness.diff_reviewer import (
    CrossModelDiffReviewer,
    DiffReviewPolicy,
    ReviewCandidateModel,
    assess_diff_risk,
)
from app.harness.verify_loop import (
    PatchAttemptOutput,
    PatchAttemptRequest,
    VerifyLoop,
    VerifyLoopConfig,
)
from app.llm.types import CompletionResponse, LLMMessage, Usage
from app.patcher.adaptive import FilePatch


class _FakeReviewClient:
    def __init__(self, responses: Sequence[dict[str, object]]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[ReviewCandidateModel, list[LLMMessage]]] = []

    async def review(
        self,
        candidate: ReviewCandidateModel,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
    ) -> CompletionResponse:
        _ = max_tokens
        self.calls.append((candidate, list(messages)))
        payload = self._responses.pop(0)
        return CompletionResponse(
            text=json.dumps(payload),
            usage=Usage(tokens_in=250, tokens_out=60),
            model=candidate.model,
            provider=candidate.provider,
        )


def test_diff_reviewer_skips_low_risk_and_triggers_cross_family_on_high_risk() -> None:
    """LOW-risk 4-line edit spends 0 LLM tokens; HIGH-risk auth/migration edit uses alternate family."""
    client = _FakeReviewClient(
        [
            {
                "approved": True,
                "blocking_issues": [],
                "non_blocking_notes": ["Checked token verification path."],
            }
        ]
    )
    reviewer = CrossModelDiffReviewer(client, policy=DiffReviewPolicy(min_review_risk="HIGH"))
    available = [
        ReviewCandidateModel(provider="anthropic", model="claude-sonnet-4-5"),
        ReviewCandidateModel(provider="gemini", model="gemini-2.5-pro"),
        ReviewCandidateModel(provider="openai", model="gpt-4.1"),
    ]

    # 1. Trivial 4-line edit in non-critical helper -> LOW risk -> skipped, 0 LLM calls!
    low_diff = (
        "--- a/backend/app/utils/formatters.py\n"
        "+++ b/backend/app/utils/formatters.py\n"
        "@@ -1,4 +1,4 @@\n"
        "-def fmt_title(x: str) -> str:\n"
        "-    return x.strip()\n"
        "+def fmt_title(x: str) -> str:\n"
        "+    return x.strip().title()\n"
    )
    low_verdict = asyncio.run(
        reviewer.review_diff(
            task_criteria="Title-case helper output.",
            unified_diff=low_diff,
            affected_signatures=["def fmt_title(x: str) -> str"],
            author_provider="anthropic",
            author_model="claude-sonnet-4-5",
            available_models=available,
        )
    )
    assert low_verdict.approved is True
    assert low_verdict.skipped is True
    assert low_verdict.risk_level == "LOW"
    assert low_verdict.reviewer_model == "none"
    assert len(client.calls) == 0

    # 2. Auth + migration diff -> HIGH risk -> triggers alternate family (gemini, NOT anthropic)
    high_diff = (
        "--- a/backend/app/core/auth.py\n"
        "+++ b/backend/app/core/auth.py\n"
        "@@ -10,3 +10,5 @@\n"
        " def verify_token(raw: str) -> bool:\n"
        "+    if not raw:\n"
        "+        return False\n"
        "     return len(raw) >= 32\n"
    )
    high_verdict = asyncio.run(
        reviewer.review_diff(
            task_criteria="Reject empty bearer tokens safely.",
            unified_diff=high_diff,
            affected_signatures=["def verify_token(raw: str) -> bool"],
            author_provider="anthropic",
            author_model="claude-sonnet-4-5",
            available_models=available,
        )
    )
    assert high_verdict.approved is True
    assert high_verdict.skipped is False
    assert high_verdict.risk_level == "HIGH"
    assert high_verdict.cross_family is True
    assert high_verdict.fallback_reason is None
    assert high_verdict.reviewer_model == "gemini/gemini-2.5-pro"
    assert len(client.calls) == 1
    assert client.calls[0][0].provider == "gemini"


def test_diff_reviewer_handles_single_provider_honestly() -> None:
    """When only one model family exists, reviewer marks cross_family=False with explicit reason."""
    client = _FakeReviewClient(
        [
            {
                "approved": False,
                "blocking_issues": [
                    {
                        "file": "backend/app/db/migrations/versions/0004_users.py",
                        "line": 18,
                        "severity": "critical",
                        "message": "Missing server_default on NOT NULL column breaks existing SQLite rows.",
                        "suggested_fix": "Add server_default=sa.text('0')",
                    }
                ],
                "non_blocking_notes": [],
            }
        ]
    )
    reviewer = CrossModelDiffReviewer(client)
    single_family_only = [
        ReviewCandidateModel(provider="anthropic", model="claude-sonnet-4-5"),
        ReviewCandidateModel(provider="anthropic", model="claude-opus-4-1"),
    ]
    migration_diff = (
        "--- a/backend/app/db/migrations/versions/0004_users.py\n"
        "+++ b/backend/app/db/migrations/versions/0004_users.py\n"
        "@@ -15,2 +15,4 @@\n"
        "+    op.add_column('users', sa.Column('role', sa.String(20), nullable=False))\n"
    )

    verdict = asyncio.run(
        reviewer.review_diff(
            task_criteria="Add user role column safely.",
            unified_diff=migration_diff,
            affected_signatures=["def upgrade() -> None"],
            author_provider="anthropic",
            author_model="claude-sonnet-4-5",
            available_models=single_family_only,
        )
    )
    assert verdict.approved is False
    assert verdict.cross_family is False
    assert verdict.fallback_reason == "same_family_fallback"
    assert any("same_family_fallback" in note for note in verdict.non_blocking_notes)
    assert verdict.reviewer_model == "anthropic/claude-opus-4-1"
    assert len(verdict.blocking_issues) == 1
    assert verdict.blocking_issues[0].severity == "critical"


def test_assess_diff_risk_boundaries_and_verify_loop_review_feedback(tmp_path: Path) -> None:
    """Verify deleted-assertion HIGH risk, API-schema MEDIUM risk, and VerifyLoop review remediation."""
    del_test_diff = (
        "--- a/backend/tests/test_calc.py\n"
        "+++ b/backend/tests/test_calc.py\n"
        "@@ -1,3 +1,2 @@\n"
        " def test_add() -> None:\n"
        "-    assert add(2, 3) == 5\n"
        "+    return None\n"
    )
    assert assess_diff_risk(del_test_diff).risk_level == "HIGH"
    assert assess_diff_risk(del_test_diff).deleted_test_or_assertion is True

    med_diff = (
        "--- a/backend/app/api/routes.py\n"
        "+++ b/backend/app/api/routes.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+# small route tweak\n"
    )
    assert assess_diff_risk(med_diff).risk_level == "MEDIUM"

    # End-to-end: VerifyLoop feeds blocking review issue back into attempt 2 and passes!
    repo = tmp_path / "repo"
    (repo / "auth").mkdir(parents=True)
    (repo / "auth" / "guard.py").write_text(
        "def allow(tok: str) -> bool:\n    return True\n",
        encoding="utf-8",
    )

    review_client = _FakeReviewClient(
        [
            {
                "approved": False,
                "blocking_issues": [
                    {
                        "file": "auth/guard.py",
                        "line": 2,
                        "severity": "critical",
                        "message": "Constant-time comparison required; empty token accepted.",
                        "suggested_fix": "Use hmac.compare_digest and reject empty tokens.",
                    }
                ],
                "non_blocking_notes": [],
            },
            {
                "approved": True,
                "blocking_issues": [],
                "non_blocking_notes": ["Fixed cleanly."],
            },
        ]
    )
    reviewer = CrossModelDiffReviewer(review_client)

    class _ReviewRespondingProducer:
        def __init__(self) -> None:
            self.feedbacks: list[str | None] = []

        async def produce_patch(self, request: PatchAttemptRequest) -> PatchAttemptOutput:
            self.feedbacks.append(request.previous_error_slice)
            safe_code = (
                "import hmac\n"
                "def allow(tok: str) -> bool:\n"
                "    return bool(tok) and hmac.compare_digest(tok, 'secret')\n"
            )
            code = (
                "def allow(tok: str) -> bool:\n    return tok == 'secret'\n"
                if request.attempt == 1
                else safe_code
            )
            return PatchAttemptOutput(
                patches=[FilePatch(path="auth/guard.py", mode="full", content=code)],
                author_provider="anthropic",
                author_model="claude-sonnet-4-5",
            )

    async def fake_diff(_root: Path) -> str:
        return (
            "--- a/auth/guard.py\n"
            "+++ b/auth/guard.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-    return True\n"
            "+    return bool(tok)\n"
        )

    producer = _ReviewRespondingProducer()
    loop = VerifyLoop(
        repo_root=repo,
        config=VerifyLoopConfig(max_attempts=3),
        diff_reviewer=reviewer,
        review_models=[
            ReviewCandidateModel(provider="anthropic", model="claude-sonnet-4-5"),
            ReviewCandidateModel(provider="gemini", model="gemini-2.5-pro"),
        ],
        diff_provider=fake_diff,
    )
    report = asyncio.run(loop.run(producer, task_criteria="Verify auth token securely."))
    assert report.passed is True
    assert report.attempts == 2
    assert report.review_verdict is not None
    assert report.review_verdict.approved is True
    assert report.review_verdict.cross_family is True
    assert producer.feedbacks[1] is not None
    assert "Constant-time comparison required" in producer.feedbacks[1]
