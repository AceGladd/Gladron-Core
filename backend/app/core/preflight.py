"""Zero-token deterministic Pre-Flight Circuit Breaker (<500ms fail-fast health gate)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from pydantic import ConfigDict, Field

from app.core.deep_analyzer import DiscoveredVerifySuite
from app.core.errors import GladronError
from app.core.security import SecretVault
from app.core.types import FrozenModel
from app.llm.factory import VAULT_KEY_NAMES
from app.llm.providers.antigravity_cli import resolve_agy_binary
from app.llm.types import ProviderClient
from app.memory.brain_store import BrainStore

__all__ = [
    "PreflightBlockedError",
    "PreflightCheckItem",
    "PreflightResult",
    "run_preflight_check",
]


class PreflightCheckItem(FrozenModel):
    """Single deterministic pre-flight subsystem check outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subsystem: str
    ok: bool
    critical: bool = True
    detail: str
    fix_action: str = ""


class PreflightResult(FrozenModel):
    """Aggregate result of the zero-token pre-flight circuit breaker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    checks: list[PreflightCheckItem] = Field(default_factory=list)
    failed_critical: list[PreflightCheckItem] = Field(default_factory=list)
    duration_ms: int = Field(default=0, ge=0)
    error_message: str | None = None


class PreflightBlockedError(GladronError):
    """Raised when one or more critical pre-flight checks fail before model invocation."""

    code = "PREFLIGHT_BLOCKED"

    def __init__(self, result: PreflightResult) -> None:
        self.result = result
        message = result.error_message or "[PRE-FLIGHT BLOCKED] Critical health check failed."
        super().__init__(
            message,
            details={
                "failed_subsystems": [c.subsystem for c in result.failed_critical],
                "duration_ms": result.duration_ms,
            },
        )

    def to_payload(self) -> dict[str, object]:
        """Return a JSON-serializable payload describing the zero-token pre-flight block."""
        return {
            "code": self.code,
            "duration_ms": self.result.duration_ms,
            "failed_critical": [
                {
                    "subsystem": c.subsystem,
                    "detail": c.detail,
                    "fix_action": c.fix_action,
                }
                for c in self.result.failed_critical
            ],
            "tokens_spent": 0,
        }


def _extract_route_from_settings(
    project_settings: Mapping[str, object] | None,
) -> tuple[str, str, str]:
    """Extract (provider, model, tool_id) from project settings_json."""
    if not isinstance(project_settings, Mapping):
        return "", "", ""

    raw_llm = project_settings.get("llm")
    llm_cfg = raw_llm if isinstance(raw_llm, Mapping) else {}
    raw_routes = llm_cfg.get("routes")
    routes = raw_routes if isinstance(raw_routes, Mapping) else {}

    provider = ""
    model = ""
    for key in ("chat", "default"):
        entry = routes.get(key)
        if isinstance(entry, Mapping):
            p = str(entry.get("provider") or "").strip()
            m = str(entry.get("model") or "").strip()
            if p and m:
                provider, model = p, m
                break

    raw_pref = project_settings.get("model_preference")
    pref = raw_pref if isinstance(raw_pref, Mapping) else {}
    if not provider:
        provider = str(pref.get("provider") or "").strip()
    if not model:
        model = str(pref.get("model") or "").strip()

    raw_cli = project_settings.get("cli_worker")
    cli_cfg = raw_cli if isinstance(raw_cli, Mapping) else {}
    tool_id = str(cli_cfg.get("active_tool_id") or "").strip()
    if not model:
        model = str(cli_cfg.get("active_model_id") or "").strip()

    return provider, model, tool_id


def _check_repository(repo_root: Path, *, require_writable: bool) -> PreflightCheckItem:
    if not repo_root.exists() or not repo_root.is_dir():
        return PreflightCheckItem(
            subsystem="repository",
            ok=False,
            critical=True,
            detail=f"Target repository path does not exist or is not a directory: {repo_root}",
            fix_action=(
                "Verify the project folder path in Project Settings "
                "or restore the repository directory."
            ),
        )

    if not os.access(repo_root, os.R_OK):
        return PreflightCheckItem(
            subsystem="repository",
            ok=False,
            critical=True,
            detail=f"Target repository is not readable: {repo_root}",
            fix_action="Grant read/write filesystem permissions to the target repository folder.",
        )

    if require_writable:
        try:
            with tempfile.NamedTemporaryFile(
                dir=repo_root,
                prefix=".gladron_pf_",
                delete=True,
            ) as probe:
                probe.write(b"ok")
                probe.flush()
        except OSError as exc:
            return PreflightCheckItem(
                subsystem="repository",
                ok=False,
                critical=True,
                detail=f"Target repository is not writable ({repo_root}): {exc}",
                fix_action="Ensure the repository directory is writable and not locked by another process.",
            )

    return PreflightCheckItem(
        subsystem="repository",
        ok=True,
        critical=True,
        detail=f"Repository accessible: {repo_root}",
    )


def _check_provider_auth(
    *,
    provider: str,
    tool_id: str,
    providers: Mapping[str, ProviderClient] | None,
    vault: SecretVault | None,
) -> PreflightCheckItem:
    if not provider:
        return PreflightCheckItem(
            subsystem="provider_auth",
            ok=False,
            critical=True,
            detail="No provider configured for authentication/binary check.",
            fix_action="Select a provider and model in Settings -> Models.",
        )

    client: Any = providers.get(provider) if providers is not None else None
    is_cli = provider == "antigravity_cli" or provider.endswith("_cli")

    if client is not None:
        is_avail_fn = getattr(client, "is_available", None)
        if callable(is_avail_fn):
            try:
                if bool(is_avail_fn()):
                    return PreflightCheckItem(
                        subsystem="provider_auth",
                        ok=True,
                        critical=True,
                        detail=f"Provider '{provider}' binary/client is available.",
                    )
                return PreflightCheckItem(
                    subsystem="provider_auth",
                    ok=False,
                    critical=True,
                    detail=f"Configured CLI provider '{provider}' binary is not resolvable or unhealthy.",
                    fix_action=(
                        f"Install or repair the '{tool_id or provider}' CLI binary on PATH "
                        "and verify with Doctor."
                    ),
                )
            except Exception as exc:
                return PreflightCheckItem(
                    subsystem="provider_auth",
                    ok=False,
                    critical=True,
                    detail=f"Provider '{provider}' availability check failed: {exc}",
                    fix_action="Run Doctor diagnostics and verify CLI installation.",
                )

        if bool(getattr(client, "local", False)):
            return PreflightCheckItem(
                subsystem="provider_auth",
                ok=True,
                critical=True,
                detail=f"Local provider '{provider}' configured.",
            )

        key_getter = getattr(client, "key_getter", None)
        if callable(key_getter):
            try:
                if key_getter() is not None:
                    return PreflightCheckItem(
                        subsystem="provider_auth",
                        ok=True,
                        critical=True,
                        detail=f"API key resolved for provider '{provider}'.",
                    )
            except Exception as exc:
                return PreflightCheckItem(
                    subsystem="provider_auth",
                    ok=False,
                    critical=True,
                    detail=f"API key lookup failed for '{provider}': {exc}",
                    fix_action=f"Set a valid API key for '{provider}' in Settings -> Providers.",
                )
            return PreflightCheckItem(
                subsystem="provider_auth",
                ok=False,
                critical=True,
                detail=f"Missing API key in vault for direct API provider '{provider}'.",
                fix_action=f"Add an API key for '{provider}' in Settings -> Providers.",
            )

        # Registered ProviderClient without key_getter/is_available (e.g., in-memory or custom)
        if vault is not None and not is_cli:
            vault_key = VAULT_KEY_NAMES.get(provider)
            has_key = vault.has(provider) or (vault_key is not None and vault.has(vault_key))
            if not has_key and provider in VAULT_KEY_NAMES:
                return PreflightCheckItem(
                    subsystem="provider_auth",
                    ok=False,
                    critical=True,
                    detail=f"Missing API key in vault for provider '{provider}'.",
                    fix_action=f"Add an API key for '{provider}' in Settings -> Providers.",
                )
        return PreflightCheckItem(
            subsystem="provider_auth",
            ok=True,
            critical=True,
            detail=f"Provider '{provider}' is registered and ready.",
        )

    # Provider not present in providers map; check binary or vault directly
    if is_cli:
        if provider == "antigravity_cli":
            if resolve_agy_binary() is not None:
                return PreflightCheckItem(
                    subsystem="provider_auth",
                    ok=True,
                    critical=True,
                    detail="Antigravity CLI binary resolved on system.",
                )
            return PreflightCheckItem(
                subsystem="provider_auth",
                ok=False,
                critical=True,
                detail="Antigravity CLI binary (`agy.exe`) not found on PATH or %LOCALAPPDATA%\\agy\\bin.",
                fix_action=(
                    "Install Antigravity CLI (`agy`) or select a configured "
                    "provider in Settings -> Models."
                ),
            )
        bin_name = tool_id or provider.removesuffix("_cli")
        if shutil.which(bin_name) is not None:
            return PreflightCheckItem(
                subsystem="provider_auth",
                ok=True,
                critical=True,
                detail=f"CLI binary '{bin_name}' resolved on PATH.",
            )
        return PreflightCheckItem(
            subsystem="provider_auth",
            ok=False,
            critical=True,
            detail=f"Configured CLI binary '{bin_name}' is not installed or not on PATH.",
            fix_action=(
                f"Install '{bin_name}' and ensure it is on PATH, "
                "or choose another runner in Settings."
            ),
        )

    if vault is not None:
        vault_key = VAULT_KEY_NAMES.get(provider)
        if vault.has(provider) or (vault_key is not None and vault.has(vault_key)):
            return PreflightCheckItem(
                subsystem="provider_auth",
                ok=True,
                critical=True,
                detail=f"API key present in vault for '{provider}'.",
            )

    return PreflightCheckItem(
        subsystem="provider_auth",
        ok=False,
        critical=True,
        detail=f"Provider '{provider}' is not configured or missing credentials.",
        fix_action=f"Configure '{provider}' API key in Settings -> Providers or select an available model.",
    )


def _check_brain_and_rules(
    *,
    repo_root: Path,
    brain: BrainStore | None,
    global_rules_path: Path | None,
) -> PreflightCheckItem:
    if brain is not None:
        try:
            brain.root.mkdir(parents=True, exist_ok=True)
            if not brain.root.is_dir() or not os.access(brain.root, os.R_OK):
                return PreflightCheckItem(
                    subsystem="brain_rules",
                    ok=False,
                    critical=True,
                    detail=f"BrainStore directory is unreadable: {brain.root}",
                    fix_action="Check filesystem permissions for the Gladron Brain data directory.",
                )
            project_rules_file = brain.root / "Rules.md"
            if project_rules_file.exists():
                project_rules_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return PreflightCheckItem(
                subsystem="brain_rules",
                ok=False,
                critical=True,
                detail=f"Project BrainStore / Rules.md is unreadable or invalid UTF-8: {exc}",
                fix_action="Repair or re-save project Rules.md as valid UTF-8 in Rules Hub.",
            )

    if global_rules_path is not None and global_rules_path.exists():
        try:
            global_rules_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return PreflightCheckItem(
                subsystem="brain_rules",
                ok=False,
                critical=True,
                detail=f"Global Rules.md ({global_rules_path}) is unreadable or invalid UTF-8: {exc}",
                fix_action="Fix permissions or UTF-8 encoding of Global Rules.md in Rules Hub.",
            )

    repo_rules = repo_root / ".gladron_brain" / "Rules.md"
    if repo_rules.exists():
        try:
            repo_rules.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return PreflightCheckItem(
                subsystem="brain_rules",
                ok=False,
                critical=True,
                detail=f"Repository Rules.md ({repo_rules}) is unreadable or invalid UTF-8: {exc}",
                fix_action="Fix permissions or UTF-8 encoding of .gladron_brain/Rules.md.",
            )

    return PreflightCheckItem(
        subsystem="brain_rules",
        ok=True,
        critical=True,
        detail="Global + Project Rules.md and BrainStore are readable and valid.",
    )


def _is_executable_resolvable(exe: str) -> bool:
    cleaned = exe.strip()
    if not cleaned:
        return False
    p = Path(cleaned)
    if p.is_file():
        return True
    return shutil.which(cleaned) is not None


def _check_verify_tools(
    suites: Sequence[DiscoveredVerifySuite] | None,
) -> PreflightCheckItem:
    if not suites:
        return PreflightCheckItem(
            subsystem="verify_tools",
            ok=True,
            critical=True,
            detail="No verification suites configured (skipped).",
        )

    missing: list[str] = []
    checked = 0
    for suite in suites:
        for group in (suite.lint_cmds, suite.type_cmds, suite.test_cmds):
            for cmd in group[:1]:
                if not cmd:
                    continue
                checked += 1
                exe = cmd[0]
                if not _is_executable_resolvable(exe):
                    missing.append(exe)

    if missing:
        dedup = sorted(set(missing))
        return PreflightCheckItem(
            subsystem="verify_tools",
            ok=False,
            critical=True,
            detail=f"Configured verification tool(s) not resolvable: {', '.join(dedup)}",
            fix_action=(
                "Install the missing verification tool(s) in the project virtualenv/node_modules "
                "or re-run Deep Analysis to refresh verify_suites.json."
            ),
        )

    return PreflightCheckItem(
        subsystem="verify_tools",
        ok=True,
        critical=True,
        detail=f"All {checked} configured verification tool(s) resolved.",
    )


_SCRIPT_EXTENSIONS: Final[tuple[str, ...]] = (
    ".py",
    ".ps1",
    ".sh",
    ".bat",
    ".cmd",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
)
_QUOTA_STALE_SECONDS: Final[float] = 45.0 * 60.0


def _check_antigravity_cli_health(
    *,
    provider: str,
    tool_id: str,
    providers: Mapping[str, ProviderClient] | None,
) -> PreflightCheckItem | None:
    """Verify CLI binary resolves, exists on disk, and is readable when using a CLI provider."""
    is_cli = provider == "antigravity_cli" or provider.endswith("_cli")
    if not is_cli:
        return None

    client: Any = providers.get(provider) if providers is not None else None
    if client is not None:
        is_avail_fn = getattr(client, "is_available", None)
        if callable(is_avail_fn):
            try:
                if not bool(is_avail_fn()):
                    return PreflightCheckItem(
                        subsystem="antigravity_cli_health",
                        ok=False,
                        critical=True,
                        detail=f"CLI provider '{provider}' reported unavailable.",
                        fix_action=f"Verify the {provider} installation and its sign-in status.",
                    )
            except Exception as exc:
                return PreflightCheckItem(
                    subsystem="antigravity_cli_health",
                    ok=False,
                    critical=True,
                    detail=f"CLI health check raised error for '{provider}': {exc}",
                    fix_action="Repair CLI installation and re-run Deep Scan.",
                )
            raw_bin = getattr(client, "binary", None) or getattr(client, "_binary", None)
            if isinstance(raw_bin, (str, Path)):
                bp = Path(raw_bin)
                if bp.is_absolute() and not (bp.is_file() and os.access(bp, os.R_OK)):
                    return PreflightCheckItem(
                        subsystem="antigravity_cli_health",
                        ok=False,
                        critical=True,
                        detail=f"CLI binary does not exist or is not readable: {bp}",
                        fix_action="Verify binary permissions or reinstall the CLI.",
                    )
            return PreflightCheckItem(
                subsystem="antigravity_cli_health",
                ok=True,
                critical=True,
                detail=f"CLI provider '{provider}' health verified.",
            )

    if provider == "antigravity_cli":
        resolved = resolve_agy_binary()
        if resolved is None:
            return PreflightCheckItem(
                subsystem="antigravity_cli_health",
                ok=False,
                critical=True,
                detail="Antigravity CLI (`agy.exe`) not found on PATH or %LOCALAPPDATA%\\agy\\bin.",
                fix_action="Install Antigravity CLI (`agy`) or update PATH.",
            )
        resolved_p = Path(resolved)
        if not (resolved_p.is_file() and os.access(resolved_p, os.R_OK)):
            return PreflightCheckItem(
                subsystem="antigravity_cli_health",
                ok=False,
                critical=True,
                detail=f"Antigravity CLI binary is unreadable: {resolved_p}",
                fix_action="Check file permissions on agy.exe.",
            )
        return PreflightCheckItem(
            subsystem="antigravity_cli_health",
            ok=True,
            critical=True,
            detail=f"Antigravity CLI binary verified: {resolved_p}",
        )

    bin_name = tool_id or provider.removesuffix("_cli")
    found = shutil.which(bin_name)
    if found is None:
        return PreflightCheckItem(
            subsystem="antigravity_cli_health",
            ok=False,
            critical=True,
            detail=f"CLI binary '{bin_name}' not found on PATH.",
            fix_action=f"Install '{bin_name}' and ensure it is on PATH.",
        )
    fp = Path(found)
    if not (fp.is_file() and os.access(fp, os.R_OK)):
        return PreflightCheckItem(
            subsystem="antigravity_cli_health",
            ok=False,
            critical=True,
            detail=f"CLI binary '{fp}' is not readable.",
            fix_action=f"Check file permissions on '{fp}'.",
        )
    return PreflightCheckItem(
        subsystem="antigravity_cli_health",
        ok=True,
        critical=True,
        detail=f"CLI binary verified: {fp}",
    )


def _extract_script_refs(obj: object, *, key_hint: str = "") -> list[str]:
    refs: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            refs.extend(_extract_script_refs(v, key_hint=str(k).lower()))
    elif isinstance(obj, list):
        for item in obj:
            refs.extend(_extract_script_refs(item, key_hint=key_hint))
    elif isinstance(obj, str):
        s = obj.strip()
        if not s or s.startswith(("http://", "https://", "-")):
            return refs
        if key_hint in ("command", "cmd") and (" " in s or "\t" in s):
            try:
                tokens = shlex.split(s, posix=False)
            except ValueError:
                tokens = s.split()
            for tok in tokens:
                cleaned = tok.strip("\"'")
                if cleaned and not cleaned.startswith("-") and cleaned.lower().endswith(_SCRIPT_EXTENSIONS):
                    refs.append(cleaned)
            return refs
        if key_hint in ("script", "script_path"):
            refs.append(s)
            return refs
        if s.lower().endswith(_SCRIPT_EXTENSIONS):
            refs.append(s)
            return refs
    return refs


def _check_hooks_and_mcp_integrity(repo_root: Path) -> PreflightCheckItem:
    """Validate .agents/hooks.json and .agents/mcp_config.json JSON and referenced scripts."""
    agents_dir = repo_root / ".agents"
    targets = [agents_dir / "hooks.json", agents_dir / "mcp_config.json"]
    present = [p for p in targets if p.exists()]
    if not present:
        return PreflightCheckItem(
            subsystem="hooks_and_mcp_integrity",
            ok=True,
            critical=True,
            detail="No workspace .agents/hooks.json or mcp_config.json present (skipped).",
        )

    missing_scripts: list[str] = []
    for cfg_path in present:
        try:
            raw = cfg_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return PreflightCheckItem(
                subsystem="hooks_and_mcp_integrity",
                ok=False,
                critical=True,
                detail=f"Malformed or unreadable config {cfg_path.name}: {exc}",
                fix_action=f"Repair JSON syntax in {cfg_path} or regenerate via Gladron Settings.",
            )
        for ref in _extract_script_refs(parsed):
            p = Path(ref)
            candidate = p if p.is_absolute() else (repo_root / p)
            if not candidate.is_file():
                missing_scripts.append(f"{cfg_path.name} -> {ref}")

    if missing_scripts:
        return PreflightCheckItem(
            subsystem="hooks_and_mcp_integrity",
            ok=False,
            critical=True,
            detail=f"Missing local script(s) referenced in .agents config: {', '.join(missing_scripts[:5])}",
            fix_action="Restore the missing hook/MCP script files or regenerate .agents configuration.",
        )

    return PreflightCheckItem(
        subsystem="hooks_and_mcp_integrity",
        ok=True,
        critical=True,
        detail=f"Validated {len(present)} workspace .agents config file(s) and script targets.",
    )


def _quick_check_sqlite(db_path: Path) -> str | None:
    """Execute PRAGMA quick_check on a SQLite file. Returns error detail or None if healthy."""
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=2.0)
        rows = conn.execute("PRAGMA quick_check").fetchall()
        if not rows or any(str(r[0]).lower() != "ok" for r in rows):
            return f"SQLite quick_check failed for {db_path.name}: {rows[:3]}"
        return None
    except sqlite3.Error as exc:
        return f"SQLite error on {db_path.name}: {exc}"
    finally:
        if conn is not None:
            conn.close()


def _resolve_session_factory_sqlite(session_factory: Any | None) -> Path | None:
    if session_factory is None:
        return None
    kw = getattr(session_factory, "kw", None)
    bind = kw.get("bind") if isinstance(kw, Mapping) else getattr(session_factory, "bind", None)
    url = getattr(bind, "url", None)
    if url is None:
        return None
    driver = str(getattr(url, "drivername", "") or "")
    database = str(getattr(url, "database", "") or "")
    if "sqlite" in driver and database and database != ":memory:":
        p = Path(database)
        if p.is_file():
            return p
    return None


def _check_sqlite_and_brain_integrity(
    *,
    brain: BrainStore | None,
    sqlite_db_path: Path | None,
    session_factory: Any | None,
) -> PreflightCheckItem:
    """Verify Brain directory writability and SQLite PRAGMA quick_check integrity."""
    if brain is not None:
        try:
            brain.root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=brain.root,
                prefix=".gladron_brain_pf_",
                delete=True,
            ) as probe:
                probe.write(b"ok")
                probe.flush()
        except OSError as exc:
            return PreflightCheckItem(
                subsystem="sqlite_and_brain_integrity",
                ok=False,
                critical=True,
                detail=f"BrainStore directory is not writable ({brain.root}): {exc}",
                fix_action="Ensure the Gladron Brain directory has write permissions.",
            )

    db_candidates: list[Path] = []
    if sqlite_db_path is not None and sqlite_db_path.exists():
        db_candidates.append(sqlite_db_path)
    sf_db = _resolve_session_factory_sqlite(session_factory)
    if sf_db is not None and sf_db not in db_candidates:
        db_candidates.append(sf_db)
    if brain is not None and brain.root.is_dir():
        for name in ("lessons.sqlite", "retrieval_index.sqlite", "brain.sqlite"):
            cand = brain.root / name
            if cand.is_file() and cand not in db_candidates:
                db_candidates.append(cand)

    for db_file in db_candidates:
        err = _quick_check_sqlite(db_file)
        if err is not None:
            return PreflightCheckItem(
                subsystem="sqlite_and_brain_integrity",
                ok=False,
                critical=True,
                detail=err,
                fix_action=f"Repair or rebuild corrupted SQLite database: {db_file}",
            )

    return PreflightCheckItem(
        subsystem="sqlite_and_brain_integrity",
        ok=True,
        critical=True,
        detail=(
            f"Brain writable and {len(db_candidates)} SQLite DB(s) passed PRAGMA quick_check."
            if db_candidates
            else "Brain writable (no local SQLite DB to probe)."
        ),
    )


def _format_countdown(seconds: float) -> str:
    secs = max(0, int(seconds))
    hours, rem = divmod(secs, 3600)
    mins, sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {sec}s"
    return f"{sec}s"


def _parse_iso_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _check_quota_wall(quota_status: Mapping[str, object] | None) -> PreflightCheckItem:
    """Enforce limit-style quota semantics: block on exhausted, never treat unknown as 0%."""
    if quota_status is None:
        return PreflightCheckItem(
            subsystem="quota_wall_guard",
            ok=True,
            critical=False,
            detail="Quota state UNKNOWN (not assumed empty)",
        )

    now = datetime.now(UTC)
    top_status = str(quota_status.get("status") or "").strip().lower()
    if top_status == "unknown" or bool(quota_status.get("stale", False)):
        return PreflightCheckItem(
            subsystem="quota_wall_guard",
            ok=True,
            critical=False,
            detail="Quota state UNKNOWN (not assumed empty)",
        )

    updated_dt = _parse_iso_dt(quota_status.get("updated_at"))
    if updated_dt is not None and (now - updated_dt).total_seconds() > _QUOTA_STALE_SECONDS:
        return PreflightCheckItem(
            subsystem="quota_wall_guard",
            ok=True,
            critical=False,
            detail="Quota state UNKNOWN (not assumed empty — snapshot older than 45m)",
        )

    windows: list[tuple[str, Mapping[str, object]]] = []
    raw_windows = quota_status.get("windows")
    if isinstance(raw_windows, Mapping):
        for wname, wval in raw_windows.items():
            if isinstance(wval, Mapping):
                windows.append((str(wname), wval))
    elif isinstance(raw_windows, Sequence) and not isinstance(raw_windows, (str, bytes)):
        for idx, item in enumerate(raw_windows):
            if isinstance(item, Mapping):
                windows.append((str(item.get("name") or f"window_{idx}"), item))

    if not windows:
        windows.append(("active", quota_status))

    any_positive_reading = False
    for wname, win in windows:
        wstatus = str(win.get("status") or top_status).strip().lower()
        raw_pct = win.get("used_pct")
        pct = float(raw_pct) if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool) else None
        if pct is not None and pct > 0.0:
            any_positive_reading = True

        reset_dt = _parse_iso_dt(win.get("reset_at") or win.get("resets_at"))
        raw_reset_s = win.get("reset_in_seconds")
        reset_s: float | None = None
        if isinstance(raw_reset_s, (int, float)) and not isinstance(raw_reset_s, bool):
            reset_s = float(raw_reset_s)
        elif reset_dt is not None:
            reset_s = (reset_dt - now).total_seconds()

        is_future_reset = reset_s is None or reset_s > 0.0
        if (wstatus == "exhausted" or (pct is not None and pct >= 100.0)) and is_future_reset:
            countdown = _format_countdown(reset_s) if reset_s is not None else "unknown reset time"
            return PreflightCheckItem(
                subsystem="quota_wall_guard",
                ok=False,
                critical=True,
                detail=f"Quota window '{wname}' is exhausted (resets in {countdown}).",
                fix_action=(
                    f"Wait {countdown} for quota reset or switch model/provider "
                    "in Settings -> Models."
                ),
            )

    if not any_positive_reading and top_status != "ok":
        return PreflightCheckItem(
            subsystem="quota_wall_guard",
            ok=True,
            critical=False,
            detail="Quota state UNKNOWN (not assumed empty)",
        )

    return PreflightCheckItem(
        subsystem="quota_wall_guard",
        ok=True,
        critical=True,
        detail="Quota within active window limits.",
    )


def _check_wiring_sanity(
    *,
    require_repo_writable: bool,
    task_loop: Any | None,
    router: Any | None,
) -> PreflightCheckItem:
    """Verify required runtime collaborators are wired and callable before agent execution."""
    if not require_repo_writable:
        return PreflightCheckItem(
            subsystem="wiring_sanity",
            ok=True,
            critical=True,
            detail="Read-only mode wiring check passed.",
        )
    if task_loop is not None and not callable(getattr(task_loop, "execute", None)):
        return PreflightCheckItem(
            subsystem="wiring_sanity",
            ok=False,
            critical=True,
            detail="Configured task_loop collaborator does not expose a callable execute() method.",
            fix_action="Check backend application startup wiring for AutonomousTaskLoop.",
        )
    if router is not None and not callable(getattr(router, "complete", None)):
        return PreflightCheckItem(
            subsystem="wiring_sanity",
            ok=False,
            critical=True,
            detail="Configured LLM router does not expose a callable complete() method.",
            fix_action="Check backend application startup wiring for LLMRouter.",
        )
    return PreflightCheckItem(
        subsystem="wiring_sanity",
        ok=True,
        critical=True,
        detail="Runtime collaborators wired and callable.",
    )


def _format_blocked_message(failed: Sequence[PreflightCheckItem]) -> str:
    lines = [
        "[PRE-FLIGHT BLOCKED] Execution halted before model invocation (0 tokens spent).",
    ]
    for item in failed:
        fix = f" Fix: {item.fix_action}" if item.fix_action else ""
        lines.append(f"- [{item.subsystem}] {item.detail}{fix}")
    return "\n".join(lines)


def run_preflight_check(
    *,
    repo_root: Path,
    project_id: str | None = None,
    project_settings: Mapping[str, object] | None = None,
    brain: BrainStore | None = None,
    global_rules_path: Path | None = None,
    router: Any | None = None,
    providers: Mapping[str, ProviderClient] | None = None,
    vault: SecretVault | None = None,
    suites: Sequence[DiscoveredVerifySuite] | None = None,
    configured_provider: str | None = None,
    configured_model: str | None = None,
    configured_tool_id: str | None = None,
    require_repo_writable: bool = True,
    quota_status: Mapping[str, object] | None = None,
    sqlite_db_path: Path | None = None,
    session_factory: Any | None = None,
    task_loop: Any | None = None,
) -> PreflightResult:
    """Run deterministic <500ms pre-flight checks before any LLM/CLI call (0 tokens spent)."""
    t0 = time.monotonic()
    checks: list[PreflightCheckItem] = []

    # 1. Target repository exists & readable/writable
    checks.append(_check_repository(repo_root, require_writable=require_repo_writable))

    # Resolve effective provider/model/tool from explicit args, router, and project_settings
    eff_provider = (configured_provider or "").strip()
    eff_model = (configured_model or "").strip()
    eff_tool = (configured_tool_id or "").strip()

    if (not eff_provider or not eff_model) and router is not None and project_id:
        routes_for_fn = getattr(router, "routes_for", None)
        if callable(routes_for_fn):
            try:
                routes_map = routes_for_fn(project_id)
                if isinstance(routes_map, Mapping):
                    route = routes_map.get("chat") or routes_map.get("default")
                    if route is not None:
                        eff_provider = eff_provider or str(getattr(route, "provider", "") or "").strip()
                        eff_model = eff_model or str(getattr(route, "model", "") or "").strip()
            except Exception as exc:
                checks.append(
                    PreflightCheckItem(
                        subsystem="model_route",
                        ok=False,
                        critical=True,
                        detail=f"Failed resolving model routes: {exc}",
                        fix_action="Check project model configuration in Settings -> Models.",
                    )
                )

    if not eff_provider or not eff_model or not eff_tool:
        s_prov, s_mod, s_tool = _extract_route_from_settings(project_settings)
        eff_provider = eff_provider or s_prov
        eff_model = eff_model or s_mod
        eff_tool = eff_tool or s_tool

    # 2. Configured model & runner are explicitly set
    if not any(c.subsystem == "model_route" for c in checks):
        if not eff_provider or not eff_model:
            checks.append(
                PreflightCheckItem(
                    subsystem="model_route",
                    ok=False,
                    critical=True,
                    detail="No active model or provider route is configured for this project.",
                    fix_action="Open Settings -> Models and select a Primary Model and Provider.",
                )
            )
        else:
            checks.append(
                PreflightCheckItem(
                    subsystem="model_route",
                    ok=True,
                    critical=True,
                    detail=f"Configured route: {eff_provider}/{eff_model}",
                )
            )

    # 3. Configured CLI binary resolvable & healthy OR API provider key present
    eff_providers: Mapping[str, ProviderClient] | None = providers
    if eff_providers is None and router is not None:
        raw_provs = getattr(router, "providers", None)
        if isinstance(raw_provs, Mapping):
            eff_providers = raw_provs

    checks.append(
        _check_provider_auth(
            provider=eff_provider,
            tool_id=eff_tool,
            providers=eff_providers,
            vault=vault,
        )
    )

    # 3b. Antigravity / CLI binary health (exists & readable)
    cli_health = _check_antigravity_cli_health(
        provider=eff_provider,
        tool_id=eff_tool,
        providers=eff_providers,
    )
    if cli_health is not None:
        checks.append(cli_health)

    # 4. Global + Project Rules.md and BrainStore readable & valid
    checks.append(
        _check_brain_and_rules(
            repo_root=repo_root,
            brain=brain,
            global_rules_path=global_rules_path,
        )
    )

    # 4b. Brain writability + SQLite PRAGMA quick_check integrity
    checks.append(
        _check_sqlite_and_brain_integrity(
            brain=brain,
            sqlite_db_path=sqlite_db_path,
            session_factory=session_factory,
        )
    )

    # 4c. Workspace .agents/hooks.json & mcp_config.json integrity
    checks.append(_check_hooks_and_mcp_integrity(repo_root))

    # 4d. Quota wall guard (limit-style Unknown-Not-Empty semantics)
    checks.append(_check_quota_wall(quota_status))

    # 4e. Runtime wiring sanity
    checks.append(
        _check_wiring_sanity(
            require_repo_writable=require_repo_writable,
            task_loop=task_loop,
            router=router,
        )
    )

    # 5. Discovered verification tools resolvable when configured
    checks.append(_check_verify_tools(suites))

    failed_critical = [c for c in checks if c.critical and not c.ok]
    duration_ms = int((time.monotonic() - t0) * 1000)
    ok = len(failed_critical) == 0
    error_message = None if ok else _format_blocked_message(failed_critical)

    return PreflightResult(
        ok=ok,
        checks=checks,
        failed_critical=failed_critical,
        duration_ms=duration_ms,
        error_message=error_message,
    )
