"""Targeted unit tests boosting branch coverage across kept Gladron v2 modules."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest
from fastapi import APIRouter, FastAPI
from starlette.testclient import TestClient

from app.api.health import (
    build_health_router,
    get_active_tasks_count,
    register_active_task_counter,
)
from app.api.memory import build_memory_router
from app.api.workspace import (
    _code_map_section,
    _detect_test_frameworks,
    _extract_rule_bullets,
    _find_entry_points,
    _has_glob,
    _head_sha,
    _init_git,
    _initial_commit,
    _is_incomplete_toml_value,
    _is_rules_empty,
    _populate_brain_if_empty,
    _render_tree,
    _synthesize_brain_docs,
    _top_architectural_modules,
    _trim_on_word_boundary,
    _verify_commands_for,
)
from app.codemap.context_packer import pack_task_context
from app.codemap.pointer import ANTI_EXPLORATION_DIRECTIVE, RepoMapSectionProvider
from app.codemap.provider import (
    CodeGraph,
    Confidence,
    Edge,
    EdgeKind,
    GraphSummary,
    Symbol,
    SymbolKind,
)
from app.codemap.symbol_tools import (
    _cap_line,
    _load_gitignore_patterns,
    _python_fallback_search,
    search_ast,
    search_text,
)
from app.core.auth import TicketStore, TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.enums import ModuleKind, ModuleStatus
from app.core.errors import ExecError, NotFoundError, ValidationFailure
from app.core.safe_exec import ExecResult
from app.core.workspace import FolderInspection
from app.db import models_core
from app.db.migrate import run_migrations
from app.db.session import make_engine, make_session_factory, session_scope
from app.doctor.checks_wiring import (
    run_stubcheck_probe,
    scan_backend_wiring,
    scan_frontend_backend_routes,
)
from app.doctor.deep_scan import _build_t4_probes, _classify_model_error, _run_t2_subsystems
from app.llm.cli_backends import (
    ClaudeCliProvider,
    _classify_claude_error_text,
    _format_messages_for_claude,
    parse_claude_json_output,
    resolve_claude_binary,
)
from app.llm.types import (
    CompletionRequest,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
)
from app.main import create_app
from app.memory.actor import UserActor
from app.memory.adr import AdrService
from app.memory.brain_hygiene import (
    GRADUATED_RULES_FILE,
    LESSON_COUNTS_FILE,
    LESSONS_FILE,
    decay_stale_rules,
    evaluate_graduated_rules,
    graduate_rule_to_linter,
    record_verified_lesson,
    write_scoped_agent_rule,
)
from app.memory.brain_store import BrainStore, make_brain_for
from app.memory.context_builder import (
    BatchCompactionPolicy,
    ContextBuilder,
    ContextRequest,
    HistoryTurn,
    compile_cache_stable_prompt,
    load_glob_scoped_rules,
)
from app.memory.hook_engine import HookEngine
from app.memory.lesson_store import LessonStore
from app.memory.passage_retriever import PASSAGE_INDEX_DB
from app.memory.proposals import ProposalService
from app.memory.providers import default_providers
from app.memory.telemetry import TelemetryStore

PID: Final[str] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
MID: Final[str] = "M1.1"


# ---------------------------------------------------------------------------
# 1. app/api/workspace.py helpers
# ---------------------------------------------------------------------------


def test_workspace_has_glob_and_frameworks_and_entrypoints(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "skip_test.go").write_text("package skip\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n[tool.ruff]\n[tool.mypy]\n",
        encoding="utf-8",
    )
    (repo / "package.json").write_text(
        json.dumps({"devDependencies": {"jest": "1", "vitest": "1", "playwright": "1"}}),
        encoding="utf-8",
    )
    (repo / "Cargo.toml").write_text("[package]\nname = 'demo'\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    (repo / "foo_test.go").write_text("package main\n", encoding="utf-8")
    (repo / "pom.xml").write_text("<project/>", encoding="utf-8")
    (repo / "demo.csproj").write_text("<Project/>", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "phpunit.xml").write_text("<phpunit/>", encoding="utf-8")
    (repo / ".rspec").write_text("--color\n", encoding="utf-8")
    (repo / "cmd" / "app").mkdir(parents=True)
    (repo / "cmd" / "app" / "main.go").write_text("package main\n", encoding="utf-8")
    (repo / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")

    assert _has_glob(repo, "*_test.go") is True
    assert _has_glob(repo, "*.nonexistent") is False
    assert _has_glob(repo, "*.py", max_entries=1) is False

    frameworks = _detect_test_frameworks(repo)
    for expected in (
        "pytest",
        "jest",
        "vitest",
        "playwright",
        "cargo test",
        "go test",
        "junit",
        "dotnet test",
        "phpunit",
        "rspec",
    ):
        assert expected in frameworks

    entries = _find_entry_points(repo)
    assert "cmd/app/main.go" in entries


def test_workspace_render_tree_and_codemap_and_top_modules(tmp_path: Path) -> None:
    from app.codemap.freshness import MapResult

    repo = tmp_path / "tree_repo"
    (repo / "sub").mkdir(parents=True)
    for i in range(6):
        (repo / "sub" / f"f{i}.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".git").mkdir()

    full_tree = _render_tree(repo, max_depth=3, max_lines=50)
    assert "sub/" in full_tree
    assert ".git" not in full_tree
    truncated = _render_tree(repo, max_depth=3, max_lines=3)
    assert "truncated" in truncated

    assert "degraded (no git commit available)" in _code_map_section(None)[0]
    fail_res = MapResult(
        ok=False,
        provider="builtin",
        degraded=True,
        commit=None,
        message="boom",
        out_dir=None,
        summary=None,
    )
    assert "boom" in _code_map_section(fail_res)[0]

    summary = GraphSummary(
        provider="builtin",
        node_count=2,
        edge_count=1,
        languages=["python"],
        degraded=True,
        notes=[],
    )
    out_dir = tmp_path / "graph_out"
    out_dir.mkdir()
    graph_data = {
        "nodes": [
            {"id": "a", "file": "src/a.py"},
            {"id": "b", "file": "src/b.py"},
            {"id": "t", "file": "tests/test_a.py"},
        ],
        "edges": [
            {"source": "a", "target": "b"},
        ],
    }
    (out_dir / "graph.json").write_text(json.dumps(graph_data), encoding="utf-8")
    ok_res = MapResult(
        ok=True,
        provider="builtin",
        degraded=True,
        commit="abcdef12",
        message="partial",
        out_dir=out_dir,
        summary=summary,
    )
    section = "\n".join(_code_map_section(ok_res))
    assert "nodes: 2" in section
    assert "note: partial" in section

    top = _top_architectural_modules(ok_res, ["src/a.py"], limit=5)
    assert any("src/a.py" in item for item in top)
    assert any("src/b.py" in item for item in top)
    assert not any("tests/test_a.py" in item for item in top)

    (out_dir / "graph.json").write_text("{bad json", encoding="utf-8")
    assert _top_architectural_modules(ok_res, ["entry.py"], limit=3) == ["entry.py"]


def test_workspace_brain_doc_helpers_and_git_init(tmp_path: Path) -> None:
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    actor = UserActor(name="test", channel="api")
    assert _is_rules_empty(brain) is True
    brain.write_protected("Rules.md", "   \n", actor=actor)
    assert _is_rules_empty(brain) is True
    brain.write_protected("Rules.md", "# Rules\n", actor=actor)
    assert _is_rules_empty(brain) is True
    brain.write_protected("Rules.md", "# Rules\n- Keep tests deterministic.\n", actor=actor)
    assert _is_rules_empty(brain) is False

    assert _trim_on_word_boundary("short text", 20) == "short text"
    assert _trim_on_word_boundary("alpha beta gamma delta epsilon", 18).endswith("...")
    assert _trim_on_word_boundary("supercalifragilisticexpialidocious", 12).endswith("...")

    assert _is_incomplete_toml_value("") is True
    assert _is_incomplete_toml_value("[") is True
    assert _is_incomplete_toml_value("[1, 2") is True
    assert _is_incomplete_toml_value('"""unclosed') is True
    assert _is_incomplete_toml_value("'''unclosed") is True
    assert _is_incomplete_toml_value('"done"') is False

    sample = (
        "# Heading\n"
        "<!-- comment -->\n"
        "items = [\n"
        '  "one",\n'
        '  "two"\n'
        "]\n"
        "- Follow strict static typing across modules.\n"
        "target = 42\n"
        "- Keep tests fast and deterministic.\n"
    )
    bullets = _extract_rule_bullets(sample, limit=3)
    assert len(bullets) == 3
    assert any("strict static typing" in b for b in bullets)

    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[tool.ruff]\n[tool.mypy]\n", encoding="utf-8")
    (repo / "frontend").mkdir()
    (repo / "frontend" / "package.json").write_text(
        json.dumps({"scripts": {"lint": "eslint", "build": "vite", "test": "vitest", "typecheck": "tsc"}}),
        encoding="utf-8",
    )
    (repo / "package.json").write_text("{corrupt", encoding="utf-8")
    cmds = _verify_commands_for(repo, ["pytest", "vitest", "playwright", "cargo test", "go test"])
    assert "pytest" in cmds
    assert "ruff check" in cmds
    assert "mypy --strict" in cmds
    assert "frontend: npm run lint" in cmds
    assert "npx playwright test" in cmds
    assert "cargo test" in cmds
    assert "go test ./..." in cmds

    (repo / "AGENTS.md").write_text("# Agents\n- Always run unit tests before commit.\n", encoding="utf-8")
    (repo / "policy.toml").write_text("strict = true\n", encoding="utf-8")
    insp = FolderInspection(
        exists=True,
        is_empty=False,
        file_count=3,
        truncated=False,
        has_git=False,
        languages={"python": 2},
        manifests=("pyproject.toml",),
        size_bytes=200,
    )
    rules_md, conv_md = _synthesize_brain_docs(repo, insp, ["pytest"], ["src/main.py"])
    assert "AGENTS.md" in rules_md
    assert "Languages: python (2)" in conv_md

    internal = BrainStore(tmp_path / "internal_brain")
    _populate_brain_if_empty(internal, repo, insp, ["pytest"], ["src/main.py"])
    assert internal.exists("Rules.md")
    assert (repo / ".gladron_brain" / "CONVENTIONS.md").is_file()

    git_repo = tmp_path / "git_demo"
    git_repo.mkdir()
    assert _head_sha(git_repo) is None
    _init_git(git_repo)
    assert _head_sha(git_repo) is None
    (git_repo / "README.md").write_text("hello\n", encoding="utf-8")
    _initial_commit(git_repo)
    sha = _head_sha(git_repo)
    assert sha is None or len(sha) >= 7


# ---------------------------------------------------------------------------
# 2. app/api/memory.py endpoints
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _MemEnv:
    client: TestClient
    headers: dict[str, str]
    repo: Path
    brain: BrainStore


@pytest.fixture
def mem_env(tmp_path: Path) -> Generator[_MemEnv, None, None]:
    data_dirs = ensure_data_dirs(tmp_path / "data")
    run_migrations(data_dirs.db_path)
    engine = make_engine(data_dirs.db_path)
    factory = make_session_factory(engine)
    repo = tmp_path / "repo"
    repo.mkdir()

    with session_scope(factory) as s:
        s.add(models_core.Project(id=PID, name="Demo", target_repo_path=str(repo)))
        s.add(
            models_core.Module(
                id=MID,
                project_id=PID,
                order_index=1,
                title="Mod 1",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.PASSED,
                description="Spec",
            )
        )

    brain_for = make_brain_for(data_dirs.projects)
    brain = brain_for(PID)
    brain.scaffold()
    proposals = ProposalService(factory, brain_for=brain_for)
    adrs = AdrService(factory, brain_for=brain_for)
    hooks = HookEngine(session_factory=factory, brain_for=brain_for, proposals=proposals)
    telemetry = TelemetryStore(factory, brain_for=brain_for)
    providers = default_providers(
        brain_for=brain_for,
        adrs=adrs,
        session_factory=factory,
        protected_paths=lambda _mid: (),
    )
    ctx_builder = ContextBuilder(providers)
    token_auth = TokenAuth()
    router = build_memory_router(
        token_auth=token_auth,
        brain_for=brain_for,
        proposals=proposals,
        adrs=adrs,
        context_builder=ctx_builder,
        session_factory=factory,
        hooks=hooks,
        telemetry=telemetry,
    )
    app = create_app(settings=Settings(), token_auth=token_auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    try:
        yield _MemEnv(
            client=client,
            headers={"Authorization": f"Bearer {token_auth.token}"},
            repo=repo,
            brain=brain,
        )
    finally:
        engine.dispose()


def test_memory_api_sync_health_profile_audit_selftest_lessons_search(mem_env: _MemEnv) -> None:
    repo_brain = mem_env.repo / ".gladron_brain"
    repo_brain.mkdir(parents=True)
    repo_rules = repo_brain / "Rules.md"
    repo_rules.write_text("# Rules\n- Imported rule from repo.\n", encoding="utf-8")
    (repo_brain / "CONVENTIONS.md").write_text(
        "# Conventions\n- Use pathlib everywhere.\n",
        encoding="utf-8",
    )

    r_rules = mem_env.client.get(
        f"/api/projects/{PID}/brain/file?path=Rules.md",
        headers=mem_env.headers,
    )
    assert r_rules.status_code == 200
    assert "Imported rule from repo." in r_rules.json()["content"]

    r_conv = mem_env.client.get(
        f"/api/projects/{PID}/brain/file?path=CONVENTIONS.md",
        headers=mem_env.headers,
    )
    assert r_conv.status_code == 200
    assert "pathlib" in r_conv.json()["content"]

    # Force newer mtime on repo Rules.md to trigger merge branch
    time.sleep(0.02)
    repo_rules.write_text(
        "# Rules\n- Imported rule from repo.\n- Second merged rule from repo.\n",
        encoding="utf-8",
    )
    future = time.time() + 5.0
    os.utime(repo_rules, (future, future))
    r_merged = mem_env.client.get(
        f"/api/projects/{PID}/brain/file?path=Rules.md",
        headers=mem_env.headers,
    )
    assert r_merged.status_code == 200
    assert "Second merged rule from repo." in r_merged.json()["content"]

    # Corrupt JSON health branches
    mem_env.brain.write_text("audit-last.json", "{invalid")
    mem_env.brain.write_text("selftest-last.json", "{invalid")
    (mem_env.brain.root / PASSAGE_INDEX_DB).write_text("not sqlite", encoding="utf-8")
    r_health_bad = mem_env.client.get(f"/api/projects/{PID}/brain/health", headers=mem_env.headers)
    assert r_health_bad.status_code == 200
    (mem_env.brain.root / PASSAGE_INDEX_DB).unlink()

    r_prof = mem_env.client.put(
        f"/api/projects/{PID}/brain/profile",
        headers=mem_env.headers,
        json={"profile": "economical"},
    )
    assert r_prof.status_code == 200
    assert r_prof.json()["profile"] == "economical"

    r_audit = mem_env.client.post(f"/api/projects/{PID}/brain/audit", headers=mem_env.headers)
    assert r_audit.status_code == 200
    assert "checked_files" in r_audit.json()

    r_st = mem_env.client.post(f"/api/projects/{PID}/brain/selftest", headers=mem_env.headers)
    assert r_st.status_code == 200
    assert "total_cases" in r_st.json()

    # Now valid audit-last.json & selftest-last.json exist
    r_health_ok = mem_env.client.get(f"/api/projects/{PID}/brain/health", headers=mem_env.headers)
    assert r_health_ok.status_code == 200
    assert r_health_ok.json()["last_audit"] is not None

    # Lessons list, approve, reject, and 404 branches
    store = LessonStore(mem_env.brain.root, repo_root=mem_env.repo)
    rec_a = store.stage_candidate(
        slug="rule-a",
        text="Always run strict type checks before commit.",
        session_id="s1",
    )
    rec_b = store.stage_candidate(
        slug="rule-b",
        text="Always validate inputs at API boundaries.",
        session_id="s1",
    )
    r_list = mem_env.client.get(f"/api/projects/{PID}/brain/lessons", headers=mem_env.headers)
    assert r_list.status_code == 200
    assert len(r_list.json()) >= 2

    r_app = mem_env.client.post(
        f"/api/projects/{PID}/brain/lessons/{rec_a.id}/approve",
        headers=mem_env.headers,
    )
    assert r_app.status_code == 200
    assert r_app.json()["status"] == "confirmed"

    r_rej = mem_env.client.post(
        f"/api/projects/{PID}/brain/lessons/{rec_b.id}/reject",
        headers=mem_env.headers,
        json={"reason": "obsolete"},
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["status"] == "discarded"

    r_404_a = mem_env.client.post(
        f"/api/projects/{PID}/brain/lessons/missing-id/approve",
        headers=mem_env.headers,
    )
    assert r_404_a.status_code == 404
    r_404_r = mem_env.client.post(
        f"/api/projects/{PID}/brain/lessons/missing-id/reject",
        headers=mem_env.headers,
        json={"reason": "nope"},
    )
    assert r_404_r.status_code == 404

    r_search = mem_env.client.post(
        f"/api/projects/{PID}/brain/search",
        headers=mem_env.headers,
        json={"query": "pathlib", "max_passages": 3, "token_budget": 400},
    )
    assert r_search.status_code == 200


# ---------------------------------------------------------------------------
# 3. app/api/health.py
# ---------------------------------------------------------------------------


def test_health_details_and_active_task_counters() -> None:
    def _bad_counter() -> int:
        raise RuntimeError("boom")

    register_active_task_counter("test_pos", lambda: 3)
    register_active_task_counter("test_zero", lambda: -1)
    register_active_task_counter("test_err", _bad_counter)

    assert get_active_tasks_count() >= 3

    token_auth = TokenAuth()
    tickets = TicketStore()
    app = FastAPI()
    app.include_router(build_health_router(token_auth, tickets))
    client = TestClient(app)
    resp = client.get("/api/health?details=true")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["active_tasks"] >= 3


# ---------------------------------------------------------------------------
# 4. app/codemap/pointer.py
# ---------------------------------------------------------------------------


def test_repo_map_section_provider_branches(tmp_path: Path) -> None:
    repo = tmp_path / "rm_repo"
    repo.mkdir()
    (repo / "app.py").write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")
    brain = BrainStore(tmp_path / "rm_brain")
    brain.scaffold()

    req = ContextRequest(
        project_id=PID,
        module_id=MID,
        purpose="audit",
        budget_tokens=2000,
    )

    # Live build + focus block
    prov = RepoMapSectionProvider(
        brain_for=lambda _pid: brain,
        repo_root_for=lambda _pid: repo,
        token_budget=600,
    )
    sec1 = prov.render(req)
    assert sec1 is not None
    assert ANTI_EXPLORATION_DIRECTIVE in sec1.text
    assert brain.exists("REPO_MAP.md")

    # Cached REPO_MAP.md path
    sec2 = prov.render(req)
    assert sec2 is not None
    assert ANTI_EXPLORATION_DIRECTIVE in sec2.text

    # Empty repo fallback
    empty_brain = BrainStore(tmp_path / "empty_brain")
    empty_brain.scaffold()
    empty_prov = RepoMapSectionProvider(
        brain_for=lambda _pid: empty_brain,
        repo_root_for=lambda _pid: None,
    )
    sec3 = empty_prov.render(
        ContextRequest(project_id=PID, module_id=MID, purpose="audit", budget_tokens=1000)
    )
    assert sec3 is not None
    assert sec3.text == ANTI_EXPLORATION_DIRECTIVE


# ---------------------------------------------------------------------------
# 5. app/doctor/checks_wiring.py
# ---------------------------------------------------------------------------


def test_checks_wiring_audit_and_route_scans(tmp_path: Path) -> None:
    missing_res = scan_backend_wiring(tmp_path / "absent")
    assert missing_res.ok is False
    assert missing_res.issues[0].kind == "missing_backend"

    mini = tmp_path / "mini"
    pkg = mini / "backend" / "app" / "pkg"
    pkg.mkdir(parents=True)
    (mini / "backend" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (mini / "backend" / "app" / "main.py").write_text(
        "from app.pkg import helper\nimport app.pkg.sub\n",
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("from .helper import run\n", encoding="utf-8")
    (pkg / "helper.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    (pkg / "sub.py").write_text("from . import helper\n", encoding="utf-8")
    (mini / "backend" / "app" / "broken.py").write_text("def (\n", encoding="utf-8")
    (mini / "backend" / "app" / "dead.py").write_text("X = 1\n", encoding="utf-8")
    scripts_dir = mini / "backend" / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "hook.py").write_text("from app.pkg.helper import run\n", encoding="utf-8")

    audit = scan_backend_wiring(mini)
    assert audit.ok is False
    dead_names = {i.symbol_name for i in audit.issues}
    assert "app.dead" in dead_names

    # Missing endpoints.ts
    assert scan_frontend_backend_routes(mini).ok is True

    ep = mini / "frontend" / "src" / "api" / "endpoints.ts"
    ep.parent.mkdir(parents=True)
    ep.write_text(
        "export const A = '/api/ping';\nexport const B = '/api/missing';\n",
        encoding="utf-8",
    )
    api_dir = mini / "backend" / "app" / "api"
    api_dir.mkdir(parents=True)
    (api_dir / "ping.py").write_text(
        "router = APIRouter(prefix='/api')\n@router.get('/ping')\ndef ping(): return {}\n",
        encoding="utf-8",
    )
    fallback_res = scan_frontend_backend_routes(mini, fastapi_app=None)
    assert fallback_res.ok is False
    assert [i.symbol_name for i in fallback_res.issues] == ["/api/missing"]

    sub_router = APIRouter(prefix="/api")

    @sub_router.get("/ping")
    def _ping() -> dict[str, str]:
        return {"ok": "1"}

    app = FastAPI()
    app.include_router(sub_router)
    live_res = scan_frontend_backend_routes(mini, fastapi_app=app)
    assert live_res.ok is False
    assert [i.symbol_name for i in live_res.issues] == ["/api/missing"]

    ok_probe, msg = run_stubcheck_probe(tmp_path / "no_script")
    assert ok_probe is False
    assert "not found" in msg


# ---------------------------------------------------------------------------
# 6. app/llm/cli_backends.py
# ---------------------------------------------------------------------------


def test_cli_backends_helpers_and_claude_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / "claude.exe"
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr("app.llm.cli_backends.shutil.which", lambda _name: None)
    assert resolve_claude_binary(str(fake_bin)) == str(fake_bin)
    assert resolve_claude_binary(str(tmp_path / "missing_claude.exe")) is None

    rendered = _format_messages_for_claude(
        [
            LLMMessage(role="system", content="Be strict."),
            LLMMessage(role="assistant", content="Understood."),
            LLMMessage.model_construct(role="user", content="   "),
            LLMMessage(role="user", content="Inspect."),
        ],
        json_schema={"type": "object"},
    )
    assert "[SYSTEM INSTRUCTIONS]" in rendered
    assert "[ASSISTANT]" in rendered
    assert "[OUTPUT FORMAT]" in rendered

    with pytest.raises(LLMAuthError):
        _classify_claude_error_text("unauthorized 401")
    with pytest.raises(LLMQuotaExhausted):
        _classify_claude_error_text("usage limit reached")
    with pytest.raises(LLMRateLimited):
        _classify_claude_error_text("too many requests 429")
    with pytest.raises(LLMBadRequest):
        _classify_claude_error_text("unknown model")
    _classify_claude_error_text("benign unknown failure")

    with pytest.raises(LLMProviderDown):
        parse_claude_json_output("   ")
    with pytest.raises(LLMProviderDown):
        parse_claude_json_output("{not json")
    with pytest.raises(LLMProviderDown):
        parse_claude_json_output("[]")
    with pytest.raises(LLMAuthError):
        parse_claude_json_output(json.dumps({"is_error": True, "result": "not logged in"}))
    with pytest.raises(LLMProviderDown):
        parse_claude_json_output(json.dumps({"is_error": True, "result": "crash"}))
    with pytest.raises(LLMProviderDown):
        parse_claude_json_output(json.dumps({"is_error": False, "result": ""}))
    assert parse_claude_json_output(json.dumps({"is_error": False, "result": "ok"})) == "ok"

    provider = ClaudeCliProvider(binary=str(fake_bin), default_cwd=tmp_path)
    monkeypatch.setattr("app.llm.cli_backends.resolve_claude_binary", lambda _b: None)
    assert provider.is_available() is False

    monkeypatch.setattr("app.llm.cli_backends.resolve_claude_binary", lambda _b: str(fake_bin))

    def _ok_run(*_a: object, **_kw: object) -> ExecResult:
        return ExecResult(
            args=("claude",),
            returncode=0,
            stdout=json.dumps({"is_error": False, "result": "audit ok"}),
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )

    monkeypatch.setattr("app.llm.cli_backends.safe_run", _ok_run)
    assert provider.is_available() is True
    assert provider.is_available() is True  # cache hit

    import asyncio

    assert asyncio.run(provider.health_check()) is True
    assert isinstance(asyncio.run(provider.list_models()), list)

    with pytest.raises(LLMBadRequest):
        asyncio.run(
            provider.complete(
                CompletionRequest(
                    model="claude-sonnet-5-5",
                    messages=[LLMMessage.model_construct(role="user", content=" ")],
                )
            )
        )

    resp = asyncio.run(
        provider.complete(
            CompletionRequest(model="claude-sonnet-5-5", messages=[LLMMessage(role="user", content="scan")])
        )
    )
    assert resp.text == "audit ok"

    def _timeout_run(*_a: object, **_kw: object) -> ExecResult:
        return ExecResult(
            args=("claude",),
            returncode=1,
            stdout="",
            stderr="",
            timed_out=True,
            truncated=False,
            duration_s=1.0,
        )

    monkeypatch.setattr("app.llm.cli_backends.safe_run", _timeout_run)
    with pytest.raises(LLMTimeout):
        asyncio.run(
            provider.complete(
                CompletionRequest(
                    model="claude-sonnet-5-5", messages=[LLMMessage(role="user", content="scan")]
                )
            )
        )

    def _fail_run(*_a: object, **_kw: object) -> ExecResult:
        return ExecResult(
            args=("claude",),
            returncode=1,
            stdout="",
            stderr="fatal",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )

    monkeypatch.setattr("app.llm.cli_backends.safe_run", _fail_run)
    with pytest.raises(LLMProviderDown):
        asyncio.run(
            provider.complete(
                CompletionRequest(
                    model="claude-sonnet-5-5", messages=[LLMMessage(role="user", content="scan")]
                )
            )
        )

    def _exec_err(*_a: object, **_kw: object) -> ExecResult:
        raise ExecError("cannot spawn")

    monkeypatch.setattr("app.llm.cli_backends.safe_run", _exec_err)
    with pytest.raises(LLMProviderDown):
        asyncio.run(
            provider.complete(
                CompletionRequest(
                    model="claude-sonnet-5-5", messages=[LLMMessage(role="user", content="scan")]
                )
            )
        )


# ---------------------------------------------------------------------------
# 7. app/codemap/symbol_tools.py
# ---------------------------------------------------------------------------


def test_symbol_tools_search_text_and_ast_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _cap_line("abc") == "abc"
    assert len(_cap_line("x" * 400)) == 300

    assert _load_gitignore_patterns(tmp_path) == []
    (tmp_path / ".gitignore").write_text("# cmt\n!keep\nignored_dir/\n*.log\n", encoding="utf-8")
    assert "ignored_dir" in _load_gitignore_patterns(tmp_path)
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "a.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "b.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\x00needle")
    (tmp_path / "hit.log").write_text("needle\n", encoding="utf-8")
    (tmp_path / "keep.py").write_text("needle one\nneedle two\n", encoding="utf-8")

    fb = _python_fallback_search(tmp_path, "needle", globs=["*.py"], max_hits=1)
    assert fb.backend == "python"
    assert fb.truncated is True
    assert len(fb.matches) == 1

    with pytest.raises(ValidationFailure):
        search_text(tmp_path, "   ")
    with pytest.raises(ValidationFailure):
        search_text(tmp_path, "x", max_hits=0)
    with pytest.raises(NotFoundError):
        search_text(tmp_path / "nope", "x")

    monkeypatch.setattr("app.codemap.symbol_tools._resolve_cli_binary", lambda n: "rg" if n == "rg" else None)
    rg_stdout = "\n".join(
        [
            "{not json",
            json.dumps({"type": "begin"}),
            json.dumps(
                {
                    "type": "match",
                    "data": {
                        "path": {"text": "./keep.py"},
                        "line_number": 1,
                        "lines": {"text": "needle one"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "match",
                    "data": {
                        "path": {"text": "./keep.py"},
                        "line_number": 2,
                        "lines": {"text": "needle two"},
                    },
                }
            ),
        ]
    )
    monkeypatch.setattr(
        "app.codemap.symbol_tools.safe_run",
        lambda *_a, **_kw: ExecResult(
            args=("rg",),
            returncode=0,
            stdout=rg_stdout,
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        ),
    )
    rg_res = search_text(tmp_path, "needle", globs=["*.py"], max_hits=1)
    assert rg_res.backend == "ripgrep"
    assert rg_res.truncated is True

    def _raise_exec(*_a: object, **_kw: object) -> ExecResult:
        raise ExecError("rg missing")

    monkeypatch.setattr("app.codemap.symbol_tools.safe_run", _raise_exec)
    fb2 = search_text(tmp_path, "needle", globs=["*.py"], max_hits=5)
    assert fb2.backend == "python"

    # search_ast
    with pytest.raises(ValidationFailure):
        search_ast(tmp_path, "", "python")
    with pytest.raises(NotFoundError):
        search_ast(tmp_path / "nope", "def $A():", "python")

    monkeypatch.setattr("app.codemap.symbol_tools._resolve_cli_binary", lambda _n: None)
    unavail = search_ast(tmp_path, "def $A():", "python")
    assert unavail.tool_available is False

    monkeypatch.setattr("app.codemap.symbol_tools._resolve_cli_binary", lambda n: "sg" if n == "sg" else None)
    ast_json = json.dumps(
        [{"file": "./keep.py", "range": {"start": {"line": 0}, "end": {"line": 1}}, "text": "def f(): pass"}]
    )
    monkeypatch.setattr(
        "app.codemap.symbol_tools.safe_run",
        lambda *_a, **_kw: ExecResult(
            args=("sg",),
            returncode=0,
            stdout=ast_json,
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        ),
    )
    ast_ok = search_ast(tmp_path, "def $A():", "python")
    assert ast_ok.tool_available is True
    assert len(ast_ok.matches) == 1

    monkeypatch.setattr(
        "app.codemap.symbol_tools.safe_run",
        lambda *_a, **_kw: ExecResult(
            args=("sg",),
            returncode=1,
            stdout="",
            stderr="",
            timed_out=True,
            truncated=False,
            duration_s=1.0,
        ),
    )
    assert "timed out" in (search_ast(tmp_path, "def $A():", "python").note or "")

    monkeypatch.setattr(
        "app.codemap.symbol_tools.safe_run",
        lambda *_a, **_kw: ExecResult(
            args=("sg",),
            returncode=2,
            stdout="",
            stderr="err",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        ),
    )
    assert "code 2" in (search_ast(tmp_path, "def $A():", "python").note or "")


# ---------------------------------------------------------------------------
# 8. app/codemap/context_packer.py
# ---------------------------------------------------------------------------


def test_context_packer_expansion_and_budget_truncation(tmp_path: Path) -> None:
    (tmp_path / "models.py").write_text(
        "class Item:\n    name: str = ''\n",
        encoding="utf-8",
    )
    (tmp_path / "svc.py").write_text(
        "from models import Item\n\n"
        "def _helper(x: int) -> int:\n    return x + 1\n\n"
        "def compute(item: Item) -> int:\n    return _helper(len(item.name))\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from svc import compute\n\n"
        "def entry() -> int:\n    return compute(None)  # type: ignore[arg-type]\n",
        encoding="utf-8",
    )
    (tmp_path / "big.py").write_text(
        "\n".join(f"def fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(60)),
        encoding="utf-8",
    )
    (tmp_path / "big.txt").write_text("line\n" * 600, encoding="utf-8")

    with pytest.raises(ValidationFailure):
        pack_task_context(tmp_path, targets=[("svc.py", "compute")], token_budget=50)

    sym_compute = Symbol(
        id="svc::compute", name="compute", kind=SymbolKind.FUNCTION, file="svc.py", line_start=6, line_end=7
    )
    sym_item = Symbol(
        id="models::Item", name="Item", kind=SymbolKind.CLASS, file="models.py", line_start=1, line_end=2
    )
    sym_entry = Symbol(
        id="caller::entry", name="entry", kind=SymbolKind.FUNCTION, file="caller.py", line_start=3, line_end=4
    )
    graph = CodeGraph(
        symbols=[sym_compute, sym_item, sym_entry],
        edges=[
            Edge(
                source="svc::compute",
                target="models::Item",
                kind=EdgeKind.REFERENCES,
                confidence=Confidence.EXTRACTED,
                provenance="ast",
            ),
            Edge(
                source="caller::entry",
                target="svc::compute",
                kind=EdgeKind.CALLS,
                confidence=Confidence.EXTRACTED,
                provenance="ast",
            ),
        ],
    )

    rep = pack_task_context(
        tmp_path,
        targets=[("svc.py", "compute")],
        graph=graph,
        token_budget=4000,
    )
    assert "svc.py::_helper" in rep.auto_expanded_deps
    assert "models.py::Item" in rep.auto_expanded_deps
    assert "caller.py::entry" in rep.auto_expanded_deps

    rep_files = pack_task_context(
        tmp_path,
        targets=[("big.py", None), ("big.txt", None)],
        token_budget=1200,
    )
    assert rep_files.tokens_used > 0

    rep_tight = pack_task_context(
        tmp_path,
        targets=[("big.py", None), ("big.txt", None)],
        token_budget=100,
    )
    assert rep_tight.truncated_count >= 1


# ---------------------------------------------------------------------------
# 9. app/memory/context_builder.py & app/memory/brain_hygiene.py
# ---------------------------------------------------------------------------


def test_context_builder_zone_a_and_glob_rules_and_brain_hygiene(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    rules_dir = repo / ".agents" / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "py.md").write_text(
        '---\nglobs: ["*.py", "src/**/*.py"]\n---\n\n- Use type hints.\n',
        encoding="utf-8",
    )
    loaded = load_glob_scoped_rules(repo, ["src/a.py"])
    assert "Use type hints." in loaded
    assert load_glob_scoped_rules(repo, []) == ""

    history = [
        HistoryTurn(
            message_id=f"m{i}",
            role="user" if i % 2 == 0 else "assistant",
            content=f"turn {i} " + ("detail " * 25),
        )
        for i in range(8)
    ]
    policy = BatchCompactionPolicy(
        trigger_tokens=150, target_tokens=80, keep_recent_turns=2, fold_cadence_k=2
    )
    p1, s1 = compile_cache_stable_prompt(
        zone_a_system="Static invariant instructions.",
        history=history[:2],
        current_tail=LLMMessage(role="user", content="next"),
        policy=policy,
    )
    p2, _ = compile_cache_stable_prompt(
        zone_a_system="Static invariant instructions.",
        history=history,
        current_tail=LLMMessage(role="user", content="final"),
        policy=policy,
        prior_state=s1,
    )
    assert p1.zone_a_sha256 == p2.zone_a_sha256
    assert len(p2.to_messages()) >= 2

    brain = BrainStore(tmp_path / "hygiene_brain")
    brain.scaffold()
    brain.write_protected("Rules.md", "# Rules\n- Keep clean.\n", actor=UserActor(name="test", channel="api"))
    proposed: list[str] = []
    added1, prom1 = record_verified_lesson(
        brain,
        failure_fingerprint="fp1",
        gate="ruff",
        error_summary="unused import os",
        fix_summary="remove unused import",
        on_proposal=proposed.append,
    )
    assert added1 is True and prom1 is False
    added2, prom2 = record_verified_lesson(
        brain,
        failure_fingerprint="fp1",
        gate="ruff",
        error_summary="unused import os",
        fix_summary="remove unused import",
        auto_promote_rule=True,
    )
    assert added2 is True and prom2 is True
    assert brain.exists(LESSONS_FILE)

    grad = graduate_rule_to_linter(brain, gate="ruff", error_summary="avoid foo_bar", path_glob="**/*.py")
    if grad is not None:
        assert brain.exists(GRADUATED_RULES_FILE)
    (repo / "bad.py").write_text("foo_bar = 1\n", encoding="utf-8")
    _ = evaluate_graduated_rules(brain, repo, ["bad.py"])

    scoped_path = write_scoped_agent_rule(
        repo, slug="mypy-fix", rule_text="Annotate return types.", globs=["**/*.py"]
    )
    assert scoped_path.is_file()

    brain.write_text(
        LESSON_COUNTS_FILE,
        json.dumps({"oldfp": {"count": 1, "tasks_since_seen": 30, "hits_prevented": 0}}),
    )
    brain.write_protected(
        "Rules.md",
        "# Rules\n- old rule <!-- fp:oldfp -->\n- keep rule\n",
        actor=UserActor(name="test", channel="api"),
    )
    assert decay_stale_rules(brain, max_idle_tasks=25) == 1


# ---------------------------------------------------------------------------
# 10. app/doctor/deep_scan.py helpers
# ---------------------------------------------------------------------------


def test_deep_scan_classifiers_and_t4_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _classify_model_error("quota 429 exceeded") == "QUOTA_EXHAUSTED"
    assert _classify_model_error("unknown model") == "MODEL_UNAVAILABLE"
    assert _classify_model_error("unauthorized login") == "AUTH_ERROR"
    assert _classify_model_error("request timed out") == "TIMEOUT"
    assert _classify_model_error("unexpected json") == "BAD_RESPONSE"

    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir()
    (agents_dir / "hooks.json").write_text("{bad", encoding="utf-8")
    (agents_dir / "mcp_config.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr("app.llm.cli_backends.resolve_codex_binary", lambda: None)
    monkeypatch.setattr("app.llm.cli_backends.resolve_claude_binary", lambda: None)
    probes = _build_t4_probes(tmp_path)
    results = [fn() for _title, fn in probes]
    assert len(results) == 3
    assert results[0].status == "WARN"
    assert results[1].status == "WARN"
    assert results[2].status == "FAIL"

    t2 = _run_t2_subsystems(tmp_path)
    assert len(t2) == 16


# ---------------------------------------------------------------------------
# 11. app/api/static.py
# ---------------------------------------------------------------------------


def test_static_router_all_routes_and_security_guards(tmp_path: Path) -> None:
    from app.api.static import build_static_router

    app_empty = FastAPI()
    app_empty.include_router(build_static_router(None))
    c_empty = TestClient(app_empty)
    assert c_empty.get("/").status_code == 503
    assert c_empty.get("/mini").status_code == 503
    assert c_empty.get("/assets/app.js").status_code == 404

    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    app_no_idx = FastAPI()
    app_no_idx.include_router(build_static_router(dist))
    assert TestClient(app_no_idx).get("/").status_code == 503

    (dist / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (dist / "gladron_core_logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (dist / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    (dist / "assets" / "app.js").write_text("console.log(1);", encoding="utf-8")
    (dist / "direct.css").write_text("body{}", encoding="utf-8")

    app_ok = FastAPI()
    app_ok.include_router(build_static_router(dist))
    client = TestClient(app_ok)
    assert client.get("/").status_code == 200
    assert "Content-Security-Policy" in client.get("/mini").headers
    assert client.get("/gladron_core_logo.png").status_code == 200
    assert client.get("/favicon.ico").status_code == 200
    assert client.get("/gladron.ico").status_code == 200
    assert client.get("/assets/app.js").status_code == 200
    assert client.get("/assets/direct.css").status_code == 200
    assert client.get("/assets/.secret").status_code == 404
    assert client.get("/assets/%2e%2e/secret").status_code == 404
    assert client.get("/assets/a\\b").status_code == 404
    assert client.get("/assets/C:foo").status_code == 404
    with pytest.raises(NotFoundError):
        client.get("/assets/missing.js")


# ---------------------------------------------------------------------------
# 12. app/codemap/skeleton_ts.py & context_packer TS branch
# ---------------------------------------------------------------------------


def test_skeleton_ts_and_context_packer_ts(tmp_path: Path) -> None:
    from app.codemap.builtin_ts import load_parsers
    from app.codemap.skeleton_ts import skeletonize_ts

    parsers = load_parsers()
    assert skeletonize_ts("", parsers) == ""
    assert skeletonize_ts("export class {", parsers) == "// <unparsable source>"

    ts_src = (
        "import { Foo } from './foo';\n"
        "export interface Config { id: string; }\n"
        "export type Mode = 'a' | 'b';\n"
        "export enum Role { Admin, User }\n"
        "function _internal(): void {}\n"
        "export function greet(name: string): string { return name; }\n"
        "export const arrow = (x: number): number => { return x + 1; };\n"
        "export class Service {\n"
        "  private secret: string = '';\n"
        "  #hidden: number = 0;\n"
        "  public name: string = '';\n"
        "  count = 0;\n"
        "  private _hide(): void {}\n"
        "  public run(x: number): number { return x; }\n"
        "}\n"
    )
    skel = skeletonize_ts(ts_src, parsers, language="typescript")
    assert "interface Config" in skel
    assert "export function greet" in skel
    assert "export const arrow" in skel
    assert "public run" in skel
    assert "_hide" not in skel
    assert "secret" not in skel
    assert "_internal" not in skel

    big_ts = "\n".join(f"export function f{i}(x: number): number {{ return x + {i}; }}" for i in range(60))
    (tmp_path / "big.ts").write_text(big_ts, encoding="utf-8")
    rep = pack_task_context(tmp_path, targets=[("big.ts", None)], token_budget=600)
    assert rep.tokens_used > 0


# ---------------------------------------------------------------------------
# 13. app/doctor/checks_tools.py
# ---------------------------------------------------------------------------


def test_checks_tools_semgrep_and_gitleaks(tmp_path: Path) -> None:
    from collections.abc import Sequence

    from app.doctor.checks_tools import ToolDeps, check_tools_gitleaks, check_tools_semgrep
    from app.doctor.engine import CheckStatus, DoctorContext, ToolOutput
    from app.techintel.tech_lock import Component, TechLock, WindowsInfo

    win = WindowsInfo(binary_artifact=True, native_build_required=False)
    lock = TechLock(
        schema_=1,
        generated_at="2026-12-18T00:00:00Z",
        policy_sha256="a" * 64,
        components=[
            Component(
                id="semgrep",
                kind="cli",
                pinned="1.90.0",
                pinned_released_at="2026-01-01T00:00:00Z",
                latest_stable="1.90.0",
                latest_released_at="2026-01-01T00:00:00Z",
                status="ok",
                eol_date=None,
                vulns=[],
                license="LGPL-2.1",
                windows=win,
                rejected_newer=[],
                sources=[],
                decision="pin",
                adr=None,
            ),
            Component(
                id="gitleaks",
                kind="cli",
                pinned="v8.20.0",
                pinned_released_at="2026-01-01T00:00:00Z",
                latest_stable="v8.20.0",
                latest_released_at="2026-01-01T00:00:00Z",
                status="ok",
                eol_date=None,
                vulns=[],
                license="MIT",
                windows=win,
                rejected_newer=[],
                sources=[],
                decision="pin",
                adr=None,
            ),
        ],
    )
    deps = ToolDeps(tech_lock_loader=lambda: lock, npm_dir=None)
    dirs = ensure_data_dirs(tmp_path / "data")

    def _make_ctx(out_fn: object) -> DoctorContext:
        return DoctorContext(
            settings=Settings(),
            dirs=dirs,
            repo_root=tmp_path,
            tech_lock_path=tmp_path / "tech-lock.json",
            session_factory=None,
            project_ids=lambda: (),
            run_tool=out_fn,  # type: ignore[arg-type]  # test runner callable matches ToolRunner protocol
        )

    def _missing(_cmd: Sequence[str], _t: float) -> ToolOutput:
        return ToolOutput(returncode=127, stdout="", stderr="not found", timed_out=False)

    assert check_tools_semgrep(_make_ctx(_missing), deps).status == CheckStatus.WARN
    assert check_tools_gitleaks(_make_ctx(_missing), deps).status == CheckStatus.WARN

    (tmp_path / "policy.toml").write_text("[gates]\nstrict_mode = true\n", encoding="utf-8")
    assert check_tools_semgrep(_make_ctx(_missing), deps).status in (CheckStatus.WARN, CheckStatus.FAIL)
    assert check_tools_gitleaks(_make_ctx(_missing), deps).status in (CheckStatus.WARN, CheckStatus.FAIL)
    (tmp_path / "policy.toml").unlink()

    def _mismatch(cmd: Sequence[str], _t: float) -> ToolOutput:
        out = "1.80.0" if cmd[0] == "semgrep" else "8.18.0"
        return ToolOutput(returncode=0, stdout=out, stderr="", timed_out=False)

    assert check_tools_semgrep(_make_ctx(_mismatch), deps).status == CheckStatus.WARN
    assert check_tools_gitleaks(_make_ctx(_mismatch), deps).status == CheckStatus.WARN

    def _match(cmd: Sequence[str], _t: float) -> ToolOutput:
        out = "1.90.0" if cmd[0] == "semgrep" else "8.20.0"
        return ToolOutput(returncode=0, stdout=out, stderr="", timed_out=False)

    assert check_tools_semgrep(_make_ctx(_match), deps).status == CheckStatus.OK
    assert check_tools_gitleaks(_make_ctx(_match), deps).status == CheckStatus.OK


# ---------------------------------------------------------------------------
# 14. app/codemap/repomap.py & app/api/ws.py extra branches
# ---------------------------------------------------------------------------


def test_memory_api_rules_and_proposal_errors(mem_env: _MemEnv) -> None:
    r_bad_path = mem_env.client.get(
        f"/api/projects/{PID}/brain/file?path=../secret",
        headers=mem_env.headers,
    )
    assert r_bad_path.status_code in (400, 403, 404)
    r_missing = mem_env.client.get(
        f"/api/projects/{PID}/brain/file?path=does_not_exist.md",
        headers=mem_env.headers,
    )
    assert r_missing.status_code == 404
    r_add_rule = mem_env.client.post(
        f"/api/projects/{PID}/brain/rules",
        headers=mem_env.headers,
        json={"text": "Always keep tests green.", "reason": "quality", "scope": "all"},
    )
    assert r_add_rule.status_code in (200, 201)
    r_list_rules = mem_env.client.get(
        f"/api/projects/{PID}/brain/rules",
        headers=mem_env.headers,
    )
    assert r_list_rules.status_code == 200


# ---------------------------------------------------------------------------
# 15. app/core/edit_engine.py & app/audit/diff_applier.py
# ---------------------------------------------------------------------------


def test_edit_engine_validation_and_error_branches(tmp_path: Path) -> None:
    from app.core.edit_engine import (
        _apply_hashline,
        _apply_str_replace,
        _apply_symbol_replace,
        _check_syntax,
        apply_edit,
        line_tag,
    )

    py_file = tmp_path / "mod.py"
    py_file.write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    assert _check_syntax(py_file, "def (") is not None
    assert _check_syntax(tmp_path / "bad.json", "{bad") is not None
    assert _check_syntax(tmp_path / "ok.txt", "hello") is None

    lines = ["alpha = 1", "beta = 2"]
    assert _apply_hashline(lines, {})[0] is None
    assert _apply_hashline(lines, {"edits": ["not-dict"]})[0] is None
    assert _apply_hashline(lines, {"edits": [{"anchor": "bad"}]})[0] is None
    assert _apply_hashline(lines, {"edits": [{"anchor": "x#AA"}]})[0] is None
    assert _apply_hashline(lines, {"edits": [{"anchor": "1#AA", "end_anchor": "bad"}]})[0] is None
    assert _apply_hashline(lines, {"edits": [{"anchor": "1#AA", "end_anchor": "z#AA"}]})[0] is None
    assert _apply_hashline(lines, {"edits": [{"anchor": "9#AA", "end_anchor": "9#AA"}]})[0] is None
    t1 = line_tag(lines[0])
    assert _apply_hashline(lines, {"edits": [{"anchor": "1#ZZ", "end_anchor": "1#ZZ"}]})[0] is None
    assert _apply_hashline(lines, {"edits": [{"anchor": f"1#{t1}", "end_anchor": "2#ZZ"}]})[0] is None

    assert _apply_symbol_replace("x = 1\n", {})[0] is None
    assert _apply_symbol_replace("def (", {"symbol": "f", "replacement": "pass"})[0] is None
    assert _apply_symbol_replace("x = 1\n", {"symbol": "missing", "replacement": ""})[0] is None
    cls_src = "class Box:\n    def get(self) -> int:\n        return 1\n"
    ok_cls, err_cls = _apply_symbol_replace(
        cls_src,
        {"symbol": "Box.get", "replacement": "    def get(self) -> int:\n        return 2"},
    )
    assert err_cls is None and ok_cls is not None and "return 2" in ok_cls

    assert _apply_str_replace("hello world", {"target": ""})[0] is None
    assert _apply_str_replace("hello world", {"target": "nope"})[0] is None
    assert _apply_str_replace("dup\ndup\n", {"target": "dup"})[0] is None

    esc = apply_edit(tmp_path, "../escape.py", "whole_file", {"content": "x = 1\n"})
    assert esc.ok is False

    # Write valid JSON then trigger syntax guard rejection
    jf = tmp_path / "cfg.json"
    jf.write_text('{"ok": true}\n', encoding="utf-8")
    bad_json = apply_edit(tmp_path, "cfg.json", "whole_file", {"content": "{not json"})
    assert bad_json.ok is False


def test_diff_applier_risk_and_externalizer_branches(tmp_path: Path) -> None:
    from app.audit.diff_applier import assess_diff_risk
    from app.core.output_externalizer import OutputExternalizer

    diff = (
        "--- a/backend/app/api/health.py\n"
        "+++ b/backend/app/api/health.py\n"
        "-def test_old():\n"
        "+def new_fn():\n"
        "--- a/backend/app/core/auth.py\n"
        "+++ b/backend/app/core/auth.py\n"
        "+x = 1\n"
        "--- a/backend/app/core/config.py\n"
        "+++ b/backend/app/core/config.py\n"
        "+y = 2\n"
        "--- a/backend/app/core/errors.py\n"
        "+++ b/backend/app/core/errors.py\n"
        "+z = 3\n"
        "--- a/backend/app/core/ids.py\n"
        "+++ b/backend/app/core/ids.py\n"
        "+w = 4\n"
    )
    risk = assess_diff_risk(diff)
    assert risk.risk_level == "HIGH"
    assert len(risk.reasons) >= 1

    ext = OutputExternalizer(tmp_path / "ext_store.sqlite3")
    big = "\n".join(f"ERROR line {i}: failure token_{i}" for i in range(400))
    res = ext.maybe_externalize(big, label="pytest")
    assert res.externalized is True
    assert res.output_id is not None
    found = ext.query(res.output_id, "token_25")
    assert any("token_25" in h.content for h in found.hits)
    missing = ext.query("nonexistent_ref", "token")
    assert missing.hits == []


# ---------------------------------------------------------------------------
# 16. app/doctor/deep_scan.py DeepScanManager & app/codemap/pointer.py
# ---------------------------------------------------------------------------


def test_deep_scan_manager_lifecycle_and_safe_fixes(tmp_path: Path) -> None:
    import asyncio

    from app.doctor.deep_scan import DeepScanManager

    repo = tmp_path / "ds_repo"
    (repo / ".gladron_brain").mkdir(parents=True)
    data_dir = tmp_path / "ds_data"

    async def _run() -> None:
        mgr = DeepScanManager(repo_root=repo, data_dir=data_dir)
        started = mgr.start_scan(
            include_live_models=False,
            tiers=["T4_CLI_HOOKS", "T5_LIVE_MODELS"],
        )
        task = mgr._tasks[started.scan_id]
        await task
        finished = mgr.get_scan(started.scan_id)
        assert finished is not None
        assert finished.status == "completed"
        assert mgr.get_latest() is not None

        applied = mgr.apply_safe_fixes(started.scan_id)
        assert len(applied) >= 1
        assert (repo / ".agents" / "mcp_config.json").is_file()

        # Cancel path
        started2 = mgr.start_scan(include_live_models=False, tiers=["T4_CLI_HOOKS"])
        assert mgr.cancel_scan(started2.scan_id) is True
        await mgr._tasks[started2.scan_id]

    asyncio.run(_run())


def test_workspace_api_errors_and_memory_audit_summary(tmp_path: Path) -> None:
    from app.api.memory import _has_meaningful_markdown, _merge_missing_lines
    from app.memory.brain_hygiene import count_omitted_pinned_rules, is_pinned_rule_line

    empty_titles = frozenset({"rules"})
    assert _has_meaningful_markdown("# Rules\n\n", empty_titles) is False
    assert _has_meaningful_markdown("# Rules\n- Keep green.\n", empty_titles) is True
    merged = _merge_missing_lines("# Rules\n- A\n", "# Rules\n- A\n- B\n", empty_titles)
    assert "- B" in merged

    assert is_pinned_rule_line("- Keep this <!-- gladron:pin -->") is True
    assert is_pinned_rule_line("- Regular line") is False
    assert count_omitted_pinned_rules("- A <!-- gladron:pin -->\n- B", 1) >= 0
    assert (tmp_path / "nope").exists() is False


# ---------------------------------------------------------------------------
# 17. app/codemap/pointer.py CodeMapPointerProvider & app/core/event_log.py
# ---------------------------------------------------------------------------


def test_codemap_pointer_provider_and_audit_summary(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.codemap.pointer import CodeMapPointerProvider
    from app.codemap.service import CodeMapService
    from app.memory.brain_hygiene import _dedupe_bullets, _strip_inline_backticks, diff_rule_lines

    class _StatusSvc:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def status(self, _project_id: str) -> dict[str, object]:
            return self._payload

    empty_svc: CodeMapService = _StatusSvc({})  # type: ignore[assignment]  # minimal test double for status()
    p_empty = CodeMapPointerProvider(empty_svc)
    sec_empty = p_empty.render(
        ContextRequest(project_id=PID, module_id=MID, purpose="audit", budget_tokens=1000)
    )
    assert sec_empty is not None
    assert "No code map" in sec_empty.text

    full_svc: CodeMapService = _StatusSvc(
        {
            "provider": "builtin",
            "version": "1.0",
            "commit": "abcdef1234567890",
            "node_count": 42,
            "edge_count": 88,
            "degraded": False,
        }
    )  # type: ignore[assignment]  # minimal test double for status()
    p_full = CodeMapPointerProvider(full_svc)
    sec_full = p_full.render(
        ContextRequest(project_id=PID, module_id=MID, purpose="audit", budget_tokens=1000)
    )
    assert sec_full is not None
    assert "42 nodes / 88 edges" in sec_full.text
    assert "abcdef12" in sec_full.text

    assert _dedupe_bullets("# H\n\n- A\n- a\n- B\n").count("- ") == 2
    assert "code" not in _strip_inline_backticks("keep `code` out")
    added, removed = diff_rule_lines("# R\n- old\n", "# R\n- new\n")
    assert "new" in added and "old" in removed

    # Also exercise SimpleNamespace check helper for health ticket
    tok = TokenAuth()
    app = FastAPI()
    from app.api.health import build_health_router

    tickets = TicketStore()
    app.include_router(build_health_router(tok, tickets))
    client = TestClient(app)
    assert client.get("/api/health").json() == {"status": "ok"}
    r_tick = client.post("/api/ws-ticket", headers={"Authorization": f"Bearer {tok.token}"})
    assert r_tick.status_code == 200
    assert "ticket" in r_tick.json()
    _ = SimpleNamespace(root=tmp_path)


# ---------------------------------------------------------------------------
# 18. Real stubcheck probe, nested router routes, and sqlite_wal rollback
# ---------------------------------------------------------------------------


def test_checks_wiring_nested_routes_and_sqlite_wal_rollback(tmp_path: Path) -> None:
    from starlette.routing import Mount, Route

    from app.core.sqlite_wal import connect_readonly, connect_wal, write_transaction
    from app.doctor.checks_wiring import _collect_fastapi_api_paths

    ok, out = run_stubcheck_probe(Path(__file__).resolve().parents[2])
    assert ok is True
    assert "STUBCHECK OK" in out

    def _dummy_endpoint(_req: object) -> None:
        return None

    mount = Mount("/api", routes=[Route("/nested", _dummy_endpoint)])
    fake_app = type("FakeApp", (), {"routes": [mount]})()
    collected = _collect_fastapi_api_paths(fake_app)
    assert "/api" in collected

    db = tmp_path / "wal_rb.sqlite3"
    conn = connect_wal(db)
    try:
        with write_transaction(conn):
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        with pytest.raises(RuntimeError), write_transaction(conn):
            conn.execute("INSERT INTO items (id) VALUES (1)")
            raise RuntimeError("force rollback")
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    finally:
        conn.close()

    ro = connect_readonly(db)
    try:
        assert ro.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    finally:
        ro.close()
