# Gladron Core Specification Conformance Matrix

This matrix tracks implementation and verification coverage for all requirements
defined in `GLADRON_MASTER_SPEC.md` and `docs/ws-events.md`.

| Requirement | Implemented in | Test | Status |
| :--- | :--- | :--- | :--- |
| **E:attempt_started**: `attempt_started` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:command**: `command` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:cost_update**: `cost_update` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:decision_required**: `decision_required` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:finding**: `finding` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:gate_finished**: `gate_finished` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:gate_started**: `gate_started` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:halt_report_ready**: `halt_report_ready` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:map_status**: `map_status` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:module_status_changed**: `module_status_changed` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:notification**: `notification` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:preflight_result**: `preflight_result` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:project_created**: `project_created` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:project_updated**: `project_updated` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:proposal_created**: `proposal_created` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:run_state_changed**: `run_state_changed` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:runner_error**: `runner_error` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:slice_applied**: `slice_applied` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:telemetry_updated**: `telemetry_updated` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:verification_finished**: `verification_finished` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_all_21_event_types_registered` | OK |
| **E:worker_output**: `worker_output` | `backend/app/core/event_schema.py`, `backend/app/core/event_log.py` | `backend/tests/test_event_schema_control.py::test_worker_output_truncation_and_redaction` | OK |
| **F1**: F1 Single task.** Do only the current micro-prompt. Never anticipate or start the next one. | - | - | NA |
| **F2**: F2 Anti-stub (instant failure).** Any `TODO`, `FIXME`, `XXX`, `HACK`, `pass` as a function body, `...` as a function bod | `scripts/check_stubs.py`, `backend/app/pipeline/gates/g0.py` | `backend/tests/test_g0_stubs_arch.py::test_stub_scanner_parity_with_check_stubs` | OK |
| **F3**: F3 File budget.** Create or modify only the files listed under *Target Files* (at most three, plus empty `__init__.py` f | `backend/app/pipeline/gates/g0_scope.py` | `backend/tests/test_g0_scope.py::test_check_scope_and_protected_exemptions` | OK |
| **F4**: F4 Windows rules.** `pathlib.Path` everywhere; explicit `encoding="utf-8"` on every text open/read/write; generated text | `backend/app/core/winapi.py`, `backend/app/pipeline/gates/g1_build.py` | `backend/tests/test_winapi.py`, `backend/tests/test_g1_g2.py` | OK |
| **F5**: F5 Typing.** `mypy --strict` clean; every function fully annotated; `from __future__ import annotations` at the top of e | `backend/app/pipeline/gates/g1_build.py` | `backend/tests/test_g1_g2.py` | OK |
| **F6**: F6 Error handling.** No bare `except`; no silent swallowing; every external call (subprocess, network, file lock) has a | `backend/app/core/errors.py` | `backend/tests/test_errors_types.py` | OK |
| **F7**: F7 Tests.** Every implementation file ships with tests in the same micro-prompt. Tests assert real behavior (no `assert | `backend/app/pipeline/gates/g0_anticheat.py`, `backend/app/pipeline/gates/g2_tests.py` | `backend/tests/test_g0_anticheat.py::test_cheat_empty_body`, `backend/tests/test_g1_g2.py` | OK |
| **F8**: F8 Verification.** Run the exact VERIFY command(s) in the terminal and paste the real output. On failure fix and re-run, | `backend/app/pipeline/verifier.py` | `backend/tests/test_verifier.py` | OK |
| **F9**: F9 No architecture decisions.** Use the exact names, signatures and layouts of the prompt and `docs/INTERFACES.md`. Neve | `backend/app/pipeline/gates/g6_audit.py` | `backend/tests/test_g6_audit.py` | OK |
| **F10**: F10 Versions.** From `tech-lock.json` only (after Module 0 creates it). During Module 0 the spike tooling is exempt beca | `backend/app/techintel/tech_lock.py`, `backend/app/pipeline/gates/g5_sca.py` | `backend/tests/test_tech_lock.py`, `backend/tests/test_g5_sca.py` | OK |
| **F11**: F11 Security.** Never print or log secrets; no real network in tests; never push; no installs outside the project virtua | `backend/app/core/redactor.py`, `backend/app/core/git_guard.py` | `backend/tests/test_redactor.py`, `backend/tests/test_git_guard.py` | OK |
| **F12**: F12 Commit.** After green verification: `git add` only the target files; commit message `[BOOT M<id>] <title>`; never pu | `backend/app/git/repo.py`, `backend/app/core/git_guard.py` | `backend/tests/test_git_guard.py`, `backend/tests/test_git_repo.py` | OK |
| **F13**: F13 Report.** End with the CHECKPOINT REPORT (26.2) and then STOP. | - | - | NA |
| **F14**: F14 Context hygiene.** Read only the files listed under *Read first*; do not scan the whole repository; do not paste who | - | - | NA |
| **G0**: **G0 Policy/anti-cheat/architecture** | `backend/app/pipeline/gates/g0.py`, `backend/app/pipeline/gates/g0_anticheat.py`, `backend/app/pipeline/gates/g0_scope.py` | `backend/tests/test_g0_anticheat.py`, `backend/tests/test_g0_scope.py`, `backend/tests/test_g0_stubs_arch.py` | OK |
| **G1**: **G1 Build/lint/types** | `backend/app/pipeline/gates/g1_build.py` | `backend/tests/test_g1_g2.py` | OK |
| **G2**: **G2 Tests** | `backend/app/pipeline/gates/g2_tests.py` | `backend/tests/test_g1_g2.py` | OK |
| **G2M**: **G2M Mutation check** | `backend/app/pipeline/gates/g2m_mutation.py` | `backend/tests/test_g2m.py` | OK |
| **G2R**: **G2R Regression shield** | `backend/app/pipeline/gates/g2r_regression.py` | `backend/tests/test_g2r.py` | OK |
| **G3**: **G3 SAST** | `backend/app/pipeline/gates/g3_sast.py` | `backend/tests/test_g3_sast.py` | OK |
| **G4**: **G4 Secrets** | `backend/app/pipeline/gates/g4_secrets.py` | `backend/tests/test_g4_secrets.py` | OK |
| **G5**: **G5 SCA + supply chain** | `backend/app/pipeline/gates/g5_sca.py` | `backend/tests/test_g5_sca.py` | OK |
| **G6**: **G6 Spec/ADR audit** | `backend/app/pipeline/gates/g6_audit.py` | `backend/tests/test_g6_audit.py` | OK |
| **G6R**: **G6R Red team** | `backend/app/pipeline/gates/g6r_redteam.py` | `backend/tests/test_g6r.py` | OK |
| **G7**: **G7 UI visual** | `backend/app/pipeline/gates/g7_ui.py` | `backend/tests/test_g7_ui.py`, `backend/tests/test_ui_visual.py` | OK |
| **G8**: **G8 SBOM & license** | `backend/app/pipeline/gates/g8_sbom.py` | `backend/tests/test_g8_sbom.py` | OK |
| **P0**: **P0 Preflight** | `backend/app/llm/preflight.py` | `backend/tests/test_preflight.py` | OK |
| **S0**: 0. Glossary (use these exact words everywhere: code, DB, UI, prompts) | - | - | NA |
| **S1**: 1. Product summary | - | - | NA |
| **S2**: 2. Technology policy (dynamic, never from memory) | `backend/app/techintel/tech_lock.py`, `backend/app/techintel/dependency_profile.py` | `backend/tests/test_tech_lock.py`, `backend/tests/test_dependency_profile.py` | OK |
| **S3**: 3. Architecture | - | - | NA |
| **S4**: 4. Two phases of existence | - | - | NA |
| **S5**: 5. Project lifecycle | `backend/app/core/orchestrator.py` | `backend/tests/test_orchestrator.py`, `backend/tests/e2e/test_full_flow.py` | OK |
| **S6**: 6. Canonical state model (these names are final — do not invent synonyms) | `backend/app/core/state_machine.py`, `backend/app/core/fsm_store.py` | `backend/tests/test_state_machine.py`, `backend/tests/test_fsm_store.py` | OK |
| **S6.1**: 6.1 RunState (per project, owned by the orchestrator) | `backend/app/core/state_machine.py`, `backend/app/core/enums.py` | `backend/tests/test_state_machine.py`, `backend/tests/test_enums_ids.py` | OK |
| **S6.2**: 6.2 ModuleStatus | `backend/app/core/state_machine.py`, `backend/app/core/enums.py` | `backend/tests/test_state_machine.py`, `backend/tests/test_enums_ids.py` | OK |
| **S6.3**: 6.3 Allowed transitions (anything else raises `IllegalTransition`) | `backend/app/core/state_machine.py` | `backend/tests/test_state_machine.py` | OK |
| **S6.4**: 6.4 Counters (never conflate them) | `backend/app/core/orchestrator.py`, `backend/app/core/state_machine.py` | `backend/tests/test_orchestrator.py`, `backend/tests/test_state_machine.py` | OK |
| **S7**: 7. Worker Adapter contract | `backend/app/workers/base.py`, `backend/app/workers/registry.py` | `backend/tests/test_workers_base_registry.py` | OK |
| **S8**: 8. Context injection protocol | `backend/app/memory/context_builder.py`, `backend/app/memory/rules.py` | `backend/tests/test_context_builder.py`, `backend/tests/test_rules.py` | OK |
| **S9**: 9. Code Intelligence Engine (the Code Map) | `backend/app/codemap/service.py`, `backend/app/codemap/provider.py` | `backend/tests/test_codemap_service.py`, `backend/tests/test_codemap_provider.py` | OK |
| **S9.1**: 9.1 Provider abstraction | `backend/app/codemap/provider.py` | `backend/tests/test_codemap_provider.py` | OK |
| **S9.2**: 9.2 Hardening (non-negotiable) | `backend/app/codemap/graphify_provider.py`, `backend/app/codemap/service.py` | `backend/tests/test_graphify_provider.py` | OK |
| **S9.3**: 9.3 Trusted vs Worker Map | `backend/app/codemap/service.py` | `backend/tests/test_codemap_service.py` | OK |
| **S9.4**: 9.4 What the Brain does with the map (all deterministic) | `backend/app/codemap/service.py`, `backend/app/codemap/selection.py` | `backend/tests/test_codemap_service.py`, `backend/tests/test_selection.py` | OK |
| **S9.5**: 9.5 Worker-facing instructions (inside the generated rules block) | `backend/app/memory/mirror.py` | `backend/tests/test_mirror.py` | OK |
| **S10**: 10. Version Intelligence & Supply Chain | `backend/app/techintel/research.py`, `backend/app/techintel/tech_lock.py` | `backend/tests/test_research.py`, `backend/tests/test_tech_lock.py` | OK |
| **S10.1**: 10.1 Live data sources (allowlisted domains, caching with TTL/ETag, offline mode flags staleness) | `backend/app/techintel/research.py` | `backend/tests/test_research.py` | OK |
| **S10.2**: 10.2 `tech-lock.json` (schema v1) | `backend/app/techintel/tech_lock.py` | `backend/tests/test_tech_lock.py` | OK |
| **S10.3**: 10.3 Dependency Profile and verdict | `backend/app/techintel/dependency_profile.py` | `backend/tests/test_dependency_profile.py` | OK |
| **S10.4**: 10.4 Dependency flow (the Worker cannot add dependencies silently) | `backend/app/techintel/flow.py` | `backend/tests/test_dependency_flow.py` | OK |
| **S10.5**: 10.5 Research client | `backend/app/techintel/research.py` | `backend/tests/test_research.py` | OK |
| **S10.6**: 10.6 Technology radar (keeps everything current) | `backend/app/techintel/radar.py` | `backend/tests/test_radar.py` | OK |
| **S11**: 11. Inception phase | `backend/app/llm/inception.py`, `backend/app/llm/inception_interview.py` | `backend/tests/test_inception.py`, `backend/tests/test_inception_interview.py` | OK |
| **S12**: 12. Contract-first freeze and ARR | `backend/app/llm/contracts.py`, `backend/app/llm/contract_tests.py` | `backend/tests/test_contracts.py`, `backend/tests/test_contract_tests.py` | OK |
| **S13**: 13. Handoff contract and completion detection | `backend/app/git/completion.py`, `backend/app/core/steps_work.py` | `backend/tests/test_completion.py` | OK |
| **S14**: 14. Git workflow and push policy | `backend/app/git/repo.py`, `backend/app/core/git_guard.py` | `backend/tests/test_git_repo.py`, `backend/tests/test_git_guard.py` | OK |
| **S15**: 15. Verification pipeline (DevSecOps inner loop) | `backend/app/pipeline/verifier.py`, `backend/app/pipeline/devsecops.py` | `backend/tests/test_verifier.py`, `backend/tests/test_default_gates.py` | OK |
| **S16**: 16. Retry ladder and circuit breaker | `backend/app/core/ladder.py` | `backend/tests/test_ladder.py` | OK |
| **S17**: 17. Dynamic auto-slice | `backend/app/llm/slicer.py` | `backend/tests/test_slicer.py` | OK |
| **S18**: 18. Human triage console and override | `backend/app/core/triage.py`, `backend/app/core/halt_report.py` | `backend/tests/test_triage.py`, `backend/tests/test_halt_report.py` | OK |
| **S19**: 19. Memory system (`.gladron_brain`) | `backend/app/memory/brain_store.py`, `backend/app/memory/rules.py` | `backend/tests/test_brain_store.py`, `backend/tests/test_rules.py` | OK |
| **S20**: 20. Security model | `backend/app/core/security.py`, `backend/app/core/redactor.py` | `backend/tests/test_middleware.py`, `backend/tests/test_redactor.py` | OK |
| **S21**: 21. Cost and quota governance | `backend/app/core/orchestrator.py`, `backend/app/llm/router.py` | `backend/tests/audit/test_fsm_and_races.py` | OK |
| **S22**: 22. Reliability and recovery | `backend/app/core/orchestrator.py`, `backend/app/pipeline/verifier.py` | `backend/tests/audit/test_chaos.py`, `backend/tests/audit/test_performance.py` | OK |
| **S23**: 23. UX principles | - | - | NA |
| **S24**: 24. Standing Orders (Operational-phase module tasks; during Bootstrap `[BOOT M<id>]` micro-prompts, section 26 F1–F14 go | - | - | NA |
| **S25**: 25. Settings (`settings.toml` + `policy.toml`, safe defaults) | `backend/app/core/config.py` | `backend/tests/test_config.py` | OK |
| **S26**: 26. Constrained-Worker Operating Protocol (the FLASH PROTOCOL) | `scripts/check_stubs.py`, `AGENTS.md` | `scripts/tests/test_check_stubs.py` | OK |
| **S26.1**: 26.1 Rules F1–F14 (they apply to every micro-prompt, verbatim) | `scripts/check_stubs.py`, `AGENTS.md` | `scripts/tests/test_check_stubs.py` | OK |
| **S26.2**: 26.2 Checkpoint report (exact format) | - | - | NA |
| **S26.3**: 26.3 Micro-prompt contract (what every micro-prompt in the pack contains) | - | - | NA |
| **S26.4**: 26.4 Anti-weakening guards | `backend/app/pipeline/gates/g0_anticheat.py` | `backend/tests/test_g0_anticheat.py` | OK |
| **T1**: **T1 Prompt injection** (diffs, logs, web pages, comments, research pages, graph content) | `backend/app/llm/prompts.py`, `backend/app/pipeline/verifier.py` | `backend/tests/security/test_input_attacks.py` | OK |
| **T2**: **T2 Reward hacking** | `backend/app/pipeline/gates/g0_anticheat.py`, `backend/app/pipeline/stubs.py` | `backend/tests/security/test_worker_attacks.py` | OK |
| **T3**: **T3 Secret leakage** | `backend/app/core/redactor.py`, `backend/app/api/vault.py` | `backend/tests/security/test_web_attacks.py` | OK |
| **T4**: **T4 Local web attacks** | `backend/app/core/middleware.py`, `backend/app/core/auth.py` | `backend/tests/security/test_web_attacks.py` | OK |
| **T5**: **T5 Memory poisoning** | `backend/app/memory/brain_store.py`, `backend/app/memory/actor.py` | `backend/tests/security/test_data_attacks.py` | OK |
| **T6**: **T6 Supply chain** | `backend/app/techintel/quarantine.py`, `backend/app/pipeline/gates/g5_sca.py` | `backend/tests/security/test_supply_chain.py` | OK |
| **T7**: **T7 Runaway cost/loops** | `backend/app/core/orchestrator.py`, `backend/app/llm/router.py` | `backend/tests/audit/test_fsm_and_races.py` | OK |
| **T8**: **T8 Destructive Worker actions** | `backend/app/workers/generic_cli.py`, `backend/app/git/repo.py` | `backend/tests/security/test_worker_attacks.py` | OK |
| **T9**: **T9 Path traversal / command injection** | `backend/app/core/paths.py`, `backend/app/core/safe_exec.py` | `backend/tests/security/test_input_attacks.py` | OK |
| **T10**: **T10 SSRF via custom endpoints / research fetcher** | `backend/app/techintel/research.py`, `backend/app/llm/providers/openai_compat.py` | `backend/tests/security/test_data_attacks.py` | OK |
| **T11**: **T11 History tampering** | `backend/app/core/event_log.py` | `backend/tests/security/test_data_attacks.py` | OK |
| **T12**: **T12 Code Map poisoning / tool supply chain** | `backend/app/codemap/blast_radius.py`, `backend/app/codemap/graphify_provider.py` | `backend/tests/audit/test_chaos.py` | OK |
| **T13**: **T13 Hallucinated facts about the world** | `backend/app/techintel/tech_lock.py`, `backend/app/techintel/resolver.py` | `backend/tests/security/test_supply_chain.py` | OK |
| **T14**: **T14 Malicious install scripts / native builds** | `backend/app/techintel/quarantine.py`, `backend/app/core/winapi.py` | `backend/tests/security/test_supply_chain.py` | OK |

## Summary

| Status | Count |
| :--- | :--- |
| OK | 97 |
| PARTIAL | 0 |
| MISSING | 0 |
| NA | 11 |
| UNASSESSED | 0 |
| **Total** | **108** |

## Incomplete Requirements

No incomplete requirements.
