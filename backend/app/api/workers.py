"""API router for worker adapter probes, priority configuration, and repository Git hooks."""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import Field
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
    HookStatus,
    generate_secret,
    hook_status,
    install_hooks,
    uninstall_hooks,
)
from app.git.repo import GitRepo
from app.llm.registry import ModelRegistry
from app.memory.brain_store import validate_project_id
from app.workers.cli_catalog import (
    SUPPORTED_CLI_TOOL_IDS,
    list_cli_catalog,
    probe_cli_tool,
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


def _serialize_hook_status(status: HookStatus) -> dict[str, Any]:
    return {
        "name": status.name,
        "installed": status.installed,
        "managed": status.managed,
        "has_backup": status.has_backup,
    }


def _normalize_worker_config(
    project_id: str, raw: Mapping[str, object] | None
) -> dict[str, Any]:
    source = raw if raw is not None else {}
    tool_id = source.get("active_tool_id")
    model_id = source.get("active_model_id")
    auto_sync = source.get("auto_sync_models")
    updated_at = source.get("updated_at")
    return {
        "project_id": project_id,
        "active_tool_id": (
            tool_id
            if isinstance(tool_id, str) and tool_id in SUPPORTED_CLI_TOOL_IDS
            else "claude_code"
        ),
        "active_model_id": (
            model_id
            if isinstance(model_id, str) and model_id.strip()
            else "claude-sonnet-4-5"
        ),
        "auto_sync_models": auto_sync if isinstance(auto_sync, bool) else True,
        "updated_at": (
            updated_at
            if isinstance(updated_at, str) and updated_at.strip()
            else datetime.now(UTC).isoformat()
        ),
    }


def build_workers_router(
    *,
    token_auth: TokenAuth,
    registry: AdapterRegistry,
    settings_store: Callable[[], Settings],
    save_priority: Callable[[Sequence[str]], None],
    vault: SecretVault,
    session_factory: sessionmaker[Session],
    model_registry: ModelRegistry | None = None,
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
    worker_config_fallback: dict[str, dict[str, Any]] = {}

    router = APIRouter(
        tags=["workers"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    def _get_project_repo(project_id: str) -> GitRepo:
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

        settings = settings_store()
        raw_roots = getattr(
            settings,
            "allowed_project_roots",
            getattr(getattr(settings, "policy", None), "allowed_project_roots", []),
        )
        allowed_roots = [Path(r) for r in raw_roots]
        validated_repo_path = resolve_within(repo_path_raw, allowed_roots, must_exist=True)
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
        repo = _get_project_repo(project_id)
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
        return {"hooks": [_serialize_hook_status(s) for s in statuses]}

    @router.post("/api/projects/{project_id}/hooks/uninstall", status_code=200)
    async def uninstall_project_hooks(project_id: str) -> dict[str, Any]:
        """Remove Gladron managed Git hooks and clean up secrets."""
        repo = _get_project_repo(project_id)
        secret_name = f"webhook.{project_id}"
        if vault.has(secret_name):
            vault.delete(secret_name)

        statuses = uninstall_hooks(repo)
        return {"hooks": [_serialize_hook_status(s) for s in statuses]}

    @router.get("/api/projects/{project_id}/hooks/status", status_code=200)
    async def get_project_hooks_status(project_id: str) -> dict[str, Any]:
        """Return installation status of Git hooks for project repository."""
        repo = _get_project_repo(project_id)
        statuses = hook_status(repo)
        return {"hooks": [_serialize_hook_status(s) for s in statuses]}

    @router.get("/api/workers/catalog", status_code=200)
    async def get_workers_catalog() -> dict[str, Any]:
        """Return all 6 supported coding CLI tools with live compatible models and setup guides."""
        tools = await asyncio.to_thread(list_cli_catalog, active_model_registry)
        return {
            "tools": [tool.model_dump() for tool in tools],
            "synced_at": datetime.now(UTC).isoformat(),
        }

    @router.post("/api/workers/{tool_id}/verify", status_code=200)
    async def verify_worker_tool(tool_id: str) -> dict[str, Any]:
        """Verify installation and version of a coding CLI tool."""
        entry = await asyncio.to_thread(probe_cli_tool, tool_id, active_model_registry)
        if entry.installed:
            ver_suffix = f" ({entry.version})" if entry.version else ""
            diagnostic = f"{entry.display_name} detected at {entry.resolved_path}{ver_suffix}"
        else:
            binaries = ", ".join(entry.binary_names)
            diagnostic = f"{entry.display_name} executable ({binaries}) was not found on PATH"
        return {
            "tool": entry.model_dump(),
            "ready": entry.installed,
            "diagnostic": diagnostic,
        }

    @router.get("/api/projects/{project_id}/workers/config", status_code=200)
    async def get_project_worker_config(project_id: str) -> dict[str, Any]:
        """Return active coding CLI tool and model configuration for a project."""
        valid_id = validate_project_id(project_id)
        stored_raw: Mapping[str, object] | None = None
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, valid_id)
            if project is not None and isinstance(project.settings_json, dict):
                candidate = project.settings_json.get("cli_worker")
                if isinstance(candidate, dict):
                    stored_raw = candidate

        if stored_raw is None:
            stored_raw = worker_config_fallback.get(valid_id)
        return _normalize_worker_config(valid_id, stored_raw)

    @router.put("/api/projects/{project_id}/workers/config", status_code=200)
    async def put_project_worker_config(
        project_id: str,
        body: PutWorkerConfigRequest,
    ) -> dict[str, Any]:
        """Validate and persist active coding CLI tool and model configuration for a project."""
        valid_id = validate_project_id(project_id)
        tool_id_clean = body.active_tool_id.strip()
        if tool_id_clean not in SUPPORTED_CLI_TOOL_IDS:
            raise ValidationFailure(
                f"Unsupported coding CLI tool: {body.active_tool_id!r}",
                details={
                    "active_tool_id": body.active_tool_id,
                    "supported": list(SUPPORTED_CLI_TOOL_IDS),
                },
            )

        model_id_clean = body.active_model_id.strip()
        if not model_id_clean:
            raise ValidationFailure(
                "active_model_id must not be empty",
                details={"active_model_id": body.active_model_id},
            )

        updated_cfg: dict[str, Any] = {
            "project_id": valid_id,
            "active_tool_id": tool_id_clean,
            "active_model_id": model_id_clean,
            "auto_sync_models": body.auto_sync_models,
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
                settings_map["cli_worker"] = dict(updated_cfg)
                project.settings_json = settings_map

        return updated_cfg

    return router
