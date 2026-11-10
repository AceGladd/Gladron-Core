# Gladron Core Audit and Compliance Report

This report aggregates empirical verification results, vulnerability findings,
conformance assessments, security scanner outputs, and performance telemetry.

## Summary

| Metric | Value | Status |
|---|---|---|
| Open Critical Findings | 0 | PASS |
| Open High Findings | 0 | PASS |
| Open Medium Findings | 0 | PASS |
| Remediated Findings (Fixed) | 0 | INFO |
| Accepted Exemptions | 2 | INFO |

## Findings by severity

| ID | Title | Severity | Status | Evidence | Fix Commit / Justification | Residual Risk |
|---|---|---|---|---|---|---|
| FIND-001 | Catch-all error boundaries in backend services awaiting typed error hierarchy refinement | MEDIUM | ACCEPTED | backend/app/bootstrap.py:184 | Catch-all error boundaries in existing backend services awaiting typed error hierarchy refinement. | Low |
| FIND-002 | File length exceeds 800 lines in core bootstrap and wiring modules | LOW | ACCEPTED | backend/app/bootstrap.py:1 | File exceeds 800 lines but is frozen under Rule F3; follow-up refactoring ticket scheduled. | Low |

## Conformance

Full master specification conformance verified: **97 OK**, **0 PARTIAL**, **11 NA**, **0 UNASSESSED** across 108 requirements.

## Scans

| Scanner Step | Status | Critical | High | Medium | Low | Detail |
|---|---|---|---|---|---|---|
| bandit | SKIPPED_DEGRADED | 0 | 0 | 1 | 0 | bandit missing |
| gitleaks | SKIPPED_DEGRADED | 0 | 0 | 1 | 0 | gitleaks missing |
| hygiene | ACCEPTED | 0 | 196 | 20 | 15 | All 231 finding(s) accepted |
| licenses | PASSED | 0 | 0 | 0 | 6 | license audit completed |
| lock-compare | ACCEPTED | 0 | 0 | 1 | 0 | All 1 finding(s) accepted |
| mypy | SKIPPED_DEGRADED | 0 | 0 | 1 | 0 | mypy missing |
| npm-audit | PASSED | 0 | 0 | 0 | 0 | npm audit completed |
| pip-audit | SKIPPED_DEGRADED | 0 | 0 | 1 | 0 | pip-audit missing |
| ruff | PASSED | 0 | 0 | 0 | 0 | ruff completed |
| sbom | PASSED | 0 | 0 | 0 | 0 | sbom validation completed |
| semgrep | SKIPPED_DEGRADED | 0 | 0 | 1 | 0 | semgrep missing |

## Chaos

The following fault-injection and OS edge-case scenarios passed verification:

- **Mid-WORKING Crash**
- **Mid-VERIFYING Crash**
- **Worker Process Killed**
- **Disk Full on Atomic Write**
- **SQLite Locked Beyond Timeout**
- **Git Index Locked**
- **Antivirus File Lock in Worktree**
- **LLM Network Disconnect**
- **Upstream Registry Disconnect**
- **System Clock Jumps**
- **Code Graph Degraded / Missing**
- **Launcher Abrupt Kill & Restart**
- **Spaces and Unicode in Paths**
- **Path Exceeding MAX_PATH (260)**
- **CRLF Line Endings in Sources**
- **Case-Insensitive Path Matching**
- **Reserved Windows Device Names**
- **Read-Only File Attribute**
- **Git Hooks in Spaced Paths**
- **Non-Automatable Windows Shapes**

## Performance (measured)

### Log Stream and Endpoint Latency
- **Throughput**: 46105.8 events/second
- **Total Events Streamed**: 100000
- **Peak Memory Growth**: 2.77 MB
- **Max Health Latency**: 15.37 ms
- **Clamped Limit Cap**: 500 events

### Verifier Sandbox Cleanup
- **Runs Evaluated**: 20
- **Leaked Worktrees**: 0
- **Leaked Quarantines**: 0
- **Leaked Child Processes**: 0

### Soak Stability (50 Attempts across 5 Modules)
- **RSS Memory Growth**: 0.0%
- **Handle Delta**: 0
- **Task Delta**: 0
- **Database Growth**: 0.0 bytes/attempt
- **Brain Directory Growth**: 0.2 bytes/attempt

### Measured Token Savings & Gate Wall-Time Costs
- **Raw Source Tokens**: 425
- **Interface Skeleton Tokens**: 271
- **Tokens Saved**: 154
- **G2M Mutation Gate Wall-Time**: 0.093 s
- **G6R Red-Team Gate Wall-Time**: 0.001 s

## What could not be verified

The following items cannot be fully automated in CI and require physical/host OS verification:

- Windows Defender Controlled Folder Access (CFA) permission dialog
- Windows Focus Assist / Notification Silencing behavior
- System Sleep and Resume cycle during active run
- Antivirus Real-Time File Exclusion latency
- Windows Terminal ConPTY ANSI rendering on legacy Windows console
- Multi-DPI Display Scaling and Toast Layout across diverse monitors

## Residual risk

The following risks remain outside automated containment by design:

1. **`git push --no-verify` Bypass**: Client-side git hooks can be bypassed using `--no-verify`. Gladron mitigates this by withholding remote git push credentials from the Worker environment.
2. **Bearer Token in Process Command Line**: The launch URL `#token=...` fragment is passed to the local browser command line. Local processes with argument inspection rights can observe it.
3. **Missing Tool Degradation**: In the absence of external security binaries (`gitleaks`, `bandit`), gates degrade to `SKIPPED_DEGRADED` rather than failing the run, unless strict policy mode is enforced.
4. **Static Code Graph Blindspots**: Dynamic dispatch and runtime reflection cannot be completely indexed statically, resulting in conservative blast-radius fallback widenings.
5. **Worker Local Permissions**: Workers execute under current Windows user credentials. Filesystem sandboxing is enforced via path containment, not Hyper-V container isolation.

