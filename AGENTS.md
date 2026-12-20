# AGENTS.md — router for `gladron_core` (v4)

This file is a router plus the non-negotiable working rules. Read it fully at the start of every task.

## A. Read order (only what the current micro-prompt lists under "Read first", plus these)
1. `GLADRON_MASTER_SPEC.md` — the single source of truth. If a prompt conflicts with it, the spec wins: log the conflict in `docs/DECISIONS.md` and continue with the spec.
2. `docs/INTERFACES.md` — exact names, signatures and shared types. Never rename or redesign anything defined there.
3. `spikes/REPORT.md` and `tech-lock.json` (once they exist). `tech-lock.json` is the ONLY authority on versions of libraries, tools, runtimes and models. Never choose a version from memory. A library that is not in the lock is not added silently.
4. `.gladron_brain/Rules.md`, `docs/PROGRESS.md`, `docs/DECISIONS.md`, `docs/adr/` (those that exist). Do not contradict an accepted ADR.
5. A code map (`graphify-out/`, once the Brain publishes one) may be consulted before reading many files. It is read-only and uncommitted. Never run `graphify install`, `graphify hook install` or any command that writes agent configuration or git hooks.

## B. FLASH PROTOCOL (full text: section 26 of the master spec) — rules F1–F14
- **F1** One micro-prompt, one task. Never start the next one.
- **F2 ANTI-STUB = INSTANT FAILURE:** `TODO`, `FIXME`, `XXX`, `HACK`, `pass`/`...` as a function body, `raise NotImplementedError`, docstring-only functions, silent `except: pass`, commented-out code, placeholder text, "implement later". Exemptions only for `Protocol`/`ABC`/`@abstractmethod`/`@overload` and the pragma `# stubcheck: allow(<reason ≥ 10 chars>)` where the prompt expressly permits. Run `python scripts/check_stubs.py` before claiming completion; it must print `STUBCHECK OK`.
- **F3** Touch only the listed Target Files (max 3 plus empty `__init__.py`). Need another file? STOP and report.
- **F4 Windows:** `pathlib`, explicit `encoding="utf-8"`, `\n` newlines in generated text, no `shell=True`, no `os.system`, no POSIX-only APIs, `datetime.now(UTC)` (never `utcnow`), case-insensitive paths, reserved device names, long paths.
- **F5 Typing:** `mypy --strict` clean, full annotations, `from __future__ import annotations`, no unjustified `Any`, no bare `# type: ignore`. All Windows API calls live only in `backend/app/core/winapi.py`.
- **F6** No bare/silent `except`; every external call has a timeout; raise typed `GladronError` subclasses; never put secrets in messages.
- **F7** Every implementation file ships with real, deterministic tests (no `assert True`, no skip/xfail, no real network).
- **F8** Run the exact VERIFY command(s); paste real output; at most 3 fix cycles, then STOP and report. **Never weaken tests, ruff, mypy or config to pass.**
- **F9** Use exact names and signatures from the prompt and `docs/INTERFACES.md`. Ambiguity → STOP and ask. Never "improve" the design.
- **F10** Versions only from `tech-lock.json` (spike tooling in Module 0 is exempt until the lock exists).
- **F11** No secrets in output; no real network in tests; **never push**; no installs outside the project venv or an isolated tool environment.
- **F12** After green verification: `git add` only the target files; commit `[BOOT M<id>] <title>`; no push.
- **F13** End with the CHECKPOINT REPORT (format in spec 26.2) and STOP.
- **F14** Read only the listed files; do not scan the repository; do not paste whole files into the chat.

## C. Conduct
- Never invent facts about tools, APIs, flags, paths, schemas or versions. If it cannot be verified in this session, write `UNVERIFIED`, state the safest assumption in `docs/DECISIONS.md`, and make it a configuration value.
- Do not claim success without evidence: real commands, real output.
- Never push to any remote. The Brain pushes after verification.

<!-- GLADRON:BEGIN generated-rules -->
<!-- Gladron Core regenerates this block (rules, code-map instructions, tech-lock summary). Do not edit between the markers. -->
- Portable Gladron v2.0 memory lives in `.devbrain/` (`Core.md`, `Rules.md`, `Glossary.md`, `Lessons.md`, `Decisions.md`, `policy.json`).
- Mandatory strict hooks (`gladron-edge`) enforce git-push block, destructive-shell block, secret/PII redaction, anti-stub, and anti-quality-weakening across all 6 IDEs.
- Recall relevant context via `gladron_brain_recall` before multi-file edits; record verified fixes via `gladron_brain_learn` and hand off via `gladron_brain_checkpoint`.
<!-- GLADRON:END generated-rules -->
