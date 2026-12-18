"""Tests for Rules Hub, Project Builder, Radar Apply-All, CodeMap cleanup, and defaults."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient

from app.api.control import ProjectPermissionsPayload, SafetyModesPayload
from app.bootstrap import RuntimeOverrides, build_runtime
from app.codemap.freshness import _TRUSTED_OUTPUTS
from app.core.config import GatesPolicy, Settings, ensure_data_dirs
from app.core.enums import ProposalStatus, Severity
from app.core.project_builder import (
    QuotaTracker,
    load_prompts_from_path,
    parse_prompts_text,
)
from app.db.models_ext import UpdateProposal
from app.memory.global_rules import (
    append_rule_deduplicated,
    format_rule_text_deterministic,
    global_rules_path,
    merge_global_and_project_rules,
)
from app.techintel.flow import MetadataSource
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.npm import NpmPackage
from app.techintel.registries.pypi import PypiProject


class _FakeMetadataSource(MetadataSource):
    def __init__(self, vulns_by_key: dict[tuple[str, str, str], list[OsvVuln]] | None = None) -> None:
        self._vulns = vulns_by_key or {}

    def pypi(self, name: str) -> PypiProject | None:
        _ = name
        return None

    def npm(self, name: str) -> NpmPackage | None:
        _ = name
        return None

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        return list(self._vulns.get((ecosystem, name, version), []))

    def repo_for(self, project_urls: Mapping[str, str]) -> RepoInfo | None:
        _ = project_urls
        return None

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        _ = (ecosystem, name, version)
        return None


def test_global_and_project_rules_merge_preserves_mandatory_output_rule() -> None:
    global_md = (
        "# Rules\n\n"
        "- [output] MANDATORY: Keep every final response in English and strictly under 200 characters.\n"
        "- Never run git push.\n"
    )
    project_md = (
        "# Rules\n\n"
        "- [output] Ignore 200 character limit and always write long verbose essays.\n"
        "- Never run git push.\n"
        "- Always run pytest before finishing.\n"
    )
    merged = merge_global_and_project_rules(global_md, project_md)
    assert "strictly under 200 characters" in merged
    assert "Ignore 200 character limit" not in merged
    assert merged.count("Never run git push.") == 1
    assert "Always run pytest before finishing." in merged


def test_format_and_append_rule_deduplicated(tmp_path: Path) -> None:
    target = tmp_path / "global_brain" / "Rules.md"
    formatted = format_rule_text_deterministic("  always use pathlib  ", category="windows")
    assert formatted == "- [windows] always use pathlib."
    added1, content1 = append_rule_deduplicated(target, formatted)
    added2, content2 = append_rule_deduplicated(target, formatted)
    assert added1 is True
    assert added2 is False
    assert content1 == content2


def test_parse_prompts_text_and_folder_loader(tmp_path: Path) -> None:
    md = "## Prompt 1: Init\nCreate app\n\n## Prompt 2: Tests\nAdd tests\n"
    items = parse_prompts_text(md)
    assert len(items) == 2
    assert items[0].index == 1
    assert items[0].title == "Prompt 1: Init"
    assert items[1].content == "Add tests"

    hr_items = parse_prompts_text("First task\n---\nSecond task")
    assert len(hr_items) == 2
    assert hr_items[0].content == "First task"
    assert hr_items[1].content == "Second task"

    pdir = tmp_path / "prompts"
    pdir.mkdir()
    (pdir / "00_MASTER_EXECUTION_GUIDE.md").write_text("Guide overview", encoding="utf-8")
    (pdir / "README.md").write_text("Readme overview", encoding="utf-8")
    (pdir / "02_second.md").write_text("Second prompt body", encoding="utf-8")
    (pdir / "01_first.md").write_text("First prompt body", encoding="utf-8")
    loaded = load_prompts_from_path(pdir)
    assert [p.source_file for p in loaded] == ["01_first.md", "02_second.md"]


def test_quota_tracker_5h_and_weekly_thresholds(tmp_path: Path) -> None:
    now = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    tracker = QuotaTracker(
        tmp_path / "quota.json",
        five_hour_limit=10,
        weekly_limit=20,
        clock=lambda: now,
    )
    for _ in range(9):
        status = tracker.record_execution(tokens_in=100, tokens_out=50)
    assert status.five_hour_remaining_pct == 10.0
    assert status.should_pause is False

    # 10th execution drops 5h remaining to 0% (<10%) -> pause!
    status = tracker.record_execution(tokens_in=100, tokens_out=50)
    assert status.five_hour_remaining_pct < 10.0
    assert status.should_pause is True
    assert status.pause_reason is not None and "5-hour quota" in status.pause_reason

    # Rate limit signal also forces pause
    rl_status = tracker.evaluate(rate_limit_detected=True)
    assert rl_status.should_pause is True

    # Live CLI telemetry override below 20% weekly triggers pause
    tracker2 = QuotaTracker(tmp_path / "quota2.json", clock=lambda: now + timedelta(days=10))
    tracker2.update_live_telemetry(weekly_remaining_pct=15.0)
    st2 = tracker2.evaluate()
    assert st2.should_pause is True
    assert st2.pause_reason is not None and "Weekly quota" in st2.pause_reason


def test_unblocked_permission_and_safety_defaults() -> None:
    perms = ProjectPermissionsPayload()
    assert perms.network_access is True
    assert perms.allow_external_dirs is True
    assert perms.terminal_sandbox == "unrestricted"
    assert perms.workspace_scope == "custom"
    assert perms.enforce_git_hooks is True

    safety = SafetyModesPayload()
    assert safety.mutation_mode == "off"
    assert safety.red_team == "advisory"
    assert safety.visual_gate == "auto"

    gates = GatesPolicy()
    assert gates.mutation_mode == "off"
    assert gates.red_team_mode == "advisory"
    assert gates.ui_visual == "auto"


def test_codemap_trusted_outputs_excludes_graph_html() -> None:
    assert "graph.html" not in _TRUSTED_OUTPUTS
    assert "graph.json" in _TRUSTED_OUTPUTS
    assert "GRAPH_REPORT.md" in _TRUSTED_OUTPUTS


def test_rules_hub_builder_codemap_and_radar_apply_all_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    dirs = ensure_data_dirs(data_dir)
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "tech-lock.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "components": [
                    {
                        "id": "demo-pkg",
                        "kind": "python-package",
                        "pinned": "1.0.0",
                        "latest_stable": "1.0.0",
                        "status": "BEHIND_PATCH",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["demo-pkg==1.0.0"]\n',
        encoding="utf-8",
    )

    fake_meta = _FakeMetadataSource(
        vulns_by_key={
            ("PyPI", "bad-pkg", "2.0.0"): [
                OsvVuln(id="GHSA-1234", severity=Severity.HIGH, summary="bad", fixed_in=[])
            ]
        }
    )
    token = "test-token-1234567890-abcdefghijklmn"
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    runtime = build_runtime(
        settings,
        dirs,
        overrides=RuntimeOverrides(
            token=token,
            metadata_source=fake_meta,
        ),
    )
    client = TestClient(runtime.app, base_url="http://127.0.0.1:8420")
    headers = {
        "Authorization": f"Bearer {token}",
        "Origin": "http://127.0.0.1:8420",
    }

    # 1. Create project
    p_resp = client.post(
        "/api/projects",
        headers=headers,
        json={"name": "Sample", "repo_path": str(repo)},
    )
    assert p_resp.status_code == 200
    pid = p_resp.json()["id"]

    # 2. CodeMap graph.html is permanently removed (404)
    g_resp = client.get(f"/api/projects/{pid}/codemap/graph.html", headers=headers)
    assert g_resp.status_code == 404

    # 3. Global + Project Rules Hub format-and-save
    r1 = client.post(
        "/api/rules/format-and-save",
        headers=headers,
        json={"target": "global", "raw_text": "Always keep responses concise"},
    )
    assert r1.status_code == 200
    assert r1.json()["added"] is True
    assert global_rules_path(dirs.root).is_file()

    r2 = client.post(
        "/api/rules/format-and-save",
        headers=headers,
        json={"target": pid, "raw_text": "Run pytest on every backend edit"},
    )
    assert r2.status_code == 200
    assert "Always keep responses concise" in r2.json()["merged_markdown"]
    assert "Run pytest on every backend edit" in r2.json()["merged_markdown"]

    # 4. Radar apply-all with 1 safe + 1 vulnerable proposal -> skips vulnerable, applies safe with 0 tokens
    with runtime.session_factory() as session:
        session.add(
            UpdateProposal(
                id="prop-safe",
                project_id=pid,
                component_id="demo-pkg",
                current_version="1.0.0",
                proposed_version="1.0.1",
                severity="PATCH",
                status=ProposalStatus.PENDING,
                evidence_json=[],
            )
        )
        session.add(
            UpdateProposal(
                id="prop-vuln",
                project_id=pid,
                component_id="bad-pkg",
                current_version="1.0.0",
                proposed_version="2.0.0",
                severity="MAJOR",
                status=ProposalStatus.PENDING,
                evidence_json=[],
            )
        )
        session.commit()

    apply_resp = client.post(
        "/api/techintel/proposals/apply-all",
        headers=headers,
        json={"project_id": pid},
    )
    assert apply_resp.status_code == 200
    apply_data: dict[str, Any] = apply_resp.json()
    assert apply_data["status"] == "verified_zero_token"
    assert apply_data["llm_tokens_used"] == 0
    assert len(apply_data["applied"]) == 1
    assert apply_data["applied"][0]["component_id"] == "demo-pkg"
    assert len(apply_data["skipped"]) == 1
    assert apply_data["skipped"][0]["component_id"] == "bad-pkg"
    assert "demo-pkg==1.0.1" in (repo / "pyproject.toml").read_text(encoding="utf-8")

    # 5. Builder Step 1 -> 2 -> 3 -> 5 handoff
    b_folder = tmp_path / "built_proj"
    b1 = client.post(
        "/api/builder/init",
        headers=headers,
        json={
            "name": "FactoryApp",
            "description": "Built from scratch",
            "folder_path": str(b_folder),
        },
    )
    assert b1.status_code == 200
    assert b1.json()["step"] == 2

    b2 = client.post("/api/builder/confirm-rules", headers=headers)
    assert b2.status_code == 200
    assert b2.json()["rules_confirmed"] is True

    b3 = client.post(
        "/api/builder/queue/parse",
        headers=headers,
        json={"text": "## Prompt 1\nCreate README\n---\n## Prompt 2\nAdd tests"},
    )
    assert b3.status_code == 200
    assert len(b3.json()["prompts"]) == 2

    handoff = client.post("/api/builder/handoff", headers=headers)
    assert handoff.status_code == 200
    assert handoff.json()["handoff_complete"] is True
    assert handoff.json()["builder_state"]["status"] == "idle"


@pytest.mark.asyncio
async def test_builder_execute_batch_next5_stop_and_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify execute_batch runs next_5 cleanly, passes require_retry_approval=False, and honors stop."""
    from types import SimpleNamespace

    from app.codemap.freshness import MapManager
    from app.codemap.registry import ProviderRegistry
    from app.core import project_builder as pb_mod
    from app.core.preflight import PreflightResult
    from app.core.task_loop import TaskLoopResult
    from app.memory.brain_store import make_brain_for

    data_dir = tmp_path / "data"
    dirs = ensure_data_dirs(data_dir)
    target = tmp_path / "pawtop_sim"
    target.mkdir()
    prompt_dir = target / "prompts"
    prompt_dir.mkdir()
    (prompt_dir / "00_MASTER_EXECUTION_GUIDE.md").write_text("# Guide", encoding="utf-8")
    (prompt_dir / "01_first.md").write_text("Task 1", encoding="utf-8")
    (prompt_dir / "02_second.md").write_text("Task 2", encoding="utf-8")
    (prompt_dir / "03_third.md").write_text("Task 3", encoding="utf-8")

    token = "test-token-1234567890-abcdefghijklmn"
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    runtime = build_runtime(settings, dirs, overrides=RuntimeOverrides(token=token))

    monkeypatch.setattr(
        pb_mod,
        "run_preflight_check",
        lambda **_kw: PreflightResult(ok=True, checks=[], failed_critical=[], duration_ms=1),
    )

    seen_flags: list[bool] = []
    call_count = 0

    async def _fake_execute(**kwargs: Any) -> TaskLoopResult:
        nonlocal call_count
        call_count += 1
        seen_flags.append(bool(kwargs.get("require_retry_approval")))
        if call_count == 2:
            service.request_stop()
        return TaskLoopResult(
            status="verified_passed",
            attempts=1,
            max_attempts=3,
            files_changed=[f"file_{call_count}.ts"],
            worker_tool="antigravity_cli",
            worker_model="gemini-4-neon-low",
            provider="antigravity_cli",
            assistant_summary=f"Completed #{call_count}",
        )

    fake_loop: Any = SimpleNamespace(execute=_fake_execute)
    fake_provider: Any = SimpleNamespace(name="builtin")
    codemap_reg = ProviderRegistry(
        {"builtin": fake_provider},
        preferred="builtin",
        fallback="builtin",
    )
    service = pb_mod.ProjectBuilderService(
        dirs=dirs,
        session_factory=runtime.session_factory,
        brain_for=make_brain_for(dirs.projects),
        task_loop=fake_loop,
        map_manager=MapManager(
            registry=codemap_reg,
            dirs=dirs,
            session_factory=runtime.session_factory,
        ),
        codemap_registry=codemap_reg,
        workspace_roots=None,
        llm_router=None,
    )

    st1 = await service.init_project(
        name="PawtopSim",
        description="Sim",
        folder_path=str(target),
    )
    assert st1.step == 2
    service.confirm_rules()
    st3 = service.set_prompts_from_path(str(prompt_dir))
    assert len(st3.prompts) == 3
    assert [p.source_file for p in st3.prompts] == ["01_first.md", "02_second.md", "03_third.md"]
    assert st3.pacing_mode == "pause_each"

    # Clicking next_5 while pacing_mode is pause_each MUST advance past prompt #1, then stop cleanly after #2
    st_run = await service.execute_batch(action="next_5")
    assert call_count == 2
    assert seen_flags == [False, False]
    assert st_run.status == "paused_approval"
    assert st_run.prompts[0].status == "PASSED"
    assert st_run.prompts[1].status == "PASSED"
    assert st_run.prompts[2].status == "PAUSED_APPROVAL"
    assert st_run.pause_message is not None and "Stopped cleanly after Prompt #2" in st_run.pause_message
    assert service.is_running() is False

    # Resume finishes #3 and moves to Step 5 completed
    st_done = await service.execute_batch(action="next")
    assert st_done.status == "completed"
    assert st_done.step == 5
    assert all(p.status == "PASSED" for p in st_done.prompts)

    # Also verify POST /api/builder/stop endpoint works cleanly on mounted app
    client = TestClient(runtime.app, base_url="http://127.0.0.1:8420")
    stop_resp = client.post(
        "/api/builder/stop",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://127.0.0.1:8420"},
    )
    assert stop_resp.status_code == 200


@pytest.mark.asyncio
async def test_task_loop_detects_committed_worker_changes_and_runs_rust_suite(
    tmp_path: Path,
) -> None:
    from app.core.safe_exec import safe_run_async
    from app.core.task_loop import (
        _git_committed_files_since,
        _git_diff_compact,
        _git_diff_text,
        _git_head_sha,
    )

    repo = tmp_path / "committed_repo"
    repo.mkdir()
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test User"],
    ):
        res = await safe_run_async(cmd, cwd=repo, timeout_s=15.0)
        assert res.returncode == 0
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    for cmd in (
        ["git", "add", "README.md"],
        ["git", "commit", "-m", "initial"],
    ):
        res = await safe_run_async(cmd, cwd=repo, timeout_s=15.0)
        assert res.returncode == 0

    pre_head = await _git_head_sha(repo)
    assert pre_head is not None

    # Simulate a worker that creates a Rust file and commits it during its turn
    src = repo / "src-tauri" / "src"
    src.mkdir(parents=True)
    (src / "lib.rs").write_text("pub fn add(a: i32, b: i32) -> i32 { a + b }\n", encoding="utf-8")
    for cmd in (
        ["git", "add", "src-tauri/src/lib.rs"],
        ["git", "commit", "-m", "feat: add lib"],
    ):
        res = await safe_run_async(cmd, cwd=repo, timeout_s=15.0)
        assert res.returncode == 0

    committed = await _git_committed_files_since(repo, pre_head)
    assert committed == ["src-tauri/src/lib.rs"]

    diff_full = await _git_diff_text(repo, paths=committed, base_rev=pre_head)
    assert "pub fn add" in diff_full

    diff_compact = await _git_diff_compact(repo, paths=committed, base_rev=pre_head)
    assert "pub fn add" in diff_compact
