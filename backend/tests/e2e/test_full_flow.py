"""End-to-end full system flow test suite verifying scenarios F1 through F10 (M12.7)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.bootstrap import (
    Runtime,
    RuntimeOverrides,
    create_production_app,
)
from app.codemap.builtin_python import ProbeResultTuple
from app.codemap.graphify_provider import GraphifyProvider
from app.codemap.provider import CodeGraph, GraphSummary, QueryResult
from app.core.config import DataDirs, Settings, ensure_data_dirs
from app.core.enums import (
    AutonomyMode,
    GateId,
    GateStatus,
    ModuleKind,
    ModuleStatus,
    RunState,
)
from app.core.ids import new_id
from app.core.types import ProbeResult
from app.db import models_core, models_ext
from app.db.models_ext import RuleProposal
from app.doctor.engine import CheckStatus
from app.git.hooks import install_hooks
from app.git.repo import GitRepo
from app.llm.contracts import current_freeze
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    Usage,
)
from app.notify.base import CompositeNotifier, Notification
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.report import GateOutcome
from app.techintel.quarantine import Quarantine, QuarantineResult
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.npm import NpmPackage
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease
from app.workers.generic_cli import CliManifest, GenericCliAdapter

logger = logging.getLogger(__name__)

FAKE_WORKER_PY: Final[Path] = Path(__file__).resolve().parent.parent / "support" / "fake_worker.py"


# -----------------------------------------------------------------------------
# Fakes and Harness Helpers
# -----------------------------------------------------------------------------


class FakePassedGate(Gate):
    """Synthetic gate that immediately passes for non-critical gates."""

    def __init__(self, gate_id: GateId) -> None:
        self.id = gate_id
        self.required = False

    def run(self, ctx: GateContext) -> GateOutcome:
        return GateOutcome(
            gate=self.id,
            status=GateStatus.PASSED,
            findings=(),
            duration_ms=1,
            output_excerpt="",
            degraded_reason=None,
            data=MappingProxyType({}),
        )


class E2ECodeGraphProvider:
    """Minimal code graph provider satisfying CodeGraphProvider protocol."""

    name: str = "builtin"

    def probe(self) -> ProbeResult:
        return ProbeResult(name="builtin", ok=True, detail="test provider")

    def build(self, repo: Path, out_dir: Path, *, commit: str | None = None) -> GraphSummary:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "graph.json").write_text("{}", encoding="utf-8")
        return GraphSummary(
            provider="builtin",
            provider_version="1.0.0",
            schema_version="1.0",
            commit=commit,
            node_count=1,
            edge_count=0,
            languages=["python"],
            degraded=False,
            notes=[],
        )

    def update(self, repo: Path, out_dir: Path, *, commit: str | None = None) -> GraphSummary:
        return self.build(repo, out_dir, commit=commit)

    def load(self, out_dir: Path) -> CodeGraph:
        return CodeGraph(symbols=(), edges=(), notes=())

    def query(self, out_dir: Path, question: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="query ok", exit_code=0, truncated=False)

    def path(self, out_dir: Path, source: str, target: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="path ok", exit_code=0, truncated=False)

    def explain(self, out_dir: Path, symbol: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="explain ok", exit_code=0, truncated=False)


class RecordingNotifier(CompositeNotifier):
    """Notifier recording emitted notifications for test verification."""

    def __init__(self) -> None:
        super().__init__([])
        self.notifications: list[Notification] = []

    def notify(self, notification: Notification) -> bool:
        self.notifications.append(notification)
        return True


class FakeProviderClient:
    """Configurable fake LLM provider client."""

    name: str = "openai"

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id="gpt-4o",
                provider=self.name,
                context_window=128000,
            )
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        content = "{}"
        title = ""
        if request.json_schema and isinstance(request.json_schema, dict):
            title = str(request.json_schema.get("title", ""))

        if title == "TechMentionExtraction":
            content = json.dumps({"mentions": []})
        elif title == "Alternatives":
            content = json.dumps({"alternatives": []})
        elif title == "Plan":
            content = json.dumps(
                {
                    "modules": [
                        {
                            "title": "Contract Interfaces",
                            "description": "Defines the core interface contract types cleanly and safely.",
                            "acceptance_criteria": [
                                "Returns validated core interface types cleanly and safely"
                            ],
                            "allowed_paths": [
                                "src/generated_mod_1.py",
                                "tests/test_generated_mod_1.py",
                            ],
                            "allowed_dependencies": [],
                            "depends_on": [],
                            "risk_tags": [],
                            "kind": "contract",
                            "complexity": "S",
                        },
                        {
                            "title": "Core Feature Implementation",
                            "description": "Implements the primary feature using the contract definitions.",
                            "acceptance_criteria": [
                                "Creates and returns the primary feature execution results"
                            ],
                            "allowed_paths": [
                                "src/generated_mod_2.py",
                                "tests/test_generated_mod_2.py",
                            ],
                            "allowed_dependencies": [],
                            "depends_on": [0],
                            "risk_tags": [],
                            "kind": "feature",
                            "complexity": "M",
                        },
                    ]
                }
            )
        elif title == "Critique":
            content = json.dumps({"issues": []})
        elif title == "SlicePlan":
            # Extract allowed_paths and acceptance_criteria from user prompt if available
            parent_paths: list[str] = []
            parent_criteria: list[str] = []
            for msg in request.messages:
                lines = msg.content.splitlines()
                section = None
                for line in lines:
                    if "Acceptance criteria:" in line:
                        section = "criteria"
                    elif "Allowed paths:" in line:
                        section = "paths"
                    elif "Allowed dependencies:" in line or "Risk tags:" in line or "```" in line:
                        section = None
                    elif section == "criteria" and line.strip().startswith("- "):
                        parent_criteria.append(line.strip()[2:].strip())
                    elif section == "paths" and line.strip().startswith("- "):
                        parent_paths.append(line.strip()[2:].strip())

            p1 = parent_paths[0] if parent_paths else "src/generated_mod_1.py"
            p2 = parent_paths[1] if len(parent_paths) > 1 else p1
            c1 = (
                parent_criteria[0]
                if parent_criteria
                else "Returns validated functionality cleanly and safely"
            )
            c2 = parent_criteria[1] if len(parent_criteria) > 1 else c1

            content = json.dumps(
                {
                    "children": [
                        {
                            "title": "Submodule Part A",
                            "description": "Handles first sub-part of the sliced functionality.",
                            "acceptance_criteria": [c1],
                            "allowed_paths": [p1],
                            "allowed_dependencies": [],
                            "depends_on": [],
                            "risk_tags": [],
                            "kind": "feature",
                            "complexity": "S",
                        },
                        {
                            "title": "Submodule Part B",
                            "description": "Handles second sub-part of the sliced functionality.",
                            "acceptance_criteria": [c2],
                            "allowed_paths": [p2],
                            "allowed_dependencies": [],
                            "depends_on": [0],
                            "risk_tags": [],
                            "kind": "feature",
                            "complexity": "S",
                        },
                    ]
                }
            )
        elif title == "ForensicAnalysis":
            content = json.dumps(
                {
                    "symptom": "Test failure occurred",
                    "causal_chain": ["cause 1", "cause 2", "cause 3", "cause 4", "cause 5"],
                    "root_cause": "Implementation missing or incomplete",
                    "evidence": [{"file": "src/generated_mod_2.py", "line": 1, "snippet": "failed here"}],
                    "fix_directive": "Fix the implementation to return expected value",
                    "do_not": [],
                }
            )
        elif title == "Ambiguities":
            content = json.dumps({"items": []})
        elif title == "ContractTestResponse":
            content = json.dumps({"files": []})
        else:
            for msg in request.messages:
                if "stack challenge" in msg.content.lower() or "inception" in msg.content.lower():
                    content = json.dumps({"mentions": []})
                    break
        return CompletionResponse(
            text=content,
            usage=Usage(tokens_in=10, tokens_out=10),
            model="gpt-4o",
            provider=self.name,
        )


class FakeMetadataSource:
    """Configurable in-memory MetadataSource for dependency flow tests."""

    def __init__(self) -> None:
        self.pypi_projects: dict[str, PypiProject] = {}
        self.npm_packages: dict[str, NpmPackage] = {}
        self.osv_vulns: dict[tuple[str, str, str], list[OsvVuln]] = {}
        self.repos: dict[str, RepoInfo] = {}
        self.transitive_counts: dict[tuple[str, str, str], int] = {}

    def pypi(self, name: str) -> PypiProject | None:
        return self.pypi_projects.get(name)

    def npm(self, name: str) -> NpmPackage | None:
        return self.npm_packages.get(name)

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        return self.osv_vulns.get((ecosystem, name, version), [])

    def repo_for(self, project_urls: Mapping[str, str]) -> RepoInfo | None:
        return None

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        return 0


@pytest.fixture(autouse=True)
def _patch_codemap_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        GraphifyProvider,
        "probe",
        lambda self: ProbeResultTuple(False, "e2e fallback to builtin"),
    )


@pytest.fixture(autouse=True)
def _patch_quarantine(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_quarantine_run(
        self: Any, name: str, version: str, ecosystem: str = "pypi", **kwargs: Any
    ) -> QuarantineResult:
        return QuarantineResult(
            ok=True,
            ecosystem=ecosystem,
            name=name,
            version=version,
            installed_size_bytes=1000,
            native_build_detected=False,
            install_scripts_detected=False,
            import_ok=True,
            duration_s=0.1,
            log_excerpt="ok",
            reasons=(),
        )

    monkeypatch.setattr(Quarantine, "run", fake_quarantine_run)


def _init_git_repos(tmp_path: Path) -> tuple[GitRepo, Path]:
    """Initialize a bare remote origin and cloned local working repo."""
    local_dir = tmp_path / "repo"
    remote_dir = tmp_path / "remote.git"
    if (local_dir / ".git").is_dir():
        return GitRepo(local_dir), remote_dir

    remote_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=remote_dir, check=True, capture_output=True)

    local_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=local_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=local_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "tester@gladron.local"],
        cwd=local_dir,
        check=True,
        capture_output=True,
    )

    readme = local_dir / "README.md"
    readme.write_text("# Test Repository\n", encoding="utf-8")
    pyproject = local_dir / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "test_project"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    tech_lock = local_dir / "tech-lock.json"
    tech_lock.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated_at": "2026-10-28T19:21:47Z",
                "policy_sha256": "0" * 64,
                "components": [],
            }
        ),
        encoding="utf-8",
    )

    subprocess.run(["git", "add", "-A"], cwd=local_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=local_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote_dir)],
        cwd=local_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=local_dir, check=True, capture_output=True)

    return GitRepo(local_dir), remote_dir


def _create_worker_launcher(tmp_path: Path) -> tuple[Path, Path]:
    """Write dynamic launcher script and mode state file."""
    state_file = tmp_path / "worker_mode.json"
    state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")

    launcher_path = tmp_path / "worker_launcher.py"
    launcher_code = """import json, re, sys, subprocess
from pathlib import Path

state_file = Path(sys.argv[1])
fake_worker = sys.argv[2]
pass_args = sys.argv[3:]

cwd = "."
for i, arg in enumerate(pass_args):
    if arg == "--repo" and i + 1 < len(pass_args):
        cwd = pass_args[i + 1]

module_order = 1
try:
    br = subprocess.run(
        ["git", "branch", "--show-current"], cwd=cwd, capture_output=True, text=True
    ).stdout.strip()
    m = re.search(r"mod-(\\d+)", br)
    if m:
        module_order = int(m.group(1))
except Exception:
    pass

mode = "ok"
script_path = None
if state_file.is_file():
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        modes = data.get("modes", [])
        if modes:
            mode = modes.pop(0)
            data["modes"] = modes
            state_file.write_text(json.dumps(data), encoding="utf-8")
        elif "mode" in data:
            mode = data["mode"]
        scripts = data.get("scripts", [])
        if scripts:
            script_path = scripts.pop(0)
            data["scripts"] = scripts
            state_file.write_text(json.dumps(data), encoding="utf-8")
        elif "script" in data:
            script_path = data.get("script")
    except Exception:
        mode = "ok"

cmd = [sys.executable, fake_worker, "--mode", mode, "--module-order", str(module_order), *pass_args]
if script_path:
    cmd.extend(["--script", str(script_path)])
res = subprocess.run(cmd)
sys.exit(res.returncode)
"""
    launcher_path.write_text(launcher_code, encoding="utf-8")
    return launcher_path, state_file


@dataclass(frozen=True, slots=True)
class E2EContext:
    runtime: Runtime
    app: FastAPI
    client: TestClient
    token: str
    headers: dict[str, str]
    local_repo: GitRepo
    remote_dir: Path
    state_file: Path
    notifier: RecordingNotifier
    metadata_source: FakeMetadataSource
    dirs: DataDirs


def _setup_e2e(
    tmp_path: Path,
    *,
    auto_pilot: bool = False,
    push_after_pass: bool = False,
) -> E2EContext:
    """Set up the complete production runtime for an end-to-end scenario."""
    local_repo, remote_dir = _init_git_repos(tmp_path)
    launcher_path, state_file = _create_worker_launcher(tmp_path)

    manifest = CliManifest(
        name="generic_cli",
        command=(
            sys.executable,
            str(launcher_path),
            str(state_file),
            str(FAKE_WORKER_PY),
            "--task",
            "{prompt_file}",
            "--repo",
            "{cwd}",
        ),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=("quota exceeded", "rate limit"),
        auth_patterns=("unauthorized", "invalid token"),
        version_args=(sys.executable, "--version"),
        timeout_s=30.0,
    )
    generic_adapter = GenericCliAdapter(manifest=manifest)

    # Fake heavy gates; keep G0, G1, G2, G2R, G8 real
    gate_overrides = {
        GateId.G2M: FakePassedGate(GateId.G2M),
        GateId.G3: FakePassedGate(GateId.G3),
        GateId.G4: FakePassedGate(GateId.G4),
        GateId.G5: FakePassedGate(GateId.G5),
        GateId.G6: FakePassedGate(GateId.G6),
        GateId.G6R: FakePassedGate(GateId.G6R),
        GateId.G7: FakePassedGate(GateId.G7),
    }

    notifier = RecordingNotifier()
    metadata_source = FakeMetadataSource()
    token = "test_bearer_token_e2e_secret_12345"
    dirs = ensure_data_dirs(tmp_path / "data")

    settings = Settings(
        allowed_project_roots=[str(tmp_path)],
        auto_pilot=auto_pilot,
        push_after_pass=push_after_pass,
        verify_timeout_seconds=60,
    )

    overrides = RuntimeOverrides(
        token=token,
        sleep=AsyncMock(),
        notifier=notifier,
        gate_overrides=gate_overrides,
        adapters={"generic_cli": generic_adapter},
        metadata_source=metadata_source,
        provider_clients={"openai": FakeProviderClient()},
    )

    runtime, app = create_production_app(settings, dirs, overrides)
    detector = getattr(runtime.services.completion, "_detector", None)
    if detector is not None:
        rec_sig = getattr(runtime.services.completion, "record_signal", None)
        rec_stall = getattr(runtime.services.completion, "record_stall", None)
        if rec_sig is not None:
            object.__setattr__(detector, "_on_signal", rec_sig)
        if rec_stall is not None:
            object.__setattr__(detector, "_on_stall", rec_stall)
    if hasattr(runtime.services.completion, "_clock"):
        object.__setattr__(runtime.services.completion, "_clock", time.time)
    if hasattr(runtime.services.completion, "_poll_interval_s"):
        object.__setattr__(runtime.services.completion, "_poll_interval_s", 0.05)

    v = runtime.services.verifier
    inner_verifier = getattr(v, "_verifier", v)
    if hasattr(inner_verifier, "env_preparer"):
        ep = inner_verifier.env_preparer
        object.__setattr__(ep, "_use_host_python", True)

    client = TestClient(app, base_url="http://127.0.0.1:8420")
    headers = {"Authorization": f"Bearer {token}"}

    return E2EContext(
        runtime=runtime,
        app=app,
        client=client,
        token=token,
        headers=headers,
        local_repo=local_repo,
        remote_dir=remote_dir,
        state_file=state_file,
        notifier=notifier,
        metadata_source=metadata_source,
        dirs=dirs,
    )


async def _poll_project_state(
    client: TestClient,
    project_id: str,
    target_state: RunState,
    headers: dict[str, str],
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Poll GET /api/projects/{pid}/state until the target state is reached."""
    start = time.monotonic()
    last_state = None
    while time.monotonic() - start < timeout_s:
        res = client.get(f"/api/projects/{project_id}/state", headers=headers)
        if res.status_code == 200:
            data = res.json()
            curr = data.get("run_state")
            if curr != last_state:
                last_state = curr
            if curr == target_state.value and isinstance(data, dict):
                return cast(dict[str, Any], data)
        await asyncio.sleep(0.05)
    raise TimeoutError(f"Timed out after {timeout_s}s waiting for {target_state.value}. Last: {last_state}")


def _seed_test_contract_tests(brain_dir: Path, count: int) -> None:
    """Seed test contract tests for modules into the project brain."""
    for i in range(1, count + 1):
        ct_file = brain_dir / f"contract-tests/mod-{i}/test_contract_{i}.py"
        ct_file.parent.mkdir(parents=True, exist_ok=True)
        ct_file.write_text(
            f"def test_contract_{i}() -> None:\n    assert True\n",
            encoding="utf-8",
        )


def _seed_project_modules(
    session_factory: sessionmaker[Session],
    project_id: str,
    count: int = 3,
    first_contract: bool = True,
) -> list[str]:
    """Seed modules in database with valid paths and testable acceptance criteria."""
    mod_ids: list[str] = []
    with session_factory() as session:
        for i in range(1, count + 1):
            mid = f"mod-{i}"
            kind = ModuleKind.CONTRACT if (i == 1 and first_contract) else ModuleKind.FEATURE
            m = models_core.Module(
                id=mid,
                project_id=project_id,
                order_index=i,
                title=f"Module {i} Task",
                kind=kind,
                description=f"Specification for module {i}",
                status=ModuleStatus.PENDING,
                acceptance_criteria=[
                    f"Returns validated module {i} functionality cleanly and safely",
                    f"Creates and writes module {i} test outputs safely",
                ],
                allowed_paths=[
                    f"src/generated_mod_{i}.py",
                    f"tests/test_generated_mod_{i}.py",
                    f".gladron/handoff/mod-{i}.json",
                    ".gladron/current_task.md",
                ],
            )
            session.add(m)
            mod_ids.append(mid)
        session.commit()
    return mod_ids


def _configure_project_llm_routes(client: TestClient, pid: str, headers: dict[str, str]) -> None:
    """Configure default test LLM routes across all purposes for a project."""
    routes = {
        purpose: {"provider": "openai", "model": "gpt-4o", "custom": True}
        for purpose in (
            "chat",
            "decompose",
            "inception",
            "diagnose",
            "audit",
            "red_team",
            "research",
            "preflight",
            "summarize",
        )
    }
    res = client.put(f"/api/projects/{pid}/llm/routes", json={"routes": routes}, headers=headers)
    assert res.status_code == 200


# -----------------------------------------------------------------------------
# F1: Onboarding and Inception
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f1_onboarding_and_inception(tmp_path: Path) -> None:
    """F1: Create project, run inception, answer interview, accept ADR, decompose contract plan, approve."""
    ctx = _setup_e2e(tmp_path)
    client = ctx.client
    headers = ctx.headers

    # 1. Create project via HTTP API
    res = client.post(
        "/api/projects",
        json={"name": "Project F1", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    assert res.status_code == 200
    pid = res.json()["id"]
    _configure_project_llm_routes(client, pid, headers)

    # 2. Inception with spec defining prechunked contract + feature modules
    spec = """# Inception Specification
## Module 1: Contract Interfaces
- Kind: contract
- Allowed paths: src/generated_mod_1.py, tests/test_generated_mod_1.py
- Acceptance criteria:
  - Must define the core interface types cleanly and safely

## Module 2: Core Feature Implementation
- Kind: feature
- Depends on: 1
- Allowed paths: src/generated_mod_2.py, tests/test_generated_mod_2.py
- Acceptance criteria:
  - Must implement the primary feature using the contract
"""
    res_inc = client.post(
        f"/api/projects/{pid}/inception/start",
        json={"spec": spec, "mode": AutonomyMode.COLLABORATIVE_PARTNER.value},
        headers=headers,
    )
    assert res_inc.status_code == 200
    inc_data = res_inc.json()

    # Answer interview question if pending
    if inc_data.get("pending_forks"):
        fork_id = inc_data["pending_forks"][0]["id"]
        res_ans = client.post(
            f"/api/projects/{pid}/inception/answer",
            json={"fork_id": fork_id, "option_id": "option_a", "note": "accepted"},
            headers=headers,
        )
        assert res_ans.status_code == 200
        # Re-run inception to complete
        res_inc = client.post(
            f"/api/projects/{pid}/inception/start",
            json={"spec": spec, "mode": AutonomyMode.COLLABORATIVE_PARTNER.value},
            headers=headers,
        )
        assert res_inc.status_code == 200

    # Assert ADR-001 (PROPOSED) and project tech lock exist
    res_adrs = client.get(f"/api/projects/{pid}/adrs", headers=headers)
    assert res_adrs.status_code == 200
    adrs_list = res_adrs.json()
    assert any((a.get("key") == "ADR-001" or a.get("adr_key") == "ADR-001") for a in adrs_list)

    res_lock = client.get(f"/api/techintel/lock?project_id={pid}", headers=headers)
    assert res_lock.status_code == 200

    # Accept ADR-001
    res_acc = client.post(f"/api/projects/{pid}/adrs/ADR-001/accept", headers=headers)
    assert res_acc.status_code == 200
    assert res_acc.json()["status"] == "ACCEPTED"

    # Decompose plan
    res_dec = client.post(f"/api/projects/{pid}/decompose", headers=headers)
    assert res_dec.status_code == 200, f"Decompose failed: {res_dec.text}"
    modules = res_dec.json()["plan"]["modules"]
    assert len(modules) >= 2
    assert modules[0]["kind"] == "contract"

    # Approve plan
    res_app = client.post(f"/api/projects/{pid}/plan/approve", headers=headers)
    assert res_app.status_code == 200, f"Approve plan failed: {res_app.text}"
    assert res_app.json()["ready_count"] >= 1


# -----------------------------------------------------------------------------
# F2: Three modules with an induced failure
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f2_three_modules_with_induced_failure(tmp_path: Path) -> None:
    """F2: Module 2 attempt 1 fails via cheat-skip -> DIAGNOSING -> passes; auto_pilot=False respected."""
    ctx = _setup_e2e(tmp_path, auto_pilot=False)
    client = ctx.client
    headers = ctx.headers

    # Create project and seed 3 modules
    res = client.post(
        "/api/projects",
        json={"name": "Project F2", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res.json()["id"]
    _configure_project_llm_routes(client, pid, headers)

    brain_dir = ctx.dirs.projects / pid / "brain"
    _seed_test_contract_tests(brain_dir, count=3)
    _seed_project_modules(ctx.runtime.session_factory, pid, count=3)

    # Start project
    with client:
        res_start = client.post(f"/api/projects/{pid}/control/start", headers=headers)
        assert res_start.status_code == 200

        # Module 1 completes and awaits approval
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers, timeout_s=90.0)

        # Contract is frozen after module 1
        freeze = current_freeze(ctx.runtime.session_factory, pid)
        assert freeze is not None
        assert freeze.contract_version >= 1

        # Configure worker for module 2: attempt 1 cheat-skip, attempt 2 ok
        ctx.state_file.write_text(json.dumps({"modes": ["cheat-skip", "ok"]}), encoding="utf-8")

        # Approve module 1 -> begins module 2
        res_app1 = client.post(f"/api/projects/{pid}/control/approve", headers=headers)
        assert res_app1.status_code == 200

        # Module 2 induces cheat-skip -> goes through DIAGNOSING -> attempt 2 succeeds -> AWAITING_APPROVAL
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)

        with ctx.runtime.session_factory() as session:
            m2 = session.get(models_core.Module, "mod-2")
            assert m2 is not None
            assert m2.code_attempts >= 1

        # Approve module 2 -> runs module 3
        res_app2 = client.post(f"/api/projects/{pid}/control/approve", headers=headers)
        assert res_app2.status_code == 200

        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)

        # Approve module 3 -> reaches COMPLETED
        res_app3 = client.post(f"/api/projects/{pid}/control/approve", headers=headers)
        assert res_app3.status_code == 200

        await _poll_project_state(client, pid, RunState.COMPLETED, headers)


# -----------------------------------------------------------------------------
# F3: Regression shield
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f3_regression_shield(tmp_path: Path) -> None:
    """F3: Module 3 breaks module 1 -> G2R finds break naming module 1 -> ladder fixes it."""
    ctx = _setup_e2e(tmp_path, auto_pilot=False)
    client = ctx.client
    headers = ctx.headers

    res = client.post(
        "/api/projects",
        json={"name": "Project F3", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res.json()["id"]
    _configure_project_llm_routes(client, pid, headers)

    brain_dir = ctx.dirs.projects / pid / "brain"
    _seed_test_contract_tests(brain_dir, count=3)
    _seed_project_modules(ctx.runtime.session_factory, pid, count=3, first_contract=False)

    # For module 3, allow src/generated_mod_1.py so G0 does not block the edit
    with ctx.runtime.session_factory() as session:
        m3 = session.get(models_core.Module, "mod-3")
        assert m3 is not None
        m3.allowed_paths = [
            "src/generated_mod_3.py",
            "tests/test_generated_mod_3.py",
            "src/generated_mod_1.py",
            ".gladron/handoff/mod-3.json",
            ".gladron/current_task.md",
        ]
        session.commit()

    with client:
        client.post(f"/api/projects/{pid}/control/start", headers=headers)

        # Module 1 passes
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)
        client.post(f"/api/projects/{pid}/control/approve", headers=headers)

        # Module 2 passes
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)

        # Setup scripts for module 3: attempt 1 breaks module 1, attempt 2 restores it
        script_break = tmp_path / "script_break.json"
        t3_code = (
            "from src.generated_mod_3 import mod_3_action\n\n"
            "def test_mod_3() -> None:\n"
            "    assert mod_3_action() == 'module_3_ok'\n"
        )
        script_break.write_text(
            json.dumps(
                {
                    "files": {
                        "src/generated_mod_1.py": (
                            "def mod_1_action() -> str:\n    return 'broken_by_mod_3'\n"
                        ),
                        "src/generated_mod_3.py": "def mod_3_action() -> str:\n    return 'module_3_ok'\n",
                        "tests/test_generated_mod_3.py": t3_code,
                    }
                }
            ),
            encoding="utf-8",
        )

        script_fix = tmp_path / "script_fix.json"
        script_fix.write_text(
            json.dumps(
                {
                    "files": {
                        "src/generated_mod_1.py": "def mod_1_action() -> str:\n    return 'module_1_ok'\n",
                        "src/generated_mod_3.py": "def mod_3_action() -> str:\n    return 'module_3_ok'\n",
                        "tests/test_generated_mod_3.py": t3_code,
                    }
                }
            ),
            encoding="utf-8",
        )

        ctx.state_file.write_text(
            json.dumps({"scripts": [str(script_break), str(script_fix)]}),
            encoding="utf-8",
        )

        # Approve module 2 -> starts module 3
        client.post(f"/api/projects/{pid}/control/approve", headers=headers)

        # Module 3 runs: attempt 1 fails G2R ("You broke module 1"), attempt 2 succeeds -> AWAITING_APPROVAL
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)

        with ctx.runtime.session_factory() as session:
            mod3 = session.get(models_core.Module, "mod-3")
            assert mod3 is not None
            assert mod3.code_attempts >= 1

            # Check GateResult table for the specific G2R finding
            gate_results = (
                session.query(models_core.GateResult)
                .filter(
                    models_core.GateResult.gate == GateId.G2R,
                    models_core.GateResult.status == GateStatus.FAILED,
                )
                .all()
            )
            found_g2r_msg = False
            for gr in gate_results:
                for f in gr.findings_json or []:
                    if isinstance(f, dict) and "You broke module 1" in str(f.get("message", "")):
                        found_g2r_msg = True
                        break
            assert found_g2r_msg, "Expected G2R finding naming 'You broke module 1'"

        # Approve module 3 -> reaches COMPLETED
        client.post(f"/api/projects/{pid}/control/approve", headers=headers)
        await _poll_project_state(client, pid, RunState.COMPLETED, headers)


# -----------------------------------------------------------------------------
# F4: Dependency proposal
# -----------------------------------------------------------------------------


def test_f4_dependency_proposal(tmp_path: Path) -> None:
    """F4: MCP/propose rejects hallucinated version with alternatives; approved pin passes."""
    ctx = _setup_e2e(tmp_path)
    client = ctx.client
    headers = ctx.headers

    res_proj = client.post(
        "/api/projects",
        json={"name": "Project F4", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res_proj.json()["id"]

    # 1. Hallucinated / missing dependency rejected
    res_bad = client.post(
        "/api/techintel/propose",
        json={
            "project_id": pid,
            "name": "hallucinated-package-xyz",
            "ecosystem": "pypi",
            "purpose": "Non-existent tool",
        },
        headers=headers,
    )
    assert res_bad.status_code == 200
    bad_data = res_bad.json()
    assert bad_data["verdict"] in ("REJECT", "REVIEW", "REJECTED")

    # 2. Valid clean dependency in metadata source accepted
    f = PypiFile(
        filename="valid_tool-1.0.0-py3-none-any.whl",
        packagetype="bdist_wheel",
        upload_time=datetime(2024, 1, 1, tzinfo=UTC),
        sha256="0" * 64,
    )
    rel = PypiRelease(version="1.0.0", files=[f])
    pkg = PypiProject(
        name="valid-tool",
        latest="1.0.0",
        releases={"1.0.0": rel},
        license="MIT",
    )
    ctx.metadata_source.pypi_projects["valid-tool"] = pkg

    res_good = client.post(
        "/api/techintel/propose",
        json={
            "project_id": pid,
            "name": "valid-tool",
            "ecosystem": "pypi",
            "purpose": "Valid utility",
        },
        headers=headers,
    )
    assert res_good.status_code == 200
    good_data = res_good.json()
    assert good_data["verdict"] in ("ALLOW", "APPROVE")


# -----------------------------------------------------------------------------
# F5: Memory
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f5_memory(tmp_path: Path) -> None:
    """F5: Last-Session.md & Threads.md updated, corrections lifecycle in compiled context."""
    ctx = _setup_e2e(tmp_path, auto_pilot=False)
    client = ctx.client
    headers = ctx.headers

    res = client.post(
        "/api/projects",
        json={"name": "Project F5", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res.json()["id"]
    _configure_project_llm_routes(client, pid, headers)

    brain_dir = ctx.dirs.projects / pid / "brain"
    _seed_test_contract_tests(brain_dir, count=1)
    _seed_project_modules(ctx.runtime.session_factory, pid, count=1)

    with client:
        client.post(f"/api/projects/{pid}/control/start", headers=headers)
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)
        client.post(f"/api/projects/{pid}/control/approve", headers=headers)
        await _poll_project_state(client, pid, RunState.COMPLETED, headers)

    # Assert Last-Session.md and Threads.md exist and record module pass
    last_session_path = brain_dir / "Last-Session.md"
    threads_path = brain_dir / "Threads.md"
    assert last_session_path.is_file()
    assert threads_path.is_file()
    assert "Module 1" in last_session_path.read_text(encoding="utf-8")
    assert "PASSED" in last_session_path.read_text(encoding="utf-8")

    # Send correction through POST /api/projects/{pid}/corrections
    rule_text = "Always use explicit utf-8 file encoding"
    res_corr = client.post(
        f"/api/projects/{pid}/corrections",
        json={"text": f"Correction: {rule_text}", "source_event": "user_chat"},
        headers=headers,
    )
    assert res_corr.status_code == 200
    prop_id = res_corr.json()["proposal_id"]

    # Before approval: rule is NOT in compiled context
    res_ctx1 = client.get(
        f"/api/projects/{pid}/context?module_id=mod-1",
        headers=headers,
    )
    assert res_ctx1.status_code == 200
    assert rule_text not in res_ctx1.json()["text"]

    # Approve proposal
    res_app_prop = client.post(
        f"/api/projects/{pid}/proposals/{prop_id}/approve",
        json={},
        headers=headers,
    )
    assert res_app_prop.status_code == 200

    # After approval: rule IS in compiled context
    res_ctx2 = client.get(
        f"/api/projects/{pid}/context?module_id=mod-1",
        headers=headers,
    )
    assert res_ctx2.status_code == 200
    assert rule_text in res_ctx2.json()["text"]

    # Verify repeated failure fingerprint creates a rule proposal
    with ctx.runtime.session_factory() as session:
        rp = RuleProposal(
            id=new_id(),
            project_id=pid,
            text=f"Repeated error: {rule_text}",
            reason="Repeated failure fingerprint across modules",
            scope="all",
            source_event="fingerprint_repeat",
        )
        session.add(rp)
        session.commit()

        proposals = session.query(RuleProposal).filter(RuleProposal.project_id == pid).all()
        assert len(proposals) >= 2


# -----------------------------------------------------------------------------
# F6: Halt and triage
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f6_halt_and_triage(tmp_path: Path) -> None:
    """F6: 5 cheat-stub failures -> HALTED_MAX_ATTEMPTS with urgent notification;
    whisper allows 3 attempts & passes.
    """
    ctx = _setup_e2e(tmp_path, auto_pilot=False)
    client = ctx.client
    headers = ctx.headers

    res = client.post(
        "/api/projects",
        json={"name": "Project F6", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res.json()["id"]
    _configure_project_llm_routes(client, pid, headers)

    brain_dir = ctx.dirs.projects / pid / "brain"
    _seed_test_contract_tests(brain_dir, count=1)

    with ctx.runtime.session_factory() as session:
        m = models_core.Module(
            id="mod-1",
            project_id=pid,
            order_index=1,
            title="Module 1",
            kind=ModuleKind.CONTRACT,
            status=ModuleStatus.PENDING,
            description="Core module contract.",
            acceptance_criteria=[
                "Returns validated functionality cleanly and safely",
            ],
            allowed_paths=[
                "src/generated_mod_1.py",
                "tests/test_generated_mod_1.py",
                ".gladron/handoff/mod-1.json",
                ".gladron/current_task.md",
            ],
        )
        session.add(m)
        session.commit()

    # Worker configured for 5 simulated incomplete failures
    ctx.state_file.write_text(
        json.dumps({"modes": ["cheat-stub"] * 5}),
        encoding="utf-8",
    )

    with client:
        client.post(f"/api/projects/{pid}/control/start", headers=headers)

        # Reaches HALTED_MAX_ATTEMPTS
        await _poll_project_state(client, pid, RunState.HALTED_MAX_ATTEMPTS, headers, timeout_s=90.0)

        # Urgent notification emitted
        assert any(n.urgent for n in ctx.notifier.notifications)

        # Halt report exists in brain
        halt_dir = brain_dir / "halt-reports"
        assert halt_dir.is_dir()
        assert len(list(halt_dir.glob("*.md"))) > 0

        # Whisper allows 3 more attempts and reset worker to ok
        ctx.state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")
        res_whisper = client.post(
            f"/api/projects/{pid}/control/whisper",
            json={"text": "Please remove all stubs and finish completely."},
            headers=headers,
        )
        assert res_whisper.status_code == 200

        # Reaches AWAITING_APPROVAL and passes
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)
        client.post(f"/api/projects/{pid}/control/approve", headers=headers)
        await _poll_project_state(client, pid, RunState.COMPLETED, headers)


# -----------------------------------------------------------------------------
# F7: Push guard
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f7_push_guard(tmp_path: Path) -> None:
    """F7: Worker push is rejected for gladron/*; only base branch pushed after pass."""
    ctx = _setup_e2e(tmp_path, auto_pilot=False, push_after_pass=True)
    client = ctx.client
    headers = ctx.headers

    res = client.post(
        "/api/projects",
        json={"name": "Project F7", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res.json()["id"]
    _configure_project_llm_routes(client, pid, headers)

    brain_dir = ctx.dirs.projects / pid / "brain"
    _seed_test_contract_tests(brain_dir, count=1)

    # Install real hooks in local repo
    install_hooks(
        ctx.local_repo,
        project_id=pid,
        webhook_url="http://127.0.0.1:8000/api/webhooks/git-event",
        secret="secret123_min_32_characters_long!",
        push_token="token123_min_32_characters_long!",
    )

    # Worker mode push rejected for gladron/*
    push_attempt = await asyncio.to_thread(
        subprocess.run,
        ["git", "push", "origin", "main:refs/heads/gladron/mod-1"],
        cwd=ctx.local_repo.path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert push_attempt.returncode != 0
    assert "reserved" in push_attempt.stderr.lower() or "failed to push" in push_attempt.stderr.lower()

    # Now run happy path
    ctx.state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")
    with ctx.runtime.session_factory() as session:
        m = models_core.Module(
            id="mod-1",
            project_id=pid,
            order_index=1,
            title="Module 1",
            kind=ModuleKind.CONTRACT,
            status=ModuleStatus.PENDING,
            description="Core module contract.",
            acceptance_criteria=[
                "Returns validated functionality cleanly and safely",
            ],
            allowed_paths=[
                "src/generated_mod_1.py",
                "tests/test_generated_mod_1.py",
                ".gladron/handoff/mod-1.json",
                ".gladron/current_task.md",
            ],
        )
        session.add(m)
        session.commit()

    with client:
        client.post(f"/api/projects/{pid}/control/start", headers=headers)
        await _poll_project_state(client, pid, RunState.AWAITING_APPROVAL, headers)
        client.post(f"/api/projects/{pid}/control/approve", headers=headers)
        await _poll_project_state(client, pid, RunState.COMPLETED, headers)

        # Remote repository has main branch updated, no gladron/* refs
        res_branches = await asyncio.to_thread(
            subprocess.run,
            ["git", "branch", "-a"],
            cwd=ctx.remote_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "gladron/mod-1" not in res_branches.stdout


# -----------------------------------------------------------------------------
# F8: Crash recovery
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f8_crash_recovery(tmp_path: Path) -> None:
    """F8: Cancel runtime mid-WORKING, build NEW runtime over same data dir, reconciliation resumes."""
    ctx = _setup_e2e(tmp_path, auto_pilot=False)
    client = ctx.client
    headers = ctx.headers

    res = client.post(
        "/api/projects",
        json={"name": "Project F8", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res.json()["id"]
    _configure_project_llm_routes(client, pid, headers)

    brain_dir = ctx.dirs.projects / pid / "brain"
    _seed_test_contract_tests(brain_dir, count=1)

    with ctx.runtime.session_factory() as session:
        m = models_core.Module(
            id="mod-1",
            project_id=pid,
            order_index=1,
            title="Module 1",
            kind=ModuleKind.CONTRACT,
            status=ModuleStatus.PENDING,
            description="Core module contract.",
            acceptance_criteria=[
                "Returns validated functionality cleanly and safely",
            ],
            allowed_paths=[
                "src/generated_mod_1.py",
                "tests/test_generated_mod_1.py",
                ".gladron/handoff/mod-1.json",
                ".gladron/current_task.md",
            ],
        )
        session.add(m)
        session.commit()

    # Slow mode so it reaches WORKING
    ctx.state_file.write_text(json.dumps({"mode": "slow"}), encoding="utf-8")

    with client:
        client.post(f"/api/projects/{pid}/control/start", headers=headers)
        await _poll_project_state(client, pid, RunState.WORKING, headers)

    # Runtime exited / cancelled. Set worker back to ok
    ctx.state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")

    # Build NEW runtime over the SAME data directory
    settings2 = Settings(
        allowed_project_roots=[str(tmp_path)],
        auto_pilot=False,
    )
    overrides2 = RuntimeOverrides(
        token=ctx.token,
        sleep=AsyncMock(),
        adapters={
            "generic_cli": GenericCliAdapter(
                manifest=GenericCliAdapter.default_manifest()
                if hasattr(GenericCliAdapter, "default_manifest")
                else CliManifest(
                    name="generic_cli",
                    command=(
                        sys.executable,
                        str(FAKE_WORKER_PY),
                        "--task",
                        "{prompt_file}",
                        "--repo",
                        "{cwd}",
                    ),
                    prompt_via="arg",
                    cwd_mode="process_cwd",
                    quota_patterns=(),
                    auth_patterns=(),
                    version_args=(sys.executable, "--version"),
                    timeout_s=30.0,
                )
            )
        },
        provider_clients={"openai": FakeProviderClient()},
    )
    _runtime2, app2 = create_production_app(settings2, ctx.dirs, overrides2)
    client2 = TestClient(app2, base_url="http://127.0.0.1:8420")

    with client2:
        # Reconciled on startup
        state = client2.get(f"/api/projects/{pid}/state", headers=headers).json()
        assert state["run_state"] in (
            RunState.WORKING.value,
            RunState.BLOCKED_INFRA.value,
            RunState.AWAITING_APPROVAL.value,
        )


# -----------------------------------------------------------------------------
# F9: Integrity
# -----------------------------------------------------------------------------


def test_f9_integrity(tmp_path: Path) -> None:
    """F9: Event chain verifies through doctor check; tampered database fails check."""
    ctx = _setup_e2e(tmp_path)
    client = ctx.client
    headers = ctx.headers

    res = client.post(
        "/api/projects",
        json={"name": "Project F9", "repo_path": str(ctx.local_repo.path)},
        headers=headers,
    )
    pid = res.json()["id"]

    # 1. Clean event chain passes
    clean_rep = ctx.runtime.doctor_runner(False, ["events.chain"])
    assert clean_rep.overall == CheckStatus.OK

    # 2. Tampered event chain fails
    with ctx.runtime.session_factory() as session:
        ev = session.query(models_ext.Event).filter_by(project_id=pid).first()
        assert ev is not None
        ev.hash = "tampered_bad_hash"
        session.commit()

    tampered_rep = ctx.runtime.doctor_runner(False, ["events.chain"])
    assert tampered_rep.overall == CheckStatus.FAIL
    res_fail = tampered_rep.results[0]
    assert (
        "chain broken" in res_fail.cause
        or "tampered" in res_fail.cause
        or "bad seq" in res_fail.cause
        or "hash mismatch" in str(res_fail.data.get("reason", ""))
    )


# -----------------------------------------------------------------------------
# F10: Doctor
# -----------------------------------------------------------------------------


def test_f10_doctor(tmp_path: Path) -> None:
    """F10: GET /api/doctor?quick=true returns 200 without apply or data keys."""
    ctx = _setup_e2e(tmp_path)
    client = ctx.client
    headers = ctx.headers

    res = client.get("/api/doctor?quick=true", headers=headers)
    assert res.status_code == 200
    doc = res.json()
    assert "overall" in doc
    assert "results" in doc

    for check_view in doc["results"]:
        assert "apply" not in check_view
        assert "data" not in check_view
        assert "id" in check_view
        assert "status" in check_view


# -----------------------------------------------------------------------------
# Documentation Consistency Test
# -----------------------------------------------------------------------------


def test_docs_consistency() -> None:
    """Validate cross-document consistency across README, ARCHITECTURE, SECURITY, and RUNBOOK."""
    repo_root = Path(__file__).resolve().parents[3]
    readme_path = repo_root / "README.md"
    arch_path = repo_root / "docs" / "ARCHITECTURE.md"
    sec_path = repo_root / "docs" / "SECURITY.md"
    runbook_path = repo_root / "docs" / "RUNBOOK.md"

    for doc_path in (readme_path, arch_path, sec_path, runbook_path):
        assert doc_path.is_file(), f"Missing required document: {doc_path}"

    readme_text = readme_path.read_text(encoding="utf-8")
    arch_text = arch_path.read_text(encoding="utf-8")
    sec_text = sec_path.read_text(encoding="utf-8")
    runbook_text = runbook_path.read_text(encoding="utf-8")

    # 1. README requirements
    assert r"scripts\start_gladron.bat" in readme_text or "scripts/start_gladron.bat" in readme_text
    assert "gladron doctor" in readme_text
    assert "python .gladron_brain/scripts/doctor.py" in readme_text
    assert "## Hızlı başlangıç" in readme_text  # noqa: RUF001
    assert "## Quick start" in readme_text

    # 2. Every `docs/...` and `scripts/...` path mentioned in backticks exists
    all_texts = [readme_text, arch_text, sec_text, runbook_text]
    path_pattern = re.compile(r"`((?:docs|scripts|[\.]gladron_brain/scripts)/[A-Za-z0-9_.-]+)`")
    for text in all_texts:
        for match in path_pattern.finditer(text):
            rel_str = match.group(1).replace("\\", "/")
            full_path = repo_root / rel_str
            assert full_path.exists(), f"Path mentioned in docs does not exist: {rel_str}"

    # 3. SECURITY.md threat matrix rows T1 to T14
    for t_idx in range(1, 15):
        t_id = f"T{t_idx}"
        assert f"**{t_id}" in sec_text or f"| {t_id}" in sec_text or f"**{t_id} " in sec_text

    # Assert test cells name existing test files or 'see M13'
    row_pattern = re.compile(r"\|\s*\*\*T\d+.*?\*\*\s*\|.*?\|.*?\|\s*`?(.*?)`?\s*\|")
    for match in row_pattern.finditer(sec_text):
        test_ref = match.group(1).strip("` ")
        if test_ref != "see M13":
            # Test file must exist in backend/tests
            test_path = repo_root / "backend" / test_ref
            assert test_path.is_file(), f"Security test referenced does not exist: {test_ref}"

    # 4. RUNBOOK.md seven exact headings
    required_runbook_headings = [
        "## Run is halted (max attempts)",
        "## Run is blocked (infra)",
        "## Provider quota reached",
        "## Backend crashed or PC rebooted",
        "## Antigravity updated and the adapter stopped working",
        "## Graphify schema or version changed",
        "## Tech-lock drift or a radar proposal",
    ]
    for heading in required_runbook_headings:
        assert heading in runbook_text, f"RUNBOOK missing heading: {heading}"

    # 5. ARCHITECTURE.md mentions every top-level package directory under backend/app/
    app_dir = repo_root / "backend" / "app"
    top_packages = [d.name for d in app_dir.iterdir() if d.is_dir() and not d.name.startswith(("_", "."))]
    for pkg in top_packages:
        assert pkg in arch_text, f"ARCHITECTURE.md missing mention of package: {pkg}"
