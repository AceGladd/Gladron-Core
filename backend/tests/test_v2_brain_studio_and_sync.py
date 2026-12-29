"""Deterministic unit and integration tests for Gladron v2 sync compiler, Tech Radar, and Brain Studio."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

from starlette.testclient import TestClient

from app.api.brain_studio import build_brain_studio_router
from app.audit.phase_a import run_phase_a_scan
from app.audit.phase_b import apply_finding_patch, run_phase_b_audit
from app.brain_studio.pipeline import BrainStudioPipeline
from app.brain_studio.verifier import verify_project_live
from app.core.auth import TicketStore, TokenAuth
from app.core.edge_binary import resolve_edge_binary
from app.sync.companion import build_edge_mcp_args, check_companion_status
from app.sync.compiler import ALL_IDES, apply_sync, plan_sync
from app.sync.fleet import FleetManager


def test_sync_compiler_all_6_ides_and_trust_preservation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    # Trigger Cursor/Claude double-fire warning and CLAUDE.md pointer append
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    (repo / "CLAUDE.md").write_text("# Existing Claude instructions\n", encoding="utf-8")

    dry_run = plan_sync(repo, ALL_IDES)
    assert len(dry_run) > 10
    assert all(e.action == "create" for e in dry_run)

    edge_exe = resolve_edge_binary()
    res1 = apply_sync(repo, ALL_IDES, edge_binary_path=edge_exe)
    assert res1.ok is True
    assert res1.needs_codex_retrust is True
    assert any("duplicate hook firing" in w for w in res1.warnings)
    assert "@AGENTS.md" in (repo / "CLAUDE.md").read_text(encoding="utf-8")

    # Verify Antigravity
    ag_mcp = json.loads((repo / ".agents" / "mcp_config.json").read_text(encoding="utf-8"))
    assert len(ag_mcp["mcpServers"]["gladron_devbrain"]["eager"]) == 5
    ag_rule = (repo / ".agents" / "rules" / "gladron-core.md").read_bytes()
    assert len(ag_rule) < 24_000

    # Verify Codex
    codex_cfg = tomllib.loads((repo / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert codex_cfg["mcp_servers"]["gladron_devbrain"]["startup_timeout_sec"] == 30
    codex_tools = codex_cfg["mcp_servers"]["gladron_devbrain"]["enabled_tools"]
    assert "gladron_search_code" in codex_tools
    assert "gladron_read_outline" in codex_tools
    codex_hooks = json.loads((repo / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    for ev_name in ("SessionStart", "PreToolUse", "PostToolUse", "Stop", "SessionEnd"):
        cmd_win = codex_hooks["hooks"][ev_name][0]["hooks"][0]["commandWindows"]
        assert cmd_win.startswith('& "'), f"Codex commandWindows needs & prefix: {cmd_win}"

    # Verify Claude (no bypassPermissions / apiKeyHelper)
    claude_local = (repo / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    assert "Bash|PowerShell" in claude_local
    assert "onFailure" in claude_local
    assert "bypassPermissions" not in claude_local
    assert "apiKeyHelper" not in claude_local

    # Verify Gemini CLI (ms timeout + BeforeTool/AfterTool)
    gem = json.loads((repo / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert gem["mcpServers"]["gladron_devbrain"]["timeout"] == 30000
    assert "BeforeTool" in gem["hooks"]
    assert "AfterTool" in gem["hooks"]

    # Verify Cursor (failClosed: true + non-empty args)
    cur_mcp = json.loads((repo / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert len(cur_mcp["mcpServers"]["gladron_devbrain"]["args"]) > 0
    cur_hooks = json.loads((repo / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
    assert cur_hooks["version"] == 1
    assert cur_hooks["hooks"]["beforeShellExecution"][0]["failClosed"] is True

    # Verify OpenCode (mcp + environment + V2 Plugin.define)
    oc = json.loads((repo / "opencode.jsonc").read_text(encoding="utf-8"))
    assert "mcp" in oc and "mcpServers" not in oc
    assert "environment" in oc["mcp"]["gladron_devbrain"]
    assert "Plugin.define" in (repo / ".opencode" / "plugins" / "gladron-guard.ts").read_text(
        encoding="utf-8"
    )

    # Second run keeps .codex/hooks.json unchanged -> needs_codex_retrust is False
    res2 = apply_sync(repo, ALL_IDES, edge_binary_path=edge_exe)
    assert res2.needs_codex_retrust is False


def test_companion_helper_and_fleet_upgrade_preserves_lessons(tmp_path: Path) -> None:
    assert "--disable-code-search" in build_edge_mcp_args(tmp_path, companion_active=True)
    assert "--disable-code-search" not in build_edge_mcp_args(tmp_path, companion_active=False)
    stat = check_companion_status(configured_path=tmp_path / "missing-cbm")
    assert stat.installed is False

    repo = tmp_path / "fleet_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    fleet = FleetManager(state_dir=tmp_path / "state")
    proj = fleet.attach_project(repo, selected_ides=["antigravity", "claude"])
    edge_exe = resolve_edge_binary()
    apply_sync(repo, proj.selected_ides, edge_binary_path=edge_exe)

    # User edits Lessons.md
    lessons = repo / ".devbrain" / "Lessons.md"
    lessons.write_text("# Lessons\n\n- User curated lesson stays forever.\n", encoding="utf-8")

    upgraded = fleet.upgrade_all(edge_binary_path=edge_exe)
    assert proj.id in upgraded
    assert "User curated lesson stays forever." in lessons.read_text(encoding="utf-8")

    # Rollback restores from snapshot
    lessons.write_text("# Lessons\n\n- overwritten\n", encoding="utf-8")
    assert fleet.rollback_project(proj.id) is True
    assert "User curated lesson stays forever." in lessons.read_text(encoding="utf-8")


def test_phase_a_radar_multi_ecosystem_and_phase_b_readonly(tmp_path: Path) -> None:
    repo = tmp_path / "poly"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^19.3.0"}}),
        encoding="utf-8",
    )
    (repo / "Cargo.toml").write_text(
        '[package]\nname = "demo"\n[dependencies]\nserde = "1.0"\n', encoding="utf-8"
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["fastapi>=0.115"]\n', encoding="utf-8"
    )
    (repo / "App.csproj").write_text(
        '<Project><ItemGroup><PackageReference Include="Avalonia" Version="11.2.0" /></ItemGroup></Project>',
        encoding="utf-8",
    )
    (repo / "go.mod").write_text(
        "module example.com/demo\nrequire (\n\tgithub.com/pkg/errors v0.9.1\n)\n", encoding="utf-8"
    )
    (repo / "AGENTS.override.md").write_text("# Override\n", encoding="utf-8")
    wf = repo / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text("steps:\n  - run: pytest\n  - run: cargo build\n", encoding="utf-8")

    pa = run_phase_a_scan(repo, probe_tools=False)
    ecosystems = {d.ecosystem for d in pa.dependencies}
    assert {"npm", "crates.io", "pypi", "nuget", "go"}.issubset(ecosystems)
    hazard_ids = {h.id for h in pa.hazards}
    assert "hazard.agents_override_shadow" in hazard_ids
    assert "hazard.ci_order_ci" in hazard_ids

    pb = run_phase_b_audit(repo, pa)
    assert pb.read_only_enforced is True
    assert len(pb.findings) == len(pa.hazards)

    target_finding = next(f for f in pb.findings if f.file_path == "AGENTS.override.md")
    ok, msg = apply_finding_patch(repo, target_finding, replacement_content="# Merged\n")
    assert ok is True
    assert "Applied fix" in msg


def test_live_verifier_and_brain_studio_api(tmp_path: Path) -> None:
    repo = tmp_path / "live_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    edge_exe = resolve_edge_binary()
    assert edge_exe is not None

    apply_sync(repo, ["antigravity", "gemini"], edge_binary_path=edge_exe)
    ledger = verify_project_live(
        "proj1",
        repo,
        ["antigravity", "gemini"],
        edge_binary=edge_exe,
    )
    assert ledger.overall_status == "GREEN"
    by_id = {c.id: c.status for c in ledger.components}
    assert by_id["edge_binary"] == "GREEN"
    assert by_id["mcp_server"] == "GREEN"
    assert by_id["ide.antigravity"] == "GREEN"
    assert by_id["ide.gemini"] == "GREEN"

    fleet = FleetManager(state_dir=tmp_path / "api_state")
    pipeline = BrainStudioPipeline(fleet, edge_binary=edge_exe)
    from app.core.config import Settings
    from app.main import create_app

    tok = TokenAuth()
    tickets = TicketStore()
    router = build_brain_studio_router(
        token_auth=tok,
        ticket_store=tickets,
        fleet=fleet,
        pipeline=pipeline,
    )
    app = create_app(settings=Settings(), token_auth=tok, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    headers = {"Authorization": f"Bearer {tok.token}"}

    assert client.get("/api/brain/fleet").status_code == 401
    r_att = client.post(
        "/api/brain/projects/attach",
        headers=headers,
        json={"repo_root": str(repo), "selected_ides": ["antigravity"]},
    )
    assert r_att.status_code == 200
    pid = r_att.json()["id"]

    assert client.get("/api/brain/fleet", headers=headers).status_code == 200
    r_health = client.get(f"/api/brain/projects/{pid}/health", headers=headers)
    assert r_health.status_code == 200
    assert r_health.json()["project_id"] == pid
    # Health ledger persists across BrainStudioPipeline restarts
    pipeline2 = BrainStudioPipeline(fleet, edge_binary=edge_exe)
    assert pipeline2.get_health(pid) is not None
    assert client.get(f"/api/brain/projects/{pid}/tech-radar", headers=headers).status_code == 200
    assert client.get(f"/api/brain/projects/{pid}/memory", headers=headers).status_code == 200
    assert client.get(f"/api/brain/projects/{pid}/findings", headers=headers).status_code == 200
    assert client.get(f"/api/brain/projects/{pid}/hook-logs", headers=headers).status_code == 200
    assert client.get(f"/api/brain/projects/{pid}/mcp-inspect", headers=headers).status_code == 200
    assert client.delete(f"/api/brain/projects/{pid}", headers=headers).status_code == 200


def test_fleet_backup_excludes_runtime_and_sync_seeds_legacy_decisions(tmp_path: Path) -> None:
    repo = tmp_path / "decisions_repo"
    (repo / ".devbrain" / "knowledge").mkdir(parents=True)
    (repo / ".devbrain" / ".runtime").mkdir(parents=True)
    (repo / ".devbrain" / ".runtime" / "huge.log").write_text("x" * 10_000, encoding="utf-8")
    (repo / ".devbrain" / "knowledge" / "Decisions.md").write_text(
        "# Decisions Log\n\n- **ADR-001**: Keep SQLite indexes outside cloud sync.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    edge_exe = resolve_edge_binary()
    assert edge_exe is not None

    apply_sync(repo, ["antigravity"], edge_binary_path=edge_exe)
    root_decisions = (repo / ".devbrain" / "Decisions.md").read_text(encoding="utf-8")
    assert "ADR-001" in root_decisions

    fleet = FleetManager(state_dir=tmp_path / "fleet_state")
    proj = fleet.attach_project(repo, selected_ides=["antigravity"])
    snap = fleet.backup_project(proj.id)
    assert snap is not None
    assert not (snap / ".devbrain" / ".runtime" / "huge.log").exists()
    assert (snap / ".devbrain" / "Decisions.md").is_file()
