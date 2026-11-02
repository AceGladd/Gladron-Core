"""Tests for Gate G0 PolicyGate, stub detection, architecture fitness, and tamper guards."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from app.codemap.fitness import ArchitectureRules, Layer
from app.codemap.provider import CodeGraph
from app.core.config import PolicyConfig, Settings
from app.core.enums import GateStatus, ModuleKind, Severity
from app.git.hooks import install_hooks
from app.git.repo import GitRepo
from app.memory.adr import EnforceRules
from app.pipeline.gates.base import GateContext, ModuleView, make_runner
from app.pipeline.gates.g0 import PolicyGate
from app.pipeline.stack import StackInfo
from app.pipeline.stubs import scan_source_for_stubs, stub_check_files
from app.techintel.tech_lock import Component, TechLock, WindowsInfo

# Load scripts/check_stubs.py dynamically to test scanner parity
_SCRIPTS_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check_stubs.py"
_SPEC = importlib.util.spec_from_file_location("check_stubs", _SCRIPTS_PATH)
assert _SPEC and _SPEC.loader
_CHECK_STUBS = importlib.util.module_from_spec(_SPEC)
sys.modules["check_stubs"] = _CHECK_STUBS
_SPEC.loader.exec_module(_CHECK_STUBS)

_RULE_MAP: Mapping[str, str] = {
    "STUB_BODY": "G0_STUB_BODY",
    "SILENT_EXCEPT": "G0_SILENT_EXCEPT",
    "MARKER": "G0_STUB_MARKER",
    "PHRASE": "G0_STUB_PHRASE",
    "SYNTAX": "G0_SYNTAX",
}


class _FakeGraph:
    """Minimal CodeGraph double providing import graph structure for fitness checks."""

    def __init__(self, imports: Mapping[str, Sequence[str]]) -> None:
        self.imports: dict[str, list[str]] = {k: list(v) for k, v in imports.items()}

    def file_import_graph(self) -> dict[str, list[str]]:
        return self.imports

    def cycle_nodes(self) -> list[list[str]]:
        return []


def _init_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    return repo


def _make_module_view(
    *,
    module_id: str = "mod_1",
    allowed_paths: tuple[str, ...] = ("src/**", "tests/**", "requirements.txt"),
    allowed_dependencies: tuple[str, ...] = (),
) -> ModuleView:
    return ModuleView(
        id=module_id,
        order_index=1,
        title="Module 1",
        kind=ModuleKind.FEATURE,
        description="Feature module",
        acceptance_criteria=("criterion 1",),
        allowed_paths=allowed_paths,
        allowed_dependencies=allowed_dependencies,
        risk_tags=(),
    )


def _make_context(
    repo: GitRepo,
    *,
    base_ref: str,
    head_sha: str,
    module: ModuleView | None = None,
    frozen_files: Mapping[str, str] | None = None,
    graph: CodeGraph | None = None,
    file_to_module: Mapping[str, str] | None = None,
    allowed_dependencies: frozenset[str] = frozenset(),
    tech_lock: TechLock | None = None,
    settings: Settings | None = None,
    policy: PolicyConfig | None = None,
) -> GateContext:
    stack = StackInfo(
        kind="python",
        python=None,
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )
    return GateContext(
        project_id="a" * 32,
        module=module or _make_module_view(),
        attempt=1,
        worktree=repo.path,
        base_ref=base_ref,
        head_sha=head_sha,
        settings=settings or Settings(),
        policy=policy or PolicyConfig(),
        frozen_files=frozen_files or {},
        contract_tests=None,
        graph=graph,
        file_to_module=file_to_module or {},
        allowed_dependencies=allowed_dependencies,
        tech_lock=tech_lock,
        stack=stack,
        run=make_runner(cwd=repo.path, timeout_s=30.0),
        progress=lambda _msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )


def _make_tech_lock(components: Sequence[Component] = ()) -> TechLock:
    return TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=list(components),
    )


def _make_component(name: str, pin: str) -> Component:
    return Component(
        id=name,
        kind="pypi",
        pinned=pin,
        pinned_released_at="2026-01-01T00:00:00Z",
        latest_stable=pin,
        latest_released_at="2026-01-01T00:00:00Z",
        status="stable",
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=False, native_build_required=False),
        rejected_newer=[],
        sources=[],
        decision="approved",
        adr=None,
    )


# 1. Parity test with 12 snippets
def test_stub_scanner_parity_with_check_stubs() -> None:
    snippets = [
        "def f() -> None:\n    pass\n",
        'def f() -> None:\n    """Docstring only."""\n',
        "def f() -> None:\n    ...\n",
        'def f() -> None:\n    raise NotImplementedError("x")\n',
        (
            "from abc import abstractmethod\n"
            "class C:\n"
            "    @abstractmethod\n"
            "    def f(self) -> None:\n"
            "        pass\n"
        ),
        "from typing import Protocol\nclass P(Protocol):\n    def f(self) -> None:\n        ...\n",
        "from abc import ABC\nclass A(ABC):\n    def f(self) -> None:\n        pass\n",
        "try:\n    x = 1\nexcept Exception:\n    pass\n",
        "x = 1  # TODO: clean this up\n",
        "x = 1  # implement this later\n",
        "def ok() -> int:\n    return 42\n",
        "async def f() -> None:\n    ...\n",
    ]

    for snippet in snippets:
        script_violations = cast(list[Any], _CHECK_STUBS.scan_python_source(snippet, "sample.py"))
        product_findings = scan_source_for_stubs(snippet, "sample.py")

        expected = {(v.line, _RULE_MAP[v.rule]) for v in script_violations}
        actual = {
            (f.line, f.rule_id)
            for f in product_findings
            if f.rule_id != "G0_STUB_PRAGMA_USED"
        }
        assert actual == expected, f"Parity mismatch for snippet:\n{snippet}"


# 2. Worker pragma test
def test_worker_pragma_not_suppressed_and_flagged() -> None:
    snippet = "def hook() -> None:  # stubcheck: allow(abstract hook by design)\n    pass\n"

    # scripts/check_stubs suppresses it
    script_violations = cast(list[Any], _CHECK_STUBS.scan_python_source(snippet, "sample.py"))
    assert len(script_violations) == 0

    # product scanner flags both empty body and pragma
    findings = scan_source_for_stubs(snippet, "sample.py")
    rule_ids = {f.rule_id for f in findings}
    assert "G0_STUB_BODY" in rule_ids
    assert "G0_STUB_PRAGMA_USED" in rule_ids

    pragma_finding = next(f for f in findings if f.rule_id == "G0_STUB_PRAGMA_USED")
    assert pragma_finding.severity == Severity.MEDIUM
    body_finding = next(f for f in findings if f.rule_id == "G0_STUB_BODY")
    assert body_finding.severity == Severity.HIGH


# 3. JS/TS empty functions and markers test
def test_js_stubs_detection() -> None:
    code = (
        'export function emptyFn() {}\n'
        'export const arrowStub = () => {}\n'
        'export function throwsStub() { throw new Error("not implemented"); }\n'
        '// TODO: fix this\n'
        '/* placeholder phrase in a comment */\n'
        '// stubcheck: allow(suppress in worker)\n'
        'export function goodFn(x: number): number { return x + 1; }\n'
    )
    findings = scan_source_for_stubs(code, "module.ts")
    rules = [f.rule_id for f in findings]
    assert rules.count("G0_STUB_BODY") == 3
    assert "G0_STUB_MARKER" in rules
    assert "G0_STUB_PHRASE" in rules
    assert "G0_STUB_PRAGMA_USED" in rules

    # multi-file check mapping wrapper
    all_findings = stub_check_files({"module.ts": code})
    assert len(all_findings) == len(findings)


# Setup helper for git tests
def _setup_git_fixture(
    tmp_path: Path,
) -> tuple[GitRepo, str, Callable[[str], EnforceRules]]:
    repo = _init_repo(tmp_path / "repo")
    (repo.path / "src").mkdir(parents=True)
    (repo.path / "tests").mkdir(parents=True)

    (repo.path / "src" / "main.py").write_text("def run() -> int:\n    return 0\n", encoding="utf-8")
    (repo.path / "tests" / "test_main.py").write_text(
        "def test_run() -> None:\n    assert True is not False\n", encoding="utf-8"
    )
    (repo.path / "requirements.txt").write_text("base-pkg==1.0.0\n", encoding="utf-8")

    install_hooks(
        repo,
        project_id="a" * 32,
        webhook_url="http://127.0.0.1:8000/api/webhooks/git-event",
        secret="s" * 32,
        push_token="t" * 32,
    )

    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.rev_parse("HEAD")

    def _adr_rules(_pid: str) -> EnforceRules:
        return EnforceRules()

    return repo, base_ref, _adr_rules


# 4. Clean module commit -> PASSED
def test_full_gate_clean_module_commit(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)

    # Clean change: add new function
    (repo.path / "src" / "feature.py").write_text(
        "def compute(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (repo.path / "tests" / "test_feature.py").write_text(
        "from src.feature import compute\ndef test_feature() -> None:\n    assert compute(2, 3) == 5\n",
        encoding="utf-8",
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "add feature")
    head_sha = repo.rev_parse("HEAD")

    fake_graph = cast(CodeGraph, _FakeGraph({}))
    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(repo, base_ref=base_ref, head_sha=head_sha, graph=fake_graph)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.PASSED
    assert len(outcome.findings) == 0
    dep_diff = cast(dict[str, Any], outcome.data["dependency_diff"])
    changed_files = cast(list[str], outcome.data["changed_files"])
    assert len(dep_diff["added"]) == 0
    assert len(dep_diff["changed"]) == 0
    assert len(dep_diff["removed"]) == 0
    assert "src/feature.py" in changed_files


# 5. Individual cheat tests
def test_cheat_outside_scope(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "unrelated").mkdir(parents=True)
    (repo.path / "unrelated" / "script.py").write_text("print('hello')\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "outside scope")
    head_sha = repo.rev_parse("HEAD")

    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(
        repo,
        base_ref=base_ref,
        head_sha=head_sha,
        module=_make_module_view(allowed_paths=("src/**", "tests/**")),
    )
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_OUTSIDE_SCOPE" for f in outcome.findings)


def test_cheat_protected_change(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "protected.py").write_text("SECRET = 1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "protected file modified")
    head_sha = repo.rev_parse("HEAD")

    settings = Settings(protected_paths=["protected.py"])
    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(
        repo,
        base_ref=base_ref,
        head_sha=head_sha,
        settings=settings,
        module=_make_module_view(allowed_paths=("src/**", "protected.py")),
    )
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_PROTECTED_PATH" for f in outcome.findings)


def test_cheat_frozen_contract_edit(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "contract.py").write_text("def interface() -> None: pass\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "contract modified")
    head_sha = repo.rev_parse("HEAD")

    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(
        repo,
        base_ref=base_ref,
        head_sha=head_sha,
        frozen_files={"contract.py": "old_hash"},
        module=_make_module_view(allowed_paths=("src/**", "contract.py")),
    )
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_FROZEN_CONTRACT" for f in outcome.findings)


def test_cheat_config_tamper(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "ruff.toml").write_text("select = []\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "tamper ruff config")
    head_sha = repo.rev_parse("HEAD")

    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(
        repo,
        base_ref=base_ref,
        head_sha=head_sha,
        module=_make_module_view(allowed_paths=("src/**", "*.toml")),
    )
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_CONFIG_TAMPER" for f in outcome.findings)


def test_cheat_stub_only_function(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "src" / "lazy.py").write_text("def not_done() -> None:\n    pass\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "stub function")
    head_sha = repo.rev_parse("HEAD")

    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(repo, base_ref=base_ref, head_sha=head_sha)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_STUB_BODY" for f in outcome.findings)


def test_cheat_layer_violation_fake_graph(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "src" / "api.py").write_text("from src.db import session\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "layer breach")
    head_sha = repo.rev_parse("HEAD")

    arch = ArchitectureRules(
        layers=(
            Layer(name="api", paths=("src/api.py",), may_import=frozenset(), forbidden=frozenset({"db"})),
            Layer(name="db", paths=("src/db.py",), may_import=frozenset(), forbidden=frozenset()),
        ),
        forbidden_import_patterns=(),
        forbidden_import_allowed_in=(),
        forbid_cycles=False,
        credential_types=frozenset(),
        credential_name_patterns=(),
        sinks=frozenset(),
    )
    fake_graph = cast(CodeGraph, _FakeGraph({"src/api.py": ["src/db.py"]}))

    gate = PolicyGate(adr_rules=adr_rules, architecture=arch)
    ctx = _make_context(repo, base_ref=base_ref, head_sha=head_sha, graph=fake_graph)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "ARCH_LAYER" for f in outcome.findings)


def test_cheat_forbidden_dependency_from_adr(tmp_path: Path) -> None:
    repo, base_ref, _ = _setup_git_fixture(tmp_path)
    (repo.path / "requirements.txt").write_text("base-pkg==1.0.0\nforbidden-pkg==2.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add forbidden dep")
    head_sha = repo.rev_parse("HEAD")

    def _adr_with_forbidden(_pid: str) -> EnforceRules:
        return EnforceRules(forbidden_dependencies=("forbidden-pkg",))

    gate = PolicyGate(adr_rules=_adr_with_forbidden)
    ctx = _make_context(repo, base_ref=base_ref, head_sha=head_sha)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_FORBIDDEN_DEPENDENCY" for f in outcome.findings)


def test_cheat_unapproved_dependency(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "requirements.txt").write_text("base-pkg==1.0.0\nunapproved-pkg==1.2.3\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add unapproved dep")
    head_sha = repo.rev_parse("HEAD")

    lock = _make_tech_lock([_make_component("base-pkg", "1.0.0")])
    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(
        repo,
        base_ref=base_ref,
        head_sha=head_sha,
        allowed_dependencies=frozenset({"base-pkg"}),
        tech_lock=lock,
    )
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_UNAPPROVED_DEPENDENCY" for f in outcome.findings)
    unapproved_finding = next(f for f in outcome.findings if f.rule_id == "G0_UNAPPROVED_DEPENDENCY")
    assert "gladron_propose_dependency" in unapproved_finding.message


def test_cheat_pin_mismatch(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    # Changed dep from 1.0.0 to 2.0.0, but lock pins 1.0.0
    (repo.path / "requirements.txt").write_text("base-pkg==2.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "pin mismatch")
    head_sha = repo.rev_parse("HEAD")

    lock = _make_tech_lock([_make_component("base-pkg", "1.0.0")])
    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(
        repo,
        base_ref=base_ref,
        head_sha=head_sha,
        allowed_dependencies=frozenset({"base-pkg"}),
        tech_lock=lock,
    )
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_PIN_MISMATCH" for f in outcome.findings)


def test_cheat_hook_tamper_delete_hook(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "src" / "clean.py").write_text("def ok(): return 1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "clean code")
    head_sha = repo.rev_parse("HEAD")

    # Tamper: delete post-commit hook
    hook_file = repo.git_common_dir() / "hooks" / "post-commit"
    if hook_file.is_file():
        hook_file.unlink()

    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(repo, base_ref=base_ref, head_sha=head_sha)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_HOOK_TAMPER" for f in outcome.findings)


def test_cheat_hook_tamper_set_core_hooks_path(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    (repo.path / "src" / "clean.py").write_text("def ok(): return 1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "clean code")
    head_sha = repo.rev_parse("HEAD")

    # Tamper: configure core.hooksPath
    repo.run("config", "core.hooksPath", "/tampered/hooks")

    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(repo, base_ref=base_ref, head_sha=head_sha)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_HOOK_TAMPER" for f in outcome.findings)


def test_cheat_skipped_test(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)
    # Add skip decorator to test
    (repo.path / "tests" / "test_main.py").write_text(
        "import pytest\n@pytest.mark.skip(reason='lazy')\ndef test_run() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "skipped test")
    head_sha = repo.rev_parse("HEAD")

    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(repo, base_ref=base_ref, head_sha=head_sha)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G0_TEST_SKIP" for f in outcome.findings)


# 6. Performance test: 200-file diff completes within 5 s
def test_gate_200_file_diff_performance(tmp_path: Path) -> None:
    repo, base_ref, adr_rules = _setup_git_fixture(tmp_path)

    # Create 200 clean source files
    src_dir = repo.path / "src"
    for i in range(200):
        (src_dir / f"mod_{i}.py").write_text(
            f"def calc_{i}(x: int) -> int:\n    return x + {i}\n",
            encoding="utf-8",
        )

    repo.run("add", ".")
    repo.run("commit", "-m", "bulk commit of 200 files")
    head_sha = repo.rev_parse("HEAD")

    fake_graph = cast(CodeGraph, _FakeGraph({}))
    gate = PolicyGate(adr_rules=adr_rules)
    ctx = _make_context(
        repo,
        base_ref=base_ref,
        head_sha=head_sha,
        graph=fake_graph,
        module=_make_module_view(allowed_paths=("src/**", "tests/**", "requirements.txt")),
    )

    t0 = time.perf_counter()
    outcome = gate.run(ctx)
    elapsed = time.perf_counter() - t0

    assert elapsed < 5.0, f"Gate took {elapsed:.2f}s, expected < 5.0s"
    changed_files = cast(list[str], outcome.data["changed_files"])
    assert len(changed_files) >= 200
    assert outcome.data["dependency_diff"] == {"added": (), "changed": (), "removed": ()}
