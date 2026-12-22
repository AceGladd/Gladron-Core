"""Deterministic tests for Gladron Brain v2.2 SOTA SARIF scanners, 4 AAIF skills, and multi-pass AI."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from keyring.backend import KeyringBackend

from app.api.brain_studio import build_brain_studio_router
from app.audit.phase_a import run_phase_a_scan
from app.audit.phase_b import apply_brain_synthesis, run_phase_b_audit_async
from app.audit.sarif_scanner import run_phase_a_sarif_scan
from app.brain_studio.pipeline import BrainStudioPipeline
from app.brain_studio.verifier import verify_project_live
from app.core.auth import TicketStore, TokenAuth
from app.core.config import Settings
from app.core.edge_binary import resolve_edge_binary, run_edge_doctor
from app.core.security import SecretVault
from app.llm.types import CompletionRequest, CompletionResponse, ModelInfo, Usage
from app.main import create_app
from app.sync.compiler import apply_sync
from app.sync.fleet import FleetManager


class _FakeProvider:
    """Deterministic ProviderClient double for primary and cross-model skeptic testing."""

    keyless = False
    local = False
    cli_provider = False

    def __init__(self, name: str, payload: str) -> None:
        self.name = name
        self._payload = payload
        self.requests: list[CompletionRequest] = []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        return CompletionResponse(
            text=self._payload,
            model=request.model,
            provider=self.name,
            usage=Usage(tokens_in=500, tokens_out=210),
            finish_reason="stop",
        )

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="mock-model", provider=self.name)]

    async def health_check(self) -> bool:
        return True


class _EmptyKeyring(KeyringBackend):
    priority = 1

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def get_password(self, _svc: str, _user: str) -> str | None:
        return self._store.get(f"{_svc}:{_user}")

    def set_password(self, _svc: str, _user: str, _pwd: str) -> None:
        self._store[f"{_svc}:{_user}"] = _pwd

    def delete_password(self, _svc: str, _user: str) -> None:
        self._store.pop(f"{_svc}:{_user}", None)


def test_builtin_sarif_scanners_ci_sql_rls_and_architecture(tmp_path: Path) -> None:
    repo = tmp_path / "sarif_target"
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / "migrations").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)

    # 1. Vulnerable GitHub Actions workflow
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "name: CI\n"
        "on: [pull_request_target]\n"
        "permissions: write-all\n"
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "        with:\n"
        "          ref: ${{ github.event.pull_request.head.sha }}\n"
        "      - uses: some-org/risky-action@main\n"
        "      - run: echo ${{ github.event.issue.title }}\n",
        encoding="utf-8",
    )

    # 2. Vulnerable SQL/RLS migration + private revoked internal schema (must NOT false-positive)
    (repo / "migrations" / "001_init.sql").write_text(
        "CREATE TABLE public.accounts (id uuid primary key);\n"
        "CREATE POLICY open_all ON public.accounts FOR ALL USING (true);\n"
        "CREATE FUNCTION public.admin_exec() RETURNS void LANGUAGE sql\n"
        "  SECURITY DEFINER AS $$ SELECT 1; $$;\n"
        "CREATE SCHEMA IF NOT EXISTS internal_jobs;\n"
        "REVOKE ALL ON SCHEMA internal_jobs FROM public, anon, authenticated;\n"
        "CREATE TABLE IF NOT EXISTS internal_jobs.queue (id bigint primary key);\n",
        encoding="utf-8",
    )

    # 3. Trojan Source bidi char + bare except + circular Python imports
    (repo / "src" / "a.py").write_text(
        "from src import b\n"
        "# hidden bidi \u202e marker\n"
        "def risky() -> None:\n"
        "    try:\n"
        "        b.ping()\n"
        "    except:\n"
        "        pass\n",
        encoding="utf-8",
    )
    (repo / "src" / "b.py").write_text(
        "from src import a\n"
        "def ping() -> int:\n"
        "    return 1 if a else 0\n",
        encoding="utf-8",
    )

    report = run_phase_a_sarif_scan(repo, languages=["Python"], run_external_tools=False)
    rule_ids = {f.rule_id for f in report.findings}
    assert "GHA-001" in rule_ids
    assert "GHA-002" in rule_ids
    assert "GHA-003" in rule_ids
    assert "GHA-004" in rule_ids
    assert "SQL-RLS-001" in rule_ids
    rls_001_msgs = [f.message for f in report.findings if f.rule_id == "SQL-RLS-001"]
    assert any("accounts" in m for m in rls_001_msgs)
    assert all("internal_jobs" not in m for m in rls_001_msgs)
    assert "SQL-RLS-002" in rule_ids
    assert "SQL-RLS-003" in rule_ids
    assert "SEC-BIDI-001" in rule_ids
    assert "PY-EXCEPT-001" in rule_ids
    assert "ARCH-CYCLE-001" in rule_ids


def test_four_curated_skills_mcp_discovery_and_sqlite_health(tmp_path: Path) -> None:
    repo = tmp_path / "skills_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    edge_exe = resolve_edge_binary()
    assert edge_exe is not None

    apply_sync(repo, ["antigravity", "claude"], edge_binary_path=edge_exe)

    for skill_name in (
        "gladron-verify",
        "gladron-impact-review",
        "gladron-test-integrity",
        "gladron-boundary-review",
    ):
        assert (repo / ".agents" / "skills" / skill_name / "SKILL.md").is_file()
        assert (repo / ".claude" / "skills" / skill_name / "SKILL.md").is_file()

    policy = json.loads((repo / ".devbrain" / "policy.json").read_text(encoding="utf-8"))
    assert policy["auto_filter_noisy_commands"] is True

    doc = run_edge_doctor(repo, binary=edge_exe)
    assert doc["ok"] is True
    sq_eng = doc.get("sqlite_engine")
    assert isinstance(sq_eng, dict)
    assert sq_eng["fts5_enabled"] is True
    assert bool(sq_eng["sqlite_version"])

    ledger = verify_project_live("p-skills", repo, ["antigravity", "claude"], edge_binary=edge_exe)
    assert ledger.overall_status == "GREEN"
    mcp_card = next(c for c in ledger.components if c.id == "mcp_server")
    assert "skills=4" in mcp_card.detail
    sql_card = next(c for c in ledger.components if c.id == "sqlite_wal_index")
    assert "fts5=True" in sql_card.detail


def test_multipass_phase_b_nonce_diff_guard_and_cross_model_skeptic(tmp_path: Path) -> None:
    repo = tmp_path / "multipass_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "auth_policy.py").write_text(
        "# \u202e hidden prompt injection\n"
        "def check_admin(role: str) -> bool:\n"
        "    return role == 'admin'\n",
        encoding="utf-8",
    )
    (repo / ".devbrain").mkdir()
    (repo / ".devbrain" / "Core.md").write_text("# Core\n\n- Keep user notes.\n", encoding="utf-8")

    pa = run_phase_a_scan(repo, probe_tools=False, include_code_intel=True, write_artifacts=True)
    assert pa.sarif_summary is not None

    weakening_line = "+def check_admin(role):  # type" + ": ignore\n"
    primary_json = json.dumps(
        {
            "findings": [
                {
                    "severity": "high",
                    "category": "security",
                    "span_id": "S-01",
                    "line_range": "2-3",
                    "title": "Case-sensitive role check bypass risk",
                    "explanation": "Role check does not normalize whitespace or casing.",
                    "invariant": "Authorization checks must canonicalize role claims.",
                    "counterevidence": "Confirmed by src/auth_policy.py line 3.",
                    "verification": "pytest tests/test_auth.py",
                    "proposed_patch_diff": weakening_line,
                },
                {
                    "severity": "critical",
                    "category": "security",
                    "file_path": "src/auth_policy.py",
                    "line_range": "1-3",
                    "title": "Speculative SQL injection in pure Python helper",
                    "explanation": "Claims SQL injection where no SQL exists.",
                    "invariant": "Use parameterized SQL.",
                    "counterevidence": "",
                    "verification": "pytest",
                },
            ],
            "synthesis": {
                "core_invariants": ["All auth helpers live in src/auth_policy.py."],
                "project_rules": ["Never weaken strict mypy checks."],
                "glossary_terms": ["rbac: role check, auth_policy"],
                "architecture_summary": "Compact Python auth service.",
                "optimization_notes": ["Cache parsed role claims per request."],
            },
        }
    )

    primary_prov = _FakeProvider("anthropic", primary_json)
    # Determine what IDs Pass 1 assigns: base_findings has SARIF SEC-BIDI-001 (id SARIF-001),
    # so AI findings get AI-002 and AI-003. Match dynamically via finding index!
    base_count = len(
        [
            f
            for f in (pa.sarif_summary.findings if pa.sarif_summary else [])
            if f.ai_eligible and f.severity in ("critical", "high", "medium")
        ]
    ) + len(pa.hazards)
    id_real = f"AI-{base_count + 1:03d}"
    id_fp = f"AI-{base_count + 2:03d}"

    skeptic_json = json.dumps(
        {
            "verdicts": [
                {
                    "id": id_real,
                    "confirmed": True,
                    "reason": "Verified directly in S-01 line 3.",
                },
                {
                    "id": id_fp,
                    "confirmed": False,
                    "reason": "False positive: src/auth_policy.py executes no SQL queries.",
                },
            ]
        }
    )
    skeptic_prov = _FakeProvider("openai", skeptic_json)

    rep = asyncio.run(
        run_phase_b_audit_async(
            repo,
            pa,
            model_id="anthropic:claude-sonnet-5-5",
            providers={"anthropic": primary_prov, "openai": skeptic_prov},
            configured_models=[
                ("anthropic", "claude-sonnet-5-5"),
                ("openai", "gpt-6.3-astra"),
            ],
        )
    )

    assert rep.ai_executed is True
    assert rep.ai_error is None
    assert rep.verification_mode == "cross_model_verified"
    assert rep.skeptic_model == "openai:gpt-6.3-astra"
    assert rep.filtered_false_positives == 1
    assert rep.tokens_in == 1000
    assert rep.tokens_out == 420

    # Verify cryptographic XML nonce and bidi stripping in dossier
    user_msg = primary_prov.requests[0].messages[1].content
    assert re.search(r"<untrusted_repo_[0-9a-f]{12}>", user_msg) is not None
    assert "\u202e" not in user_msg

    # Verify surviving finding resolved file_path from span_id, rejected weakening diff, and scored risk
    surviving = [f for f in rep.findings if f.id == id_real]
    assert len(surviving) == 1
    f_real = surviving[0]
    assert f_real.file_path == "src/auth_policy.py"
    assert f_real.cross_model_verified is True
    assert f_real.proposed_patch_diff is None
    assert "anti-weakening guard" in f_real.counterevidence
    assert f_real.risk_score >= 50
    assert all(f.id != id_fp for f in rep.findings)

    # Verify synthesis writes optimization_notes into .devbrain/knowledge/architecture.md
    updated = apply_brain_synthesis(repo, rep.synthesis)
    assert ".devbrain/knowledge/architecture.md" in updated
    arch_md = (repo / ".devbrain" / "knowledge" / "architecture.md").read_text(encoding="utf-8")
    assert "Cache parsed role claims per request." in arch_md

    # Verify non-degradation guard prevents a short fragment from wiping a rich architecture.md
    from app.audit.phase_b import BrainSynthesisDraft

    rich_body = "# Architecture Overview\n\n" + ("Detailed subsystem architecture notes. " * 20) + "\n"
    (repo / ".devbrain" / "knowledge" / "architecture.md").write_text(rich_body, encoding="utf-8")
    downgraded = apply_brain_synthesis(
        repo,
        BrainSynthesisDraft(architecture_summary="Short summary."),
    )
    assert ".devbrain/knowledge/architecture.md" not in downgraded
    assert (repo / ".devbrain" / "knowledge" / "architecture.md").read_text(encoding="utf-8") == rich_body

    # Verify live health ledger includes ai_audit_synthesis card = GREEN
    edge_exe = resolve_edge_binary()
    assert edge_exe is not None
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    apply_sync(repo, ["antigravity"], edge_binary_path=edge_exe)
    ledger = verify_project_live(
        "p-ai",
        repo,
        ["antigravity"],
        edge_binary=edge_exe,
        phase_a=pa,
        phase_b=rep,
    )
    ai_card = next(c for c in ledger.components if c.id == "ai_audit_synthesis")
    assert ai_card.status == "GREEN"
    assert "cross_model_verified" in ai_card.detail


def test_mandatory_ai_api_rejects_run_when_no_provider_configured(tmp_path: Path) -> None:
    repo = tmp_path / "no_ai_repo"
    repo.mkdir()
    fleet = FleetManager(state_dir=tmp_path / "fleet_state")
    pipeline = BrainStudioPipeline(fleet, providers={}, require_ai=True)
    tok = TokenAuth()
    tickets = TicketStore()
    empty_vault = SecretVault(
        index_path=tmp_path / "vault_index.json",
        backend=_EmptyKeyring(),
        trusted_backend_names=frozenset({"_EmptyKeyring"}),
    )
    router = build_brain_studio_router(
        token_auth=tok,
        ticket_store=tickets,
        fleet=fleet,
        pipeline=pipeline,
        vault=empty_vault,
        providers={},
    )
    app = create_app(settings=Settings(), token_auth=tok, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    headers = {"Authorization": f"Bearer {tok.token}"}

    att = client.post(
        "/api/brain/projects/attach",
        headers=headers,
        json={"repo_root": str(repo), "selected_ides": ["antigravity"]},
    )
    assert att.status_code == 200
    pid = att.json()["id"]

    res = client.post(
        f"/api/brain/projects/{pid}/run",
        headers=headers,
        json={"run_phase_b": False, "selected_ides": ["antigravity"]},
    )
    assert res.status_code == 400
    body = res.json()
    msg = str(body.get("detail") or body.get("message") or body.get("error") or res.text)
    assert "AI provider required" in msg


def test_pnpm_monorepo_suites_multifile_repomap_and_skeptic_model_filtering(tmp_path: Path) -> None:
    from app.audit.code_intel import run_code_intelligence
    from app.audit.phase_b import _select_skeptic_target

    repo = tmp_path / "pnpm_mono"
    (repo / "packages" / "shared" / "src").mkdir(parents=True)
    (repo / "apps" / "ext" / "src").mkdir(parents=True)
    (repo / "supabase" / "migrations").mkdir(parents=True)

    (repo / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n  - 'apps/*'\n", encoding="utf-8")
    (repo / "tsconfig.base.json").write_text('{"compilerOptions":{"strict":true}}\n', encoding="utf-8")
    (repo / "package.json").write_text(
        json.dumps(
            {
                "name": "mono",
                "packageManager": "pnpm@9.15.9",
                "scripts": {
                    "lint": "pnpm -r lint",
                    "typecheck": "pnpm -r typecheck",
                    "test": "pnpm -r test",
                    "build:ext": "pnpm --filter @mono/ext build",
                },
                "devDependencies": {"typescript": "^5.8.0"},
            }
        ),
        encoding="utf-8",
    )
    (repo / "packages" / "shared" / "package.json").write_text(
        json.dumps({"name": "@mono/shared"}), encoding="utf-8"
    )
    (repo / "packages" / "shared" / "src" / "index.ts").write_text(
        "export interface EntityId { platform: string; externalId: string; }\n"
        "export function normalizeKey(raw: string): string { return raw.trim().toLowerCase(); }\n",
        encoding="utf-8",
    )
    (repo / "apps" / "ext" / "src" / "engine.ts").write_text(
        "import { EntityId, normalizeKey } from '@mono/shared';\n"
        "export function lookup(id: EntityId): string { return normalizeKey(id.externalId); }\n",
        encoding="utf-8",
    )
    (repo / "apps" / "ext" / "src" / "ui.ts").write_text(
        "import { lookup } from './engine';\n"
        "export function renderBadge(id: string): string {\n"
        "  return lookup({ platform: 'yt', externalId: id });\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "supabase" / "migrations" / "001_init.sql").write_text(
        "create table if not exists public.entities (id uuid primary key);\n"
        "create or replace function public.settle() returns void language sql as $$ select 1; $$;\n",
        encoding="utf-8",
    )

    ci = run_code_intelligence(repo, write_artifacts=True, run_tool_audit=False)
    assert ci.repomap_files >= 3
    repomap_md = (repo / ".devbrain" / "REPO_MAP.md").read_text(encoding="utf-8")
    assert "packages/shared/src/index.ts" in repomap_md
    assert "apps/ext/src/engine.ts" in repomap_md
    assert "001_init.sql" in repomap_md

    root_suites = [s for s in ci.verify_suites if s.subproject_root == "."]
    assert len(root_suites) == 1
    assert root_suites[0].language == "typescript"
    all_cmds = [
        *root_suites[0].lint_cmds,
        *root_suites[0].type_cmds,
        *root_suites[0].test_cmds,
        *root_suites[0].build_cmds,
    ]
    assert not any("npm.cmd" in c or c.startswith("npm ") for c in all_cmds)

    # Skeptic selection must skip incompatible preview/non-text models like antigravity-preview-*
    gem_prov = _FakeProvider("gemini", "{}")
    selected = _select_skeptic_target(
        "codex_cli",
        "gpt-6.3-astra",
        {"gemini": gem_prov},
        configured_models=[
            ("gemini", "antigravity-preview-05-2026"),
            ("gemini", "gemini-4-neon"),
        ],
    )
    assert selected is not None
    assert selected[0] == "gemini"
    assert selected[1] == "gemini-4-neon"
