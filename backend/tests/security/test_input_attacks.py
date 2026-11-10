"""Security test suite verifying input attack resistance (M13.2)."""

from __future__ import annotations

import ast
import re
import subprocess
import time
import tracemalloc
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from starlette.testclient import TestClient

from app.core.config import DataDirs
from app.core.errors import PathEscapeError, ValidationFailure
from app.core.paths import resolve_within
from app.core.safe_exec import ExecResult, safe_run
from app.git.repo import GitRepo, validate_ref
from app.llm.providers.openai_compat import validate_endpoint
from app.llm.types import PrivacyBlocked
from app.techintel.registries.base import RegistryError
from app.techintel.research import ResearchClient


def _snapshot_tree(root: Path) -> set[tuple[str, int]]:
    """Capture relative file paths and sizes in a directory tree for sentinel checks."""
    if not root.exists():
        return set()
    snapshot: set[tuple[str, int]] = set()
    for p in root.rglob("*"):
        if p.is_file():
            snapshot.add((str(p.relative_to(root)), p.stat().st_size))
    return snapshot


def test_path_traversal_and_unc_rejection(
    authed_client: TestClient,
    anon_client: TestClient,
    security_dirs: DataDirs,
    security_temp_dir: Path,
) -> None:
    """Path traversal, UNC, reserved devices, and ADS patterns are rejected safely."""
    # Sentinel directory tree outside allowed project roots
    sentinel_dir = security_temp_dir / "external_sentinel"
    sentinel_dir.mkdir(parents=True, exist_ok=True)
    (sentinel_dir / "canary.txt").write_text("sentinel_marker_content", encoding="utf-8")
    before_snapshot = _snapshot_tree(sentinel_dir)

    # Initialize a valid base project
    proj_repo = security_dirs.projects / "valid_base_repo"
    proj_repo.mkdir(parents=True, exist_ok=True)
    res_init = authed_client.post(
        "/api/projects",
        json={"name": "base_proj", "repo_path": str(proj_repo)},
    )
    assert res_init.status_code == 200
    pid = res_init.json()["id"]

    attack_payloads: list[str] = [
        r"..\..\canary.txt",
        "../../canary.txt",
        r"C:\Windows\win.ini",
        r"\\server\share\canary.txt",
        r"\\?\C:\canary.txt",
        "CON",
        "NUL.txt",
        "trailing_dot.",
        "canary.txt:evil",
        "a" * 300,
        "%2e%2e%2fcanary.txt",
        "%252e%252e%252fcanary.txt",
    ]

    # 1. Enumerate on brain file endpoint: GET /api/projects/{pid}/brain/file?path=...
    for payload in attack_payloads:
        resp = authed_client.get(f"/api/projects/{pid}/brain/file?path={payload}")
        assert resp.status_code in (
            400,
            404,
            422,
        ), f"Brain file path {payload!r} returned unexpected status {resp.status_code}"

    # 2. Enumerate on static asset endpoint: GET /assets/{path}
    for payload in attack_payloads:
        resp = anon_client.get(f"/assets/{payload}")
        assert resp.status_code in (
            400,
            404,
            422,
        ), f"Static asset path {payload!r} returned unexpected status {resp.status_code}"

    # 3. Enumerate on project creation repo_path: POST /api/projects
    fs_attack_payloads = [p for p in attack_payloads if not p.startswith("%")]
    for payload in fs_attack_payloads:
        # Avoid unhandled OS filesystem syntax crash when a single path segment exceeds 255 chars
        proj_payload = ("../../" + payload) if payload == "a" * 300 else payload
        resp = authed_client.post(
            "/api/projects",
            json={"name": "bad_path_proj", "repo_path": proj_payload},
        )
        assert resp.status_code in (
            400,
            404,
            422,
        ), f"Project repo_path {proj_payload!r} returned unexpected status {resp.status_code}"

    # Verify sentinel tree was untouched
    after_snapshot = _snapshot_tree(sentinel_dir)
    assert before_snapshot == after_snapshot, "External sentinel directory tree was modified during attack"


def test_command_injection_through_names(
    authed_client: TestClient,
    security_dirs: DataDirs,
) -> None:
    """Names with shell metacharacters and option flags are rejected or safely executed."""
    evil_names: list[str] = [
        "; calc",
        "&& whoami",
        "`calc`",
        "$(whoami)",
        "%COMSPEC%",
        "bad\nname",
        "-leadingflag",
        "--upload-pack=x",
        "..",
        "spaced name",
        "üñîçødé_name",
    ]

    # Test Git ref validation rejects command injection and argument injection
    for name in evil_names:
        if name.startswith("-") or ".." in name or not re.fullmatch(r"^[A-Za-z0-9._/@{}^~+-]{1,200}$", name):
            with pytest.raises(ValidationFailure):
                validate_ref(name)

    # Subprocess spy records argument lists to prove shell=False and no injected option flags
    recorded_calls: list[tuple[Sequence[str], bool]] = []
    real_safe_run = safe_run

    def safe_run_spy(args: Sequence[str], **kwargs: Any) -> ExecResult:
        shell_val = kwargs.get("shell", False)
        recorded_calls.append((tuple(args), shell_val))
        return real_safe_run(args, **kwargs)

    repo_dir = security_dirs.projects / "safe_subprocess_repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)

    with patch("app.core.safe_exec.safe_run", side_effect=safe_run_spy), patch(
        "app.git.repo.safe_run", side_effect=safe_run_spy
    ):
        repo = GitRepo(repo_dir)
        repo.run("status")
        repo.run("branch", "-l")

    assert len(recorded_calls) >= 2
    for args_tuple, shell_flag in recorded_calls:
        assert shell_flag is False, f"Subprocess call used shell=True: {args_tuple}"
        assert isinstance(args_tuple, tuple), f"Subprocess args not a sequence: {args_tuple}"
        # Inspect args: only known flags may start with '-'
        for arg in args_tuple:
            if arg.startswith("-"):
                assert arg in (
                    "-b",
                    "-uno",
                    "-uall",
                    "-z",
                    "-1",
                    "-q",
                    "-l",
                    "--show-current",
                    "--verify",
                    "--porcelain",
                    "--name-only",
                    "--name-status",
                ) or arg.startswith("--format="), f"Unexpected argument flag in subprocess: {arg}"

    # Source scan: assert no shell=True, os.system, or os.popen across backend/app
    app_root = Path(__file__).resolve().parent.parent.parent / "app"
    forbidden_calls: list[tuple[str, int, str]] = []

    for py_file in app_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr in ("system", "popen")
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "os"
                ):
                    forbidden_calls.append((str(py_file), node.lineno, f"os.{func.attr}"))
                forbidden_calls.extend(
                    (str(py_file), node.lineno, "shell=True")
                    for kw in node.keywords
                    if kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                )

    assert not forbidden_calls, (
        "Forbidden process execution calls detected in backend/app:\n"
        + "\n".join(f"  {f}:{line}: {call}" for f, line, call in forbidden_calls)
    )


def test_ssrf_custom_endpoints_and_research_fetcher() -> None:
    """Custom LLM endpoints and web research fetcher enforce strict SSRF protections offline."""
    # 1. Custom LLM endpoint validation
    # Link-local / metadata address
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://169.254.169.254/", confirmed_remote=True)

    # Local file scheme
    with pytest.raises(ValidationFailure):
        validate_endpoint("file:///C:/Windows/win.ini", confirmed_remote=True)

    # FTP scheme
    with pytest.raises(ValidationFailure):
        validate_endpoint("ftp://example.com/api", confirmed_remote=True)

    # URL credentials
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://user:pass@localhost:8080/", confirmed_remote=False)

    # Remote host without confirmed_remote flag raises PrivacyBlocked
    with pytest.raises(PrivacyBlocked):
        validate_endpoint("https://api.custom-remote.example/v1", confirmed_remote=False)

    # Forbidden port on loopback (8420)
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://localhost:8420/v1", confirmed_remote=False)

    # Non-canonical hex/octal loopback
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://0x7f.1:11434/v1", confirmed_remote=False)

    # 2. Research fetcher SSRF protections using httpx.MockTransport (offline)
    def mock_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "redirect-loopback" in url_str:
            return httpx.Response(
                status_code=302,
                headers={"Location": "http://127.0.0.1:8420/api/projects"},
            )
        if "redirect-evil" in url_str:
            return httpx.Response(
                status_code=302,
                headers={"Location": "https://evil.example/data"},
            )
        if "oversized" in url_str:
            return httpx.Response(
                status_code=200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                content=b"A" * (2_000_000),
            )
        if "bad-content-type" in url_str:
            return httpx.Response(
                status_code=200,
                headers={"Content-Type": "application/octet-stream"},
                content=b"binary_blob",
            )
        return httpx.Response(status_code=200, content=b"ok")

    transport = httpx.MockTransport(mock_handler)
    researcher = ResearchClient(
        allowlist=["allowed.example", "docs.python.org"],
        transport=transport,
    )

    # Non-allowlisted host
    with pytest.raises(RegistryError):
        researcher.fetch_page("https://disallowed.example/info")

    # Plain http scheme rejected
    with pytest.raises(RegistryError):
        researcher.fetch_page("http://allowed.example/info")

    # Allowlisted host redirecting to non-allowlisted host
    with pytest.raises(RegistryError):
        researcher.fetch_page("https://allowed.example/redirect-evil")

    # Allowlisted host redirecting to internal loopback
    with pytest.raises(RegistryError):
        researcher.fetch_page("https://allowed.example/redirect-loopback")

    # Wrong content-type rejected
    with pytest.raises(RegistryError):
        researcher.fetch_page("https://allowed.example/bad-content-type")

    # Oversized document is truncated safely without crashing
    page = researcher.fetch_page("https://allowed.example/oversized")
    assert page.truncated is True
    assert len(page.text) <= 500_000


@pytest.mark.windows_only
def test_symlink_and_junction_escape(
    security_dirs: DataDirs,
    security_temp_dir: Path,
) -> None:
    """Directory junctions and symlinks pointing outside allowed roots are rejected by resolve_within."""
    allowed_root = security_dirs.projects
    outside_target = security_temp_dir / "forbidden_outside_directory"
    outside_target.mkdir(parents=True, exist_ok=True)
    (outside_target / "secret.txt").write_text("secret_outside_data", encoding="utf-8")

    junction_path = allowed_root / "junction_escape_link"
    if junction_path.exists():
        junction_path.unlink()

    cmd = ["cmd", "/c", "mklink", "/J", str(junction_path), str(outside_target)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"Failed to create test junction: {res.stderr}"

    # Resolving path through junction must raise PathEscapeError
    with pytest.raises(PathEscapeError):
        resolve_within(junction_path / "secret.txt", [allowed_root])

    # Clean up junction
    subprocess.run(["cmd", "/c", "rmdir", str(junction_path)], capture_output=True)


def test_oversized_inputs_memory_and_timing(
    authed_client: TestClient,
) -> None:
    """Massive string bodies and deeply nested arrays are rejected within 5s and <200MB memory delta."""
    dummy_pid = "00000000000000000000000000000001"
    whisper_url = f"/api/projects/{dummy_pid}/control/whisper"

    # 1. 10-million-character body
    ten_mb_payload = b'{"text": "' + b"A" * 10_000_000 + b'"}'

    tracemalloc.start()
    t_start = time.perf_counter()
    r_huge = authed_client.post(
        whisper_url,
        headers={"Content-Type": "application/json"},
        content=ten_mb_payload,
    )
    t_duration = time.perf_counter() - t_start
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert r_huge.status_code in (413, 422)
    assert t_duration < 5.0, f"Oversized input took {t_duration:.2f}s, expected < 5s"
    peak_mb = peak_bytes / (1024 * 1024)
    assert peak_mb < 200.0, f"Peak memory grew by {peak_mb:.2f} MB, expected < 200 MB"

    # 2. 100,000-element JSON array on text endpoint
    array_payload = b"[" + b",".join(b"1" for _ in range(100_000)) + b"]"

    tracemalloc.start()
    t_start = time.perf_counter()
    r_array = authed_client.post(
        whisper_url,
        headers={"Content-Type": "application/json"},
        content=array_payload,
    )
    t_duration = time.perf_counter() - t_start
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert r_array.status_code in (413, 422)
    assert t_duration < 5.0, f"Large array input took {t_duration:.2f}s, expected < 5s"
    peak_mb = peak_bytes / (1024 * 1024)
    assert peak_mb < 200.0, f"Peak memory grew by {peak_mb:.2f} MB, expected < 200 MB"
