"""Tests for M14.1 production bootstrap wiring fixes."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.bootstrap import (
    RuntimeOverrides,
    _DefaultRecoveryPorts,
    build_runtime,
)
from app.core.config import Settings, ensure_data_dirs, load_settings, save_settings
from app.core.enums import GateId, GateStatus, ModuleKind, ModuleStatus, RunState
from app.core.errors import PathEscapeError
from app.core.steps_push import GitPushAdapter
from app.db.models_core import Module, Project
from app.git.repo import GitRepo
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    ProviderClient,
    Usage,
)
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.report import GateOutcome
from app.workers.generic_cli import CliManifest, GenericCliAdapter


class FakeProvider(ProviderClient):
    """Deterministic in-memory provider client for tests."""

    def __init__(self, name: str = "fake") -> None:
        self.name = name

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id="fake-model",
                provider=self.name,
                context_window=8192,
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
            )
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="fake response",
            usage=Usage(tokens_in=10, tokens_out=10),
            model=request.model,
            provider=self.name,
        )


class FakeGate(Gate):
    """Fast no-op gate for overrides."""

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
            data={},
        )


def _make_overrides(tmp_path: Path) -> RuntimeOverrides:
    fake_worker_path = Path(__file__).resolve().parent / "support" / "fake_worker.py"
    manifest_cli = CliManifest(
        name="generic_cli",
        command=(sys.executable, str(fake_worker_path), "--task", "{prompt_file}"),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=("quota", "429"),
        auth_patterns=("unauthorized", "auth"),
        version_args=("--version",),
        timeout_s=30.0,
    )
    manifest_agy = CliManifest(
        name="agy_headless",
        command=(sys.executable, str(fake_worker_path), "--task", "{prompt_file}"),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=("quota", "429"),
        auth_patterns=("unauthorized", "auth"),
        version_args=("--version",),
        timeout_s=30.0,
    )
    gate_overrides = {gid: FakeGate(gid) for gid in GateId}
    return RuntimeOverrides(
        provider_clients={"test-provider": FakeProvider()},
        adapters={
            "generic_cli": GenericCliAdapter(manifest_cli),
            "agy_headless": GenericCliAdapter(manifest_agy),
        },
        gate_overrides=gate_overrides,
        token="test-secret-token-32-chars-long!",
    )


def test_base_branch_for_reads_from_db_and_falls_back_to_main(tmp_path: Path) -> None:
    """base_branch_for reads Project.base_branch from DB and falls back to 'main' when missing."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    push_port = rt.services.push
    assert isinstance(push_port, GitPushAdapter)
    base_branch_fn = push_port._base_branch_for

    pid_master = "11111111111111111111111111111111"
    pid_missing = "22222222222222222222222222222222"

    with rt.session_factory() as session:
        session.add(
            Project(
                id=pid_master,
                name="master-proj",
                target_repo_path=str(tmp_path / "repo-master"),
                base_branch="master",
                run_state=RunState.IDLE,
                run_version=1,
            )
        )
        session.commit()

    assert base_branch_fn(pid_master) == "master"
    assert base_branch_fn(pid_missing) == "main"


def test_webhook_secret_per_project_stable_and_stored_in_vault(tmp_path: Path) -> None:
    """secret_for(pid) generates per-project secrets in vault, stays stable, and never equals old constant."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    git_port = rt.services.git
    secret_for = getattr(git_port, "_secret_for", None)
    assert callable(secret_for)

    pid_a = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    pid_b = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    sec_a1 = secret_for(pid_a)
    sec_a2 = secret_for(pid_a)
    sec_b1 = secret_for(pid_b)

    assert isinstance(sec_a1, str) and len(sec_a1) >= 32
    assert isinstance(sec_b1, str) and len(sec_b1) >= 32
    assert sec_a1 == sec_a2
    assert sec_a1 != sec_b1
    old_constant = "webhook" + "-secret"
    assert sec_a1 != old_constant
    assert sec_b1 != old_constant

    # Verify vault index contains both webhook.<pid> entries
    vault_index = json.loads((dirs.root / "vault_index.json").read_text(encoding="utf-8"))
    assert f"webhook.{pid_a}" in vault_index["names"]
    assert f"webhook.{pid_b}" in vault_index["names"]

    # Verify webhook router uses the generated secret
    client = TestClient(rt.app, base_url="http://127.0.0.1:8420", raise_server_exceptions=False)
    body = json.dumps(
        {"sha": "0" * 40, "branch": "gladron/mod-1", "ts": int(time.time())},
        separators=(",", ":"),
    ).encode("utf-8")
    sig_a = hmac.new(sec_a1.encode("utf-8"), body, hashlib.sha256).hexdigest()

    res_ok = client.post(
        "/api/webhooks/git-event",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": pid_a,
            "X-Gladron-Signature": sig_a,
        },
    )
    assert res_ok.status_code == 200

    # Signature from project A must fail for project B
    res_bad = client.post(
        "/api/webhooks/git-event",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": pid_b,
            "X-Gladron-Signature": sig_a,
        },
    )
    assert res_bad.status_code == 401


def test_worker_priority_save_round_trips_through_settings_toml(tmp_path: Path) -> None:
    """save_settings writes settings.toml atomically and router updates priority."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_overrides(tmp_path)
    initial_settings = Settings(worker_priority=["agy_headless", "generic_cli"])
    save_settings(initial_settings, dirs.root)

    loaded_initial = load_settings(dirs.root)
    assert loaded_initial.worker_priority == ["agy_headless", "generic_cli"]

    rt = build_runtime(loaded_initial, dirs, overrides=overrides)
    client = TestClient(rt.app, base_url="http://127.0.0.1:8420", raise_server_exceptions=False)
    headers = {"Authorization": f"Bearer {rt.token_auth.token}"}

    get_res1 = client.get("/api/workers/priority", headers=headers)
    assert get_res1.status_code == 200
    assert get_res1.json()["priority"] == ["agy_headless", "generic_cli"]

    put_res = client.put(
        "/api/workers/priority",
        json={"priority": ["generic_cli", "agy_headless"]},
        headers=headers,
    )
    assert put_res.status_code == 200
    assert put_res.json()["priority"] == ["generic_cli", "agy_headless"]

    # In-memory settings used by router reflect change immediately
    get_res2 = client.get("/api/workers/priority", headers=headers)
    assert get_res2.status_code == 200
    assert get_res2.json()["priority"] == ["generic_cli", "agy_headless"]
    assert rt.services.settings_for("default").worker_priority == ["generic_cli", "agy_headless"]

    # Round-trip from settings.toml on disk
    reloaded = load_settings(dirs.root)
    assert reloaded.worker_priority == ["generic_cli", "agy_headless"]


def test_recovery_ports_worktrees_quarantine_spool_hooks_and_path_confinement(
    tmp_path: Path,
) -> None:
    """_DefaultRecoveryPorts lists/removes orphans, drains spool, and confines paths."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_overrides(tmp_path)
    fixed_now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    pid = "cccccccccccccccccccccccccccccccc"
    other_pid = "dddddddddddddddddddddddddddddddd"
    current_mod_id = "mod_active_1"
    orphan_mod_id = "mod_orphan_2"

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    from app.core.safe_exec import safe_run

    safe_run(["git", "init", "-b", "main"], cwd=repo_dir, timeout_s=10.0)
    safe_run(["git", "config", "user.email", "test@gladron.local"], cwd=repo_dir, timeout_s=10.0)
    safe_run(["git", "config", "user.name", "Test"], cwd=repo_dir, timeout_s=10.0)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    safe_run(["git", "add", "README.md"], cwd=repo_dir, timeout_s=10.0)
    safe_run(["git", "commit", "-m", "initial"], cwd=repo_dir, timeout_s=10.0)

    with rt.session_factory() as session:
        session.add(
            Project(
                id=pid,
                name="recov-proj",
                target_repo_path=str(repo_dir),
                base_branch="main",
                run_state=RunState.WORKING,
                run_version=1,
                current_module_id=current_mod_id,
            )
        )
        session.add(
            Module(
                id=current_mod_id,
                project_id=pid,
                order_index=1,
                title="Mod 1",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.IN_PROGRESS,
            )
        )
        session.commit()

    ports = _DefaultRecoveryPorts(
        dirs,
        rt.services.git,
        session_factory=rt.session_factory,
        clock=lambda: fixed_now,
    )

    # 1. Worktrees: active vs orphan vs other project
    wt_active = dirs.worktrees / f"{pid}-{current_mod_id}"
    wt_orphan = dirs.worktrees / f"{pid}-{orphan_mod_id}"
    wt_other = dirs.worktrees / f"{other_pid}-mod_x"
    wt_active.mkdir(parents=True, exist_ok=True)
    wt_orphan.mkdir(parents=True, exist_ok=True)
    wt_other.mkdir(parents=True, exist_ok=True)

    orphans = ports.orphan_worktrees(pid)
    assert orphans == [wt_orphan]

    assert ports.remove_worktree(pid, wt_orphan) is True
    assert not wt_orphan.exists()
    assert wt_active.exists()
    assert wt_other.exists()

    # Refuse removing paths outside dirs.worktrees
    outside_dir = tmp_path / "outside_wt"
    outside_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(PathEscapeError):
        ports.remove_worktree(pid, outside_dir)
    assert outside_dir.exists()

    # 2. Quarantine dirs: older than 1 hour vs recent
    q_root = dirs.tools / "quarantine"
    q_old = q_root / "old_env"
    q_new = q_root / "new_env"
    q_old.mkdir(parents=True, exist_ok=True)
    q_new.mkdir(parents=True, exist_ok=True)

    old_ts = (fixed_now - timedelta(hours=2)).timestamp()
    new_ts = (fixed_now - timedelta(minutes=10)).timestamp()
    os.utime(q_old, (old_ts, old_ts))
    os.utime(q_new, (new_ts, new_ts))

    q_orphans = ports.orphan_quarantine_dirs()
    assert q_orphans == [q_old]

    assert ports.remove_dir(q_old) is True
    assert not q_old.exists()
    assert q_new.exists()

    # Refuse removing paths outside dirs.tools / "quarantine"
    with pytest.raises(PathEscapeError):
        ports.remove_dir(outside_dir)
    assert outside_dir.exists()

    # 3. hooks_ok and drain_spool
    assert ports.hooks_ok(pid) is False
    rt.services.git.install_hooks(pid)
    assert ports.hooks_ok(pid) is True

    # Write a valid signed spool entry into git_common_dir() / gladron-spool
    git_repo = GitRepo(repo_dir)
    common_dir = git_repo.git_common_dir()
    spool_dir = common_dir / "gladron-spool"
    spool_dir.mkdir(parents=True, exist_ok=True)

    from app.core.wiring import RealGitPort

    assert isinstance(rt.services.git, RealGitPort)
    assert rt.services.git._secret_for is not None
    secret = rt.services.git._secret_for(pid)
    ev_ts = int(time.time())
    sha = "a" * 40
    body_line = json.dumps(
        {"sha": sha, "branch": "gladron/mod-1", "ts": ev_ts},
        separators=(",", ":"),
    )
    sig = hmac.new(secret.encode("utf-8"), body_line.encode("utf-8"), hashlib.sha256).hexdigest()
    (spool_dir / f"{sha}.json").write_text(f"{body_line}\n{sig}\n", encoding="utf-8")

    drained = ports.drain_spool(pid)
    assert len(drained) == 1
    assert drained[0].sha == sha
    assert drained[0].project_id == pid

    # Non-existent repo returns []
    assert ports.drain_spool("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee") == []

    # 4. worker_processes returns [] with explanatory docstring
    assert ports.worker_processes(pid) == []
    assert _DefaultRecoveryPorts.worker_processes.__doc__ is not None
    assert "Job Object" in _DefaultRecoveryPorts.worker_processes.__doc__
