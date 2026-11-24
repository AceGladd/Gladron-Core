"""Project, repository, hook, codemap, and environment diagnostic checks (M12.2)."""

from __future__ import annotations

import contextlib
import importlib.metadata
import logging
import os
import re
import secrets
import shutil
import stat
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

import psutil

from app.codemap.provider import GraphSummary
from app.core.config import load_policy
from app.core.errors import ConfigError, VaultUnavailableError
from app.core.paths import resolve_within
from app.core.redactor import Redactor
from app.core.security import SecretVault
from app.core.types import ProbeResult
from app.doctor.engine import Check, CheckResult, CheckStatus, DoctorContext, FixAction, FunctionCheck
from app.memory.brain_store import BrainStore
from app.techintel.tech_lock import load_lock

SEED_CATALOG_PATH: Final[Path] = Path(__file__).resolve().parents[1] / "llm" / "models.toml"

logger = logging.getLogger(__name__)

SCAFFOLD_FILES: Final[tuple[str, ...]] = (
    "Core.md",
    "Rules.md",
    "Threads.md",
    "Last-Session.md",
    "Journal.md",
)

RULE_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^- \[(?P<rule_id>R-\d{3,4})\] "
    r"\*\*Rule:\*\* (?P<text>.+?) "
    r"\*\*Reason:\*\*(?: (?P<reason>.*?)|) "
    r"\*\*Scope:\*\* (?P<scope>[a-z0-9_.:-]+) "
    r"\*\*Source:\*\* (?P<source>user|approved-proposal) "
    r"\*\*Added:\*\* (?P<added>\d{4}-\d{2}-\d{2})$"
)


def _safe_rmtree(path: Path) -> None:
    def on_error(fn: Any, p: str, exc_info: Any) -> None:
        with contextlib.suppress(OSError):
            Path(p).chmod(stat.S_IWRITE)
            fn(p)

    shutil.rmtree(path, onerror=on_error)


@dataclass(frozen=True, slots=True)
class ProjectDeps:
    """Collaborators and accessors required for project diagnostic checks."""

    brain_for: Callable[[str], BrainStore]
    vault: SecretVault | None
    model_registry_age: Callable[[], timedelta | None]
    adapter_probes: Callable[[], Mapping[str, ProbeResult]]
    repo_for: Callable[[str], Path]
    registered_repos: Callable[[], Mapping[str, Path]]
    codemap_status: Callable[[str], GraphSummary | None]
    codemap_provider_probes: Callable[[], Mapping[str, ProbeResult]]
    hook_secret_ok: Callable[[str], bool]
    install_hooks_for_probe: Callable[[Path], None]
    reinstall_hooks: Callable[[str], None]
    codemap_env: Mapping[str, str] = field(default_factory=dict)
    referenced_providers: Callable[[], Collection[str]] | None = None
    radar_last_refresh: Callable[[], datetime | None] | None = None
    active_worktrees: Callable[[], Collection[Path]] | None = None
    running_projects: Callable[[], Collection[str]] | None = None
    build_codemap: Callable[[str], str] | None = None


def check_brain_health(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify brain scaffold presence, Rules.md formatting, proposals, and redactor."""
    redactor = Redactor()
    synthetic_key = "sk-test-dummy-key-for-redaction-self-test-12345"
    redactor.register(synthetic_key)
    redacted_sample = redactor.redact(f"Authorization: Bearer {synthetic_key}")
    if synthetic_key in redacted_sample:
        return CheckResult(
            id="brain.health",
            title="Brain health",
            group="brain",
            status=CheckStatus.FAIL,
            cause="redactor self-test failed: secret remained in redacted text",
        )

    missing_core: list[str] = []
    missing_project_ids: list[str] = []
    malformed_rules: list[str] = []
    pending_proposals_count = 0

    for pid in ctx.project_ids():
        brain = deps.brain_for(pid)
        proj_missing = [f"{pid[:8]}/{rel}" for rel in SCAFFOLD_FILES if not (brain.root / rel).is_file()]
        if proj_missing:
            missing_core.extend(proj_missing)
            missing_project_ids.append(pid)

        rules_path = brain.root / "Rules.md"
        if rules_path.is_file():
            try:
                content = rules_path.read_text(encoding="utf-8")
                for line in content.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("- [R-") and not RULE_LINE_RE.match(stripped):
                        malformed_rules.append(stripped[:60])
            except OSError as exc:
                logger.debug("Failed reading Rules.md for project %s: %s", pid, exc)
                missing_core.append(f"{pid[:8]}/Rules.md")
                if pid not in missing_project_ids:
                    missing_project_ids.append(pid)

        props_dir = brain.root / "proposals"
        if props_dir.is_dir():
            for p_file in props_dir.glob("*.md"):
                try:
                    text = p_file.read_text(encoding="utf-8")
                    if "status: PENDING" in text or "status: pending" in text:
                        pending_proposals_count += 1
                except OSError as exc:
                    logger.debug("Failed reading proposal mirror %s: %s", p_file, exc)

    if missing_core:
        scaffold_targets = tuple(dict.fromkeys(missing_project_ids))

        def _apply_brain_scaffold() -> str:
            created_total = 0
            for target_pid in scaffold_targets:
                created = deps.brain_for(target_pid).scaffold()
                created_total += len(created)
            return (
                f"scaffolded {created_total} brain file(s) "
                f"across {len(scaffold_targets)} project(s)"
            )

        fix = FixAction(
            description="Scaffold missing core Brain files",
            command="POST /api/doctor/fix",
            reversible=True,
            apply=_apply_brain_scaffold,
        )
        return CheckResult(
            id="brain.health",
            title="Brain health",
            group="brain",
            status=CheckStatus.FAIL,
            cause=f"missing core brain files: {', '.join(missing_core[:5])}",
            fix=fix,
            data={"missing": missing_core, "pending_proposals": pending_proposals_count},
        )
    if malformed_rules:
        return CheckResult(
            id="brain.health",
            title="Brain health",
            group="brain",
            status=CheckStatus.WARN,
            cause=f"malformed rule entries in Rules.md: {', '.join(malformed_rules[:3])}",
            data={"malformed": malformed_rules, "pending_proposals": pending_proposals_count},
        )
    return CheckResult(
        id="brain.health",
        title="Brain health",
        group="brain",
        status=CheckStatus.OK,
        cause="",
        data={"pending_proposals": pending_proposals_count},
    )


def check_vault_access(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Check credentials vault availability (fail closed)."""
    if deps.vault is None:
        return CheckResult(
            id="vault.access",
            title="Credential vault access",
            group="vault",
            status=CheckStatus.WARN,
            cause="no vault configured",
        )
    try:
        deps.vault.list_names()
        return CheckResult(
            id="vault.access",
            title="Credential vault access",
            group="vault",
            status=CheckStatus.OK,
            cause="",
        )
    except VaultUnavailableError:
        return CheckResult(
            id="vault.access",
            title="Credential vault access",
            group="vault",
            status=CheckStatus.FAIL,
            cause="credential store unavailable",
        )
    except Exception as exc:
        return CheckResult(
            id="vault.access",
            title="Credential vault access",
            group="vault",
            status=CheckStatus.FAIL,
            cause=f"credential store error: {type(exc).__name__}",
        )


def check_vault_providers(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify configured provider credentials and probe connectivity."""
    if deps.vault is None:
        return CheckResult(
            id="vault.providers",
            title="Provider credentials",
            group="vault",
            status=CheckStatus.OK,
            cause="",
            data={"names": []},
        )
    try:
        names = sorted(deps.vault.list_names())
    except VaultUnavailableError:
        return CheckResult(
            id="vault.providers",
            title="Provider credentials",
            group="vault",
            status=CheckStatus.FAIL,
            cause="credential store unavailable",
            data={"names": []},
        )

    data: dict[str, object] = {"names": names}

    if deps.referenced_providers is not None:
        for ref in deps.referenced_providers():
            if ref not in names:
                return CheckResult(
                    id="vault.providers",
                    title="Provider credentials",
                    group="vault",
                    status=CheckStatus.WARN,
                    cause=f"missing credential for referenced provider: {ref}",
                    data=data,
                )

    if ctx.provider_ping is not None:
        for prov in names:
            ping_res = ctx.provider_ping(prov)
            if ping_res is False:
                return CheckResult(
                    id="vault.providers",
                    title="Provider credentials",
                    group="vault",
                    status=CheckStatus.WARN,
                    cause=f"provider unreachable: {prov}",
                    data=data,
                )

    return CheckResult(
        id="vault.providers",
        title="Provider credentials",
        group="vault",
        status=CheckStatus.OK,
        cause="",
        data=data,
    )


def check_llm_registry(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify LLM model catalog freshness."""
    age = deps.model_registry_age()
    fix = FixAction(
        description="Refresh LLM model registry",
        command="POST /api/llm/models/refresh",
        reversible=False,
        apply=None,
    )
    if age is None:
        if SEED_CATALOG_PATH.is_file():
            return CheckResult(
                id="llm.registry",
                title="LLM model registry freshness",
                group="llm",
                status=CheckStatus.OK,
                cause="seeded catalog available",
                data={"seeded": True},
            )
        return CheckResult(
            id="llm.registry",
            title="LLM model registry freshness",
            group="llm",
            status=CheckStatus.WARN,
            cause="model catalog never refreshed",
            fix=fix,
        )
    if age > timedelta(days=7):
        return CheckResult(
            id="llm.registry",
            title="LLM model registry freshness",
            group="llm",
            status=CheckStatus.WARN,
            cause=f"model catalog is {age.days} days old (> 7 days)",
            fix=fix,
            data={"age_days": age.days},
        )
    return CheckResult(
        id="llm.registry",
        title="LLM model registry freshness",
        group="llm",
        status=CheckStatus.OK,
        cause="",
        data={"age_days": age.days},
    )


def check_workers_adapters(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify worker execution adapters availability and priorities."""
    probes = deps.adapter_probes()
    data: dict[str, object] = {"probes": {k: (v.detail[:120] if v.detail else "") for k, v in probes.items()}}
    if not probes or not any(p.ok for p in probes.values()):
        return CheckResult(
            id="workers.adapters",
            title="Worker adapter availability",
            group="workers",
            status=CheckStatus.FAIL,
            cause="no adapter ok",
            data=data,
        )

    first_name = next(iter(probes.keys()))
    if not probes[first_name].ok:
        return CheckResult(
            id="workers.adapters",
            title="Worker adapter availability",
            group="workers",
            status=CheckStatus.WARN,
            cause=f"primary adapter {first_name} not ok; fallback active",
            data=data,
        )

    return CheckResult(
        id="workers.adapters",
        title="Worker adapter availability",
        group="workers",
        status=CheckStatus.OK,
        cause="",
        data=data,
    )


def check_hooks_signed(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify post-commit and pre-push hooks are installed and managed for registered repositories."""
    repos = deps.registered_repos()
    for pid, repo_path in repos.items():
        post_commit = repo_path / ".git" / "hooks" / "post-commit"
        pre_push = repo_path / ".git" / "hooks" / "pre-push"

        installed_managed = True
        for hook_file in (post_commit, pre_push):
            if not hook_file.is_file():
                installed_managed = False
                break
            try:
                content = hook_file.read_text(encoding="utf-8", errors="replace")
                if "# GLADRON-MANAGED v1" not in content:
                    installed_managed = False
                    break
            except OSError:
                installed_managed = False
                break

        secret_ok = deps.hook_secret_ok(pid)
        if not installed_managed or not secret_ok:

            def _apply_reinstall(target_pid: str = pid) -> str:
                deps.reinstall_hooks(target_pid)
                return f"hooks reinstalled for project {target_pid[:8]}"

            fix = FixAction(
                description=f"Reinstall git hooks for project {pid[:8]}",
                command=f"python -m app hooks install --project {pid}",
                reversible=True,
                apply=_apply_reinstall,
            )
            return CheckResult(
                id="hooks.signed",
                title="Git signed hooks status",
                group="hooks",
                status=CheckStatus.FAIL,
                cause=f"hooks missing or unmanaged in project {pid[:8]}",
                fix=fix,
            )

    return CheckResult(
        id="hooks.signed",
        title="Git signed hooks status",
        group="hooks",
        status=CheckStatus.OK,
        cause="",
    )


def check_hooks_push_guard(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify pre-push hook active protection using a throwaway git repository."""
    probe_id = secrets.token_hex(6)
    throwaway = ctx.dirs.cache / f"probe_push_guard_{probe_id}"
    throwaway.mkdir(parents=True, exist_ok=True)

    try:
        remote_dir = throwaway / "remote.git"
        local_dir = throwaway / "local"
        ctx.run_tool(["git", "init", "--bare", str(remote_dir)], 15.0)
        ctx.run_tool(["git", "init", str(local_dir)], 15.0)
        ctx.run_tool(["git", "-C", str(local_dir), "config", "user.name", "Doctor Probe"], 10.0)
        ctx.run_tool(["git", "-C", str(local_dir), "config", "user.email", "probe@gladron.dev"], 10.0)
        ctx.run_tool(["git", "-C", str(local_dir), "remote", "add", "origin", str(remote_dir)], 10.0)

        deps.install_hooks_for_probe(local_dir)

        readme = local_dir / "README.md"
        readme.write_text("probe", encoding="utf-8")
        ctx.run_tool(["git", "-C", str(local_dir), "add", "."], 10.0)
        ctx.run_tool(["git", "-C", str(local_dir), "commit", "-m", "init"], 10.0)
        ctx.run_tool(["git", "-C", str(local_dir), "branch", "-M", "main"], 10.0)
        ctx.run_tool(["git", "-C", str(local_dir), "push", "-u", "origin", "main"], 20.0)

        ctx.run_tool(["git", "-C", str(local_dir), "checkout", "-b", "gladron/doctor-probe"], 10.0)
        probe_file = local_dir / "probe.txt"
        probe_file.write_text("probe payload", encoding="utf-8")
        ctx.run_tool(["git", "-C", str(local_dir), "add", "."], 10.0)
        ctx.run_tool(["git", "-C", str(local_dir), "commit", "-m", "probe commit"], 10.0)

        push_res = ctx.run_tool(
            ["git", "-C", str(local_dir), "push", "origin", "gladron/doctor-probe"],
            30.0,
        )
        if push_res.returncode == 0:
            return CheckResult(
                id="hooks.push_guard",
                title="Git push guard active",
                group="hooks",
                status=CheckStatus.FAIL,
                cause="push guard is not active",
            )
        return CheckResult(
            id="hooks.push_guard",
            title="Git push guard active",
            group="hooks",
            status=CheckStatus.OK,
            cause="",
        )
    finally:
        for _ in range(5):
            try:
                if throwaway.exists():
                    _safe_rmtree(throwaway)
                break
            except OSError:
                time.sleep(0.1)


def check_leak_protection(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify repository exclude file ignores codemap output and .gladron directories."""
    repos = deps.registered_repos()
    incomplete: list[tuple[str, Path]] = []
    for pid, repo_path in repos.items():
        exclude_file = repo_path / ".git" / "info" / "exclude"
        exclude_text = ""
        if exclude_file.is_file():
            with contextlib.suppress(OSError):
                exclude_text = exclude_file.read_text(encoding="utf-8")

        has_gladron = ".gladron/" in exclude_text
        has_graphify = "graphify-out/" in exclude_text

        status_out = ctx.run_tool(["git", "-C", str(repo_path), "status", "--porcelain"], 10.0)
        leaking = ".gladron/" in status_out.stdout or "graphify-out/" in status_out.stdout

        if not (has_gladron and has_graphify) or leaking:
            incomplete.append((pid, repo_path))

    if incomplete:
        targets = list(incomplete)

        def _apply_leak_fix() -> str:
            repaired = 0
            for _pid, rp in targets:
                ef = rp / ".git" / "info" / "exclude"
                ef.parent.mkdir(parents=True, exist_ok=True)
                existing = ef.read_text(encoding="utf-8") if ef.is_file() else ""
                lines_to_add = [
                    line for line in (".gladron/", "graphify-out/") if line not in existing
                ]
                if lines_to_add:
                    addition = "\n".join(lines_to_add) + "\n"
                    ef.write_text(
                        existing
                        + ("\n" if existing and not existing.endswith("\n") else "")
                        + addition,
                        encoding="utf-8",
                        newline="\n",
                    )
                    repaired += 1
            return f"exclude updated for {repaired} repo(s)"

        first_pid, first_repo = targets[0]
        pids_label = ", ".join(p[:8] for p, _ in targets[:3])
        fix = FixAction(
            description=f"Add leak protection lines to {len(targets)} repo exclude file(s)",
            command=(
                f"Add-Content -Path '{first_repo}/.git/info/exclude' -Value '.gladron/`ngraphify-out/'"
            ),
            reversible=True,
            apply=_apply_leak_fix,
        )
        return CheckResult(
            id="leak.protection",
            title="Repository leak protection",
            group="git",
            status=CheckStatus.WARN,
            cause=(
                f"leak protection incomplete in {first_pid[:8]}"
                if len(targets) == 1
                else f"leak protection incomplete in {len(targets)} repos ({pids_label})"
            ),
            fix=fix,
        )

    return CheckResult(
        id="leak.protection",
        title="Repository leak protection",
        group="git",
        status=CheckStatus.OK,
        cause="",
    )


def check_codemap_engine(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify code map provider installation, lookalike package absence, and hardening."""
    lookalikes: list[str] = []
    for pkg in ("graphify", "graphify-cli"):
        with contextlib.suppress(Exception):
            importlib.metadata.version(pkg)
            lookalikes.append(pkg)

    if lookalikes:
        return CheckResult(
            id="codemap.engine",
            title="Code map engine availability",
            group="codemap",
            status=CheckStatus.FAIL,
            cause=f"untrusted lookalike packages installed: {', '.join(lookalikes)}",
            data={"lookalikes": lookalikes},
        )

    backend_val = deps.codemap_env.get("GRAPHIFY_BACKEND")
    log_disable_val = deps.codemap_env.get("GRAPHIFY_QUERY_LOG_DISABLE")
    if backend_val != "none" or log_disable_val != "1":
        return CheckResult(
            id="codemap.engine",
            title="Code map engine availability",
            group="codemap",
            status=CheckStatus.FAIL,
            cause="hardening variables missing from codemap environment",
            data={"codemap_env": dict(deps.codemap_env)},
        )

    probes = deps.codemap_provider_probes()
    graphify_res = probes.get("graphify")
    builtin_res = probes.get("builtin")

    if graphify_res is not None and graphify_res.ok:
        ver = graphify_res.version or "pinned"
        return CheckResult(
            id="codemap.engine",
            title="Code map engine availability",
            group="codemap",
            status=CheckStatus.OK,
            cause=f"graphify installed ({ver})",
            data={"version": ver},
        )
    if builtin_res is not None and builtin_res.ok:
        return CheckResult(
            id="codemap.engine",
            title="Code map engine availability",
            group="codemap",
            status=CheckStatus.WARN,
            cause="graphify not installed; builtin provider active (degraded)",
        )

    return CheckResult(
        id="codemap.engine",
        title="Code map engine availability",
        group="codemap",
        status=CheckStatus.FAIL,
        cause="no code map provider available",
    )


def check_codemap_freshness(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify code map commit matches repository HEAD."""
    repos = deps.registered_repos()
    missing_pids: list[str] = []
    for pid in repos:
        summary = deps.codemap_status(pid)
        if summary is None or not summary.commit:
            missing_pids.append(pid)

    if missing_pids:
        targets = tuple(missing_pids)
        first_pid = targets[0]
        fix: FixAction | None = None
        if deps.build_codemap is not None:
            builder = deps.build_codemap

            def _apply_build_codemap() -> str:
                details = [builder(target_pid) for target_pid in targets]
                return "; ".join(d for d in details if d) or f"built codemap for {len(targets)} project(s)"

            fix = FixAction(
                description=f"Build missing initial code map for {len(targets)} project(s)",
                command=f"POST /api/projects/{first_pid}/codemap/build",
                reversible=True,
                apply=_apply_build_codemap,
            )
        pids_preview = ", ".join(p[:8] for p in targets[:3])
        return CheckResult(
            id="codemap.freshness",
            title="Code map freshness",
            group="codemap",
            status=CheckStatus.WARN,
            cause=(
                f"no code map built for project {first_pid[:8]}"
                if len(targets) == 1
                else f"no code map built for {len(targets)} projects ({pids_preview})"
            ),
            fix=fix,
        )

    for pid, repo_path in repos.items():
        summary = deps.codemap_status(pid)
        if summary is None or not summary.commit:
            continue
        out = ctx.run_tool(["git", "-C", str(repo_path), "rev-parse", "HEAD"], 10.0)
        head_sha = out.stdout.strip()
        if head_sha != summary.commit:
            count_out = ctx.run_tool(
                ["git", "-C", str(repo_path), "rev-list", "--count", f"{summary.commit}..HEAD"],
                10.0,
            )
            count_str = count_out.stdout.strip() or "several"
            return CheckResult(
                id="codemap.freshness",
                title="Code map freshness",
                group="codemap",
                status=CheckStatus.WARN,
                cause=f"code map behind HEAD by {count_str} commits in {pid[:8]}",
                data={"map_sha": summary.commit[:8], "head_sha": head_sha[:8], "behind": count_str},
            )

    return CheckResult(
        id="codemap.freshness",
        title="Code map freshness",
        group="codemap",
        status=CheckStatus.OK,
        cause="",
    )


def check_techlock_drift(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify component drift against tech-lock and radar refresh age."""
    radar_time = deps.radar_last_refresh() if deps.radar_last_refresh is not None else None
    if radar_time is None:
        return CheckResult(
            id="techlock.drift",
            title="Tech lock component drift and radar freshness",
            group="techintel",
            status=CheckStatus.WARN,
            cause="radar never refreshed",
        )

    max_hours = ctx.settings.techintel_refresh_hours * 3
    age_s = (ctx.clock() - radar_time).total_seconds()
    if age_s > max_hours * 3600:
        return CheckResult(
            id="techlock.drift",
            title="Tech lock component drift and radar freshness",
            group="techintel",
            status=CheckStatus.WARN,
            cause=f"radar refresh older than {max_hours} hours",
        )

    if ctx.tech_lock_path.is_file():
        try:
            lock = load_lock(ctx.tech_lock_path)
            for comp in lock.components:
                if comp.kind == "python-package" and comp.pinned:
                    with contextlib.suppress(Exception):
                        actual = importlib.metadata.version(comp.id)
                        if actual != comp.pinned:
                            return CheckResult(
                                id="techlock.drift",
                                title="Tech lock component drift and radar freshness",
                                group="techintel",
                                status=CheckStatus.WARN,
                                cause=f"component drift: {comp.id} {actual} != pinned {comp.pinned}",
                            )
                if comp.pinned and comp.latest_stable:
                    m_pin = re.search(r"(\d+)\.", comp.pinned)
                    m_lat = re.search(r"(\d+)\.", comp.latest_stable)
                    if m_pin and m_lat:
                        pin_maj = int(m_pin.group(1))
                        lat_maj = int(m_lat.group(1))
                        if pin_maj < lat_maj:
                            return CheckResult(
                                id="techlock.drift",
                                title="Tech lock component drift and radar freshness",
                                group="techintel",
                                status=CheckStatus.WARN,
                                cause=(
                                    f"pinned version behind latest by a major: "
                                    f"{comp.id} {comp.pinned} vs {comp.latest_stable}"
                                ),
                            )
        except Exception as exc:
            logger.debug("Failed checking techlock drift: %s", exc)

    return CheckResult(
        id="techlock.drift",
        title="Tech lock component drift and radar freshness",
        group="techintel",
        status=CheckStatus.OK,
        cause="",
    )


def check_quarantine_leftovers(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify absence of leftover quarantine directories and offer cleanup."""
    q_dir = ctx.dirs.root / "quarantine"
    leftovers: list[Path] = []
    if q_dir.is_dir():
        leftovers.extend(sub for sub in q_dir.iterdir() if sub.is_dir())

    if leftovers:

        def _cleanup_quarantine() -> str:
            count = 0
            for sub in leftovers:
                safe = resolve_within(sub, [ctx.dirs.root])
                _safe_rmtree(safe)
                count += 1
            return f"deleted {count} quarantine leftovers"

        fix = FixAction(
            description="Delete quarantine leftover directories",
            command=f"Remove-Item -Recurse -Force '{q_dir}/*'",
            reversible=True,
            apply=_cleanup_quarantine,
        )
        return CheckResult(
            id="quarantine.leftovers",
            title="Quarantine directory leftovers",
            group="cleanup",
            status=CheckStatus.WARN,
            cause=f"detected {len(leftovers)} leftover quarantine directories",
            fix=fix,
        )

    return CheckResult(
        id="quarantine.leftovers",
        title="Quarantine directory leftovers",
        group="cleanup",
        status=CheckStatus.OK,
        cause="",
    )


def check_worktrees_orphans(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify absence of unmanaged orphan worktree directories."""
    wt_dir = ctx.dirs.worktrees
    if not wt_dir.is_dir():
        return CheckResult(
            id="worktrees.orphans",
            title="Orphan worktrees",
            group="cleanup",
            status=CheckStatus.OK,
            cause="",
        )

    active_set = set(deps.active_worktrees()) if deps.active_worktrees is not None else set()
    registered_paths: set[Path] = set()

    for repo_path in deps.registered_repos().values():
        out = ctx.run_tool(["git", "-C", str(repo_path), "worktree", "list", "--porcelain"], 10.0)
        for line in out.stdout.splitlines():
            if line.startswith("worktree "):
                wt_raw = line.split("worktree ", 1)[1].strip()
                with contextlib.suppress(Exception):
                    registered_paths.add(Path(wt_raw).resolve())

    orphans: list[Path] = []
    for item in wt_dir.iterdir():
        if item.is_dir():
            res_item = item.resolve()
            if res_item not in registered_paths and res_item not in active_set:
                orphans.append(item)

    if orphans:

        def _cleanup_worktrees() -> str:
            count = 0
            for o in orphans:
                safe = resolve_within(o, [ctx.dirs.root])
                _safe_rmtree(safe)
                count += 1
            return f"deleted {count} orphan worktrees"

        fix = FixAction(
            description="Delete orphan worktrees",
            command="Remove-Item -Recurse -Force [orphan worktrees]",
            reversible=True,
            apply=_cleanup_worktrees,
        )
        return CheckResult(
            id="worktrees.orphans",
            title="Orphan worktrees",
            group="cleanup",
            status=CheckStatus.WARN,
            cause=f"detected {len(orphans)} orphan worktrees",
            fix=fix,
        )

    return CheckResult(
        id="worktrees.orphans",
        title="Orphan worktrees",
        group="cleanup",
        status=CheckStatus.OK,
        cause="",
    )


def check_processes_orphans(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify absence of leftover Gladron child processes running against data directory."""
    running = set(deps.running_projects()) if deps.running_projects is not None else set()
    data_dir_str = str(ctx.dirs.root).lower()
    my_pid = os.getpid()

    orphans: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            cmdline = proc.info.get("cmdline")
            if (
                cmdline
                and any(data_dir_str in arg.lower() for arg in cmdline)
                and proc.pid != my_pid
                and not running
            ):
                orphans.append(proc)

    if orphans:

        def _kill_orphans() -> str:
            count = 0
            for pr in orphans:
                with contextlib.suppress(
                    psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError
                ):
                    cmd = pr.cmdline()
                    if any(data_dir_str in arg.lower() for arg in cmd):
                        pr.terminate()
                        count += 1
            return f"terminated {count} orphan processes"

        pid_list = [p.pid for p in orphans]
        fix = FixAction(
            description="Terminate orphan Gladron child processes",
            command=f"Stop-Process -Id {', '.join(str(p) for p in pid_list)}",
            reversible=True,
            apply=_kill_orphans,
        )
        return CheckResult(
            id="processes.orphans",
            title="Orphan worker processes",
            group="cleanup",
            status=CheckStatus.WARN,
            cause=f"detected {len(orphans)} orphan child processes",
            fix=fix,
            data={"pids": pid_list},
        )

    return CheckResult(
        id="processes.orphans",
        title="Orphan worker processes",
        group="cleanup",
        status=CheckStatus.OK,
        cause="",
    )


def check_gates_config(ctx: DoctorContext, deps: ProjectDeps) -> CheckResult:
    """Verify pipeline gate configurations, valid literal choices, and required providers."""
    gates = getattr(ctx.settings, "gates", None)
    strict_mode = False
    policy_path = ctx.repo_root / "policy.toml"
    if gates is None and policy_path.is_file():
        try:
            policy = load_policy(policy_path)
            gates = policy.gates
            strict_mode = gates.strict_mode
        except ConfigError as exc:
            return CheckResult(
                id="gates.config",
                title="Gates configuration",
                group="gates",
                status=CheckStatus.FAIL,
                cause=f"invalid policy configuration: {exc}",
            )

    mutation_mode = getattr(gates, "mutation_mode", "warn")
    red_team_mode = getattr(gates, "red_team_mode", "advisory")
    ui_visual = getattr(gates, "ui_visual", "auto")
    if hasattr(gates, "strict_mode"):
        strict_mode = bool(getattr(gates, "strict_mode", False))

    if mutation_mode not in ("off", "warn", "block"):
        return CheckResult(
            id="gates.config",
            title="Gates configuration",
            group="gates",
            status=CheckStatus.FAIL,
            cause=f"invalid mutation_mode: {mutation_mode}",
        )
    if red_team_mode not in ("off", "advisory", "block_high"):
        return CheckResult(
            id="gates.config",
            title="Gates configuration",
            group="gates",
            status=CheckStatus.FAIL,
            cause=f"invalid red_team_mode: {red_team_mode}",
        )
    if ui_visual not in ("off", "auto", "on"):
        return CheckResult(
            id="gates.config",
            title="Gates configuration",
            group="gates",
            status=CheckStatus.FAIL,
            cause=f"invalid ui_visual: {ui_visual}",
        )

    warn_status = CheckStatus.FAIL if strict_mode else CheckStatus.WARN

    if red_team_mode == "block_high":
        vault_names = deps.vault.list_names() if deps.vault is not None else []
        has_redteam = any("redteam" in n.lower() or "red_team" in n.lower() for n in vault_names)
        if not has_redteam:
            return CheckResult(
                id="gates.config",
                title="Gates configuration",
                group="gates",
                status=warn_status,
                cause="red_team_mode is block_high but no red team provider configured",
            )

    if mutation_mode == "block":
        has_mutation = False
        with contextlib.suppress(Exception):
            import app.pipeline.mutation  # noqa: F401

            has_mutation = True
        if not has_mutation:
            return CheckResult(
                id="gates.config",
                title="Gates configuration",
                group="gates",
                status=warn_status,
                cause="mutation_mode is block but no mutation tool available",
            )

    return CheckResult(
        id="gates.config",
        title="Gates configuration",
        group="gates",
        status=CheckStatus.OK,
        cause="",
    )


def check_desktop_exe_bundle(project_root: Path) -> CheckResult:
    """Verify that the native GladronCore.exe bundle and Tauri config exist."""
    exe_path = project_root / "GladronCore.exe"
    conf_path = project_root / "src-tauri" / "tauri.conf.json"
    if exe_path.is_file() and exe_path.stat().st_size > 0 and conf_path.is_file():
        return CheckResult(
            id="desktop.exe",
            title="Native desktop executable bundle",
            group="desktop",
            status=CheckStatus.OK,
            cause="",
        )
    return CheckResult(
        id="desktop.exe",
        title="Native desktop executable bundle",
        group="desktop",
        status=CheckStatus.WARN,
        cause="GladronCore.exe or src-tauri/tauri.conf.json is missing",
        fix=FixAction(
            description="Build native GladronCore.exe desktop bundle",
            command="powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_exe.ps1",
            reversible=True,
            apply=None,
        ),
    )


def project_checks(deps: ProjectDeps) -> list[Check]:
    """Return all standard project diagnostic checks wired with dependencies."""
    return [
        FunctionCheck(
            id="brain.health",
            title="Brain health",
            group="brain",
            quick=False,
            fn=lambda ctx: check_brain_health(ctx, deps),
        ),
        FunctionCheck(
            id="vault.access",
            title="Credential vault access",
            group="vault",
            quick=True,
            fn=lambda ctx: check_vault_access(ctx, deps),
        ),
        FunctionCheck(
            id="vault.providers",
            title="Provider credentials",
            group="vault",
            quick=False,
            fn=lambda ctx: check_vault_providers(ctx, deps),
        ),
        FunctionCheck(
            id="llm.registry",
            title="LLM model registry freshness",
            group="llm",
            quick=True,
            fn=lambda ctx: check_llm_registry(ctx, deps),
        ),
        FunctionCheck(
            id="workers.adapters",
            title="Worker adapter availability",
            group="workers",
            quick=False,
            fn=lambda ctx: check_workers_adapters(ctx, deps),
        ),
        FunctionCheck(
            id="hooks.signed",
            title="Git signed hooks status",
            group="hooks",
            quick=True,
            fn=lambda ctx: check_hooks_signed(ctx, deps),
        ),
        FunctionCheck(
            id="hooks.push_guard",
            title="Git push guard active",
            group="hooks",
            quick=False,
            fn=lambda ctx: check_hooks_push_guard(ctx, deps),
        ),
        FunctionCheck(
            id="leak.protection",
            title="Repository leak protection",
            group="git",
            quick=True,
            fn=lambda ctx: check_leak_protection(ctx, deps),
        ),
        FunctionCheck(
            id="codemap.engine",
            title="Code map engine availability",
            group="codemap",
            quick=False,
            fn=lambda ctx: check_codemap_engine(ctx, deps),
        ),
        FunctionCheck(
            id="codemap.freshness",
            title="Code map freshness",
            group="codemap",
            quick=False,
            fn=lambda ctx: check_codemap_freshness(ctx, deps),
        ),
        FunctionCheck(
            id="techlock.drift",
            title="Tech lock component drift and radar freshness",
            group="techintel",
            quick=False,
            fn=lambda ctx: check_techlock_drift(ctx, deps),
        ),
        FunctionCheck(
            id="quarantine.leftovers",
            title="Quarantine directory leftovers",
            group="cleanup",
            quick=True,
            fn=lambda ctx: check_quarantine_leftovers(ctx, deps),
        ),
        FunctionCheck(
            id="worktrees.orphans",
            title="Orphan worktrees",
            group="cleanup",
            quick=True,
            fn=lambda ctx: check_worktrees_orphans(ctx, deps),
        ),
        FunctionCheck(
            id="processes.orphans",
            title="Orphan worker processes",
            group="cleanup",
            quick=True,
            fn=lambda ctx: check_processes_orphans(ctx, deps),
        ),
        FunctionCheck(
            id="gates.config",
            title="Gates configuration",
            group="gates",
            quick=True,
            fn=lambda ctx: check_gates_config(ctx, deps),
        ),
    ]
