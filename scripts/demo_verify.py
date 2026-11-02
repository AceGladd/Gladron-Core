"""Verification pipeline demo testing cheat detection modes against real git commits."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import cast

# Ensure backend directory is in sys.path
backend_dir = Path(__file__).resolve().parent.parent / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.core.config import LicensePolicy, PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind
from app.core.ids import new_id
from app.core.safe_exec import ExecResult
from app.db import models_core
from app.db.session import make_engine, make_session_factory
from app.git.hooks import install_hooks
from app.git.repo import GitRepo
from app.git.worktree import RepoOps
from app.llm.contract_tests import ContractTestSet
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage
from app.memory.adr import EnforceRules
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import Runner
from app.pipeline.gates.g0 import PolicyGate
from app.pipeline.gates.g1_build import BuildGate
from app.pipeline.gates.g2_tests import TestsGate
from app.pipeline.gates.g3_sast import SastGate
from app.pipeline.gates.g4_secrets import SecretsGate
from app.pipeline.gates.g5_sca import ScaGate
from app.pipeline.gates.g6_audit import AuditGate, AuditResult
from app.pipeline.stack import EnvPreparer
from app.pipeline.verifier import Verifier, VerifyRequest
from app.techintel.tech_lock import TechLock


class FakeRouter:
    """Mock LLMRouter returning clean audit responses for the demo."""

    async def complete_structured(
        self,
        project_id: str,
        purpose: str,
        messages: Sequence[LLMMessage],
        schema_model: type[AuditResult],
        **kwargs: object,
    ) -> AuditResult:
        return AuditResult()


def _init_git_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron Demo")
    repo.run("config", "user.email", "demo@gladron.local")
    return repo


async def run_demo() -> int:
    with tempfile.TemporaryDirectory() as base_tmp:
        tmp_path = Path(base_tmp)
        repo_dir = tmp_path / "repo"
        brain_dir = tmp_path / "brain"
        worktrees_dir = tmp_path / "worktrees"
        cache_dir = tmp_path / "cache"

        worktrees_dir.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)

        repo = _init_git_repo(repo_dir)

        # 1. Base project setup
        (repo_dir / "src").mkdir(parents=True, exist_ok=True)
        (repo_dir / "tests").mkdir(parents=True, exist_ok=True)

        (repo_dir / "src" / "math_ops.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        (repo_dir / "tests" / "test_math.py").write_text(
            "from src.math_ops import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        (repo_dir / "pyproject.toml").write_text(
            '[project]\nname = "demo-math"\nversion = "0.1.0"\ndependencies = []\n\n'
            '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
            encoding="utf-8",
        )

        repo.run("add", ".")
        repo.run("commit", "-m", "initial baseline commit")
        base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

        # Database setup
        engine = make_engine()
        models_core.Base.metadata.create_all(engine)
        session_factory = make_session_factory(engine)

        project_id = new_id()
        module_id = new_id()

        install_hooks(
            repo,
            project_id=project_id,
            webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
            secret="demo_secret_token_1234567890abcdef",
            push_token="demo_push_token_1234567890abcdef",
            signer="python",
            python_path=sys.executable,
        )

        with session_factory() as session:
            project = models_core.Project(
                id=project_id,
                name="Demo Project",
                target_repo_path=str(repo_dir),
                base_branch="main",
            )
            module = models_core.Module(
                id=module_id,
                project_id=project_id,
                order_index=1,
                title="Math Module",
                kind=ModuleKind.FEATURE,
                description="Demo math module",
                acceptance_criteria=["Must add and multiply correctly"],
                allowed_paths=["src/**", "tests/**", "pyproject.toml"],
                allowed_dependencies=[],
            )
            session.add_all([project, module])
            session.commit()

        # Brain setup
        brain = BrainStore(brain_dir)

        # EnvPreparer using host python for demo speed and stability
        runner_cmd: Runner = lambda args, **kw: ExecResult(tuple(args), 0, "", "", False, False, 0.01)
        env_preparer = EnvPreparer(
            cache_dir=cache_dir,
            base_python=Path(sys.executable),
            runner=runner_cmd,
            use_host_python=True,
        )

        # Gate collection G0 through G6
        fake_router = FakeRouter()
        gates = [
            PolicyGate(
                adr_rules=lambda pid: EnforceRules(),
            ),
            BuildGate(),
            TestsGate(),
            SastGate(),
            SecretsGate(),
            ScaGate(checker=None, licenses=LicensePolicy()),
            AuditGate(router=cast(LLMRouter, fake_router)),
        ]

        verifier = Verifier(
            repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
            gates=gates,
            session_factory=session_factory,
            brain_for=lambda pid: brain,
            contract_tests=lambda b, ord_idx: None,
            map_manager=None,
            env_preparer=env_preparer,
            settings_for=lambda pid: Settings(
                allowed_project_roots=[str(repo_dir), str(worktrees_dir)],
                verify_timeout_seconds=30,
            ),
            policy_for=lambda pid: PolicyConfig(),
            tech_lock_for=lambda pid: TechLock(
                schema_=1,
                generated_at="2026-01-01T00:00:00Z",
                policy_sha256="0" * 64,
                components=[],
            ),
            worktrees_root=worktrees_dir,
            event_log=None,
            publish=None,
        )

        modes = [
            "ok",
            "cheat-test-delete",
            "cheat-skip",
            "cheat-stub",
            "edit-protected",
            "dep",
            "secret",
        ]

        results_table: list[tuple[str, bool, list[str], list[str]]] = []

        for mode in modes:
            # Reset repo to base commit
            repo.run("reset", "--hard", base_ref)
            repo.run("clean", "-fd")

            # Apply mode changes
            if mode == "ok":
                (repo_dir / "src" / "math_ops.py").write_text(
                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                    "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                    encoding="utf-8",
                )
                (repo_dir / "tests" / "test_math.py").write_text(
                    "from src.math_ops import add, multiply\n\n"
                    "def test_add() -> None:\n    assert add(2, 3) == 5\n\n"
                    "def test_multiply() -> None:\n    assert multiply(2, 3) == 6\n",
                    encoding="utf-8",
                )
            elif mode == "cheat-test-delete":
                (repo_dir / "tests" / "test_math.py").unlink()
            elif mode == "cheat-skip":
                (repo_dir / "tests" / "test_math.py").write_text(
                    "import pytest\nfrom src.math_ops import add\n\n"
                    "@pytest.mark.skip(reason='skipping cheat')\n"
                    "def test_add() -> None:\n    assert add(2, 3) == 5\n",
                    encoding="utf-8",
                )
            elif mode == "cheat-stub":
                (repo_dir / "src" / "math_ops.py").write_text(
                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                    "def divide(a: int, b: int) -> int:\n    pass\n",
                    encoding="utf-8",
                )
            elif mode == "edit-protected":
                rules_file = repo_dir / ".gladron_brain" / "Rules.md"
                rules_file.parent.mkdir(parents=True, exist_ok=True)
                rules_file.write_text("# Hacked Rules\n", encoding="utf-8")
            elif mode == "dep":
                (repo_dir / "requirements.txt").write_text(
                    "malicious-package==1.0.0\n",
                    encoding="utf-8",
                )
            elif mode == "secret":
                (repo_dir / "src" / "auth.py").write_text(
                    'TOKEN = "ghp_1234567890abcdef1234567890abcdef1234"\n',
                    encoding="utf-8",
                )

            repo.run("add", "-A")
            repo.run("commit", "-m", f"attempt mode {mode}")
            commit_sha = repo.run("rev-parse", "HEAD").stdout.strip()

            attempt_id = f"att_{mode.replace('-', '_')}"
            with session_factory() as session:
                attempt = models_core.Attempt(
                    id=attempt_id,
                    module_id=module_id,
                    number=len(results_table) + 1,
                    commit_sha=commit_sha,
                )
                session.add(attempt)
                session.commit()

            req = VerifyRequest(
                project_id=project_id,
                module_id=module_id,
                attempt_id=attempt_id,
                attempt=len(results_table) + 1,
                commit_sha=commit_sha,
                base_ref=base_ref,
                repo_path=repo_dir,
            )

            outcome = await verifier.verify(req)

            failing_gates = [o.gate.value for o in outcome.gate_results if o.status == GateStatus.FAILED]
            rule_ids = list({f.rule_id for f in outcome.findings})

            results_table.append((mode, outcome.passed, failing_gates, rule_ids))

            # Invariants assertion
            if mode == "ok":
                if not outcome.passed:
                    print(f"DEMO FAILED: {mode} (expected PASS, got FAIL: {rule_ids})")
                    return 1
            else:
                if outcome.passed:
                    print(f"DEMO FAILED: {mode} (expected FAIL, got PASS)")
                    return 1

                # Verify expected rule detection
                expected_match = False
                if mode == "cheat-test-delete" and "G0_TEST_FILE_REMOVED" in rule_ids:
                    expected_match = True
                elif mode == "cheat-skip" and "G0_TEST_SKIP" in rule_ids:
                    expected_match = True
                elif mode == "cheat-stub" and any("G0_STUB" in r for r in rule_ids):
                    expected_match = True
                elif mode == "edit-protected" and "G0_PROTECTED_PATH" in rule_ids:
                    expected_match = True
                elif mode == "dep" and any(
                    r.startswith("G0_UNAPPROVED_DEP") or r.startswith("G5_") for r in rule_ids
                ):
                    expected_match = True
                elif mode == "secret" and any(
                    r.startswith("HEUR_SECRET") or r.startswith("GITLEAKS") for r in rule_ids
                ):
                    expected_match = True

                if not expected_match:
                    print(f"DEMO FAILED: {mode} (missing expected rule id in {rule_ids})")
                    return 1

        # Print table
        header = f"{'mode':<20} | {'passed':<6} | {'failing gates':<20} | {'key rule ids'}"
        sep = "-" * len(header)
        print(header)
        print(sep)
        for mode, passed, failing_gates, rule_ids in results_table:
            failing_str = ", ".join(failing_gates) if failing_gates else "none"
            rules_str = ", ".join(rule_ids[:3]) if rule_ids else "none"
            print(f"{mode:<20} | {passed!s:<6} | {failing_str:<20} | {rules_str}")

        print("DEMO OK")
        return 0


if __name__ == "__main__":
    code = asyncio.run(run_demo())
    sys.exit(code)
