# Gladron Core Operations Runbook

This runbook provides actionable troubleshooting procedures for common runtime incidents and operational failures.

## Run is halted (max attempts)
- **Symptoms**: Run state transitions to `HALTED_MAX_ATTEMPTS`; an urgent notification is emitted; triage console opens with diagnostic options.
- **Check**:
  - Run `python .gladron_brain/scripts/doctor.py --quick` to inspect project status.
  - Inspect the diagnostic halt report written to `%LOCALAPPDATA%\Gladron\projects\<project_id>\brain\halt-reports\`.
- **Fix**:
  - Review the forensic loop analysis and failure fingerprints in the triage console.
  - Send corrective guidance to the Worker using Whisper via the control endpoint (`POST /api/projects/{pid}/control/whisper`).
  - Alternatively, trigger Time Machine (`POST /api/projects/{pid}/control/time_machine`) to rewind to an earlier ladder level, or edit the module prompt with `edit_module_and_retry`.
- **When to stop and ask for help**: Stop if the Worker fails after two consecutive manual whisper interventions, or if the module requirements violate a frozen contract.

## Run is blocked (infra)
- **Symptoms**: Project run state transitions to `BLOCKED_INFRA`; worker process fails to start or external commands exit unexpectedly.
- **Check**:
  - Run `python .gladron_brain/scripts/doctor.py --only tools.python tools.git` to verify runtime prerequisites.
  - Check process execution logs under `%LOCALAPPDATA%\Gladron\logs\`.
- **Fix**:
  - Verify that Git and Python interpreters are accessible on PATH.
  - Clear stuck processes or locked temporary directories under `%LOCALAPPDATA%\Gladron\worktrees\`.
  - Issue a resume command via `POST /api/projects/{pid}/control/resume` to resume the attempt.
- **When to stop and ask for help**: Stop if filesystem permissions prevent worktree creation or disk corruption is suspected.

## Provider quota reached
- **Symptoms**: Project run state transitions to `PAUSED`; backend logs report HTTP 429 or provider rate limit exhaustion.
- **Check**:
  - Run `python .gladron_brain/scripts/doctor.py --only api.bind` to confirm API availability.
  - Review provider logs in the telemetry dock for quota exhaustion details.
- **Fix**:
  - Rotate or update provider API credentials in the Settings modal (`POST /api/vault/key`).
  - Wait for the provider rate limit cooldown window to expire.
  - Resume execution via `POST /api/projects/{pid}/control/resume`.
- **When to stop and ask for help**: Stop if provider quotas are depleted across all configured backup keys.

## Backend crashed or PC rebooted
- **Symptoms**: Backend service is unreachable; UI indicates disconnected state; orphan worktrees remain.
- **Check**:
  - Check startup prerequisites with `powershell -File scripts/start_gladron.ps1 -DryRun`.
  - Check database and event integrity with `python .gladron_brain/scripts/doctor.py`.
- **Fix**:
  - Launch Gladron Core using `scripts\start_gladron.bat`.
  - The startup lifespan automatically invokes `reconcile_all()`, purges orphaned worktrees, and resumes the interrupted attempt.
- **When to stop and ask for help**: Stop if the event log hash chain fails verification (`integrity_alert`) or SQLite database reports corruption.

## Antigravity updated and the adapter stopped working
- **Symptoms**: Worker adapter fails to connect; CDP port 9222 is unresponsive or CLI flags are rejected.
- **Check**:
  - Execute adapter unit tests: `python -m pytest backend/tests/test_agy_headless.py -v`.
  - Check whether the Antigravity executable signature or CLI arguments changed.
- **Fix**:
  - Switch `worker_priority` in settings to fallback adapters (e.g. `generic_cli` or `gui_uia`).
  - Update adapter manifest configuration to match the updated CLI flags.
- **When to stop and ask for help**: Stop if Antigravity introduces breaking IPC protocol changes that require a new adapter driver.

## Graphify schema or version changed
- **Symptoms**: Code map build yields `degraded: true` with notes indicating schema version incompatibility.
- **Check**:
  - Run `python .gladron_brain/scripts/doctor.py --only codemap.freshness`.
  - Inspect `spikes/REPORT.md` for the pinned schema specification.
- **Fix**:
  - Ensure the isolated tool environment contains the pinned Graphify version recorded in `tech-lock.json`.
  - Trigger a clean code map regeneration using `POST /api/codemap/refresh`.
- **When to stop and ask for help**: Stop if the upstream Graphify release modifies the AST output format in a backwards-incompatible manner.

## Tech-lock drift or a radar proposal
- **Symptoms**: `gladron doctor` reports a `techlock.drift` warning; Tech Radar view shows pending update proposals.
- **Check**:
  - Run `python .gladron_brain/scripts/doctor.py --only techlock.drift`.
  - Query current updates via `GET /api/techintel/updates`.
- **Fix**:
  - Review security advisory evidence and changelogs in the Tech Radar view.
  - Approve the proposal and create an automated maintenance module via `POST /api/techintel/maint`.
- **When to stop and ask for help**: Stop if a package requires a major upgrade that introduces breaking API changes across multiple modules.
