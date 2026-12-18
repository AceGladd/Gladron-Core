"""Unit tests for GraphifyProvider adapter and fact-driven graph normalization."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.graphify_provider import (
    GraphifyFacts,
    GraphifyProvider,
    load_facts,
    normalize_graph,
)
from app.codemap.provider import (
    Confidence,
    EdgeKind,
    ProbeResultTuple,
    SymbolKind,
)
from app.codemap.registry import ProviderRegistry
from app.core.errors import ExecError, ValidationFailure


@pytest.fixture
def fake_cli_path() -> Path:
    """Path to the fake graphify script."""
    path = Path(__file__).resolve().parent / "support" / "fake_graphify.py"
    assert path.is_file()
    return path


@pytest.fixture
def fixture_json_path() -> Path:
    """Path to the graph_sample.json fixture."""
    path = Path(__file__).resolve().parent / "fixtures" / "graphify" / "graph_sample.json"
    assert path.is_file()
    return path


def test_load_facts_on_real_toml() -> None:
    """Verify loading real facts TOML parses metadata, commands, and maps."""
    facts = load_facts()
    assert facts.source == "spikes/out/s10,s11"
    assert facts.reviewed is False  # Required by specification until human review
    assert facts.is_complete is True
    assert len(facts.missing_commands) == 0

    # Required commands present
    for cmd in ("build", "update", "query", "path", "explain"):
        assert cmd in facts.commands
        assert len(facts.commands[cmd]) > 0

    # Output defaults
    assert facts.output_dir_name == "graphify-out"
    assert facts.output_graph_json == "graph.json"
    assert facts.output_relocatable is True

    # Schema & exit codes
    assert "1" in facts.allowed_versions
    assert facts.exit_codes.get("ok") == 0
    assert facts.exit_codes.get("ambiguous") == 3
    assert facts.exit_codes.get("no_match") == 4


def test_load_facts_missing_build_command_probe_reports_missing(tmp_path: Path) -> None:
    """Verify missing required command does not crash load_facts, but makes probe fail."""
    bad_toml = tmp_path / "bad_facts.toml"
    bad_toml.write_text(
        """
[meta]
source = "test"
reviewed = false

[commands]
update = ["update", "{repo}"]
query = ["query", "{question}"]
path = ["path", "{source}", "{target}"]
explain = ["explain", "{symbol}"]

[output]
dir_name = "graphify-out"
graph_json = "graph.json"
report = "GRAPH_REPORT.md"
html = "graph.html"
relocatable = true

[schema]
allowed_versions = ["1"]
schema_version_key = "schema_version"
graphify_version_key = "graphify_version"

[schema_map]
nodes_key = "nodes"
edges_key = "links"

[kind_map.nodes]
code = "OTHER"

[kind_map.edges]
calls = "CALLS"

[exit_codes]
ok = 0
""",
        encoding="utf-8",
    )

    facts = load_facts(bad_toml)
    assert facts.is_complete is False
    assert "build" in facts.missing_commands

    provider = GraphifyProvider(
        command_prefix=[sys.executable, "dummy"],
        facts=facts,
        sandbox_home=tmp_path / "sandbox",
    )
    ok, reason = provider.probe()
    assert ok is False
    assert "build" in reason


def test_normalize_graph_on_real_fixture(fixture_json_path: Path) -> None:
    """Verify normalize_graph produces symbols, edges, kinds, and paths matching the fixture."""
    data = json.loads(fixture_json_path.read_text(encoding="utf-8"))
    facts = load_facts()

    graph = normalize_graph(data, facts)

    # 15 nodes and 15 links in fixture
    assert len(graph.symbols) == 15
    assert len(graph.files()) == 6

    # Verify kinds and repo-relative posix paths
    base_sym = graph.symbols["pkg_a_base"]
    assert base_sym.name == "Base"
    assert base_sym.file == "pkg/a.py"
    assert base_sym.line_start == 1

    child_sym = graph.symbols["pkg_b_child"]
    assert child_sym.name == "Child"
    assert child_sym.file == "pkg/b.py"
    assert child_sym.line_start == 3

    # Check edges
    calls_edges = graph.outgoing("pkg_b_helper", (EdgeKind.CALLS,))
    assert len(calls_edges) == 1
    assert calls_edges[0].target == "pkg_a_base"
    assert calls_edges[0].confidence == Confidence.EXTRACTED

    imports_edges = graph.outgoing("pkg_b", (EdgeKind.IMPORTS,))
    assert len(imports_edges) == 2
    assert imports_edges[0].target == "pkg_a_base"


def test_normalize_graph_unknown_kinds_and_confidences() -> None:
    """Verify unknown kind strings map to OTHER and unknown confidence maps to HEURISTIC."""
    facts = load_facts()
    sample = {
        "nodes": [
            {
                "id": "u1",
                "label": "UnknownSymbol",
                "file_type": "alien_kind",
                "source_file": "src/alien.py",
                "source_location": "L10-L25",
            }
        ],
        "links": [
            {
                "source": "u1",
                "target": "u1",
                "relation": "teleports_to",
                "confidence": "MAYBE_PROBABLY",
            }
        ],
    }

    graph = normalize_graph(sample, facts)
    sym = graph.symbols["u1"]
    assert sym.kind == SymbolKind.OTHER
    assert sym.line_start == 10
    assert sym.line_end == 25

    edge = graph.outgoing("u1")[0]
    assert edge.kind == EdgeKind.OTHER
    assert edge.confidence == Confidence.HEURISTIC


def test_normalize_graph_missing_keys_raises_validation_failure() -> None:
    """Verify missing nodes_key or edges_key raises ValidationFailure."""
    facts = load_facts()

    # Missing nodes
    with pytest.raises(ValidationFailure) as exc1:
        normalize_graph({"links": []}, facts)
    assert "missing nodes key" in str(exc1.value)

    # Missing links
    with pytest.raises(ValidationFailure) as exc2:
        normalize_graph({"nodes": []}, facts)
    assert "missing edges key" in str(exc2.value)


def test_normalize_graph_skipped_nodes_recorded_in_notes() -> None:
    """Verify nodes without valid id or file are skipped and counted in notes."""
    facts = load_facts()
    sample = {
        "nodes": [
            {"id": "", "source_file": "a.py"},  # empty id
            {"id": "valid1", "source_file": ""},  # empty file
            {"id": "valid2", "source_file": "C:/absolute/path.py"},  # absolute path rejected
            {"id": "valid3", "source_file": "../escape.py"},  # escaping path rejected
            {"id": "ok1", "label": "Ok1", "source_file": "src/ok.py"},  # valid
        ],
        "links": [],
    }

    graph = normalize_graph(sample, facts)
    assert len(graph.symbols) == 1
    assert "ok1" in graph.symbols
    assert any("skipped 4 nodes" in note for note in graph.notes)


def test_custom_schema_map_proves_config_driven() -> None:
    """Verify custom schema map allows arbitrary field names to be normalized."""
    custom_facts = GraphifyFacts(
        source="custom",
        reviewed=True,
        commands={},
        output_dir_name="custom-out",
        output_graph_json="graph.json",
        output_report="report.md",
        output_html="view.html",
        output_relocatable=True,
        allowed_versions=("2",),
        schema_version_key="v",
        graphify_version_key="gv",
        schema_map={
            "nodes_key": "entities",
            "edges_key": "relations",
            "node_id": "uid",
            "node_label": "display_name",
            "node_kind": "entity_type",
            "node_file": "path",
            "node_line_start": "line",
            "node_line_end": "end_line",
            "edge_source": "from_uid",
            "edge_target": "to_uid",
            "edge_kind": "verb",
            "edge_confidence": "certainty",
        },
        kind_map_nodes={"class": "CLASS", "fn": "FUNCTION"},
        kind_map_edges={"invokes": "CALLS"},
        exit_codes={"ok": 0},
    )

    data = {
        "entities": [
            {
                "uid": "c1",
                "display_name": "MyClass",
                "entity_type": "class",
                "path": "app/core.py",
                "line": 5,
                "end_line": 20,
            },
            {
                "uid": "f1",
                "display_name": "run",
                "entity_type": "fn",
                "path": "app/core.py",
                "line": 10,
                "end_line": 15,
            },
        ],
        "relations": [
            {
                "from_uid": "f1",
                "to_uid": "c1",
                "verb": "invokes",
                "certainty": "EXTRACTED",
            }
        ],
    }

    graph = normalize_graph(data, custom_facts)
    assert len(graph.symbols) == 2
    assert graph.symbols["c1"].kind == SymbolKind.CLASS
    assert graph.symbols["f1"].kind == SymbolKind.FUNCTION
    edges = graph.outgoing("f1")
    assert len(edges) == 1
    assert edges[0].kind == EdgeKind.CALLS
    assert edges[0].target == "c1"


def test_provider_probe_build_update_happy_path(
    fake_cli_path: Path,
    tmp_path: Path,
) -> None:
    """Verify probe, build, update, and load with fake CLI."""
    facts = load_facts()
    sandbox = tmp_path / "sandbox"
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out"
    repo.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    provider = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=sandbox,
    )

    # 1. Probe
    ok, msg = provider.probe()
    assert ok is True
    assert "ok" in msg

    # 2. Build
    summary = provider.build(repo, out_dir, commit="abc1234")
    assert summary.provider == "graphify"
    assert summary.provider_version == "0.9.90"
    assert summary.schema_version == "1"
    assert summary.degraded is False
    assert summary.commit == "abc1234"
    assert summary.node_count == 15
    assert summary.edge_count == 15
    assert "python" in summary.languages
    assert "typescript" in summary.languages

    # 3. Load
    graph = provider.load(out_dir)
    assert len(graph.symbols) == 15

    # 4. Update
    summary_up = provider.update(repo, out_dir, commit="def5678")
    assert summary_up.degraded is False
    assert summary_up.commit == "def5678"


def test_provider_hang_raises_exec_error(
    fake_cli_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify process timeout triggers ExecError."""
    monkeypatch.setenv("FAKE_GRAPHIFY_MODE", "hang")
    facts = load_facts()
    provider = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=tmp_path / "sandbox",
        build_timeout_s=0.5,
    )

    with pytest.raises(ExecError) as exc_info:
        provider.build(tmp_path / "repo", tmp_path / "out")
    assert "timed_out=True" in str(exc_info.value) or exc_info.value.details.get("timed_out") is True


def test_provider_exit_1_raises_exec_error(
    fake_cli_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify non-zero returncode triggers ExecError."""
    monkeypatch.setenv("FAKE_GRAPHIFY_MODE", "exit1")
    facts = load_facts()
    provider = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=tmp_path / "sandbox",
    )

    with pytest.raises(ExecError) as exc_info:
        provider.build(tmp_path / "repo", tmp_path / "out")
    assert "exit=1" in str(exc_info.value)


def test_provider_corrupt_json_on_load_raises_exec_error(
    fake_cli_path: Path,
    tmp_path: Path,
) -> None:
    """Verify corrupt graph.json raises ExecError on load."""
    facts = load_facts()
    provider = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=tmp_path / "sandbox",
    )
    out_dir = tmp_path / "corrupt_out"
    target_dir = out_dir / "graphify-out"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "graph.json").write_text("{corrupt-content", encoding="utf-8")

    with pytest.raises(ExecError) as exc_info:
        provider.load(out_dir)
    assert "graph.json is corrupt" in str(exc_info.value)


def test_provider_unknown_schema_marks_degraded_without_exception(
    fake_cli_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify unknown schema_version sets degraded=True with a note."""
    monkeypatch.setenv("FAKE_GRAPHIFY_MODE", "unknown_schema")
    facts = load_facts()
    provider = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=tmp_path / "sandbox",
    )

    summary = provider.build(tmp_path / "repo", tmp_path / "out")
    assert summary.degraded is True
    assert summary.schema_version == "999"
    assert any("unknown schema version" in note for note in summary.notes)


def test_provider_query_exit_codes_and_single_argv(
    fake_cli_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify exit code mapping, single argv element preservation, env scrubbing, and redaction."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-secret-12345")
    facts = load_facts()
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)

    provider = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=tmp_path / "sandbox",
    )

    # 1. Ambiguous query -> exit code 3 -> ok=False
    res_ambig = provider.query(out_dir, "ambiguous question")
    assert res_ambig.ok is False
    assert res_ambig.exit_code == 3
    assert "candidates" in res_ambig.text

    # 2. No match query -> exit code 4 -> ok=False
    res_nomatch = provider.query(out_dir, "nonexistent symbol")
    assert res_nomatch.ok is False
    assert res_nomatch.exit_code == 4

    # 3. Path query exit codes
    res_path = provider.path(out_dir, "A", "B")
    assert res_path.ok is True
    assert res_path.exit_code == 0

    res_path_ambig = provider.path(out_dir, "ambiguous_src", "target")
    assert res_path_ambig.ok is False
    assert res_path_ambig.exit_code == 3

    # 4. Explain query exit codes
    res_explain = provider.explain(out_dir, "Base")
    assert res_explain.ok is True
    assert res_explain.exit_code == 0

    res_explain_none = provider.explain(out_dir, "nonexistent")
    assert res_explain_none.ok is False
    assert res_explain_none.exit_code == 4

    # 5. Question with spaces and quotes arrives as SINGLE argv element
    complex_q = 'who calls "Base" and \'Helper\'?'
    res_q = provider.query(out_dir, complex_q)
    assert res_q.ok is True
    payload = json.loads(res_q.text)
    assert payload["argv"][1] == complex_q

    # 6. Environment contains no API keys even when set in parent environment
    env_keys = payload["env_keys"]
    assert "ANTHROPIC_API_KEY" not in env_keys
    assert not any("API_KEY" in k for k in env_keys)

    # 7. Redaction applied to token
    assert "[REDACTED]" in res_q.text
    assert "ghp_123456789012345678901234567890123456" not in res_q.text


def test_provider_argument_validation_nul_and_length(
    fake_cli_path: Path,
    tmp_path: Path,
) -> None:
    """Verify parameters with NUL or > 2000 characters raise ValidationFailure."""
    facts = load_facts()
    provider = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=tmp_path / "sandbox",
    )
    out_dir = tmp_path / "out"

    # NUL character
    with pytest.raises(ValidationFailure):
        provider.query(out_dir, "test\x00query")

    with pytest.raises(ValidationFailure):
        provider.path(out_dir, "src\x00", "tgt")

    with pytest.raises(ValidationFailure):
        provider.explain(out_dir, "sym\x00")

    # Length > 2000
    long_str = "x" * 2001
    with pytest.raises(ValidationFailure):
        provider.query(out_dir, long_str)

    with pytest.raises(ValidationFailure):
        provider.path(out_dir, long_str, "tgt")

    with pytest.raises(ValidationFailure):
        provider.explain(out_dir, long_str)


def test_graphify_probe_result_compatible_with_registry_resolve(
    fake_cli_path: Path,
    tmp_path: Path,
) -> None:
    """Verify GraphifyProvider.probe() returns ProbeResultTuple with .ok/.detail for ProviderRegistry."""
    facts = load_facts()
    incomplete_facts = GraphifyFacts(
        source=facts.source,
        reviewed=facts.reviewed,
        commands=facts.commands,
        output_dir_name=facts.output_dir_name,
        output_graph_json=facts.output_graph_json,
        output_report=facts.output_report,
        output_html=facts.output_html,
        output_relocatable=facts.output_relocatable,
        allowed_versions=facts.allowed_versions,
        schema_version_key=facts.schema_version_key,
        graphify_version_key=facts.graphify_version_key,
        schema_map=facts.schema_map,
        kind_map_nodes=facts.kind_map_nodes,
        kind_map_edges=facts.kind_map_edges,
        exit_codes=facts.exit_codes,
        missing_commands=("build",),
    )
    failing_graphify = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=incomplete_facts,
        sandbox_home=tmp_path / "sandbox_bad",
    )
    probe_bad = failing_graphify.probe()
    assert isinstance(probe_bad, ProbeResultTuple)
    assert probe_bad.ok is False
    assert "build" in probe_bad.detail
    ok_flag, detail_msg = probe_bad
    assert ok_flag is False
    assert "build" in detail_msg

    builtin = BuiltinAstProvider()
    fallback_registry = ProviderRegistry(
        {"graphify": failing_graphify, "builtin": builtin},
        preferred="graphify",
        fallback="builtin",
    )
    chosen, degraded = fallback_registry.resolve()
    assert chosen is builtin
    assert degraded is True

    working_graphify = GraphifyProvider(
        command_prefix=[sys.executable, str(fake_cli_path)],
        facts=facts,
        sandbox_home=tmp_path / "sandbox_ok",
    )
    preferred_registry = ProviderRegistry(
        {"graphify": working_graphify, "builtin": builtin},
        preferred="graphify",
        fallback="builtin",
    )
    chosen_pref, degraded_pref = preferred_registry.resolve()
    assert chosen_pref is working_graphify
    assert degraded_pref is False


def test_resolve_graphify_command_prefix_prefers_isolated_venv_and_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_graphify_command_prefix prefers env -> tools venv -> repo venv -> fallback."""
    import shutil

    from app.codemap import graphify_provider as gp

    monkeypatch.delenv("GLADRON_GRAPHIFY_PYTHON", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    tools_dir = tmp_path / "tools"
    repo_root = tmp_path / "repo"
    tools_py = tools_dir / "graphify-venv" / "Scripts" / "python.exe"
    repo_py = repo_root / ".gladron" / "tools" / "graphify-venv" / "Scripts" / "python.exe"
    env_py = tmp_path / "custom" / "python.exe"

    # 1. Nothing exists -> fallback to sys.executable
    assert gp.resolve_graphify_command_prefix(
        tools_dir=tools_dir,
        repo_root=repo_root,
        verify=True,
    ) == (sys.executable, "-m", "graphify")

    # 2. Repo-local .gladron/tools/graphify-venv exists and is runnable
    repo_py.parent.mkdir(parents=True, exist_ok=True)
    repo_py.write_text("", encoding="utf-8")
    monkeypatch.setattr(gp, "_is_graphify_candidate_runnable", lambda cmd, cwd: cmd[0] == str(repo_py))
    assert gp.resolve_graphify_command_prefix(
        tools_dir=tools_dir,
        repo_root=repo_root,
        verify=True,
    ) == (str(repo_py), "-m", "graphify")

    # 3. tools_dir/graphify-venv takes precedence over repo-local venv when runnable
    tools_py.parent.mkdir(parents=True, exist_ok=True)
    tools_py.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        gp,
        "_is_graphify_candidate_runnable",
        lambda cmd, cwd: cmd[0] in {str(tools_py), str(repo_py)},
    )
    assert gp.resolve_graphify_command_prefix(
        tools_dir=tools_dir,
        repo_root=repo_root,
        verify=True,
    ) == (str(tools_py), "-m", "graphify")

    # 4. GLADRON_GRAPHIFY_PYTHON takes highest precedence when runnable
    env_py.parent.mkdir(parents=True, exist_ok=True)
    env_py.write_text("", encoding="utf-8")
    monkeypatch.setenv("GLADRON_GRAPHIFY_PYTHON", str(env_py))
    monkeypatch.setattr(gp, "_is_graphify_candidate_runnable", lambda cmd, cwd: True)
    assert gp.resolve_graphify_command_prefix(
        tools_dir=tools_dir,
        repo_root=repo_root,
        verify=True,
    ) == (str(env_py), "-m", "graphify")

    # 5. If no candidate is runnable, fall back cleanly to sys.executable
    monkeypatch.setattr(gp, "_is_graphify_candidate_runnable", lambda cmd, cwd: False)
    assert gp.resolve_graphify_command_prefix(
        tools_dir=tools_dir,
        repo_root=repo_root,
        verify=True,
    ) == (sys.executable, "-m", "graphify")
