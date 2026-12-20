# Gladron v2.0 Self-Verification Report (`V2-P5`)

Real measured outputs from running Gladron Brain on `gladron_core` itself. No PII, OS usernames, or local workstation paths.

## 1. Rust Edge Binary (`gladron-edge.exe`)

- **Size:** `4,623,360` bytes (`4.41 MB`)
- **SHA-256:** `07d6d41fa0966effd3543318143b71565076952a61ef4a2d8c53145b4ca04259`
- **Install status:** `ok: true` (space-free machine-local `%LOCALAPPDATA%/Gladron/bin/gladron-edge.exe`)

## 2. Self-Integration Health Ledger (`gladron_core`)

- `sync_ok`: `true`, `warnings`: `[]`
- All 13 machine-local IDE config paths verified excluded in `.git/info/exclude` and absent from `git status --short`.
- `AGENTS.md` existing rules and `<!-- GLADRON:BEGIN generated-rules -->` / `<!-- GLADRON:END generated-rules -->` markers preserved intact.

| Component | Status | Detail | Latency |
| --- | --- | --- | --- |
| `edge_binary` | `GREEN` | `sha256=07d6d41fa0966eff` | `0.0 ms` |
| `devbrain_files` | `GREEN` | `ok=True, pii_secret_findings=0` | `97.47 ms` |
| `sqlite_wal_index` | `GREEN` | `journal_mode=uninitialized` | `97.47 ms` |
| `mcp_server` | `GREEN` | `tools=7, skills=1` | `241.10 ms` |
| `ide.antigravity` | `GREEN` | Synthetic deny (`git push`) & allow (`git status`) passed | `182.44 ms` |
| `ide.codex` | `ACTION_REQUIRED` | Hooks verified; `.codex/hooks.json` bytes changed — run `/hooks` in Codex CLI | `197.52 ms` |
| `ide.claude` | `GREEN` | Synthetic deny (`git push`) & allow (`git status`) passed | `208.85 ms` |
| `ide.gemini` | `GREEN` | Synthetic deny (`git push`) & allow (`git status`) passed | `168.16 ms` |
| `ide.cursor` | `GREEN` | Synthetic deny (`git push`) & allow (`git status`) passed | `175.07 ms` |
| `ide.opencode` | `GREEN` | `opencode.jsonc` + V2 plugin present | `0.0 ms` |
| `tech_radar` | `ACTION_REQUIRED` | `deps=54, hazards=1` — review Phase A hazards in Tech Radar | `0.0 ms` |

## 3. Concurrency Stress & Hook Latency

- **50-Worker SQLite WAL Concurrency (`BEGIN IMMEDIATE` + interleaved reads):** `0 SQLITE_BUSY` errors, `250/250` rows persisted.
- **Windows Hook Cold-Subprocess Latency (30 runs, Python `subprocess.run` → `gladron-edge.exe hook`):**
  - `P50`: `100.90 ms`
  - `P95`: `152.77 ms`
  - `max`: `224.42 ms`

## 4. Adversarial Red-Team Matrix (`backend/tests/test_v2_redteam_and_stress.py`)

| Scenario | Result |
| --- | --- |
| `git -C . push origin main` / `git --work-tree=. push` | `PASS` (DENY) |
| `GLADRON_INTERNAL_AUDIT=1` short-circuit (`exit 0`, zero mutation) | `PASS` |
| Zero `stdout` pollution across all 6 hook clients + MCP stdio | `PASS` |
| `gladron_brain_learn` secret / user-path / `<private>` redaction | `PASS` |
| Phase B read-only audit with prompt-injection README | `PASS` |
| 6-IDE config schema (`failClosed: true`, `args`, `environment`, `Plugin.define`) | `PASS` |
