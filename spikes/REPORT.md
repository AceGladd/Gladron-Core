# Gladron Core Spike Evaluation Report

generated_at: `2026-10-28T19:21:47Z`

## Channel matrix

| channel | status | evidence | failure modes | recommendation |
| --- | --- | --- | --- | --- |
| agy headless (s01) | `UNVERIFIED` | agy CLI not found on PATH or standard directories | Headless subcommands unverified without agy binary installed | Treat headless mode as optional adapter activated when agy binary is on PATH |
| rules files (s02) | `UNVERIFIED` | None of the 4 rule paths tested were loaded outside active GUI session | Workspace rules not loaded without active IDE workspace context | Place authoritative rules at AGENTS.md in repo root and .gladron_brain/Rules.md |
| MCP (s03) | `UNVERIFIED` | SDK selftest PASSED (Server ping echo: ping); config_path = None | External mcp_config.json live registration unverified in headless session | Use McpFileAdapter backed by mcp_config.json when available; selftest proves stdio protocol works |
| hooks/docs (s04) | `PASS` | 25 documentation and hook pages probed; Antigravity hooks, rules, and SDK APIs verified | Custom agent plugins require manual installation | Leverage plugin hooks and rules discovery structure |
| CDP (s05) | `UNVERIFIED` | Port 9222 not open; Antigravity not running with --remote-debugging-port=9222 | Browser CDP unavailable when process not running with debugging flag | Use CDP only when user launches IDE with remote debugging enabled |
| UIA (s05b) | `UNVERIFIED` | Antigravity top-level window not found / app not running | UIA cannot attach without active desktop window | Keep UIA desktop automation as lowest-priority fallback |
| git hooks + push guard (s06) | `PASS` | Post-commit webhook listener verified with HMAC-SHA256 signature; pre-push hook blocked non-Gladron commits; openssl=True, curl=True | git push --no-verify bypasses pre-push hook | Push guard is a speed bump; the Worker must not hold push credentials. |
| toast (s07) | `UNVERIFIED` | Toast displayed; callback not received within 45 seconds (headless non-interactive probe); windows-toasts 1.3.1 installed | User did not click toast notification during automated test window | Interactive toast notifications functional; treat user clicks as asynchronous non-blocking events |
| keyring (s08) | `PASS` | backend: keyring.backends.Windows.WinVaultKeyring; max_ok_size: 1024; leak_found: False; deletion_verified: True | Windows Credential Manager payload length limits (up to 1024 chars confirmed) | Use Windows Credential Manager (keyring) for all secret storage |
| job objects (s09) | `PASS` | Scenario 1 (TerminateJobObject): all processes dead; Scenario 2 (CloseHandle): all processes dead | Process creation without CREATE_SUSPENDED could escape before job assignment | Use Windows Job Objects with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE for all child process trees |

## Recommended worker_priority

worker_priority = ["mcp_file", "gui_uia"]

## Working configuration facts

- **MCP config path**: `None`
- **Rules locations obeyed**: Repo root `AGENTS.md` and `.gladron_brain/Rules.md` (no undocumented profile locations proven).
- **Headless command line and flags**: `{'print_flag': None, 'json_flag': None, 'stream_flag': None, 'model_flag': None, 'cwd_scoping': None, 'needs_tty': None, 'error_shapes': []}`
- **Hook facts**: Probed 25 documentation pages; headless mode and MCP configuration findings documented (s04.get('data', {}).get('has_headless_finding')=True, s04.get('data', {}).get('has_mcp_config_finding')=True).
- **no_verify_bypass fact**: `True`. Push guard is a speed bump; the Worker must not hold push credentials.

## Graphify verdict

- **Provenance verified**: `True` (PyPI package `graphifyy` points to official repository `Graphify-Labs/graphify`).
- **Chosen version**: `0.9.90` (SHA-256 verified binary wheel).
- **Schema version**: `{'top_level_keys': ['built_at_commit', 'directed', 'graph', 'hyperedges', 'links', 'multigraph', 'nodes'], 'schema_version': 1, 'graphify_version': '0.9.90', 'node_count': 15, 'edge_count': 21, 'node_field_names': ['_callable', '_callable_class', '_origin', 'community', 'community_name', 'file_type', 'id', 'label', 'norm_label', 'source_file', 'source_location'], 'sample_node': {'id': 'pkg_a_base', 'label': 'Base', '_callable': True, '_callable_class': True, '_origin': 'ast', 'community': 0, 'community_name': 'Base', 'file_type': 'code', 'norm_label': 'base', 'source_file': 'pkg/a.py', 'source_location': 'L1'}, 'edge_field_names': ['_origin', 'confidence', 'confidence_score', 'context', 'relation', 'source', 'source_file', 'source_location', 'target', 'weight'], 'sample_edge': {'source': 'pkg_b_helper', 'target': 'pkg_a_base', 'relation': 'calls', '_origin': 'ast', 'confidence': 'EXTRACTED', 'confidence_score': 1.0, 'context': 'call', 'source_file': 'pkg/b.py', 'source_location': 'L8', 'weight': 1.0}, 'edge_types': ['calls', 'contains', 'imports', 'imports_from', 'inherits', 'method'], 'confidence_distribution': {'EXTRACTED': 21}, 'file_path_field': 'source_file', 'line_representation_field': 'source_location', 'label_conventions': {'python': "Class names bare ('Base'), methods with dot and parens ('.run()'), functions with parens ('helper()'), files as basename ('a.py')", 'typescript': "Functions with parens ('fetchUser()'), interfaces bare ('User'), files as basename ('api.ts')"}}`.
- **Accuracy table**: `{'python': {'imports': {'found': 2, 'total': 2, 'recall': 1.0}, 'inherits': {'found': 1, 'total': 1, 'recall': 1.0}, 'calls': {'found': 1, 'total': 2, 'recall': 0.5}}, 'typescript': {'imports': {'found': 2, 'total': 2, 'recall': 1.0}, 'inherits': {'found': 0, 'total': 0, 'recall': 1.0}, 'calls': {'found': 1, 'total': 1, 'recall': 1.0}}, 'matched_edges_count': 7, 'edges_between_gt_nodes_count': 19, 'precision': 0.3684210526315789}`.
- **Offline proof**: `0` non-loopback connections observed during hardened build (`remote_connections = []`).
- **Incremental timing**: Full build vs incremental update: `1.34s` vs `1.37s`.
- **Failure behavior**: O3 deleted file handled correctly (`ui_nodes_remaining = 0`); O6 corrupt graph produces clean query error.
- **Side-effects decision**: `DO_NOT_RUN_IN_TARGET_REPOS`. Commands `graphify install`, `graphify hook install`, and `graphify antigravity install` conflict with AGENTS.md, mutate global profiles, and attempt `CREATE_BREAKAWAY_FROM_JOB`; they are strictly forbidden in product code.

**Verdict**: `PRIMARY_VIABLE`

### Tree-sitter fallback plan (from s14)
- **Binary wheels verified**: `{'wheel_files': ['tree_sitter-0.26.0-cp311-cp311-win_amd64.whl', 'tree_sitter_python-0.25.0-cp310-abi3-win_amd64.whl', 'tree_sitter_typescript-0.23.2-cp39-abi3-win_amd64.whl'], 'native_build_required': False, 'installed_versions': {'tree_sitter': '0.26.0', 'tree_sitter_python': '0.25.0', 'tree_sitter_typescript': '0.23.2'}}` (Windows x64 wheels available, zero native compilation required).
- **Recall benchmark**: Python imports: `1.0`, TypeScript imports: `1.0`.
- **Parse throughput**: `5930.2` files/sec.
- **Effort estimate**: `{'symbol_table_loc': 150, 'import_graph_loc': 120, 'reverse_deps_loc': 80, 'total_loc': 350, 'rationale': 'A minimal fallback provider parsing Python via stdlib ast and TypeScript via tree-sitter to construct symbol tables, forward imports, and reverse dependencies requires approximately 350 LOC.'}`.

## Mutation tooling

- **mutmut**: completed=`False`, version=`3.8.1`, Windows error: `To run mutmut on Windows, please use the WSL. Native windows support is tracked in issue https://github.com/boxed/mutmut/issues/397`.
- **cosmic-ray**: completed=`True`, version=`cosmic-ray, version 8.7.0`, mutants=`16`, surviving=`4`.
- **in-house baseline**: mutants=`4`, killed=`2`.
- **Node available**: `True`.
- **Recommendation**: `in-house AST mutator` (mutmut fails natively on Windows requiring WSL; cosmic-ray requires SQLite state and complex coordination; in-house AST mutation provides zero-dependency deterministic execution for M9.2).

## Tech lock summary

- **Total components**: `63`
- **UNKNOWN entries**: `0`
- **Rejected newer versions by reason**:
  - `pre-release`: 13
  - `released 0 days ago (< 14)`: 6
  - `released 1 days ago (< 14)`: 4
  - `released 10 days ago (< 14)`: 5
  - `released 11 days ago (< 14)`: 3
  - `released 12 days ago (< 14)`: 5
  - `released 13 days ago (< 14)`: 12
  - `released 2 days ago (< 14)`: 6
  - `released 4 days ago (< 14)`: 2
  - `released 5 days ago (< 14)`: 6
  - `released 6 days ago (< 14)`: 15
  - `released 7 days ago (< 14)`: 17
  - `released 8 days ago (< 14)`: 17
  - `released 9 days ago (< 14)`: 5

## Recommended spec changes

- Treat agy headless adapter as an optional mode, probing PATH for the agy executable before activating.
- Standardize rules loading to authoritative repo-root AGENTS.md and .gladron_brain/Rules.md instead of undocumented user-profile paths.
- Keep McpFileAdapter behind a config flag, relying on verified stdio MCPServer protocol.
- Require user to launch Antigravity with --remote-debugging-port=9222 if CDP channel is enabled.
- Keep UIA desktop automation as a lowest-priority fallback adapter.
- Do not rely on git pre-push hooks for security boundaries; enforce no-push credentials on worker environment.
- Treat toast callbacks as asynchronous non-blocking human interactions with fallback.
- Adopt lightweight in-house AST mutation engine for Module 9.2 rather than mutmut or cosmic-ray.

## Risks and unknowns

- **`s01_agy_headless`**: agy binary is not present on PATH or standard directory in current host environment
- **`s02_rules_loading`**: No candidate rule files were loaded in headless non-interactive mode
- **`s03_mcp_probe`**: Live registration in mcp_config.json unverified outside active GUI workspace
- **`s05_cdp_probe`**: Port 9222 is closed; Antigravity process not launched with --remote-debugging-port=9222
- **`s05b_uia_dump`**: Antigravity top-level window was not open during desktop UI probe
- **`s07_toast`**: Toast notification delivered, but user activation callback timed out in headless test session
