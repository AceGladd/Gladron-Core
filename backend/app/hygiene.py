"""System hygiene: log budget enforcement, stale directory cleanup, project export, and hook removal."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import shutil
import stat
import sys
import time
import uuid
import zipfile
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from app.core.config import default_data_dir, ensure_data_dirs, load_settings
from app.core.errors import GladronError, ValidationFailure
from app.core.paths import resolve_within
from app.core.redactor import Redactor, get_redactor
from app.db.models_core import (
    Attempt,
    GateResult,
    Module,
    ModuleDependency,
    ModuleFile,
    Project,
)
from app.db.models_ext import (
    Adr,
    Arr,
    CodeMapState,
    ContractFreeze,
    Event,
    RuleProposal,
    StrategyOutcome,
)
from app.git.hooks import uninstall_hooks
from app.git.repo import GitRepo

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger(__name__)

FORBIDDEN_ENTRY_PATTERNS: Final[Sequence[str]] = (
    "gladron-hmac-secret",
    "gladron-push-token",
    ".env",
    ".pem",
    ".key",
)


def enforce_log_budget(
    logs_dir: Path,
    *,
    max_total_bytes: int = 200_000_000,
    keep_newest: int = 5,
    allowed_root: Path | None = None,
) -> list[Path]:
    """Delete oldest log files when total log directory size exceeds budget."""
    if allowed_root is not None:
        resolve_within(logs_dir, [allowed_root])
    else:
        resolve_within(logs_dir, [logs_dir])
    if not logs_dir.is_dir():
        return []

    log_files: list[Path] = []
    for item in logs_dir.iterdir():
        if item.is_file() and (".log" in item.name):
            resolve_within(item, [logs_dir])
            log_files.append(item)

    # Sort ascending by modification time (oldest first)
    log_files.sort(key=lambda f: f.stat().st_mtime)

    total_bytes = sum(f.stat().st_size for f in log_files)
    if total_bytes <= max_total_bytes:
        return []

    deletable_count = max(0, len(log_files) - keep_newest)
    candidates = log_files[:deletable_count]

    deleted: list[Path] = []
    for candidate in candidates:
        if total_bytes <= max_total_bytes:
            break
        file_size = candidate.stat().st_size
        try:
            candidate.unlink(missing_ok=True)
            deleted.append(candidate)
            total_bytes -= file_size
        except OSError as exc:
            logger.warning(
                "Failed to delete log file %s (%s): %s",
                candidate,
                exc.__class__.__name__,
                exc,
            )

    return deleted


def remove_tree_with_retry(
    path: Path,
    *,
    allowed_root: Path,
    attempts: int = 5,
    delay_s: float = 0.2,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Remove a filesystem tree, clearing read-only attributes and retrying permission errors."""
    resolve_within(path, [allowed_root])

    if not path.exists():
        return True

    def _on_error(func: Callable[..., Any], sub_path: str, exc_info: Any) -> None:
        with contextlib.suppress(OSError):
            Path(sub_path).chmod(stat.S_IWRITE)
        func(sub_path)

    for attempt in range(attempts):
        try:
            if path.is_file() or path.is_symlink():
                try:
                    path.unlink()
                except PermissionError:
                    path.chmod(stat.S_IWRITE)
                    path.unlink()
            elif path.is_dir():
                shutil.rmtree(path, onerror=_on_error)
            return True
        except (PermissionError, OSError):
            if attempt < attempts - 1:
                sleep(delay_s)

    return False


def cleanup_stale_dirs(
    root: Path,
    *,
    older_than_days: int,
    in_use: Collection[Path],
    now: datetime | None = None,
) -> list[Path]:
    """Remove child directories whose newest file modification time is older than the threshold."""
    if not root.is_dir():
        return []

    resolved_in_use: set[Path] = set()
    for p in in_use:
        with contextlib.suppress(OSError):
            resolved_in_use.add(p.resolve())
        resolved_in_use.add(p)

    ref_time = now if now is not None else datetime.now(UTC)
    cutoff_ts = ref_time.timestamp() - (older_than_days * 86400.0)

    removed: list[Path] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        if child in resolved_in_use or child.resolve() in resolved_in_use:
            continue

        newest_mtime = child.stat().st_mtime
        for item in child.rglob("*"):
            with contextlib.suppress(OSError):
                m = item.stat().st_mtime
                if m > newest_mtime:
                    newest_mtime = m

        if newest_mtime < cutoff_ts and remove_tree_with_retry(child, allowed_root=root):
            removed.append(child)

    return removed


@dataclass(frozen=True, slots=True)
class ExportReport:
    """Report summarizing project export archive details."""

    path: Path
    entries: int
    bytes: int
    sha256: str


def _is_safe_zip_name(name: str) -> bool:
    if ".." in name:
        return False
    if name.startswith("/") or name.startswith("\\"):
        return False
    return not (len(name) >= 2 and name[1] == ":")


def _redact_structure(data: Any, redactor: Redactor) -> Any:
    if isinstance(data, str):
        return redactor.redact(data)
    if isinstance(data, dict):
        return {k: _redact_structure(v, redactor) for k, v in data.items()}
    if isinstance(data, list):
        return [_redact_structure(item, redactor) for item in data]
    return data


def _row_to_dict(obj: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for col in obj.__table__.columns:
        val = getattr(obj, col.name)
        if isinstance(val, datetime):
            result[col.name] = val.isoformat()
        else:
            result[col.name] = val
    return result


def export_project(
    session_factory: sessionmaker[Session],
    *,
    project_id: str,
    brain_dir: Path,
    events_jsonl: Path | None,
    out_zip: Path,
) -> ExportReport:
    """Export project database records, events, and brain files into a redacted zip archive."""
    resolved_brain = brain_dir.resolve()
    resolved_out = out_zip.resolve()

    if resolved_out == resolved_brain or resolved_out.is_relative_to(resolved_brain):
        raise ValidationFailure(f"Output archive cannot be inside brain directory: {out_zip}")

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    temp_zip_path = out_zip.with_name(f"{out_zip.name}.{uuid.uuid4().hex[:8]}.tmp")

    redactor = get_redactor()
    entries_meta: dict[str, dict[str, Any]] = {}

    with zipfile.ZipFile(temp_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:

        def _add_entry(entry_name: str, payload_bytes: bytes) -> None:
            if not _is_safe_zip_name(entry_name):
                raise ValidationFailure(f"Unsafe zip entry path: {entry_name}")
            zf.writestr(entry_name, payload_bytes)
            entries_meta[entry_name] = {
                "bytes": len(payload_bytes),
                "sha256": hashlib.sha256(payload_bytes).hexdigest(),
            }

        # 1. Database tables
        with session_factory() as session:
            project_rows = session.query(Project).filter(Project.id == project_id).all()
            module_rows = session.query(Module).filter(Module.project_id == project_id).all()
            mod_ids = [m.id for m in module_rows]

            dep_rows = (
                session.query(ModuleDependency)
                .filter(
                    (ModuleDependency.module_id.in_(mod_ids))
                    | (ModuleDependency.depends_on_module_id.in_(mod_ids))
                )
                .all()
                if mod_ids
                else []
            )

            file_rows = (
                session.query(ModuleFile).filter(ModuleFile.module_id.in_(mod_ids)).all()
                if mod_ids
                else []
            )

            attempt_rows = (
                session.query(Attempt)
                .join(Module, Attempt.module_id == Module.id)
                .filter(Module.project_id == project_id)
                .all()
            )
            attempt_ids = [a.id for a in attempt_rows]

            gate_rows = (
                session.query(GateResult)
                .filter(GateResult.attempt_id.in_(attempt_ids))
                .all()
                if attempt_ids
                else []
            )

            freeze_rows = (
                session.query(ContractFreeze).filter(ContractFreeze.project_id == project_id).all()
            )
            arr_rows = session.query(Arr).filter(Arr.project_id == project_id).all()
            adr_rows = session.query(Adr).filter(Adr.project_id == project_id).all()
            rule_rows = (
                session.query(RuleProposal).filter(RuleProposal.project_id == project_id).all()
            )
            strategy_rows = (
                session.query(StrategyOutcome).filter(StrategyOutcome.project_id == project_id).all()
            )
            codemap_rows = (
                session.query(CodeMapState).filter(CodeMapState.project_id == project_id).all()
            )
            event_rows = session.query(Event).filter(Event.project_id == project_id).all()

            tables: list[tuple[str, Sequence[Any]]] = [
                ("projects", project_rows),
                ("modules", module_rows),
                ("module_dependencies", dep_rows),
                ("module_files", file_rows),
                ("attempts", attempt_rows),
                ("gate_results", gate_rows),
                ("contract_freezes", freeze_rows),
                ("arrs", arr_rows),
                ("adrs", adr_rows),
                ("rule_proposals", rule_rows),
                ("strategy_outcomes", strategy_rows),
                ("code_map_states", codemap_rows),
                ("events", event_rows),
            ]

            for tbl_name, rows in tables:
                data = [_row_to_dict(r) for r in rows]
                redacted_data = _redact_structure(data, redactor)
                json_bytes = json.dumps(redacted_data, indent=2, sort_keys=True).encode("utf-8")
                _add_entry(f"db/{tbl_name}.json", json_bytes)

        # 2. Events JSONL
        if events_jsonl is not None and events_jsonl.is_file():
            raw_lines = events_jsonl.read_text(encoding="utf-8", errors="replace").splitlines()
            redacted_lines = [redactor.redact(line) for line in raw_lines]
            events_bytes = ("\n".join(redacted_lines) + ("\n" if redacted_lines else "")).encode(
                "utf-8"
            )
            _add_entry(f"events/{project_id}.jsonl", events_bytes)
        else:
            _add_entry(f"events/{project_id}.jsonl", b"")

        # 3. Brain files (excluding .locks, *.tmp)
        if brain_dir.is_dir():
            for p in sorted(brain_dir.rglob("*")):
                if not p.is_file():
                    continue
                rel_parts = p.relative_to(brain_dir).parts
                if any(part == ".locks" or part.startswith(".locks") for part in rel_parts):
                    continue
                if p.name.endswith(".tmp") or p.suffix == ".tmp":
                    continue

                rel_name = p.relative_to(brain_dir).as_posix()
                entry_path = f"brain/{rel_name}"

                try:
                    text_content = p.read_text(encoding="utf-8")
                    file_bytes = redactor.redact(text_content).encode("utf-8")
                except UnicodeDecodeError:
                    file_bytes = p.read_bytes()

                _add_entry(entry_path, file_bytes)

        # 4. Manifest
        manifest = {
            "project_id": project_id,
            "created_at": datetime.now(UTC).isoformat(),
            "entries": entries_meta,
        }
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
        zf.writestr("manifest.json", manifest_bytes)

    # Atomic move
    shutil.move(temp_zip_path, out_zip)

    total_bytes = out_zip.stat().st_size
    with out_zip.open("rb") as f:
        zip_sha256 = hashlib.file_digest(f, "sha256").hexdigest()

    return ExportReport(
        path=out_zip,
        entries=len(entries_meta) + 1,
        bytes=total_bytes,
        sha256=zip_sha256,
    )


def verify_export(zip_path: Path) -> list[str]:
    """Inspect and verify project export archive for integrity, forbidden files, and zip-slip."""
    if not zip_path.is_file():
        return [f"File not found or not regular file: {zip_path}"]
    if not zipfile.is_zipfile(zip_path):
        return [f"Not a valid zip archive: {zip_path}"]

    problems: list[str] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            namelist = zf.namelist()
            if "manifest.json" not in namelist:
                return ["Archive missing manifest.json"]

            try:
                manifest_data = json.loads(zf.read("manifest.json").decode("utf-8"))
            except Exception as exc:
                return [f"Invalid manifest.json: {exc}"]

            entries_dict: dict[str, Any] = manifest_data.get("entries", {})

            for name in namelist:
                if not _is_safe_zip_name(name):
                    problems.append(f"Zip-slip entry path rejected: {name}")

                for pattern in FORBIDDEN_ENTRY_PATTERNS:
                    if pattern.startswith("*"):
                        if name.endswith(pattern[1:]):
                            problems.append(f"Forbidden entry pattern {pattern!r} in {name}")
                    elif pattern in name:
                        problems.append(f"Forbidden entry pattern {pattern!r} in {name}")

                if name == "manifest.json":
                    continue

                if name not in entries_dict:
                    problems.append(f"Unexpected entry not listed in manifest: {name}")
                else:
                    data = zf.read(name)
                    expected_bytes = entries_dict[name].get("bytes")
                    expected_sha = entries_dict[name].get("sha256")
                    if len(data) != expected_bytes:
                        problems.append(
                            f"Byte count mismatch for {name}: expected {expected_bytes}, got {len(data)}"
                        )
                    computed_sha = hashlib.sha256(data).hexdigest()
                    if computed_sha != expected_sha:
                        problems.append(
                            f"SHA256 mismatch for {name}: expected {expected_sha}, got {computed_sha}"
                        )

            problems.extend(
                f"Manifest entry missing from archive: {m}"
                for m in entries_dict
                if m not in namelist
            )

    except Exception as exc:
        problems.append(f"Error inspecting archive: {exc}")

    return problems


def uninstall_hooks_everywhere(repos: Mapping[str, Path]) -> dict[str, list[str]]:
    """Uninstall Gladron git hooks and restore original backups across all registered repositories."""
    results: dict[str, list[str]] = {}
    for pid, repo_path in repos.items():
        try:
            repo = GitRepo(repo_path)
            statuses = uninstall_hooks(repo)
            results[pid] = [
                f"{s.name}: installed={s.installed}, managed={s.managed}, has_backup={s.has_backup}"
                for s in statuses
            ]
        except (GladronError, OSError) as exc:
            logger.warning(
                "Failed uninstalling hooks for project %s (%s): %s",
                pid,
                exc.__class__.__name__,
                exc,
            )
            results[pid] = [f"error: {exc.__class__.__name__}: {exc}"]

    return results


def main(argv: Sequence[str] | None = None) -> int:
    """CLI driver for hygiene management subcommands."""
    parser = argparse.ArgumentParser(description="Gladron Core hygiene utilities")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # logs
    logs_p = subparsers.add_parser("logs", help="Enforce log directory size budget")
    logs_p.add_argument("--dir", type=Path, default=None, help="Logs directory path")
    logs_p.add_argument(
        "--budget-bytes",
        type=int,
        default=200_000_000,
        help="Max total log bytes",
    )
    logs_p.add_argument("--keep", type=int, default=5, help="Newest files to keep")

    # cleanup
    clean_p = subparsers.add_parser("cleanup", help="Clean up stale scratch and worktree dirs")
    clean_p.add_argument("--days", type=int, required=True, help="Age threshold in days")
    clean_p.add_argument("--root", type=Path, default=None, help="Root directory to clean")

    # export
    exp_p = subparsers.add_parser("export", help="Export project data archive")
    exp_p.add_argument("--project-id", required=True, help="Project identifier")
    exp_p.add_argument("--out", type=Path, required=True, help="Output zip file path")
    exp_p.add_argument("--brain-dir", type=Path, default=None, help="Brain directory path")
    exp_p.add_argument("--events", type=Path, default=None, help="Events JSONL path")

    # verify
    ver_p = subparsers.add_parser("verify", help="Verify project export zip integrity")
    ver_p.add_argument("zip_path", type=Path, help="Path to exported zip file")

    # uninstall-hooks
    subparsers.add_parser("uninstall-hooks", help="Uninstall git hooks from registered repos")

    args = parser.parse_args(args=list(argv) if argv is not None else None)

    try:
        load_settings()
        dirs = ensure_data_dirs(default_data_dir())

        if args.subcommand == "logs":
            logs_dir = args.dir if args.dir is not None else dirs.logs
            deleted = enforce_log_budget(
                logs_dir,
                max_total_bytes=args.budget_bytes,
                keep_newest=args.keep,
            )
            sys.stdout.write(json.dumps({"deleted": [str(p) for p in deleted]}) + "\n")
            return 0

        if args.subcommand == "cleanup":
            root_dir = args.root if args.root is not None else (dirs.root / "scratch")
            cleaned = cleanup_stale_dirs(
                root_dir,
                older_than_days=args.days,
                in_use=[],
            )
            sys.stdout.write(json.dumps({"cleaned": [str(p) for p in cleaned]}) + "\n")
            return 0

        if args.subcommand == "export":
            brain = args.brain_dir if args.brain_dir is not None else (dirs.projects / args.project_id)
            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker

            engine = create_engine(f"sqlite:///{dirs.db_path}", connect_args={"check_same_thread": False})
            session_factory = sessionmaker(bind=engine)
            report = export_project(
                session_factory,
                project_id=args.project_id,
                brain_dir=brain,
                events_jsonl=args.events,
                out_zip=args.out,
            )
            out_dict = asdict(report)
            out_dict["path"] = str(out_dict["path"])
            sys.stdout.write(json.dumps({"export": out_dict}) + "\n")
            return 0

        if args.subcommand == "verify":
            issues = verify_export(args.zip_path)
            sys.stdout.write(json.dumps({"valid": len(issues) == 0, "problems": issues}) + "\n")
            return 0

        if args.subcommand == "uninstall-hooks":
            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker

            engine = create_engine(f"sqlite:///{dirs.db_path}", connect_args={"check_same_thread": False})
            session_factory = sessionmaker(bind=engine)
            repos_map: dict[str, Path] = {}
            with session_factory() as session:
                for proj in session.query(Project).all():
                    repos_map[proj.id] = dirs.projects / proj.id / "repo"

            hook_results = uninstall_hooks_everywhere(repos_map)
            sys.stdout.write(json.dumps({"uninstall_hooks": hook_results}) + "\n")
            return 0

    except GladronError as exc:
        sys.stdout.write(json.dumps({"error": str(exc), "code": exc.code}) + "\n")
        return 2

    return 0
