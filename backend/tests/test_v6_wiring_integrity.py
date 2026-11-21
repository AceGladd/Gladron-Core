"""End-to-end runtime wiring integrity tests for V6 Prompt 01 (Sub-Task 1A)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.bootstrap import RuntimeOverrides, build_runtime
from app.core.config import Settings, ensure_data_dirs
from app.core.enums import AdrStatus
from app.core.wiring import RealCompletionPort, RealGitPort, RealPreflightPort, RealVerifierPort
from app.db.models_core import Project
from app.git.webhook import GitEvent
from app.llm.contract_tests import (
    ContractTestFile,
    ContractTestSet,
    load_contract_tests,
    save_contract_tests,
)
from app.llm.types import CompletionRequest, CompletionResponse, ModelInfo, ProviderClient, Usage
from app.memory.actor import UserActor
from app.memory.adr import AdrDoc, AdrService, EnforceRules
from app.memory.brain_store import BrainStore
from app.pipeline.gates.g0 import PolicyGate


class _StubProvider(ProviderClient):
    name = "stub"
    keyless = True

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="TITLE: Stub Concept\n\nSynthesized concept body.",
            usage=Usage(tokens_in=10, tokens_out=12),
            model=request.model,
            provider=self.name,
            finish_reason="stop",
        )

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="stub-model", provider=self.name, context_window=32000)]


def _make_runtime(tmp_path: Path) -> Any:
    data_dir = tmp_path / "gladron_data"
    dirs = ensure_data_dirs(data_dir)
    settings = Settings(api_host="127.0.0.1", api_port=8420)
    overrides = RuntimeOverrides(
        provider_clients={"stub": _StubProvider()},
        token="test-token-1234567890-abcdef1234567890",
    )
    return build_runtime(settings, dirs, overrides)


@pytest.mark.asyncio
async def test_completion_port_and_git_event_signal_wakeup(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    completion = runtime.services.completion
    assert isinstance(completion, RealCompletionPort)

    worktree = tmp_path / "wt"
    worktree.mkdir(parents=True, exist_ok=True)
    pid = "a" * 32

    completion.watch(
        project_id=pid,
        worktree=worktree,
        module_order=1,
        attempt=1,
        branch="gladron/mod-1",
        baseline_sha="1" * 40,
    )
    try:
        wait_task = asyncio.create_task(completion.wait(pid, timeout_s=5.0))
        await asyncio.sleep(0.05)

        ev = GitEvent(
            project_id=pid,
            sha="2" * 40,
            branch="gladron/mod-1",
            ts=int(datetime.now(UTC).timestamp()),
        )
        completion.feed_git_event(ev)

        result = await wait_task
        assert result.kind == "signal"
        assert result.commit_sha == "2" * 40
        assert len(result.signals) >= 1
    finally:
        completion.unwatch(pid)


def test_git_port_uses_configured_api_port_and_worktrees_dir(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    git_port = runtime.services.git
    assert isinstance(git_port, RealGitPort)

    webhook_url_fn = git_port._webhook_url_for
    assert callable(webhook_url_fn)
    assert webhook_url_fn("p1") == "http://127.0.0.1:8420/api/webhooks/git-event"

    wt_dir_fn = git_port._worktrees_dir_for
    assert callable(wt_dir_fn)
    assert wt_dir_fn("p1") == runtime.dirs.worktrees / "p1"


def test_verifier_loads_contract_tests_and_adr_enforce_rules(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    verifier_port = runtime.services.verifier
    assert isinstance(verifier_port, RealVerifierPort)

    verifier = verifier_port._verifier
    assert verifier.contract_tests is load_contract_tests

    # Save a contract test set and verify Verifier.contract_tests loads it cleanly
    pid = "b" * 32
    brain = BrainStore(runtime.dirs.projects / pid / "brain")
    brain.scaffold()
    test_set = ContractTestSet(
        files=(
            ContractTestFile(
                path="tests/contract/test_mod_1.py",
                content="def test_smoke() -> None:\n    assert 1 + 1 == 2\n",
            ),
        ),
        module_order=1,
    )
    save_contract_tests(brain, 1, test_set)
    loaded = verifier.contract_tests(brain, 1)
    assert loaded is not None
    assert loaded.module_order == 1
    assert len(loaded.files) == 1

    # Create a project + accepted ADR and verify PolicyGate's adr_rules loader merges it
    repo_dir = tmp_path / "repo_adr"
    repo_dir.mkdir()
    with runtime.session_factory() as session:
        session.add(
            Project(
                id=pid,
                name="ADR Test",
                target_repo_path=str(repo_dir),
                base_branch="main",
            )
        )
        session.commit()

    adr_svc = AdrService(
        session_factory=runtime.session_factory,
        brain_for=lambda p: BrainStore(runtime.dirs.projects / p / "brain"),
    )
    doc = AdrDoc(
        key="ADR-001",
        title="Forbid eval",
        status=AdrStatus.PROPOSED,
        date=datetime.now(UTC).date(),
        enforce=EnforceRules(forbidden_imports=("subprocess.call",)),
        body_markdown="Never use raw subprocess.call.",
    )
    actor = UserActor(name="tester", channel="api")
    adr_svc.create(pid, doc)
    adr_svc.accept(pid, "ADR-001", actor=actor)

    policy_gate = next(g for g in verifier.gates if isinstance(g, PolicyGate))
    merged = policy_gate.adr_rules(pid)
    assert "subprocess.call" in merged.forbidden_imports


def test_preflight_and_brain_jobs_have_real_wiring(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)

    preflight = runtime.services.preflight
    assert isinstance(preflight, RealPreflightPort)
    graph_fn = preflight._graph_for
    assert callable(graph_fn)
    assert graph_fn("c" * 32) is None

    scheduler = runtime.job_scheduler
    assert scheduler is not None
    assert scheduler._flush._llm is not None
    assert scheduler._compiler._llm is not None
