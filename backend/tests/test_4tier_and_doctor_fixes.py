"""Deterministic tests for 4-Tier Model Architecture, Global/Project Inheritance, and Doctor Fixes."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.llm import build_llm_router
from app.bootstrap import _build_doctor_engine
from app.codemap.freshness import trusted_map_dir
from app.core.auth import TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.dual_gear import classify_4_tier, select_execution_gear
from app.core.task_loop import AutonomousTaskLoop, TaskStageEvent
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CodeMapState
from app.db.session import make_engine, make_session_factory, session_scope
from app.doctor.checks_tools import (
    ToolDeps,
    check_tools_gitleaks,
    check_tools_sbom,
    check_tools_sca,
    check_tools_semgrep,
)
from app.doctor.engine import CheckStatus, DoctorContext, ToolOutput, apply_fixes
from app.llm.factory import load_routes_from_db
from app.llm.model_sync import (
    ModelTiersProfile,
    TierModelSlot,
    global_model_tiers_path,
    save_global_model_tiers,
)
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, RouterSettings
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMMessage,
    LLMQuotaExhausted,
    ModelInfo,
    Purpose,
    Usage,
)
from app.memory.brain_store import make_brain_for
from app.memory.context_builder import BatchCompactionPolicy
from app.techintel.tech_lock import TechLock


class _StubProvider:
    def __init__(self, name: str, *, error: Exception | None = None) -> None:
        self.name = name
        self._error = error
        self.calls: list[CompletionRequest] = []

    def is_available(self) -> bool:
        return True

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(id="gemini-4-neon-high", provider=self.name),
            ModelInfo(id="gemini-4-neon-medium", provider=self.name),
            ModelInfo(id="claude-sonnet-5-5-medium", provider=self.name),
            ModelInfo(id="gemini-3.8-flash-medium", provider=self.name),
            ModelInfo(id="gpt-5-high", provider=self.name),
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if self._error is not None:
            raise self._error
        return CompletionResponse(
            text="done",
            usage=Usage(tokens_in=100, tokens_out=40, tokens_cache_read=400),
            model=request.model,
            provider=self.name,
        )


@pytest.fixture
def db_session_factory() -> sessionmaker[Session]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


def test_global_4tier_api_and_project_inheritance_and_overrides(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    pid = "a" * 32
    with session_scope(db_session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="demo",
                target_repo_path=str(tmp_path / "repo"),
                base_branch="main",
                settings_json={},
            )
        )

    agy = _StubProvider("antigravity_cli")
    openai = _StubProvider("openai")
    providers = {"antigravity_cli": agy, "openai": openai}
    registry = ModelRegistry(
        cache_path=tmp_path / "models.json",
        providers=providers,
        overrides_path=tmp_path / "none.toml",
    )
    registry.register_custom_model(ModelInfo(id="gpt-5-high", provider="openai"))
    registry.register_custom_model(ModelInfo(id="gemini-4-neon-high", provider="antigravity_cli"))
    registry.register_custom_model(ModelInfo(id="gemini-4-neon-medium", provider="antigravity_cli"))
    registry.register_custom_model(ModelInfo(id="claude-sonnet-5-5-medium", provider="antigravity_cli"))
    registry.register_custom_model(ModelInfo(id="gemini-3.8-flash-medium", provider="antigravity_cli"))

    router = LLMRouter(
        providers=providers,
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda pid: load_routes_from_db(db_session_factory, pid, data_root=tmp_path),
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None, local_only=False, worker_family=None, max_retries=0
        ),
    )
    auth = TokenAuth()
    app = FastAPI()
    app.include_router(
        build_llm_router(
            token_auth=auth,
            registry=registry,
            router=router,
            providers=providers,
            session_factory=db_session_factory,
            data_root=tmp_path,
        )
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {auth.token}"}

    # 1. Persist Global 4-Tier Profile
    global_payload = {
        "tier1_architect": {"provider": "antigravity_cli", "model": "gemini-4-neon-high"},
        "tier2_coder": {"provider": "antigravity_cli", "model": "gemini-4-neon-medium"},
        "tier3_reviewer": {"provider": "antigravity_cli", "model": "claude-sonnet-5-5-medium"},
        "tier4_fast": {"provider": "antigravity_cli", "model": "gemini-3.8-flash-medium"},
    }
    put_g = client.put("/api/llm/tiers/global", json=global_payload, headers=headers)
    assert put_g.status_code == 200
    assert global_model_tiers_path(tmp_path).is_file()

    # 2. Project defaults to use_global_models=True -> inherits all 4 tiers from Global
    get_p = client.get(f"/api/projects/{pid}/llm/tiers", headers=headers)
    assert get_p.status_code == 200
    body = get_p.json()
    assert body["use_global_models"] is True
    assert body["effective"]["tier1_architect"]["model"] == "gemini-4-neon-high"
    assert len(body["inherited_tiers"]) == 4

    # 3. Disable use_global_models with partial override for tier1 only -> T2/T3/T4 inherit Global
    put_p = client.put(
        f"/api/projects/{pid}/llm/tiers",
        json={
            "use_global_models": False,
            "tiers": {
                "tier1_architect": {"provider": "openai", "model": "gpt-5-high"},
            },
        },
        headers=headers,
    )
    assert put_p.status_code == 200
    p_data = put_p.json()
    assert p_data["use_global_models"] is False
    assert p_data["effective"]["tier1_architect"]["provider"] == "openai"
    assert p_data["effective"]["tier1_architect"]["model"] == "gpt-5-high"
    assert p_data["effective"]["tier2_coder"]["model"] == "gemini-4-neon-medium"
    assert set(p_data["inherited_tiers"]) == {"tier2_coder", "tier3_reviewer", "tier4_fast"}

    # Verify load_routes_from_db honors the partial override + global inheritance with zero fallback
    routes = load_routes_from_db(db_session_factory, pid, data_root=tmp_path)
    assert routes["inception"].provider == "openai"
    assert routes["inception"].model == "gpt-5-high"
    assert routes["chat"].model == "gemini-4-neon-medium"
    assert routes["audit"].model == "claude-sonnet-5-5-medium"
    assert routes["preflight"].model == "gemini-3.8-flash-medium"
    for r in routes.values():
        assert r.fallback_provider is None
        assert r.fallback_model is None

    # 4. Legacy project with stale llm.routes and no use_global_models key still inherits global tiers
    legacy_pid = "e" * 32
    with session_scope(db_session_factory) as session:
        session.add(
            Project(
                id=legacy_pid,
                name="legacy-demo",
                target_repo_path=str(tmp_path),
                base_branch="main",
                settings_json={
                    "llm": {
                        "routes": {
                            "diagnose": {
                                "provider": "antigravity_cli",
                                "model": "claude-opus-5-5-high",
                            },
                            "chat": {
                                "provider": "antigravity_cli",
                                "model": "gemini-4-neon-medium",
                            },
                        }
                    }
                },
            )
        )
    legacy_routes = load_routes_from_db(db_session_factory, legacy_pid, data_root=tmp_path)
    assert legacy_routes["diagnose"].model == "gemini-4-neon-high"
    assert legacy_routes["chat"].model == "gemini-4-neon-medium"


@pytest.mark.asyncio
async def test_4tier_zero_silent_fallback_halts_explicitly(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    save_global_model_tiers(
        tmp_path,
        ModelTiersProfile(
            tier1_architect=TierModelSlot(provider="openai", model="gpt-5-high"),
            tier2_coder=TierModelSlot(provider="antigravity_cli", model="gemini-4-neon-medium"),
            tier3_reviewer=TierModelSlot(provider="antigravity_cli", model="claude-sonnet-5-5-medium"),
            tier4_fast=TierModelSlot(provider="antigravity_cli", model="gemini-3.8-flash-medium"),
        ),
    )
    with session_scope(db_session_factory) as session:
        session.add(
            Project(
                id="p1",
                name="demo",
                target_repo_path=str(tmp_path),
                base_branch="main",
                settings_json={"use_global_models": True},
            )
        )

    failing = _StubProvider("antigravity_cli", error=LLMQuotaExhausted("quota hit"))
    other = _StubProvider("openai")
    registry = ModelRegistry(
        cache_path=tmp_path / "models.json",
        providers={"antigravity_cli": failing, "openai": other},
        overrides_path=tmp_path / "none.toml",
    )
    router = LLMRouter(
        providers={"antigravity_cli": failing, "openai": other},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda pid: load_routes_from_db(db_session_factory, pid, data_root=tmp_path),
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None, local_only=False, worker_family=None, max_retries=0
        ),
    )

    with pytest.raises(LLMQuotaExhausted):
        await router.complete("p1", "chat", [LLMMessage(role="user", content="hi")])

    assert len(failing.calls) == 1
    assert other.calls == []


def test_4tier_complexity_classification() -> None:
    assert (
        classify_4_tier(
            prompt="Refactor authentication architecture and database schema",
            entropy=0.75,
            file_count=5,
        )
        == "tier1_architect"
    )
    assert (
        classify_4_tier(
            prompt="Add pagination support to list endpoint",
            entropy=0.45,
            file_count=2,
        )
        == "tier2_coder"
    )
    assert (
        classify_4_tier(
            prompt="Fix typo in button label",
            entropy=0.15,
            file_count=1,
        )
        == "tier4_fast"
    )
    assert (
        classify_4_tier(
            prompt="Refactor authentication architecture",
            entropy=0.70,
            file_count=5,
            attempt=2,
            failed_gate="stage_1_lint:ruff",
        )
        == "tier4_fast"
    )

    decision = select_execution_gear(
        prompt="Redesign authentication schema across modules",
        target_files=["a.py", "b.py", "c.py", "d.py"],
        attempt=1,
    )
    assert decision.active_tier == "tier1_architect"


@pytest.mark.asyncio
async def test_task_loop_emits_live_active_tier_stage_events(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "ui.py").write_text("LABEL = 'old'\n", encoding="utf-8")

    save_global_model_tiers(
        tmp_path,
        ModelTiersProfile(
            tier1_architect=TierModelSlot(provider="antigravity_cli", model="gemini-4-neon-high"),
            tier2_coder=TierModelSlot(provider="antigravity_cli", model="gemini-4-neon-medium"),
            tier3_reviewer=TierModelSlot(provider="antigravity_cli", model="claude-sonnet-5-5-medium"),
            tier4_fast=TierModelSlot(provider="antigravity_cli", model="gemini-3.8-flash-medium"),
        ),
    )
    pid = "c" * 32
    with session_scope(db_session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="demo",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json={
                    "use_global_models": True,
                    "llm": {
                        "routes": {
                            "chat": {"provider": "antigravity_cli", "model": "gemini-4-neon-medium"}
                        }
                    },
                },
            )
        )

    class _FakeRouter:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _StubProvider("antigravity_cli")}
            self.purposes: list[Purpose] = []

        async def complete(
            self,
            project_id: str,
            purpose: Purpose,
            messages: Sequence[LLMMessage],
            *,
            max_tokens: int = 1000,
            timeout_s: float = 60.0,
            cwd: Path | None = None,
            execution_mode: Literal["plan", "accept-edits"] = "plan",
            conversation_id: str | None = None,
            mode: str = "update",
            task_id: str | None = None,
        ) -> CompletionResponse:
            _ = (
                project_id,
                messages,
                max_tokens,
                timeout_s,
                cwd,
                execution_mode,
                conversation_id,
                mode,
                task_id,
            )
            self.purposes.append(purpose)
            return CompletionResponse(
                text="Updated cleanly.",
                usage=Usage(tokens_in=50, tokens_out=20),
                model="gemini-3.8-flash-medium",
                provider="antigravity_cli",
            )

    fake_router = _FakeRouter()
    events: list[TaskStageEvent] = []
    loop = AutonomousTaskLoop(
        router=fake_router,
        brain_for=make_brain_for(tmp_path / "projects"),
        session_factory=db_session_factory,
        data_root=tmp_path,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Fix typo in ui.py",
        history=(),
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
        on_stage=lambda ev: events.append(ev),
    )

    dispatch_events = [e for e in events if e.stage == "dispatching_worker"]
    assert len(dispatch_events) == 1
    detail = dispatch_events[0].detail
    assert detail["active_tier"] == "tier4_fast"
    assert detail["active_provider"] == "antigravity_cli"
    assert detail["active_model"] == "gemini-3.8-flash-medium"
    assert detail["runner_kind"] == "CLI"
    assert res.active_tier == "tier4_fast"
    assert "tier4_fast" in res.tiers_used


def _init_git_repo(repo_path: Path) -> str:
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_path), "config", "user.name", "Tester"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_path), "config", "user.email", "t@example.com"],
        check=True,
        capture_output=True,
    )
    (repo_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_path), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_path), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )
    out = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def test_doctor_brain_health_codemap_freshness_and_multi_repo_leak_fix(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    dirs = ensure_data_dirs(tmp_path / "data")
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    sha1 = _init_git_repo(repo1)
    sha2 = _init_git_repo(repo2)
    pid1 = "1" * 32
    pid2 = "2" * 32

    with session_scope(db_session_factory) as session:
        session.add(
            Project(
                id=pid1,
                name="Proj 1",
                target_repo_path=str(repo1),
                base_branch="main",
                settings_json={},
            )
        )
        session.add(
            Project(
                id=pid2,
                name="Proj 2",
                target_repo_path=str(repo2),
                base_branch="main",
                settings_json={},
            )
        )
        session.add(
            CodeMapState(
                project_id=pid1,
                provider="builtin",
                commit_sha=sha1,
                status="OK",
                stats_json={"node_count": 12, "edge_count": 20},
                built_at=datetime.now(UTC),
            )
        )
        session.add(
            CodeMapState(
                project_id=pid2,
                provider="builtin",
                commit_sha=sha2,
                status="DEGRADED",
                stats_json={"node_count": 5, "edge_count": 4},
                built_at=datetime.now(UTC),
            )
        )

    # Scaffold real runtime brains at dirs.projects / <pid> / "brain"
    bf = make_brain_for(dirs.projects)
    bf(pid1).scaffold()
    bf(pid2).scaffold()

    # Write graph.json into trusted_map_dir for both projects
    for pid, sha in ((pid1, sha1), (pid2, sha2)):
        mdir = trusted_map_dir(dirs, pid, sha)
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / "graph.json").write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")

    ctx = DoctorContext(
        settings=Settings(),
        dirs=dirs,
        repo_root=tmp_path,
        tech_lock_path=tmp_path / "missing-lock.json",
        session_factory=db_session_factory,
        project_ids=lambda: [pid1, pid2],
    )
    engine = _build_doctor_engine(ctx)

    # 1. Brain health should be OK (reads real projects/<pid>/brain)
    brain_rep = engine.run(ctx, only=["brain.health"])
    assert brain_rep.results[0].status == CheckStatus.OK

    # 2. CodeMap freshness should be OK (reads SQLite CodeMapState + trusted_map_dir/graph.json)
    cm_rep = engine.run(ctx, only=["codemap.freshness"])
    assert cm_rep.results[0].status == CheckStatus.OK

    # 3. Leak protection initially WARN, and Fix Safe Issues repairs BOTH repos at once
    leak_rep = engine.run(ctx, only=["leak.protection"])
    assert leak_rep.results[0].status == CheckStatus.WARN
    assert leak_rep.results[0].fix is not None
    assert leak_rep.results[0].fix.reversible is True

    outcomes = apply_fixes(leak_rep, confirm=lambda _res: True)
    assert len(outcomes) == 1
    assert outcomes[0].applied is True

    for rp in (repo1, repo2):
        excl = (rp / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert ".gladron/" in excl
        assert "graphify-out/" in excl

    leak_after = engine.run(ctx, only=["leak.protection"])
    assert leak_after.results[0].status == CheckStatus.OK


def test_doctor_optional_security_tools_mark_optional_external_tool(tmp_path: Path) -> None:
    dirs = ensure_data_dirs(tmp_path / "data")

    def _missing_runner(_args: Sequence[str], _to: float) -> ToolOutput:
        return ToolOutput(127, "", "not found", False)

    ctx = DoctorContext(
        settings=Settings(),
        dirs=dirs,
        repo_root=tmp_path,
        tech_lock_path=tmp_path / "missing-lock.json",
        session_factory=None,
        project_ids=lambda: (),
        run_tool=_missing_runner,
    )
    lock = TechLock.model_validate(
        {
            "schema": 1,
            "generated_at": "2026-11-01T00:00:00Z",
            "policy_sha256": "abc",
            "components": [
                {
                    "id": "cyclonedx-py",
                    "kind": "tool",
                    "pinned": "1.0.0",
                    "pinned_released_at": "2026-10-01T00:00:00Z",
                    "latest_stable": "1.0.0",
                    "latest_released_at": "2026-10-01T00:00:00Z",
                    "status": "CURRENT",
                    "eol_date": None,
                    "vulns": [],
                    "license": "Apache-2.0",
                    "windows": {"binary_artifact": True, "native_build_required": False},
                    "rejected_newer": [],
                    "sources": [],
                    "decision": "pinned",
                    "adr": None,
                }
            ],
        }
    )
    deps = ToolDeps(tech_lock_loader=lambda: lock, npm_dir=None)

    for fn in (check_tools_semgrep, check_tools_gitleaks, check_tools_sca, check_tools_sbom):
        res = fn(ctx, deps)
        assert "(optional external tool)" in res.cause
