"""Unit tests for contract test detection, validation, generation, brain persistence, and materialization."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from app.core.enums import ModuleKind
from app.core.errors import PathEscapeError, ValidationFailure
from app.llm.contract_tests import (
    ContractTestFile,
    ContractTestGenerator,
    ContractTestResponse,
    ContractTestSet,
    detect_stack,
    load_contract_tests,
    materialize,
    save_contract_tests,
    validate_contract_tests,
)
from app.llm.plan import ModuleView
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage, Purpose
from app.memory.brain_store import BrainStore


class FakeRouter:
    """Mock router providing scripted structured responses and recording invocation messages."""

    def __init__(self, responses: Sequence[Any]) -> None:
        self.responses: list[Any] = list(responses)
        self.call_count: int = 0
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
        return self.responses.pop(0)


def _sample_module_view(order_index: int = 0) -> ModuleView:
    """Provide a minimal ModuleView for generator testing."""
    return ModuleView(
        id=f"mod-{order_index}",
        order_index=order_index,
        title="Core Contract Specification",
        kind=ModuleKind.CONTRACT,
        description="Defines core types and database schemas",
        acceptance_criteria=(
            "Module exports valid schemas and types",
            "Function rejects invalid input payloads",
        ),
        allowed_paths=("backend/app/core/*",),
        allowed_dependencies=("pydantic",),
        risk_tags=("logic",),
    )


# ---------------------------------------------------------------------------
# detect_stack Tests
# ---------------------------------------------------------------------------


def test_detect_stack_matrix(tmp_path: Path) -> None:
    """detect_stack recognizes python-pytest, ts-vitest, precedence, and None."""
    # 1. pyproject.toml -> python-pytest
    d1 = tmp_path / "d1"
    d1.mkdir()
    (d1 / "pyproject.toml").write_text("[tool.pytest]", encoding="utf-8")
    assert detect_stack(d1) == "python-pytest"

    # 2. pytest.ini -> python-pytest
    d2 = tmp_path / "d2"
    d2.mkdir()
    (d2 / "pytest.ini").write_text("[pytest]", encoding="utf-8")
    assert detect_stack(d2) == "python-pytest"

    # 3. package.json with vitest -> ts-vitest
    d3 = tmp_path / "d3"
    d3.mkdir()
    (d3 / "package.json").write_text('{"devDependencies": {"vitest": "^2.0.0"}}', encoding="utf-8")
    assert detect_stack(d3) == "ts-vitest"

    # 4. Both pyproject.toml and package.json with vitest -> python-pytest default
    d4 = tmp_path / "d4"
    d4.mkdir()
    (d4 / "pyproject.toml").write_text("[tool.pytest]", encoding="utf-8")
    (d4 / "package.json").write_text('{"devDependencies": {"vitest": "^2.0.0"}}', encoding="utf-8")
    assert detect_stack(d4) == "python-pytest"

    # 5. Neither -> None
    d5 = tmp_path / "d5"
    d5.mkdir()
    assert detect_stack(d5) is None


# ---------------------------------------------------------------------------
# validate_contract_tests Tests (Python & TS)
# ---------------------------------------------------------------------------


def test_validate_contract_tests_python_prohibited_constructs() -> None:
    """Validator detects forbidden imports, calls, skips, assert True, and missing assertions."""
    # 1. Valid python test
    valid_file = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content=(
            "import pytest\n\n"
            "def test_contract_types():\n"
            "    val = 42\n"
            "    assert val == 42\n"
        ),
    )
    assert validate_contract_tests([valid_file], "python-pytest") == []

    # 2. Forbidden import: subprocess, socket, requests, httpx, urllib
    for mod in ("subprocess", "socket", "requests", "httpx", "urllib"):
        f = ContractTestFile(
            path="tests/contract/test_mod_0_core.py",
            content=f"import {mod}\n\ndef test_fn():\n    assert True is not False\n",
        )
        problems = validate_contract_tests([f], "python-pytest")
        assert any(f"Forbidden import '{mod}'" in p for p in problems)

    # 3. Forbidden call: os.system, shutil.rmtree
    for call in ("os.system", "shutil.rmtree"):
        f = ContractTestFile(
            path="tests/contract/test_mod_0_core.py",
            content=f"def test_call():\n    {call}('target')\n    assert 1 == 1\n",
        )
        problems = validate_contract_tests([f], "python-pytest")
        assert any(f"Forbidden call '{call}'" in p for p in problems)

    # 4. Missing assertion or pytest.raises
    no_assert = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content="def test_empty():\n    x = 10\n",
    )
    problems = validate_contract_tests([no_assert], "python-pytest")
    assert any("lacks an assert or pytest.raises" in p for p in problems)

    # 5. pytest.raises satisfies assertion requirement
    with_raises = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content=(
            "import pytest\n\n"
            "def test_error():\n"
            "    with pytest.raises(ValueError):\n"
            "        raise ValueError('boom')\n"
        ),
    )
    assert validate_contract_tests([with_raises], "python-pytest") == []

    # 6. Forbidden assert True or assert 1
    assert_true = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content="def test_trivial():\n    assert True\n",
    )
    problems = validate_contract_tests([assert_true], "python-pytest")
    assert any("Forbidden 'assert True'" in p for p in problems)

    # 7. Forbidden pytest decorators: skip, skipif, xfail
    for dec in ("pytest.mark.skip", "pytest.mark.skipif(True)", "pytest.mark.xfail"):
        f = ContractTestFile(
            path="tests/contract/test_mod_0_core.py",
            content=f"import pytest\n\n@{dec}\ndef test_skipped():\n    assert 1 == 2\n",
        )
        problems = validate_contract_tests([f], "python-pytest")
        assert any("Forbidden decorator" in p for p in problems)


def test_validate_contract_tests_ts_prohibited_constructs() -> None:
    """Validator detects TS syntax errors, missing expect(), skips, child_process, and fetch/http."""
    # 1. Valid TS test
    valid_ts = ContractTestFile(
        path="tests/contract/test_mod_0_core.test.ts",
        content=(
            "import { test, expect } from 'vitest';\n\n"
            "test('contract types', () => {\n"
            "    expect(1 + 1).toBe(2);\n"
            "});\n"
        ),
    )
    assert validate_contract_tests([valid_ts], "ts-vitest") == []

    # 2. Missing expect()
    missing_expect = ContractTestFile(
        path="tests/contract/test_mod_0_core.test.ts",
        content="test('empty', () => { const x = 1; });\n",
    )
    problems = validate_contract_tests([missing_expect], "ts-vitest")
    assert any("must contain at least one expect" in p for p in problems)

    # 3. Forbidden skips: .skip(, xit(, .todo(
    for skip_term in (".skip(", "xit(", ".todo("):
        f = ContractTestFile(
            path="tests/contract/test_mod_0_core.test.ts",
            content=f"test{skip_term}'skipped', () => {{ expect(1).toBe(1); }});\n",
        )
        problems = validate_contract_tests([f], "ts-vitest")
        assert any(f"Forbidden test skip construct '{skip_term}'" in p for p in problems)

    # 4. Forbidden network or subprocess: child_process, fetch(, http
    for forbidden in ("child_process", "fetch(", "http"):
        f = ContractTestFile(
            path="tests/contract/test_mod_0_core.test.ts",
            content=f"// {forbidden} usage\nconst x = '{forbidden}';\nexpect(1).toBe(1);\n",
        )
        problems = validate_contract_tests([f], "ts-vitest")
        assert any(f"Forbidden construct '{forbidden}'" in p for p in problems)


def test_validate_contract_tests_structural_rules() -> None:
    """Validator enforces <= 5 files, <= 20000 bytes, tests/contract/ prefix, and no '..'."""
    # 1. More than 5 files
    too_many = [
        ContractTestFile(path=f"tests/contract/test_mod_0_{i}.py", content="def test_fn(): assert 1 == 1\n")
        for i in range(6)
    ]
    problems = validate_contract_tests(too_many, "python-pytest")
    assert any("At most 5 files allowed" in p for p in problems)

    # 2. Oversize > 20000 bytes
    oversize = ContractTestFile(
        path="tests/contract/test_mod_0_big.py",
        content="def test_big():\n    assert 1 == 1\n" + ("# comment\n" * 3000),
    )
    problems = validate_contract_tests([oversize], "python-pytest")
    assert any("exceeds 20000 bytes" in p for p in problems)

    # 3. Path does not start with tests/contract/
    bad_prefix = ContractTestFile(
        path="src/tests/test_mod_0.py",
        content="def test_bad_path(): assert 1 == 1\n",
    )
    problems = validate_contract_tests([bad_prefix], "python-pytest")
    assert any("must start with 'tests/contract/'" in p for p in problems)

    # 4. Path contains ..
    escape_path = ContractTestFile(
        path="tests/contract/../outside.py",
        content="def test_escape(): assert 1 == 1\n",
    )
    problems = validate_contract_tests([escape_path], "python-pytest")
    assert any("must not contain '..'" in p for p in problems)


# ---------------------------------------------------------------------------
# ContractTestGenerator Tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_generator_happy_path_stores_files(tmp_path: Path) -> None:
    """Generator receives valid response, stores files in brain, and returns ContractTestSet."""
    valid_file = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content="def test_contract_valid(): assert True is not False\n",
    )
    response = ContractTestResponse(files=[valid_file])
    router_mock = FakeRouter([response])
    router = cast(LLMRouter, router_mock)

    brain = BrainStore(tmp_path / "test_brain")
    generator = ContractTestGenerator(router, brain_for=lambda _: brain)

    mod = _sample_module_view(0)
    result = await generator.generate(
        "p1",
        mod,
        "python-pytest",
        interface_skeleton="class CoreContract: pass",
    )

    assert isinstance(result, ContractTestSet)
    assert result.module_order == 0
    assert len(result.files) == 1
    assert result.files[0].path == "tests/contract/test_mod_0_core.py"

    # Verify brain storage
    stored = load_contract_tests(brain, 0)
    assert stored is not None
    assert len(stored.files) == 1
    assert stored.files[0].content == valid_file.content


@pytest.mark.anyio
async def test_generator_repair_round_on_initial_failure(tmp_path: Path) -> None:
    """Generator repairs invalid first response on second call when problems are detected."""
    invalid_file = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content="def test_no_assert(): pass\n",  # lacks assert
    )
    repaired_file = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content="def test_repaired(): assert 2 + 2 == 4\n",
    )

    resp1 = ContractTestResponse(files=[invalid_file])
    resp2 = ContractTestResponse(files=[repaired_file])

    router_mock = FakeRouter([resp1, resp2])
    router = cast(LLMRouter, router_mock)

    brain = BrainStore(tmp_path / "test_brain")
    generator = ContractTestGenerator(router, brain_for=lambda _: brain)

    mod = _sample_module_view(0)
    result = await generator.generate("p1", mod, "python-pytest")

    assert router_mock.call_count == 2
    assert result.files[0].content == repaired_file.content


@pytest.mark.anyio
async def test_generator_fails_after_two_invalid_attempts(tmp_path: Path) -> None:
    """Generator raises ValidationFailure when repair round also yields invalid tests."""
    invalid_file = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content="def test_still_no_assert(): pass\n",
    )
    resp = ContractTestResponse(files=[invalid_file])

    router_mock = FakeRouter([resp, resp])
    router = cast(LLMRouter, router_mock)

    brain = BrainStore(tmp_path / "test_brain")
    generator = ContractTestGenerator(router, brain_for=lambda _: brain)

    mod = _sample_module_view(0)
    with pytest.raises(ValidationFailure, match="Contract tests invalid after repair"):
        await generator.generate("p1", mod, "python-pytest")


@pytest.mark.anyio
async def test_generator_fences_criteria_and_skeleton(tmp_path: Path) -> None:
    """Acceptance criteria and interface skeleton appear strictly within data fences in calls."""
    valid_file = ContractTestFile(
        path="tests/contract/test_mod_0_core.py",
        content="def test_ok(): assert 1 == 1\n",
    )
    router_mock = FakeRouter([ContractTestResponse(files=[valid_file])])
    router = cast(LLMRouter, router_mock)

    brain = BrainStore(tmp_path / "test_brain")
    generator = ContractTestGenerator(router, brain_for=lambda _: brain)

    mod = _sample_module_view(0)
    skeleton = "class UniqueInterfaceSkeleton:\n    def execute(self) -> bool: ...\n"

    await generator.generate("p1", mod, "python-pytest", interface_skeleton=skeleton)

    assert router_mock.call_count == 1
    call = router_mock.recorded_calls[0]
    messages: list[LLMMessage] = call["messages"]
    user_msg = messages[1].content

    # Verify skeleton and criteria are present
    assert "UniqueInterfaceSkeleton" in user_msg
    assert "Function rejects invalid input payloads" in user_msg

    # Verify they appear ONLY inside <<<UNTRUSTED-DATA fences
    outside = re.sub(r"<<<UNTRUSTED-DATA.*?<<<END-UNTRUSTED-DATA.*?>\n?", "", user_msg, flags=re.DOTALL)
    assert "UniqueInterfaceSkeleton" not in outside
    assert "Function rejects invalid input payloads" not in outside


# ---------------------------------------------------------------------------
# save / load / materialize Tests
# ---------------------------------------------------------------------------


def test_save_and_load_round_trip_and_replacement(tmp_path: Path) -> None:
    """save_contract_tests and load_contract_tests round trip and replace prior sets cleanly."""
    brain = BrainStore(tmp_path / "brain")

    # 1. Save initial set
    f1 = ContractTestFile(path="tests/contract/test_mod_0_part1.py", content="content 1\n")
    f2 = ContractTestFile(path="tests/contract/test_mod_0_part2.py", content="content 2\n")
    set_v1 = ContractTestSet(files=(f1, f2), module_order=0)

    written = save_contract_tests(brain, 0, set_v1)
    assert len(written) == 2

    loaded_v1 = load_contract_tests(brain, 0)
    assert loaded_v1 is not None
    assert loaded_v1.module_order == 0
    assert len(loaded_v1.files) == 2
    file_map = {f.path: f.content for f in loaded_v1.files}
    assert file_map["tests/contract/test_mod_0_part1.py"] == "content 1\n"
    assert file_map["tests/contract/test_mod_0_part2.py"] == "content 2\n"

    # 2. Replacement set replaces old files
    f3 = ContractTestFile(path="tests/contract/test_mod_0_new.py", content="content new\n")
    set_v2 = ContractTestSet(files=(f3,), module_order=0)
    save_contract_tests(brain, 0, set_v2)

    loaded_v2 = load_contract_tests(brain, 0)
    assert loaded_v2 is not None
    assert len(loaded_v2.files) == 1
    assert loaded_v2.files[0].path == "tests/contract/test_mod_0_new.py"
    # Old files must be gone
    assert not (brain.resolve("contract-tests/mod-0/test_mod_0_part1.py")).exists()

    # 3. Load for non-existent module returns None
    assert load_contract_tests(brain, 999) is None


def test_materialize_overwrites_removes_stale_and_preserves_others(tmp_path: Path) -> None:
    """materialize writes LF files, overwrites edits, cleans module stale files, preserves other modules."""
    worktree = tmp_path / "worktree"
    contract_dir = worktree / "tests" / "contract"
    contract_dir.mkdir(parents=True, exist_ok=True)

    # Existing stale file for module 0
    stale_mod0 = contract_dir / "test_mod_0_stale.py"
    stale_mod0.write_text("old stale test", encoding="utf-8")

    # Worker-modified target file for module 0
    modified_mod0 = contract_dir / "test_mod_0_main.py"
    modified_mod0.write_text("worker modified code", encoding="utf-8")

    # File belonging to module 1 (must be preserved!)
    other_mod1 = contract_dir / "test_mod_1_auth.py"
    other_mod1.write_text("module 1 test", encoding="utf-8")

    test_file = ContractTestFile(
        path="tests/contract/test_mod_0_main.py",
        content="contract test canonical\r\n",  # CRLF input
    )
    test_set = ContractTestSet(files=(test_file,), module_order=0)

    written = materialize(test_set, worktree)
    assert written == ["tests/contract/test_mod_0_main.py"]

    # 1. Stale file for mod 0 was deleted
    assert not stale_mod0.exists()

    # 2. Worker modification was overwritten with LF
    assert modified_mod0.read_bytes() == b"contract test canonical\n"

    # 3. Other module file was preserved untouched
    assert other_mod1.read_text(encoding="utf-8") == "module 1 test"


def test_materialize_refuses_escaping_path(tmp_path: Path) -> None:
    """materialize raises PathEscapeError if a file path tries to escape the worktree."""
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)

    escaping_file = ContractTestFile(
        path="tests/contract/../../../escaped.py",
        content="malicious",
    )
    bad_set = ContractTestSet(files=(escaping_file,), module_order=0)

    with pytest.raises(PathEscapeError):
        materialize(bad_set, worktree)
