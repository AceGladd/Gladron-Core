# Gladron Core Architecture

This document describes the architectural foundation, subsystem decomposition, runtime directories, closed verification loop, and operational limits of Gladron Core.

## Component Map

```mermaid
flowchart TD
    UI["React UI (Desktop Panel)"]
    Tray["Launcher & System Tray"]
    API["FastAPI Loopback REST & WebSocket API"]
    Orch["Orchestrator & FSM Loop"]
    Ports["RunServices Ports Layer"]

    LLM["LLM Router & Providers"]
    Memory["Memory Engine & Brain Store"]
    Map["Code Map Freshness & Providers"]
    Tech["Tech Intelligence & Registries"]
    Git["Git Layer, Worktrees & Push Guard"]
    Workers["Worker Adapters & Process Manager"]
    Gates["Verification Pipeline (G0–G8)"]
    Doctor["Diagnostic Doctor Engine"]
    Notify["Notification Subsystem"]

    Tray --> UI
    UI --> API
    API --> Orch
    Orch --> Ports
    Ports --> LLM
    Ports --> Memory
    Ports --> Map
    Ports --> Tech
    Ports --> Git
    Ports --> Workers
    Ports --> Gates
    Ports --> Doctor
    Ports --> Notify
```

## Backend Package Directory Contract

In accordance with `docs/INTERFACES.md` §3, the `backend/app/` tree is partitioned into cohesive, strictly typed domain packages:

- `api`: Authenticated REST routers and WebSocket streaming endpoints (`api/control.py`, `api/planning.py`, `api/memory.py`, `api/codemap.py`, `api/techintel.py`, `api/doctor.py`, `api/workers.py`, `api/vault.py`, `api/verification.py`, `api/static.py`).
- `benchmark`: Isolated git worktree CPAC benchmark harness, cache-adjusted cost/quality metrics engine, baseline comparator, and CLI (`benchmark/schema.py`, `benchmark/metrics.py`, `benchmark/runner.py`, `benchmark/cli.py`).
- `codemap`: Deterministic structural graph extraction, symbol indexing, blast radius analysis, freshness management, and architectural fitness checking (`codemap/builtin_python.py`, `codemap/builtin_ts.py`, `codemap/graphify_provider.py`, `codemap/freshness.py`).
- `core`: Canonical primitives, state machine, event log, safe process execution, path sandboxing, Win32 Job Objects, and secret redaction (`core/state_machine.py`, `core/event_log.py`, `core/safe_exec.py`, `core/paths.py`, `core/winapi.py`, `core/redactor.py`).
- `db`: Relational persistence layer using SQLAlchemy and SQLite with WAL mode, alembic migrations, core execution models, and extension models (`db/models_core.py`, `db/models_ext.py`, `db/session.py`).
- `doctor`: Comprehensive diagnostic engine running core, project, and tool verification checks (`doctor/engine.py`, `doctor/checks_core.py`, `doctor/checks_project.py`, `doctor/checks_tools.py`).
- `git`: Local and bare repository management, worktree provisioning, managed pre-push and post-commit hooks, completion detection, and push guards (`git/repo.py`, `git/worktree.py`, `git/hooks.py`, `git/completion.py`, `git/push.py`).
- `harness`: Closed-loop fast-first verification controller (`VerifyLoop` with stagnation circuit breaker) and risk-gated cross-model diff reviewer (`harness/verify_loop.py`, `harness/diff_reviewer.py`).
- `llm`: Provider client abstractions, token budgeting, prompt compilation, forensic remediation analysis, task slicing, and inception pipelines (`llm/router.py`, `llm/prompts.py`, `llm/forensic.py`, `llm/inception.py`).
- `mcp_server`: Model Context Protocol server exposing project tools, status queries, and proposal interfaces (`mcp_server/server.py`).
- `memory`: Long-term project memory, markdown knowledge stores, rule management, proposal review lifecycle, ADR tracking, and context builders (`memory/brain_store.py`, `memory/rules.py`, `memory/proposals.py`, `memory/adr.py`, `memory/context_builder.py`).
- `notify`: Toast notifications, system alerts, and triage notifications (`notify/toast.py`, `notify/base.py`).
- `patcher`: Adaptive surgical file patcher implementing size/ratio full-vs-anchored SEARCH/REPLACE selection, strict exact matching, pre-commit AST/tree-sitter syntax validation, and atomic multi-file rollback (`patcher/adaptive.py`).
- `pipeline`: DevSecOps inner loop verification pipeline running gates P0 and G0 through G8 in isolated worktrees (`pipeline/verifier.py`, `pipeline/gates/base.py`, `pipeline/gates/registry.py`).
- `techintel`: Live package registry querying, dependency profiling, license checking, tech-lock management, and technology radar (`techintel/tech_lock.py`, `techintel/flow.py`, `techintel/radar.py`, `techintel/dependency_profile.py`).
- `workers`: Worker adapter interfaces, process lifecycle managers, generic CLI adapters, and desktop GUI bridges (`workers/base.py`, `workers/generic_cli.py`, `workers/agy_headless.py`, `workers/gui_cdp.py`, `workers/gui_uia.py`).

## Data and Secret Locations

Gladron Core operates strictly within designated local directories specified in the product specification:

- `%LOCALAPPDATA%\Gladron\`:
  - `gladron.db`: SQLite database running in WAL mode with foreign keys enabled.
  - `events\*.jsonl`: Per-project append-only hash-chained audit event logs.
  - `logs\`: Process diagnostic and rotation logs budget-capped by hygiene utilities.
  - `worktrees\`: Temporary, throwaway git worktrees for isolated gate verification.
  - `tools\`: Isolated virtual environments for external helper tools (e.g. Graphify).
  - `cache\registry\`: Cached HTTP responses from PyPI, npm, and GitHub advisory registries.
  - `projects\<project_id>\`:
    - `brain\`: Long-term markdown knowledge, invariants (`Core.md`), rules (`Rules.md`), active threads (`Threads.md`), session history (`Last-Session.md`), and diagnostic halt reports.
    - `codemap\<commit>\`: Trusted structural code graphs and query indices.
    - `docs-cache\`: Cached documentation packs for context compilation.
    - `quarantine\`: Downloaded dependency artifacts awaiting security scanning.
  - `settings.toml`: Global user configuration and policies.
- **Secret Storage**: Secrets are never persisted to disk or databases. All API keys, tokens, and webhook secrets reside exclusively in the Windows Credential Manager (DPAPI) via the `keyring` library under target names prefixed with `gladron:`.

## Closed Loop Lifecycle (10 Steps)

1. **Inception & Research**: The project report is challenged against live package registries, checking release dates, licenses, and vulnerabilities to generate `tech-lock.json` and initial ADRs.
2. **Decomposition & Plan Freeze**: Slicer and decomposer produce a dependency DAG of modules, starting with `kind=contract` to freeze interfaces.
3. **Context Compilation**: The Prompt Compiler blends invariants, rules, tech lock, ADRs, interface skeletons, and code map pointers into a context-locked prompt.
4. **Dispatch**: Worker Adapter prepares the module branch (`gladron/mod-{n}`) and dispatches the compiled task to the Worker.
5. **Worker Execution**: The Worker edits source files, writes tests, and produces a structured `.gladron/handoff/mod-{n}.json` summary.
6. **Completion Detection**: Multi-signal detector observes the handoff file, process exit, git commit, or webhook event to trigger verification.
7. **Isolated Worktree Verification**: A fresh throwaway git worktree is spawned under `%LOCALAPPDATA%\Gladron\worktrees\`.
8. **DevSecOps Inner Loop (G0–G8)**: The verifier runs deterministic gates (G0 Anti-cheat & Policy, G1 Build, G2 Tests, G2M Mutation, G2R Regression, G3 SAST, G4 Secrets, G5 SCA, G6 Audit, G6R Red-team, G7 UI, G8 SBOM).
9. **Failure & Forensic Ladder**: On gate failure, Forensic Engine analyzes output, generates targeted remediation prompts, and retries along a ladder (up to 5 attempts before halting to triage).
10. **Pass, Merge, Memory Sync & Push**: On PASS, changes are merged into the base branch, contract freeze is updated, knowledge is mirrored to `.gladron_brain/`, and Gladron pushes to the remote if configured.

## Limits

Honest technical constraints recorded from spike experiments (`spikes/REPORT.md`):

- **Graphify Code Map**: Graphify 0.9.90 is viable for structural AST extraction in Python and TypeScript, but operates strictly with `GRAPHIFY_BACKEND=none` and `GRAPHIFY_QUERY_LOG_DISABLE=1` without LLM calls or telemetry. Graph precision is approximately 37% due to static limits on dynamic call dispatch. Commands `graphify install` and `graphify hook install` are prohibited as they mutate agent configs. In-house Python AST provider acts as built-in offline fallback.
- **Worker Channels**: Headless CLI adapters (`agy_headless`) require binary presence on PATH. GUI automation via CDP requires Chrome/Electron running with `--remote-debugging-port=9222`. UIA desktop automation serves as a secondary fallback. The primary verified channel is the local Generic CLI adapter coupled with post-commit hooks.
- **Push Guard Bypass**: `git push --no-verify` bypasses client-side git hooks. Therefore, the Worker process is never provided git push credentials.
- **Optional Tools and Degradation**: External scanners (`gitleaks`, `trivy`, `pip-audit`, `semgrep`) produce `SKIPPED_DEGRADED` status when missing from PATH. In strict mode, degraded required gates cause the attempt to fail.
- **Native Windows Mutation**: `mutmut` is unsupported natively on Windows (requires WSL); an in-house AST mutator is utilized for deterministic zero-dependency mutation checks.
