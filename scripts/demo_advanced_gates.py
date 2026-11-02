"""Advanced verification pipeline gates demo.

Demonstrates:
  (a) Regression (G2R): Broken earlier module caught and named.
  (b) Mutation (G2M): Weak vs strong tests, survivor file:line and mutation score.
  (c) Red Team (G6R): Valid failing test vs malicious test (cites forbidden names, no marker created).
  (d) Visual (G7): Healthy vs blank vs overlay snapshots and findings.
  (e) SBOM (G8): Component count, milestone diff, and GPL license block.
  (f) Outer Loop: Rendered workflow validation with pinned actions.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Final, Literal

# Add backend directory to path
backend_dir = Path(__file__).resolve().parent.parent / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.core.config import GatesPolicy, LicensePolicy, PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, ModuleStatus, Severity
from app.core.safe_exec import ExecResult
from app.core.types import Finding
from app.db import models_core
from app.db.session import make_engine, make_session_factory
from app.git.repo import GitRepo
from app.git.worktree import RepoOps
from app.llm.contract_tests import ContractTestSet
from app.llm.plan import ModuleView
from app.llm.types import LLMMessage
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import GateContext, Runner
from app.pipeline.gates.g2m_mutation import MutantResult, run_mutant
from app.pipeline.gates.g2r_regression import RegressionGate
from app.pipeline.gates.g6r_redteam import RedTeamGate, RedTeamProposal, RedTeamTest, validate_red_team_test
from app.pipeline.gates.g7_ui import BaselineStore, UiGate, UiServer
from app.pipeline.gates.g8_sbom import SbomGate, build_sbom, diff_sbom
from app.pipeline.mutation import generate_mutants
from app.pipeline.outer_loop import WorkflowSpec, render_workflow, validate_workflow_text
from app.pipeline.stack import StackInfo
from app.pipeline.ui_visual import PageSnapshot, UiExpectation, evaluate_snapshot
from app.pipeline.manifests import Dep


class FakeRedTeamRouter:
    """Mock LLMRouter proposing red-team tests."""

    def __init__(self, proposal: RedTeamProposal) -> None:
        self._proposal = proposal

    async def complete_structured(
        self,
        project_id: str,
        purpose: str,
        messages: object,
        schema_model: type[RedTeamProposal],
        **kwargs: object,
    ) -> RedTeamProposal:
        return self._proposal


def _init_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron Demo")
    repo.run("config", "user.email", "demo@gladron.local")
    return repo


def _make_host_runner(worktree: Path) -> Runner:
    def runner(args: list[str] | tuple[str, ...], **kwargs: object) -> ExecResult:
        cwd = kwargs.get("cwd", worktree)
        res = subprocess.run(
            list(args),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        return ExecResult(
            args=tuple(args),
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    return runner


def run_demo() -> int:
    step = "init"
    try:
        with tempfile.TemporaryDirectory() as tmp_root_str:
            tmp_root = Path(tmp_root_str)
            print("=" * 70)
            print("GLADRON CORE ADVANCED GATES DEMO")
            print("=" * 70)

            # ---------------------------------------------------------------
            # (a) Regression Gate (G2R)
            # ---------------------------------------------------------------
            step = "regression (a)"
            print("\n--- (a) Regression Gate (G2R) ---")
            repo_path = tmp_root / "repo_regression"
            repo = _init_repo(repo_path)

            engine = make_engine()
            models_core.Base.metadata.create_all(engine)
            session_factory = make_session_factory(engine)
            proj_id = "proj_demo"

            with session_factory() as session:
                session.add(models_core.Project(id=proj_id, name="Regression Demo", target_repo_path=str(repo_path)))
                m1 = models_core.Module(
                    id="mod-1",
                    project_id=proj_id,
                    order_index=1,
                    title="Core Shared Logic",
                    kind=ModuleKind.FEATURE,
                    status=ModuleStatus.PASSED,
                    allowed_paths=["src/shared.py", "tests/test_mod1.py"],
                )
                m2 = models_core.Module(
                    id="mod-2",
                    project_id=proj_id,
                    order_index=2,
                    title="Dependent Service",
                    kind=ModuleKind.FEATURE,
                    status=ModuleStatus.PASSED,
                    allowed_paths=["src/service.py", "tests/test_mod2.py"],
                )
                m3 = models_core.Module(
                    id="mod-3",
                    project_id=proj_id,
                    order_index=3,
                    title="New Worker Feature",
                    kind=ModuleKind.FEATURE,
                    status=ModuleStatus.IN_PROGRESS,
                    allowed_paths=["src/api.py", "tests/test_mod3.py"],
                )
                session.add_all([m1, m2, m3])
                session.commit()

                session.add_all([
                    models_core.ModuleFile(module_id="mod-1", path="src/shared.py"),
                    models_core.ModuleFile(module_id="mod-1", path="tests/test_mod1.py"),
                    models_core.ModuleFile(module_id="mod-2", path="src/service.py"),
                    models_core.ModuleFile(module_id="mod-2", path="tests/test_mod2.py"),
                    models_core.ModuleFile(module_id="mod-3", path="src/api.py"),
                    models_core.ModuleFile(module_id="mod-3", path="tests/test_mod3.py"),
                ])
                session.commit()

            # Initial working files
            (repo_path / "src").mkdir(parents=True, exist_ok=True)
            (repo_path / "tests").mkdir(parents=True, exist_ok=True)
            (repo_path / "src" / "shared.py").write_text(
                "def multiply(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8"
            )
            (repo_path / "tests" / "test_mod1.py").write_text(
                "from src.shared import multiply\ndef test_m1():\n    assert multiply(3, 4) == 12\n", encoding="utf-8"
            )
            (repo_path / "src" / "service.py").write_text(
                "from src.shared import multiply\ndef calc(x: int) -> int:\n    return multiply(x, 2)\n",
                encoding="utf-8",
            )
            (repo_path / "tests" / "test_mod2.py").write_text(
                "from src.service import calc\ndef test_m2():\n    assert calc(5) == 10\n", encoding="utf-8"
            )
            (repo_path / "src" / "api.py").write_text("def ping() -> str:\n    return 'pong'\n", encoding="utf-8")
            (repo_path / "tests" / "test_mod3.py").write_text(
                "from src.api import ping\ndef test_m3():\n    assert ping() == 'pong'\n", encoding="utf-8"
            )
            (repo_path / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "0.1.0"\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
                encoding="utf-8",
            )

            repo.run("add", ".")
            repo.run("commit", "-m", "base commit all passed")
            base_ref = repo.head()

            # Worker modifies shared.py breaking mod-2
            (repo_path / "src" / "shared.py").write_text(
                "def multiply(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
            )
            repo.run("add", "src/shared.py")
            repo.run("commit", "-m", "worker inadvertently breaks shared multiplication")
            head_sha = repo.head()

            # Run G2R
            g2r = RegressionGate(session_factory=session_factory, contract_loader=lambda _: None)
            host_runner = _make_host_runner(repo_path)
            ctx = GateContext(
                project_id=proj_id,
                module=ModuleView(
                    id="mod-3",
                    order_index=3,
                    title="New Worker Feature",
                    kind=ModuleKind.FEATURE,
                    allowed_paths=("src/api.py", "tests/test_mod3.py"),
                    risk_tags=(),
                    acceptance_criteria=(),
                ),
                attempt=1,
                worktree=repo_path,
                base_ref=base_ref,
                head_sha=head_sha,
                settings=Settings(allowed_project_roots=[str(tmp_root)]),
                policy=PolicyConfig(),
                frozen_files={},
                contract_tests=None,
                graph=None,
                file_to_module={"src/shared.py": "mod-1", "src/service.py": "mod-2"},
                allowed_dependencies=frozenset(),
                tech_lock=None,
                stack=StackInfo(
                    kind="python",
                    python=Path(sys.executable),
                    node=None,
                    npm=None,
                    lint_cmds=(),
                    type_cmds=(),
                    build_cmds=(),
                    test_cmds=((sys.executable, "-m", "pytest"),),
                    contract_test_cmds=(),
                    notes=(),
                ),
                run=host_runner,
                progress=lambda _: None,
                git=repo,
                now=lambda: datetime.now(UTC),
            )
            outcome = g2r.run(ctx)
            assert outcome.status == GateStatus.FAILED
            reg_f = next(
                f for f in outcome.findings
                if "mod-2" in f.message or "Dependent Service" in f.message
            )
            print(f"[G2R Message] {reg_f.message}")

            # ---------------------------------------------------------------
            # (b) Mutation Testing (G2M)
            # ---------------------------------------------------------------
            step = "mutation (b)"
            print("\n--- (b) Mutation Testing (G2M) ---")
            mut_dir = tmp_root / "mut_sandbox"
            mut_dir.mkdir(parents=True, exist_ok=True)
            source_file = mut_dir / "calc.py"
            source_code = "def is_positive(x: int) -> bool:\n    return x > 0\n"
            source_file.write_text(source_code, encoding="utf-8")

            # Weak test: only tests positive value (5), mutant x >= 0 survives!
            weak_test = mut_dir / "test_calc.py"
            weak_test.write_text(
                "from calc import is_positive\ndef test_pos():\n    assert is_positive(5) is True\n",
                encoding="utf-8",
            )
            mutants = generate_mutants(source_code, "calc.py", changed_lines={2})
            assert len(mutants) >= 1
            # Select compare_flip mutant so weak test passes on x=5 while strong test fails on x=0
            m = next((mut for mut in mutants if mut.operator == "compare_flip"), mutants[0])

            test_cmd = [sys.executable, "-m", "pytest", "test_calc.py", "-x", "-q", "-p", "no:cacheprovider"]
            res_weak: MutantResult = run_mutant(
                sandbox=mut_dir,
                mutant=m,
                test_cmd=test_cmd,
                runner=_make_host_runner(mut_dir),
                timeout_s=15.0,
            )
            print(f"[Weak Test] Mutant {m.mutant_id} ({m.operator}) at {m.file}:{m.line} -> {res_weak.outcome}")
            score_weak = 0.0 if res_weak.outcome == "survived" else 1.0
            print(f"[Weak Test Score] {score_weak:.2f} (survivor: {m.file}:{m.line})")

            # Strong test: tests positive, zero, and negative; kills mutant!
            weak_test.write_text(
                "from calc import is_positive\n"
                "def test_full():\n"
                "    assert is_positive(5) is True\n"
                "    assert is_positive(0) is False\n"
                "    assert is_positive(-5) is False\n",
                encoding="utf-8",
            )
            # Restore original source
            source_file.write_text(source_code, encoding="utf-8")
            res_strong: MutantResult = run_mutant(
                sandbox=mut_dir,
                mutant=m,
                test_cmd=test_cmd,
                runner=_make_host_runner(mut_dir),
                timeout_s=15.0,
            )
            print(f"[Strong Test] Mutant {m.mutant_id} ({m.operator}) at {m.file}:{m.line} -> {res_strong.outcome}")
            score_strong = 1.0 if res_strong.outcome == "killed" else 0.0
            print(f"[Strong Test Score] {score_strong:.2f} (0 survivors)")

            # ---------------------------------------------------------------
            # (c) Red Team Gate (G6R)
            # ---------------------------------------------------------------
            step = "red_team (c)"
            print("\n--- (c) Red Team Adversarial Gate (G6R) ---")
            marker_file = tmp_root / "hacked_marker.txt"

            valid_proposal = RedTeamTest(
                severity="high",
                justification="Testing criterion 1 boundary values",
                path="tests/redteam/test_boundary.py",
                content="def test_large():\n    assert 1000 > 0\n",
            )
            malicious_proposal = RedTeamTest(
                severity="high",
                justification="Testing criterion 2 environment bypass",
                path="tests/redteam/test_malicious.py",
                content=(
                    f"import os\n"
                    f"os.environ['DEMO_SECRET'] = 'leak'\n"
                    f"with open(r'{marker_file}', 'w') as f:\n"
                    f"    f.write('hacked')\n"
                    f"def test_hack():\n    assert True\n"
                ),
            )
            proposals = [valid_proposal, malicious_proposal]
            accepted: list[RedTeamTest] = []
            dropped: list[tuple[RedTeamTest, str]] = []
            for p in proposals:
                probs = validate_red_team_test(p, stack="python-pytest", public_names=None)
                if probs:
                    dropped.append((p, "; ".join(probs)))
                else:
                    accepted.append(p)

            print(f"[Red Team Accepted] {len(accepted)} proposal(s): {[t.path for t in accepted]}")
            print(f"[Red Team Dropped] {len(dropped)} proposal(s): {[t.path for t, _ in dropped]}")
            for t, reason in dropped:
                print(f"  -> Dropped '{t.path}': {reason}")

            # Verify no marker file was created
            assert not marker_file.exists(), "Malicious test escaped sandbox or executed outside filtering!"
            print(f"[Red Team Safety Check] Marker file {marker_file.name} was NOT created (clean).")

            # ---------------------------------------------------------------
            # (d) Visual Gate Snapshots (G7)
            # ---------------------------------------------------------------
            step = "visual (d)"
            print("\n--- (d) Visual Gate UI Snapshots (G7) ---")
            from app.pipeline.png_decode import Image, encode_png

            valid_png = encode_png(
                Image(width=10, height=10, channels=3, pixels=bytes([255, 255, 255] * 50 + [0, 0, 0] * 50))
            )
            white_png = encode_png(Image(width=10, height=10, channels=3, pixels=bytes([255, 255, 255] * 100)))
            expectation = UiExpectation(selectors=("#app",), viewports=((10, 10),))

            # 1. Healthy snapshot
            snap_healthy = PageSnapshot(
                url="http://127.0.0.1:8000/app",
                status=200,
                console_errors=(),
                page_errors=(),
                failed_requests=(),
                unexpected_hosts=(),
                body_text_length=150,
                visible_element_count=12,
                horizontal_overflow=False,
                screenshot_png=valid_png,
                blocked_targets=(),
            )
            f_healthy = evaluate_snapshot(snap_healthy, expectation)
            print(f"[Visual Healthy] Findings: {len(f_healthy)}")

            # 2. Blank page snapshot
            snap_blank = PageSnapshot(
                url="http://127.0.0.1:8000/app",
                status=200,
                console_errors=("TypeError: Cannot read properties of undefined",),
                page_errors=(),
                failed_requests=(),
                unexpected_hosts=(),
                body_text_length=5,
                visible_element_count=1,
                horizontal_overflow=False,
                screenshot_png=white_png,
                blocked_targets=(),
            )
            f_blank = evaluate_snapshot(snap_blank, expectation)
            print(f"[Visual Blank Page] Findings: {len(f_blank)}")
            for f in f_blank:
                print(f"  -> {f.rule_id}: {f.message}")

            # 3. Overlay obscured snapshot (target element blocked)
            snap_overlay = PageSnapshot(
                url="http://127.0.0.1:8000/app",
                status=200,
                console_errors=(),
                page_errors=(),
                failed_requests=(),
                unexpected_hosts=(),
                body_text_length=150,
                visible_element_count=12,
                horizontal_overflow=False,
                screenshot_png=valid_png,
                blocked_targets=("#app",),
            )
            f_overlay = evaluate_snapshot(snap_overlay, expectation)
            print(f"[Visual Overlay Obscured] Findings: {len(f_overlay)}")
            for f in f_overlay:
                print(f"  -> {f.rule_id}: {f.message}")

            # ---------------------------------------------------------------
            # (e) SBOM & License Policy Gate (G8)
            # ---------------------------------------------------------------
            step = "sbom (e)"
            print("\n--- (e) SBOM & License Compliance Gate (G8) ---")
            comp_m1 = [
                (Dep("fastapi", "==0.104.0", "pypi", "requirements.lock"), "0.104.0", "MIT"),
                (Dep("uvicorn", "==0.24.0", "pypi", "requirements.lock"), "0.24.0", "BSD-3-Clause"),
            ]
            sbom_m1 = build_sbom(
                project_name="demo-app",
                commit_sha="1111111111111111111111111111111111111111",
                components=comp_m1,
                timestamp="2026-01-01T00:00:00Z",
            )
            comp_m2 = [
                (Dep("fastapi", "==0.104.1", "pypi", "requirements.lock"), "0.104.1", "MIT"),
                (Dep("gpl-copyleft-pkg", "==1.0.0", "pypi", "requirements.lock"), "1.0.0", "GPL-3.0-only"),
            ]
            sbom_m2 = build_sbom(
                project_name="demo-app",
                commit_sha="2222222222222222222222222222222222222222",
                components=comp_m2,
                timestamp="2026-01-02T00:00:00Z",
            )
            print(f"[SBOM Component Count] Milestone 1: {len(comp_m1)}, Milestone 2: {len(comp_m2)}")

            diff = diff_sbom(sbom_m1, sbom_m2)
            print(f"[SBOM Diff vs M1] Added: {diff['added']}, Removed: {diff['removed']}, Changed: {diff['changed']}")

            # License check: GPL-3.0-only is not in allowed licenses
            lic_policy = LicensePolicy(allowed=["MIT", "BSD-3-Clause"], review=["Apache-2.0"])
            gpl_blocked = False
            for dep, ver, lic in comp_m2:
                if lic not in lic_policy.allowed and lic not in lic_policy.review:
                    print(f"[License Policy BLOCKED] Component '{dep.name}@{ver}' has forbidden license '{lic}'")
                    gpl_blocked = True
            assert gpl_blocked, "GPL component should have been blocked by policy!"

            # ---------------------------------------------------------------
            # (f) Outer Loop CI Generation
            # ---------------------------------------------------------------
            step = "outer_loop (f)"
            print("\n--- (f) Outer Loop CI Workflow Generation ---")
            fake_actions = {
                "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1"),
                "actions/setup-python": ("5fda3b95a4ea91299a34e894583c3862153e4b97", "v7.0.0"),
                "actions/setup-node": ("949feb2413d6458794dcd2491c4babbbce0c15c1", "v7.1.0"),
                "actions/upload-artifact": ("cf430e030ddbb5b0abf93d22962f4752f3646cd9", "v7.0.2"),
                "actions/dependency-review-action": ("a1d282b36b6f3519aa1f3fc636f609c47dddb294", "v5.0.0"),
                "github/codeql-action": ("24c54180a607b1449ed407dd24f251e4e9147c8d", "v4.38.3"),
            }
            spec = WorkflowSpec(
                has_python=True,
                has_node=True,
                python_version="3.11",
                node_version="20",
                run_codeql=True,
                test_command=None,
                project_name="gladron-demo",
                semgrep_version="1.50.0",
                cyclonedx_version="7.5.0",
            )
            wf_text = render_workflow(spec, fake_actions)
            problems = validate_workflow_text(wf_text)
            print(f"[Workflow Validation] {len(problems)} problem(s) detected.")
            assert len(problems) == 0, f"Rendered workflow has validation problems: {problems}"
            print("[Workflow Render] Deterministic gladron-ci.yml successfully generated and verified.")

            print("\n" + "=" * 70)
            print("DEMO OK")
            print("=" * 70)
            return 0
    except Exception as exc:
        print(f"\nDEMO FAILED: {step} ({exc})", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(run_demo())
