"""Unified Phase A SARIF/JSON evidence aggregator and zero-dependency structural scanners."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run
from app.core.types import FrozenModel

ToolRunStatus = Literal["complete", "partial", "failed", "timed_out", "unavailable"]
SeverityKind = Literal["critical", "high", "medium", "low", "info"]

_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        ".venv",
        "venv",
        "dist",
        "build",
        ".output",
        ".wxt",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".devbrain",
        "archive_refs",
    }
)
_BIDI_UNICODE_RE: Final[re.Pattern[str]] = re.compile(r"[\u202A-\u202E\u2066-\u2069]")
_CREATE_TABLE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:(?:\"?([A-Za-z_][A-Za-z0-9_]*)\"?)\.)?\"?([A-Za-z_][A-Za-z0-9_]*)\"?"
)
_ENABLE_RLS_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bALTER\s+TABLE\s+(?:ONLY\s+)?(?:(?:\"?([A-Za-z_][A-Za-z0-9_]*)\"?)\.)?\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s+ENABLE\s+ROW\s+LEVEL\s+SECURITY\b"
)
_REVOKE_SCHEMA_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bREVOKE\s+ALL(?:\s+PRIVILEGES)?\s+ON\s+SCHEMA\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s+FROM\s+([^;]+);"
)
_PERMISSIVE_POLICY_RE: Final[re.Pattern[str]] = re.compile(
    r"(?is)\bCREATE\s+POLICY\s+\"?([^\"\n]+)\"?\s+ON\s+([^\s;]+).*?"
    r"\bFOR\s+(INSERT|UPDATE|DELETE|ALL)\b.*?(?:USING|WITH\s+CHECK)\s*\(\s*true\s*\)"
)
_SEC_DEFINER_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\bSECURITY\s+DEFINER\b")
_GHA_INJECT_RE: Final[re.Pattern[str]] = re.compile(
    r"\$\{\{\s*github\.event\.(?:issue|pull_request|comment|discussion|head_commit)\."
    r"(?:title|body|head\.ref|head\.label|message)"
)
_GHA_UNPINNED_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*-?\s*uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@(main|master|head)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_TS_REL_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?from\s+)?['"](\.[^'"]+)['"]"""
)
_EXTERNAL_TIMEOUT_S: Final[float] = 18.0


class SarifToolStatus(FrozenModel):
    """Execution coverage status for one deterministic analyzer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    status: ToolRunStatus
    findings_count: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    detail: str = ""


class NormalizedFinding(FrozenModel):
    """Unified `gladron.finding/1` evidence item produced by Phase A deterministic analyzers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = "gladron.finding/1"
    tool: str
    rule_id: str
    family: str
    severity: SeverityKind
    file_path: str | None = None
    line: int | None = None
    message: str
    ai_eligible: bool = True


class SarifAggregateReport(FrozenModel):
    """Deduplicated Phase A SARIF/JSON and structural scanner summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: list[SarifToolStatus] = Field(default_factory=list)
    findings: list[NormalizedFinding] = Field(default_factory=list)


def _iter_repo_files(repo_root: Path, suffixes: frozenset[str], *, max_files: int = 400) -> list[Path]:
    hits: list[Path] = []
    for cur, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        cur_path = Path(cur)
        for fname in sorted(files):
            p = cur_path / fname
            if p.suffix.lower() not in suffixes:
                continue
            hits.append(p)
            if len(hits) >= max_files:
                hits.sort(key=lambda item: item.relative_to(repo_root).as_posix())
                return hits
    hits.sort(key=lambda item: item.relative_to(repo_root).as_posix())
    return hits


def _scan_github_actions_security(repo_root: Path) -> tuple[SarifToolStatus, list[NormalizedFinding]]:
    t0 = time.monotonic()
    wf_dir = repo_root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return SarifToolStatus(tool="builtin-ci", status="complete", detail="No workflows directory"), []
    wf_files = sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")])
    findings: list[NormalizedFinding] = []
    for wf in wf_files:
        rel = wf.relative_to(repo_root).as_posix()
        try:
            text = wf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        low = text.lower()
        if "pull_request_target" in low and "actions/checkout" in low and "pull_request.head" in low:
            findings.append(
                NormalizedFinding(
                    tool="builtin-ci",
                    rule_id="GHA-001",
                    family="ci.pull-request-target-checkout",
                    severity="critical",
                    file_path=rel,
                    message=(
                        "Workflow uses `pull_request_target` with checkout of untrusted PR head ref; "
                        "risk of arbitrary code execution with repository secrets."
                    ),
                )
            )
        if re.search(r"permissions:\s*write-all", low):
            findings.append(
                NormalizedFinding(
                    tool="builtin-ci",
                    rule_id="GHA-002",
                    family="ci.excessive-permissions",
                    severity="high",
                    file_path=rel,
                    message="Workflow declares `permissions: write-all`; restrict GITHUB_TOKEN scopes.",
                )
            )
        for m in _GHA_INJECT_RE.finditer(text):
            line_no = text[: m.start()].count("\n") + 1
            findings.append(
                NormalizedFinding(
                    tool="builtin-ci",
                    rule_id="GHA-003",
                    family="ci.script-injection",
                    severity="high",
                    file_path=rel,
                    line=line_no,
                    message=f"Untrusted GitHub event expression interpolated in workflow: `{m.group(0)}`.",
                )
            )
        for m in _GHA_UNPINNED_RE.finditer(text):
            if m.group(1).lower().startswith("actions/"):
                continue
            line_no = text[: m.start()].count("\n") + 1
            findings.append(
                NormalizedFinding(
                    tool="builtin-ci",
                    rule_id="GHA-004",
                    family="ci.unpinned-action",
                    severity="medium",
                    file_path=rel,
                    line=line_no,
                    message=(
                        f"Third-party action `{m.group(1)}@{m.group(2)}` tracks mutable branch; "
                        "pin to full commit SHA."
                    ),
                )
            )
    dur = int((time.monotonic() - t0) * 1000)
    return (
        SarifToolStatus(
            tool="builtin-ci",
            status="complete",
            findings_count=len(findings),
            duration_ms=dur,
            detail=f"Scanned {len(wf_files)} workflow file(s)",
        ),
        findings,
    )


def _scan_sql_rls_security(repo_root: Path) -> tuple[SarifToolStatus, list[NormalizedFinding]]:
    t0 = time.monotonic()
    sql_files = [
        p
        for p in _iter_repo_files(repo_root, frozenset({".sql"}), max_files=150)
        if "test" not in p.name.lower()
    ]
    if not sql_files:
        return SarifToolStatus(tool="builtin-sql-rls", status="complete", detail="No SQL migrations"), []

    created_tables: dict[str, tuple[str, int]] = {}
    rls_enabled: set[str] = set()
    revoked_private_schemas: set[str] = set()
    findings: list[NormalizedFinding] = []

    for sf in sql_files:
        rel = sf.relative_to(repo_root).as_posix()
        try:
            text = sf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _REVOKE_SCHEMA_RE.finditer(text):
            schema_name = m.group(1).lower()
            grantees = m.group(2).lower()
            if schema_name != "public" and ("anon" in grantees and "authenticated" in grantees):
                revoked_private_schemas.add(schema_name)
        for m in _CREATE_TABLE_RE.finditer(text):
            schema_name = (m.group(1) or "public").lower()
            tbl_name = m.group(2).lower()
            fqn = f"{schema_name}.{tbl_name}"
            if fqn not in created_tables:
                created_tables[fqn] = (rel, text[: m.start()].count("\n") + 1)
        for m in _ENABLE_RLS_RE.finditer(text):
            schema_name = (m.group(1) or "public").lower()
            tbl_name = m.group(2).lower()
            rls_enabled.add(f"{schema_name}.{tbl_name}")
        for m in _PERMISSIVE_POLICY_RE.finditer(text):
            line_no = text[: m.start()].count("\n") + 1
            findings.append(
                NormalizedFinding(
                    tool="builtin-sql-rls",
                    rule_id="SQL-RLS-002",
                    family="sql.permissive-write-policy",
                    severity="high",
                    file_path=rel,
                    line=line_no,
                    message=(
                        f"Policy `{m.group(1).strip()}` on `{m.group(2)}` allows unconditional "
                        f"`{m.group(3)}` with `(true)`."
                    ),
                )
            )
        if _SEC_DEFINER_RE.search(text) and "set search_path" not in text.lower():
            sd_match = _SEC_DEFINER_RE.search(text)
            line_no = text[: sd_match.start()].count("\n") + 1 if sd_match else 1
            findings.append(
                NormalizedFinding(
                    tool="builtin-sql-rls",
                    rule_id="SQL-RLS-003",
                    family="sql.security-definer-search-path",
                    severity="high",
                    file_path=rel,
                    line=line_no,
                    message="SECURITY DEFINER function lacks explicit `SET search_path` hardening.",
                )
            )

    for fqn, (rel, line_no) in sorted(created_tables.items()):
        schema_name, tbl_name = fqn.split(".", 1)
        if schema_name in revoked_private_schemas:
            continue
        if fqn not in rls_enabled:
            display = tbl_name if schema_name == "public" else fqn
            findings.append(
                NormalizedFinding(
                    tool="builtin-sql-rls",
                    rule_id="SQL-RLS-001",
                    family="sql.missing-rls",
                    severity="high",
                    file_path=rel,
                    line=line_no,
                    message=(
                        f"Table `{display}` has no `ENABLE ROW LEVEL SECURITY` "
                        "statement in SQL migrations."
                    ),
                )
            )

    dur = int((time.monotonic() - t0) * 1000)
    return (
        SarifToolStatus(
            tool="builtin-sql-rls",
            status="complete",
            findings_count=len(findings),
            duration_ms=dur,
            detail=f"Audited {len(sql_files)} SQL file(s), {len(created_tables)} table(s)",
        ),
        findings,
    )


def _find_import_cycles(adj: dict[str, set[str]], *, max_cycles: int = 8) -> list[list[str]]:
    visited: set[str] = set()
    in_stack: list[str] = []
    in_stack_set: set[str] = set()
    cycles: list[list[str]] = []
    seen_cycle_keys: set[tuple[str, ...]] = set()

    def _dfs(node: str) -> None:
        if len(cycles) >= max_cycles:
            return
        visited.add(node)
        in_stack.append(node)
        in_stack_set.add(node)
        for nxt in sorted(adj.get(node, ())):
            if nxt in in_stack_set:
                idx = in_stack.index(nxt)
                cyc = [*in_stack[idx:], nxt]
                canon = tuple(sorted(set(cyc)))
                if canon not in seen_cycle_keys:
                    seen_cycle_keys.add(canon)
                    cycles.append(cyc)
                    if len(cycles) >= max_cycles:
                        break
            elif nxt not in visited:
                _dfs(nxt)
        in_stack.pop()
        in_stack_set.discard(node)

    for node in sorted(adj):
        if node not in visited and len(cycles) < max_cycles:
            _dfs(node)
    return cycles


def _scan_architecture_and_unicode(repo_root: Path) -> tuple[SarifToolStatus, list[NormalizedFinding]]:
    t0 = time.monotonic()
    src_files = _iter_repo_files(
        repo_root,
        frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".rs"}),
        max_files=350,
    )
    findings: list[NormalizedFinding] = []
    ts_adj: dict[str, set[str]] = {}
    ts_exts = {".ts", ".tsx", ".js", ".jsx"}
    ts_set = {p.relative_to(repo_root).as_posix() for p in src_files if p.suffix in ts_exts}
    py_adj: dict[str, set[str]] = {}
    py_by_mod: dict[str, str] = {}
    for p in src_files:
        if p.suffix == ".py":
            rel = p.relative_to(repo_root).as_posix()
            mod = rel[:-3].replace("/", ".")
            py_by_mod[mod] = rel
            if mod.endswith(".__init__"):
                py_by_mod[mod[:-9]] = rel

    for fpath in src_files:
        rel = fpath.relative_to(repo_root).as_posix()
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        # 1. Hidden Unicode bidi overrides (Trojan Source / prompt-injection smuggling)
        bidi_hit = _BIDI_UNICODE_RE.search(text)
        if bidi_hit:
            line_no = text[: bidi_hit.start()].count("\n") + 1
            findings.append(
                NormalizedFinding(
                    tool="builtin-arch",
                    rule_id="SEC-BIDI-001",
                    family="security.hidden-bidi-unicode",
                    severity="high",
                    file_path=rel,
                    line=line_no,
                    message=(
                        "Hidden Unicode bidi override character detected "
                        "(Trojan Source / prompt injection risk)."
                    ),
                )
            )

        is_test = "/tests/" in f"/{rel.lower()}" or ".test." in rel.lower() or "test_" in fpath.name.lower()

        # 2. God-file complexity check (>900 non-blank lines in production code)
        if not is_test:
            loc = sum(1 for ln in text.splitlines() if ln.strip())
            if loc > 950:
                findings.append(
                    NormalizedFinding(
                        tool="builtin-arch",
                        rule_id="ARCH-GOD-001",
                        family="arch.god-file",
                        severity="low",
                        file_path=rel,
                        message=f"Large module ({loc} non-blank lines); consider modular decomposition.",
                    )
                )

        # 3. Python AST bare except / silent pass & circular import graph
        if fpath.suffix == ".py":
            try:
                tree = ast.parse(text, filename=rel)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, ast.ExceptHandler) and not is_test:
                        if node.type is None:
                            findings.append(
                                NormalizedFinding(
                                    tool="builtin-arch",
                                    rule_id="PY-EXCEPT-001",
                                    family="python.bare-except",
                                    severity="medium",
                                    file_path=rel,
                                    line=node.lineno,
                                    message=(
                                        "Bare `except:` catches SystemExit/KeyboardInterrupt; "
                                        "catch explicit error."
                                    ),
                                )
                            )
                        elif len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                            findings.append(
                                NormalizedFinding(
                                    tool="builtin-arch",
                                    rule_id="PY-EXCEPT-002",
                                    family="python.silent-except-pass",
                                    severity="medium",
                                    file_path=rel,
                                    line=node.lineno,
                                    message=(
                                        "Silent `except ...: pass` swallows failure "
                                        "without handling or telemetry."
                                    ),
                                )
                            )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        cand_mods = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
                        for cand_mod in cand_mods:
                            target_rel = py_by_mod.get(cand_mod)
                            if target_rel and target_rel != rel:
                                py_adj.setdefault(rel, set()).add(target_rel)
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            target_rel = py_by_mod.get(alias.name)
                            if target_rel and target_rel != rel:
                                py_adj.setdefault(rel, set()).add(target_rel)

        # 4. TS/JS relative circular import graph
        if fpath.suffix in {".ts", ".tsx", ".js", ".jsx"}:
            parent_dir = fpath.parent
            for m in _TS_REL_IMPORT_RE.finditer(text):
                spec = m.group(1)
                cand_base = (parent_dir / spec).resolve()
                for ext in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx"):
                    cand = Path(f"{cand_base}{ext}")
                    try:
                        cand_rel = cand.relative_to(repo_root.resolve()).as_posix()
                    except ValueError:
                        continue
                    if cand_rel in ts_set and cand_rel != rel:
                        ts_adj.setdefault(rel, set()).add(cand_rel)
                        break

    all_cycles = [*_find_import_cycles(py_adj, max_cycles=4), *_find_import_cycles(ts_adj, max_cycles=4)]
    findings.extend(
        NormalizedFinding(
            tool="builtin-arch",
            rule_id="ARCH-CYCLE-001",
            family="arch.circular-import",
            severity="medium",
            file_path=cyc[0],
            message=f"Circular module dependency detected: {' -> '.join(cyc[:5])}",
        )
        for cyc in all_cycles
    )

    dur = int((time.monotonic() - t0) * 1000)
    return (
        SarifToolStatus(
            tool="builtin-arch",
            status="complete",
            findings_count=len(findings),
            duration_ms=dur,
            detail=f"Scanned {len(src_files)} source file(s)",
        ),
        findings,
    )


def _find_tool_bin(repo_root: Path, name: str) -> str | None:
    ext = ".exe" if os.name == "nt" else ""
    cmd_ext = ".cmd" if os.name == "nt" else ""
    backend_venv = Path(__file__).resolve().parents[2] / ".venv" / "Scripts"
    local_tools = Path(os.environ.get("LOCALAPPDATA", "")) / "Gladron" / "tools"
    candidates = [
        repo_root / ".venv" / "Scripts" / f"{name}{ext}",
        repo_root / "backend" / ".venv" / "Scripts" / f"{name}{ext}",
        repo_root / "node_modules" / ".bin" / f"{name}{cmd_ext}",
        repo_root / "frontend" / "node_modules" / ".bin" / f"{name}{cmd_ext}",
        backend_venv / f"{name}{ext}",
        local_tools / f"{name}{ext}",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which(name)


def _parse_sarif_results(
    tool_name: str,
    raw_json: str,
    repo_root: Path,
) -> list[NormalizedFinding]:
    findings: list[NormalizedFinding] = []
    try:
        data: object = json.loads(raw_json)
    except ValueError:
        return findings
    if not isinstance(data, dict):
        return findings
    runs = data.get("runs")
    if not isinstance(runs, list):
        return findings
    sev_map: dict[str, SeverityKind] = {"error": "high", "warning": "medium", "note": "low"}
    for run in runs:
        if not isinstance(run, dict):
            continue
        results = run.get("results")
        if not isinstance(results, list):
            continue
        for item in results[:40]:
            if not isinstance(item, dict):
                continue
            rule_id = str(item.get("ruleId") or "unknown")
            level = str(item.get("level") or "warning").lower()
            sev: SeverityKind = sev_map.get(level, "medium")
            msg_obj = item.get("message")
            msg = str(msg_obj.get("text", "")) if isinstance(msg_obj, dict) else str(msg_obj or "")
            fpath: str | None = None
            line: int | None = None
            locs = item.get("locations")
            if isinstance(locs, list) and locs and isinstance(locs[0], dict):
                ploc = locs[0].get("physicalLocation")
                if isinstance(ploc, dict):
                    art = ploc.get("artifactLocation")
                    if isinstance(art, dict) and isinstance(art.get("uri"), str):
                        uri = art["uri"].replace("\\", "/").lstrip("./")
                        if ".." not in uri.split("/") and (repo_root / uri).exists():
                            fpath = uri
                    reg = ploc.get("region")
                    if isinstance(reg, dict) and isinstance(reg.get("startLine"), int):
                        line = reg["startLine"]
            findings.append(
                NormalizedFinding(
                    tool=tool_name,
                    rule_id=rule_id,
                    family=f"{tool_name}.{rule_id}",
                    severity=sev,
                    file_path=fpath,
                    line=line,
                    message=get_redactor().redact(msg)[:300],
                )
            )
    return findings


def _run_external_sarif_tools(
    repo_root: Path,
    languages: Sequence[str],
) -> tuple[list[SarifToolStatus], list[NormalizedFinding]]:
    statuses: list[SarifToolStatus] = []
    findings: list[NormalizedFinding] = []
    langs = {lang.lower() for lang in languages}
    redactor = get_redactor()

    # 1. Ruff JSON (Python)
    if any("python" in lang for lang in langs):
        ruff_bin = _find_tool_bin(repo_root, "ruff")
        if ruff_bin:
            t0 = time.monotonic()
            res = safe_run(
                [ruff_bin, "check", "--no-cache", "--output-format", "json", "."],
                cwd=repo_root,
                timeout_s=_EXTERNAL_TIMEOUT_S,
            )
            dur = int((time.monotonic() - t0) * 1000)
            if res.timed_out:
                statuses.append(SarifToolStatus(tool="ruff", status="timed_out", duration_ms=dur))
            else:
                try:
                    raw_arr: object = json.loads(res.stdout or "[]")
                    parsed: list[NormalizedFinding] = []
                    if isinstance(raw_arr, list):
                        for item in raw_arr[:35]:
                            if not isinstance(item, dict):
                                continue
                            code = str(item.get("code") or "RUFF")
                            fname = str(item.get("filename") or "")
                            rel = (
                                Path(fname).resolve().relative_to(repo_root.resolve()).as_posix()
                                if fname
                                else None
                            )
                            loc = item.get("location")
                            raw_row = loc.get("row") if isinstance(loc, dict) else None
                            ln = raw_row if isinstance(raw_row, int) else None
                            ai_ok = not code.startswith(("I", "E501", "W", "Q", "COM"))
                            sev: SeverityKind = "high" if code.startswith(("S", "B")) else "medium"
                            parsed.append(
                                NormalizedFinding(
                                    tool="ruff",
                                    rule_id=code,
                                    family=f"python.{code.lower()}",
                                    severity=sev,
                                    file_path=rel,
                                    line=ln,
                                    message=redactor.redact(str(item.get("message") or ""))[:260],
                                    ai_eligible=ai_ok,
                                )
                            )
                    findings.extend(parsed)
                    statuses.append(
                        SarifToolStatus(
                            tool="ruff",
                            status="complete",
                            findings_count=len(parsed),
                            duration_ms=dur,
                            detail=f"{len(parsed)} diagnostic(s)",
                        )
                    )
                except (ValueError, OSError):
                    statuses.append(SarifToolStatus(tool="ruff", status="failed", duration_ms=dur))

        # 2. ty SARIF (Python Rust typechecker)
        ty_bin = _find_tool_bin(repo_root, "ty")
        if ty_bin:
            t0 = time.monotonic()
            res = safe_run(
                [ty_bin, "check", "--output-format", "sarif", "."],
                cwd=repo_root,
                timeout_s=_EXTERNAL_TIMEOUT_S,
            )
            dur = int((time.monotonic() - t0) * 1000)
            if res.timed_out:
                statuses.append(SarifToolStatus(tool="ty", status="timed_out", duration_ms=dur))
            else:
                parsed_ty = _parse_sarif_results("ty", res.stdout, repo_root)
                findings.extend(parsed_ty)
                statuses.append(
                    SarifToolStatus(
                        tool="ty",
                        status="complete",
                        findings_count=len(parsed_ty),
                        duration_ms=dur,
                    )
                )

    # 3. cargo-deny JSON (Rust, when deny.toml + Cargo.toml present)
    if (repo_root / "Cargo.toml").is_file() and (repo_root / "deny.toml").is_file():
        deny_bin = _find_tool_bin(repo_root, "cargo-deny")
        if deny_bin:
            t0 = time.monotonic()
            res = safe_run(
                [deny_bin, "--format", "json", "check", "bans", "licenses", "sources"],
                cwd=repo_root,
                timeout_s=_EXTERNAL_TIMEOUT_S,
            )
            dur = int((time.monotonic() - t0) * 1000)
            if res.timed_out:
                statuses.append(SarifToolStatus(tool="cargo-deny", status="timed_out", duration_ms=dur))
            else:
                parsed_cd: list[NormalizedFinding] = []
                for line in (res.stdout + "\n" + res.stderr).splitlines():
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("type") == "diagnostic":
                        fields = obj.get("fields")
                        raw_sev = str(fields.get("severity", "")).lower() if isinstance(fields, dict) else ""
                        if isinstance(fields, dict) and raw_sev in ("error", "warning"):
                            sev_cd: SeverityKind = "high" if raw_sev == "error" else "medium"
                            parsed_cd.append(
                                NormalizedFinding(
                                    tool="cargo-deny",
                                    rule_id=str(fields.get("code") or "DENY"),
                                    family="rust.cargo-deny",
                                    severity=sev_cd,
                                    file_path="Cargo.toml",
                                    message=redactor.redact(str(fields.get("message") or ""))[:260],
                                )
                            )
                findings.extend(parsed_cd[:20])
                statuses.append(
                    SarifToolStatus(
                        tool="cargo-deny",
                        status="complete",
                        findings_count=len(parsed_cd),
                        duration_ms=dur,
                        detail=f"{len(parsed_cd)} policy finding(s)",
                    )
                )

    # 4. zizmor SARIF (GitHub Actions security, offline)
    if (repo_root / ".github" / "workflows").is_dir():
        ziz_bin = _find_tool_bin(repo_root, "zizmor")
        if ziz_bin:
            t0 = time.monotonic()
            res = safe_run(
                [ziz_bin, "--offline", "--format", "sarif", ".github/workflows"],
                cwd=repo_root,
                timeout_s=_EXTERNAL_TIMEOUT_S,
            )
            dur = int((time.monotonic() - t0) * 1000)
            if res.timed_out:
                statuses.append(SarifToolStatus(tool="zizmor", status="timed_out", duration_ms=dur))
            else:
                parsed_z = _parse_sarif_results("zizmor", res.stdout, repo_root)
                findings.extend(parsed_z)
                statuses.append(
                    SarifToolStatus(
                        tool="zizmor",
                        status="complete",
                        findings_count=len(parsed_z),
                        duration_ms=dur,
                    )
                )

    # 5. oxlint JSON (TS/JS Rust linter)
    if any("typescript" in lang or "javascript" in lang for lang in langs):
        ox_bin = _find_tool_bin(repo_root, "oxlint")
        if ox_bin:
            t0 = time.monotonic()
            res = safe_run([ox_bin, "--format", "json", "."], cwd=repo_root, timeout_s=_EXTERNAL_TIMEOUT_S)
            dur = int((time.monotonic() - t0) * 1000)
            if res.timed_out:
                statuses.append(SarifToolStatus(tool="oxlint", status="timed_out", duration_ms=dur))
            else:
                parsed_ox: list[NormalizedFinding] = []
                ox_status: ToolRunStatus = "complete"
                ox_detail = ""
                try:
                    ox_obj: object = json.loads(res.stdout or "{}")
                    diags = ox_obj.get("diagnostics") if isinstance(ox_obj, dict) else []
                    if isinstance(diags, list):
                        for d in diags[:30]:
                            if not isinstance(d, dict):
                                continue
                            sev_ox: SeverityKind = (
                                "high" if str(d.get("severity", "")).lower() == "error" else "medium"
                            )
                            parsed_ox.append(
                                NormalizedFinding(
                                    tool="oxlint",
                                    rule_id=str(d.get("code") or "OXLINT"),
                                    family=f"ts.{d.get('code') or 'oxlint'}",
                                    severity=sev_ox,
                                    file_path=str(d.get("filename") or "") or None,
                                    message=redactor.redact(str(d.get("message") or ""))[:260],
                                )
                            )
                except ValueError:
                    ox_status = "partial"
                    ox_detail = "malformed oxlint JSON output"
                findings.extend(parsed_ox)
                statuses.append(
                    SarifToolStatus(
                        tool="oxlint",
                        status=ox_status,
                        findings_count=len(parsed_ox),
                        duration_ms=dur,
                        detail=ox_detail,
                    )
                )

    return statuses, findings


def run_phase_a_sarif_scan(
    repo_root: Path,
    *,
    languages: Sequence[str] = (),
    run_external_tools: bool = True,
) -> SarifAggregateReport:
    """Run built-in structural scanners (CI, SQL/RLS, Cycles/Unicode) + available SARIF/JSON CLIs."""
    resolved = repo_root.resolve()
    tools: list[SarifToolStatus] = []
    raw_findings: list[NormalizedFinding] = []

    for scanner in (_scan_github_actions_security, _scan_sql_rls_security, _scan_architecture_and_unicode):
        st, fnds = scanner(resolved)
        tools.append(st)
        raw_findings.extend(fnds)

    if run_external_tools:
        ext_statuses, ext_findings = _run_external_sarif_tools(resolved, languages)
        tools.extend(ext_statuses)
        raw_findings.extend(ext_findings)

    # Deduplicate by (file_path, line, family) so overlapping tools never double-report the same node.
    deduped: list[NormalizedFinding] = []
    seen: set[tuple[str | None, int | None, str]] = set()
    for f in raw_findings:
        key = (f.file_path, f.line, f.family)
        if key not in seen:
            seen.add(key)
            deduped.append(f)

    return SarifAggregateReport(tools=tools, findings=deduped[:120])
