"""API router for worker adapter probes, priority configuration, and repository Git hooks."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.errors import NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.paths import resolve_within
from app.core.security import SecretVault
from app.core.types import FrozenModel
from app.db import models_core
from app.db.session import session_scope
from app.git.hooks import (
    HOOK_NAMES,
    HookStatus,
    generate_secret,
    hook_status,
    install_hooks,
    uninstall_hooks,
)
from app.git.repo import GitRepo
from app.llm.model_sync import apply_unified_selection, provider_for_tool_id
from app.llm.registry import ModelRegistry
from app.memory.brain_store import validate_project_id
from app.workers.cli_catalog import (
    CORE_CLI_TOOL_IDS,
    SUPPORTED_CLI_TOOL_IDS,
    list_cli_catalog,
    probe_cli_tool,
    probe_custom_cli_manifest,
    sync_cli_tool_models,
)
from app.workers.custom_cli_store import (
    delete_custom_cli_manifest,
    load_custom_cli_manifests,
    manifest_from_raw_toml,
    render_custom_cli_toml,
    save_custom_cli_manifest,
    validate_custom_cli_id,
)
from app.workers.generic_cli import (
    CliManifest,
    GenericCliAdapter,
    parse_manifest_mapping,
)
from app.workers.registry import AdapterRegistry

logger = logging.getLogger(__name__)


class PutPriorityRequest(FrozenModel):
    """Payload to update worker adapter priority list."""

    priority: list[str] = Field(min_length=1)


class PutWorkerConfigRequest(FrozenModel):
    """Payload to save active coding CLI tool and model configuration for a project."""

    active_tool_id: str
    active_model_id: str
    auto_sync_models: bool = True
    reviewer_tool_id: str | None = None
    reviewer_model_id: str | None = None


class CreateCustomCliRequest(FrozenModel):
    """Payload to register or update a custom CLI manifest adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None = None
    command: list[str] = Field(default_factory=list)
    prompt_via: Literal["arg", "stdin", "file"] = "file"
    cwd_mode: Literal["process_cwd"] = "process_cwd"
    version_args: list[str] = Field(default_factory=list)
    quota_patterns: list[str] = Field(default_factory=list)
    auth_patterns: list[str] = Field(default_factory=list)
    timeout_s: float = Field(default=60.0, gt=0.0, le=3600.0)
    display_name: str | None = None
    default_model: str = ""
    compatible_providers: list[str] = Field(default_factory=list)
    docs_url: str = ""
    env_var_name: str = ""
    requires_api_key: bool = False
    raw_toml: str | None = None


def _serialize_hook_status(status: HookStatus) -> dict[str, Any]:
    return {
        "name": status.name,
        "installed": status.installed,
        "managed": status.managed,
        "has_backup": status.has_backup,
    }


def _normalize_worker_config(
    project_id: str,
    raw: Mapping[str, object] | None,
    reviewer_raw: Mapping[str, object] | None = None,
    *,
    allowed_tool_ids: Collection[str] = SUPPORTED_CLI_TOOL_IDS,
) -> dict[str, Any]:
    source = raw if raw is not None else {}
    rev_source = reviewer_raw if reviewer_raw is not None else {}
    tool_id = source.get("active_tool_id")
    model_id = source.get("active_model_id")
    auto_sync = source.get("auto_sync_models")
    updated_at = source.get("updated_at")
    rev_tool_raw = rev_source.get("tool_id") or source.get("reviewer_tool_id")
    rev_model_raw = rev_source.get("model_id") or source.get("reviewer_model_id")
    rev_tool = (
        rev_tool_raw.strip()
        if isinstance(rev_tool_raw, str) and rev_tool_raw.strip()
        else None
    )
    rev_model = (
        rev_model_raw.strip()
        if isinstance(rev_model_raw, str) and rev_model_raw.strip()
        else None
    )
    return {
        "project_id": project_id,
        "active_tool_id": (
            tool_id
            if isinstance(tool_id, str) and tool_id in allowed_tool_ids
            else "claude_code"
        ),
        "active_model_id": (
            model_id
            if isinstance(model_id, str) and model_id.strip()
            else "claude-sonnet-4-5"
        ),
        "auto_sync_models": auto_sync if isinstance(auto_sync, bool) else True,
        "reviewer_tool_id": rev_tool,
        "reviewer_model_id": rev_model,
        "updated_at": (
            updated_at
            if isinstance(updated_at, str) and updated_at.strip()
            else datetime.now(UTC).isoformat()
        ),
    }


def _uninitialized_hook_statuses() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "installed": False,
            "managed": False,
            "has_backup": False,
        }
        for name in HOOK_NAMES
    ]


def build_workers_router(
    *,
    token_auth: TokenAuth,
    registry: AdapterRegistry,
    settings_store: Callable[[], Settings],
    save_priority: Callable[[Sequence[str]], None],
    vault: SecretVault,
    session_factory: sessionmaker[Session],
    model_registry: ModelRegistry | None = None,
    allowed_project_roots: Sequence[Path] | None = None,
    custom_clis_dir: Path | None = None,
) -> APIRouter:
    """Build and configure the FastAPI router for worker and Git hook operations."""
    active_model_registry = (
        model_registry
        if model_registry is not None
        else ModelRegistry(
            cache_path=Path(tempfile.gettempdir()) / "gladron_workers_models.json",
            providers={},
        )
    )
    resolved_custom_dir = (
        custom_clis_dir
        if custom_clis_dir is not None
        else Path(tempfile.gettempdir()) / f"gladron_custom_clis_{uuid.uuid4().hex[:8]}"
    )
    worker_config_fallback: dict[str, dict[str, Any]] = {}

    def _custom_manifests() -> tuple[list[CliManifest], list[str]]:
        return load_custom_cli_manifests(resolved_custom_dir)

    def _serialize_custom_manifest(
        manifest: CliManifest,
        *,
        probed: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "tool_id": manifest.name,
            "name": manifest.name,
            "display_name": manifest.display_name or manifest.name,
            "command": list(manifest.command),
            "prompt_via": manifest.prompt_via,
            "cwd_mode": manifest.cwd_mode,
            "version_args": list(manifest.version_args),
            "quota_patterns": list(manifest.quota_patterns),
            "auth_patterns": list(manifest.auth_patterns),
            "timeout_s": manifest.timeout_s,
            "default_model": manifest.default_model,
            "compatible_providers": list(manifest.compatible_providers),
            "docs_url": manifest.docs_url,
            "env_var_name": manifest.env_var_name,
            "requires_api_key": manifest.requires_api_key,
            "raw_toml": render_custom_cli_toml(manifest),
        }
        if probed is not None:
            payload.update(probed)
        return payload

    router = APIRouter(
        tags=["workers"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    def _get_validated_project_path(project_id: str) -> Path:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, project_id)
            if project is None:
                raise NotFoundError(
                    f"Project {project_id!r} not found",
                    details={"project_id": project_id},
                )
            repo_path_raw = getattr(
                project, "repo_path", getattr(project, "target_repo_path", None)
            )
            if not repo_path_raw:
                raise ValidationFailure(
                    f"Project {project_id!r} has no repo_path configured",
                    details={"project_id": project_id},
                )

        if allowed_project_roots is not None:
            roots: Sequence[Path] = allowed_project_roots
        else:
            settings = settings_store()
            raw_roots = getattr(
                settings,
                "allowed_project_roots",
                getattr(getattr(settings, "policy", None), "allowed_project_roots", []),
            )
            roots = [Path(r) for r in raw_roots]
        return resolve_within(repo_path_raw, roots, must_exist=True)

    def _open_git_repo_or_none(validated_repo_path: Path) -> GitRepo | None:
        git_entry = validated_repo_path / ".git"
        if not (git_entry.is_dir() or git_entry.is_file()):
            return None
        return GitRepo(validated_repo_path)

    @router.get("/api/workers/probe", status_code=200)
    async def get_worker_probes() -> dict[str, Any]:
        """Return probe results for all registered worker adapters. Never raises."""
        try:
            results = await registry.probe_all()
            return {name: probe.model_dump() for name, probe in results.items()}
        except Exception as exc:
            logger.exception("Error during probe_all: %s", exc)
            return {}

    @router.get("/api/workers/priority", status_code=200)
    async def get_worker_priority() -> dict[str, Any]:
        """Return currently configured worker adapter priority."""
        try:
            settings = settings_store()
            raw_prio = getattr(
                settings,
                "worker_priority",
                getattr(getattr(settings, "policy", None), "worker_priority", ()),
            )
            priority = [str(x) for x in raw_prio]
        except Exception:
            priority = [str(x) for x in getattr(registry, "_priority", ())]
        return {"priority": priority}

    @router.put("/api/workers/priority", status_code=200)
    async def put_worker_priority(body: PutPriorityRequest) -> dict[str, Any]:
        """Validate, persist, and update active worker adapter priority."""
        adapters_map = getattr(registry, "_adapters", {})
        known_adapters = set(adapters_map.keys())

        for name in body.priority:
            if name not in known_adapters:
                raise ValidationFailure(
                    f"Unknown adapter name: {name!r}",
                    details={"name": name, "known": sorted(known_adapters)},
                )

        save_priority(body.priority)
        registry._priority = tuple(body.priority)
        return {"priority": body.priority}

    @router.post("/api/projects/{project_id}/hooks/install", status_code=200)
    async def install_project_hooks(project_id: str) -> dict[str, Any]:
        """Install managed Git hooks and security secrets in project repository."""
        validated_path = _get_validated_project_path(project_id)
        repo = _open_git_repo_or_none(validated_path)
        if repo is None:
            raise ValidationFailure(
                f"Project directory is not initialized with Git (.git missing): {validated_path}",
                details={"project_id": project_id},
            )

        secret = generate_secret()
        push_token = generate_secret()

        vault.set(f"webhook.{project_id}", secret)

        settings = settings_store()
        port = getattr(
            settings,
            "api_port",
            getattr(getattr(settings, "policy", None), "api_port", 8000),
        )
        webhook_url = f"http://127.0.0.1:{port}/api/webhooks/git-event"

        statuses = install_hooks(
            repo,
            project_id=project_id,
            webhook_url=webhook_url,
            secret=secret,
            push_token=push_token,
        )
        return {"hooks": [_serialize_hook_status(s) for s in statuses], "git_initialized": True}

    @router.post("/api/projects/{project_id}/hooks/uninstall", status_code=200)
    async def uninstall_project_hooks(project_id: str) -> dict[str, Any]:
        """Remove Gladron managed Git hooks and clean up secrets."""
        validated_path = _get_validated_project_path(project_id)
        repo = _open_git_repo_or_none(validated_path)
        secret_name = f"webhook.{project_id}"
        if vault.has(secret_name):
            vault.delete(secret_name)

        if repo is None:
            return {"hooks": _uninitialized_hook_statuses(), "git_initialized": False}

        statuses = uninstall_hooks(repo)
        return {"hooks": [_serialize_hook_status(s) for s in statuses], "git_initialized": True}

    @router.get("/api/projects/{project_id}/hooks/status", status_code=200)
    async def get_project_hooks_status(project_id: str) -> dict[str, Any]:
        """Return installation status of Git hooks for project repository."""
        validated_path = _get_validated_project_path(project_id)
        repo = _open_git_repo_or_none(validated_path)
        if repo is None:
            return {"hooks": _uninitialized_hook_statuses(), "git_initialized": False}

        statuses = hook_status(repo)
        return {"hooks": [_serialize_hook_status(s) for s in statuses], "git_initialized": True}

    @router.get("/api/workers/catalog", status_code=200)
    async def get_workers_catalog(
        core_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Return built-in and custom coding CLI tools with live compatible models and setup guides."""
        manifests: list[CliManifest] = []
        if not core_only:
            manifests, _errs = await asyncio.to_thread(_custom_manifests)
        tools = await asyncio.to_thread(
            list_cli_catalog,
            active_model_registry,
            custom_manifests=manifests,
            tool_ids=CORE_CLI_TOOL_IDS if core_only else None,
        )
        return {
            "tools": [tool.model_dump() for tool in tools],
            "synced_at": datetime.now(UTC).isoformat(),
        }

    @router.post("/api/workers/{tool_id}/verify", status_code=200)
    async def verify_worker_tool(tool_id: str) -> dict[str, Any]:
        """Verify installation and version of a built-in or custom coding CLI tool."""
        manifests, _errs = await asyncio.to_thread(_custom_manifests)
        entry = await asyncio.to_thread(
            probe_cli_tool,
            tool_id,
            active_model_registry,
            custom_manifests=manifests,
        )
        if entry.installed:
            ver_suffix = f" ({entry.version})" if entry.version else ""
            diagnostic = f"{entry.display_name} detected at {entry.resolved_path}{ver_suffix}"
        else:
            binaries = ", ".join(entry.binary_names)
            diagnostic = (
                f"{entry.display_name} executable ({binaries}) was not found on PATH "
                "or standard install locations"
            )
        return {
            "tool": entry.model_dump(),
            "ready": entry.installed,
            "diagnostic": diagnostic,
        }

    @router.post("/api/workers/{tool_id}/sync-models", status_code=200)
    async def sync_worker_tool_models(tool_id: str) -> dict[str, Any]:
        """Sync live models for a coding CLI tool (e.g. `agy models`) with registry fallback."""
        manifests, _errs = await asyncio.to_thread(_custom_manifests)
        entry, sync_source = await asyncio.to_thread(
            sync_cli_tool_models,
            tool_id,
            active_model_registry,
            custom_manifests=manifests,
        )
        return {
            "tool_id": entry.tool_id,
            "sync_source": sync_source,
            "models": [model.model_dump() for model in entry.available_models],
            "synced_at": datetime.now(UTC).isoformat(),
        }

    @router.get("/api/workers/custom-clis", status_code=200)
    async def list_custom_clis() -> dict[str, Any]:
        """List all registered custom CLI TOML manifests and their live probe status."""
        manifests, errors = await asyncio.to_thread(_custom_manifests)
        items: list[dict[str, Any]] = []
        for manifest in manifests:
            entry = await asyncio.to_thread(
                probe_custom_cli_manifest,
                manifest,
                active_model_registry,
            )
            items.append(
                _serialize_custom_manifest(
                    manifest,
                    probed={
                        "installed": entry.installed,
                        "resolved_path": entry.resolved_path,
                        "version": entry.version,
                        "registered_in_registry": manifest.name in registry._adapters,
                    },
                )
            )
        return {"items": items, "errors": errors}

    @router.post("/api/workers/custom-clis", status_code=200)
    async def create_custom_cli(body: CreateCustomCliRequest) -> dict[str, Any]:
        """Validate, persist as TOML, probe, and hot-register a custom CLI adapter."""
        if body.raw_toml is not None and body.raw_toml.strip():
            manifest = manifest_from_raw_toml(body.raw_toml)
        else:
            raw_name = (body.name or "").strip()
            valid_id = validate_custom_cli_id(raw_name)
            payload: dict[str, object] = {
                "name": valid_id,
                "command": list(body.command),
                "prompt_via": body.prompt_via,
                "cwd_mode": body.cwd_mode,
                "quota_patterns": list(body.quota_patterns),
                "auth_patterns": list(body.auth_patterns),
                "timeout_s": body.timeout_s,
                "display_name": body.display_name,
                "default_model": body.default_model,
                "compatible_providers": list(body.compatible_providers),
                "docs_url": body.docs_url,
                "env_var_name": body.env_var_name,
                "requires_api_key": body.requires_api_key,
            }
            if body.version_args:
                payload["version_args"] = list(body.version_args)
            manifest = parse_manifest_mapping(payload)

        saved_path = await asyncio.to_thread(
            save_custom_cli_manifest,
            resolved_custom_dir,
            manifest,
        )
        adapter = GenericCliAdapter(manifest)
        registry.register(adapter, prioritize=False)
        entry = await asyncio.to_thread(
            probe_custom_cli_manifest,
            manifest,
            active_model_registry,
        )
        return {
            "created": True,
            "manifest_path": str(saved_path.name),
            "item": _serialize_custom_manifest(
                manifest,
                probed={
                    "installed": entry.installed,
                    "resolved_path": entry.resolved_path,
                    "version": entry.version,
                    "registered_in_registry": manifest.name in registry._adapters,
                },
            ),
            "tool": entry.model_dump(),
        }

    @router.delete("/api/workers/custom-clis/{tool_id}", status_code=200)
    async def remove_custom_cli(tool_id: str) -> dict[str, Any]:
        """Delete a custom CLI TOML manifest and unregister it from the live AdapterRegistry."""
        valid_id = validate_custom_cli_id(tool_id)
        deleted = await asyncio.to_thread(
            delete_custom_cli_manifest,
            resolved_custom_dir,
            valid_id,
        )
        if not deleted:
            raise NotFoundError(
                f"Custom CLI manifest {valid_id!r} not found",
                details={"tool_id": valid_id},
            )
        registry.unregister(valid_id)
        try:
            current_prio = list(getattr(registry, "_priority", ()))
            if valid_id in current_prio:
                next_prio = [p for p in current_prio if p != valid_id]
                if next_prio:
                    save_priority(next_prio)
                    registry._priority = tuple(next_prio)
        except Exception as exc:
            logger.debug("Priority cleanup skipped after deleting %s: %s", valid_id, exc)
        return {"deleted": True, "tool_id": valid_id}

    @router.post("/api/workers/custom-clis/{tool_id}/test", status_code=200)
    async def test_custom_cli(tool_id: str) -> dict[str, Any]:
        """Execute safe non-shell dry-run probe on a registered custom CLI manifest."""
        valid_id = validate_custom_cli_id(tool_id)
        manifests, _errs = await asyncio.to_thread(_custom_manifests)
        manifest = next((m for m in manifests if m.name == valid_id), None)
        if manifest is None:
            raise NotFoundError(
                f"Custom CLI manifest {valid_id!r} not found",
                details={"tool_id": valid_id},
            )
        adapter = GenericCliAdapter(manifest)
        probe_res = await asyncio.to_thread(adapter.probe)
        entry = await asyncio.to_thread(
            probe_custom_cli_manifest,
            manifest,
            active_model_registry,
        )
        return {
            "tool_id": valid_id,
            "ok": probe_res.ok,
            "detail": probe_res.detail,
            "version": probe_res.version,
            "resolved_path": entry.resolved_path,
            "probe_command": list(manifest.version_args),
            "dispatch_preview": list(manifest.command),
            "prompt_via": manifest.prompt_via,
        }

    @router.get("/api/projects/{project_id}/workers/config", status_code=200)
    async def get_project_worker_config(project_id: str) -> dict[str, Any]:
        """Return active coding CLI tool and model configuration for a project."""
        valid_id = validate_project_id(project_id)
        manifests, _errs = await asyncio.to_thread(_custom_manifests)
        allowed_ids = [*SUPPORTED_CLI_TOOL_IDS, *(m.name for m in manifests)]
        stored_raw: Mapping[str, object] | None = None
        reviewer_raw: Mapping[str, object] | None = None
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, valid_id)
            if project is not None and isinstance(project.settings_json, dict):
                candidate = project.settings_json.get("cli_worker")
                if isinstance(candidate, dict):
                    stored_raw = candidate
                rev_cand = project.settings_json.get("reviewer_worker")
                if isinstance(rev_cand, dict):
                    reviewer_raw = rev_cand

        if stored_raw is None:
            stored_raw = worker_config_fallback.get(valid_id)
        return _normalize_worker_config(
            valid_id,
            stored_raw,
            reviewer_raw,
            allowed_tool_ids=allowed_ids,
        )

    @router.put("/api/projects/{project_id}/workers/config", status_code=200)
    async def put_project_worker_config(
        project_id: str,
        body: PutWorkerConfigRequest,
    ) -> dict[str, Any]:
        """Validate and persist active coding CLI tool and model configuration for a project."""
        valid_id = validate_project_id(project_id)
        manifests, _errs = await asyncio.to_thread(_custom_manifests)
        custom_ids = [m.name for m in manifests]
        allowed_coder_ids = (*SUPPORTED_CLI_TOOL_IDS, *custom_ids)
        tool_id_clean = body.active_tool_id.strip()
        if tool_id_clean not in allowed_coder_ids:
            raise ValidationFailure(
                f"Unsupported coding CLI tool: {body.active_tool_id!r}",
                details={
                    "active_tool_id": body.active_tool_id,
                    "supported": list(allowed_coder_ids),
                },
            )

        model_id_clean = body.active_model_id.strip()
        if not model_id_clean:
            raise ValidationFailure(
                "active_model_id must not be empty",
                details={"active_model_id": body.active_model_id},
            )

        rev_tool_clean = (
            body.reviewer_tool_id.strip()
            if isinstance(body.reviewer_tool_id, str) and body.reviewer_tool_id.strip()
            else None
        )
        allowed_reviewer_ids = (*SUPPORTED_CLI_TOOL_IDS, *custom_ids, "antigravity_cli")
        if rev_tool_clean is not None and rev_tool_clean not in allowed_reviewer_ids:
            raise ValidationFailure(
                f"Unsupported reviewer CLI tool: {body.reviewer_tool_id!r}",
                details={
                    "reviewer_tool_id": body.reviewer_tool_id,
                    "supported": list(allowed_reviewer_ids),
                },
            )
        rev_model_clean = (
            body.reviewer_model_id.strip()
            if isinstance(body.reviewer_model_id, str) and body.reviewer_model_id.strip()
            else None
        )

        updated_cfg: dict[str, Any] = {
            "project_id": valid_id,
            "active_tool_id": tool_id_clean,
            "active_model_id": model_id_clean,
            "auto_sync_models": body.auto_sync_models,
            "reviewer_tool_id": rev_tool_clean,
            "reviewer_model_id": rev_model_clean,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        worker_config_fallback[valid_id] = dict(updated_cfg)

        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, valid_id)
            if project is not None:
                settings_map = (
                    dict(project.settings_json)
                    if isinstance(project.settings_json, dict)
                    else {}
                )
                if body.auto_sync_models:
                    settings_map = apply_unified_selection(
                        settings_map,
                        tool_id=tool_id_clean,
                        provider_id=provider_for_tool_id(tool_id_clean),
                        primary_model_id=model_id_clean,
                        catalog_models=active_model_registry.list(),
                        preserve_custom_overrides=True,
                    )
                settings_map["cli_worker"] = dict(updated_cfg)
                if rev_tool_clean is not None or rev_model_clean is not None:
                    settings_map["reviewer_worker"] = {
                        "tool_id": rev_tool_clean or "antigravity_cli",
                        "model_id": rev_model_clean or "",
                    }
                else:
                    settings_map.pop("reviewer_worker", None)
                project.settings_json = settings_map

        return updated_cfg

    return router
