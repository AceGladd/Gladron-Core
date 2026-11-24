# DECISIONS
Format per entry: `## D-<number> <title>` then Context / Decision / Alternatives / Consequences.
## D-001 Spike tooling is exempt from the tech lock
Context: tech-lock.json does not exist until Module 0 finishes. Decision: spike scripts may use unpinned packages inside `.venv-spikes` only; product code never may. Alternatives: pin from memory (rejected: stale). Consequences: spike versions are recorded in spikes/out/*.json.
## D-002 ContextSectionProvider.render(request) is final
Context: Master spec §8 had an early sketch of section provider rendering signatures with multiple arguments. Decision: `ContextSectionProvider.render(request: ContextRequest) -> Section | None` is final (supersedes the spec §8 sketch). Alternatives: Multiple arguments per provider (rejected: inflexible and harder to mock). Consequences: All section providers receive a single immutable `ContextRequest` object.
## D-003 UserActor location and export
Context: User authentication actor needs a home across memory services and API routers. Decision: `UserActor` lives in `memory/actor.py` and is re-exported from `memory/proposals.py`. Alternatives: Place in `core/types.py` (rejected: actor validation and auth rules belong to memory domain). Consequences: Importers can import from either module.
## D-004 In-house parser for ADR front matter
Context: ADR files require front matter parsing, but neither PyYAML nor ruamel.yaml is in `tech-lock.json`. Decision: The ADR front matter uses the in-house strict-subset parser (no YAML library in the tech lock). Alternatives: Add PyYAML silently (rejected: violates rule F10 and tech lock freeze). Consequences: Safe, deterministic, zero-dependency front matter parser.
## D-005 Memory demo implemented in Python
Context: The macro prompt mentioned a PowerShell `.ps1` demo script. Decision: The memory demo is `scripts/demo_memory.py` (Python, consistent with `demo_codemap.py` and `demo_orchestrator.py`) instead of the `.ps1` named in the macro prompt. Alternatives: PowerShell script (rejected: cross-platform execution and fixture re-use). Consequences: Direct execution in backend virtual environment across OS platforms.
## D-006 Section priorities for failure context and module spec
Context: Section order and truncation require numeric priorities. Decision: `FAILURE_CONTEXT` priority 15 and `MODULE_SPEC` priority 5 as listed in this pack. Alternatives: Unordered section dropping (rejected: unpredictable prompt degradation under budget). Consequences: Deterministic truncation under token budget pressure.
## D-007 OpenAI-compatible provider adapter, presets, and endpoint security
Context: Module 5 introduces LLM provider connectivity. Rather than custom drivers for each vendor, OpenAI-compatible REST endpoints provide a unified foundation across cloud providers (OpenAI, Groq) and local runtimes (Ollama, LM Studio).
Decision: We record the verified endpoints and compatibility characteristics as of 2026-11-01: (1) OpenAI: `https://api.openai.com/v1`, models `GET /models`, chat `POST /chat/completions`, auth `Authorization: Bearer <key>`; (2) Groq: `https://api.groq.com/openai/v1`, OpenAI-compatible completions and models, supports `response_format: {"type": "json_object"}`; (3) Ollama: `http://localhost:11434/v1`, keyless local runner; (4) LM Studio: `http://localhost:1234/v1`, keyless local runner. Differences handled: configurable max tokens parameter (`max_tokens` vs `max_completion_tokens`), keyless flag omitting authorization header, JSON mode via `response_format` and system prompt hint `Respond with valid JSON only.`, strict endpoint validation distinguishing canonical loopback from confirmed remote and blocking SSRF/metadata addresses and forbidden ports (8420). Alternatives: Heavyweight vendor-specific SDK wrappers (rejected: unnecessary dependencies and tech-lock violations). Consequences: A single resilient, typed adapter handles cloud and local OpenAI-compatible providers safely.
## D-008 Gemini API REST conventions and mapping
Context: Module 5 introduces direct Google Gemini API integration alongside OpenAI-compatible endpoints.
Decision: We record the verified Gemini REST API conventions as of 2026-11-01: (1) Base URL: `https://generativelanguage.googleapis.com/v1beta`; (2) Auth: Header `x-goog-api-key: <key>`. Avoid query parameter keys to prevent URL/log credential leakage; (3) Models: `GET /models` returns `{"models": [{"name": "models/<id>", "inputTokenLimit", "supportedGenerationMethods": [...]}]}`; filter by `generateContent` in `supportedGenerationMethods`, strip `models/` prefix, and map `inputTokenLimit` to `context_window`; (4) Generate: `POST /models/<id>:generateContent`, validate `<id>` against `^[A-Za-z0-9._-]{1,100}$`; (5) Roles: extract system messages to root `systemInstruction` (omitted if empty), map `assistant` to `model`, merge consecutive same-role messages; (6) JSON mode: `generationConfig.responseMimeType="application/json"` without sending raw schema; (7) Blocked completions: finish reasons like `SAFETY` or missing candidates raise `LLMBadRequest("blocked or empty completion: <finishReason>")`. Alternatives: Official Google GenAI SDK (rejected: heavy dependencies not in `tech-lock.json`). Consequences: Zero-dependency resilient HTTP integration using `ProviderHttp`.
## D-009 Anthropic Messages API conventions and pagination
Context: Module 5 introduces direct Anthropic Claude API integration.
Decision: We record the verified Anthropic REST API conventions as of 2026-11-08: (1) Base URL: `https://api.anthropic.com/v1`; (2) Auth: Header `x-api-key: <key>`, version header `anthropic-version: 2023-06-01` (overridable parameter); (3) Models: `GET /models` returns `{"data": [{"id", "display_name"}], "has_more", "last_id"}`; paginated via `?after_id=<last_id>` until `has_more` is false (capped at 5 pages); (4) Messages: `POST /messages`, system messages extracted to top-level `system` string (omitted if empty); (5) Alternation: `messages` requires strict role alternation starting with `user`; consecutive same-role turns are merged; assistant-first conversations raise `ValidationFailure`; (6) JSON mode: `json_schema` appends `Respond with a single valid JSON value and nothing else.` to the system text; (7) Content blocks: only `type: "text"` blocks are concatenated; empty text raises `LLMBadRequest("empty completion")`; `stop_reason` maps to `finish_reason`; `input_tokens` / `output_tokens` map to token usage. Alternatives: Anthropic Python SDK (rejected: violates tech lock freeze). Consequences: Zero-dependency resilient HTTP integration using `ProviderHttp`.

## D-010 Tailwind v4 Vite integration
Context: Gladron Core frontend uses Tailwind CSS v4 (`tailwindcss@4.3.3`) with Vite (`vite@8.3.4`).
Decision: We record the verified Tailwind v4 Vite setup as of 2026-11-08 per official Tailwind CSS documentation (`https://tailwindcss.com/docs/installation/framework-guides/vite`):
1. In `vite.config.ts`, include the `@tailwindcss/vite` plugin (`@tailwindcss/vite@4.3.3`).
2. In CSS entry (`src/styles/tokens.css`), include `@import "tailwindcss";` without requiring legacy `postcss.config.js` or `tailwind.config.js`.
3. To support TypeScript-aware ESLint while leveraging native TypeScript 7 compilation, `@typescript/typescript6@6.0.2` provides programmatic compiler APIs side-by-side with TypeScript 7 native binaries.
Alternatives: PostCSS-only Tailwind integration or Tailwind v3 configuration files (rejected: Tailwind v4 official standard uses the dedicated Vite plugin).
Consequences: Fast native Vite bundling with zero legacy configuration files.

## D-011 Monaco Editor local loading and worker bundling with Vite
Context: Rule U4 mandates zero CDN requests for sensitive source code and verification artifacts in Monaco Editor.
Decision: We bundle `monaco-editor` locally and configure `@monaco-editor/react` via `loader.config({ monaco })`. Workers are bundled directly using Vite's native Web Worker support (`?worker` syntax) for `editor.worker`, `json.worker`, `css.worker`, `html.worker`, and `ts.worker` per Monaco Editor ESM integration guidelines (`https://github.com/microsoft/monaco-editor/blob/main/docs/integrate-esm.md#using-vite`) and Vite worker documentation (`https://vite.dev/guide/features.html#web-workers`). `self.MonacoEnvironment.getWorker` dynamically instantiates the appropriate worker without network requests or external CDN dependencies.
Alternatives: Rely on default CDN unpkg/jsdelivr assets in `@monaco-editor/loader` (rejected: violates offline rule and U4 network isolation).
Consequences: Self-contained, offline-capable code and diff editing with full syntax highlighting and language worker support.

## D-012 Playwright routeWebSocket WebSocket mocking without external ws package
Context: In Playwright E2E smoke tests (M11.18), we need to mock both `/api/**` HTTP endpoints and `/ws/stream` WebSocket connection. However, the `ws` npm package is not in `tech-lock.json`.
Decision: We use Playwright's native `page.routeWebSocket` (documented at `https://playwright.dev/docs/mock#mock-web-sockets`) to intercept and simulate WebSocket traffic directly inside the browser context with zero additional dependencies.
Alternatives: Introduce `ws` package (rejected: violates Rule F10 and tech lock freeze).
Consequences: Self-contained, dependency-free Playwright test harness running against Vite preview.

## D-013 Browser window launcher hierarchy and pywebview exclusion
Context: Gladron Core requires an application window for the desktop UI panel on Windows 11.
Decision: The launcher prioritizes Edge application mode (`msedge --app=...`), then Chrome application mode (`chrome --app=...`), falling back to the user's default browser. `pywebview` was rejected because it is not in `tech-lock.json` and introduces unpinned native DLLs.
Alternatives: Include `pywebview` or Electron wrapper (rejected: violates Rule F10 and tech-lock freeze).
Consequences: Zero-dependency lightweight app window leveraging existing system browser engines.

## D-014 Authentication token delivery via URL fragment
Context: The frontend single-page application requires the per-launch bearer token to authenticate REST and WebSocket requests immediately upon launch.
Decision: The launcher passes the token via the URL fragment `#token=<secret>`. Fragments are never transmitted in HTTP request headers to the server, never logged in access logs, and can be read client-side via `window.location.hash` before immediately clearing the hash with `history.replaceState`.
Alternatives: Query parameters (rejected: leaks into server access logs and browser history) or unauthenticated initial bootstrap endpoint (rejected: opens a local timing attack window).
Consequences: Safe, ephemeral token bootstrapping for local desktop client.

## D-015 Production flag in __main__.py
Context: Running `python -m app` needs a clear distinction between development mode (with hot-reload) and production mode.
Decision: The `--production` flag triggers `create_production_app` with full production lifespan, reconciliation, and static asset serving, while omitting the flag allows developer mode.
Alternatives: Environment variable only (rejected: CLI flag is more explicit and discoverable).
Consequences: Deterministic startup across automated scripts and interactive shells.

## D-016 Doctor diagnostic catalog identification scheme
Context: The diagnostic health check engine requires stable, unique identifiers across core, project, and tool categories.
Decision: Catalog ids follow `<category>.<subsystem>` dot-delimited hierarchical naming (e.g. `runtime.python`, `brain.health`, `techlock.drift`, `tools.graphify`).
Alternatives: Integer error codes (rejected: non-mnemonic and hard to filter via `--only`).
Consequences: Predictable check targeting across CLI, API, and automated test runners.

## D-017 System tray emergency stop two-step confirmation
Context: The system tray icon provides an "Emergency Stop" action to halt all background workers and runners.
Decision: Triggering emergency stop requires a two-step confirmation (first click prompts confirmation or switches tray state to confirm; second click executes kill) to prevent accidental halts.
Alternatives: Single-click instant abort (rejected: accidental mouse clicks would abort long-running attempts).
Consequences: Safe operational control from the Windows taskbar.

## D-018 Official OpenAI-compatible provider base URLs and brand catalog
Context: Module 14.2 expands the built-in LLM provider catalog to 10 ordered brands (`anthropic`, `openai`, `gemini`, `deepseek`, `xai`, `mistral`, `qwen`, `groq`, `openrouter`, `ollama`) with unified `llm.<id>` vault keys and adds OpenAI-compatible presets for DeepSeek, xAI, Mistral AI, Alibaba Qwen, and OpenRouter.
Decision: We record the verified official OpenAI-compatible API base URLs and documentation references retrieved on 2026-11-10:
1. DeepSeek (`deepseek`): `https://api.deepseek.com/v1` — documented at `https://api-docs.deepseek.com/` (retrieved 2026-11-10; DeepSeek API supports both `https://api.deepseek.com` and `https://api.deepseek.com/v1` for OpenAI compatibility).
2. xAI · Grok (`xai`): `https://api.x.ai/v1` — documented at `https://docs.x.ai/docs/api-reference` (retrieved 2026-11-10).
3. Mistral AI (`mistral`): `https://api.mistral.ai/v1` — documented at `https://docs.mistral.ai/api/` (retrieved 2026-11-10).
4. Alibaba · Qwen (`qwen`): `https://dashscope-intl.aliyuncs.com/compatible-mode/v1` — documented at `https://www.alibabacloud.com/help/en/model-studio/developer-reference/compatibility-of-openai-with-dashscope` (retrieved 2026-11-10).
5. OpenRouter (`openrouter`): `https://openrouter.ai/api/v1` — documented at `https://openrouter.ai/docs/quick-start` (retrieved 2026-11-10).
Alternatives: Separate custom HTTP adapters for each vendor (rejected: all five expose standard OpenAI `/models` and `/chat/completions` endpoints with Bearer authentication).
Consequences: All 10 brands are registered in display order in `build_providers` with `confirmed_remote=True` for remote presets, automatic one-time vault migration from legacy `<id>` to `llm.<id>`, and live model filtering that keeps only chat/completion-capable models.

## D-019 Built-in declarative CLI manifests for cataloged coding CLIs
Context: `workers/cli_catalog.py` surfaces 6 coding CLIs (`antigravity`, `claude_code`, `gemini_cli`, `codex`, `opencode`, `aider`), but previously only `agy_headless` and user-authored custom TOML manifests were registered in `AdapterRegistry`.
Decision: Register built-in declarative `CliManifest` defaults in `backend/app/workers/builtin_clis.py` for `claude_code`, `gemini_cli`, `codex`, `opencode`, and `aider` using standard non-interactive prompt flags and `model_flag` support (`--model` / `-m`). Any CLI flag not locally installed/verified on this host (`claude`, `codex`, `aider`) is marked overridable by placing a custom TOML manifest with the same `name` in `%LOCALAPPDATA%\Gladron\custom_clis\`, which always takes precedence over built-in defaults.
Alternatives: Require every user to hand-author a TOML manifest for well-known coding CLIs (rejected: breaks zero-config onboarding).
Consequences: Selecting any installed coding CLI in Settings immediately resolves to a real `WorkerAdapter` in `AdapterRegistry` without manual manifest authoring.

## D-020 Antigravity CLI native stream-json, watchdog, and PreToolUse firewall
Context: Silent runaway tool loops, unbounded file reads, and coarse-grained timeouts wasted Antigravity quota without structured visibility.
Decision: Standardize `AntigravityCliProvider` on native `agy.EXE` `--output-format stream-json --add-dir ... --effort ...`, attach `StreamJsonWatchdog` for real-time loop/thrash/stall/output-cap termination, and enforce `.agents/hooks.json` via `agy_pre_tool_guard.py`, `agy_invocation_breaker.py` (CORVUS 3-denial cap), and `cmd_filter.py`. Quota reporting follows `limit` honesty: unreadable/stale telemetry is explicitly reported as `Quota: Unknown`, never `0%`.
Alternatives: Rely on outer wall-clock timeouts only (rejected: burns tokens before timeout).
Consequences: Deterministic 0-token protection against loops, subagent token explosions, and blind quota exhaustion.

## D-021 Fail-closed zero-token pre-flight and Hard-Stop retry approval
Context: Automatic multi-attempt retries on broken environments or verification failures silently burned user token budgets.
Decision: Every task execution runs deterministic 0-token `run_preflight_check()` before any LLM call (`PREFLIGHT_BLOCKED` on broken hooks/MCP/worktree/binary), and `AutonomousTaskLoop` defaults to `require_retry_approval=True` — halting on failure (`halted_awaiting_retry_approval`) with full error summary until the user explicitly approves via `POST /api/projects/{project_id}/chats/{chat_id}/tasks/{task_id}/retry-approval`.
Alternatives: Keep automatic 3-attempt retry loops enabled by default (rejected: violates user budget sovereignty).
Consequences: Zero unapproved retry token spend while preserving explicit one-click retry/abort control.

## D-022 Brain V3.15 mastery, ReFold K=8 cache stability, and 5-tool eager MCP split
Context: Per-turn context rewrites broke 5-minute provider prefix caches, large MCP schemas bloated system prompts, and stale/unverified lessons degraded retrieval precision.
Decision: Adopt ReFold K=8 monotonic prefix compilation with `CacheLint`, TR+EN FTS5 `PassageRetriever` (ACK gate + SHA-256 freshness), `LessonStore` (fail-closed secret rejection, 3-session confirmation, dead-weight demotion), 0-token `memory_audit.py` + `brain_selftest.py`, and a 5-tool eager MCP surface (`<=2,200` tokens) with model-routed `gladron_edit` (automatic syntax-error revert) and SQLite FTS5 `OutputExternalizer`.
Alternatives: Full-context rewrites and 15+ eager MCP tools (rejected: destroys prefix cache hit rate and bloats every turn).
Consequences: Stable prefix cache reuse, surgical self-reverting edits, and measurable offline Brain hygiene.

## D-023 Exhaustive unlimited-time 5-Tier Deep Scan replacing blind AI-dispatching scans
Context: The previous Self-Update "Deep System Scan" button immediately dispatched an AI chat prompt without running deterministic structural or functional probes first.
Decision: Implement an asynchronous, cancellable, unlimited-time 5-Tier `DeepScanManager` (`T1_WIRING` AST + routes + stubcheck, `T2_SUBSYSTEMS` 16 real-input→real-output sandbox probes, `T3_LIBRARIES_TOOLS` every locked package + binary, `T4_CLI_HOOKS` `agy.EXE` + hooks/MCP, `T5_LIVE_MODELS` opt-in canary per model) exposed via `/api/doctor/deep-scan/*` and mounted directly in the Main Panel, Self-Update Workspace, and Settings Doctor tab. AI repair dispatch requires explicit user confirmation.
Alternatives: Keep 120s synchronous doctor checks or blind AI prompts (rejected: misses wiring/runtime defects and wastes tokens).
Consequences: Deterministic 0-token proof of full-system health with copyable targeted Fix Prompts for any failure.

## D-024 Release sanitizer and asset provenance

The browser build uses DOMPurify 3.5.0 for the workspace and Monaco. Vite replaces Monaco 0.57.0's bundled sanitizer with an isolated instance of the pinned package. The production build checks this substitution. The advisory fixes are documented in [GHSA-qm7q-q8h9-jg8q](https://github.com/advisories/GHSA-qm7q-q8h9-jg8q) and [GHSA-hrxw-jjj6-2g2j](https://github.com/advisories/GHSA-hrxw-jjj6-2g2j).

Original project source uses MIT. The public history retains the OFL font distributions. Generic Lucide icons and a newly generated completion cue replace the Zed graphics and audio in the current release. Asset terms are listed in [Third-party notices](../THIRD_PARTY_NOTICES.md).
