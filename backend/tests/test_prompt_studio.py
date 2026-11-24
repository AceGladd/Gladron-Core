"""Tests for Prompt Studio 0-token compiler, 1-call synthesizer, optional verifier, and preferences."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import RuntimeOverrides, build_runtime
from app.codemap.prompt_studio import (
    PromptCompileOptions,
    compile_studio_prompt,
    synthesize_master_prompt,
    verify_studio_workspace,
)
from app.core.config import Settings, ensure_data_dirs, load_settings
from app.llm.types import CompletionRequest, CompletionResponse, Usage


def _init_sample_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / ".gladron_brain").mkdir(parents=True, exist_ok=True)

    (repo / "app" / "auth.py").write_text(
        '"""Authentication helpers."""\n\n'
        "from __future__ import annotations\n\n"
        "from app.models import UserSession\n\n\n"
        "def verify_refresh_token(token: str) -> UserSession:\n"
        '    """Validate refresh token and return session."""\n'
        "    if not token.strip():\n"
        '        raise ValueError("empty token")\n'
        '    return UserSession(user_id="u1", active=True)\n',
        encoding="utf-8",
        newline="\n",
    )
    (repo / "app" / "models.py").write_text(
        '"""Domain models."""\n\n'
        "from __future__ import annotations\n\n"
        "from dataclasses import dataclass\n\n\n"
        "@dataclass(frozen=True)\n"
        "class UserSession:\n"
        "    user_id: str\n"
        "    active: bool\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "app" / "ui.ts").write_text(
        "export interface AuthState {\n"
        "  loggedIn: boolean;\n"
        "  userId: string;\n"
        "}\n\n"
        "export function formatUser(state: AuthState): string {\n"
        "  return state.loggedIn ? state.userId : 'guest';\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "docs" / "architecture.md").write_text(
        "# Auth Architecture\n\n"
        "Refresh token akisi `app/auth.py` icinde dogrulanir ve `UserSession` doner.\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / ".gladron_brain" / "Rules.md").write_text(
        "- Always enforce strict typing.\n",
        encoding="utf-8",
        newline="\n",
    )

    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def test_compile_studio_prompt_zero_token_and_non_invasive(tmp_path: Path) -> None:
    repo = tmp_path / "sample_repo"
    cache_dir = tmp_path / "cache"
    _init_sample_repo(repo)
    before_files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file())

    res = compile_studio_prompt(
        repo,
        PromptCompileOptions(
            goal="app/auth.py içine refresh token süre kontrolü ekle",
            mode="task",
            token_budget=16_000,
            include_security_checklist=True,
        ),
        cache_dir=cache_dir,
    )

    after_files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file())
    assert before_files == after_files, "Prompt Studio must not write files into target repo_root"
    assert res.economics.cache_lint_clean is True
    assert res.economics.compiled_tokens > 0
    assert "Hybrid RRF (BM25 + Git Co-Change + PPR)" in res.economics.engines_used
    assert "PageRank RepoMap" in res.economics.engines_used
    assert any(f.path == "app/auth.py" for f in res.files)
    assert "Guvenlik ve Dogrulama Kontrol Listesi" in res.zone_c

    # Architecture mode + file override (exclude)
    arch = compile_studio_prompt(
        repo,
        PromptCompileOptions(
            goal="Provide full architecture blueprint",
            mode="architecture",
            token_budget=8_000,
            file_overrides={"app/ui.ts": "exclude"},
        ),
        cache_dir=cache_dir,
    )
    ui_entry = next((f for f in arch.files if f.path == "app/ui.ts"), None)
    assert ui_entry is not None
    assert ui_entry.mode == "excluded"
    assert ui_entry.included_tokens == 0


class _FakeProvider:
    def __init__(self) -> None:
        self.calls: int = 0

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls += 1
        return CompletionResponse(
            text=f"# Master Prompt\nSynthesized for {request.model}",
            provider="gemini",
            model=request.model,
            usage=Usage(tokens_in=120, tokens_out=45),
        )


class _DummyRouter:
    async def complete(self, *_args: Any, **_kwargs: Any) -> CompletionResponse:
        return CompletionResponse(
            text="# Master Prompt\nFallback router",
            provider="antigravity_cli",
            model="gemini-4-neon-high",
            usage=Usage(tokens_in=100, tokens_out=40),
        )


@pytest.mark.asyncio
async def test_synthesize_master_prompt_single_call(tmp_path: Path) -> None:
    repo = tmp_path / "synth_repo"
    cache_dir = tmp_path / "cache"
    _init_sample_repo(repo)
    fake_provider = _FakeProvider()

    result = await synthesize_master_prompt(
        project_id="proj-1",
        repo_root=repo,
        options=PromptCompileOptions(goal="Refactor app/auth.py cleanly", mode="refactor"),
        cache_dir=cache_dir,
        llm_router=cast(Any, _DummyRouter()),
        llm_providers={"gemini": cast(Any, fake_provider)},
        provider="gemini",
        model="gemini-2.5-pro",
    )

    assert fake_provider.calls == 1
    assert result.provider == "gemini"
    assert result.model == "gemini-2.5-pro"
    assert "Master Prompt" in result.synthesized_prompt
    assert result.tokens_in == 120
    assert result.tokens_out == 45


@pytest.mark.asyncio
async def test_verify_studio_workspace_detects_stub_and_builds_fix_prompt(tmp_path: Path) -> None:
    repo = tmp_path / "verify_repo"
    _init_sample_repo(repo)

    # Introduce an empty pass body for verification testing
    (repo / "app" / "auth.py").write_text(
        "def broken_stub() -> None:\n    pass\n",
        encoding="utf-8",
        newline="\n",
    )

    res = await verify_studio_workspace(repo, include_security_scan=True)
    assert res.passed is False
    assert "app/auth.py" in res.checked_files
    assert any(f.gate == "anti_stub" for f in res.findings)
    assert res.fix_prompt_markdown is not None
    assert "Surgical Fix Prompt" in res.fix_prompt_markdown


def test_preferences_and_core_only_catalog_endpoints(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    repo_root = tmp_path / "repo"
    _init_sample_repo(repo_root)

    runtime = build_runtime(
        Settings(allowed_project_roots=[str(repo_root)]),
        dirs=ensure_data_dirs(data_dir),
        overrides=RuntimeOverrides(
            token="test-token-123456789012345678901234",
        ),
    )
    app = runtime.app
    headers = {"Authorization": "Bearer test-token-123456789012345678901234"}
    with TestClient(app, base_url="http://127.0.0.1:8420") as client:
        # 1. Default preferences are streamlined (with Google Pro quota filter & rotation on)
        r_get = client.get("/api/system/preferences", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json() == {
            "show_extra_providers": False,
            "security_gates_enabled": False,
            "advanced_workspace_enabled": False,
            "gemini_quota_only_models": True,
            "gemini_auto_rotate_quota": True,
            "gemini_embeddings_enabled": False,
        }

        # 2. Update preferences and verify persistence to settings.toml
        r_put = client.put(
            "/api/system/preferences",
            headers=headers,
            json={"security_gates_enabled": True, "show_extra_providers": True},
        )
        assert r_put.status_code == 200
        assert r_put.json()["security_gates_enabled"] is True
        assert r_put.json()["show_extra_providers"] is True
        assert r_put.json()["advanced_workspace_enabled"] is False
        persisted = load_settings(data_dir)
        assert persisted.security_gates_enabled is True
        assert persisted.show_extra_providers is True

        # 3. Core-only CLI catalog returns strictly antigravity & gemini_cli
        r_cat = client.get("/api/workers/catalog?core_only=true", headers=headers)
        assert r_cat.status_code == 200
        tool_ids = {t["tool_id"] for t in r_cat.json()["tools"]}
        assert tool_ids == {"antigravity", "gemini_cli"}

        # 4. Create project and call Prompt Studio compile endpoint
        r_proj = client.post(
            "/api/projects",
            headers=headers,
            json={"name": "demo", "repo_path": str(repo_root)},
        )
        assert r_proj.status_code in (200, 201)
        pid = r_proj.json()["id"]

        r_comp = client.post(
            f"/api/projects/{pid}/prompt-studio/compile",
            headers=headers,
            json={"goal": "app/auth.py incele", "mode": "task", "token_budget": 8000},
        )
        assert r_comp.status_code == 200
        body = r_comp.json()
        assert body["economics"]["compiled_tokens"] > 0
        assert body["economics"]["cache_lint_clean"] is True


def _seed_task_loop_env(tmp_path: Path) -> tuple[Path, Any, Any, str]:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.base import Base
    from app.db.models_core import Project
    from app.memory.brain_store import BrainStore

    repo = tmp_path / "loop_repo"
    _init_sample_repo(repo)
    db_path = tmp_path / "loop.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    pid = "proj_2stage"
    with sf() as session:
        session.add(
            Project(
                id=pid,
                name="demo",
                target_repo_path=str(repo),
                settings_json={
                    "llm": {
                        "routes": {
                            "chat": {
                                "provider": "antigravity_cli",
                                "model": "gemini-4-neon-medium",
                            }
                        }
                    }
                },
            )
        )
        session.commit()
    brain = BrainStore(tmp_path / "brain" / pid)
    brain.scaffold()
    return repo, sf, brain, pid


@pytest.mark.asyncio
async def test_task_loop_two_stage_fast_mode_skips_verification_and_t4_downgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.preflight import PreflightResult
    from app.core.task_loop import AutonomousTaskLoop
    from app.memory.context_builder import BatchCompactionPolicy

    repo, sf, brain, pid = _seed_task_loop_env(tmp_path)
    monkeypatch.setattr(
        "app.core.task_loop.run_preflight_check",
        lambda **_kw: PreflightResult(ok=True, checks=[]),
    )

    class _FakeTwoStageRouter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def complete(
            self,
            project_id: str,
            purpose: str,
            messages: Any,
            **kwargs: Any,
        ) -> CompletionResponse:
            self.calls.append(
                {
                    "project_id": project_id,
                    "purpose": purpose,
                    "messages": messages,
                    "kwargs": kwargs,
                }
            )
            if purpose == "diagnose":
                return CompletionResponse(
                    text="Surgical prompt: update app/auth.py cleanly.",
                    usage=Usage(tokens_in=40, tokens_out=20),
                    model="gemini-4-neon-xhigh",
                    provider="antigravity_cli",
                )
            # Deliberately write a syntax error to prove verification gates do NOT run in 2-model mode
            (repo / "app" / "auth.py").write_text(
                "def broken_fast_edit(:\n",
                encoding="utf-8",
                newline="\n",
            )
            return CompletionResponse(
                text=(
                    "Updated app/auth.py in one shot. "
                    + " ".join(["Extra verbose commentary that must be capped."] * 12)
                ),
                usage=Usage(tokens_in=80, tokens_out=25),
                model="gemini-4-neon-high",
                provider="antigravity_cli",
            )

    router = _FakeTwoStageRouter()
    loop = AutonomousTaskLoop(
        router=cast(Any, router),
        brain_for=lambda _pid: brain,
        session_factory=sf,
        security_gates_enabled_fn=lambda: False,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="app/auth.py dosyasindaki hatayi duzelt",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )

    assert len(router.calls) == 2
    assert router.calls[0]["purpose"] == "diagnose"
    assert router.calls[0]["kwargs"].get("execution_mode") == "plan"
    assert router.calls[1]["purpose"] == "chat"
    assert router.calls[1]["kwargs"].get("execution_mode") == "accept-edits"
    coder_payload = "\n".join(m.content for m in router.calls[1]["messages"])
    assert "Surgical prompt: update app/auth.py cleanly." in coder_payload
    assert "app/auth.py dosyasindaki hatayi duzelt" not in coder_payload
    assert "at most 200 characters" in coder_payload
    assert "do NOT run test suites" in coder_payload
    assert res.status == "verified_passed"
    assert res.attempts == 1
    assert res.max_attempts == 1
    assert res.gate_results == []
    assert "app/auth.py" in res.files_changed
    assert len(res.assistant_summary) <= 200
    assert res.assistant_summary.startswith("Updated app/auth.py in one shot.")


@pytest.mark.asyncio
async def test_task_loop_security_gates_enabled_runs_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.preflight import PreflightResult
    from app.core.task_loop import AutonomousTaskLoop
    from app.memory.context_builder import BatchCompactionPolicy

    repo, sf, brain, pid = _seed_task_loop_env(tmp_path)
    monkeypatch.setattr(
        "app.core.task_loop.run_preflight_check",
        lambda **_kw: PreflightResult(ok=True, checks=[]),
    )

    class _FakeBrokenRouter:
        async def complete(
            self,
            project_id: str,
            purpose: str,
            messages: Any,
            **kwargs: Any,
        ) -> CompletionResponse:
            _ = (project_id, purpose, messages, kwargs)
            (repo / "app" / "auth.py").write_text(
                "def broken_syntax(:\n",
                encoding="utf-8",
                newline="\n",
            )
            return CompletionResponse(
                text="Edited app/auth.py",
                usage=Usage(tokens_in=50, tokens_out=15),
                model="gemini-4-neon-medium",
                provider="antigravity_cli",
            )

    loop = AutonomousTaskLoop(
        router=cast(Any, _FakeBrokenRouter()),
        brain_for=lambda _pid: brain,
        session_factory=sf,
        security_gates_enabled_fn=lambda: True,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Edit app/auth.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
        require_retry_approval=True,
    )

    assert res.status == "halted_awaiting_retry_approval"
    assert len(res.gate_results) >= 1


@pytest.mark.asyncio
async def test_deep_analyzer_empty_repo_skips_llm_synthesis(tmp_path: Path) -> None:
    from unittest.mock import create_autospec

    from app.core.deep_analyzer import AnalysisMapBuilder, DeepAnalyzer
    from app.core.workspace import inspect_folder
    from app.memory.brain_store import BrainStore

    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    brain = BrainStore(tmp_path / "empty_brain")
    brain.scaffold()

    class _ExplodingRouter:
        async def complete_structured(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("LLM synthesis must not be called on empty repos")

    map_manager = create_autospec(AnalysisMapBuilder, instance=True)
    analyzer = DeepAnalyzer(
        map_manager=map_manager,
        brain_for=lambda _pid: brain,
        codemap_registry=None,
        llm_router=cast(Any, _ExplodingRouter()),
    )
    insp = inspect_folder(empty_repo)
    res = await analyzer._synthesize_brain_with_llm(
        project_id="empty_pid",
        repo=empty_repo,
        inspection=insp,
        repomap_text="",
        stack_inventory="",
        top_modules=[],
        verify_cmds=[],
    )
    assert res is None


@pytest.mark.asyncio
async def test_task_loop_english_structured_prompt_skips_stage1_zero_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.preflight import PreflightResult
    from app.core.task_loop import AutonomousTaskLoop
    from app.memory.context_builder import BatchCompactionPolicy

    repo, sf, brain, pid = _seed_task_loop_env(tmp_path)
    monkeypatch.setattr(
        "app.core.task_loop.run_preflight_check",
        lambda **_kw: PreflightResult(ok=True, checks=[]),
    )

    class _RecordingRouter:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def complete(
            self,
            project_id: str,
            purpose: str,
            messages: Any,
            **kwargs: Any,
        ) -> CompletionResponse:
            _ = (project_id, messages, kwargs)
            self.calls.append(purpose)
            (repo / "app" / "auth.py").write_text(
                "def ok() -> bool:\n    return True\n",
                encoding="utf-8",
                newline="\n",
            )
            return CompletionResponse(
                text="Updated app/auth.py.",
                usage=Usage(tokens_in=60, tokens_out=15),
                model="gemini-4-neon-high",
                provider="antigravity_cli",
            )

    router = _RecordingRouter()
    loop = AutonomousTaskLoop(
        router=cast(Any, router),
        brain_for=lambda _pid: brain,
        session_factory=sf,
        security_gates_enabled_fn=lambda: False,
    )
    english_prompt = (
        "You are a Senior Engineer. Implement the following changes:\n"
        "1. Update `app/auth.py` to return True cleanly.\n"
        "2. Keep all interfaces unchanged."
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt=english_prompt,
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )

    assert router.calls == ["chat"]
    t1_stage = next(s for s in res.stage_telemetry if s.stage == "T1")
    assert t1_stage.action == "pass_through_local"
    assert res.status == "verified_passed"


@pytest.mark.asyncio
async def test_task_loop_non_git_workspace_tracks_changes_and_preserves_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.core.deep_analyzer import REPO_MAP_FILE
    from app.core.preflight import PreflightResult
    from app.core.task_loop import AutonomousTaskLoop
    from app.db.base import Base
    from app.db.models_core import Project
    from app.memory.brain_store import BrainStore
    from app.memory.context_builder import BatchCompactionPolicy

    non_git_repo = tmp_path / "non_git_empty"
    non_git_repo.mkdir()
    engine = create_engine(f"sqlite:///{tmp_path / 'nongit.db'}")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine)
    pid = "proj_nongit"
    with sf() as session:
        session.add(
            Project(
                id=pid,
                name="nongit",
                target_repo_path=str(non_git_repo),
                settings_json={
                    "llm": {
                        "routes": {
                            "chat": {
                                "provider": "antigravity_cli",
                                "model": "gemini-4-neon-high",
                            }
                        }
                    }
                },
            )
        )
        session.commit()
    brain = BrainStore(tmp_path / "nongit_brain")
    brain.scaffold()
    monkeypatch.setattr(
        "app.core.task_loop.run_preflight_check",
        lambda **_kw: PreflightResult(ok=True, checks=[]),
    )

    class _NonGitRouter:
        def __init__(self) -> None:
            self.turn = 0

        async def complete(
            self,
            project_id: str,
            purpose: str,
            messages: Any,
            **kwargs: Any,
        ) -> CompletionResponse:
            _ = (project_id, purpose, messages, kwargs)
            self.turn += 1
            (non_git_repo / "app.py").write_text(
                f"def greet() -> str:\n    return 'v{self.turn}'\n",
                encoding="utf-8",
                newline="\n",
            )
            return CompletionResponse(
                text=f"Updated app.py v{self.turn}.",
                usage=Usage(tokens_in=50, tokens_out=10),
                model="gemini-4-neon-high",
                provider="antigravity_cli",
            )

    loop = AutonomousTaskLoop(
        router=cast(Any, _NonGitRouter()),
        brain_for=lambda _pid: brain,
        session_factory=sf,
        security_gates_enabled_fn=lambda: False,
    )
    structured = "1. Create `app.py` with greet().\n2. Return a string."
    res1 = await loop.execute(
        project_id=pid,
        repo_root=non_git_repo,
        user_prompt=structured,
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )
    assert res1.files_changed == ["app.py"]
    assert res1.brain_updated is True
    assert brain.exists(REPO_MAP_FILE)
    assert "app.py" in brain.read_text(REPO_MAP_FILE)

    res2 = await loop.execute(
        project_id=pid,
        repo_root=non_git_repo,
        user_prompt="1. Edit `app.py` to return v2.\n2. Keep signature.",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )
    res3 = await loop.execute(
        project_id=pid,
        repo_root=non_git_repo,
        user_prompt="1. Edit `app.py` to return v3.\n2. Keep signature.",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )
    assert res2.files_changed == ["app.py"]
    assert res3.zone_a_sha256 == res2.zone_a_sha256


def test_prior_history_compacts_giant_user_prompts_deterministically() -> None:
    from app.api.chats import _compact_historical_user_turn

    short = "Short user prompt."
    assert _compact_historical_user_turn(short) == short

    giant = (
        "Audit `assets/js/core.js` and `assets/css/styles.css` carefully. "
        + ("Detailed requirement specification block. " * 600)
    )
    c1 = _compact_historical_user_turn(giant)
    c2 = _compact_historical_user_turn(giant)
    assert c1 == c2
    assert len(c1) <= 800
    assert "assets/js/core.js" in c1
    assert "[earlier prompt compacted]" in c1
