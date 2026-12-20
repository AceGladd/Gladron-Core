"""Tests for TOML custom CLI manifest store, safe probing, catalog, and dispatch."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.bootstrap import RuntimeOverrides, create_production_app
from app.core.config import Settings, ensure_data_dirs
from app.core.errors import ValidationFailure
from app.llm.registry import ModelRegistry
from app.workers.base import TaskPackage, WorkerState
from app.workers.cli_catalog import (
    list_cli_catalog,
    probe_custom_cli_manifest,
    sync_cli_tool_models,
)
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
async def test_custom_cli_store_catalog_probe_and_live_dispatch(tmp_path: Path) -> None:
    """Verify TOML store CRUD, cli_catalog probing/sync, GenericCliAdapter probe, and dispatch."""
    repo_dir = tmp_path / "repo"
    _init_repo(repo_dir)
    cli_script = _write_fake_cli_script(tmp_path)
    custom_dir = tmp_path / "custom_clis"
    model_registry = ModelRegistry(cache_path=tmp_path / "models.json", providers={})

    manifest = parse_manifest_mapping(
        {
            "name": "acme_coder",
            "display_name": "Acme Coder CLI",
            "command": [sys.executable, str(cli_script), "--model", "{model}", "--prompt", "{prompt_file}"],
            "version_args": [sys.executable, str(cli_script), "--version"],
            "prompt_via": "file",
            "cwd_mode": "process_cwd",
            "default_model": "acme-sonnet",
            "compatible_providers": ["anthropic"],
            "requires_api_key": False,
        }
    )
    saved_path = save_custom_cli_manifest(custom_dir, manifest)
    assert saved_path.is_file()

    loaded, errors = load_custom_cli_manifests(custom_dir)
    assert errors == []
    assert [m.name for m in loaded] == ["acme_coder"]

    # Probe via cli_catalog and list_cli_catalog + sync_cli_tool_models
    entry = probe_custom_cli_manifest(loaded[0], model_registry)
    assert entry.tool_id == "acme_coder"
    assert entry.is_custom is True
    assert entry.installed is True
    assert entry.version == "acme-cli 3.4.5"

    listed = list_cli_catalog(model_registry, custom_manifests=loaded, tool_ids=["acme_coder"])
    assert [e.tool_id for e in listed] == ["acme_coder"]

    synced_entry, sync_source = sync_cli_tool_models(
        "acme_coder", model_registry, custom_manifests=loaded
    )
    assert synced_entry.tool_id == "acme_coder"
    assert sync_source == "registry_cache"

    # Dispatch through AdapterRegistry + GenericCliAdapter
    adapter = GenericCliAdapter(loaded[0])
    probe = adapter.probe()
    assert probe.ok is True
    assert probe.version == "acme-cli 3.4.5"
    registry = AdapterRegistry({"acme_coder": adapter}, priority=["acme_coder"])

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

    # Delete removes TOML file cleanly
    assert delete_custom_cli_manifest(custom_dir, "acme_coder") is True
    assert not (custom_dir / "acme_coder.toml").is_file()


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
    try:
        loaded, errors = load_custom_cli_manifests(dirs.custom_clis)
        assert errors == []
        assert [m.name for m in loaded] == ["boot_custom_cli"]
        adapter = GenericCliAdapter(loaded[0])
        probe = adapter.probe()
        assert probe.ok is True
        assert probe.version == "boot-cli 9.0.0"

        boot_client = TestClient(app, base_url="http://127.0.0.1:8420")
        health_res = boot_client.get("/api/health")
        assert health_res.status_code == 200
        cat_res = boot_client.get(
            "/api/llm/catalog",
            headers={"Authorization": f"Bearer {boot_token}"},
        )
        assert cat_res.status_code == 200
    finally:
        runtime.session_factory.kw["bind"].dispose()
