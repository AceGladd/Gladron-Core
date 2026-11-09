# Chaos and Windows Edge Audit Report (M13.6)

This document records the empirical results of fault injection and Windows OS boundary testing for Gladron Core, conducted as part of Milestone M13.6. All automated scenarios were verified against the production runtime, database layer, Git repository abstraction, and launcher process.

---

## 1. Automated Scenarios

| Scenario | Injected fault | Observed behavior | State after | Test |
|---|---|---|---|---|
| **Mid-WORKING Crash** | Process terminated mid-execution without shutdown hooks (`SIGKILL` / unhandled exception simulation). | Reconciliation detects active `WORKING` state with no new commit on module branch. Cleans dangling worktree references, terminates orphan worker PIDs, and emits `run_state_changed` event. | `BLOCKED_INFRA` (attempt count preserved, `code_attempts` untouched) | `backend/tests/audit/test_chaos.py::test_backend_killed_mid_working_and_mid_verifying` |
| **Mid-VERIFYING Crash** | Process aborted mid-verification gate evaluation. | Reconciliation detects unfinished `VERIFYING` run. Deletes partial `gate_results` rows for the current attempt so verification can safely execute from gate G0. Preserves attempt index and commit SHA. | `VERIFYING` (fresh evaluation) | `backend/tests/audit/test_chaos.py::test_backend_killed_mid_working_and_mid_verifying` |
| **Worker Process Killed** | External worker process terminated abnormally (`SIGKILL` / exit code 137). | Process exit is classified as `FailureClass.INFRA`. Does not consume `code_attempts` quota. Dispatches retry or halts safely without corrupting module state. | `BLOCKED_INFRA` | `backend/tests/audit/test_chaos.py::test_worker_process_killed_mid_run` |
| **Disk Full on Atomic Write** | `os.replace` raises `OSError(errno.ENOSPC)` during atomic brain file replacement. | Atomic write catches OS error, raises typed `ExecError`, and triggers cleanup block which removes the temporary file (`.*.tmp`). No corrupt or zero-byte files remain. Normal operations resume once disk space is restored. | Consistent prior state (zero partial `.tmp` files leaked) | `backend/tests/audit/test_chaos.py::test_disk_full_atomic_writes_fail_closed` |
| **SQLite Locked Beyond Timeout** | Concurrently held `BEGIN EXCLUSIVE` transaction blocks daemon connection beyond busy timeout. | SQLite driver raises operational lock error (`database is locked` / `busy`). Handlers fail safely without silent corruption. Once exclusive transaction rolls back, subsequent write transactions succeed cleanly. | Recovered and responsive | `backend/tests/audit/test_chaos.py::test_sqlite_locked_fails_safely_and_recovers` |
| **Git Index Locked** | Stale `.git/index.lock` present in repository worktree. | Git invocation attempting to stage changes fails with exit code 128 (`Unable to create index.lock: File exists`). Failure is surfaced as typed `GitError`. Once lock is removed, staging and commits proceed normally. | Operational after lock cleanup | `backend/tests/audit/test_chaos.py::test_git_index_locked_retry_and_reporting` |
| **Antivirus File Lock in Worktree** | Active read/write file handle held open on a worktree artifact during cleanup. | `remove_tree_with_retry` executes bounded retry loop with exponential backoff. Returns `False` safely without crashing or leaking unhandled exceptions. Doctor check `check_worktrees_orphans` flags the locked directory as `WARN`. Upon handle release, directory is removed cleanly. | `WARN` diagnostic reported; cleaned on handle release | `backend/tests/audit/test_chaos.py::test_antivirus_style_worktree_file_lock` |
| **LLM Network Disconnect** | Network transport disconnect (`httpx.ConnectError`) during external provider call. | `ProviderHttp` intercepts connection error, redacts sensitive tokens, and maps error to retryable `LLMProviderDown`. Caller executes configured backoff without hanging daemon loop. | Provider marked down / backoff active | `backend/tests/audit/test_chaos.py::test_network_loss_llm_and_registry_degrades_gracefully` |
| **Upstream Registry Disconnect** | Unreachable upstream PyPI/npm registries during dependency lookup. | `RegistryClient` executes bounded retries. Falls back to cached metadata if present; otherwise raises typed `RegistryError`. TechRadar marks scan report as `offline: true` without blocking pipeline. | Degraded offline mode | `backend/tests/audit/test_chaos.py::test_network_loss_llm_and_registry_degrades_gracefully` |
| **System Clock Jumps** | Wall-clock time shifted backward 2 hours, then forward 3 days. | Monotonic timer (`time.monotonic()`) continues advancing monotonically. Timeouts and deadlines remain accurate. UTC-aware timestamps (`datetime.now(UTC)`) maintain timezone integrity. | Consistent timing and scheduling | `backend/tests/audit/test_chaos.py::test_clock_jump_monotonic_stability_and_utc` |
| **Code Graph Degraded / Missing** | Code map provider returns empty graph or high low-confidence edge share (> 30%). | `compute_blast_radius` detects low confidence and flags `low_confidence = True`. `plan_regression` widens test plan to run all prior passed modules rather than relying on unverified graph edges. | Regression widened to all prior passed modules | `backend/tests/audit/test_chaos.py::test_graphify_missing_hanging_and_corrupt` |
| **Launcher Abrupt Kill & Restart** | Running Windows launcher terminated via `taskkill /PID <pid> /T /F` and restarted immediately. | Windows kernel releases single-instance mutex (`Local\GladronCoreSingleInstance`) upon process termination. Second instance acquires mutex, verifies `gladron.db` integrity via `PRAGMA integrity_check`, binds to designated loopback port, and responds to `/api/health`. | Clean restart with verified DB integrity | `backend/tests/audit/test_chaos.py::test_real_process_kill_and_restart` |
| **Spaces and Unicode in Paths** | Repository path containing spaces and Turkish Unicode characters (`Proje Ünİcode ı`). | Git commands, BrainStore file writes, and commit operations execute without encoding errors or path splitting issues. File contents and commit SHAs verify successfully. | Clean Git state with valid commit | `backend/tests/audit/test_windows_edge.py::test_paths_with_spaces_and_unicode` |
| **Path Exceeding MAX_PATH (260)** | File path depth exceeding 260 characters in repository worktree. | Python pathlib and OS extended path support permit creation, read, write, and recursive deletion of deeply nested structures without `PathTooLongException` or truncation. | Clean write and verified deletion | `backend/tests/audit/test_windows_edge.py::test_long_paths_exceeding_max_path` |
| **CRLF Line Endings in Sources** | Source files, Python classes, and ADR records formatted with Windows `\r\n` line endings. | Stub detector (`scan_source_for_stubs`), AST skeletonizer (`skeletonize_python`), and ADR parser (`parse_adr`) process CRLF files without false positives or corrupted front matter. | Valid AST and ADR metadata | `backend/tests/audit/test_windows_edge.py::test_crlf_source_files_handling` |
| **Case-Insensitive Path Matching** | File paths compared across differing casings (`Src\App.py` vs `src/app.py`). | Path glob matching engine (`matches_any`) normalizes slashes and performs case-insensitive comparisons adhering to Windows NTFS semantics. Protected files match regardless of casing. | Matching succeeds across casings | `backend/tests/audit/test_windows_edge.py::test_case_insensitive_path_comparisons` |
| **Reserved Windows Device Names** | Paths containing DOS device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`, `LPT1`). | `is_reserved_windows_name` recognizes reserved names. `resolve_within` rejects paths containing device names with typed `PathEscapeError`, preventing kernel hang conditions. | Request rejected with `PathEscapeError` | `backend/tests/audit/test_windows_edge.py::test_reserved_windows_device_names` |
| **Read-Only File Attribute** | Read-only file attribute (`stat.S_IREAD`) set on file inside worktree directory. | `remove_tree_with_retry` clears read-only attributes on error using `os.chmod` and completes recursive directory removal cleanly. | Directory removed completely | `backend/tests/audit/test_windows_edge.py::test_read_only_attribute_removal_in_worktree` |
| **Git Hooks in Spaced Paths** | Git repository located in path containing spaces (`folder with spaces/repo`). | `install_hooks` generates shell hooks that quote `$PSScriptRoot` and repository paths. Post-commit hooks and secrets install without syntax errors. | Hooks installed and verified | `backend/tests/audit/test_windows_edge.py::test_git_hooks_in_path_with_spaces` |
| **Non-Automatable Windows Shapes** | Simulation of Controlled Folder Access, Focus Assist notification silencing, and sleep-resume. | Write permission blocks raise `PermissionError(errno.EACCES)`. Notification failures log warnings and return `False` without interrupting task execution. Monotonic clock preserves positive elapsed intervals across sleep-resume. | Safe degradation; notification fallback | `backend/tests/audit/test_windows_edge.py::test_non_automatable_windows_failure_shapes` |

---

## 2. Manual Checks for the Human

The following edge conditions cannot be fully exercised in headless CI environments and require manual verification on the host machine:

1. **Windows Defender Controlled Folder Access (CFA):**
   - *Procedure:* In Windows Security, enable "Controlled folder access" under Virus & threat protection. Attempt to create a project inside the protected `Documents` folder without adding `python.exe` to allowed apps.
   - *Expected:* Gladron must display a user-friendly error instructing the user to allow Gladron or select a different data root (`%LOCALAPPDATA%\Gladron`). It must not enter an infinite crash loop.

2. **Windows Focus Assist / Notification Silencing:**
   - *Procedure:* Enable "Do not disturb" or "Priority only" in Windows Notification Center. Trigger an action-required event (e.g., plan approval or human intervention).
   - *Expected:* The desktop toast may be suppressed by Windows, but the web UI banner and system tray icon state must transition to indicate pending human action.

3. **System Sleep / Resume Cycle:**
   - *Procedure:* While a long-running module is in `WORKING` or `VERIFYING` state, place the host Windows machine into Sleep or Hibernate. Resume the system after 10 minutes.
   - *Expected:* The background worker loop must resume without stale socket hangs. If the worker adapter timed out during sleep, the failure must be classified as `INFRA` and retried automatically.

4. **Antivirus Real-Time File Exclusion:**
   - *Procedure:* Run a full build with an active third-party antivirus (e.g. Norton, McAfee, CrowdStrike).
   - *Expected:* If the AV temporarily locks `.git` or intermediate compiler outputs, Gladron's `remove_tree_with_retry` will retry up to 5 times. If locks persist beyond 10 seconds, Doctor will report a warning (`check_worktrees_orphans`) pointing out the locked file.

5. **Windows Long Path Group Policy Verification:**
   - *Procedure:* On machines where `LongPathsEnabled` is 0 in `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`, verify deep worktrees.
   - *Expected:* Gladron's path resolver explicitly canonicalizes extended paths (`\\?\`) where appropriate, but users should be advised by `doctor.py` to enable long paths if deeply nested npm projects are targeted.

---

## 3. Known Weaknesses & Residual Risks

1. **Git Process Locking on Windows (`index.lock`):**
   - If an external process (e.g., Windows Search Indexer, TortoiseGit, or VS Code Git extension) inspects the `.git` directory while Gladron executes Git transactions, transient `index.lock` contention can cause a command to fail. Gladron retries bounded operations, but unmanaged external locks exceeding the timeout are classified as `INFRA` and require manual lock removal or folder exclusion from indexers.
2. **SQLite Concurrent Multi-Process Write Contention:**
   - SQLite WAL mode permits multiple readers and one writer. While in-daemon concurrent writes are queued via transaction locks, separate OS processes (e.g. CLI tools accessing `gladron.db` directly while the launcher runs) will receive `busy` if an exclusive write exceeds 5 seconds.
3. **Subprocess Process Tree Termination on Windows:**
   - While `taskkill /PID <pid> /T /F` reliably terminates Windows process trees created by Python subprocesses, processes detached via `CREATE_NEW_PROCESS_GROUP` or third-party workers spawning decoupled jobs must be tracked by PID in the database and killed via job objects or explicit tree termination.
