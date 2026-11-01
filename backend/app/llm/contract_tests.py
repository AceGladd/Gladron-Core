"""Contract test generation, validation, brain persistence, and worktree materialization."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

import tree_sitter
from pydantic import Field

from app.codemap.builtin_ts import load_parsers
from app.core.errors import ValidationFailure
from app.core.paths import resolve_within
from app.core.types import FrozenModel
from app.llm.plan import ModuleView
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage
from app.memory.brain_store import BrainStore
from app.memory.context_builder import fence_untrusted

Stack = Literal["python-pytest", "ts-vitest"]

FORBIDDEN_PY_MODULES: Final[frozenset[str]] = frozenset(
    {"subprocess", "socket", "requests", "httpx", "urllib"}
)

CONTRACT_TEST_SYSTEM: Final[str] = (
    "You are an expert contract test engineer.\n"
    "Generate deterministic, isolated contract test files that verify the specified interface criteria.\n"
    "Rules:\n"
    "1. Only verify contract types, schema signatures, boundary validations, and error codes.\n"
    "2. Never make real network calls, start subprocesses, or access live sockets.\n"
    "3. Every test function must contain at least one valid assertion or expected exception check.\n"
    "4. Test paths must be under 'tests/contract/' and match standard naming conventions.\n"
    "5. Output must strictly match the ContractTestResponse JSON schema."
)


def detect_stack(repo: Path) -> Stack | None:
    """Detect test runner stack from repository markers."""
    has_pyproject = (repo / "pyproject.toml").is_file()
    has_pytest_ini = (repo / "pytest.ini").is_file()
    has_python = has_pyproject or has_pytest_ini

    pkg_json = repo / "package.json"
    has_ts = False
    if pkg_json.is_file():
        text = pkg_json.read_text(encoding="utf-8", errors="replace")
        has_ts = "vitest" in text

    if has_python:
        return "python-pytest"
    if has_ts:
        return "ts-vitest"
    return None


class ContractTestFile(FrozenModel):
    """Specification of an individual contract test file and its full source content."""

    path: str
    content: str


@dataclass(frozen=True, slots=True)
class ContractTestSet:
    """Collection of contract test files scoped to a specific architectural module."""

    files: tuple[ContractTestFile, ...]
    module_order: int


class ContractTestResponse(FrozenModel):
    """Schema wrapper for structured LLM generation of contract test sets."""

    files: list[ContractTestFile] = Field(default_factory=list)


def _get_call_name(node: ast.AST) -> str | None:
    """Extract dotted identifier from an AST call or attribute node."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _get_call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _get_call_name(node.func)
    return None


def validate_contract_tests(
    files: Sequence[ContractTestFile],
    stack: Stack,
    *,
    parsers: Mapping[str, tree_sitter.Parser] | None = None,
) -> list[str]:
    """Validate contract test files against security, isolation, and assertion rules."""
    problems: list[str] = []

    if len(files) > 5:
        problems.append(f"At most 5 files allowed, got {len(files)}")

    for f in files:
        if len(f.content.encode("utf-8")) > 20000:
            problems.append(f"File {f.path} exceeds 20000 bytes limit")

        if not f.path.startswith("tests/contract/"):
            problems.append(f"Path {f.path} must start with 'tests/contract/'")

        if ".." in f.path.split("/"):
            problems.append(f"Path {f.path} must not contain '..'")

        if stack == "python-pytest":
            try:
                tree = ast.parse(f.content, filename=f.path)
            except SyntaxError as exc:
                problems.append(f"Python syntax error in {f.path}: {exc}")
                continue

            test_fns_count = 0
            for node in ast.walk(tree):
                # Check forbidden module imports
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in FORBIDDEN_PY_MODULES:
                            problems.append(f"Forbidden import '{alias.name}' in {f.path}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if top in FORBIDDEN_PY_MODULES:
                        problems.append(f"Forbidden import from '{node.module}' in {f.path}")

                # Check forbidden function calls
                if isinstance(node, ast.Call):
                    cname = _get_call_name(node.func)
                    if cname in ("os.system", "shutil.rmtree"):
                        problems.append(f"Forbidden call '{cname}' in {f.path}")

                # Check test functions
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("test_"):
                        continue
                    test_fns_count += 1
                    has_assertion = False

                    # Check forbidden decorator skips
                    for dec in node.decorator_list:
                        dname = _get_call_name(dec)
                        if dname in ("pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail"):
                            problems.append(f"Forbidden decorator '{dname}' in {f.path}:{node.name}")

                    for child in ast.walk(node):
                        if isinstance(child, ast.Assert):
                            if isinstance(child.test, ast.Constant) and child.test.value in (True, 1):
                                problems.append(
                                    f"Forbidden 'assert {child.test.value}' in {f.path}:{node.name}"
                                )
                            else:
                                has_assertion = True
                        elif isinstance(child, ast.With):
                            for item in child.items:
                                cname = _get_call_name(item.context_expr)
                                if cname == "pytest.raises":
                                    has_assertion = True

                    if not has_assertion:
                        problems.append(
                            f"Test function '{node.name}' in {f.path} lacks an assert or pytest.raises"
                        )

            if test_fns_count == 0:
                problems.append(f"File {f.path} contains no test functions starting with 'test_'")

        elif stack == "ts-vitest":
            active_parsers = parsers or load_parsers()
            ts_parser = active_parsers.get("tsx") or active_parsers.get("typescript")
            if ts_parser is not None:
                tree_ts = ts_parser.parse(f.content.encode("utf-8"))
                if tree_ts.root_node.has_error:
                    problems.append(f"TypeScript syntax error in {f.path}")

            if "expect(" not in f.content:
                problems.append(f"File {f.path} must contain at least one expect(...) assertion")

            problems.extend(
                f"Forbidden test skip construct '{skipped}' in {f.path}"
                for skipped in (".skip(", "xit(", ".todo(")
                if skipped in f.content
            )

            problems.extend(
                f"Forbidden construct '{fb}' in {f.path}"
                for fb in ("child_process", "fetch(", "http")
                if re.search(rf"\b{re.escape(fb)}", f.content)
            )

    return problems


def save_contract_tests(
    brain: BrainStore,
    module_order: int,
    tests: ContractTestSet,
) -> list[str]:
    """Persist contract test files under contract-tests/mod-<order>/, replacing prior set atomically."""
    dir_rel = f"contract-tests/mod-{module_order}"
    existing = brain.list_files(dir_rel)
    for old_file in existing:
        brain.delete(old_file)

    written: list[str] = []
    for f in tests.files:
        fname = Path(f.path).name
        target_path = f"{dir_rel}/{fname}"
        brain.write_text(target_path, f.content, redact=False)
        written.append(target_path)

    return written


def load_contract_tests(
    brain: BrainStore,
    module_order: int,
) -> ContractTestSet | None:
    """Load stored contract test files for the specified module order, or None if absent."""
    dir_rel = f"contract-tests/mod-{module_order}"
    existing = brain.list_files(dir_rel)
    if not existing:
        return None

    files: list[ContractTestFile] = []
    for rel_path in sorted(existing):
        fname = Path(rel_path).name
        content = brain.read_text(rel_path)
        files.append(
            ContractTestFile(
                path=f"tests/contract/{fname}",
                content=content,
            )
        )

    return ContractTestSet(files=tuple(files), module_order=module_order)


def materialize(tests: ContractTestSet, worktree: Path) -> list[str]:
    """Materialize contract test files into the worktree, deleting stale files of the same module."""
    contract_dir = worktree / "tests" / "contract"
    if contract_dir.is_dir():
        for old_file in contract_dir.glob(f"*_mod_{tests.module_order}_*"):
            if old_file.is_file():
                old_file.unlink()

    written_paths: list[str] = []
    for test_file in tests.files:
        dest = resolve_within(test_file.path, [worktree])
        dest.parent.mkdir(parents=True, exist_ok=True)
        normalized = test_file.content.replace("\r\n", "\n")
        dest.write_text(normalized, encoding="utf-8", newline="\n")
        written_paths.append(dest.relative_to(worktree).as_posix())

    return written_paths


class ContractTestGenerator:
    """Generates contract test files via structured LLM calls with repair loops and brain persistence."""

    def __init__(
        self,
        router: LLMRouter,
        brain_for: Callable[[str], BrainStore],
    ) -> None:
        self.router = router
        self.brain_for = brain_for

    async def generate(
        self,
        project_id: str,
        module: ModuleView,
        stack: Stack,
        *,
        interface_skeleton: str = "",
    ) -> ContractTestSet:
        """Generate, validate, repair, and persist contract test files for a module."""
        criteria_str = "\n".join(f"- {c}" for c in module.acceptance_criteria)
        user_prompt = (
            f"Generate contract tests for module {module.order_index}: {module.title}\n"
            f"Target test stack: {stack}\n\n"
            f"{fence_untrusted('module-criteria', criteria_str)}\n"
        )
        if interface_skeleton.strip():
            user_prompt += f"\n{fence_untrusted('interface-skeleton', interface_skeleton)}\n"

        resp: ContractTestResponse = await self.router.complete_structured(
            project_id,
            "decompose",
            [
                LLMMessage(role="system", content=CONTRACT_TEST_SYSTEM),
                LLMMessage(role="user", content=user_prompt),
            ],
            ContractTestResponse,
        )

        problems = validate_contract_tests(resp.files, stack)
        if problems:
            repair_prompt = (
                "The generated contract tests failed validation:\n"
                + "\n".join(f"- {p}" for p in problems)
                + "\n\nFix all problems and return corrected contract test files."
            )
            repair_resp: ContractTestResponse = await self.router.complete_structured(
                project_id,
                "decompose",
                [
                    LLMMessage(role="system", content=CONTRACT_TEST_SYSTEM),
                    LLMMessage(role="user", content=user_prompt),
                    LLMMessage(
                        role="assistant",
                        content=json.dumps({"files": [f.model_dump() for f in resp.files]}),
                    ),
                    LLMMessage(role="user", content=repair_prompt),
                ],
                ContractTestResponse,
            )
            resp = repair_resp
            problems = validate_contract_tests(resp.files, stack)
            if problems:
                raise ValidationFailure(
                    f"Contract tests invalid after repair: {', '.join(problems)}",
                    details={"problems": problems},
                )

        test_set = ContractTestSet(files=tuple(resp.files), module_order=module.order_index)
        self.save(self.brain_for(project_id), project_id, module.order_index, test_set)
        return test_set

    def save(
        self,
        brain: BrainStore,
        project_id: str,
        module_order: int,
        tests: ContractTestSet,
    ) -> list[str]:
        """Delegate to module-level save_contract_tests."""
        _ = project_id
        return save_contract_tests(brain, module_order, tests)

    def load(
        self,
        brain: BrainStore,
        module_order: int,
    ) -> ContractTestSet | None:
        """Delegate to module-level load_contract_tests."""
        return load_contract_tests(brain, module_order)
