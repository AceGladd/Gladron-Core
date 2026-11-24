"""Tests for TOML custom CLI manifest store, safe probing, CRUD API, and routing."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from keyring.backend import KeyringBackend
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.workers import build_workers_router
from app.bootstrap import RuntimeOverrides, create_production_app
from app.core.auth import TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.errors import ValidationFailure
from app.core.security import SecretVault
from app.core.wiring import RealWorkerPort
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.llm.registry import ModelRegistry
from app.main import create_app
from app.workers.base import TaskPackage, WorkerState
from app.workers.custom_cli_store import (
    delete_custom_cli_manifest,
    load_custom_cli_manifests,
    manifest_from_raw_toml,
    save_custom_cli_manifest,
    validate_custom_cli_id,
)
from app.workers.generic_cli import GenericCliAdapter, parse_manifest_mapping
from app.workers.registry import AdapterRegistry

PROJECT_ID = "0123456789abcdef0123456789abcdef"


class InMemoryKeyring(KeyringBackend):
    """Offline keyring backend."""

    priority = 1

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._store.pop((service, username), None)


def _write_fake_cli_script(tmp_path: Path, version_banner: str = "acme-cli 3.4.5") -> Path:
    script = tmp_path / "fake_cli_worker.py"
    script.write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "import sys",
                "from pathlib import Path",
                "",
                "args = sys.argv[1:]",
                "if '--version' in args:",
                f"    print({version_banner!r})",
                "    sys.exit(0)",
                "out_marker = Path.cwd() / 'custom_cli_invocation.txt'",
                "out_marker.write_text(' '.join(args), encoding='utf-8')",
                "print('completed task')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return script


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "tester@local.test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def test_custom_cli_id_and_shell_validation_rules(tmp_path: Path) -> None:
    """Verify ID sanitization, reserved built-in rejection, and FORBIDDEN_SHELLS enforcement."""
    for bad_id in ("", "../escape", "bad!caps", "a", "agy_headless", "claude_code", "con", "nul"):
        with pytest.raises(ValidationFailure):
            validate_custom_cli_id(bad_id)

    assert validate_custom_cli_id("  Acme_Coder_1  ") == "acme_coder_1"

    for shell_bin in ("cmd.exe", "powershell", "pwsh.exe", "bash", "sh"):
        with pytest.raises(ValidationFailure):
            parse_manifest_mapping(
                {
                    "name": "bad_shell_cli",
                    "command": [shell_bin, "-c", "echo hi"],
                    "prompt_via": "arg",
                }
            )
        with pytest.raises(ValidationFailure):
            parse_manifest_mapping(
                {
                    "name": "bad_version_shell_cli",
                    "command": [sys.executable, "run.py"],
                    "version_args": [shell_bin, "-c", "echo v1"],
                    "prompt_via": "file",
                }
            )

    raw_toml = "\n".join(
        [
            'name = "raw_tool"',
            'command = ["bash", "-c", "echo nope"]',
            'prompt_via = "file"',
        ]
    )
    with pytest.raises(ValidationFailure):
        manifest_from_raw_toml(raw_toml)

    # Round-trip TOML store CRUD
    valid = parse_manifest_mapping(
        {
            "name": "valid_cli",
            "command": [sys.executable, "-c", "print('ok')"],
            "version_args": [sys.executable, "-c", "print('1.0')"],
            "prompt_via": "file",
            "display_name": "Valid CLI",
            "default_model": "model-a",
        }
    )
    saved = save_custom_cli_manifest(tmp_path, valid)
    assert saved.is_file()
    loaded, errors = load_custom_cli_manifests(tmp_path)
    assert errors == []
    assert [m.name for m in loaded] == ["valid_cli"]
    assert delete_custom_cli_manifest(tmp_path, "valid_cli") is True
    assert delete_custom_cli_manifest(tmp_path, "valid_cli") is False


@pytest.mark.asyncio
async def test_custom_cli_crud_dry_run_config_and_live_dispatch(tmp_path: Path) -> None:
    """Verify full API lifecycle, catalog visibility, coder/reviewer selection, and dispatch."""
    repo_dir = tmp_path / "repo"
    _init_repo(repo_dir)
    cli_script = _write_fake_cli_script(tmp_path)

    engine = make_engine(tmp_path / "workers.db")
    Base.metadata.create_all(engine)
    session_factory: sessionmaker[Session] = make_session_factory(engine)
    with session_factory() as session:
        session.add(
            Project(
                id=PROJECT_ID,
                name="Custom CLI Project",
                target_repo_path=str(repo_dir),
                base_branch="main",
                settings_json={},
            )
        )
        session.commit()

    vault = SecretVault(
        index_path=tmp_path / "vault.json",
        backend=InMemoryKeyring(),
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )
    custom_dir = tmp_path / "custom_clis"
    registry = AdapterRegistry({}, priority=[])
    saved_priorities: list[list[str]] = []
    settings_obj = Settings()

    model_registry = ModelRegistry(cache_path=tmp_path / "models.json", providers={})
    token_auth = TokenAuth()
    headers = {"Authorization": f"Bearer {token_auth.token}"}

    router = build_workers_router(
        token_auth=token_auth,
        registry=registry,
        settings_store=lambda: settings_obj,
        save_priority=lambda p: saved_priorities.append(list(p)),
        vault=vault,
        session_factory=session_factory,
        model_registry=model_registry,
        allowed_project_roots=[tmp_path],
        custom_clis_dir=custom_dir,
    )
    app = create_app(settings=settings_obj, routers=[router], token_auth=token_auth)
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # 1) Create custom CLI manifest via API
    create_res = client.post(
        "/api/workers/custom-clis",
        headers=headers,
        json={
            "name": "acme_coder",
            "display_name": "Acme Coder CLI",
            "command": [sys.executable, str(cli_script), "--model", "{model}", "--prompt", "{prompt_file}"],
            "version_args": [sys.executable, str(cli_script), "--version"],
            "prompt_via": "file",
            "cwd_mode": "process_cwd",
            "default_model": "acme-sonnet",
            "compatible_providers": ["anthropic"],
            "requires_api_key": False,
        },
    )
    assert create_res.status_code == 200
    created_data = create_res.json()
    assert created_data["created"] is True
    assert created_data["item"]["tool_id"] == "acme_coder"
    assert created_data["item"]["registered_in_registry"] is True
    assert created_data["item"]["installed"] is True
    assert "acme-cli 3.4.5" in str(created_data["item"]["version"])
    assert (custom_dir / "acme_coder.toml").is_file()

    # 2) Dry-run /test endpoint executes non-shell version probe cleanly
    test_res = client.post("/api/workers/custom-clis/acme_coder/test", headers=headers)
    assert test_res.status_code == 200
    test_payload = test_res.json()
    assert test_payload["ok"] is True
    assert test_payload["tool_id"] == "acme_coder"
    assert test_payload["version"] == "acme-cli 3.4.5"

    # 3) Catalog & list_custom_clis both expose it
    list_res = client.get("/api/workers/custom-clis", headers=headers).json()
    assert [item["tool_id"] for item in list_res["items"]] == ["acme_coder"]
    cat_res = client.get("/api/workers/catalog", headers=headers).json()
    custom_entries = [t for t in cat_res["tools"] if t["tool_id"] == "acme_coder"]
    assert len(custom_entries) == 1
    assert custom_entries[0]["is_custom"] is True
    assert custom_entries[0]["installed"] is True

    # 4) Select custom CLI as BOTH coder and reviewer + persist priority
    cfg_res = client.put(
        f"/api/projects/{PROJECT_ID}/workers/config",
        headers=headers,
        json={
            "active_tool_id": "acme_coder",
            "active_model_id": "acme-sonnet",
            "auto_sync_models": False,
            "reviewer_tool_id": "acme_coder",
            "reviewer_model_id": "acme-sonnet",
        },
    )
    assert cfg_res.status_code == 200
    cfg_json = cfg_res.json()
    assert cfg_json["active_tool_id"] == "acme_coder"
    assert cfg_json["reviewer_tool_id"] == "acme_coder"

    prio_res = client.put(
        "/api/workers/priority",
        headers=headers,
        json={"priority": ["acme_coder"]},
    )
    assert prio_res.status_code == 200
    assert saved_priorities[-1] == ["acme_coder"]

    # 5) Dispatch to AdapterRegistry with preferred task.tool_id & verify {model} substitution
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = work_dir / ".gladron" / "task_prompt.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text("# Task\nImplement feature X.\n", encoding="utf-8")
    task = TaskPackage(
        task_id="task-1",
        project_id=PROJECT_ID,
        module_id="mod-1",
        module_order=1,
        attempt=1,
        prompt_text="# Task\nImplement feature X.\n",
        prompt_path=prompt_file,
        cwd=work_dir,
        timeout_s=30.0,
        handoff_path=tmp_path / "handoff.json",
        context_sha256="a" * 64,
        branch="gladron/mod-1",
        model="acme-sonnet",
        tool_id="acme_coder",
    )
    used_adapter, handle = await registry.dispatch_with_fallback(task)
    assert used_adapter.name == "acme_coder"
    poll = await used_adapter.poll(handle)
    for _ in range(60):
        if poll.state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.05)
        poll = await used_adapter.poll(handle)
    assert poll.state == WorkerState.FINISHED
    assert poll.exit_code == 0
    invoked = (work_dir / "custom_cli_invocation.txt").read_text(encoding="utf-8")
    assert "--model acme-sonnet" in invoked
    assert ".gladron/task_prompt.md" in invoked

    # 6) Delete custom CLI unregisters from registry and deletes TOML file
    del_res = client.delete("/api/workers/custom-clis/acme_coder", headers=headers)
    assert del_res.status_code == 200
    assert del_res.json() == {"deleted": True, "tool_id": "acme_coder"}
    assert not (custom_dir / "acme_coder.toml").is_file()
    assert "acme_coder" not in registry._adapters


def test_create_production_app_autoloads_custom_cli_manifests_on_startup(tmp_path: Path) -> None:
    """Verify bootstrap startup loads pre-saved <GLADRON_DATA_DIR>/custom_clis/*.toml manifests."""
    cli_script = _write_fake_cli_script(tmp_path, version_banner="boot-cli 9.0.0")
    dirs = ensure_data_dirs(tmp_path / "gladron_data")
    manifest = parse_manifest_mapping(
        {
            "name": "boot_custom_cli",
            "command": [sys.executable, str(cli_script), "--prompt", "{prompt_file}"],
            "version_args": [sys.executable, str(cli_script), "--version"],
            "prompt_via": "file",
            "display_name": "Boot Custom CLI",
        }
    )
    save_custom_cli_manifest(dirs.custom_clis, manifest)

    boot_token = "boot-test-token-1234567890-abcdef"
    runtime, app = create_production_app(
        Settings(),
        dirs,
        overrides=RuntimeOverrides(token=boot_token),
    )
    assert isinstance(runtime.services.worker, RealWorkerPort)
    worker_registry = runtime.services.worker._registry
    assert isinstance(worker_registry, AdapterRegistry)
    assert "boot_custom_cli" in worker_registry._adapters
    adapter = worker_registry._adapters["boot_custom_cli"]
    assert isinstance(adapter, GenericCliAdapter)
    probe = adapter.probe()
    assert probe.ok is True
    assert probe.version == "boot-cli 9.0.0"

    boot_client = TestClient(app, base_url="http://127.0.0.1:8420")
    res = boot_client.get(
        "/api/workers/custom-clis",
        headers={"Authorization": f"Bearer {boot_token}"},
    )
    assert res.status_code == 200
    assert "boot_custom_cli" in [item["tool_id"] for item in res.json()["items"]]
