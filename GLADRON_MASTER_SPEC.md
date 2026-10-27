# GLADRON_CORE — Master Specification (v4)

> **Authority:** This file is the single source of truth for `gladron_core`.
> If a module prompt conflicts with this file, this file wins and the conflict is logged in `docs/DECISIONS.md`.
> If this file is ambiguous, do not guess: record the assumption in `docs/DECISIONS.md` and pick the safest option.

> **Core thesis:** Memory, code understanding, verification and safety must be **deterministic mechanisms**, not model disciplines.
> The LLM proposes; deterministic code decides. Anything a model says about the world (versions, APIs, code structure) must be backed by evidence retrieved by code.

---

## 0. Glossary (use these exact words everywhere: code, DB, UI, prompts)

| Term | Meaning |
| --- | --- |
| **Brain** | `gladron_core` itself: the supervisor/orchestrator running locally on Windows 11. |
| **Worker** | The coding agent that writes code (Antigravity, Claude Code, …) reached through a **Worker Adapter**. |
| **Module** | One atomic, independently verifiable unit of the target project (a node in a dependency DAG). |
| **Attempt** | One dispatch of a task or fix prompt to the Worker plus its verification. Numbered 1..5. |
| **Handoff** | The structured completion report the Worker writes at the end of an attempt. A *signal*, never proof. |
| **Gate** | One deterministic verification step (`P0`, `G0`…`G8`, section 15). |
| **Finding** | One normalized problem reported by a Gate. |
| **Checkpoint** | A git tag marking repository state before a module starts or after it passes. |
| **Contract** | Frozen interface artifacts (types, DB migrations, OpenAPI/Protobuf schemas) defined in the Contract phase. |
| **ARR** | Architecture Revision Request: the only legal way to change a frozen Contract or an accepted ADR. |
| **Contract tests** | Acceptance tests authored by the Brain, kept outside the Worker's control, re-materialized at verification time. |
| **Code Map** | The code knowledge graph of the target repository, produced by the Code Intelligence Engine (section 9). |
| **Trusted Map** | A Code Map built by the Brain in a Brain-controlled checkout. Used for decisions. |
| **Worker Map** | A read-only copy of the Trusted Map placed in the repository so the Worker can query it. Never used for decisions. |
| **Blast radius** | The set of symbols, files and modules reachable (in reverse) from a change. |
| **DIRTY** | A previously `PASSED` module that must be re-verified because its blast radius was touched. |
| **Tech Lock** | `tech-lock.json`: the evidence-backed, dated inventory of every dependency, tool, runtime and model, with pinned versions. |
| **Rule** | A durable, user-approved constraint stored in `Rules.md` and injected into every prompt. |
| **Proposal** | A candidate Rule, tuning change or dependency update that waits for user approval. |
| **ADR** | Architecture Decision Record, with a machine-checkable `enforce` block. |
| **Inner loop** | Everything that runs locally before any push (all gates). **Outer loop**: CI on the remote after a clean push. |
| **Autonomy mode** | `strict_architect`, `collaborative_partner`, `silent_autopilot` (section 11). |

---

## 1. Product summary

`gladron_core` is a local-first Windows 11 desktop application (IDE-style panel) that:

1. **Researches before it builds.** It inventories every technology, tool, runtime and model the project will use, fetches **live** version, release-date, end-of-life, vulnerability, license and Windows-compatibility data from authoritative registries, challenges the stack, and writes `tech-lock.json` plus the first ADRs.
2. Accepts a very detailed project report and decomposes it into a dependency DAG of Modules, starting with a **Contract phase** that freezes interfaces.
3. Maintains a continuously fresh **Code Map** of the target repository through a deterministic engine (no LLM) and uses it for context pruning, preflight checks, blast-radius analysis, regression selection and architectural fitness checks.
4. Compiles each Module into a context-locked prompt (invariants + rules + tech lock + ADR constraints + interface skeleton + module spec + a short pointer to the Code Map) and dispatches it to the Worker.
5. Detects completion through multiple signals, then verifies the result **itself** in an isolated worktree through the full DevSecOps inner loop.
6. On failure, builds a forensic, focused remediation prompt and retries along a **retry ladder**, with a hard limit of 5 attempts (circuit breaker), then hands control to a **triage console**.
7. Keeps the repository clean: the Worker never pushes; Gladron pushes only verified work; the outer loop (CI) is generated and runs after a clean push.
8. Remembers everything that matters across sessions and keeps technology data fresh and dynamic.

### Non-goals
Not a cloud service, not multi-user, no telemetry, no account system, no bypassing of any agent's authentication, quotas or terms. No paid cloud add-ons of third-party tools (for example the commercial cloud offering of the code-graph tool) are used or required.

---

## 2. Technology policy (dynamic, never from memory)

- **`tech-lock.json` is authoritative** for every version of every library, tool, runtime, GitHub Action and model referenced by the project. Version numbers in this document are *minimum targets*, not pins.
- No agent (human or model) may choose a version from memory. Versions are resolved by code from live registries (section 10) with a recorded retrieval time and source URL.
- **Selection policy** (configurable in `policy.toml`): latest **stable** release that (a) is not yanked or pre-release, (b) is at least `min_release_age_days` old (default 14, a supply-chain cool-down), (c) has no HIGH/CRITICAL known vulnerability, (d) is not past end-of-life, (e) has a Windows-installable artifact without compiling native code (binary wheel or prebuilt binary), (f) has an allowed license. A newer version that fails a criterion is recorded as *rejected with reason*. A **major** version change requires an ADR/decision.
- **Targets (minimums):** Python ≥ 3.11 (prefer the newest supported by all dependencies), Node.js LTS, Git for Windows. Backend: FastAPI, Uvicorn, Pydantic v2, SQLAlchemy 2.x + Alembic, SQLite (WAL, foreign keys ON), httpx, watchdog, keyring, pywin32, windows-toasts, pystray, `mcp` (official Python SDK), tree-sitter (+ language packs) for the built-in fallback mapper. Quality: pytest, pytest-asyncio, hypothesis, coverage, ruff, mypy (strict), bandit, pip-audit. Frontend: React 18+, TypeScript (strict), Vite, TailwindCSS, Zustand, Monaco (incl. diff editor), lucide-react, DOMPurify, vitest, Playwright. DevSecOps tools: semgrep, gitleaks, osv-scanner, a CycloneDX SBOM generator. Code Map: **Graphify** (official PyPI package name **`graphifyy`**, with two y's; official source: `github.com/Graphify-Labs/graphify`) installed in an isolated tool environment, **exactly pinned** and hash-verified, base install only (no extras unless an ADR says otherwise). Other PyPI packages whose names resemble it are *not* affiliated and must never be installed.
- Git is called through the real `git` binary with argument lists. Never `shell=True`.
- **Windows API choke point:** every direct Windows API call (Job Objects, last-input time, console) lives in `backend/app/core/winapi.py`, implemented with `ctypes` and fully typed, so that the rest of the code base stays `mypy --strict` clean without `type: ignore` noise. `pywin32` is used only where the spike proves it is required.
- Every new dependency is justified in `docs/DECISIONS.md` and added only through the dependency flow (section 10.4).

---

## 3. Architecture

```text
┌──────────────────────── React IDE panel (frontend) ─────────────────────────────┐
│ Sidebar │ Header (state, model, autonomy, auto-pilot) │ Workspace tabs │ Telemetry│
└───────────────▲──────────────────────────────────────────────▲──────────────────┘
        REST (token auth)                               WebSocket (ticket auth, seq-numbered)
┌───────────────┴──────────────────────────────────────────────┴──────────────────┐
│ FastAPI (127.0.0.1 only) — auth, origin/host guard, rate limit, size caps        │
├──────────────────────────────────────────────────────────────────────────────────┤
│ Orchestrator (one asyncio task per project, single-writer, FSM-driven)           │
├────────┬─────────┬──────────┬───────────┬──────────┬────────────┬────────────────┤
│ Memory │ LLM     │ Code     │ Version   │ Git layer│ Worker     │ Verification   │
│ engine │ router +│ Intell.  │ Intell. + │ worktrees│ Adapters + │ pipeline       │
│ + ADRs │ Inception│ Engine  │ Supply    │ push     │ MCP server │ (P0, G0–G8)    │
│        │ Decomp. │ (Map)    │ chain     │ guard    │            │ + Notifier     │
└────────┴─────────┴──────────┴───────────┴──────────┴────────────┴────────────────┘
        SQLite (WAL)  +  hash-chained event log (JSONL)  +  brain files  +  maps
```

### Directory structure

```text
gladron_core/
├── AGENTS.md  CLAUDE.md              # routers (AGENTS.md is read by agents automatically)
├── GLADRON_MASTER_SPEC.md            # this file
├── tech-lock.json                    # authoritative versions (generated, machine-written)
├── policy.toml                       # supply-chain, gate, autonomy and allowlist policy
├── architecture.toml                 # layer/fitness rules for gladron_core itself
├── spikes/                           # Module 0 experiments + REPORT.md
├── docs/                             # PROGRESS.md, DECISIONS.md, INTERFACES.md, TECH_REPORT.md, ARCHITECTURE.md, SECURITY.md, RUNBOOK.md, adr/
├── scripts/                          # check.ps1, check_stubs.py, check_config_integrity.py, start_gladron.ps1/.bat, uninstall.ps1
├── .gladron_brain/                   # brain for developing gladron_core itself (dogfooding seed)
│   ├── Core.md Rules.md Last-Session.md Threads.md Journal.md
│   ├── proposals/  daily/  telemetry/
│   ├── knowledge/{index.md,log.md,adr/,concepts/,connections/}
│   └── scripts/{flush.py,compile.py,doctor.py}
├── backend/
│   ├── app/
│   │   ├── main.py  api/
│   │   ├── core/        # enums, errors, config, redactor, paths, winapi (ALL Windows API calls), safe_exec, security, git_guard, state_machine, fsm_store, event_log, auth, orchestrator, recovery, halt_report
│   │   ├── memory/      # brain_store, rules, proposals, hook_engine, context_builder (+ContextSection providers), adr, redactor
│   │   ├── codemap/     # provider.py, graphify_provider.py, builtin_provider.py, skeleton.py, blast_radius.py, fitness.py, freshness.py
│   │   ├── techintel/   # registries/, tech_lock.py, resolver.py, dependency_profile.py, quarantine.py, research.py, radar.py, docs_pack.py
│   │   ├── llm/         # providers/, router.py, registry.py, inception.py, decomposer.py, contract_tests.py, prompts.py, forensic.py, preflight.py, slicer.py
│   │   ├── workers/     # base.py, agy_headless.py, mcp_file.py, gui_cdp.py, gui_uia.py, generic_cli.py
│   │   ├── mcp_server/  # tools the Worker can call
│   │   ├── git/         # repo.py, worktree.py, hooks.py, completion.py, push.py
│   │   ├── pipeline/    # verifier.py, gates/, devsecops.py, regression.py, mutation.py, red_team.py, ui_visual.py, sbom.py, outer_loop.py, report.py
│   │   ├── notify/      # toast.py, tray.py
│   │   └── db/          # base.py, session.py, models_core.py, models_ext.py, migrate.py, migrations/
│   ├── tests/  pyproject.toml (+ hash-locked requirements)
└── frontend/                         # Vite app, strict TS, vitest, Playwright
```

### Runtime data (outside any repository the Worker can touch)
`%LOCALAPPDATA%\Gladron\`: `gladron.db`, `events\*.jsonl`, `logs\`, `worktrees\`, `tools\` (isolated tool environments, e.g. Graphify), `cache\registry\`, `projects\<project_id>\{brain\,codemap\<commit>\,docs-cache\,quarantine\}`, `settings.toml`. Secrets are **never** stored here; they live in Windows Credential Manager (DPAPI) through `keyring`.

---

## 4. Two phases of existence

1. **Bootstrap:** the human pastes the Module prompts into the Worker by hand. The Worker builds Gladron. Nothing is automated yet.
2. **Operational:** once Gladron works, it orchestrates any target repository, including itself (self-hosting).

---

## 5. Project lifecycle

1. **Inception** (section 11): research, stack challenge, interview, footprint measurement, ADR-001, `tech-lock.json`, plan.
2. **Contract phase** (section 12): Module `kind=contract` produces types, DB migrations and API schemas; on PASS they are frozen and hashed.
3. **Module loop:** preflight → dispatch → verify → fix ladder → pass/merge → memory/ADR/map update → next module.
4. **Maintenance:** technology radar proposes updates (section 10.6); approved updates run as `MAINT` modules through the same pipeline.

---

## 6. Canonical state model (these names are final — do not invent synonyms)

### 6.1 RunState (per project, owned by the orchestrator)
`IDLE · INCEPTION · AWAITING_DECISION · PREPARING · DISPATCHED · WORKING · VERIFYING · DIAGNOSING · AWAITING_APPROVAL · PAUSED · BLOCKED_INFRA · HALTED_MAX_ATTEMPTS · HALTED_STALLED · HALTED_POLICY · COMPLETED · ABORTED`

`PREPARING` includes the deterministic preflight gate `P0`.
`AWAITING_DECISION` = waiting for a human answer (interview, ARR, dependency proposal, slice approval).

### 6.2 ModuleStatus
`PENDING · READY · IN_PROGRESS · PASSED · DIRTY · HALTED · SKIPPED · SUPERSEDED`
A `PASSED` module carries flags `manual_override` (bool) and `contract_version`. `SUPERSEDED` = replaced by child modules after an auto-slice.

### 6.3 Allowed transitions (anything else raises `IllegalTransition`)

| From | To (allowed) |
| --- | --- |
| IDLE | INCEPTION, PREPARING, ABORTED |
| INCEPTION | AWAITING_DECISION, PREPARING, PAUSED, ABORTED |
| AWAITING_DECISION | the state it came from, INCEPTION, PREPARING, ABORTED |
| PREPARING | DISPATCHED, AWAITING_DECISION, BLOCKED_INFRA, HALTED_POLICY, PAUSED, COMPLETED, ABORTED |
| DISPATCHED | WORKING, BLOCKED_INFRA, PAUSED, ABORTED |
| WORKING | VERIFYING, HALTED_STALLED, BLOCKED_INFRA, PAUSED, ABORTED |
| VERIFYING | AWAITING_APPROVAL, PREPARING, COMPLETED, DIAGNOSING, AWAITING_DECISION, BLOCKED_INFRA, HALTED_POLICY, PAUSED, ABORTED |
| DIAGNOSING | DISPATCHED, PREPARING, HALTED_MAX_ATTEMPTS, PAUSED, ABORTED |
| AWAITING_APPROVAL | PREPARING, COMPLETED, ABORTED |
| PAUSED | the state it was paused from, ABORTED |
| BLOCKED_INFRA | PREPARING, DISPATCHED, VERIFYING, ABORTED |
| HALTED_* | PREPARING (explicit human `resume`, `retry_from_level`, `manual_override`), ABORTED |
| COMPLETED, ABORTED | terminal |

Every transition: validated by pure code, written to DB and event log in one transaction, guarded by an optimistic-concurrency `version` column, and broadcast over the WebSocket.

### 6.4 Counters (never conflate them)
- `code_attempts` (0..5): incremented only when verification fails for reasons attributable to the Worker's code or policy violations. Hard limit `MAX_ATTEMPTS = 5`.
- `human_resume_budget`: after a human intervenes on a HALTED module, the module receives a fresh budget of `human_resume_attempts` (default 3) attempts. It never silently resets to 5.
- `infra_failures` (per dispatch): adapter crash, auth expired, GUI focus lost, network error. Exponential backoff, max 3, then `BLOCKED_INFRA`. Never consumes a code attempt.
- `stall_events`: no completion signal within `module_timeout`. One automatic retry, then `HALTED_STALLED`.
- Quota/rate-limit signals → `PAUSED` with a resume time. Never consume attempts.

---

## 7. Worker Adapter contract

```python
class WorkerAdapter(Protocol):
    name: str
    async def probe(self) -> ProbeResult: ...
    async def dispatch(self, task: TaskPackage) -> DispatchHandle: ...
    async def poll(self, handle: DispatchHandle) -> WorkerStatus: ...   # RUNNING | FINISHED | FAILED | UNKNOWN
    async def cancel(self, handle: DispatchHandle) -> None: ...
```

`TaskPackage` = prompt text, working directory (worktree/branch), attempt number, module id, timeout, handoff path, context hash.

**Default priority** (the Module 0 spike may reorder it; its evidence wins): (1) `AgyHeadlessAdapter` (Antigravity CLI headless, JSON/stream-JSON output); (2) `McpFileAdapter` (task file + Gladron MCP server pull channel); (3) `CdpGuiAdapter`; (4) `UiaGuiAdapter` (last resort, never types into an unverified window, aborts if the user is active); (5) `GenericCliAdapter`.

**GUI rule:** never paste a large prompt into a GUI. Write the full prompt to `.gladron/current_task.md` and send a pointer of under 500 characters.

### Gladron MCP server (pull channel)
Localhost only, per-session token, never exposes secrets or the vault. Tools:
`gladron_get_task`, `gladron_get_rules`, `gladron_report_done` (writes the Handoff), `gladron_ask_brain` (clarifying question), **`gladron_map_query` / `gladron_map_path` / `gladron_map_explain`** (read-only queries against the Trusted Map, size-capped, redacted), **`gladron_propose_dependency`** (returns an approved pin or a rejection with alternatives, section 10.4), **`gladron_request_contract_change`** (opens an ARR, section 12).

---

## 8. Context injection protocol

Every prompt to the Worker is compiled by `context_builder` from **ContextSection providers** in this fixed priority order and token budget (lowest priority truncated first, invariants never truncated):

1. **Invariants** (`Core.md`).
2. **Active Rules** (`Rules.md`, scope-filtered).
3. **ADR constraints**: accepted ADRs relevant to the module (their `enforce` blocks verbatim).
4. **Tech Lock summary**: exact pinned versions of the libraries the module may use, known deprecations/pitfalls, and the instruction to use only these. Optional Docs Pack excerpts.
5. **Module spec**: description, acceptance criteria, `allowed_paths`, `allowed_dependencies`, protected paths, frozen contract hashes, commit and handoff instructions, "do not push".
6. **Interface skeleton**: signature-only views (no function bodies) of the already-completed code the module depends on, selected by the Code Map and the module DAG.
7. **Code Map pointer** (a short, fixed text): where the map is, how to query it (`gladron_map_query`, or `graphify query "<question>"`, `graphify path A B`, `graphify explain X` when the CLI is available), that it is read-only, that INFERRED edges are hints, and that it must be consulted *before* reading or grepping many files.
8. **Thread summary** (`Threads.md`): completed modules, public interfaces, open issues.
9. **Failure context** (fix prompts only): normalized findings, forensic analysis, rejected approaches, tail of test output.

Rules: deterministic ordering and truncation, stored `context_sha256` per attempt, golden-file tests. Untrusted text (test output, diffs, logs, web content, research pages) is fenced in labelled delimiters and declared as data, never as instructions.

The same Rules, the Code Map pointer and the Tech Lock summary are mirrored into the target repository as a generated block (marker block in `AGENTS.md` and/or `.agents/rules/gladron-rules.md`, path confirmed by the spike), so the Worker stays aligned even outside Gladron-dispatched tasks. This block also carries the standing quality directives: optimize for performance, secure by default, no secrets, tests required, consult the map, respect ADRs and the frozen contract.

---

## 9. Code Intelligence Engine (the Code Map)

**Principle:** mapping is an engine, not a model. It runs without any LLM, triggered by the Brain itself, and produces files in the project. The LLM is never asked to "describe the codebase".

### 9.1 Provider abstraction
`CodeGraphProvider` protocol: `build`, `update`, `query`, `path`, `explain`, `symbols_in_file`, `dependents(symbols, depth)`, `import_graph()`, `schema_version`, `freshness`.
- **`GraphifyProvider` (primary):** drives the pinned Graphify CLI. Code is parsed locally by tree-sitter AST and every edge carries a confidence tag (`EXTRACTED` explicit in source, `INFERRED` resolved by the tool); outputs are `graph.json`, `GRAPH_REPORT.md`, `graph.html`; the graph records `schema_version` and `graphify_version`.
- **`BuiltinAstProvider` (fallback):** Python `ast` plus tree-sitter for JS/TS: symbol table, import graph, best-effort references. Used when the primary is missing, mismatched, stale or fails. Every result carries `provider` and `confidence`.
- Fully **degradable**: if no provider works, Gladron runs the full regression suite instead of impacted tests, skips skeleton pruning, warns in the UI, and never blocks.

### 9.2 Hardening (non-negotiable)
- Installed in an isolated tool environment (`%LOCALAPPDATA%\Gladron\tools\graphify`), version pinned in `tech-lock.json`, installer hash-verified, package name verified (`graphifyy`). Gladron's own git hooks are used; **Graphify's `hook install`, `install` and platform-specific install commands are never run** in a target repository, because they write agent configuration and git hooks that the Brain must own.
- Run through `safe_run` with a minimal environment: `GRAPHIFY_BACKEND=none` (no LLM backend), `GRAPHIFY_QUERY_LOG_DISABLE=1` (no query log outside the data directory), no API keys, code-only mode, `.graphifyignore` generated by Gladron (dependencies, build output, `.git`, `graphify-out`, `.gladron`, worktrees). Hard timeouts.
- The graph is **data**: validated against an allowlist of `schema_version` values; unknown schema → degraded mode, not a crash.
- No network use is required for code-only mapping; Module 0 proves it.

### 9.3 Trusted vs Worker Map
- The **Trusted Map** is built by the Brain in a Brain-controlled checkout (the verification worktree or a dedicated map worktree) per commit and stored under `projects\<id>\codemap\<commit>\`. All gates and analyses use only this.
- The **Worker Map** is a copy published into the repository's `graphify-out/` after each PASS merge and before each dispatch, excluded from git through `.git/info/exclude` (so no tracked file changes and no diff noise). The Worker may query it; Gladron never trusts it.
- Freshness manager: full build at project registration; incremental `update` after each PASS merge; before each dispatch ensure `map.commit == base HEAD` (else update with a timeout); after each Worker commit, build/update in the verification worktree for blast-radius analysis. Single-flight lock, debounce, background execution, strict timeouts.

### 9.4 What the Brain does with the map (all deterministic)
1. **Interface skeletons:** relevant files/symbols are *selected* via the map; the signature-only rendering is produced by Gladron's own deterministic skeletonizer. Goal: fewer tokens, more precise calls. Savings are **measured and reported**, never assumed.
2. **Preflight symbol checks:** referenced files/symbols exist, module ownership, public API lookup.
3. **Blast radius:** diff hunks → changed symbols → bounded reverse closure (default depth 3) → impacted files → impacted modules → mark `DIRTY` → regression plan. INFERRED edges are treated as hints; static graphs miss dynamic dispatch and configuration-driven wiring, so the impacted set is a **heuristic superset** backed by periodic full regression.
4. **Architectural fitness functions** (`architecture.toml`): layer isolation (for example `api/` may not import `db/` directly), forbidden imports, import-cycle detection, confidentiality rules (credential-bearing models never passed to logging).
5. **Dependency-change detection** and "who uses this" answers for the forensic engine.

### 9.5 Worker-facing instructions (inside the generated rules block)
Short and fixed: consult the map first; use scoped queries; the map is read-only and uncommitted; INFERRED edges are hints; if the map is missing or stale, say so in the Handoff and continue; never install or configure any mapping tool.

---

## 10. Version Intelligence & Supply Chain

### 10.1 Live data sources (allowlisted domains, caching with TTL/ETag, offline mode flags staleness)
PyPI JSON API, npm registry, GitHub REST API (releases, tags, archived flag, last push, license), crates.io when needed, end-of-life data service for runtimes, OSV API for vulnerabilities, provider `/models` endpoints for LLM catalogs, official documentation pages (allowlist) for facts that are not in a registry. All fetched content is **untrusted data**.

### 10.2 `tech-lock.json` (schema v1)
```json
{
  "schema": 1,
  "generated_at": "ISO-8601",
  "policy_sha256": "…",
  "components": [{
    "id": "fastapi",
    "kind": "python-package | npm-package | runtime | tool | github-action | llm-model",
    "pinned": "x.y.z",
    "pinned_released_at": "ISO-8601",
    "latest_stable": "x.y.z",
    "latest_released_at": "ISO-8601",
    "status": "CURRENT | BEHIND_PATCH | BEHIND_MINOR | BEHIND_MAJOR | EOL | DEPRECATED | YANKED | VULNERABLE | UNKNOWN",
    "eol_date": null,
    "vulns": [{"id": "…", "severity": "HIGH", "fixed_in": "…"}],
    "license": "SPDX-id",
    "windows": {"binary_artifact": true, "native_build_required": false},
    "rejected_newer": [{"version": "…", "reason": "released 6 days ago (< min_release_age_days)"}],
    "sources": [{"url": "…", "retrieved_at": "ISO-8601", "sha256": "…"}],
    "decision": "why this pin", "adr": "ADR-001"
  }]
}
```
GitHub Actions in generated CI workflows are pinned by commit SHA resolved from the API and recorded here.

### 10.3 Dependency Profile and verdict
For every candidate dependency: license (SPDX) vs policy; release age; last release and repository activity (archived or abandoned = no release or commit in 12 months, single maintainer for critical packages); known vulnerabilities; install scripts and native-build requirement; transitive dependency count; typosquat similarity to well-known names; optional popularity signals. Verdict: `APPROVE | REVIEW | REJECT` with reasons and evidence. Copyleft licenses that would force source disclosure always require a human decision regardless of autonomy mode.

### 10.4 Dependency flow (the Worker cannot add dependencies silently)
1. The Worker calls `gladron_propose_dependency(name, ecosystem, purpose)` (or declares it in the Handoff).
2. The Brain builds the Dependency Profile and resolves a pin by policy.
3. **Quarantine install** in a throwaway environment: Python via binary-only wheels (source distributions are refused unless explicitly approved, because building them executes arbitrary code); Node with install scripts disabled; import smoke test; size measurement; native-build detection. Failure → rejection with ranked alternatives (for example a pure-Python or pure-JS alternative).
4. Result returned to the Worker immediately: approved pin or rejection with alternatives. Gate G0 and G5 still enforce independently.

### 10.5 Research client
Fetches allowlisted official pages, strips to text with size caps, records `url`, `retrieved_at`, `sha256`; a model may summarize only into a structured `Fact{claim, source_url, retrieved_at}` list; any claim without a source is `UNVERIFIED`. Page content never becomes instructions.

### 10.6 Technology radar (keeps everything current)
Refresh at inception, before each module (cache ≤ 24 h), on a nightly schedule while the app runs, and on demand. Differences produce **Update Proposals** (severity `SECURITY`, `EOL`, `PATCH`, `MINOR`, `MAJOR`), never automatic changes. Approving creates a `MAINT` module (lockfile update, all gates, no new findings) that runs through the normal pipeline. The model catalogs of all configured LLM providers are refreshed by the same radar.

---

## 11. Inception phase

Runs once per project (and again on demand) before any module is planned.

1. **Ingest and extract** every technology, framework, database, service and tool mentioned in the report.
2. **Stack challenge ("devil's advocate").** For each choice, evidence-backed assessment on four axes: *ops overhead* (background services, installers, user-machine burden), *Windows 11 compatibility* (native builds, build tools, wheels), *attack surface* (CVE history, dependency depth, maintenance health), *resource footprint* (idle RAM/CPU, size). Output: `StackChallengeReport` with recommendations, alternatives and cited evidence.
3. **Interactive architecture interview.** At most four decision forks, each with options, trade-offs and a recommended default, rendered as UI cards ("choose the lightest and most portable" is one click). Typical forks: concurrency model, persistence and encryption, packaging target, autonomy level.
4. **Deployment footprint modeling.** Measured where possible (dependency count and size from resolver and quarantine data, bundle size from a trial build), otherwise clearly labeled `ESTIMATE`. Compares packaging options (for example PyInstaller or Nuitka, system webview versus bundled Chromium).
5. **Supply-chain audit** of the proposed dependency set (section 10.3).
6. **ADR generation.** `ADR-001-tech-stack-selection` plus one ADR per significant decision: context, decision, alternatives rejected (with evidence), accepted risks, security implications, and an `enforce` block (for example `forbidden_dependencies`, `required_layers`, `max_python`, `no_network_at_runtime`).
7. **`tech-lock.json` for the target project** and `policy.toml` defaults.
8. **Plan approval.**

### Autonomy modes (setting `autonomy_mode`)
- `strict_architect`: challenges everything, requires justification for each deviation, enforces the lightest/safest option when the user does not decide.
- `collaborative_partner` (default): keeps the user's preferences, reports only clear bottlenecks and security problems with alternatives.
- `silent_autopilot`: asks nothing during inception and chooses the best-evidenced option itself. **It still stops and asks** for: copyleft/license conflicts, any HIGH/CRITICAL vulnerability with no safe alternative, destructive actions, contract changes, and anything that would weaken a gate. Autonomy never lowers security gates.

---

## 12. Contract-first freeze and ARR

- The first module(s) of every plan are `kind=contract`: data types (Pydantic/TypeScript), DB migrations, OpenAPI/Protobuf schemas, shared constants.
- On PASS, the Brain records `ContractFreeze{files, sha256 per file, contract_version}`.
- Gate G0 rejects any later change to frozen files with: "The contract is frozen. Open an Architecture Revision Request."
- **ARR flow:** the Worker (`gladron_request_contract_change`) or the human opens an ARR with justification and a proposed diff; run state `AWAITING_DECISION`; the human approves or rejects; approval bumps `contract_version`, writes an ADR, and the blast radius marks every dependent module `DIRTY`.
- The same ARR mechanism governs changes to accepted ADRs.

---

## 13. Handoff contract and completion detection

At the end of every attempt the Worker must:
1. Commit to the module branch with message `[GLADRON-MOD-{order_index}] {short title}` (fix attempts: `… fix attempt {n}`). **Never push.**
2. Write `.gladron/handoff/mod-{order_index}.json`: `{ "module": int, "attempt": int, "status": "done" | "blocked", "summary": str, "files_changed": [str], "commands_run": [str], "open_questions": [str], "dependencies_added": [str] }` (or call `gladron_report_done`).

Completion signals (any one triggers verification; deduplicated by commit SHA + attempt): **S1** git `post-commit` hook callback (HMAC-signed, spool-file fallback); **S2** Handoff file appears; **S3** adapter reports FINISHED; **S4 (weak)** filesystem quiescence, only triggers a probe; optional **S5** remote push observed by polling. A Handoff saying `done` is **never** trusted.

---

## 14. Git workflow and push policy

- One branch per module: `gladron/mod-{n}-{slug}`, from the base branch. Checkpoint tags: `gladron/pre-mod-{n}`, `gladron/mod-{n}-passed`.
- Verification runs in a **throwaway worktree** under `%LOCALAPPDATA%\Gladron\worktrees\`.
- **The Worker never pushes.** A `pre-push` hook (fail-closed *only for `gladron/*` refs*, fail-open for everything else) rejects pushes unless Gladron sets a one-time environment token. This prevents broken commits, failed fix attempts and leaked secrets from ever reaching the remote.
- PASS → merge into the base branch (`ff-only` or squash per setting), tag, update the maps, write the ADR/threads, then **Gladron** pushes (if `push_after_pass`), after which the **outer loop** CI runs.
- FAIL → branch stays; HALT → branch and all attempt SHAs preserved. No force-push, ever.
- Hooks are fail-open for Gladron outages, have a 3-second network timeout, and are removable by the uninstall script.

---

## 15. Verification pipeline (DevSecOps inner loop)

All gates run in a throwaway worktree with a scrubbed environment (no API keys, no vault), hard timeouts, process-tree kill through a Windows Job Object, output caps. A gate that cannot run is `SKIPPED_DEGRADED` (never "passed"); with `strict_mode=true`, a degraded required gate fails the attempt.

| Gate | Phase | Purpose | Authority |
| --- | --- | --- | --- |
| **P0 Preflight** | before dispatch | Deterministic: referenced files/symbols exist (Code Map), `allowed_paths` valid, dependencies `PASSED`, contract tests compile, tech-lock pins exist for declared dependencies, no open ARR, prompt within budget. Optional advisory ambiguity check by a local or cheap model (`preflight_llm`). | blocking (deterministic part) |
| **G0 Policy/anti-cheat/architecture** | after commit | Diff within `allowed_paths`; protected paths untouched (`tests/contract/**`, frozen contract files, `.gladron_brain/**`, spec, `AGENTS.md`, CI files, scanner/test-runner configs); test count not below baseline; no deleted tests; no new `skip`/`xfail`/`assert True`/empty tests (AST); **no stubs or placeholders** (`TODO`, `NotImplementedError`, empty bodies, `pass`-only functions, "implement later" comments) in files the module owns; no unapproved dependency; size limits; **fitness functions** (`architecture.toml`, ADR `enforce` blocks); push attempts detected. | blocking |
| **G1 Build/lint/types** | | Stack-appropriate. | blocking |
| **G2 Tests** | | Project tests + Brain-authored contract tests (copied over the Worker's copies). Failed tests re-run once to flag flakiness. | blocking |
| **G2R Regression shield** | | Tests of every `DIRTY`/impacted earlier module (blast radius), plus a full prior-module suite at milestones and whenever the map is stale or degraded. Failure message: "You broke module X's behavior: …". | blocking |
| **G2M Mutation check** | | On changed lines only, time-boxed (default 120 s), for modules tagged `logic`: inject small mutations (flip comparison, negate boolean, drop a call/branch); tests must fail on enough of them. Mode `off | warn | block` (default `warn`). Tool chosen by the spike (native-Windows support must be proven); an in-house AST mutator is the fallback. | per mode |
| **G3 SAST** | | `semgrep --json`; HIGH/CRITICAL fail. | blocking |
| **G4 Secrets** | | `gitleaks` over the attempt's commit range + independent entropy/regex heuristic. Any hit fails. | blocking |
| **G5 SCA + supply chain** | | `osv-scanner`/`pip-audit`/`npm audit` when manifests change; **Dependency Profile** and **quarantine install** for every new or changed dependency; license policy. | blocking |
| **G6 Spec/ADR audit** | | LLM check of the diff against acceptance criteria, Rules and ADRs. Advisory: may *add* a blocking finding only with verifiable file/line/snippet evidence; can never override a failing authoritative gate. | advisory+ |
| **G6R Red team** | | A separate model prompted as a hostile QA engineer proposes 3–5 edge-case tests (empty/huge/negative/Unicode inputs, SQL wildcards, concurrency). Tests must compile, target only documented public behavior with a justification citing the contract, and be deterministic (run twice). Valid failing tests are blocking only when severity is high; otherwise advisory. Useful tests are promoted to contract tests. Mode `off | advisory | block_high` (default `advisory`). | per mode |
| **G7 UI visual** | frontend modules | Headless Playwright: app serves, **no uncaught console errors**, not a blank screen (DOM text and non-background pixel ratio), key elements visible and clickable (no overlay blocks), screenshots at fixed viewports compared with a stored baseline (pixel threshold), optional accessibility scan. An optional vision model may annotate screenshots (off by default). | blocking (core checks) |
| **G8 SBOM & license** | at PASS | CycloneDX SBOM generated and stored; license policy re-checked. | blocking (policy), artifact |

Findings schema (all gates): `{gate, severity, rule_id, file, line, message, evidence, fingerprint}`. **Failure fingerprint** = hash of sorted normalized findings; used to detect repeated failures and progress.

**Outer loop:** Gladron generates `.github/workflows/gladron-ci.yml` (tests, Semgrep, Gitleaks, OSV-Scanner, dependency review, SBOM artifact, optional CodeQL; actions pinned by SHA from `tech-lock.json`). It runs only after a clean push and should always be green. Container scans and deployment live there.

---

## 16. Retry ladder and circuit breaker

| Attempt | Strategy |
| --- | --- |
| 1 | Initial task prompt (with all sections of section 8). |
| 2 | **Targeted fix:** exact failing tests/findings with locations, "do not break existing interfaces", plus a brief deterministic forensic summary (see below) when the failure class is non-trivial (not lint/format). |
| 3 | **Full forensic analysis (5 Whys)** by the Brain model, evidence-verified, plus an explicit list of approaches that already failed. |
| 4 | **Clean restart:** reset the module branch to the checkpoint and dispatch a fresh task with distilled lessons from attempts 1–3. Optionally trigger **auto-slice** (section 17). |
| 5 | **Reduced scope:** the smallest slice that satisfies the acceptance criteria; instruction to use `gladron_ask_brain` for blockers. |

**Forensic engine:** structured output `{symptom, causal_chain[5], root_cause, evidence[{file,line,snippet}], fix_directive, do_not[]}`. Every `evidence` item is verified programmatically against the real files (file exists, line in range, snippet matches); unverifiable items are dropped, and an analysis with no verified evidence is discarded in favor of the plain targeted-fix prompt. The Code Map supplies callers/callees context.

After attempt 5 fails → `HALTED_MAX_ATTEMPTS`, urgent toast, and a generated **halt report**. A human decides in the **triage console** (section 18).

---

## 17. Dynamic auto-slice

Triggers (any): diff size over threshold; elapsed time over `module_timeout × 0.6` with no pass; stub/placeholder findings repeating; the Worker's Handoff reports truncation or "ran out of context"; failure fingerprint repeating across attempts. Action: the slicer proposes child modules (for example `3.1 models and interfaces`, `3.2 business logic and endpoints`) with their own acceptance criteria and `allowed_paths`; the parent becomes `SUPERSEDED`; children join the DAG. Allowed at most once per module and only before attempt 5. Requires user approval unless `auto_slice=true` (and a slice never relaxes any acceptance criterion).

---

## 18. Human triage console and override

When a module halts, the UI opens the **triage console**: side-by-side attempt diffs, the failure fingerprints per attempt, where the model looped, the forensic analysis, and three quick actions:
1. **Whisper:** a one-sentence human hint appended to the next prompt; grants `human_resume_attempts` fresh attempts.
2. **Time machine:** one-click rollback to `gladron/pre-mod-{n}` and restart with a different strategy (choose ladder level, model, or an edited module spec).
3. **Fix by hand and continue:** the human commits a fix on the module branch; Gladron **still verifies it** through all gates. A deliberate **force-pass** is possible only with a written reason; it marks the module `PASSED` with `manual_override=true`, is written to the hash-chained event log and an ADR note, stays visibly flagged in the UI, and disables auto-pilot until acknowledged.
Other actions: edit module and retry, add a rule, skip with reason, abort.

---

## 19. Memory system (`.gladron_brain`)

- **Core.md** (immutable identity/invariants; changed only by the user with explicit confirmation), **Rules.md** (`- [R-012] **Rule:** … **Reason:** … **Scope:** … **Source:** user|approved-proposal **Added:** date`; cap 60 active rules, archive with consent), **Proposals** (rules, tuning changes, dependency updates; only the user can approve; Worker output can never write rules), **Last-Session.md** and **Threads.md** (regenerated deterministically from DB facts; optional LLM narrative in a separate block), **Journal.md**.
- **ADRs:** `docs/adr/ADR-00X-*.md` in the target repo and mirrored in `knowledge/adr/`; front matter holds status and an `enforce` block that G0 and the prompt compiler consume. Created at inception and on each PASS merge (context, decision, alternatives, security implications, *derived from facts: diffs, findings, decisions*).
- **daily/** (`flush.py`: deterministic facts first, optional LLM summary) and **knowledge/** (`compile.py`: linked articles + `index.md`). Both background, locked, time-limited; failure never blocks the orchestrator.
- **Strategy telemetry** (`telemetry/`, `StrategyOutcome` table): which prompt variant, ladder level, context composition and strategy led to pass in how many attempts and tokens. The Brain **never rewrites its own prompts or ladder autonomously**; it produces *tuning proposals* with the supporting statistics, which the user approves; approved variants are versioned templates.
- All memory writes pass through the redactor and are atomic.

---

## 20. Security model

| Threat | Controls |
| --- | --- |
| **T1 Prompt injection** (diffs, logs, web pages, comments, research pages, graph content) | Deterministic gates are authoritative; LLM roles are advisory and tool-less; untrusted text fenced as data; structured output only; evidence verified by code. |
| **T2 Reward hacking** | G0, contract tests re-materialized at verify time, protected paths, baseline test count, stub detection, mutation check, red-team tests. |
| **T3 Secret leakage** | Credential Manager via `keyring`, fail-closed; write-only keys in the UI; environment allowlist; redaction in logs/memory; gitleaks gate; staged-file guard; Worker cannot push. |
| **T4 Local web attacks** | Bind `127.0.0.1`; per-launch bearer token; `Origin`/`Host` allowlists; strict CORS; WebSocket tickets; HMAC webhooks; size caps; rate limits. |
| **T5 Memory poisoning** | Rules only from the user or approved proposals; redactor; caps; provenance. |
| **T6 Supply chain** | Hash-locked deps, `npm ci`, release-age cool-down, Dependency Profile, quarantine install (binary wheels only, no install scripts), SCA gate, typosquat check, actions pinned by SHA, SBOM. |
| **T7 Runaway cost/loops** | 5-attempt breaker, budgets, timeouts, stall detection, quota pause. |
| **T8 Destructive Worker actions** | Per-module branches, checkpoints, push guard, protected paths, worktree isolation. |
| **T9 Path traversal / command injection** | `resolve_within()`, argument-list subprocesses, strict schemas. |
| **T10 SSRF via custom endpoints / research fetcher** | http(s) only, domain allowlists, no redirects to other hosts, confirmation for non-local endpoints. |
| **T11 History tampering** | Hash-chained event log verified by `doctor`. |
| **T12 Code Map poisoning / tool supply chain** | Trusted vs Worker Map, schema allowlist, pinned hash-verified tool, lookalike-package guard, no hooks/agent config written by the tool, no LLM backend, no query log. |
| **T13 Hallucinated facts about the world** | Versions and APIs only from `tech-lock.json` and registries; `UNVERIFIED` rule; evidence verification for forensic output. |
| **T14 Malicious install scripts / native builds** | Quarantine, `--ignore-scripts`, binary-only wheels, throwaway environments. |

Privacy: the user must see which provider receives which project data; a one-time warning appears for providers flagged `free_tier_may_train`.

---

## 21. Cost and quota governance
Track tokens and estimated cost per Brain LLM call and Worker dispatch counts; budgets per project and per day (80% warn, 100% `PAUSED`). Model catalogs are fetched dynamically and cached with a user-editable `models.toml`; never hardcode model IDs in logic. Report **measured** token savings from skeleton pruning in the UI.

## 22. Reliability and recovery
State persisted on every transition; startup **reconciliation** against git state, worktrees, maps and spool directory; idempotent handlers (`module_id + attempt + commit_sha`); all subprocesses have timeouts and tree-kill; single-instance mutex; graceful shutdown; log rotation; DB integrity check at startup. Windows specifics: `pathlib`, long paths, `.gitattributes`, spaces/Unicode paths, antivirus file-lock retries.

## 23. UX principles
Dark IDE aesthetic: background `#090D16`, panels `#111827`, borders `#1F2937`, text `#E5E7EB`, accents `#38BDF8` and `#10B981`, danger `#F43F5E`, warning `#F59E0B`. Monospace for code/logs. Keyboard-first (`Ctrl+K`), accessible, never a silent spinner. Required surfaces: inception wizard (stack challenge, interview cards, footprint), tech radar, code map view (sandboxed viewer of the Trusted Map summary and graph), module DAG, gate chips, triage console, ADR browser, proposals inbox, mini status widget (tray). Original design only.

---

## 24. Standing Orders (Operational-phase module tasks; during Bootstrap `[BOOT M<id>]` micro-prompts, section 26 F1–F14 governs file targets, verification and commit messages)

1. Read this spec, `spikes/REPORT.md`, `tech-lock.json`, `.gladron_brain/Rules.md`, `docs/PROGRESS.md`, `docs/DECISIONS.md` and `docs/adr/` (those that exist) before writing code.
2. Write a short plan to `docs/plans/module-{n}.md` first, then implement.
3. Stay inside the module's scope. Do not start the next module. Do not refactor unrelated code.
4. **Versions:** never choose, recall or "update" a version from memory. Use `tech-lock.json`. If a needed component is missing, resolve it through the registries with the selection policy and record the evidence.
5. Never weaken, delete or skip a test to make something pass. Never edit protected paths or the frozen contract unless the module explicitly says so.
6. Never hardcode, print or commit secrets. Never use `shell=True`. Never disable TLS verification. Never push to a remote.
7. Everything that can fail has a timeout and an explicit error path. No silent `except: pass`. No stubs, `TODO` placeholders or empty bodies in delivered code.
8. Consult the Code Map (when it exists) before reading or grepping widely. Do not run commands that install agent configuration or git hooks for any tool.
9. Run `scripts/check.ps1` (ruff, mypy, pytest with coverage, bandit, pip-audit, semgrep/gitleaks when installed, frontend lint/tsc/vitest once the frontend exists) and fix every failure.
10. Do not claim success without evidence: paste the actual commands and the actual summary lines of their output into `docs/PROGRESS.md`.
11. If something cannot be verified (a CLI flag, a path, a version, a schema), mark it `UNVERIFIED`, state the safest assumption in `docs/DECISIONS.md`, and make it a configuration value.
12. Commit with `[GLADRON-MOD-{n}] <title>` on the module branch, write the Handoff file, then stop and report: what was built, what was verified, what is UNVERIFIED, what risks remain.
13. **Constrained-worker protocol (section 26) is mandatory** whenever the Worker is a fast/low-cost model: micro-prompts, the F1–F14 rules, `python scripts/check_stubs.py` before every completion claim, and the checkpoint report format.

---

## 25. Settings (`settings.toml` + `policy.toml`, safe defaults)

`max_attempts=5` (fixed) · `human_resume_attempts=3` · `module_timeout_minutes=45` · `verify_timeout_seconds=180` · `autonomy_mode="collaborative_partner"` · `auto_pilot=false` · `auto_pilot_max_modules=3` · `auto_slice=false` · `strict_mode=false` · `verify_sandbox="worktree"` · `merge_strategy="ff-only"` · `push_after_pass=false` · `outer_loop_ci=true` · `graph_provider="graphify"` · `graph_blast_depth=3` · `mutation_mode="warn"` · `red_team_mode="advisory"` · `ui_visual="auto"` · `preflight_llm="off"` · `min_release_age_days=14` · `techintel_refresh="24h"` · `research_allowlist=[…]` · `allowed_licenses=[…]` · `completion_signals=["commit","handoff","adapter"]` · `worker_priority=["agy_headless","mcp_file","gui_cdp","gui_uia"]` · `daily_budget_usd=…` · `notify=["toast"]` · `allowed_project_roots=[…]` · `protected_paths=[…]`.


---

## 26. Constrained-Worker Operating Protocol (the FLASH PROTOCOL)

This protocol exists because the Worker used to build Gladron may be a fast, cheap model (profile: **Gemini 3.8 Flash in Antigravity**). Measured weaknesses to design around: it drifts into laziness on large multi-file prompts (leaves `TODO`, `pass`, empty functions), it makes type mistakes under `mypy --strict` around Windows low-level APIs, and it degrades when asked to create five or more files at once. Strengths to exploit: speed, large context, generous quota, excellent obedience to razor-sharp, constrained instructions. Therefore the work is delivered as **atomic micro-prompts**, each verified by a deterministic command before the next one is issued.

### 26.1 Rules F1–F14 (they apply to every micro-prompt, verbatim)

- **F1 Single task.** Do only the current micro-prompt. Never anticipate or start the next one.
- **F2 Anti-stub (instant failure).** Any `TODO`, `FIXME`, `XXX`, `HACK`, `pass` as a function body, `...` as a function body, `raise NotImplementedError`, docstring-only function, silent `except ...: pass`, commented-out code, placeholder strings, or "implement later" text is an instant failure. Exemptions exist only for `Protocol`/`ABC` classes, `@abstractmethod` and `@overload`, plus the explicit pragma `# stubcheck: allow(<reason of at least 10 characters>)`, usable only where the prompt expressly permits it. Before claiming completion run `python scripts/check_stubs.py`; it must print `STUBCHECK OK`.
- **F3 File budget.** Create or modify only the files listed under *Target Files* (at most three, plus empty `__init__.py` files). If another file seems necessary, STOP and report; never edit it.
- **F4 Windows rules.** `pathlib.Path` everywhere; explicit `encoding="utf-8"` on every text open/read/write; generated text files use `\n` newlines (except `.ps1`/`.bat`); no string-built backslash paths; no `shell=True`, no `os.system`; no POSIX-only APIs (`os.fork`, `fcntl`, `signal.SIGKILL`, `os.getuid`); treat paths as case-insensitive and respect reserved device names; use `datetime.now(UTC)` and never `datetime.utcnow()`; never assume a path shorter than 260 characters is guaranteed.
- **F5 Typing.** `mypy --strict` clean; every function fully annotated; `from __future__ import annotations` at the top of every Python module; no `Any` without a justifying comment; no bare `# type: ignore` (only `# type: ignore[code]  # reason`, and only inside `core/winapi.py` or where the prompt allows). All Windows API access goes through `backend/app/core/winapi.py`.
- **F6 Error handling.** No bare `except`; no silent swallowing; every external call (subprocess, network, file lock) has a timeout; raise typed `GladronError` subclasses from `core/errors.py`; error messages never contain secrets.
- **F7 Tests.** Every implementation file ships with tests in the same micro-prompt. Tests assert real behavior (no `assert True`, no `skip`/`xfail`), are deterministic, use `tmp_path`, and never touch the network or the real Credential Manager unless marked `windows_only`/`external`.
- **F8 Verification.** Run the exact VERIFY command(s) in the terminal and paste the real output. On failure fix and re-run, at most 3 cycles; if still failing STOP and report the exact failure. **Never weaken tests, linters, mypy settings or the config to make a check pass.**
- **F9 No architecture decisions.** Use the exact names, signatures and layouts of the prompt and `docs/INTERFACES.md`. Never rename, never "improve" the design. If something is ambiguous, STOP and ask.
- **F10 Versions.** From `tech-lock.json` only (after Module 0 creates it). During Module 0 the spike tooling is exempt because the lock does not exist yet; product code is never exempt. Never choose a version from memory.
- **F11 Security.** Never print or log secrets; no real network in tests; never push; no installs outside the project virtual environment or an isolated tool environment; never run a third-party tool's installer that writes agent configuration or git hooks into the repository.
- **F12 Commit.** After green verification: `git add` only the target files; commit message `[BOOT M<id>] <title>`; never push.
- **F13 Report.** End with the CHECKPOINT REPORT (26.2) and then STOP.
- **F14 Context hygiene.** Read only the files listed under *Read first*; do not scan the whole repository; do not paste whole files back into the chat; keep the chat short.

### 26.2 Checkpoint report (exact format)

```text
CHECKPOINT REPORT <ID>
Files: <path> (<line count> lines) ...
Commands run:
> <command>
<last 15 lines of real output, verbatim>
Stub check: STUBCHECK OK | <violations>
Deviations from the prompt: none | <list>
UNVERIFIED items: none | <list>
Commit: <short sha> <message>
STOP - awaiting next micro-prompt.
```

### 26.3 Micro-prompt contract (what every micro-prompt in the pack contains)
`ID and title`, `Target Files`, `Read first`, `Objective and invariants`, exact file paths, exact class/function signatures and types, full error-handling contracts, Windows rules, the anti-stub rule, the VERIFY command, a Definition of Done, and the checkpoint instruction. The human issues the next micro-prompt only after verifying the checkpoint report against the Definition of Done (and spot-checking with `git diff --stat`).

### 26.4 Anti-weakening guards
`scripts/check_config_integrity.py` (created in M1.3) fails if `pyproject.toml` weakens mypy (strict off, `ignore_errors`, relaxed overrides), removes required ruff rule families, lowers the coverage threshold below 85, or adds test-skipping options. `scripts/check.ps1` runs it together with `check_stubs.py` on every run. Both scripts are protected paths for all later modules.
