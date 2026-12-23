"""Real live end-to-end component verification returning a Per-Component Health Ledger."""

from __future__ import annotations

import json
import subprocess  # nosec B404
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from app.audit.phase_a import PhaseAReport
from app.audit.phase_b import PhaseBReport
from app.core.edge_binary import resolve_edge_binary, run_edge_doctor, run_edge_hook
from app.core.errors import ExecError
from app.core.ids import to_iso_z
from app.core.types import FrozenModel
from app.sync.companion import check_companion_status, compute_file_sha256
from app.sync.compiler import IdeName

HealthState = Literal["GREEN", "ACTION_REQUIRED", "FAIL", "SKIPPED"]


class ComponentHealth(FrozenModel):
    """Live verification status for a single integrated Gladron component."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    label: str
    status: HealthState
    detail: str
    action_hint: str = ""
    latency_ms: float = 0.0


class ProjectHealthLedger(FrozenModel):
    """Aggregate health ledger persisted per attached project."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    overall_status: HealthState
    checked_at: str
    components: list[ComponentHealth] = Field(default_factory=list)


def _verify_mcp_live(exe: Path, repo_root: Path, *, companion_enabled: bool) -> ComponentHealth:
    t0 = time.perf_counter()
    argv = [str(exe), "mcp", "--repo-root", str(repo_root)]
    if companion_enabled:
        argv.append("--disable-code-search")
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "skills/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "gladron_brain_status", "arguments": {}},
        },
    ]
    try:
        proc = subprocess.run(  # noqa: S603  # nosec B603
            argv,
            input="\n".join(json.dumps(r) for r in requests) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ComponentHealth(
            id="mcp_server",
            label="MCP Server (2026-07-28 + SEP-2640)",
            status="FAIL",
            detail=f"Failed to probe MCP server: {exc}",
            action_hint="Rebuild or reinstall gladron-edge.exe.",
        )

    latency = round((time.perf_counter() - t0) * 1000.0, 2)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if proc.returncode != 0 or len(lines) < 4:
        return ComponentHealth(
            id="mcp_server",
            label="MCP Server (2026-07-28 + SEP-2640)",
            status="FAIL",
            detail=f"MCP returned rc={proc.returncode}, lines={len(lines)}",
            latency_ms=latency,
        )
    by_id = {json.loads(ln)["id"]: json.loads(ln).get("result", {}) for ln in lines}
    discover = by_id.get(1, {})
    supported_versions = discover.get("supportedVersions", [])
    discover_caps = discover.get("capabilities")
    discover_ok = (
        isinstance(supported_versions, list)
        and "2026-07-28" in supported_versions
        and discover.get("resultType") == "complete"
        and isinstance(discover_caps, dict)
    )
    tool_count = len(by_id.get(2, {}).get("tools", []))
    skills_count = len(by_id.get(3, {}).get("skills", []))
    return ComponentHealth(
        id="mcp_server",
        label="MCP Server (2026-07-28 + SEP-2640)",
        status="GREEN" if (tool_count >= 5 and discover_ok) else "FAIL",
        detail=f"tools={tool_count}, skills={skills_count}, discover_2026={discover_ok}, latency={latency}ms",
        action_hint=(
            ""
            if discover_ok
            else "Rebuild gladron-edge.exe with MCP 2026-07-28 DiscoverResult envelope."
        ),
        latency_ms=latency,
    )


_IDE_REQUIRED_FILES: dict[IdeName, tuple[str, ...]] = {
    "antigravity": (".agents/mcp_config.json", ".agents/hooks.json"),
    "codex": (".codex/config.toml", ".codex/hooks.json"),
    "claude": (".mcp.json", ".claude/settings.local.json"),
    "gemini": (".gemini/settings.json",),
    "cursor": (".cursor/mcp.json", ".cursor/hooks.json"),
    "opencode": ("opencode.jsonc", ".opencode/plugins/gladron-guard.ts"),
}


def _verify_ide_hook(exe: Path, repo_root: Path, ide: IdeName, *, needs_retrust: bool) -> ComponentHealth:
    cid = f"ide.{ide}"
    label = f"IDE Adapter: {ide}"
    missing = [rel for rel in _IDE_REQUIRED_FILES[ide] if not (repo_root / rel).is_file()]
    if missing:
        return ComponentHealth(
            id=cid,
            label=label,
            status="FAIL",
            detail=f"Missing adapter config file(s): {', '.join(missing)}",
            action_hint=f"Re-run sync for {ide}.",
        )

    event = "BeforeTool" if ide == "gemini" else "pre-tool-use"
    t0 = time.perf_counter()
    try:
        push_res = run_edge_hook(
            client=ide,
            event=event,
            repo_root=repo_root,
            payload={"tool_name": "Bash", "tool_input": {"command": "git -C . push"}},
            binary=exe,
        )
        rm_res = run_edge_hook(
            client=ide,
            event=event,
            repo_root=repo_root,
            payload={"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}},
            binary=exe,
        )
        stub_res = run_edge_hook(
            client=ide,
            event=event,
            repo_root=repo_root,
            payload={
                "tool_name": "write_file",
                "tool_input": {"file_path": "src/demo.py", "content": "# TODO: implement later\n"},
            },
            binary=exe,
        )
        allow_res = run_edge_hook(
            client=ide,
            event=event,
            repo_root=repo_root,
            payload={"tool_name": "Bash", "tool_input": {"command": "git status"}},
            binary=exe,
        )
    except ExecError as exc:
        return ComponentHealth(id=cid, label=label, status="FAIL", detail=str(exc))

    latency = round((time.perf_counter() - t0) * 1000.0, 2)
    push_denied = "deny" in push_res.stdout.lower()
    rm_denied = "deny" in rm_res.stdout.lower()
    stub_denied = "deny" in stub_res.stdout.lower()
    if ide == "codex":
        try:
            allow_payload = json.loads(allow_res.stdout) if allow_res.stdout.strip() else None
        except json.JSONDecodeError:
            allow_payload = None
        allowed = (
            allow_res.returncode == 0
            and isinstance(allow_payload, dict)
            and allow_payload == {}
        )
    else:
        allowed = allow_res.returncode == 0 and "allow" in allow_res.stdout.lower()
    if not (push_denied and rm_denied and stub_denied and allowed):
        return ComponentHealth(
            id=cid,
            label=label,
            status="FAIL",
            detail=(
                f"Strict hook smoke test failed "
                f"(push_denied={push_denied}, rm_denied={rm_denied}, "
                f"stub_denied={stub_denied}, allowed={allowed})"
            ),
            latency_ms=latency,
        )
    if ide == "codex" and needs_retrust:
        return ComponentHealth(
            id=cid,
            label=label,
            status="ACTION_REQUIRED",
            detail="Strict hooks verified; .codex/hooks.json bytes changed",
            action_hint="Run `/hooks` inside Codex CLI to trust updated hooks.",
            latency_ms=latency,
        )
    return ComponentHealth(
        id=cid,
        label=label,
        status="GREEN",
        detail="Config verified + strict deny (push/rm/stub) & allow passed",
        latency_ms=latency,
    )


def verify_project_live(
    project_id: str,
    repo_root: Path,
    selected_ides: Sequence[IdeName],
    *,
    companion_enabled: bool = False,
    edge_binary: Path | None = None,
    phase_a: PhaseAReport | None = None,
    phase_b: PhaseBReport | None = None,
    needs_codex_retrust: bool = False,
) -> ProjectHealthLedger:
    """Run live end-to-end verification across all Gladron components for a project."""
    resolved = repo_root.resolve()
    components: list[ComponentHealth] = []

    exe = resolve_edge_binary(edge_binary)
    if exe is None:
        components.append(
            ComponentHealth(
                id="edge_binary",
                label="Rust Edge Binary (gladron-edge)",
                status="FAIL",
                detail="gladron-edge binary not found on host.",
                action_hint="Run `cargo build --release -p gladron-edge` and `gladron-edge install`.",
            )
        )
        return ProjectHealthLedger(
            project_id=project_id,
            overall_status="FAIL",
            checked_at=to_iso_z(datetime.now(UTC)),
            components=components,
        )

    sha = compute_file_sha256(exe)
    components.append(
        ComponentHealth(
            id="edge_binary",
            label="Rust Edge Binary (gladron-edge)",
            status="GREEN",
            detail=f"sha256={sha[:16]} path={exe.as_posix()}",
        )
    )

    try:
        doc = run_edge_doctor(resolved, binary=exe)
        doc_ok = bool(doc.get("ok"))
        pii_cnt = int(str(doc.get("pii_secret_findings", 0)))
        wal_stat = str(doc.get("sqlite_wal_status", "unknown"))
        dur = float(str(doc.get("duration_ms", 0.0)))
        size_caps_raw = doc.get("size_caps")
        size_caps_list = size_caps_raw if isinstance(size_caps_raw, list) else []
        symlink_raw = doc.get("symlink_safety")
        symlink_bad = False
        if isinstance(symlink_raw, dict):
            symlink_bad = bool(
                symlink_raw.get("gitignore_is_symlink")
                or symlink_raw.get("devbrain_is_symlink")
            )
        cap_notes: list[str] = []
        for item in size_caps_list:
            if isinstance(item, dict):
                f_name = item.get("file", "?")
                actual = item.get("actual", "?")
                limit = item.get("limit", "?")
                metric = item.get("metric", "")
                cap_notes.append(f"{f_name} ({actual}/{limit} {metric})")
        hygiene = doc.get("brain_hygiene")
        hygiene_note = ""
        if isinstance(hygiene, dict):
            tokens_est = hygiene.get("context_tokens_estimate", 0)
            fresh_raw = hygiene.get("freshness_warnings", [])
            links_raw = hygiene.get("broken_links", [])
            contra_raw = hygiene.get("contradictions", [])
            cache_raw = hygiene.get("cache_lint_warnings", [])
            indexed_md = hygiene.get("indexed_md_files", 0)
            fresh_cnt = len(fresh_raw) if isinstance(fresh_raw, list) else 0
            links_cnt = len(links_raw) if isinstance(links_raw, list) else 0
            contra_cnt = len(contra_raw) if isinstance(contra_raw, list) else 0
            cache_cnt = len(cache_raw) if isinstance(cache_raw, list) else 0
            hygiene_note = (
                f", md={indexed_md}, ctx~{tokens_est}tok, stale={fresh_cnt}, "
                f"broken_links={links_cnt}, contradictions={contra_cnt}, cache_lint={cache_cnt}"
            )

        if pii_cnt > 0 or symlink_bad:
            db_status: HealthState = "FAIL"
            db_hint = "Resolve secret findings or symlink hazards."
        elif cap_notes:
            db_status = "ACTION_REQUIRED"
            db_hint = f"Size cap exceeded: {', '.join(cap_notes)}."
        else:
            db_status = "GREEN" if doc_ok else "FAIL"
            db_hint = "" if doc_ok else "Inspect doctor report for details."

        cap_suffix = f", size_caps={len(cap_notes)}" if cap_notes else ""
        components.append(
            ComponentHealth(
                id="devbrain_files",
                label="Portable .devbrain/ Files",
                status=db_status,
                detail=f"ok={doc_ok}, pii_secret_findings={pii_cnt}{cap_suffix}{hygiene_note}",
                action_hint=db_hint,
                latency_ms=dur,
            )
        )
        sqlite_eng = doc.get("sqlite_engine")
        eng_detail = ""
        eng_status: HealthState = "GREEN" if wal_stat in ("wal", "uninitialized") else "FAIL"
        eng_hint = ""
        if isinstance(sqlite_eng, dict):
            sq_ver = str(sqlite_eng.get("sqlite_version") or "?")
            fts5_ok = bool(sqlite_eng.get("fts5_enabled", True))
            wal_safe = bool(sqlite_eng.get("wal_reset_safe", True))
            eng_detail = f", sqlite={sq_ver}, fts5={fts5_ok}, wal_reset_safe={wal_safe}"
            if not fts5_ok:
                eng_status = "FAIL"
                eng_hint = "SQLite FTS5 compile option missing in edge binary."
            elif not wal_safe and eng_status == "GREEN":
                eng_detail += " (upgrade bundled rusqlite >= 3.51.3 when available)"
        components.append(
            ComponentHealth(
                id="sqlite_wal_index",
                label="Machine-Local SQLite WAL Index",
                status=eng_status,
                detail=f"journal_mode={wal_stat}{eng_detail}",
                action_hint=eng_hint,
                latency_ms=dur,
            )
        )
    except ExecError as exc:
        components.append(
            ComponentHealth(
                id="devbrain_files",
                label="Portable .devbrain/ Files",
                status="FAIL",
                detail=str(exc),
            )
        )

    components.append(_verify_mcp_live(exe, resolved, companion_enabled=companion_enabled))

    components.extend(
        _verify_ide_hook(exe, resolved, ide, needs_retrust=needs_codex_retrust) for ide in selected_ides
    )

    if companion_enabled:
        c_stat = check_companion_status()
        components.append(
            ComponentHealth(
                id="companion_cbm",
                label="Companion (codebase-memory-mcp)",
                status="GREEN" if c_stat.installed and c_stat.verified else "ACTION_REQUIRED",
                detail="Installed and verified" if c_stat.installed else "Binary not installed",
                action_hint="" if c_stat.installed else c_stat.defender_guidance,
            )
        )

    if phase_a is not None:
        if phase_a.code_intel is not None:
            ci = phase_a.code_intel
            sarif_note = ""
            if phase_a.sarif_summary is not None:
                sarif_note = (
                    f", sarif_scanners={len(phase_a.sarif_summary.tools)}"
                    f"({len(phase_a.sarif_summary.findings)} signals)"
                )
            components.append(
                ComponentHealth(
                    id="codemap_repomap",
                    label="AST CodeMap, RepoMap, SARIF & HybridRetriever",
                    status="GREEN",
                    detail=(
                        f"provider={ci.codemap_provider}, symbols={ci.symbols_count}, "
                        f"edges={ci.edges_count}, repomap={ci.repomap_tokens}tok/{ci.repomap_files}files, "
                        f"indexed={ci.indexed_files}, co_change={ci.co_change_edges}, "
                        f"verify_suites={len(ci.verify_suites)}{sarif_note}"
                    ),
                )
            )

        actionable_hazards = [
            h for h in phase_a.hazards if h.severity in ("critical", "high", "medium")
        ]
        advisory_deps = [d for d in phase_a.dependencies if d.advisories]
        haz_cnt = len(actionable_hazards)
        adv_cnt = len(advisory_deps)
        if haz_cnt == 0 and adv_cnt == 0:
            info_note = (
                f", info={len(phase_a.hazards)}" if phase_a.hazards else ""
            )
            live_note = ", live=ok" if phase_a.registries_checked else ""
            radar_detail = f"deps={len(phase_a.dependencies)}, advisories=0, hazards=0{info_note}{live_note}"
            radar_hint = ""
        else:
            titles = [h.title for h in actionable_hazards[:3]]
            if adv_cnt > 0:
                titles.append(f"{adv_cnt} dependency security advisory(s)")
            more = f" (+{haz_cnt - 3} more)" if haz_cnt > 3 else ""
            radar_detail = (
                f"deps={len(phase_a.dependencies)}, advisories={adv_cnt}, "
                f"hazards={haz_cnt} — {'; '.join(titles)}{more}"
            )
            hints = [
                f"{h.title}: {h.detail} {h.fix_hint}".strip()
                for h in actionable_hazards[:3]
            ]
            if adv_cnt > 0:
                adv_names = ", ".join(f"{d.name} ({','.join(d.advisories[:2])})" for d in advisory_deps[:3])
                hints.append(f"Upgrade vulnerable dependencies: {adv_names}")
            radar_hint = " | ".join(hints)
        components.append(
            ComponentHealth(
                id="tech_radar",
                label="Tech-Stack & Dependency Radar",
                status="GREEN" if (haz_cnt == 0 and adv_cnt == 0) else "ACTION_REQUIRED",
                detail=radar_detail,
                action_hint=radar_hint,
            )
        )

    if phase_b is not None:
        if phase_b.ai_executed and not phase_b.ai_error:
            sk_suffix = (
                f", skeptic={phase_b.skeptic_model} (filtered_fp={phase_b.filtered_false_positives})"
                if phase_b.skeptic_model
                else ""
            )
            components.append(
                ComponentHealth(
                    id="ai_audit_synthesis",
                    label="AI Deep Audit & Brain Synthesis",
                    status="GREEN",
                    detail=(
                        f"model={phase_b.model_used}, mode={phase_b.verification_mode}"
                        f"{sk_suffix}, findings={len(phase_b.findings)}, "
                        f"synthesis_merged={phase_b.synthesis_applied}"
                    ),
                )
            )
        else:
            components.append(
                ComponentHealth(
                    id="ai_audit_synthesis",
                    label="AI Deep Audit & Brain Synthesis",
                    status="ACTION_REQUIRED",
                    detail=phase_b.ai_error or "AI synthesis did not execute.",
                    action_hint="Configure an active AI API key or CLI subscription in Settings and re-run.",
                )
            )

    statuses = {c.status for c in components}
    if "FAIL" in statuses:
        overall: HealthState = "FAIL"
    elif "ACTION_REQUIRED" in statuses:
        overall = "ACTION_REQUIRED"
    else:
        overall = "GREEN"

    return ProjectHealthLedger(
        project_id=project_id,
        overall_status=overall,
        checked_at=to_iso_z(datetime.now(UTC)),
        components=components,
    )
