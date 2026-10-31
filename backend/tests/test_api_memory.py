"""Tests for memory API router, routers hook, and memory integration."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from starlette.testclient import TestClient

from app.api.memory import build_memory_router
from app.core.auth import TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.enums import AdrStatus, ModuleKind, ModuleStatus, ProposalKind
from app.db import models_core
from app.db.migrate import run_migrations
from app.db.session import make_engine, make_session_factory, session_scope
from app.main import create_app
from app.memory.adr import AdrDoc, AdrService, EnforceRules
from app.memory.brain_store import make_brain_for
from app.memory.context_builder import ContextBuilder
from app.memory.hook_engine import HookEngine
from app.memory.proposals import ProposalService
from app.memory.providers import default_providers
from app.memory.rules import RULE_CAP
from app.memory.telemetry import TelemetryStore

PID1: Final[str] = "11111111111111111111111111111111"
PID2: Final[str] = "22222222222222222222222222222222"
MID1: Final[str] = "M1.1"
MID2: Final[str] = "M2.1"


@dataclass(frozen=True, slots=True)
class MemoryEnv:
    client: TestClient
    headers: dict[str, str]
    dirs_root: Path
    adrs: AdrService
    proposals: ProposalService


@pytest.fixture
def env(tmp_path: Path) -> Generator[MemoryEnv, None, None]:
    data_dirs = ensure_data_dirs(tmp_path / "data")
    run_migrations(data_dirs.db_path)
    engine = make_engine(data_dirs.db_path)
    factory = make_session_factory(engine)

    with session_scope(factory) as s:
        p1 = models_core.Project(
            id=PID1,
            name="Test Project 1",
            target_repo_path=str(tmp_path / "repo1"),
        )
        s.add(p1)
        m1 = models_core.Module(
            id=MID1,
            project_id=PID1,
            order_index=1,
            title="Module 1",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.PASSED,
            description="Spec 1",
        )
        s.add(m1)

        p2 = models_core.Project(
            id=PID2,
            name="Test Project 2",
            target_repo_path=str(tmp_path / "repo2"),
        )
        s.add(p2)
        m2 = models_core.Module(
            id=MID2,
            project_id=PID2,
            order_index=1,
            title="Module 2",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.PASSED,
            description="Spec 2",
        )
        s.add(m2)

    brain_for = make_brain_for(data_dirs.projects)
    proposals = ProposalService(factory, brain_for=brain_for)
    adrs = AdrService(factory, brain_for=brain_for)
    hooks = HookEngine(session_factory=factory, brain_for=brain_for, proposals=proposals)
    telemetry = TelemetryStore(factory, brain_for=brain_for)
    providers = default_providers(
        brain_for=brain_for,
        adrs=adrs,
        session_factory=factory,
        protected_paths=lambda mid: (),
    )
    context_builder = ContextBuilder(providers)

    token_auth = TokenAuth()
    token = token_auth.token
    headers = {"Authorization": f"Bearer {token}"}

    router = build_memory_router(
        token_auth=token_auth,
        brain_for=brain_for,
        proposals=proposals,
        adrs=adrs,
        context_builder=context_builder,
        session_factory=factory,
        hooks=hooks,
        telemetry=telemetry,
    )

    app = create_app(
        settings=Settings(),
        token_auth=token_auth,
        routers=[router],
    )
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    yield MemoryEnv(
        client=client,
        headers=headers,
        dirs_root=data_dirs.root,
        adrs=adrs,
        proposals=proposals,
    )
    engine.dispose()


def test_routes_require_auth(env: MemoryEnv) -> None:
    """Every route in memory router returns 401 without authorization header."""
    paths_and_methods = [
        ("GET", f"/api/projects/{PID1}/brain/tree", None),
        ("GET", f"/api/projects/{PID1}/brain/file?path=Rules.md", None),
        ("GET", f"/api/projects/{PID1}/brain/rules", None),
        ("POST", f"/api/projects/{PID1}/brain/rules", {"text": "T", "reason": "R", "scope": "all"}),
        ("GET", f"/api/projects/{PID1}/proposals", None),
        ("POST", f"/api/projects/{PID1}/proposals/p1/approve", {}),
        ("POST", f"/api/projects/{PID1}/proposals/p1/reject", {"note": "n"}),
        ("POST", f"/api/projects/{PID1}/proposals/propose-archive", {"count": 5}),
        ("POST", f"/api/projects/{PID1}/corrections", {"text": "t", "source_event": "e"}),
        ("GET", f"/api/projects/{PID1}/adrs", None),
        ("GET", f"/api/projects/{PID1}/adrs/ADR-001", None),
        ("POST", f"/api/projects/{PID1}/adrs/ADR-001/accept", None),
        ("POST", f"/api/projects/{PID1}/adrs/ADR-001/reject", None),
        ("GET", f"/api/projects/{PID1}/context?module_id={MID1}", None),
        ("GET", f"/api/projects/{PID1}/telemetry/summary", None),
    ]
    for method, path, json_body in paths_and_methods:
        resp = env.client.get(path) if method == "GET" else env.client.post(path, json=json_body or {})
        assert resp.status_code == 401, f"Expected 401 for {method} {path}, got {resp.status_code}"


def test_invalid_and_unknown_project(env: MemoryEnv) -> None:
    """Invalid project ID returns 400, unknown project ID returns 404."""
    # Bad ID pattern -> 400
    resp_bad = env.client.get("/api/projects/not-a-valid-hex-id/brain/tree", headers=env.headers)
    assert resp_bad.status_code == 400
    assert resp_bad.json()["error"]["code"] == "VALIDATION_FAILURE"

    # Unknown 32-hex ID -> 404
    unknown_pid = "33333333333333333333333333333333"
    resp_unknown = env.client.get(f"/api/projects/{unknown_pid}/brain/tree", headers=env.headers)
    assert resp_unknown.status_code == 404
    assert resp_unknown.json()["error"]["code"] == "NOT_FOUND"


def test_brain_tree_and_file_and_cap(env: MemoryEnv) -> None:
    """Brain tree, file resolution, security checks, and 200 KB preview truncation."""
    # Tree
    resp_tree = env.client.get(f"/api/projects/{PID1}/brain/tree", headers=env.headers)
    assert resp_tree.status_code == 200
    files = resp_tree.json()["files"]
    assert "Rules.md" in files

    # File read
    resp_file = env.client.get(
        f"/api/projects/{PID1}/brain/file?path=Rules.md",
        headers=env.headers,
    )
    assert resp_file.status_code == 200
    doc = resp_file.json()
    assert doc["path"] == "Rules.md"
    assert doc["truncated"] is False
    assert "# Rules" in doc["content"]

    # Traversal escape -> 400
    resp_escape = env.client.get(
        f"/api/projects/{PID1}/brain/file?path=../outside.txt",
        headers=env.headers,
    )
    assert resp_escape.status_code == 400

    resp_drive = env.client.get(
        f"/api/projects/{PID1}/brain/file?path=C:/x.txt",
        headers=env.headers,
    )
    assert resp_drive.status_code == 400

    resp_locks = env.client.get(
        f"/api/projects/{PID1}/brain/file?path=.locks/test.lock",
        headers=env.headers,
    )
    assert resp_locks.status_code == 400

    # Missing file -> 404
    resp_missing = env.client.get(
        f"/api/projects/{PID1}/brain/file?path=nonexistent.txt",
        headers=env.headers,
    )
    assert resp_missing.status_code == 404

    # Large file preview cut to 200 KB
    brain_dir = env.dirs_root / "projects" / PID1 / "brain"
    big_file = brain_dir / "large.txt"
    big_file.write_text("A" * (210 * 1024), encoding="utf-8")

    resp_big = env.client.get(
        f"/api/projects/{PID1}/brain/file?path=large.txt",
        headers=env.headers,
    )
    assert resp_big.status_code == 200
    big_doc = resp_big.json()
    assert big_doc["truncated"] is True
    assert len(big_doc["content"]) == 200 * 1024


def test_rules_list_add_duplicate_and_cap(env: MemoryEnv) -> None:
    """Rules list, add user rule, duplicate rejection, cap 403, and file format verification."""
    # List rules initial
    resp_rules = env.client.get(f"/api/projects/{PID1}/brain/rules", headers=env.headers)
    assert resp_rules.status_code == 200
    assert resp_rules.json()["rules"] == []

    # Add rule
    resp_add = env.client.post(
        f"/api/projects/{PID1}/brain/rules",
        headers=env.headers,
        json={"text": "Always write docstrings.", "reason": "Clarity", "scope": "backend"},
    )
    assert resp_add.status_code == 200
    rule_doc = resp_add.json()
    assert rule_doc["rule_id"] == "R-001"
    assert rule_doc["source"] == "user"
    assert rule_doc["scope"] == "backend"

    # Verify Rules.md line formatting
    rules_file = env.dirs_root / "projects" / PID1 / "brain" / "Rules.md"
    rules_content = rules_file.read_text(encoding="utf-8")
    expected_line = (
        "- [R-001] **Rule:** Always write docstrings. "
        "**Reason:** Clarity **Scope:** backend **Source:** user **Added:**"
    )
    assert expected_line in rules_content

    # Duplicate rejection -> 400 with existing ID
    resp_dup = env.client.post(
        f"/api/projects/{PID1}/brain/rules",
        headers=env.headers,
        json={"text": "Always write docstrings.", "reason": "Redundant", "scope": "all"},
    )
    assert resp_dup.status_code == 400
    assert "R-001" in resp_dup.json()["error"]["message"]

    # Simulate cap reached (60 rules)
    lines = ["# Active rules\n"]
    lines.extend(
        f"- [R-{i:03d}] **Rule:** Synthetic rule {i}. "
        f"**Reason:** Test **Scope:** all **Source:** user **Added:** 2026-10-31\n"
        for i in range(1, RULE_CAP + 1)
    )
    rules_file.write_text("".join(lines), encoding="utf-8")

    # Add rule when at cap -> 403 PolicyViolation
    resp_cap = env.client.post(
        f"/api/projects/{PID1}/brain/rules",
        headers=env.headers,
        json={"text": "A completely novel rule that cannot fit.", "reason": "Cap test", "scope": "all"},
    )
    assert resp_cap.status_code == 403
    assert resp_cap.json()["error"]["code"] == "POLICY_VIOLATION"


def test_proposals_workflow(env: MemoryEnv) -> None:
    """Proposal list filter, approve, edit-then-approve, reject, double approve, and foreign rejection."""
    # Create proposal 1 for PID1
    p1 = env.proposals.create(
        project_id=PID1,
        kind=ProposalKind.RULE,
        text="Never swallow exceptions without logging.",
        reason="Traceability",
        source_event="code-review",
    )

    # Filter proposals
    resp_list = env.client.get(
        f"/api/projects/{PID1}/proposals?status=pending&kind=rule",
        headers=env.headers,
    )
    assert resp_list.status_code == 200
    items = resp_list.json()
    assert len(items) == 1
    assert items[0]["id"] == p1.id

    # Approve p1
    resp_app = env.client.post(
        f"/api/projects/{PID1}/proposals/{p1.id}/approve",
        headers=env.headers,
        json={},
    )
    assert resp_app.status_code == 200
    assert resp_app.json()["status"] == "APPROVED"

    # Double approve -> 400
    resp_double = env.client.post(
        f"/api/projects/{PID1}/proposals/{p1.id}/approve",
        headers=env.headers,
        json={},
    )
    assert resp_double.status_code == 400

    # Edit then approve p2
    p2 = env.proposals.create(
        project_id=PID1,
        kind=ProposalKind.RULE,
        text="Draft rule text to be edited.",
        reason="Refinement",
        source_event="review",
    )
    resp_edit = env.client.post(
        f"/api/projects/{PID1}/proposals/{p2.id}/approve",
        headers=env.headers,
        json={"text": "Refined rule text after edit.", "scope": "backend"},
    )
    assert resp_edit.status_code == 200
    assert resp_edit.json()["text"] == "Refined rule text after edit."
    assert resp_edit.json()["scope"] == "backend"

    # Reject p3
    p3 = env.proposals.create(
        project_id=PID1,
        kind=ProposalKind.RULE,
        text="Unnecessary guideline proposal.",
        reason="Noise",
        source_event="review",
    )
    resp_rej = env.client.post(
        f"/api/projects/{PID1}/proposals/{p3.id}/reject",
        headers=env.headers,
        json={"note": "Rejected as redundant."},
    )
    assert resp_rej.status_code == 200
    assert resp_rej.json()["status"] == "REJECTED"

    # Foreign proposal approve -> 404
    p_foreign = env.proposals.create(
        project_id=PID2,
        kind=ProposalKind.RULE,
        text="Proposal for foreign project.",
        reason="Cross-project test",
        source_event="test",
    )
    resp_for = env.client.post(
        f"/api/projects/{PID1}/proposals/{p_foreign.id}/approve",
        headers=env.headers,
        json={},
    )
    assert resp_for.status_code == 404

    # Propose archive
    resp_arch = env.client.post(
        f"/api/projects/{PID1}/proposals/propose-archive",
        headers=env.headers,
        json={"count": 5},
    )
    assert resp_arch.status_code == 200


def test_corrections_route_and_origin_guard(env: MemoryEnv) -> None:
    """Corrections route creates a proposal and client cannot supply origin field (422)."""
    # Happy path
    resp = env.client.post(
        f"/api/projects/{PID1}/corrections",
        headers=env.headers,
        json={"text": "Never use print for logging", "source_event": "chat"},
    )
    assert resp.status_code == 200
    doc = resp.json()
    assert doc["status"] == "proposal_created"
    assert doc["proposal_id"] is not None

    # Extra field 'origin' -> 422
    resp_extra = env.client.post(
        f"/api/projects/{PID1}/corrections",
        headers=env.headers,
        json={
            "text": "Never use print for logging",
            "source_event": "chat",
            "origin": "spoofed_origin",
        },
    )
    assert resp_extra.status_code == 422


def test_adrs_workflow(env: MemoryEnv) -> None:
    """ADR listing, detail with markdown, accept, reject, and illegal transitions."""
    # Create ADR
    adr_doc = AdrDoc(
        key="ADR-001",
        title="Architecture Decision One",
        status=AdrStatus.PROPOSED,
        date=datetime.now(UTC).date(),
        enforce=EnforceRules(forbidden_imports=("telnetlib",)),
        body_markdown="Decision details and context.",
    )
    doc = env.adrs.create(PID1, adr_doc)
    assert doc.key == "ADR-001"

    # List ADRs
    resp_list = env.client.get(f"/api/projects/{PID1}/adrs", headers=env.headers)
    assert resp_list.status_code == 200
    assert len(resp_list.json()) == 1

    # Detail ADR with markdown
    resp_get = env.client.get(f"/api/projects/{PID1}/adrs/ADR-001", headers=env.headers)
    assert resp_get.status_code == 200
    detail = resp_get.json()
    assert detail["key"] == "ADR-001"
    assert "markdown" in detail
    assert "id: ADR-001" in detail["markdown"]
    assert "Decision details and context." in detail["markdown"]

    # Accept ADR
    resp_accept = env.client.post(
        f"/api/projects/{PID1}/adrs/ADR-001/accept",
        headers=env.headers,
    )
    assert resp_accept.status_code == 200
    assert resp_accept.json()["status"] == "ACCEPTED"

    # Illegal transition: cannot reject an accepted ADR -> 400
    resp_illegal = env.client.post(
        f"/api/projects/{PID1}/adrs/ADR-001/reject",
        headers=env.headers,
    )
    assert resp_illegal.status_code == 400
    assert resp_illegal.json()["error"]["code"] == "VALIDATION_FAILURE"


def test_context_preview_and_budget(env: MemoryEnv) -> None:
    """Context preview returns identical text+sha256 on repeat calls, checks foreign module and budget."""
    url = f"/api/projects/{PID1}/context?module_id={MID1}&purpose=preview&budget_tokens=10000"
    resp1 = env.client.get(url, headers=env.headers)
    assert resp1.status_code == 200
    data1 = resp1.json()

    resp2 = env.client.get(url, headers=env.headers)
    assert resp2.status_code == 200
    data2 = resp2.json()

    assert data1["text"] == data2["text"]
    assert data1["sha256"] == data2["sha256"]
    assert data1["over_budget"] is False

    # Foreign module -> 404
    resp_foreign = env.client.get(
        f"/api/projects/{PID1}/context?module_id={MID2}&purpose=preview",
        headers=env.headers,
    )
    assert resp_foreign.status_code == 404

    # Nonexistent module -> 404
    resp_none = env.client.get(
        f"/api/projects/{PID1}/context?module_id=missing_mod&purpose=preview",
        headers=env.headers,
    )
    assert resp_none.status_code == 404

    # Budget out of range (< 100 or > 200000) -> 400
    resp_low = env.client.get(
        f"/api/projects/{PID1}/context?module_id={MID1}&budget_tokens=50",
        headers=env.headers,
    )
    assert resp_low.status_code == 400

    resp_high = env.client.get(
        f"/api/projects/{PID1}/context?module_id={MID1}&budget_tokens=300000",
        headers=env.headers,
    )
    assert resp_high.status_code == 400


def test_telemetry_summary(env: MemoryEnv) -> None:
    """Telemetry summary returns by_template and by_ladder_level aggregates."""
    resp = env.client.get(f"/api/projects/{PID1}/telemetry/summary", headers=env.headers)
    assert resp.status_code == 200
    doc = resp.json()
    assert "by_template" in doc
    assert "by_ladder_level" in doc


def test_validation_errors_no_echo(env: MemoryEnv) -> None:
    """Validation errors return 422 and do not echo secret input payload."""
    secret = "SUPER_SECRET_TOKEN_VALUE_XYZ"
    resp = env.client.post(
        f"/api/projects/{PID1}/proposals/propose-archive",
        headers=env.headers,
        json={"count": "invalid_int", "forbidden_field": secret},
    )
    assert resp.status_code == 422
    assert secret not in resp.text


def test_built_in_routes_preserved(env: MemoryEnv) -> None:
    """Mounting routers into create_app preserves /api/health and /api/ws/ticket."""
    resp_health = env.client.get("/api/health")
    assert resp_health.status_code == 200
    assert resp_health.json()["status"] == "ok"

    resp_ticket = env.client.post("/api/ws-ticket", headers=env.headers)
    assert resp_ticket.status_code == 200
    assert "ticket" in resp_ticket.json()


def test_user_actor_grep_scan() -> None:
    """Assert UserActor( is only instantiated in backend/app/api/*.py, actor.py, and nowhere else."""
    repo_root = Path(__file__).resolve().parents[2]
    app_dir = repo_root / "backend" / "app"

    instantiations: list[str] = []
    for py_file in app_dir.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        for line_no, line in enumerate(content.splitlines(), start=1):
            if "UserActor(" in line:
                rel = py_file.relative_to(app_dir).as_posix()
                instantiations.append(f"{rel}:{line_no}")

    # Check that any instantiation occurs only in app/api/*.py or app/memory/actor.py
    for match in instantiations:
        rel_path = match.split(":")[0]
        assert rel_path.startswith("api/") or rel_path == "memory/actor.py", (
            f"Forbidden UserActor instantiation in {match}"
        )
