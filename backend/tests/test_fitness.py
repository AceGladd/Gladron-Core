"""Tests for architecture fitness functions, layer boundaries, cycles, and confidentiality."""

from __future__ import annotations

from pathlib import Path

from app.codemap.fitness import (
    check_confidentiality,
    check_cycles,
    check_forbidden_imports,
    check_layers,
    find_import_cycles,
    layer_of,
    load_architecture,
    merge_adr_enforce,
    run_fitness,
)
from app.codemap.provider import CodeGraph, Confidence, Edge, EdgeKind, Symbol, SymbolKind
from app.core.enums import Severity
from app.memory.adr import EnforceRules


def _repo_arch_path() -> Path:
    """Find architecture.toml relative to tests location."""
    current = Path(__file__).resolve().parent
    for parent in (current, current.parent, current.parent.parent):
        candidate = parent / "architecture.toml"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("architecture.toml not found")


def test_load_architecture_real_file() -> None:
    """Verify loading real architecture.toml defines expected layers, rules, and constraints."""
    arch_path = _repo_arch_path()
    rules = load_architecture(arch_path)

    layer_names = [layer.name for layer in rules.layers]
    assert layer_names == [
        "composition_root",
        "api",
        "core",
        "codemap",
        "db_models",
        "db_session",
    ]

    assert "subprocess" in rules.forbidden_import_patterns
    assert "os.system" in rules.forbidden_import_patterns
    assert "pickle" in rules.forbidden_import_patterns
    assert "marshal" in rules.forbidden_import_patterns

    assert rules.forbid_cycles is True
    assert "SecretVault" in rules.credential_types
    assert "api_key" in rules.credential_name_patterns
    assert "logger" in rules.sinks


def test_layer_assignment_first_match_wins() -> None:
    """Verify layer_of resolves layer by sequential pattern matching where first match wins."""
    rules = load_architecture(_repo_arch_path())

    # composition_root wins over core for ports.py and main.py
    l_ports = layer_of("backend/app/core/ports.py", rules)
    assert l_ports is not None and l_ports.name == "composition_root"

    l_main = layer_of("backend/app/main.py", rules)
    assert l_main is not None and l_main.name == "composition_root"

    # core layer
    l_config = layer_of("backend/app/core/config.py", rules)
    assert l_config is not None and l_config.name == "core"

    # api layer
    l_api = layer_of("backend/app/api/memory.py", rules)
    assert l_api is not None and l_api.name == "api"

    # db_models layer
    l_models = layer_of("backend/app/db/models_core.py", rules)
    assert l_models is not None and l_models.name == "db_models"

    # db_session layer
    l_sess = layer_of("backend/app/db/session.py", rules)
    assert l_sess is not None and l_sess.name == "db_session"

    # Unlayered files
    assert layer_of("scripts/check_stubs.py", rules) is None


def test_check_layers_allowed_and_forbidden_imports() -> None:
    """Verify layer check flags forbidden imports and respects allowed layer imports."""
    rules = load_architecture(_repo_arch_path())

    symbols = [
        Symbol(
            id="backend/app/api/test.py::ep",
            name="ep",
            kind=SymbolKind.FUNCTION,
            file="backend/app/api/test.py",
        ),
        Symbol(
            id="backend/app/db/session.py::sess",
            name="sess",
            kind=SymbolKind.FUNCTION,
            file="backend/app/db/session.py",
        ),
        Symbol(
            id="backend/app/core/util.py::util",
            name="util",
            kind=SymbolKind.FUNCTION,
            file="backend/app/core/util.py",
        ),
        Symbol(
            id="backend/app/db/base.py::base",
            name="base",
            kind=SymbolKind.CLASS,
            file="backend/app/db/base.py",
        ),
    ]

    edges = [
        # Violation: api importing db_session (forbidden)
        Edge(
            source="backend/app/api/test.py::ep",
            target="backend/app/db/session.py::sess",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
        # Allowed: core importing db_models (allowed)
        Edge(
            source="backend/app/core/util.py::util",
            target="backend/app/db/base.py::base",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
    ]
    graph = CodeGraph(symbols=symbols, edges=edges)

    findings = check_layers(graph, rules)
    assert len(findings) == 1
    assert findings[0].rule_id == "ARCH_LAYER"
    assert findings[0].file == "backend/app/api/test.py"
    assert "api must not import db_session" in findings[0].message
    assert findings[0].severity == Severity.HIGH

    # Changed files filter: when source not in changed_files, finding is excluded
    findings_filtered = check_layers(graph, rules, changed_files=["backend/app/core/util.py"])
    assert len(findings_filtered) == 0


def test_check_forbidden_imports_and_allowed_in() -> None:
    """Verify forbidden import detection across import, from-import, and attribute calls."""
    rules = load_architecture(_repo_arch_path())

    sources = {
        "backend/app/bad_import.py": (
            "import pickle\n"
            "from os import system\n"
            "os.system('rm -rf /')\n"
        ),
        "backend/app/core/safe_exec.py": (
            "import subprocess\n"
            "from subprocess import Popen\n"
        ),
    }

    findings = check_forbidden_imports(sources, rules)

    bad_findings = [f for f in findings if f.file == "backend/app/bad_import.py"]
    # 3 violations in bad_import: pickle, os.system import, os.system call
    assert len(bad_findings) == 3
    assert all(f.rule_id == "ARCH_FORBIDDEN_IMPORT" for f in bad_findings)
    lines = [f.line for f in bad_findings]
    assert 1 in lines
    assert 2 in lines
    assert 3 in lines

    # safe_exec.py is in allowed_in
    safe_findings = [f for f in findings if f.file == "backend/app/core/safe_exec.py"]
    assert len(safe_findings) == 0


def test_merge_adr_enforce() -> None:
    """Verify ADR enforced rules add forbidden import patterns to architecture rules."""
    rules = load_architecture(_repo_arch_path())
    enforce = EnforceRules(forbidden_imports=("telnetlib", "ftplib"))

    merged = merge_adr_enforce(rules, enforce)
    assert "telnetlib" in merged.forbidden_import_patterns
    assert "ftplib" in merged.forbidden_import_patterns

    sources = {"client.py": "import telnetlib\n"}
    findings = check_forbidden_imports(sources, merged)
    assert len(findings) == 1
    assert "telnetlib" in findings[0].message


def test_cycle_detection_tarjan() -> None:
    """Verify iterative Tarjan SCC detects 3-node cycles, self-imports, and scales to 20k nodes."""
    # 3-node cycle and self import
    graph_map = {
        "a.py": frozenset(["b.py"]),
        "b.py": frozenset(["c.py"]),
        "c.py": frozenset(["a.py"]),
        "d.py": frozenset(["d.py"]),
        "dag1.py": frozenset(["dag2.py"]),
        "dag2.py": frozenset([]),
    }

    cycles = find_import_cycles(graph_map)
    assert len(cycles) == 2
    assert ("a.py", "b.py", "c.py") in cycles
    assert ("d.py",) in cycles

    # 20 000-node linear chain without recursion limit issues
    chain = {f"node_{i}.py": frozenset([f"node_{i + 1}.py"]) for i in range(20000)}
    chain_cycles = find_import_cycles(chain)
    assert len(chain_cycles) == 0


def test_check_cycles_with_code_graph() -> None:
    """Verify check_cycles emits ARCH_CYCLE findings with stable fingerprints."""
    symbols = [
        Symbol(id="x.py::x", name="x", kind=SymbolKind.FILE, file="x.py"),
        Symbol(id="y.py::y", name="y", kind=SymbolKind.FILE, file="y.py"),
    ]
    edges = [
        Edge(
            source="x.py::x",
            target="y.py::y",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
        Edge(
            source="y.py::y",
            target="x.py::x",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
    ]
    graph = CodeGraph(symbols=symbols, edges=edges)
    rules = load_architecture(_repo_arch_path())

    findings = check_cycles(graph, rules)
    assert len(findings) == 1
    assert findings[0].rule_id == "ARCH_CYCLE"
    assert "import cycle detected" in findings[0].message
    assert findings[0].fingerprint != ""

    # Changed files filter: cycle excluded if neither file changed
    filtered = check_cycles(graph, rules, changed_files=["other.py"])
    assert len(filtered) == 0


def test_check_confidentiality_cases() -> None:
    """Verify confidentiality checks detect logged credentials, SecretVault objects, and f-strings."""
    rules = load_architecture(_repo_arch_path())

    sources = {
        "service.py": (
            "def run_ops():\n"
            "    vault = SecretVault('token123')\n"
            "    api_key = 'xyz'\n"
            "    token = 'abc'\n"
            "    budget_tokens = 500\n"
            "    logger.info('key %s', api_key)\n"
            "    print(vault)\n"
            "    logger.info(f'Token is {token}')\n"
            "    logger.info('done')\n"
            "    logger.info('tokens: %d', budget_tokens)\n"
        )
    }

    findings = check_confidentiality(sources, rules)
    assert len(findings) == 3
    assert all(f.rule_id == "ARCH_SECRET_LOGGING" for f in findings)
    assert all(f.severity == Severity.HIGH for f in findings)
    lines = [f.line for f in findings]
    assert 6 in lines
    assert 7 in lines
    assert 8 in lines


def test_run_fitness_orchestration() -> None:
    """Verify run_fitness coordinates all checks and emits ARCH_SKIPPED_NO_MAP when graph is None."""
    rules = load_architecture(_repo_arch_path())

    # 1. When graph is None
    sources = {"app.py": "print('hello world')\n"}
    findings_no_graph = run_fitness(graph=None, sources=sources, rules=rules, changed_files=None)
    assert len(findings_no_graph) == 1
    assert findings_no_graph[0].rule_id == "ARCH_SKIPPED_NO_MAP"
    assert findings_no_graph[0].severity == Severity.INFO

    # 2. When graph is available
    symbols = [Symbol(id="app.py::app", name="app", kind=SymbolKind.FILE, file="app.py")]
    graph = CodeGraph(symbols=symbols, edges=())
    findings_with_graph = run_fitness(graph=graph, sources=sources, rules=rules, changed_files=None)
    assert len(findings_with_graph) == 0
