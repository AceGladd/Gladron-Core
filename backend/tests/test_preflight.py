"""Unit tests for preflight verification gates and ambiguity checker."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from app.codemap.provider import CodeGraph, Symbol, SymbolKind
from app.core.enums import ModuleKind, ModuleStatus, Severity
from app.llm.contract_tests import ContractTestFile, ContractTestSet
from app.llm.plan import ModuleView
from app.llm.preflight import Ambiguities, AmbiguityChecker, run_preflight
from app.llm.types import LLMMessage, Purpose
from app.techintel.tech_lock import Component, Source, TechLock, WindowsInfo


class FakeRouter:
    """Mock LLMRouter for structured preflight ambiguity calls."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.call_count = 0
        self.recorded_calls: list[dict[str, Any]] = []

    async def complete_structured(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        schema_model: type[Any],
        **kwargs: Any,
    ) -> Any:
        self.call_count += 1
        self.recorded_calls.append(
            {
                "project_id": project_id,
                "purpose": purpose,
                "messages": list(messages),
                "schema_model": schema_model,
            }
        )
        if not self.responses:
            raise RuntimeError(f"FakeRouter exhausted responses on call {self.call_count}")
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def _make_component(cid: str) -> Component:
    return Component(
        id=cid,
        kind="python-package",
        pinned="1.0.0",
        pinned_released_at="2026-01-01T00:00:00Z",
        latest_stable="1.0.0",
        latest_released_at="2026-01-01T00:00:00Z",
        status="active",
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=True, native_build_required=False),
        rejected_newer=[],
        sources=[Source(url="https://pypi.org", retrieved_at="2026-01-01T00:00:00Z", sha256="abc")],
        decision="approved",
        adr=None,
    )


def _make_tech_lock(components: list[Component]) -> TechLock:
    return TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="hash123",
        components=components,
    )


def _make_module_view(
    *,
    order_index: int = 1,
    title: str = "Test Feature Module",
    kind: ModuleKind = ModuleKind.FEATURE,
    criteria: tuple[str, ...] = ("Criterion 1 is verified", "Criterion 2 is verified"),
    allowed_paths: tuple[str, ...] = ("app/models.py",),
    allowed_deps: tuple[str, ...] = ("pydantic",),
) -> ModuleView:
    return ModuleView(
        id=f"mod-{order_index}",
        order_index=order_index,
        title=title,
        kind=kind,
        description="Module description for preflight test.",
        acceptance_criteria=criteria,
        allowed_paths=allowed_paths,
        allowed_dependencies=allowed_deps,
        risk_tags=("logic",),
    )


def test_preflight_fully_valid_passes_all_checks(tmp_path: Path) -> None:
    """A fully valid module passes with zero findings and all 8 checks recorded in checks_run."""
    repo = tmp_path / "repo"
    app_dir = repo / "app"
    app_dir.mkdir(parents=True, exist_ok=True)

    module = _make_module_view(allowed_paths=("app/models.py",), allowed_deps=("pydantic",))
    lock = _make_tech_lock([_make_component("pydantic")])
    ct_files = (
        ContractTestFile(path="tests/contract/test_mod_1_a.py", content="# test"),
    )
    contract_tests = ContractTestSet(files=ct_files, module_order=1)

    sym = Symbol(id="sym1", name="validate_user", kind=SymbolKind.FUNCTION, file="app/auth.py")
    graph = CodeGraph([sym], [])

    report = run_preflight(
        module=module,
        dependency_statuses={"mod-0": ModuleStatus.PASSED},
        graph=graph,
        repo=repo,
        tech_lock=lock,
        contract_tests=contract_tests,
        frozen_paths=("contracts/api.py",),
        open_arr_count=0,
        prompt_tokens=400,
        budget_tokens=1000,
        referenced_names=("validate_user",),
    )

    assert report.passed
    assert len(report.findings) == 0
    assert report.checks_run == (
        "P0_DEPENDENCY_NOT_PASSED",
        "P0_PATHS_INVALID",
        "P0_PIN_MISSING",
        "P0_CONTRACT_TESTS_MISSING",
        "P0_OPEN_ARR",
        "P0_PROMPT_TOO_LARGE",
        "P0_SYMBOL_UNKNOWN",
        "P0_REPO_PATH_MISSING",
    )


def test_preflight_dependency_not_passed(tmp_path: Path) -> None:
    """P0_DEPENDENCY_NOT_PASSED fails when any dependency has not PASSED."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    module = _make_module_view()

    # Failing case: dependency is READY instead of PASSED
    report = run_preflight(
        module=module,
        dependency_statuses={"mod-0": ModuleStatus.READY},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not report.passed
    assert any(f.rule_id == "P0_DEPENDENCY_NOT_PASSED" for f in report.findings)
    assert any(f.severity == Severity.HIGH for f in report.findings)


def test_preflight_paths_invalid_empty_escape_and_overlap(tmp_path: Path) -> None:
    """P0_PATHS_INVALID detects empty paths, directory escape, and contract overlap."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    # 1. Empty allowed_paths
    mod_empty = _make_module_view(allowed_paths=())
    rep1 = run_preflight(
        module=mod_empty,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not rep1.passed
    assert any(f.rule_id == "P0_PATHS_INVALID" and "empty" in f.message for f in rep1.findings)

    # 2. Path escaping repo boundary
    mod_escape = _make_module_view(allowed_paths=("../outside/foo.py",))
    rep2 = run_preflight(
        module=mod_escape,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not rep2.passed
    assert any(f.rule_id == "P0_PATHS_INVALID" and "escapes" in f.message for f in rep2.findings)

    # 3. Path overlapping frozen contract path for FEATURE module
    mod_overlap = _make_module_view(
        kind=ModuleKind.FEATURE,
        allowed_paths=("app/contracts/spec.py",),
    )
    rep3 = run_preflight(
        module=mod_overlap,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=("app/contracts/**",),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not rep3.passed
    assert any(f.rule_id == "P0_PATHS_INVALID" and "overlaps" in f.message for f in rep3.findings)


def test_preflight_frozen_path_overlap_only_for_non_contract_modules(tmp_path: Path) -> None:
    """A CONTRACT kind module is allowed to overlap frozen contract paths without finding."""
    repo = tmp_path / "repo"
    app_dir = repo / "app" / "contracts"
    app_dir.mkdir(parents=True, exist_ok=True)

    mod_contract = _make_module_view(
        kind=ModuleKind.CONTRACT,
        allowed_paths=("app/contracts/spec.py",),
    )
    rep = run_preflight(
        module=mod_contract,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=("app/contracts/**",),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not any(f.rule_id == "P0_PATHS_INVALID" and "overlaps" in f.message for f in rep.findings)


def test_preflight_pin_missing(tmp_path: Path) -> None:
    """P0_PIN_MISSING triggers when lock is absent or dependencies are unpinned."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    mod = _make_module_view(allowed_deps=("fastapi",))

    # Case 1: Tech lock is None while dependencies declared
    rep1 = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=None,
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not rep1.passed
    assert any(f.rule_id == "P0_PIN_MISSING" and "missing" in f.message for f in rep1.findings)

    # Case 2: Dependency not in lock
    lock = _make_tech_lock([_make_component("pydantic")])
    rep2 = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=lock,
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not rep2.passed
    assert any(f.rule_id == "P0_PIN_MISSING" and "fastapi" in f.message for f in rep2.findings)


def test_preflight_contract_tests_missing_and_few(tmp_path: Path) -> None:
    """P0_CONTRACT_TESTS_MISSING flags missing tests; P0_CONTRACT_TESTS_FEW flags too few tests."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    # 1. Feature module with contract_tests=None -> HIGH finding
    mod_feature = _make_module_view(kind=ModuleKind.FEATURE)
    rep1 = run_preflight(
        module=mod_feature,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=None,
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not rep1.passed
    assert any(
        f.rule_id == "P0_CONTRACT_TESTS_MISSING" and f.severity == Severity.HIGH for f in rep1.findings
    )

    # 2. Maint module with contract_tests=None -> exempt
    mod_maint = _make_module_view(kind=ModuleKind.MAINT)
    rep2 = run_preflight(
        module=mod_maint,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=None,
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not any(f.rule_id == "P0_CONTRACT_TESTS_MISSING" for f in rep2.findings)

    # 3. Too few contract tests (threshold: ceil(5 criteria / 2) = 3; provided: 1 file) -> MEDIUM finding
    mod_many_criteria = _make_module_view(
        criteria=("C1 is valid", "C2 is valid", "C3 is valid", "C4 is valid", "C5 is valid")
    )
    ct_one_file = ContractTestSet(
        files=(ContractTestFile(path="tests/contract/test_1.py", content="#"),),
        module_order=1,
    )
    rep3 = run_preflight(
        module=mod_many_criteria,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ct_one_file,
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert any(
        f.rule_id == "P0_CONTRACT_TESTS_FEW" and f.severity == Severity.MEDIUM for f in rep3.findings
    )


def test_preflight_open_arr_and_prompt_size(tmp_path: Path) -> None:
    """P0_OPEN_ARR flags pending ARRs and P0_PROMPT_TOO_LARGE flags token budget overruns."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    mod = _make_module_view()

    # 1. Open ARR count > 0
    rep1 = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=3,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert not rep1.passed
    assert any(f.rule_id == "P0_OPEN_ARR" and f.severity == Severity.HIGH for f in rep1.findings)

    # 2. Prompt tokens > budget tokens
    rep2 = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=1500,
        budget_tokens=1000,
    )
    assert not rep2.passed
    assert any(f.rule_id == "P0_PROMPT_TOO_LARGE" and f.severity == Severity.HIGH for f in rep2.findings)


def test_preflight_symbols_and_graph_none_advisory(tmp_path: Path) -> None:
    """P0_SYMBOL_UNKNOWN flags missing symbols, while graph=None emits an advisory note."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    mod = _make_module_view()

    # 1. graph is None -> advisory note, no symbol findings
    rep_none = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
        referenced_names=("some_symbol",),
    )
    assert "symbol checks skipped: no map" in rep_none.advisory_notes
    assert not any(f.rule_id == "P0_SYMBOL_UNKNOWN" for f in rep_none.findings)

    # 2. graph exists, but symbol missing -> MEDIUM finding
    sym = Symbol(id="s1", name="known_func", kind=SymbolKind.FUNCTION, file="app/core.py")
    graph = CodeGraph([sym], [])
    rep_missing = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=graph,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
        referenced_names=("missing_func",),
    )
    assert any(
        f.rule_id == "P0_SYMBOL_UNKNOWN" and f.severity == Severity.MEDIUM
        for f in rep_missing.findings
    )


def test_preflight_repo_path_missing(tmp_path: Path) -> None:
    """P0_REPO_PATH_MISSING triggers when parent directory is not creatable under repo."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    # Create a regular file that blocks creating subdirectories
    file_blocker = repo / "blocking_file.txt"
    file_blocker.write_text("regular file", encoding="utf-8")

    mod = _make_module_view(allowed_paths=("blocking_file.txt/nested/file.py",))
    rep = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=None,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
    )
    assert any(
        f.rule_id == "P0_REPO_PATH_MISSING" and f.severity == Severity.MEDIUM for f in rep.findings
    )


def test_preflight_medium_only_still_passed(tmp_path: Path) -> None:
    """Preflight report passed is True when only MEDIUM findings are present."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    sym = Symbol(id="s1", name="known_func", kind=SymbolKind.FUNCTION, file="app/core.py")
    graph = CodeGraph([sym], [])

    # Module with missing symbol (MEDIUM only)
    mod = _make_module_view(allowed_paths=("app/*.py",))
    rep = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=graph,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=0,
        prompt_tokens=100,
        budget_tokens=1000,
        referenced_names=("unknown_func",),
    )
    assert len(rep.findings) == 1
    assert rep.findings[0].severity == Severity.MEDIUM
    assert rep.passed  # Passed is True for MEDIUM only!


def test_preflight_deterministic_output_order(tmp_path: Path) -> None:
    """Findings in PreflightReport are deterministically ordered by rule_id then message."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    sym = Symbol(id="s1", name="known_func", kind=SymbolKind.FUNCTION, file="app/core.py")
    graph = CodeGraph([sym], [])

    # Triggers P0_OPEN_ARR (HIGH) and P0_SYMBOL_UNKNOWN (MEDIUM)
    mod = _make_module_view(allowed_paths=("app/*.py",))
    rep = run_preflight(
        module=mod,
        dependency_statuses={},
        graph=graph,
        repo=repo,
        tech_lock=_make_tech_lock([_make_component("pydantic")]),
        contract_tests=ContractTestSet(
            files=(ContractTestFile(path="tests/contract/t.py", content="#"),),
            module_order=1,
        ),
        frozen_paths=(),
        open_arr_count=1,
        prompt_tokens=100,
        budget_tokens=1000,
        referenced_names=("unknown_b", "unknown_a"),
    )
    rule_ids = [f.rule_id for f in rep.findings]
    assert rule_ids == sorted(rule_ids)


@pytest.mark.asyncio
async def test_ambiguity_checker_modes_and_resilience() -> None:
    """AmbiguityChecker returns notes in local/router modes, [] in off mode, and swallows exceptions."""
    ambig_response = Ambiguities(items=["Requirement on timeout is unspecified", "Auth fallback unclear"])

    # 1. Mode off -> []
    checker_off = AmbiguityChecker(router=FakeRouter([ambig_response]), mode="off")  # type: ignore[arg-type]  # type check workaround
    res_off = await checker_off.check("proj-1", "Task prompt")
    assert res_off == []

    # 2. Router is None -> []
    checker_none = AmbiguityChecker(router=None, mode="router")
    res_none = await checker_none.check("proj-1", "Task prompt")
    assert res_none == []

    # 3. Mode router -> returns items
    router_active = FakeRouter([ambig_response])
    checker_router = AmbiguityChecker(router=router_active, mode="router")  # type: ignore[arg-type]  # type check workaround
    res_router = await checker_router.check("proj-1", "Task prompt")
    assert res_router == ["Requirement on timeout is unspecified", "Auth fallback unclear"]
    assert router_active.call_count == 1
    # Check that task-prompt is fenced
    assert "label=task-prompt" in router_active.recorded_calls[0]["messages"][1].content

    # 4. Mode local -> returns items
    router_local = FakeRouter([ambig_response])
    checker_local = AmbiguityChecker(router=router_local, mode="local")  # type: ignore[arg-type]  # type check workaround
    res_local = await checker_local.check("proj-1", "Task prompt")
    assert res_local == ["Requirement on timeout is unspecified", "Auth fallback unclear"]

    # 5. Swallows exceptions -> returns []
    router_fail = FakeRouter([RuntimeError("Inference engine crashed")])
    checker_fail = AmbiguityChecker(router=router_fail, mode="router")  # type: ignore[arg-type]  # type check workaround
    res_fail = await checker_fail.check("proj-1", "Task prompt")
    assert res_fail == []
