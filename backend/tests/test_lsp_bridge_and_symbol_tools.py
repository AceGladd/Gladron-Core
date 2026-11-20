"""Deterministic offline tests for LSP bridge, 0-token symbol tools, and 2-tier LLM router."""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

import pytest

from app.codemap.lsp_bridge import LspBridge
from app.codemap.provider import CodeGraph, Symbol, SymbolKind
from app.codemap.symbol_tools import extract_symbol_slice, search_ast, search_text
from app.db.base import Base
from app.db.session import make_engine, make_session_factory
from app.llm.registry import ModelRegistry
from app.llm.router import (
    LLMRouter,
    Route,
    RouterSettings,
    resolve_alternate_family_route,
    resolve_tier,
)
from app.llm.types import CompletionRequest, CompletionResponse, ModelInfo, Usage


def test_symbol_tools_extract_exact_function_and_python_fallback_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify exact symbol extraction (imports + enclosing class + body) and Python fallback search."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8", newline="\n")
    (repo / "ignored_dir").mkdir()
    (repo / "ignored_dir" / "secret.py").write_text("NEEDLE_TOKEN = 1\n", encoding="utf-8", newline="\n")

    py_file = repo / "src" / "service.py"
    py_file.write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "from pathlib import Path",
                "",
                "class OrderService:",
                "    tax_rate: float = 0.08",
                "",
                "    def compute_total(self, cents: int) -> int:",
                "        # NEEDLE_TOKEN inside method",
                "        return int(cents * (1.0 + self.tax_rate))",
                "",
                "    def unrelated_method(self) -> str:",
                "        return 'noop'",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    ts_file = repo / "src" / "widget.ts"
    ts_file.write_text(
        "\n".join(
            [
                "import { Badge } from './badge';",
                "",
                "export function formatLabel(name: string): string {",
                "  return `Label: ${name}`;",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    # 1. Exact Python method extraction preserves imports & enclosing class header/attributes
    py_slice = extract_symbol_slice(repo, "src/service.py", "OrderService.compute_total", context_lines=0)
    assert py_slice.kind == "method"
    assert "from pathlib import Path" in py_slice.imports
    assert py_slice.enclosing_header is not None
    assert "tax_rate: float = 0.08" in py_slice.enclosing_header
    assert "def compute_total" in py_slice.body
    assert "unrelated_method" not in py_slice.body

    # 2. Exact TypeScript function extraction preserves imports
    ts_slice = extract_symbol_slice(repo, "src/widget.ts", "formatLabel", context_lines=0)
    assert ts_slice.kind == "function"
    assert "import { Badge }" in ts_slice.imports
    assert "formatLabel" in ts_slice.body

    # 3. Mock rg and sg absent -> Python fallback honors .gitignore & globs; ast-grep degrades cleanly
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    search_res = search_text(repo, "NEEDLE_TOKEN", globs=["*.py"])
    assert search_res.backend == "python"
    assert len(search_res.matches) == 1
    assert search_res.matches[0].file == "src/service.py"
    assert search_res.matches[0].line == 8

    ast_res = search_ast(repo, "def $NAME($$$)", "python")
    assert ast_res.tool_available is False
    assert ast_res.matches == []


_FAKE_LSP_SERVER_SCRIPT = """
import json
import sys

def read_msg():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        s = line.decode("ascii", errors="replace").strip()
        if not s:
            break
        if ":" in s:
            k, v = s.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    length = int(headers.get("content-length", "0"))
    body = sys.stdin.buffer.read(length)
    return json.loads(body.decode("utf-8"))

def send_msg(obj):
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(raw)}\\r\\n\\r\\n".encode("ascii") + raw)
    sys.stdout.buffer.flush()

target_uri = sys.argv[1]
while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": {"capabilities": {}}})
    elif method == "textDocument/definition":
        loc1 = {
            "uri": target_uri,
            "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}},
        }
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": [loc1]})
    elif method == "textDocument/references":
        loc1 = {
            "uri": target_uri,
            "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}},
        }
        loc2 = {
            "uri": target_uri,
            "range": {"start": {"line": 3, "character": 11}, "end": {"line": 3, "character": 17}},
        }
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": [loc1, loc2]})
    elif method == "textDocument/hover":
        hover_val = "```python\\ndef helper(x: int) -> int\\n```"
        hover_res = {"contents": {"kind": "markdown", "value": hover_val}}
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": hover_res})
    elif method == "textDocument/diagnostic":
        send_msg({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "kind": "full",
                "items": [
                    {
                        "range": {"start": {"line": 3, "character": 0}, "end": {"line": 3, "character": 5}},
                        "severity": 2,
                        "code": "W001",
                        "message": "Fake LSP warning",
                    }
                ],
            },
        })
    elif method == "shutdown":
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": None})
    elif method == "exit":
        break
"""

_HANGING_LSP_SCRIPT = """
import time
time.sleep(10)
"""


def test_lsp_bridge_jsonrpc_framing_and_graceful_degradation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fake JSON-RPC stdio LSP works end-to-end; missing binary or timeout degrades cleanly."""
    repo = tmp_path / "lsp_repo"
    repo.mkdir()
    sample = repo / "app_mod.py"
    sample.write_text(
        "def helper(x: int) -> int:\n    return x + 1\n\nval = helper(5)\n",
        encoding="utf-8",
        newline="\n",
    )
    broken = repo / "broken.py"
    broken.write_text("def bad(:\n    pass\n", encoding="utf-8", newline="\n")

    fake_srv = tmp_path / "fake_lsp.py"
    fake_srv.write_text(_FAKE_LSP_SERVER_SCRIPT, encoding="utf-8", newline="\n")
    hang_srv = tmp_path / "hang_lsp.py"
    hang_srv.write_text(_HANGING_LSP_SCRIPT, encoding="utf-8", newline="\n")

    async def _run_live_lsp() -> None:
        async with LspBridge(
            repo,
            timeout_s=5.0,
            server_commands={"python": [sys.executable, "-u", str(fake_srv), sample.resolve().as_uri()]},
        ) as bridge:
            defs = await bridge.goto_definition("app_mod.py", 4, 7)
            assert len(defs) == 1
            assert defs[0].file == "app_mod.py"
            assert defs[0].line == 1
            assert defs[0].col == 5
            assert defs[0].degraded is False
            assert bridge.last_degraded is False

            refs = await bridge.find_references("app_mod.py", 1, 5)
            assert len(refs) == 2
            assert all(r.degraded is False for r in refs)

            hover = await bridge.hover_type("app_mod.py", 4, 7)
            assert hover is not None
            assert "def helper(x: int) -> int" in hover
            assert bridge.last_degraded is False

            diags = await bridge.file_diagnostics("app_mod.py")
            assert len(diags) == 1
            assert diags[0].severity == "warning"
            assert diags[0].code == "W001"
            assert diags[0].degraded is False

    asyncio.run(_run_live_lsp())

    # 2. Missing binary degrades cleanly to CodeGraph + AST fallback without crashing
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    graph = CodeGraph(
        symbols=[
            Symbol(
                id="sym_helper",
                name="helper",
                kind=SymbolKind.FUNCTION,
                file="app_mod.py",
                line_start=1,
                line_end=2,
            )
        ],
        edges=[],
    )

    async def _run_missing_binary() -> None:
        async with LspBridge(repo, graph=graph, timeout_s=2.0) as bridge:
            defs = await bridge.goto_definition("app_mod.py", 4, 7)
            assert len(defs) == 1
            assert defs[0].file == "app_mod.py"
            assert defs[0].line == 1
            assert defs[0].degraded is True
            assert bridge.is_degraded("python") is True

            refs = await bridge.find_references("app_mod.py", 1, 5)
            assert len(refs) >= 2
            assert all(r.degraded is True for r in refs)

            hover = await bridge.hover_type("app_mod.py", 4, 7)
            assert hover is not None
            assert "def helper(" in hover
            assert bridge.last_degraded is True

            diags = await bridge.file_diagnostics("broken.py")
            assert len(diags) == 1
            assert diags[0].degraded is True
            assert diags[0].code == "SYNTAX"

    asyncio.run(_run_missing_binary())

    # 3. Hanging LSP server times out cleanly and degrades to fallback
    async def _run_timeout_lsp() -> None:
        async with LspBridge(
            repo,
            graph=graph,
            timeout_s=0.2,
            server_commands={"python": [sys.executable, "-u", str(hang_srv)]},
        ) as bridge:
            defs = await bridge.goto_definition("app_mod.py", 4, 7)
            assert len(defs) == 1
            assert defs[0].degraded is True
            assert bridge.is_degraded("python") is True

    asyncio.run(_run_timeout_lsp())


class _StubProvider:
    def __init__(self, name: str, model_id: str) -> None:
        self.name = name
        self._model_id = model_id

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id=self._model_id, provider=self.name)]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="ok",
            usage=Usage(tokens_in=1, tokens_out=1),
            model=request.model,
            provider=self.name,
        )


def test_router_two_tier_classification_and_alternate_family_selection(tmp_path: Path) -> None:
    """Verify clean 2-tier purpose mapping and cross-family alternate route selection."""
    for fast_purpose in ("classify", "summarize", "compaction", "preflight", "triage"):
        assert resolve_tier(fast_purpose) == "fast_cheap"

    for strong_purpose in ("patch", "chat", "decompose", "inception", "diagnose", "audit", "red_team"):
        assert resolve_tier(strong_purpose) == "frontier_strong"

    author = Route(provider="anthropic", model="claude-sonnet-4-5")
    candidates = [
        Route(provider="anthropic", model="claude-opus-4-1"),
        Route(provider="gemini", model="gemini-2.5-pro"),
        Route(provider="openai", model="gpt-4.1"),
    ]
    alt = resolve_alternate_family_route(author, candidates)
    assert alt is not None
    assert alt.provider == "gemini"
    assert alt.model == "gemini-2.5-pro"

    # When only same-family routes exist -> None (never fakes cross-family)
    same_only = [Route(provider="anthropic", model="claude-opus-4-1")]
    assert resolve_alternate_family_route(author, same_only) is None

    # Exercise LLMRouter.resolve_tier and LLMRouter.resolve_alternate_family_route
    engine = make_engine()
    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)
    ant = _StubProvider("anthropic", "claude-sonnet-4-5")
    gem = _StubProvider("gemini", "gemini-2.5-pro")
    reg = ModelRegistry(
        cache_path=tmp_path / "models.json",
        providers={"anthropic": ant, "gemini": gem},
        overrides_path=tmp_path / "missing.toml",
    )
    reg.register_custom_model(ModelInfo(id="claude-sonnet-4-5", provider="anthropic"))
    reg.register_custom_model(ModelInfo(id="gemini-2.5-pro", provider="gemini"))

    router = LLMRouter(
        providers={"anthropic": ant, "gemini": gem},
        registry=reg,
        session_factory=sf,
        routes_for=lambda _pid: {"chat": author, "audit": Route("gemini", "gemini-2.5-pro")},
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
        ),
    )
    assert router.resolve_tier("summarize") == "fast_cheap"
    assert router.resolve_tier("chat") == "frontier_strong"
    router_alt = router.resolve_alternate_family_route(author, project_id="p1")
    assert router_alt is not None
    assert router_alt.provider == "gemini"
