"""Phase A deterministic repository scan: multi-ecosystem Tech Radar, toolchain probe, and hazards."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import tomllib
import xml.etree.ElementTree as ET  # nosec B405
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.audit.code_intel import CodeIntelSummary, run_code_intelligence
from app.audit.sarif_scanner import SarifAggregateReport, run_phase_a_sarif_scan
from app.core.ids import to_iso_z
from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run
from app.core.types import FrozenModel
from app.sync.compiler import detect_legacy_devbrain_plugins

DependencyStatus = Literal[
    "up_to_date",
    "patch",
    "minor",
    "major",
    "eol",
    "security_advisory",
    "unverified",
]

_TOOLCHAINS: Final[tuple[str, ...]] = (
    "node",
    "pnpm",
    "npm",
    "python",
    "uv",
    "rustc",
    "cargo",
    "dotnet",
    "docker",
    "supabase",
    "deno",
    "git",
    "agy",
    "codex",
    "claude",
    "gemini",
    "cursor",
    "opencode",
    "ollama",
    "typescript-language-server",
    "rust-analyzer",
    "pyright",
    "csharp-ls",
)

_REQ_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^([A-Za-z0-9_.-]+)\s*(?:[=<>!~]+\s*([A-Za-z0-9_.-]+))?")
_GO_REQ_RE: Final[re.Pattern[str]] = re.compile(r"^\s*([^\s/]+(?:/[^\s]+)+)\s+(v[0-9][^\s]*)\s*$")
_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        ".venv",
        "venv",
        "dist",
        "build",
        "bin",
        "obj",
        ".output",
        ".wxt",
        ".cargo",
        ".vs",
        "spikes",
        "playwright-report",
        "test-results",
        "coverage",
        ".devbrain",
        "archive_refs",
        "__pycache__",
    }
)
_LOCAL_NPM_PREFIXES: Final[tuple[str, ...]] = ("workspace:", "file:", "link:", "portal:", "catalog:")


class DependencyItem(FrozenModel):
    """Single detected project dependency across JS/TS, Rust, .NET, Python, or Go."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    ecosystem: str
    current_version: str | None = None
    latest_stable: str | None = None
    status: DependencyStatus = "unverified"
    advisories: list[str] = Field(default_factory=list)
    manifest: str
    checked_at: str


class ToolchainProbe(FrozenModel):
    """Local installed binary / LSP availability record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    installed: bool
    path: str | None = None
    version: str | None = None


class EnvironmentHazard(FrozenModel):
    """Zero-token deterministic environment or hygiene hazard finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    severity: Literal["critical", "high", "medium", "low", "info"]
    title: str
    detail: str
    file_path: str | None = None
    fix_hint: str = ""


class PhaseAReport(FrozenModel):
    """Complete Phase A deterministic scan output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo_root: str
    scanned_at: str
    manifests_found: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    dependencies: list[DependencyItem] = Field(default_factory=list)
    toolchains: list[ToolchainProbe] = Field(default_factory=list)
    hazards: list[EnvironmentHazard] = Field(default_factory=list)
    code_intel: CodeIntelSummary | None = None
    sarif_summary: SarifAggregateReport | None = None
    registries_checked: bool = False


def _iter_manifests(repo_root: Path, filename: str, max_hits: int = 16) -> list[Path]:
    hits: list[Path] = []
    for cur, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        cur_path = Path(cur)
        hits.extend(cur_path / fname for fname in sorted(files) if fnmatch.fnmatch(fname, filename))
    # Sort shallowest depth first so root workspace Cargo.toml / package.json are always included first.
    hits.sort(key=lambda p: (len(p.relative_to(repo_root).parts), p.relative_to(repo_root).as_posix()))
    return hits[:max_hits]


def _parse_package_json(path: Path, rel: str, now: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        data: object = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return items
    if not isinstance(data, dict):
        return items
    for section in ("dependencies", "devDependencies"):
        deps = data.get(section)
        if isinstance(deps, dict):
            for name, ver in deps.items():
                if isinstance(name, str) and isinstance(ver, str):
                    if ver.strip().lower().startswith(_LOCAL_NPM_PREFIXES):
                        continue
                    items.append(
                        DependencyItem(
                            name=name,
                            ecosystem="npm",
                            current_version=ver,
                            manifest=rel,
                            checked_at=now,
                        )
                    )
    return items


def _collect_cargo_table(
    deps: object,
    rel: str,
    now: str,
    items: list[DependencyItem],
) -> None:
    if not isinstance(deps, dict):
        return
    for name, spec in deps.items():
        if not isinstance(name, str):
            continue
        ver: str | None = None
        if isinstance(spec, str):
            ver = spec
        elif isinstance(spec, dict):
            # Skip local workspace/path crates so crates.io is not queried for internal members.
            if spec.get("path") is not None:
                continue
            if spec.get("workspace") is True and not isinstance(spec.get("version"), str):
                continue
            if isinstance(spec.get("version"), str):
                ver = spec["version"]
        if ver is None:
            continue
        items.append(
            DependencyItem(
                name=name,
                ecosystem="crates.io",
                current_version=ver,
                manifest=rel,
                checked_at=now,
            )
        )


def _parse_cargo_toml(path: Path, rel: str, now: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, tomllib.TOMLDecodeError):
        return items
    workspace = data.get("workspace")
    if isinstance(workspace, dict):
        _collect_cargo_table(workspace.get("dependencies"), rel, now, items)
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        _collect_cargo_table(data.get(section), rel, now, items)
    return items


def _parse_pyproject_toml(path: Path, rel: str, now: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, tomllib.TOMLDecodeError):
        return items
    project = data.get("project")
    if isinstance(project, dict):
        deps = project.get("dependencies")
        if isinstance(deps, list):
            for raw in deps:
                if isinstance(raw, str):
                    m = _REQ_LINE_RE.match(raw.strip())
                    if m:
                        items.append(
                            DependencyItem(
                                name=m.group(1),
                                ecosystem="pypi",
                                current_version=m.group(2),
                                manifest=rel,
                                checked_at=now,
                            )
                        )
    return items


def _parse_requirements_txt(path: Path, rel: str, now: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return items
    for line in lines:
        s = line.strip()
        if not s or s.startswith(("#", "-")):
            continue
        m = _REQ_LINE_RE.match(s)
        if m:
            items.append(
                DependencyItem(
                    name=m.group(1),
                    ecosystem="pypi",
                    current_version=m.group(2),
                    manifest=rel,
                    checked_at=now,
                )
            )
    return items


def _parse_csproj(path: Path, rel: str, now: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        root = ET.fromstring(path.read_text(encoding="utf-8", errors="replace"))  # noqa: S314  # nosec B314
    except (OSError, ET.ParseError):
        return items
    for elem in root.iter():
        if elem.tag.endswith(("PackageReference", "PackageVersion")):
            pkg = elem.attrib.get("Include") or elem.attrib.get("Update")
            ver = elem.attrib.get("Version")
            if pkg and (ver or elem.tag.endswith("PackageReference")):
                items.append(
                    DependencyItem(
                        name=pkg,
                        ecosystem="nuget",
                        current_version=ver,
                        manifest=rel,
                        checked_at=now,
                    )
                )
    return items


def _parse_go_mod(path: Path, rel: str, now: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return items
    for line in lines:
        m = _GO_REQ_RE.match(line)
        if m:
            items.append(
                DependencyItem(
                    name=m.group(1),
                    ecosystem="go",
                    current_version=m.group(2),
                    manifest=rel,
                    checked_at=now,
                )
            )
    return items


def probe_toolchains(*, include_version: bool = False) -> list[ToolchainProbe]:
    """Probe availability (and optional version string) of local toolchains and LSP binaries."""
    out: list[ToolchainProbe] = []
    for tool in _TOOLCHAINS:
        found = shutil.which(tool)
        if not found:
            out.append(ToolchainProbe(name=tool, installed=False))
            continue
        ver: str | None = None
        if include_version:
            try:
                res = safe_run([found, "--version"], cwd=Path.cwd(), timeout_s=3.0)
                if res.returncode == 0 and not res.timed_out:
                    first = res.stdout.strip().splitlines()
                    ver = first[0][:80] if first else None
            except OSError:
                ver = None
        out.append(ToolchainProbe(name=tool, installed=True, path=found, version=ver))
    return out


def scan_environment_hazards(repo_root: Path) -> list[EnvironmentHazard]:
    """Run zero-token deterministic environment, symlink, privacy, and CI hazard checks."""
    hazards: list[EnvironmentHazard] = []
    raw_root = repo_root.resolve().as_posix().lower()
    for marker in ("onedrive", "dropbox", "google drive", "googledrive", "icloud"):
        if marker in raw_root:
            hazards.append(
                EnvironmentHazard(
                    id="hazard.cloud_sync_wal",
                    severity="info",
                    title="Cloud-synced folder auto-isolated",
                    detail=(
                        f"Repository sits inside {marker}; "
                        "Gladron isolates all derived SQLite WAL indexes under machine-local %LOCALAPPDATA%."
                    ),
                    fix_hint=(
                        "No action required — derived indexes stay in %LOCALAPPDATA%\\Gladron\\indexes."
                    ),
                )
            )
            break

    override = repo_root / "AGENTS.override.md"
    if override.is_file():
        hazards.append(
            EnvironmentHazard(
                id="hazard.agents_override_shadow",
                severity="high",
                title="AGENTS.override.md shadows AGENTS.md",
                detail="Codex prioritizes AGENTS.override.md over AGENTS.md, which may hide project rules.",
                file_path="AGENTS.override.md",
                fix_hint="Merge required rules into AGENTS.md or remove the override file.",
            )
        )

    gi = repo_root / ".gitignore"
    if gi.is_symlink():
        hazards.append(
            EnvironmentHazard(
                id="hazard.symlink_gitignore",
                severity="high",
                title=".gitignore is a symlink",
                detail="Refusing automated writes to symlinked .gitignore to prevent boundary escapes.",
                file_path=".gitignore",
                fix_hint="Replace with a regular file inside the repository root.",
            )
        )

    hazards.extend(
        EnvironmentHazard(
            id=f"hazard.missing_{ignore_name.lstrip('.')}",
            severity="low",
            title=f"Missing {ignore_name}",
            detail=(
                f"{ignore_name} is not present to exclude build/secret artifacts from AI indexing."
            ),
            file_path=ignore_name,
            fix_hint=f"Create {ignore_name} excluding .env, target/, node_modules/, and .venv/.",
        )
        for ignore_name in (".geminiignore", ".aiexclude")
        if not (repo_root / ignore_name).is_file()
    )

    if (repo_root / ".claude" / "settings.json").is_file() and (
        repo_root / ".cursor" / "hooks.json"
    ).is_file():
        hazards.append(
            EnvironmentHazard(
                id="hazard.cursor_claude_double_fire",
                severity="medium",
                title="Potential Cursor/Claude hook double-firing",
                detail=(
                    "Both .claude/settings.json and .cursor/hooks.json exist; "
                    "verify hooks do not fire twice."
                ),
                file_path=".cursor/hooks.json",
                fix_hint="Keep Gladron hooks strictly in .claude/settings.local.json and .cursor/hooks.json.",
            )
        )

    # Detect legacy Python `.agents/plugins/*-devbrain/` plugins that would duplicate v2 hooks/MCP.
    for legacy_plugin in detect_legacy_devbrain_plugins(repo_root):
        rel = legacy_plugin.relative_to(repo_root).as_posix()
        hazards.append(
            EnvironmentHazard(
                id=f"hazard.legacy_plugin_{legacy_plugin.name}",
                severity="medium",
                title=f"Legacy Python DevBrain plugin detected ({rel})",
                detail=(
                    "Old Python hook/MCP plugin coexists with Rust gladron-edge "
                    "and can cause duplicate firing."
                ),
                file_path=rel,
                fix_hint=(
                    "Run Gladron Brain Integrate & Verify to archive it safely "
                    "into .devbrain/.legacy_migrated/."
                ),
            )
        )

    # Check portable .devbrain/**/*.md files (including knowledge/) for accidental PII/secrets.
    devbrain = repo_root / ".devbrain"
    redactor = get_redactor()
    if devbrain.is_dir():
        for md in sorted(devbrain.rglob("*.md")):
            if any(part in (".runtime", ".legacy_migrated") for part in md.parts):
                continue
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if redactor.redact(text) != text:
                rel = md.relative_to(repo_root).as_posix()
                hazards.append(
                    EnvironmentHazard(
                        id=f"hazard.redact_{rel.replace('/', '_').replace('.', '_').lower()}",
                        severity="high",
                        title=f"Potential secret/PII in {rel}",
                        detail="Portable memory file contains text matched by the Gladron redactor.",
                        file_path=rel,
                        fix_hint="Remove secrets, tokens, or absolute user paths from portable Markdown.",
                    )
                )

    # Simple CI ordering check: test step appearing before build step in GitHub Actions workflows.
    wf_dir = repo_root / ".github" / "workflows"
    if wf_dir.is_dir():
        for wf in sorted(wf_dir.glob("*.yml")):
            try:
                text = wf.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                continue
            test_pos = text.find("pytest")
            build_pos = text.find("cargo build")
            if test_pos != -1 and build_pos != -1 and test_pos < build_pos:
                rel = wf.relative_to(repo_root).as_posix()
                hazards.append(
                    EnvironmentHazard(
                        id=f"hazard.ci_order_{wf.stem}",
                        severity="medium",
                        title=f"CI ordering check in {rel}",
                        detail=(
                            "Test invocation appears before cargo build; "
                            "verify edge binary exists before tests."
                        ),
                        file_path=rel,
                        fix_hint="Run build step before integration tests that invoke compiled binaries.",
                    )
                )

    return hazards


def run_phase_a_scan(
    repo_root: Path,
    *,
    probe_tools: bool = True,
    live_registries: bool = False,
    include_code_intel: bool = False,
    write_artifacts: bool = False,
    run_tool_audit: bool = False,
) -> PhaseAReport:
    """Run deterministic Phase A scan covering manifests, live radar, AST CodeMap, suites, and hazards."""
    resolved = repo_root.resolve()
    now = to_iso_z(datetime.now(UTC))
    manifests: list[str] = []
    languages: set[str] = set()
    deps: list[DependencyItem] = []

    for p in _iter_manifests(resolved, "package.json"):
        rel = p.relative_to(resolved).as_posix()
        manifests.append(rel)
        languages.add("TypeScript/JavaScript")
        deps.extend(_parse_package_json(p, rel, now))

    for p in _iter_manifests(resolved, "Cargo.toml"):
        rel = p.relative_to(resolved).as_posix()
        manifests.append(rel)
        languages.add("Rust")
        deps.extend(_parse_cargo_toml(p, rel, now))

    for p in _iter_manifests(resolved, "pyproject.toml"):
        rel = p.relative_to(resolved).as_posix()
        manifests.append(rel)
        languages.add("Python")
        deps.extend(_parse_pyproject_toml(p, rel, now))

    for p in _iter_manifests(resolved, "requirements.txt"):
        rel = p.relative_to(resolved).as_posix()
        manifests.append(rel)
        languages.add("Python")
        deps.extend(_parse_requirements_txt(p, rel, now))

    for p in _iter_manifests(resolved, "Directory.Packages.props"):
        rel = p.relative_to(resolved).as_posix()
        manifests.append(rel)
        languages.add("C#/.NET")
        deps.extend(_parse_csproj(p, rel, now))

    for p in _iter_manifests(resolved, "*.csproj"):
        rel = p.relative_to(resolved).as_posix()
        manifests.append(rel)
        languages.add("C#/.NET")
        deps.extend(_parse_csproj(p, rel, now))

    for p in _iter_manifests(resolved, "go.mod"):
        rel = p.relative_to(resolved).as_posix()
        manifests.append(rel)
        languages.add("Go")
        deps.extend(_parse_go_mod(p, rel, now))

    registries_checked = False
    if live_registries and deps:
        from app.audit.live_radar import enrich_dependencies_live

        deps, registries_checked = enrich_dependencies_live(deps[:500])

    code_intel: CodeIntelSummary | None = None
    sarif_summary: SarifAggregateReport | None = None
    if include_code_intel:
        code_intel = run_code_intelligence(
            resolved,
            write_artifacts=write_artifacts,
            run_tool_audit=run_tool_audit,
        )
        sarif_summary = run_phase_a_sarif_scan(
            resolved,
            languages=sorted(languages),
            run_external_tools=run_tool_audit,
        )

    toolchains = probe_toolchains(include_version=False) if probe_tools else []
    hazards = scan_environment_hazards(resolved)

    return PhaseAReport(
        repo_root=resolved.as_posix(),
        scanned_at=now,
        manifests_found=sorted(set(manifests)),
        languages=sorted(languages),
        dependencies=deps[:500],
        toolchains=toolchains,
        hazards=hazards,
        code_intel=code_intel,
        sarif_summary=sarif_summary,
        registries_checked=registries_checked,
    )
