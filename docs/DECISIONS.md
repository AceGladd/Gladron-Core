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
