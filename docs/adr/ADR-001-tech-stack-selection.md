---
id: ADR-001
title: Tech stack selection
status: ACCEPTED
date: 2026-10-28
enforce:
  forbidden_dependencies:
    - "graphify"
    - "graphify-cli"
  runtime_constraints:
    python_min: "3.11"
  no_network_at_runtime_for:
    - "codemap"
---

# ADR-001: Tech Stack Selection and Dependency Governance

## Context
Gladron Core requires a hardened, modern, zero-telemetry technology foundation capable of running natively and robustly on Windows 11. To prevent supply chain attacks, version drift, untested release bugs, and licensing compliance issues, the project establishes automated registry querying, cooling-off windows, and strict policy gating.

Prior spikes evaluated candidate libraries across execution isolation, Windows APIs, UI automation, code graph parsing, security scanners, and headless execution.

## Decision
The authoritative technology stack and exact release pins for all runtimes, Python packages, npm dependencies, external security tools, and CI GitHub Actions are defined in `tech-lock.json` and generated via `spikes/refresh_tech_lock.py` under policy constraints defined in `policy.toml`. Versions are governed dynamically and are never recorded manually.

Key architecture selections:
1. **Core Runtime**: Pinned to the active supported Windows release cycle in `tech-lock.json` (Python 3.11+ constraint).
2. **Backend & IPC Services**: FastAPI with Uvicorn over local loopback with HMAC authentication, Pydantic v2 data models, SQLAlchemy 2 async persistence, Alembic migrations, and WebSockets.
3. **Frontend & UI Presentation**: React, Vite, TailwindCSS, Zustand, Monaco Editor, Lucide icons, and DOMPurify for sanitized markdown rendering.
4. **Desktop & System Integration**: `windows-toasts` for native Windows notifications, `pystray` for system tray control, `pywin32` / `uiautomation` / `pywinpty` for Windows desktop access and job object termination.
5. **Code Intelligence**: Tree-sitter AST parsers (`tree-sitter`, `tree-sitter-python`, `tree-sitter-typescript`) for fast incremental parsing, alongside `graphifyy` for repository graph mapping. `graphifyy` is the single authoritative package name; lookalikes `graphify` and `graphify-cli` are forbidden.
6. **Code Quality, Testing & Security Scanners**: Pytest, Hypothesis, Coverage, Ruff, Mypy, Bandit, Pip-Audit, Semgrep, and CycloneDX BOM generators.

### Reviewed License Exceptions
In accordance with policy `[licenses] review`:
- **`pystray` (LGPL-3.0)**: Approved as an exception. Used strictly as a dynamically loaded runtime wheel without static linking, ensuring full compliance with LGPL terms without forcing source disclosure of Gladron Core.
- **`semgrep` (LGPL-2.1)**: Approved as an exception. Invoked exclusively as an independent, standalone command-line subprocess analyzer across the repository, presenting zero license contagion to the host codebase.

## Alternatives Rejected
1. **Unpinned or Memory-Pinned Dependencies**: Rejected. Eliminates human version recall and prevents silent drift.
2. **Third-Party Lookalikes**: Packages `graphify`, `graphify-cli`, `graphify-ai`, and `graphifyy-cli` were inspected and confirmed unapproved or lookalikes. Only `graphifyy` from official repository provenance is approved.
3. **Direct Tree-Sitter Native Compilations**: Source-only packages requiring local C/C++ toolchains at runtime were rejected; only pre-built Windows binary wheels (`win_amd64`) are permitted.
4. **Direct Subprocess Network Access during Graph Generation**: `codemap` generation must operate in offline, isolated environments with no external network communication permitted.

## Consequences
- Every dependency in the repository must be locked in `tech-lock.json` with recorded cryptographic digest (`sha256`), retrieval timestamp, source URL, and verified Windows binary availability.
- All dependencies strictly satisfy the minimum 14-day cooling-off window.
- CI and local verification enforces automated stub checks (`check_stubs.py`), linting (`ruff`), and schema validation (`tech-lock.schema.json`).

## Security Implications
- Vulnerabilities are verified against the OSV database for all Python and npm pins; no components exceeding the configured severity threshold are permitted.
- GitHub Actions are pinned by immutable 40-character commit SHAs resolved through GitHub API dereferencing rather than mutable git tags.
- Secrets are never stored in lock files or plain text; system secrets reside exclusively in Windows Credential Manager via `keyring`.
