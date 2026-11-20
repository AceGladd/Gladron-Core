"""Lazy pooled JSON-RPC 2.0 stdio LSP bridge with mandatory CodeGraph/tree-sitter graceful degradation."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, Literal
from urllib.parse import unquote, urlsplit

import tree_sitter
from pydantic import Field

from app.codemap.builtin_ts import load_parsers
from app.codemap.provider import CodeGraph
from app.codemap.symbol_tools import search_text
from app.core.errors import NotFoundError, PathEscapeError
from app.core.paths import resolve_within
from app.core.types import FrozenModel

LspLanguage = Literal["python", "typescript", "rust"]
DiagnosticSeverity = Literal["error", "warning", "info", "hint"]

DEFAULT_LSP_TIMEOUT_S: Final[float] = 5.0
_IDENT_SPAN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_EXT_TO_LANG: Final[Mapping[str, LspLanguage]] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".mjs": "typescript",
    ".cjs": "typescript",
    ".rs": "rust",
}

_LSP_LANGUAGE_ID: Final[Mapping[str, str]] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".js": "javascript",
    ".jsx": "javascriptreact",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".rs": "rust",
}

_DEFAULT_SERVER_CANDIDATES: Final[Mapping[LspLanguage, tuple[tuple[str, ...], ...]]] = {
    "python": (
        ("basedpyright-langserver", "--stdio"),
        ("pyright-langserver", "--stdio"),
    ),
    "typescript": (("typescript-language-server", "--stdio"),),
    "rust": (("rust-analyzer",),),
}

_SEVERITY_MAP: Final[Mapping[int, DiagnosticSeverity]] = {
    1: "error",
    2: "warning",
    3: "info",
    4: "hint",
}


class Location(FrozenModel):
    """Repository-relative 1-based source location returned by LSP or degraded fallback."""

    file: str
    line: int = Field(ge=1)
    col: int = Field(default=1, ge=1)
    degraded: bool = False


class LspDiagnostic(FrozenModel):
    """Diagnostic item returned by LSP publishDiagnostics or syntax fallback."""

    file: str
    line: int = Field(ge=1)
    col: int = Field(default=1, ge=1)
    severity: DiagnosticSeverity = "error"
    code: str | None = None
    message: str
    degraded: bool = False


def discover_language_server(language: LspLanguage) -> tuple[str, ...] | None:
    """Auto-discover an installed LSP server binary on PATH (plus Windows npm/WinGet dirs)."""
    extra_path = ""
    if os.name == "nt" and getattr(shutil.which, "__module__", "") == "shutil":
        extra_dirs: list[str] = []
        app_data = os.environ.get("APPDATA")
        if app_data:
            npm_bin = Path(app_data) / "npm"
            if npm_bin.is_dir():
                extra_dirs.append(str(npm_bin))
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            winget_links = Path(local_app) / "Microsoft" / "WinGet" / "Links"
            if winget_links.is_dir():
                extra_dirs.append(str(winget_links))
        extra_path = os.pathsep.join(extra_dirs)

    for candidate in _DEFAULT_SERVER_CANDIDATES.get(language, ()):
        resolved = shutil.which(candidate[0])
        if resolved is None and extra_path:
            resolved = shutil.which(candidate[0], path=extra_path)
        if resolved is not None:
            return (resolved, *candidate[1:])
    return None


def _uri_to_rel_path(uri: str, repo_root: Path) -> str | None:
    if not uri.startswith("file://"):
        return None
    parsed = urlsplit(uri)
    raw_path = unquote(parsed.path)
    # On Windows file:///C:/foo -> parsed.path starts with '/C:/foo'
    if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    try:
        resolved_target = Path(raw_path).resolve(strict=False)
        resolved_root = repo_root.resolve(strict=False)
        return resolved_target.relative_to(resolved_root).as_posix()
    except (OSError, ValueError):
        return None


def _extract_identifier_at(lines: Sequence[str], line_1based: int, col_1based: int) -> str | None:
    if line_1based < 1 or line_1based > len(lines):
        return None
    text = lines[line_1based - 1]
    if not text:
        return None
    idx = max(0, min(len(text) - 1, col_1based - 1))
    for match in _IDENT_SPAN_RE.finditer(text):
        if match.start() <= idx <= match.end():
            return match.group(0)
    return None


def _read_target_uri_and_text(target: Path) -> tuple[str, str]:
    resolved = target.resolve()
    return resolved.as_uri(), resolved.read_text(encoding="utf-8", errors="replace")


class _LspProcessSession:
    """Single JSON-RPC 2.0 stdio connection to one language server subprocess."""

    def __init__(
        self,
        *,
        argv: Sequence[str],
        repo_root: Path,
        timeout_s: float,
    ) -> None:
        self._argv: tuple[str, ...] = tuple(argv)
        self._repo_root: Path = repo_root.resolve()
        self._timeout_s: float = timeout_s
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id: int = 1
        self._opened_uris: set[str] = set()
        self._diagnostics_by_uri: dict[str, list[dict[str, object]]] = {}
        self._lock: asyncio.Lock = asyncio.Lock()

    async def start(self) -> None:
        """Spawn the language server subprocess and perform LSP initialize handshake."""
        self._proc = await asyncio.create_subprocess_exec(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._repo_root),
        )
        root_uri = self._repo_root.as_uri()
        await self._request_unlocked(
            "initialize",
            {
                "processId": None,
                "rootUri": root_uri,
                "capabilities": {},
            },
        )
        await self._notify_unlocked("initialized", {})

    async def _send_message_unlocked(self, payload: Mapping[str, object]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise OSError("LSP process stdin unavailable")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        self._proc.stdin.write(header + body)
        await asyncio.wait_for(self._proc.stdin.drain(), timeout=self._timeout_s)

    async def _read_message_unlocked(self) -> dict[str, object]:
        if self._proc is None or self._proc.stdout is None:
            raise OSError("LSP process stdout unavailable")
        stdout = self._proc.stdout
        content_length: int | None = None
        while True:
            raw_line = await stdout.readline()
            if not raw_line:
                raise EOFError("LSP server closed stdout unexpectedly")
            line = raw_line.decode("ascii", errors="replace").strip()
            if not line:
                break
            if line.lower().startswith("content-length:"):
                content_length = int(line.split(":", 1)[1].strip())
        if content_length is None or content_length < 0:
            raise ValueError("Missing or invalid Content-Length header from LSP server")
        raw_body = await stdout.readexactly(content_length)
        parsed: object = json.loads(raw_body.decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise ValueError("LSP JSON-RPC payload must be a JSON object")
        return parsed

    async def _notify_unlocked(self, method: str, params: Mapping[str, object]) -> None:
        await self._send_message_unlocked({"jsonrpc": "2.0", "method": method, "params": dict(params)})

    async def _request_unlocked(self, method: str, params: Mapping[str, object]) -> object:
        req_id = self._next_id
        self._next_id += 1
        await self._send_message_unlocked(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": dict(params)}
        )

        async def _await_matching() -> object:
            while True:
                msg = await self._read_message_unlocked()
                if msg.get("method") == "textDocument/publishDiagnostics":
                    p = msg.get("params")
                    if isinstance(p, dict):
                        uri = p.get("uri")
                        diags = p.get("diagnostics")
                        if isinstance(uri, str) and isinstance(diags, list):
                            self._diagnostics_by_uri[uri] = [d for d in diags if isinstance(d, dict)]
                    continue
                if msg.get("id") == req_id:
                    if "error" in msg and msg["error"] is not None:
                        raise RuntimeError(f"LSP error response: {msg['error']}")
                    return msg.get("result")

        return await asyncio.wait_for(_await_matching(), timeout=self._timeout_s)

    async def ensure_open(self, target: Path) -> str:
        """Send textDocument/didOpen if target has not yet been opened in this session."""
        uri, text = await asyncio.to_thread(_read_target_uri_and_text, target)
        async with self._lock:
            if uri not in self._opened_uris:
                lang_id = _LSP_LANGUAGE_ID.get(target.suffix.lower(), "plaintext")
                await self._notify_unlocked(
                    "textDocument/didOpen",
                    {
                        "textDocument": {
                            "uri": uri,
                            "languageId": lang_id,
                            "version": 1,
                            "text": text,
                        }
                    },
                )
                self._opened_uris.add(uri)
        return uri

    async def request(self, method: str, params: Mapping[str, object]) -> object:
        """Send a serialized JSON-RPC request and return its result within timeout."""
        async with self._lock:
            return await self._request_unlocked(method, params)

    def cached_diagnostics(self, uri: str) -> list[dict[str, object]]:
        """Return latest published diagnostics cached for uri."""
        return list(self._diagnostics_by_uri.get(uri, ()))

    async def close(self) -> None:
        """Gracefully shut down and terminate the LSP subprocess on Windows."""
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.returncode is None and proc.stdin is not None:
                shutdown_req: dict[str, object] = {
                    "jsonrpc": "2.0",
                    "id": self._next_id,
                    "method": "shutdown",
                    "params": None,
                }
                exit_note: dict[str, object] = {
                    "jsonrpc": "2.0",
                    "method": "exit",
                    "params": None,
                }
                await asyncio.wait_for(self._send_message_unlocked(shutdown_req), timeout=1.0)
                await asyncio.wait_for(self._send_message_unlocked(exit_note), timeout=1.0)
                proc.stdin.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.5)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)


def _parse_lsp_locations(result: object, repo_root: Path) -> list[Location]:
    raw_items: list[dict[str, object]] = []
    if isinstance(result, dict):
        raw_items = [result]
    elif isinstance(result, list):
        raw_items = [item for item in result if isinstance(item, dict)]

    locations: list[Location] = []
    for item in raw_items:
        uri = item.get("uri") or item.get("targetUri")
        rng = item.get("range") or item.get("targetSelectionRange") or item.get("targetRange")
        if not isinstance(uri, str) or not isinstance(rng, dict):
            continue
        rel = _uri_to_rel_path(uri, repo_root)
        if rel is None:
            continue
        start = rng.get("start")
        line_0 = int(start.get("line", 0)) if isinstance(start, dict) else 0
        char_0 = int(start.get("character", 0)) if isinstance(start, dict) else 0
        locations.append(Location(file=rel, line=max(1, line_0 + 1), col=max(1, char_0 + 1), degraded=False))
    return locations


def _extract_hover_text(result: object) -> str | None:
    if not isinstance(result, dict):
        return None
    contents = result.get("contents")
    if isinstance(contents, str):
        return contents.strip() or None
    if isinstance(contents, dict):
        val = contents.get("value")
        return str(val).strip() if isinstance(val, str) and val.strip() else None
    if isinstance(contents, list):
        parts: list[str] = []
        for entry in contents:
            if isinstance(entry, str) and entry.strip():
                parts.append(entry.strip())
            elif isinstance(entry, dict) and isinstance(entry.get("value"), str):
                parts.append(str(entry["value"]).strip())
        joined = "\n".join(parts).strip()
        return joined or None
    return None


class LspBridge:
    """Lazy pooled LSP client per language with deterministic CodeGraph/tree-sitter fallback."""

    def __init__(
        self,
        repo_root: Path,
        *,
        graph: CodeGraph | None = None,
        enabled: bool = True,
        timeout_s: float = DEFAULT_LSP_TIMEOUT_S,
        server_commands: Mapping[LspLanguage, Sequence[str]] | None = None,
        parsers: Mapping[str, tree_sitter.Parser] | None = None,
    ) -> None:
        self._repo_root: Path = repo_root.resolve()
        self._graph: CodeGraph | None = graph
        self._enabled: bool = enabled
        self._timeout_s: float = timeout_s
        self._server_commands: dict[LspLanguage, tuple[str, ...]] = (
            {lang: tuple(cmd) for lang, cmd in server_commands.items()}
            if server_commands is not None
            else {}
        )
        self._parsers: Mapping[str, tree_sitter.Parser] | None = parsers
        self._sessions: dict[LspLanguage, _LspProcessSession] = {}
        self._degraded: dict[LspLanguage, bool] = {}
        self.last_degraded: bool = False

    def is_degraded(self, language: LspLanguage) -> bool:
        """Return True if language has degraded to offline CodeGraph/AST fallback."""
        return self._degraded.get(language, False)

    def _detect_language(self, rel_path: str) -> LspLanguage | None:
        return _EXT_TO_LANG.get(Path(rel_path).suffix.lower())

    async def _get_session(self, language: LspLanguage) -> _LspProcessSession | None:
        if not self._enabled or self._degraded.get(language, False):
            return None
        existing = self._sessions.get(language)
        if existing is not None:
            return existing

        argv = self._server_commands.get(language)
        if argv is None:
            argv = discover_language_server(language)
        if not argv:
            self._degraded[language] = True
            return None

        session = _LspProcessSession(argv=argv, repo_root=self._repo_root, timeout_s=self._timeout_s)
        try:
            await session.start()
        except Exception:
            await session.close()
            self._degraded[language] = True
            return None
        self._sessions[language] = session
        return session

    async def _mark_failed(self, language: LspLanguage) -> None:
        session = self._sessions.pop(language, None)
        if session is not None:
            await session.close()
        self._degraded[language] = True
        self.last_degraded = True

    def _resolve_file(self, rel_path: str) -> tuple[Path, str]:
        target = resolve_within(rel_path, [self._repo_root], must_exist=True)
        return target, target.relative_to(self._repo_root).as_posix()

    def _fallback_definition(self, norm_rel: str, target: Path, line: int, col: int) -> list[Location]:
        self.last_degraded = True
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        ident = _extract_identifier_at(lines, line, col)
        if not ident:
            return []

        locs: list[Location] = []
        if self._graph is not None:
            locs.extend(
                Location(
                    file=sym.file,
                    line=max(1, sym.line_start or 1),
                    col=1,
                    degraded=True,
                )
                for sym in self._graph.find(ident)
            )
        if not locs and norm_rel.endswith(".py"):
            try:
                tree = ast.parse("\n".join(lines), filename=norm_rel)
            except SyntaxError:
                return []
            locs.extend(
                Location(
                    file=norm_rel,
                    line=max(1, node.lineno),
                    col=max(1, node.col_offset + 1),
                    degraded=True,
                )
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == ident
            )
        return locs

    def _fallback_references(
        self,
        target: Path,
        line: int,
        col: int,
        *,
        max_refs: int,
    ) -> list[Location]:
        self.last_degraded = True
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        ident = _extract_identifier_at(lines, line, col)
        if not ident:
            return []
        result = search_text(self._repo_root, ident, max_hits=max_refs)
        return [
            Location(file=m.file, line=m.line, col=1, degraded=True)
            for m in result.matches[:max_refs]
        ]

    def _fallback_hover(self, norm_rel: str, target: Path, line: int, col: int) -> str | None:
        self.last_degraded = True
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        ident = _extract_identifier_at(lines, line, col)
        if not ident:
            return None
        if norm_rel.endswith(".py"):
            try:
                tree = ast.parse("\n".join(lines), filename=norm_rel)
            except SyntaxError:
                return None
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == ident:
                    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
                    args = ast.unparse(node.args)
                    return f"def {node.name}({args}){ret}"
                if isinstance(node, ast.ClassDef) and node.name == ident:
                    return f"class {node.name}"
        if self._graph is not None:
            matches = self._graph.find(ident)
            if matches:
                first = matches[0]
                return f"{first.kind.value.lower()} {first.qualified_name or first.name} ({first.file})"
        return None

    def _fallback_diagnostics(self, norm_rel: str, target: Path) -> list[LspDiagnostic]:
        self.last_degraded = True
        content = target.read_text(encoding="utf-8", errors="replace")
        if norm_rel.endswith(".py"):
            try:
                ast.parse(content, filename=norm_rel)
                return []
            except SyntaxError as exc:
                return [
                    LspDiagnostic(
                        file=norm_rel,
                        line=max(1, exc.lineno or 1),
                        col=max(1, exc.offset or 1),
                        severity="error",
                        code="SYNTAX",
                        message=str(exc.msg),
                        degraded=True,
                    )
                ]
        if norm_rel.endswith((".ts", ".tsx", ".js", ".jsx")):
            parsers_map = self._parsers if self._parsers is not None else load_parsers()
            parser = parsers_map.get("tsx") or parsers_map.get("typescript")
            if parser is not None:
                tree = parser.parse(content.encode("utf-8"))
                if tree.root_node.has_error:
                    return [
                        LspDiagnostic(
                            file=norm_rel,
                            line=1,
                            col=1,
                            severity="error",
                            code="SYNTAX",
                            message="Tree-sitter detected syntax error in TypeScript/JavaScript file",
                            degraded=True,
                        )
                    ]
        return []

    async def goto_definition(self, rel_path: str, line: int, col: int) -> list[Location]:
        """Resolve symbol definition location via LSP or graceful CodeGraph/AST fallback."""
        try:
            target, norm_rel = self._resolve_file(rel_path)
        except (PathEscapeError, NotFoundError):
            self.last_degraded = True
            return []

        lang = self._detect_language(norm_rel)
        if lang is None:
            return self._fallback_definition(norm_rel, target, line, col)

        session = await self._get_session(lang)
        if session is None:
            return self._fallback_definition(norm_rel, target, line, col)

        try:
            uri = await session.ensure_open(target)
            res = await session.request(
                "textDocument/definition",
                {
                    "textDocument": {"uri": uri},
                    "position": {"line": max(0, line - 1), "character": max(0, col - 1)},
                },
            )
            self.last_degraded = False
            return _parse_lsp_locations(res, self._repo_root)
        except Exception:
            await self._mark_failed(lang)
            return self._fallback_definition(norm_rel, target, line, col)

    async def find_references(
        self,
        rel_path: str,
        line: int,
        col: int,
        *,
        max_refs: int = 50,
    ) -> list[Location]:
        """Find symbol references via LSP or graceful text/CodeGraph fallback."""
        try:
            target, norm_rel = self._resolve_file(rel_path)
        except (PathEscapeError, NotFoundError):
            self.last_degraded = True
            return []

        lang = self._detect_language(norm_rel)
        if lang is None:
            return self._fallback_references(target, line, col, max_refs=max_refs)

        session = await self._get_session(lang)
        if session is None:
            return self._fallback_references(target, line, col, max_refs=max_refs)

        try:
            uri = await session.ensure_open(target)
            res = await session.request(
                "textDocument/references",
                {
                    "textDocument": {"uri": uri},
                    "position": {"line": max(0, line - 1), "character": max(0, col - 1)},
                    "context": {"includeDeclaration": True},
                },
            )
            self.last_degraded = False
            return _parse_lsp_locations(res, self._repo_root)[:max_refs]
        except Exception:
            await self._mark_failed(lang)
            return self._fallback_references(target, line, col, max_refs=max_refs)

    async def hover_type(self, rel_path: str, line: int, col: int) -> str | None:
        """Fetch hover type/signature information via LSP or AST/CodeGraph fallback."""
        try:
            target, norm_rel = self._resolve_file(rel_path)
        except (PathEscapeError, NotFoundError):
            self.last_degraded = True
            return None

        lang = self._detect_language(norm_rel)
        if lang is None:
            return self._fallback_hover(norm_rel, target, line, col)

        session = await self._get_session(lang)
        if session is None:
            return self._fallback_hover(norm_rel, target, line, col)

        try:
            uri = await session.ensure_open(target)
            res = await session.request(
                "textDocument/hover",
                {
                    "textDocument": {"uri": uri},
                    "position": {"line": max(0, line - 1), "character": max(0, col - 1)},
                },
            )
            self.last_degraded = False
            return _extract_hover_text(res)
        except Exception:
            await self._mark_failed(lang)
            return self._fallback_hover(norm_rel, target, line, col)

    async def file_diagnostics(self, rel_path: str) -> list[LspDiagnostic]:
        """Return LSP diagnostics (pull or published) or fallback syntax diagnostics."""
        try:
            target, norm_rel = self._resolve_file(rel_path)
        except (PathEscapeError, NotFoundError):
            self.last_degraded = True
            return []

        lang = self._detect_language(norm_rel)
        if lang is None:
            return self._fallback_diagnostics(norm_rel, target)

        session = await self._get_session(lang)
        if session is None:
            return self._fallback_diagnostics(norm_rel, target)

        try:
            uri = await session.ensure_open(target)
            raw_diags: list[dict[str, object]] = []
            try:
                pull_res = await session.request("textDocument/diagnostic", {"textDocument": {"uri": uri}})
                if isinstance(pull_res, dict) and isinstance(pull_res.get("items"), list):
                    raw_diags = [d for d in pull_res["items"] if isinstance(d, dict)]
            except RuntimeError:
                raw_diags = session.cached_diagnostics(uri)

            if not raw_diags:
                raw_diags = session.cached_diagnostics(uri)

            self.last_degraded = False
            parsed: list[LspDiagnostic] = []
            for item in raw_diags:
                rng = item.get("range")
                start = rng.get("start") if isinstance(rng, dict) else None
                line_0 = int(start.get("line", 0)) if isinstance(start, dict) else 0
                char_0 = int(start.get("character", 0)) if isinstance(start, dict) else 0
                sev_raw = item.get("severity")
                sev: DiagnosticSeverity = (
                    _SEVERITY_MAP.get(sev_raw, "error") if isinstance(sev_raw, int) else "error"
                )
                code_raw = item.get("code")
                parsed.append(
                    LspDiagnostic(
                        file=norm_rel,
                        line=max(1, line_0 + 1),
                        col=max(1, char_0 + 1),
                        severity=sev,
                        code=str(code_raw) if code_raw is not None else None,
                        message=str(item.get("message", "")),
                        degraded=False,
                    )
                )
            return parsed
        except Exception:
            await self._mark_failed(lang)
            return self._fallback_diagnostics(norm_rel, target)

    async def close(self) -> None:
        """Close and clean up all active pooled language server processes."""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            await session.close()

    async def __aenter__(self) -> LspBridge:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
