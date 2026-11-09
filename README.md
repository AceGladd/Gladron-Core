# Gladron Core

## What it is
Gladron Core is a local-first Windows 11 desktop application that researches before it builds, inventories every technology, tool, runtime and model the project will use, and writes `tech-lock.json` plus the first ADRs. It decomposes projects into a dependency DAG of Modules starting with a contract phase, compiles each module into a context-locked prompt, and dispatches it to the Worker. It detects completion and verifies the result in an isolated worktree through the full DevSecOps inner loop, retrying along a forensic ladder or halting cleanly to a triage console without ever giving push credentials to the Worker.

## Safety model in one paragraph
Gladron Core enforces strict local-first safety boundaries where the API binds exclusively to loopback (`127.0.0.1`) with per-launch bearer token authorization. Untrusted text from diffs, research pages, and LLMs is treated strictly as data, and all gating decisions are executed by deterministic code rather than AI models. Workers operate in isolated disposable git worktrees without network access or git push credentials; pushes to remote repositories are executed only by the Gladron Core Brain on the base branch after full verification passes. Secrets are stored exclusively in the Windows Credential Manager via DPAPI and are systematically redacted from logs, events, and UI displays.

## Quick start
1. Requirements: Windows 11 64-bit, Python 3.11+ on PATH, Node.js 20+ (for UI build), Git 2.40+.
2. Launch: Run `scripts\start_gladron.bat` (or `powershell -File scripts/start_gladron.ps1`).
3. First run: The script provisions the backend virtual environment, compiles the frontend, runs quick diagnostics, and launches the desktop interface.
4. Runtime data: All databases, worktrees, and logs reside under `%LOCALAPPDATA%\Gladron\`.
5. Diagnostics: Verify system and repository health at any time with `gladron doctor` via `python .gladron_brain/scripts/doctor.py`.
6. Uninstall: Cleanly remove hooks, scheduled tasks, and data by running `powershell -File scripts/uninstall.ps1 -ConfirmText DELETE`.

## Hızlı başlangıç
1. Gereksinimler: Windows 11 64-bit, PATH üzerinde Python 3.11+, Node.js 20+ (arayüz derlemesi için), Git 2.40+.
2. Başlatma: `scripts\start_gladron.bat` (veya `powershell -File scripts/start_gladron.ps1`) betiğini çalıştırın.
3. İlk çalıştırma: Betik sanal ortamı kurar, arayüzü derler, sistem sağlığını doğrular ve masaüstü uygulamasını açar.
4. Çalışma dizini: Tüm veritabanı, izole çalışma alanları ve günlükler `%LOCALAPPDATA%\Gladron\` altında tutulur.
5. Tanılama: Sistem sağlığını `gladron doctor` ile `python .gladron_brain/scripts/doctor.py` çalıştırarak dilediğiniz an denetleyin.
6. Kaldırma: Yönetilen kancaları, zamanlanmış görevleri ve verileri `powershell -File scripts/uninstall.ps1 -ConfirmText DELETE` ile temizce kaldırın.

## Documentation
- [Architecture Overview](docs/ARCHITECTURE.md)
- [Security Model & Threats](docs/SECURITY.md)
- [Operations Runbook](docs/RUNBOOK.md)
- [Architecture Decision Records](docs/DECISIONS.md)
- [Implementation Progress](docs/PROGRESS.md)
- [Interface Specifications](docs/INTERFACES.md)
