# Gladron Core Security Model

Gladron Core treats safety as a foundational architectural invariant. All automation operates under a local-first threat model where external inputs, LLM responses, and worker code modifications are considered untrusted.

## Threat Matrix (T1–T14)

| Threat | Controls | Where implemented | Test |
| --- | --- | --- | --- |
| **T1 Prompt injection** (diffs, logs, web pages, comments, research pages, graph content) | Deterministic gates are authoritative; LLM roles are advisory and tool-less; untrusted text fenced as data; structured output only; evidence verified by code. | `backend/app/llm/prompts.py`, `backend/app/pipeline/verifier.py` | `tests/security/test_input_attacks.py` |
| **T2 Reward hacking** | Gate G0 anti-cheat, contract tests re-materialized at verify time, protected paths enforcement, baseline test count tracking, stub detection, mutation check, red-team tests. | `backend/app/pipeline/gates/g0_anticheat.py`, `backend/app/pipeline/stubs.py` | `tests/security/test_worker_attacks.py` |
| **T3 Secret leakage** | Windows Credential Manager via `keyring`, fail-closed access; write-only keys in UI; environment allowlists; systematic regex/entropy redaction in logs/events; gitleaks gate; staged-file guard; Worker denied push credentials. | `backend/app/core/security.py`, `backend/app/core/redactor.py`, `backend/app/pipeline/gates/g4_secrets.py` | `tests/security/test_web_attacks.py` |
| **T4 Local web attacks** | Bind strictly to `127.0.0.1`; per-launch random bearer token; strict `Origin` and `Host` header validation; strict CORS; single-use WebSocket tickets; HMAC-SHA256 webhook signatures; size caps; rate limits. | `backend/app/core/auth.py`, `backend/app/core/middleware.py`, `backend/app/main.py` | `tests/security/test_web_attacks.py` |
| **T5 Memory poisoning** | Rules synthesized only from user input or approved proposals; redaction filter; rule caps (maximum 100); provenance tracking in markdown front-matter. | `backend/app/memory/rules.py`, `backend/app/memory/proposals.py` | `tests/security/test_data_attacks.py` |
| **T6 Supply chain attacks** | Hash-locked dependencies, `npm ci --ignore-scripts`, release-age cooldown, Dependency Profiles, quarantine installation (binary wheels only, no install scripts), SCA gate, typosquat detection, GitHub actions pinned by commit SHA, SBOM gate. | `backend/app/techintel/flow.py`, `backend/app/techintel/quarantine.py`, `backend/app/pipeline/gates/g5_sca.py` | `tests/security/test_supply_chain.py` |
| **T7 Runaway cost/loops** | 5-attempt circuit breaker per module, token and financial budgets per project/day, timeout enforcement, worker stall detection, automatic quota pause. | `backend/app/core/orchestrator.py`, `backend/app/core/state_machine.py`, `backend/app/pipeline/verifier.py` | `tests/audit/test_fsm_and_races.py` |
| **T8 Destructive Worker actions** | Per-module isolated git branches (`gladron/mod-{n}`), checkpoint tags, pre-push hook push guard, protected path rejection, throwaway worktree isolation. | `backend/app/git/hooks.py`, `backend/app/git/worktree.py`, `backend/app/core/git_guard.py` | `tests/security/test_worker_attacks.py` |
| **T9 Path traversal / command injection** | `resolve_within()` path sandboxing, argument-list subprocess invocation without `shell=True`, strict regex validation on identifiers and filenames. | `backend/app/core/paths.py`, `backend/app/core/safe_exec.py` | `tests/security/test_input_attacks.py` |
| **T10 SSRF via custom endpoints / research fetcher** | HTTP/HTTPS only, domain allowlists, canonical loopback validation, explicit user confirmation dialogs for non-loopback endpoints, no redirection across hosts. | `backend/app/llm/factory.py`, `backend/app/techintel/research.py` | `tests/security/test_data_attacks.py` |
| **T11 History tampering** | Cryptographic SHA-256 hash-chained event log (`events/*.jsonl`), verified at startup and by `gladron doctor`. | `backend/app/core/event_log.py`, `backend/app/doctor/checks_core.py` | `tests/security/test_data_attacks.py` |
| **T12 Code Map poisoning / tool supply chain** | Trusted vs Worker map separation, strict `schema_version` allowlisting, hash-verified pinned tool environment, lookalike package checks, tool forbidden from installing git hooks or mutating agent profiles, query log disabled. | `backend/app/codemap/graphify_provider.py`, `backend/app/codemap/graphify_install.py` | `tests/audit/test_chaos.py` |
| **T13 Hallucinated facts about the world** | Versions and APIs sourced strictly from `tech-lock.json` and live registries; mandatory `UNVERIFIED` rule for unverifiable claims; forensic evidence verification. | `backend/app/techintel/tech_lock.py`, `backend/app/techintel/resolver.py` | `tests/security/test_supply_chain.py` |
| **T14 Malicious install scripts / native builds** | Quarantine isolation directory, `--ignore-scripts`, `--only-binary=:all:`, throwaway environments, process tree kill via Win32 Job Objects. | `backend/app/techintel/quarantine.py`, `backend/app/core/winapi.py` | `tests/security/test_supply_chain.py` |

## Residual Risks (What is NOT Protected)

Security boundaries in Gladron Core are explicitly defined. The following risks remain outside automated containment:

1. **`git push --no-verify` Bypass**: Client-side git hooks can be bypassed using `git push --no-verify`. Gladron mitigates this by completely withholding remote git push credentials from the Worker. The Worker environment has no remote write permissions; Gladron Core pushes independently from the host process on the base branch after verification passes.
2. **Bearer Token in Process Command Line**: When launching a browser window, the initial URL fragment `#token=...` is passed to the browser process. Any local process running as the current user capable of inspecting process arguments can observe this token during startup.
3. **Missing Tool Degradation (`SKIPPED_DEGRADED`)**: If optional external security scanners (`gitleaks`, `trivy`, `pip-audit`, `semgrep`) are not installed on the system, their respective gates are marked `SKIPPED_DEGRADED` rather than failing the run, unless `strict_mode=true` is enabled in project policy.
4. **Static Code Graph Blindspots**: Static code analysis graphs (e.g. Graphify, AST parsers) cannot fully resolve dynamic dispatch, runtime reflection, or metaprogramming, leading to partial call edge precision (~37%).
5. **Worker Local Permissions**: The Worker executes with the permissions of the running local Windows user account. Gladron Core restricts filesystem paths through sandboxing, but does not execute within an unprivileged Windows service or Hyper-V container.

## Vulnerability Reporting

Security vulnerabilities should be reported directly to the maintainers at `security@gladron.local`. Do not open public issues for undisclosed security vulnerabilities.
