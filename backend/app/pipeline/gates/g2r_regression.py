"""Gate G2R: Regression shield running tests for impacted earlier modules and milestones."""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.blast_radius import (
    compute_blast_radius,
    parse_deleted_files,
    parse_diff_hunks,
    plan_regression,
)
from app.core.enums import GateId, ModuleStatus, Severity
from app.core.errors import ValidationFailure
from app.core.redactor import get_redactor
from app.core.types import Finding, make_fingerprint
from app.db.models_core import Module, ModuleFile
from app.git.repo import GitRepo
from app.llm.contract_tests import ContractTestSet, materialize
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.gates.g0_anticheat import is_test_file
from app.pipeline.gates.g2_tests import _parse_junit_detail
from app.pipeline.globs import normalize_repo_path
from app.pipeline.report import GateOutcome


@dataclass(frozen=True, slots=True)
class ModuleTests:
    """Historical test artifacts associated with a module."""

    module_id: str
    order_index: int
    title: str
    test_files: tuple[str, ...]
    contract: ContractTestSet | None


def collect_module_tests(
    session_factory: sessionmaker[Session] | Callable[[], Session],
    project_id: str,
    *,
    exclude_module_id: str,
    contract_loader: Callable[[int], ContractTestSet | None],
) -> list[ModuleTests]:
    """Retrieve test files and contract tests for all PASSED and DIRTY modules of the project."""
    with session_factory() as session:
        stmt = (
            select(Module)
            .where(
                Module.project_id == project_id,
                Module.status.in_((ModuleStatus.PASSED, ModuleStatus.DIRTY)),
                Module.id != exclude_module_id,
            )
            .order_by(Module.order_index.asc())
        )
        modules = session.scalars(stmt).all()
        if not modules:
            return []

        mod_ids = [m.id for m in modules]
        file_stmt = (
            select(ModuleFile)
            .where(ModuleFile.module_id.in_(mod_ids))
            .order_by(ModuleFile.path.asc())
        )
        all_files = session.scalars(file_stmt).all()
        files_by_module: dict[str, list[str]] = {}
        for f in all_files:
            files_by_module.setdefault(f.module_id, []).append(f.path)

        result: list[ModuleTests] = []
        for m in modules:
            mod_files = files_by_module.get(m.id, [])
            valid_test_files: list[str] = []
            for path in mod_files:
                norm = normalize_repo_path(path)
                if is_test_file(norm) and not norm.startswith("tests/contract/"):
                    valid_test_files.append(norm)

            contract = contract_loader(m.order_index)
            result.append(
                ModuleTests(
                    module_id=m.id,
                    order_index=m.order_index,
                    title=m.title,
                    test_files=tuple(sorted(valid_test_files)),
                    contract=contract,
                )
            )
        return result


def cache_key(
    module: ModuleTests,
    blob_shas: Mapping[str, str],
    changed_blob_shas: Mapping[str, str],
) -> str:
    """Compute deterministic SHA-256 cache key for regression testing of a module."""
    hasher = hashlib.sha256()
    hasher.update(module.module_id.encode())
    for path in sorted(module.test_files):
        sha = blob_shas.get(path, "")
        hasher.update(f"{path}:{sha}\n".encode())
    for path, sha in sorted(changed_blob_shas.items()):
        hasher.update(f"{path}:{sha}\n".encode())
    return hasher.hexdigest()


class RegressionCache:
    """Bounded, atomic file-backed persistent cache for regression test outcomes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._entries: dict[str, bool] = self._read_cache()

    def _read_cache(self) -> dict[str, bool]:
        if not self.path.is_file():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                return {}
            return {str(k): bool(v) for k, v in data.items()}
        except Exception:
            return {}

    def get(self, key: str) -> bool | None:
        self._entries = self._read_cache()
        return self._entries.get(key)

    def put(self, key: str, passed: bool) -> None:
        self._entries = self._read_cache()
        if key in self._entries:
            del self._entries[key]
        self._entries[key] = bool(passed)
        while len(self._entries) > 5000:
            oldest = next(iter(self._entries))
            del self._entries[oldest]
        self._write_cache()

    def _write_cache(self) -> None:
        with contextlib.suppress(Exception):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".tmp.{time.time_ns()}")
            tmp.write_text(json.dumps(self._entries), encoding="utf-8")
            tmp.replace(self.path)


def _collect_blob_shas(
    git: GitRepo,
    head_sha: str,
    base_ref: str,
    worktree: Path,
    test_files: Sequence[str],
) -> tuple[dict[str, str], dict[str, str]]:
    blob_shas: dict[str, str] = {}
    with contextlib.suppress(Exception):
        res = git.run("ls-tree", "-r", head_sha)
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(maxsplit=3)
            if len(parts) >= 4 and parts[1] == "blob":
                blob_shas[parts[3].strip().replace("\\", "/")] = parts[2]

    for tf in test_files:
        norm = tf.replace("\\", "/")
        if norm not in blob_shas:
            p = worktree / norm
            if p.is_file():
                try:
                    blob_shas[norm] = hashlib.sha256(p.read_bytes()).hexdigest()
                except Exception:
                    blob_shas[norm] = ""
            else:
                blob_shas[norm] = ""

    changed_blob_shas: dict[str, str] = {}
    try:
        changed_paths = git.changed_files(base_ref, head_sha)
    except Exception:
        changed_paths = []

    for cp in changed_paths:
        norm = cp.replace("\\", "/")
        if norm in blob_shas:
            changed_blob_shas[norm] = blob_shas[norm]
        else:
            p = worktree / norm
            if p.is_file():
                try:
                    h = hashlib.sha256(p.read_bytes()).hexdigest()
                    blob_shas[norm] = h
                    changed_blob_shas[norm] = h
                except Exception:
                    changed_blob_shas[norm] = ""
            else:
                changed_blob_shas[norm] = ""

    return blob_shas, changed_blob_shas


class RegressionGate(Gate):
    """G2R Gate: Regression shield running tests for impacted earlier modules and milestones."""

    __test__ = False

    id: GateId = GateId.G2R
    required: bool = True

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        contract_loader: Callable[[int], ContractTestSet | None],
        cache: RegressionCache | None = None,
        milestone_every: int = 5,
        max_depth: int = 3,
    ) -> None:
        self.session_factory = session_factory
        self.contract_loader = contract_loader
        self.cache = cache
        self.milestone_every = milestone_every
        self.max_depth = max_depth

    def run(self, ctx: GateContext) -> GateOutcome:
        start_time = time.perf_counter()

        modules = collect_module_tests(
            self.session_factory,
            ctx.project_id,
            exclude_module_id=ctx.module.id,
            contract_loader=self.contract_loader,
        )
        if not modules:
            duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
            return GateOutcome.from_findings(
                GateId.G2R,
                [],
                duration_ms=duration_ms,
                data={"skipped": "no prior modules"},
            )

        diff_text = ctx.git.diff_text(ctx.base_ref, ctx.head_sha, unified=0)
        hunks = parse_diff_hunks(diff_text)
        deleted_files = parse_deleted_files(diff_text)

        radius = compute_blast_radius(
            graph=ctx.graph,
            hunks=hunks,
            deleted_files=deleted_files,
            file_to_module=ctx.file_to_module,
            current_module_id=ctx.module.id,
            depth=self.max_depth,
            stale=(ctx.graph is None),
        )

        milestone = (ctx.module.order_index % self.milestone_every == 0)
        all_prior_ids = [m.module_id for m in modules]
        plan = plan_regression(radius, passed_module_ids=all_prior_ids, milestone=milestone)

        findings: list[Finding] = []
        output_chunks: list[str] = []

        if radius.low_confidence:
            reason_str = "; ".join(radius.reasons) if radius.reasons else "low confidence code graph"
            findings.append(
                Finding(
                    gate=GateId.G2R,
                    severity=Severity.MEDIUM,
                    rule_id="G2R_WIDE_RADIUS",
                    file=None,
                    line=None,
                    message=f"Wide regression radius triggered: {reason_str}",
                    evidence=reason_str,
                    fingerprint=make_fingerprint(
                        GateId.G2R, "G2R_WIDE_RADIUS", None, reason_str
                    ),
                )
            )

        all_test_files: list[str] = []
        for m in modules:
            all_test_files.extend(m.test_files)
        blob_shas, changed_blob_shas = _collect_blob_shas(
            ctx.git,
            ctx.head_sha,
            ctx.base_ref,
            ctx.worktree,
            all_test_files,
        )

        cache = self.cache or RegressionCache(
            ctx.worktree / ".gladron" / "cache" / "regression.json"
        )
        cache_hits = 0
        failed_modules: list[str] = []
        restored_modules: list[str] = []
        modules_by_id = {m.module_id: m for m in modules}

        tmp_dir = ctx.worktree / ".gladron" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        ordered_modules_to_run = sorted(
            [modules_by_id[mid] for mid in plan.modules_to_run if mid in modules_by_id],
            key=lambda m: m.order_index,
        )

        try:
            for mod in ordered_modules_to_run:
                ckey = cache_key(mod, blob_shas, changed_blob_shas)
                cached = cache.get(ckey)
                if cached is True:
                    cache_hits += 1
                    restored_modules.append(mod.module_id)
                    continue

                contract_dir = ctx.worktree / "tests" / "contract"
                if contract_dir.is_dir():
                    shutil.rmtree(contract_dir, ignore_errors=True)

                if mod.contract is not None:
                    materialize(mod.contract, ctx.worktree)

                test_targets: list[str] = [
                    f for f in mod.test_files if (ctx.worktree / f).is_file()
                ]
                if mod.contract is not None and (ctx.worktree / "tests" / "contract").is_dir():
                    test_targets.append("tests/contract")

                if not test_targets:
                    cache.put(ckey, True)
                    restored_modules.append(mod.module_id)
                    continue

                if not ctx.stack.test_cmds:
                    msg = (
                        f"No test commands configured to test module "
                        f"{mod.order_index}: {mod.title}"
                    )
                    findings.append(
                        Finding(
                            gate=GateId.G2R,
                            severity=Severity.HIGH,
                            rule_id="G2R_RUNNER_ERROR",
                            file=None,
                            line=None,
                            message=msg,
                            evidence=msg,
                            fingerprint=make_fingerprint(
                                GateId.G2R, "G2R_RUNNER_ERROR", None, msg
                            ),
                        )
                    )
                    failed_modules.append(mod.module_id)
                    cache.put(ckey, False)
                    continue

                timeout_s = getattr(ctx.settings, "verify_timeout_seconds", 180.0)
                module_passed = True

                for raw_cmd in ctx.stack.test_cmds:
                    junit_path = tmp_dir / f"junit_g2r_{mod.order_index}_{time.time_ns()}.xml"
                    cmd = [arg.replace("{junit}", str(junit_path)) for arg in raw_cmd] + test_targets

                    try:
                        res = ctx.run(cmd, cwd=ctx.worktree, timeout_s=timeout_s)
                    except Exception as run_exc:
                        msg = f"Failed executing test command for module {mod.order_index}: {run_exc}"
                        findings.append(
                            Finding(
                                gate=GateId.G2R,
                                severity=Severity.HIGH,
                                rule_id="G2R_RUNNER_ERROR",
                                file=None,
                                line=None,
                                message=msg,
                                evidence=str(run_exc)[:300],
                                fingerprint=make_fingerprint(
                                    GateId.G2R, "G2R_RUNNER_ERROR", None, msg
                                ),
                            )
                        )
                        module_passed = False
                        break

                    combined_output = (res.stdout + "\n" + res.stderr).strip()
                    if combined_output:
                        output_chunks.append(combined_output[-1000:])

                    if res.timed_out:
                        msg = (
                            f"Regression tests timed out after {timeout_s}s for module "
                            f"{mod.order_index}: {mod.title}"
                        )
                        findings.append(
                            Finding(
                                gate=GateId.G2R,
                                severity=Severity.HIGH,
                                rule_id="G2R_RUNNER_ERROR",
                                file=None,
                                line=None,
                                message=msg,
                                evidence=get_redactor().redact(combined_output)[-300:],
                                fingerprint=make_fingerprint(
                                    GateId.G2R, "G2R_RUNNER_ERROR", None, msg
                                ),
                            )
                        )
                        module_passed = False
                        break

                    if junit_path.is_file():
                        try:
                            junit_text = junit_path.read_text(encoding="utf-8")
                            failures, _tot, _skp, _ = _parse_junit_detail(junit_text)
                            if failures:
                                module_passed = False
                                for tf in failures:
                                    f_msg = (
                                        f"You broke module {mod.order_index}: {mod.title} — "
                                        f"test {tf.nodeid} fails. Preserve backward compatibility."
                                    )
                                    ev = tf.message[:300] if tf.message else ""
                                    findings.append(
                                        Finding(
                                            gate=GateId.G2R,
                                            severity=Severity.HIGH,
                                            rule_id="G2R_REGRESSION",
                                            file=tf.file,
                                            line=tf.line,
                                            message=f_msg,
                                            evidence=ev,
                                            fingerprint=make_fingerprint(
                                                GateId.G2R, "G2R_REGRESSION", tf.file, tf.nodeid
                                            ),
                                        )
                                    )
                            elif res.returncode != 0:
                                clean_tail = get_redactor().redact(combined_output)[-300:]
                                msg = (
                                    f"Regression test runner failed for module "
                                    f"{mod.order_index}: {mod.title} (exit code {res.returncode})"
                                )
                                findings.append(
                                    Finding(
                                        gate=GateId.G2R,
                                        severity=Severity.HIGH,
                                        rule_id="G2R_RUNNER_ERROR",
                                        file=None,
                                        line=None,
                                        message=msg,
                                        evidence=clean_tail,
                                        fingerprint=make_fingerprint(
                                            GateId.G2R, "G2R_RUNNER_ERROR", None, msg
                                        ),
                                    )
                                )
                                module_passed = False
                        except ValidationFailure as val_err:
                            msg = f"Failed to parse JUnit XML for module {mod.order_index}: {val_err}"
                            findings.append(
                                Finding(
                                    gate=GateId.G2R,
                                    severity=Severity.HIGH,
                                    rule_id="G2R_RUNNER_ERROR",
                                    file=None,
                                    line=None,
                                    message=msg,
                                    evidence=str(val_err)[:300],
                                    fingerprint=make_fingerprint(
                                        GateId.G2R, "G2R_RUNNER_ERROR", None, msg
                                    ),
                                )
                            )
                            module_passed = False
                    elif res.returncode != 0:
                        clean_tail = get_redactor().redact(combined_output)[-300:]
                        msg = (
                            f"Regression test runner failed for module "
                            f"{mod.order_index}: {mod.title} (exit code {res.returncode})"
                        )
                        findings.append(
                            Finding(
                                gate=GateId.G2R,
                                severity=Severity.HIGH,
                                rule_id="G2R_RUNNER_ERROR",
                                file=None,
                                line=None,
                                message=msg,
                                evidence=clean_tail,
                                fingerprint=make_fingerprint(
                                    GateId.G2R, "G2R_RUNNER_ERROR", None, msg
                                ),
                            )
                        )
                        module_passed = False

                    if not module_passed:
                        break

                if module_passed:
                    restored_modules.append(mod.module_id)
                    cache.put(ckey, True)
                else:
                    failed_modules.append(mod.module_id)
                    cache.put(ckey, False)

        finally:
            contract_dir = ctx.worktree / "tests" / "contract"
            if contract_dir.is_dir():
                shutil.rmtree(contract_dir, ignore_errors=True)
            if ctx.contract_tests is not None:
                materialize(ctx.contract_tests, ctx.worktree)

        duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
        output_excerpt = "\n---\n".join(output_chunks)[:8000]

        data: dict[str, Any] = {
            "run_all_prior": plan.run_all_prior,
            "reasons": list(plan.reasons),
            "dirty_modules": list(plan.dirty_modules),
            "restored_modules": sorted(set(restored_modules)),
            "failed_modules": sorted(set(failed_modules)),
            "cache_hits": cache_hits,
        }

        return GateOutcome.from_findings(
            GateId.G2R,
            findings,
            duration_ms=duration_ms,
            output_excerpt=output_excerpt,
            data=data,
        )
