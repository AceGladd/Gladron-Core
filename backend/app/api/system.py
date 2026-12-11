"""System lifecycle and detached self-update FastAPI routes."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess  # nosec B404
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from fastapi import APIRouter, Depends, status
from pydantic import ConfigDict, Field

from app.core.auth import TokenAuth
from app.core.config import DEFAULT_ENABLED_PROVIDERS, Settings
from app.core.errors import ConfigError, ExecError, NotFoundError, StaleStateError
from app.core.flight_log import FlightRecorder
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.core.winapi import is_named_mutex_held, is_process_running, is_windows

logger = logging.getLogger("gladron.api.system")

SELF_UPDATE_MUTEX_NAME: Final[str] = r"Local\GladronCoreSelfUpdateMutex"
BUILD_EXE_MUTEX_NAME: Final[str] = r"Local\GladronCoreBuildExeMutex"
_SPAWNING_GRACE_S: Final[float] = 10.0

_SELF_UPDATE_LOCKS_GUARD = threading.Lock()
_SELF_UPDATE_LOCKS: dict[str, threading.Lock] = {}


def _repo_update_lock(resolved_root: Path) -> threading.Lock:
    key = str(resolved_root).casefold()
    with _SELF_UPDATE_LOCKS_GUARD:
        lock = _SELF_UPDATE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SELF_UPDATE_LOCKS[key] = lock
        return lock


def _read_active_lock_pid(lock_path: Path, is_pid_alive: Callable[[int], bool]) -> int | None:
    if not lock_path.is_file():
        return None
    try:
        raw = lock_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid_val = data.get("pid")
    if isinstance(pid_val, int) and pid_val > 0:
        if is_pid_alive(pid_val):
            return pid_val
        return None
    started_mono = data.get("started_monotonic")
    if (
        isinstance(started_mono, (int, float))
        and (time.monotonic() - float(started_mono)) < _SPAWNING_GRACE_S
    ):
        return 0
    return None

__all__ = [
    "BUILD_EXE_MUTEX_NAME",
    "SELF_UPDATE_MUTEX_NAME",
    "PutUiPreferencesRequest",
    "SelfUpdateSpawner",
    "SelfUpdateTriggerRequest",
    "SelfUpdateTriggerResponse",
    "UiPreferencesResponse",
    "build_system_router",
    "detached_creation_flags",
]


class UiPreferencesResponse(FrozenModel):
    """Persisted streamlined UI, provider visibility, and optional security toggles."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    show_extra_providers: bool = False
    enabled_providers: list[str] = Field(default_factory=lambda: list(DEFAULT_ENABLED_PROVIDERS))
    security_gates_enabled: bool = False
    advanced_workspace_enabled: bool = False
    gemini_quota_only_models: bool = True
    gemini_auto_rotate_quota: bool = True
    gemini_embeddings_enabled: bool = False


class PutUiPreferencesRequest(FrozenModel):
    """Partial update payload for PUT /api/system/preferences."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    show_extra_providers: bool | None = None
    enabled_providers: list[str] | None = None
    security_gates_enabled: bool | None = None
    advanced_workspace_enabled: bool | None = None
    gemini_quota_only_models: bool | None = None
    gemini_auto_rotate_quota: bool | None = None
    gemini_embeddings_enabled: bool | None = None


class SelfUpdateTriggerRequest(FrozenModel):
    """Optional configuration accepted by POST /api/system/self-update."""

    auto_restart: bool = Field(default=True)
    no_lock_wait: bool = Field(default=False)


class SelfUpdateTriggerResponse(FrozenModel):
    """202 Accepted response returned after spawning the detached self-update worker."""

    accepted: bool = True
    pid: int
    log_path: str
    script: str
    message: str


class SelfUpdateSpawner(Protocol):
    """Protocol for launching a detached OS process to execute the self-update build."""

    def __call__(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        log_path: Path,
        creationflags: int,
    ) -> int: ...


def detached_creation_flags() -> int:
    """Return Windows creation flags isolating the child from the desktop app process group."""
    if not is_windows():
        return 0
    no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    new_group = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
    return no_window | new_group


def _finalize_spawn_lock(
    lock_path: Path,
    *,
    spawning_text: str,
    lock_payload: dict[str, object],
    pid: int,
    is_pid_alive: Callable[[int], bool],
) -> None:
    """Update or clean up the spawning lock without overwriting apply_update.ps1 changes."""
    if not lock_path.is_file():
        return
    try:
        current_text = lock_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.debug("Self-update lock file disappeared before finalize: %s", exc)
        return
    if current_text != spawning_text:
        return
    if not is_pid_alive(pid):
        lock_path.unlink(missing_ok=True)
        return
    updated = dict(lock_payload)
    updated["pid"] = pid
    updated["state"] = "running"
    try:
        lock_path.write_text(
            json.dumps(updated) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    except OSError as exc:
        logger.debug("Self-update lock file could not be updated after spawn: %s", exc)


def _default_spawn_detached(
    cmd: list[str],
    *,
    cwd: Path,
    log_path: Path,
    creationflags: int,
) -> int:
    """Spawn a detached process with stdout/stderr written directly to self_update.log."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with log_path.open("a", encoding="utf-8", newline="\n") as log_handle:
            log_handle.write(f"[{stamp}] Spawning detached self-update: {' '.join(cmd)}\n")
            log_handle.flush()
            proc = subprocess.Popen(  # noqa: S603  # nosec B603
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                close_fds=True,
            )
            pid = int(proc.pid)
            wait_fn = getattr(proc, "wait", None)
            if callable(wait_fn):
                threading.Thread(
                    target=wait_fn,
                    name=f"self-update-reaper-{pid}",
                    daemon=True,
                ).start()
            return pid
    except OSError as exc:
        raise ExecError(f"Failed to launch detached self-update process: {exc}") from exc


def build_system_router(
    *,
    token_auth: TokenAuth,
    repo_root: Path,
    flight_recorder: FlightRecorder | None = None,
    spawner: SelfUpdateSpawner | None = None,
    pid_checker: Callable[[int], bool] | None = None,
    settings_store: Callable[[], Settings] | None = None,
    save_preferences: Callable[[dict[str, object]], Settings] | None = None,
    detect_cli_providers: Callable[[], list[str]] | None = None,
) -> APIRouter:
    """Build authenticated `/api/system` router for self-update, preferences, and host lifecycle."""
    router = APIRouter(
        tags=["system"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )
    resolved_root = Path(repo_root).resolve()
    spawn_fn = spawner or _default_spawn_detached
    is_pid_alive = pid_checker or is_process_running
    fallback_prefs: dict[str, object] = {
        "show_extra_providers": False,
        "enabled_providers": list(DEFAULT_ENABLED_PROVIDERS),
        "security_gates_enabled": False,
        "advanced_workspace_enabled": False,
        "gemini_quota_only_models": True,
        "gemini_auto_rotate_quota": True,
        "gemini_embeddings_enabled": False,
    }

    def _normalize_enabled_providers(raw: object) -> list[str]:
        if not isinstance(raw, (list, tuple, set, frozenset)):
            return list(DEFAULT_ENABLED_PROVIDERS)
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            val = str(item).strip().lower()
            if val == "antigravity":
                val = "antigravity_cli"
            elif val == "codex":
                val = "codex_cli"
            if val and val not in seen:
                seen.add(val)
                out.append(val)
        return out

    async def _from_settings(obj: Settings) -> UiPreferencesResponse:
        enabled = list(obj.enabled_providers)
        if "enabled_providers" not in obj.model_fields_set and detect_cli_providers is not None:
            enabled.extend(await asyncio.to_thread(detect_cli_providers))
        return UiPreferencesResponse(
            show_extra_providers=bool(getattr(obj, "show_extra_providers", False)),
            enabled_providers=_normalize_enabled_providers(enabled),
            security_gates_enabled=bool(getattr(obj, "security_gates_enabled", False)),
            advanced_workspace_enabled=bool(getattr(obj, "advanced_workspace_enabled", False)),
            gemini_quota_only_models=bool(getattr(obj, "gemini_quota_only_models", True)),
            gemini_auto_rotate_quota=bool(getattr(obj, "gemini_auto_rotate_quota", True)),
            gemini_embeddings_enabled=bool(getattr(obj, "gemini_embeddings_enabled", False)),
        )

    async def _read_preferences() -> UiPreferencesResponse:
        if settings_store is not None:
            return await _from_settings(settings_store())
        return UiPreferencesResponse(
            show_extra_providers=bool(fallback_prefs["show_extra_providers"]),
            enabled_providers=_normalize_enabled_providers(fallback_prefs["enabled_providers"]),
            security_gates_enabled=bool(fallback_prefs["security_gates_enabled"]),
            advanced_workspace_enabled=bool(fallback_prefs["advanced_workspace_enabled"]),
            gemini_quota_only_models=bool(fallback_prefs["gemini_quota_only_models"]),
            gemini_auto_rotate_quota=bool(fallback_prefs["gemini_auto_rotate_quota"]),
            gemini_embeddings_enabled=bool(fallback_prefs["gemini_embeddings_enabled"]),
        )

    @router.get("/api/system/preferences", response_model=UiPreferencesResponse)
    async def get_ui_preferences() -> UiPreferencesResponse:
        """Return persisted streamlined UI, provider visibility, and optional security preferences."""
        return await _read_preferences()

    @router.put("/api/system/preferences", response_model=UiPreferencesResponse)
    async def put_ui_preferences(body: PutUiPreferencesRequest) -> UiPreferencesResponse:
        """Persist updated UI, provider visibility, and optional security preferences."""
        updates: dict[str, object] = {}
        for field_name in (
            "show_extra_providers",
            "security_gates_enabled",
            "advanced_workspace_enabled",
            "gemini_quota_only_models",
            "gemini_auto_rotate_quota",
            "gemini_embeddings_enabled",
        ):
            val = getattr(body, field_name)
            if val is not None:
                updates[field_name] = bool(val)
        if body.enabled_providers is not None:
            updates["enabled_providers"] = _normalize_enabled_providers(body.enabled_providers)

        if updates:
            if save_preferences is not None:
                return await _from_settings(save_preferences(updates))
            fallback_prefs.update(updates)
        return await _read_preferences()

    @router.post(
        "/api/system/self-update",
        response_model=SelfUpdateTriggerResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def trigger_self_update(
        body: SelfUpdateTriggerRequest | None = None,
    ) -> SelfUpdateTriggerResponse:
        opts = body if body is not None else SelfUpdateTriggerRequest()
        update_script = resolved_root / "scripts" / "apply_update.ps1"
        if not update_script.is_file():
            raise NotFoundError(f"Self-update script not found at {update_script}")

        ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
        if ps_exe is None:
            if is_windows():
                ps_exe = "powershell.exe"
            else:
                raise ConfigError("PowerShell executable not found for self-update build")

        repo_lock = _repo_update_lock(resolved_root)
        if not repo_lock.acquire(blocking=False):
            raise StaleStateError("Self-update launch already in progress.")

        lock_path = resolved_root / "logs" / "self_update.lock"
        try:
            if is_named_mutex_held(SELF_UPDATE_MUTEX_NAME) or is_named_mutex_held(
                BUILD_EXE_MUTEX_NAME
            ):
                raise StaleStateError("A Gladron Core self-update or build is already running.")

            active_pid = _read_active_lock_pid(lock_path, is_pid_alive)
            if active_pid is not None:
                raise StaleStateError(
                    f"A Gladron Core self-update is already running (PID={active_pid})."
                )

            cmd = [
                ps_exe,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(update_script),
                "-Foreground",
            ]
            if opts.auto_restart:
                cmd.append("-AutoRestart")
            else:
                cmd.append("-NoAutoRestart")
            if opts.no_lock_wait:
                cmd.append("-NoLockWait")

            log_path = resolved_root / "logs" / "self_update.log"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            lock_payload: dict[str, object] = {
                "pid": 0,
                "started_at": stamp,
                "started_monotonic": time.monotonic(),
                "state": "spawning",
            }
            spawning_text = json.dumps(lock_payload) + "\n"
            lock_path.write_text(
                spawning_text,
                encoding="utf-8",
                newline="\n",
            )
            try:
                pid = spawn_fn(
                    cmd,
                    cwd=resolved_root,
                    log_path=log_path,
                    creationflags=detached_creation_flags(),
                )
            except Exception:
                lock_path.unlink(missing_ok=True)
                raise

            _finalize_spawn_lock(
                lock_path,
                spawning_text=spawning_text,
                lock_payload=lock_payload,
                pid=pid,
                is_pid_alive=is_pid_alive,
            )

            if isinstance(flight_recorder, FlightRecorder):
                flight_recorder.record(
                    source="lifecycle",
                    category="system.self_update",
                    level="INFO",
                    component="system_router",
                    message="Detached self-update build triggered",
                    detail={
                        "pid": pid,
                        "auto_restart": opts.auto_restart,
                        "no_lock_wait": opts.no_lock_wait,
                        "log_path": str(log_path),
                    },
                )

            return SelfUpdateTriggerResponse(
                accepted=True,
                pid=pid,
                log_path=str(log_path),
                script=str(update_script),
                message="Detached Gladron Core rebuild and restart scheduled.",
            )
        finally:
            repo_lock.release()

    return router
