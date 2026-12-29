"""Deterministic tests for Gladron v2.1 non-destructive sync, migration, code intel, live radar, and AI."""

from __future__ import annotations

import asyncio
import json
import subprocess
import tomllib
from pathlib import Path

import httpx

from app.audit.code_intel import run_code_intelligence
from app.audit.live_radar import enrich_dependencies_live
from app.audit.phase_a import DependencyItem, EnvironmentHazard, PhaseAReport, run_phase_a_scan
from app.audit.phase_b import apply_brain_synthesis, run_phase_b_audit_async
from app.brain_studio.verifier import verify_project_live
from app.core.edge_binary import resolve_edge_binary
from app.llm.types import CompletionRequest, CompletionResponse, LLMProviderDown, ModelInfo, Usage
from app.sync.compiler import apply_sync


class _FakeAiProvider:
    """Deterministic ProviderClient stub capturing CompletionRequest and returning structured Phase B JSON."""

    name = "codex_cli"
    keyless = True
    local = False
    cli_provider = True

    def __init__(self, payload: str | Exception) -> None:
        self._payload = payload
        self.requests: list[CompletionRequest] = []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        if isinstance(self._payload, Exception):
            raise self._payload
        return CompletionResponse(
            text=self._payload,
            model=request.model,
            provider=self.name,
            usage=Usage(tokens_in=420, tokens_out=180),
            finish_reason="stop",
        )

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="gpt-6.2-sol", provider=self.name)]

    async def health_check(self) -> bool:
        return True


def test_non_destructive_sample_migration_preserves_custom_memory_and_hooks(tmp_path: Path) -> None:
    repo = tmp_path / "sample_ext_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    # Pre-populate realistic custom manual DevBrain + Codex hooks + legacy Antigravity plugin
    devbrain = repo / ".devbrain"
    (devbrain / "knowledge").mkdir(parents=True)
    (devbrain / "Core.md").write_text(
        "# Sample Extension Core\n\n- Tailwind CSS 3.4.x pinned (NEVER v4).\n",
        encoding="utf-8",
    )
    (devbrain / "Rules.md").write_text(
        "# Sample Extension Hard Rules\n\n1. Never read `Legacy Architecture Spec.md`.\n",
        encoding="utf-8",
    )
    (devbrain / "Glossary.md").write_text(
        "# Glossary\n\n- shadowdom: tailwind, postcss-rem\n",
        encoding="utf-8",
    )
    (devbrain / "policy.json").write_text(
        json.dumps(
            {
                "project_id": "sample_ext",
                "forbidden_paths": ["Legacy Architecture Spec.md"],
                "allow_yaml": True,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (devbrain / "knowledge" / "Lessons.md").write_text(
        "# Deep Lessons\n\n- Build extension before running shadow-css tests.\n",
        encoding="utf-8",
    )

    codex_dir = repo / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(
        '[mcp_servers.supabase]\ncommand = "npx"\nargs = ["-y", "supabase-mcp"]\n\n'
        '[mcp_servers.gladron_devbrain]\ncommand = "old-python.exe"\n\n'
        '[mcp_servers.gladron_devbrain.env]\nPYTHONPATH = "old"\n',
        encoding="utf-8",
    )
    (codex_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": ".*",
                            "hooks": [
                                {"type": "command", "command": "python .devbrain/scripts/codex_policy.py"}
                            ],
                        },
                        {
                            "matcher": ".*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python backend/scripts/hooks/devbrain_hook.py pre-tool-use",
                                }
                            ],
                        },
                    ]
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    legacy_plugin = repo / ".agents" / "plugins" / "sample-devbrain"
    legacy_plugin.mkdir(parents=True)
    (legacy_plugin / "hooks.json").write_text(
        '{"sample-devbrain":{"PreToolUse":[{"command":"python devbrain_hook.py"}]}}',
        encoding="utf-8",
    )

    edge_exe = resolve_edge_binary()
    assert edge_exe is not None

    res1 = apply_sync(
        repo,
        ["antigravity", "codex"],
        edge_binary_path=edge_exe,
        verify_commands=["pnpm -r test", "pnpm --filter @sample/extension build"],
    )
    assert res1.ok is True
    assert ".agents/plugins/sample-devbrain" in res1.migrated_legacy_plugins
    assert not legacy_plugin.exists()
    migrated_hook = (
        repo / ".devbrain" / ".legacy_migrated" / "plugins" / "sample-devbrain" / "hooks.json"
    )
    assert migrated_hook.is_file()

    # Custom Core.md, Rules.md, Glossary.md, and policy.json MUST survive intact
    assert "Tailwind CSS 3.4.x pinned" in (devbrain / "Core.md").read_text(encoding="utf-8")
    rules_txt = (devbrain / "Rules.md").read_text(encoding="utf-8")
    assert "Never read `Legacy Architecture Spec.md`" in rules_txt
    assert "GLADRON:BEGIN strict-enforcement" in rules_txt
    assert "shadowdom: tailwind" in (devbrain / "Glossary.md").read_text(encoding="utf-8")

    pol = json.loads((devbrain / "policy.json").read_text(encoding="utf-8"))
    assert pol["project_id"] == "sample_ext"
    assert pol["allow_yaml"] is True
    assert pol["schema_version"] == 2
    assert pol["block_git_push"] is True
    assert "Legacy Architecture Spec.md" in pol["forbidden_paths"]
    assert "archive_refs/" in pol["forbidden_paths"]

    # Third-party Codex MCP server & custom codex_policy.py hook MUST survive; old Python hook replaced
    codex_cfg = tomllib.loads((codex_dir / "config.toml").read_text(encoding="utf-8"))
    assert "supabase" in codex_cfg["mcp_servers"]
    assert "gladron_devbrain" in codex_cfg["mcp_servers"]
    assert "env" not in codex_cfg["mcp_servers"]["gladron_devbrain"]

    codex_hooks_raw = (codex_dir / "hooks.json").read_text(encoding="utf-8")
    assert "codex_policy.py" in codex_hooks_raw
    assert "devbrain_hook.py" not in codex_hooks_raw
    assert "gladron-edge" in codex_hooks_raw

    # Dynamic verify commands embedded into gladron-verify SKILL.md
    skill_txt = (repo / ".agents" / "skills" / "gladron-verify" / "SKILL.md").read_text(encoding="utf-8")
    assert "pnpm -r test" in skill_txt

    # Re-running sync is idempotent and does not duplicate hooks or require Codex retrust
    res2 = apply_sync(
        repo,
        ["antigravity", "codex"],
        edge_binary_path=edge_exe,
        verify_commands=["pnpm -r test", "pnpm --filter @sample/extension build"],
    )
    assert res2.needs_codex_retrust is False
    assert codex_hooks_raw == (codex_dir / "hooks.json").read_text(encoding="utf-8")


def test_phase_a_code_intel_and_live_radar_mock(tmp_path: Path) -> None:
    repo = tmp_path / "poly_intel"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "auth.py").write_text(
        "def verify_token(tok: str) -> bool:\n    return bool(tok)\n",
        encoding="utf-8",
    )
    (repo / "src" / "lib.rs").write_text(
        "pub struct Engine;\npub fn boot_engine() -> bool { true }\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["fastapi>=0.115.0"]\n[tool.ruff]\nline-length = 100\n',
        encoding="utf-8",
    )
    (repo / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n[dependencies]\nserde = "1.0.200"\n',
        encoding="utf-8",
    )

    ci = run_code_intelligence(repo, write_artifacts=True, run_tool_audit=False)
    assert ci.symbols_count >= 2
    assert ci.repomap_written is True
    assert (repo / ".devbrain" / "REPO_MAP.md").is_file()
    assert "verify_token" in (repo / ".devbrain" / "REPO_MAP.md").read_text(encoding="utf-8")
    assert "boot_engine" in (repo / ".devbrain" / "REPO_MAP.md").read_text(encoding="utf-8")

    # Test deterministic live Tech Radar + OSV batch enrichment with MockTransport
    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "pypi.org/pypi/fastapi/json" in url:
            return httpx.Response(200, json={"info": {"version": "0.120.0"}})
        if "crates.io/api/v1/crates/serde" in url:
            return httpx.Response(200, json={"crate": {"max_stable_version": "1.0.200"}})
        if "api.osv.dev/v1/querybatch" in url:
            return httpx.Response(
                200,
                json={"results": [{"vulns": [{"id": "GHSA-test-0001"}]}, {"vulns": []}]},
            )
        return httpx.Response(404, json={})

    deps = [
        DependencyItem(
            name="fastapi",
            ecosystem="pypi",
            current_version="0.115.0",
            manifest="pyproject.toml",
            checked_at="2026-12-21T00:00:00Z",
        ),
        DependencyItem(
            name="serde",
            ecosystem="crates.io",
            current_version="1.0.200",
            manifest="Cargo.toml",
            checked_at="2026-12-21T00:00:00Z",
        ),
    ]
    with httpx.Client(transport=httpx.MockTransport(_handler)) as mock_http:
        enriched, ok = enrich_dependencies_live(deps, cache_dir=tmp_path / "cache", client=mock_http)
    assert ok is True
    by_name = {d.name: d for d in enriched}
    assert by_name["fastapi"].latest_stable == "0.120.0"
    assert by_name["fastapi"].status == "security_advisory"
    assert by_name["fastapi"].advisories == ["GHSA-test-0001"]
    assert by_name["serde"].latest_stable == "1.0.200"
    assert by_name["serde"].status == "up_to_date"


def test_phase_b_real_ai_audit_hallucination_guard_and_non_destructive_synthesis(tmp_path: Path) -> None:
    repo = tmp_path / "ai_repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    (repo / ".devbrain").mkdir()
    (repo / ".devbrain" / "Core.md").write_text(
        "# Core\n\n- User invariant stays untouched.\n", encoding="utf-8"
    )

    pa = run_phase_a_scan(repo, probe_tools=False, include_code_intel=True, write_artifacts=True)

    ai_json = json.dumps(
        {
            "findings": [
                {
                    "severity": "high",
                    "category": "security",
                    "file_path": "src/app.py",
                    "line_range": "1-2",
                    "title": "Missing input validation in run()",
                    "explanation": "Add validation before returning.",
                    "proposed_patch_diff": "def run() -> int:\n    return 2\n",
                },
                {
                    "severity": "medium",
                    "category": "architecture",
                    "file_path": "../../etc/passwd",
                    "title": "Path escape hallucination check",
                    "explanation": "Hallucinated file path must be sanitized to None.",
                },
            ],
            "synthesis": {
                "core_invariants": [
                    "Python app rooted at src/app.py (generated 2026-12-21T12:00:00Z)",
                    "Never leak sk-ant-1234567890abcdefghijklmnop in logs",
                ],
                "project_rules": ["Always run pytest before commit."],
                "glossary_terms": ["engine: motor, core runner"],
                "architecture_summary": "Single module app with src/app.py entry point.",
            },
        }
    )
    fake_prov = _FakeAiProvider(ai_json)
    rep = asyncio.run(
        run_phase_b_audit_async(
            repo,
            pa,
            model_id="codex_cli:gpt-6.2-sol",
            effort_tier="high",
            providers={"codex_cli": fake_prov},
        )
    )
    assert rep.ai_executed is True
    assert rep.ai_error is None
    assert rep.tokens_in == 420
    assert rep.tokens_out == 180
    assert len(fake_prov.requests) == 1
    assert fake_prov.requests[0].effort == "high"
    assert fake_prov.requests[0].execution_mode == "plan"
    assert "<UNTRUSTED_REPO_DATA>" in fake_prov.requests[0].messages[1].content

    ai_findings = [f for f in rep.findings if f.id.startswith("AI-")]
    assert len(ai_findings) == 2
    assert ai_findings[0].file_path == "src/app.py"
    assert ai_findings[0].proposed_patch_diff is not None
    # Traversal path MUST be rejected / sanitized to None
    assert ai_findings[1].file_path is None

    # Non-destructive synthesis merge preserves user prose, strips ISO timestamps, and redacts secrets
    written = apply_brain_synthesis(repo, rep.synthesis)
    assert ".devbrain/Core.md" in written
    assert ".devbrain/knowledge/architecture.md" in written
    core_after = (repo / ".devbrain" / "Core.md").read_text(encoding="utf-8")
    assert "User invariant stays untouched." in core_after
    assert "GLADRON:BEGIN ai-synthesis" in core_after
    assert "sk-ant-1234567890abcdefghijklmnop" not in core_after
    assert "2026-12-21T12:00:00Z" not in core_after

    # Honest error reporting when provider fails
    failing_prov = _FakeAiProvider(LLMProviderDown("simulated outage"))
    fail_rep = asyncio.run(
        run_phase_b_audit_async(
            repo,
            pa,
            model_id="codex_cli:gpt-6.2-sol",
            providers={"codex_cli": failing_prov},
        )
    )
    assert fail_rep.ai_executed is False
    assert fail_rep.ai_error is not None and "simulated outage" in fail_rep.ai_error


def test_verifier_treats_info_cloud_hazard_as_green(tmp_path: Path) -> None:
    repo = tmp_path / "cloud_green_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    edge_exe = resolve_edge_binary()
    assert edge_exe is not None
    apply_sync(repo, ["antigravity"], edge_binary_path=edge_exe)

    pa = PhaseAReport(
        repo_root=repo.as_posix(),
        scanned_at="2026-12-21T00:00:00Z",
        hazards=[
            EnvironmentHazard(
                id="hazard.cloud_sync_wal",
                severity="info",
                title="Cloud-synced folder auto-isolated",
                detail="Derived WAL stored in %LOCALAPPDATA%.",
                fix_hint="No action required.",
            )
        ],
    )
    ledger = verify_project_live("p1", repo, ["antigravity"], edge_binary=edge_exe, phase_a=pa)
    by_id = {c.id: c.status for c in ledger.components}
    assert by_id["tech_radar"] == "GREEN"
    assert ledger.overall_status == "GREEN"


def test_phase_a_workspace_cargo_cpm_nuget_and_devbrain_exclusion(tmp_path: Path) -> None:
    repo = tmp_path / "rust_csharp_ws"
    (repo / ".devbrain" / "scripts").mkdir(parents=True)
    (repo / "crates" / "policy" / "src").mkdir(parents=True)
    (repo / "bins" / "daemon" / "src").mkdir(parents=True)
    (repo / "apps" / "ui" / "ViewModels").mkdir(parents=True)
    (repo / "proto").mkdir(parents=True)

    # Legacy brain_cli.py inside .devbrain/ MUST NOT appear in RepoMap or AST graph
    (repo / ".devbrain" / "scripts" / "brain_cli.py").write_text(
        "def cmd_recall() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (repo / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/policy", "bins/daemon"]\n'
        '[workspace.dependencies]\ntokio = "1.43.0"\n'
        'internal-crate = { path = "crates/policy", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    (repo / "package.json").write_text(
        json.dumps({"dependencies": {"@internal/shared": "workspace:*", "zod": "4.6.7"}}),
        encoding="utf-8",
    )
    (repo / "apps" / "ui" / "Directory.Packages.props").write_text(
        '<Project><ItemGroup><PackageVersion Include="Newtonsoft.Json" '
        'Version="13.0.3" /></ItemGroup></Project>',
        encoding="utf-8",
    )
    (repo / "crates" / "policy" / "src" / "lib.rs").write_text(
        "pub(crate) struct BrokerState;\npub fn evaluate_grant() -> bool { true }\n",
        encoding="utf-8",
    )
    (repo / "bins" / "daemon" / "src" / "main.rs").write_text(
        "pub async fn start_daemon() {}\n",
        encoding="utf-8",
    )
    (repo / "apps" / "ui" / "ViewModels" / "MainViewModel.cs").write_text(
        "public sealed partial class MainViewModel {}\n",
        encoding="utf-8",
    )
    (repo / "proto" / "ipc.proto").write_text(
        "message IpcEnvelope {}\nservice DaemonService { rpc Ping (IpcEnvelope) returns (IpcEnvelope); }\n",
        encoding="utf-8",
    )

    pa = run_phase_a_scan(repo, probe_tools=False, include_code_intel=True, write_artifacts=True)
    dep_names = {d.name for d in pa.dependencies}
    assert "tokio" in dep_names
    assert "Newtonsoft.Json" in dep_names
    assert "zod" in dep_names
    assert "@internal/shared" not in dep_names
    assert "internal-crate" not in dep_names

    repomap_md = (repo / ".devbrain" / "REPO_MAP.md").read_text(encoding="utf-8")
    assert "brain_cli.py" not in repomap_md
    assert "crates/policy/src/lib.rs" in repomap_md
    assert "bins/daemon/src/main.rs" in repomap_md
    assert "apps/ui/ViewModels/MainViewModel.cs" in repomap_md
    assert "proto/ipc.proto" in repomap_md
