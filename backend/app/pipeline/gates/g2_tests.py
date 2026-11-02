"""Automated test verification, contract testing, and flaky test mitigation gate (G2)."""

from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET  # nosec B405
from dataclasses import dataclass
from typing import Any

from app.core.enums import GateId, Severity
from app.core.errors import ValidationFailure
from app.core.redactor import get_redactor
from app.core.types import Finding, make_fingerprint
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.report import GateOutcome


@dataclass(frozen=True, slots=True)
class TestFailure:
    """Individual test assertion or error failure."""

    nodeid: str
    file: str | None
    line: int | None
    message: str


def _parse_junit_detail(
    xml_text: str,
) -> tuple[list[TestFailure], int, int, set[str]]:
    upper = xml_text.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ValidationFailure("XML contains disallowed DOCTYPE or ENTITY declaration")

    try:
        root = ET.fromstring(xml_text)  # noqa: S314  # nosec B314,B405
    except Exception as exc:
        raise ValidationFailure(f"Failed to parse JUnit XML: {exc}") from exc

    failures: list[TestFailure] = []
    passed_nodeids: set[str] = set()
    testcases = root.findall(".//testcase")
    total_tests = len(testcases)

    root_tests = root.attrib.get("tests")
    if root_tests is not None and root_tests.isdigit():
        total_tests = int(root_tests)

    skipped_count = 0
    root_skipped = root.attrib.get("skipped")
    if root_skipped is not None and root_skipped.isdigit():
        skipped_count = int(root_skipped)

    for tc in testcases:
        skipped_elem = tc.find("skipped")
        if skipped_elem is not None and root_skipped is None:
            skipped_count += 1

        fail_elem = tc.find("failure")
        err_elem = tc.find("error")
        problem = fail_elem if fail_elem is not None else err_elem

        classname = tc.attrib.get("classname", "")
        name = tc.attrib.get("name", "")
        file_attr = tc.attrib.get("file")
        line_attr = tc.attrib.get("line")

        if not file_attr and classname:
            file_attr = classname.replace(".", "/") + ".py"

        line_num: int | None = None
        if line_attr and line_attr.isdigit():
            line_num = int(line_attr)

        nodeid = (
            f"{file_attr}::{name}"
            if file_attr
            else (f"{classname}::{name}" if classname else name)
        )

        if problem is not None:
            msg = problem.attrib.get("message") or (problem.text or "").strip()
            if not msg:
                msg = "Test failed"

            problem_text = problem.text or ""
            if line_num is None and problem_text:
                m = re.search(r":(\d+):\s+[A-Za-z0-9_]+Error|line\s+(\d+)", problem_text)
                if m:
                    raw_line = m.group(1) or m.group(2)
                    if raw_line and raw_line.isdigit():
                        line_num = int(raw_line)

            failures.append(
                TestFailure(
                    nodeid=nodeid,
                    file=file_attr,
                    line=line_num,
                    message=msg[:300],
                )
            )
        elif skipped_elem is None:
            passed_nodeids.add(nodeid)

    return failures, total_tests, skipped_count, passed_nodeids


def parse_junit(xml_text: str) -> tuple[list[TestFailure], int, int]:
    """Safely parse JUnit XML without entity expansion, extracting test failures and counts."""
    failures, total, skipped, _ = _parse_junit_detail(xml_text)
    return failures, total, skipped


def parse_vitest_json(text: str) -> tuple[list[TestFailure], int, int]:
    """Parse vitest/jest JSON reporter output. UNVERIFIED shape: testResults[].assertionResults[]."""
    try:
        data = json.loads(text)
    except Exception as exc:
        raise ValidationFailure(f"Failed to parse vitest JSON: {exc}") from exc

    failures: list[TestFailure] = []
    total_tests = 0
    skipped_count = 0

    test_results = data.get("testResults", [])
    if isinstance(test_results, list):
        for tr in test_results:
            file_name = tr.get("name")
            assertion_results = tr.get("assertionResults", [])
            if isinstance(assertion_results, list):
                for ar in assertion_results:
                    total_tests += 1
                    status = ar.get("status")
                    title = ar.get("title") or ar.get("fullName") or "unknown"
                    if status == "failed":
                        msgs = ar.get("failureMessages", [])
                        msg = msgs[0] if msgs else "Test assertion failed"
                        nodeid = f"{file_name}::{title}" if file_name else title
                        loc = ar.get("location")
                        line_num = loc.get("line") if isinstance(loc, dict) else None
                        failures.append(
                            TestFailure(
                                nodeid=nodeid,
                                file=file_name,
                                line=line_num,
                                message=str(msg)[:300],
                            )
                        )
                    elif status in ("skipped", "pending", "todo"):
                        skipped_count += 1

    return failures, total_tests, skipped_count


class TestsGate(Gate):
    """G2 Gate: runs project test suite, verifies contract tests, and flags flaky failures."""

    __test__ = False

    id: GateId = GateId.G2
    required: bool = True

    def run(self, ctx: GateContext) -> GateOutcome:
        start_time = time.perf_counter()
        findings: list[Finding] = []
        output_chunks: list[str] = []

        # (1) Contract tests assertion
        if ctx.contract_tests is not None:
            contract_dir = ctx.worktree / "tests" / "contract"
            if not contract_dir.is_dir():
                msg = "Contract tests declared but tests/contract directory is missing"
                findings.append(
                    Finding(
                        gate=GateId.G2,
                        severity=Severity.HIGH,
                        rule_id="G2_CONTRACT_MISSING",
                        file="tests/contract",
                        line=None,
                        message=msg,
                        evidence="Directory tests/contract does not exist",
                        fingerprint=make_fingerprint(
                            GateId.G2, "G2_CONTRACT_MISSING", "tests/contract", msg
                        ),
                    )
                )

        tmp_dir = ctx.worktree / ".gladron" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        proj_failures: list[TestFailure] = []
        contract_failures: list[TestFailure] = []
        proj_total = 0
        proj_skipped = 0
        contract_total = 0
        contract_skipped = 0

        # (2) Run project tests
        if ctx.stack.test_cmds:
            for raw_cmd in ctx.stack.test_cmds:
                junit_path = tmp_dir / f"junit_proj_{time.time_ns()}.xml"
                cmd = [arg.replace("{junit}", str(junit_path)) for arg in raw_cmd]
                res = ctx.run(cmd, cwd=ctx.worktree)
                output = (res.stdout + "\n" + res.stderr).strip()
                if output:
                    output_chunks.append(output[-1000:])

                if junit_path.is_file():
                    try:
                        fails, tot, skp, _ = _parse_junit_detail(
                            junit_path.read_text(encoding="utf-8")
                        )
                        proj_failures.extend(fails)
                        proj_total += tot
                        proj_skipped += skp
                    except ValidationFailure as exc:
                        findings.append(
                            Finding(
                                gate=GateId.G2,
                                severity=Severity.HIGH,
                                rule_id="G2_RUNNER_ERROR",
                                file=None,
                                line=None,
                                message=f"Failed parsing project test JUnit XML: {exc}",
                                evidence=output[-500:],
                                fingerprint=make_fingerprint(
                                    GateId.G2, "G2_RUNNER_ERROR", None, str(exc)
                                ),
                            )
                        )
                elif res.returncode != 0:
                    clean_tail = get_redactor().redact(output)[-500:]
                    msg = f"Project test runner failed with exit code {res.returncode}"
                    findings.append(
                        Finding(
                            gate=GateId.G2,
                            severity=Severity.HIGH,
                            rule_id="G2_RUNNER_ERROR",
                            file=None,
                            line=None,
                            message=msg,
                            evidence=clean_tail,
                            fingerprint=make_fingerprint(GateId.G2, "G2_RUNNER_ERROR", None, msg),
                        )
                    )

        # Run contract tests separately
        if ctx.stack.contract_test_cmds and (ctx.worktree / "tests" / "contract").is_dir():
            for raw_cmd in ctx.stack.contract_test_cmds:
                junit_path = tmp_dir / f"junit_contract_{time.time_ns()}.xml"
                cmd = [arg.replace("{junit}", str(junit_path)) for arg in raw_cmd]
                res = ctx.run(cmd, cwd=ctx.worktree)
                output = (res.stdout + "\n" + res.stderr).strip()
                if output:
                    output_chunks.append(output[-1000:])

                if junit_path.is_file():
                    try:
                        fails, tot, skp, _ = _parse_junit_detail(
                            junit_path.read_text(encoding="utf-8")
                        )
                        contract_failures.extend(fails)
                        contract_total += tot
                        contract_skipped += skp
                    except ValidationFailure as exc:
                        findings.append(
                            Finding(
                                gate=GateId.G2,
                                severity=Severity.HIGH,
                                rule_id="G2_RUNNER_ERROR",
                                file=None,
                                line=None,
                                message=f"Failed parsing contract test JUnit XML: {exc}",
                                evidence=output[-500:],
                                fingerprint=make_fingerprint(
                                    GateId.G2, "G2_RUNNER_ERROR", None, str(exc)
                                ),
                            )
                        )
                elif res.returncode != 0:
                    clean_tail = get_redactor().redact(output)[-500:]
                    msg = f"Contract test runner failed with exit code {res.returncode}"
                    findings.append(
                        Finding(
                            gate=GateId.G2,
                            severity=Severity.HIGH,
                            rule_id="G2_RUNNER_ERROR",
                            file=None,
                            line=None,
                            message=msg,
                            evidence=clean_tail,
                            fingerprint=make_fingerprint(GateId.G2, "G2_RUNNER_ERROR", None, msg),
                        )
                    )

        # (4) Flaky test detection: re-run failed node ids once
        all_failed_items = [
            (f, False) for f in proj_failures
        ] + [
            (f, True) for f in contract_failures
        ]
        flaky_nodeids: list[str] = []
        confirmed_failures: list[tuple[TestFailure, bool]] = []

        if all_failed_items and ctx.stack.python is not None:
            rerun_batch = all_failed_items[:20]
            untested_batch = all_failed_items[20:]
            nodeids_to_rerun = [f.nodeid for f, _ in rerun_batch]

            rerun_junit = tmp_dir / f"junit_rerun_{time.time_ns()}.xml"
            rerun_cmd = [
                str(ctx.stack.python),
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                f"--junitxml={rerun_junit}",
                *nodeids_to_rerun,
            ]
            res_rerun = ctx.run(rerun_cmd, cwd=ctx.worktree)
            output_rerun = (res_rerun.stdout + "\n" + res_rerun.stderr).strip()
            if output_rerun:
                output_chunks.append(output_rerun[-1000:])

            if rerun_junit.is_file():
                _, _, _, rerun_passed = _parse_junit_detail(
                    rerun_junit.read_text(encoding="utf-8")
                )

                for tf, is_contract in rerun_batch:
                    if tf.nodeid in rerun_passed:
                        # Passed on re-run: FLAKY ADVISORY
                        flaky_nodeids.append(tf.nodeid)
                        findings.append(
                            Finding(
                                gate=GateId.G2,
                                severity=Severity.MEDIUM,
                                rule_id="G2_FLAKY_TEST",
                                file=tf.file,
                                line=tf.line,
                                message=f"Flaky test passed on re-run: {tf.nodeid}",
                                evidence=tf.nodeid,
                                fingerprint=make_fingerprint(
                                    GateId.G2, "G2_FLAKY_TEST", tf.file, tf.nodeid
                                ),
                            )
                        )
                    else:
                        confirmed_failures.append((tf, is_contract))
            else:
                confirmed_failures.extend(rerun_batch)

            confirmed_failures.extend(untested_batch)
        else:
            confirmed_failures.extend(all_failed_items)

        # (3) Add confirmed test failure findings
        for tf, is_contract in confirmed_failures:
            rule_id = "G2_CONTRACT_FAILED" if is_contract else "G2_TEST_FAILED"
            msg = tf.message[:300]
            findings.append(
                Finding(
                    gate=GateId.G2,
                    severity=Severity.HIGH,
                    rule_id=rule_id,
                    file=tf.file,
                    line=tf.line,
                    message=msg,
                    evidence=tf.nodeid,
                    fingerprint=make_fingerprint(
                        GateId.G2, rule_id, tf.file, f"{tf.nodeid}:{msg}"
                    ),
                )
            )

        # (6) Zero tests collected check
        total_collected = proj_total + contract_total
        if total_collected == 0 and len(ctx.module.acceptance_criteria) > 0:
            msg = "Zero tests collected while acceptance criteria are declared"
            findings.append(
                Finding(
                    gate=GateId.G2,
                    severity=Severity.HIGH,
                    rule_id="G2_NO_TESTS",
                    file=None,
                    line=None,
                    message=msg,
                    evidence="total_tests=0",
                    fingerprint=make_fingerprint(GateId.G2, "G2_NO_TESTS", None, msg),
                )
            )

        # (7) Skipped test finding
        total_skipped = proj_skipped + contract_skipped
        if total_skipped > 0:
            msg = f"{total_skipped} tests were skipped"
            findings.append(
                Finding(
                    gate=GateId.G2,
                    severity=Severity.MEDIUM,
                    rule_id="G2_TESTS_SKIPPED",
                    file=None,
                    line=None,
                    message=msg,
                    evidence=f"skipped={total_skipped}",
                    fingerprint=make_fingerprint(GateId.G2, "G2_TESTS_SKIPPED", None, msg),
                )
            )

        duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
        output_excerpt = "\n---\n".join(output_chunks)[:8000]

        data: dict[str, Any] = {
            "total": total_collected,
            "failed": len(confirmed_failures),
            "skipped": total_skipped,
            "flaky": flaky_nodeids,
        }

        return GateOutcome.from_findings(
            GateId.G2,
            findings,
            duration_ms=duration_ms,
            output_excerpt=output_excerpt,
            data=data,
        )
