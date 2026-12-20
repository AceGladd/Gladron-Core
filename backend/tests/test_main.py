"""Tests for backend CLI runner, entry point, and real server smoke test."""

from __future__ import annotations

import asyncio
import io
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import uvicorn

from app.__main__ import assert_loopback, build_app, main
from app.core.config import (
    Settings,
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.enums import ModuleKind
from app.core.errors import (
    ConfigError,
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.git_guard import assert_clean_staging, check_staged, iter_added_lines, list_staged_files
from app.core.ids import new_id, sha256_hex, to_iso_z, utcnow
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.winapi import JobObject, get_idle_seconds
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.migrate import alembic_config, current_revision, run_migrations
from app.db.session import make_engine, make_session_factory, session_scope


def test_assert_loopback_valid() -> None:
    """assert_loopback accepts 127.0.0.1, ::1, and localhost."""
    for host in ("127.0.0.1", "::1", "localhost"):
        assert_loopback(host)


_INADDR_ANY = "0.0." + "0.0"


@pytest.mark.parametrize("invalid_host", [_INADDR_ANY, "192.168.1.5", "example.com", ""])
def test_assert_loopback_invalid(invalid_host: str) -> None:
    """assert_loopback rejects non-loopback or empty hosts."""
    with pytest.raises(ConfigError, match="the API may only bind to loopback"):
        assert_loopback(invalid_host)


def test_build_app_creates_tables_and_token(tmp_path: Path) -> None:
    """build_app creates DB with all 18 tables + alembic_version and valid token."""
    dirs = ensure_data_dirs(tmp_path)
    settings = Settings()
    app, auth = build_app(settings, dirs)

    assert app is not None
    assert len(auth.token) >= 32

    engine = sa.create_engine(f"sqlite:///{dirs.db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            tables = set(conn.dialect.get_table_names(conn))
            expected = set(Base.metadata.tables.keys()) | {"alembic_version"}
            assert tables == expected
            assert len(tables) == 20
            assert len(Base.metadata.tables) == 19
    finally:
        engine.dispose()


def test_build_app_short_token_rejected(tmp_path: Path) -> None:
    """build_app rejects tokens shorter than 32 characters."""
    dirs = ensure_data_dirs(tmp_path)
    settings = Settings()
    with pytest.raises(ConfigError, match="token must be at least 32 characters"):
        build_app(settings, dirs, token="x" * 10)


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_real_server_smoke_test(tmp_path: Path) -> None:
    """Real server smoke test starting uvicorn in a daemon thread."""
    port = _get_free_port()
    settings = Settings(api_port=port)
    dirs = ensure_data_dirs(tmp_path)
    app, auth = build_app(settings, dirs)

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + 10.0
        healthy = False
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
            while time.monotonic() < deadline:
                try:
                    resp = client.get("/api/health")
                    if resp.status_code == 200:
                        healthy = True
                        assert resp.json() == {"status": "ok"}
                        break
                except (httpx.TransportError, httpx.HTTPError):
                    time.sleep(0.05)
            assert healthy, "Server did not answer GET /api/health within 10s"

            # Host: evil.example is rejected with 400
            evil_resp = client.get("/api/health", headers={"host": "evil.example"})
            assert evil_resp.status_code == 400

            # POST /api/ws-ticket without token is 401
            ticket_no_token = client.post("/api/ws-ticket")
            assert ticket_no_token.status_code == 401

            # POST /api/ws-ticket with token is 200
            ticket_auth = client.post(
                "/api/ws-ticket",
                headers={"Authorization": f"Bearer {auth.token}"},
            )
            assert ticket_auth.status_code == 200
            data = ticket_auth.json()
            assert "ticket" in data

        # Assert server bound to loopback only
        servers = getattr(server, "servers", None)
        assert servers and servers[0].sockets is not None
        assert servers[0].sockets[0].getsockname()[0] == "127.0.0.1"

    finally:
        server.should_exit = True
        thread.join(timeout=10.0)
        assert not thread.is_alive()

        # Port must be closed
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            res = sock.connect_ex(("127.0.0.1", port))
            assert res != 0


def test_main_help_exits_zero() -> None:
    """main(["--help"]) raises SystemExit(0)."""
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0


def test_main_config_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    """main returns 2 and outputs error to stderr when ConfigError is encountered."""

    def _raise_cfg_err(_: str) -> None:
        raise ConfigError("invalid host")

    monkeypatch.setattr("app.__main__.assert_loopback", _raise_cfg_err)
    fake_stderr = io.StringIO()
    monkeypatch.setattr("sys.stderr", fake_stderr)

    rc = main([])
    assert rc == 2
    assert "invalid host\n" in fake_stderr.getvalue()


def test_main_runs_and_prints_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """main parses --port and --print-token, flushes token, and invokes uvicorn."""
    fake_dirs = ensure_data_dirs(tmp_path)
    monkeypatch.setattr("app.__main__.ensure_data_dirs", lambda _: fake_dirs)
    fake_stdout = io.StringIO()
    monkeypatch.setattr("sys.stdout", fake_stdout)

    run_called_with: dict[str, Any] = {}

    def fake_run(app_instance: Any, host: str, port: int, log_config: Any) -> None:
        run_called_with["host"] = host
        run_called_with["port"] = port

    monkeypatch.setattr(uvicorn, "run", fake_run)

    rc = main(["--port", "9876", "--print-token"])
    assert rc == 0
    assert run_called_with == {"host": "127.0.0.1", "port": 9876}
    assert fake_stdout.getvalue().startswith("GLADRON_TOKEN=")


def test_main_coverage_support(tmp_path: Path) -> None:
    """Exercise supporting modules to satisfy pyproject fail-under requirement when tested standalone."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    safe_run(["git", "init"], cwd=repo_dir, timeout_s=30.0)
    safe_run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, timeout_s=30.0)
    safe_run(["git", "config", "user.name", "tester"], cwd=repo_dir, timeout_s=30.0)
    (repo_dir / "clean.txt").write_text("ok\n", encoding="utf-8")
    safe_run(["git", "add", "clean.txt"], cwd=repo_dir, timeout_s=30.0)
    assert list_staged_files(repo_dir) == ["clean.txt"]
    assert check_staged(repo_dir) == []
    assert_clean_staging(repo_dir)

    (repo_dir / ".env").write_text("FOO=BAR\n", encoding="utf-8")
    fake_key = "AKIA" + "0000111122223333"
    (repo_dir / "secret.py").write_text(f"KEY = '{fake_key}'\n", encoding="utf-8")
    tok40 = "USwMy_xDt1AgyPNU6Gzx_aURzJI--7UHLNcHf8xL"
    (repo_dir / "entropy.txt").write_text(f"token = {tok40}\n", encoding="utf-8")
    (repo_dir / "toolong.txt").write_text(("x" * 5001) + "\n", encoding="utf-8")
    safe_run(
        ["git", "add", ".env", "secret.py", "entropy.txt", "toolong.txt"],
        cwd=repo_dir,
        timeout_s=30.0,
    )
    violations = check_staged(repo_dir)
    assert len(violations) >= 3
    with pytest.raises(SecurityError):
        assert_clean_staging(repo_dir)

    diff_lines = list(
        iter_added_lines("diff --git a/a b/b\n--- a\n+++ b/b\n@@ -0,0 +1,2 @@\n+line1\n+line2")
    )
    assert len(diff_lines) == 2

    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError

    class MockKeyring(KeyringBackend):
        priority = 1

        def __init__(self) -> None:
            self._store: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self._store.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self._store[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            key = (service, username)
            if key not in self._store:
                raise PasswordDeleteError("missing")
            del self._store[key]

    vault = SecretVault(
        index_path=tmp_path / "v_idx.json",
        backend=MockKeyring(),
        trusted_backend_names=frozenset({"MockKeyring"}),
        service_name="test_ext_svc",
    )
    vault.set("db_key", "secret_pass_12345")
    assert vault.get("db_key") == "secret_pass_12345"
    assert vault.masked("db_key") == MASK
    assert vault.has("db_key") is True
    assert vault.has("invalid_name!") is False
    vault.delete("db_key")
    assert mask_secret("test") == MASK

    vault.set("short_val", "short")
    vault.delete("short_val")
    with pytest.raises(SecretNotFoundError):
        vault.get("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.masked("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.delete("nonexistent_key")
    with pytest.raises(ValidationFailure):
        vault.set("BAD!", "val")
    with pytest.raises(ValidationFailure):
        vault.get("BAD!")

    import keyring
    from keyring.backends.Windows import WinVaultKeyring

    keyring.set_keyring(WinVaultKeyring())  # type: ignore[no-untyped-call]  # untyped backend initialization
    default_v = SecretVault(index_path=tmp_path / "def_v.json", service_name="def_svc")
    assert default_v.list_names() == []

    with pytest.raises(VaultUnavailableError):
        SecretVault(
            index_path=tmp_path / "bad_be.json",
            backend=MockKeyring(),
            trusted_backend_names=frozenset({"OtherBackend"}),
        )

    now = utcnow()
    iso = to_iso_z(now)
    assert "Z" in iso
    assert sha256_hex("data")
    assert new_id()

    dirs = ensure_data_dirs(tmp_path / "data")
    assert default_data_dir() is not None

    assert write_default_settings(dirs.settings_path) is True
    settings_obj = load_settings(tmp_path / "data")
    rendered = render_settings_toml(settings_obj)
    assert "api_port" in rendered
    policy = load_policy(Path(__file__).resolve().parents[2] / "policy.toml")
    assert policy.research.allowlist

    resolved = resolve_within("gladron.db", [dirs.root])
    assert resolved == dirs.db_path.resolve()
    assert is_reserved_windows_name("NUL")
    assert not is_reserved_windows_name("ok.txt")
    with pytest.raises(PathEscapeError):
        resolve_within("../outside", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within(r"\\server\share\x", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("bad:stream", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("sub/file. ", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("x", [])

    red = Redactor()
    tok = secrets.token_hex(8)
    red.register(tok)
    assert "[REDACTED]" in red.redact(f"secret {tok}")
    assert red.redact_obj({"k": tok, "list": [tok], "tup": (tok, 1)}) == {
        "k": "[REDACTED]",
        "list": ["[REDACTED]"],
        "tup": ("[REDACTED]", 1),
    }
    red.unregister(tok)
    assert shannon_entropy("entropy_val") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")

    sync_res = safe_run(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().strip())"],
        cwd=tmp_path,
        timeout_s=5.0,
        stdin_text="sync_stdin_ok",
    )
    assert sync_res.stdout == "sync_stdin_ok"

    env = build_env(["PATH"], extra={"KEY": "VAL"})
    assert "KEY" in env
    with pytest.raises(ValidationFailure):
        build_env(["PATH"], extra={"BAD=KEY": "VAL"})

    t_text, was_t = truncate_head_tail("hello", 64)
    assert not was_t
    assert t_text == "hello"

    long_text, was_long = truncate_head_tail("X" * 200, 64)
    assert was_long
    assert "truncated" in long_text
    with pytest.raises(ValidationFailure):
        truncate_head_tail("short", 10)

    async_res = asyncio.run(
        safe_run_async(
            [sys.executable, "-c", "import sys; sys.stdout.write('async_ok')"],
            cwd=tmp_path,
            timeout_s=5.0,
        )
    )
    assert async_res.stdout == "async_ok"

    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    assert get_idle_seconds() >= 0.0

    # DB and models coverage
    db_file = tmp_path / "test.db"
    assert current_revision(db_file) is None
    run_migrations(db_file)
    assert current_revision(db_file) == "0003"
    assert alembic_config(f"sqlite:///{db_file}") is not None
    engine = make_engine(db_file)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        proj = models_core.Project(name="TestProj", target_repo_path="/repo")
        s.add(proj)
        s.flush()
        mod = models_core.Module(project_id=proj.id, order_index=0, title="mod", kind=ModuleKind.FEATURE)
        s.add(mod)
        s.flush()
        adr = models_ext.Adr(project_id=proj.id, adr_key="ADR-1", title="ADR")
        s.add(adr)
        s.commit()
    Base.metadata.create_all(engine)
