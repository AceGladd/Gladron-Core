"""Security test suite verifying web attack resistance (M13.2)."""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Final

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import DataDirs
from tests.security.conftest import all_routes

PUBLIC_ROUTES: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("GET", "/api/health"),
        ("POST", "/api/webhooks/git-event"),
        ("GET", "/"),
        ("GET", "/mini"),
        ("GET", "/assets/{path:path}"),
        ("GET", "/gladron_core_logo.png"),
        ("GET", "/favicon.ico"),
        ("GET", "/gladron.ico"),
    }
)


def _fill_path_params(path: str) -> str:
    """Substitute OpenAPI path parameter placeholders with valid dummy identifiers."""
    dummy_id = "00000000000000000000000000000001"
    substitutions = {
        "{pid}": dummy_id,
        "{project_id}": dummy_id,
        "{mid}": dummy_id,
        "{module_id}": dummy_id,
        "{proposal_id}": dummy_id,
        "{adr_key}": "ADR-001",
        "{name}": "test_credential_name",
        "{command}": "abort",
        "{attempt_id}": dummy_id,
        "{arr_id}": dummy_id,
        "{chat_id}": dummy_id,
    }
    result = path
    for param, val in substitutions.items():
        result = result.replace(param, val)
    return result


def test_auth_coverage_by_enumeration(app: FastAPI, anon_client: TestClient) -> None:
    """Every route in the application requires authentication unless explicitly in PUBLIC_ROUTES."""
    routes = all_routes(app)
    assert len(routes) > 20, "Expected a populated application route table"

    for method, path in routes:
        if (method, path) in PUBLIC_ROUTES:
            continue

        resolved_path = _fill_path_params(path)

        if method == "WS":
            with pytest.raises(WebSocketDisconnect) as exc_info, anon_client.websocket_connect(
                resolved_path
            ):
                pass
            assert (
                exc_info.value.code == 1008
            ), f"WebSocket route {path} did not reject anonymous connection with 1008"
            continue

        if method == "GET":
            resp = anon_client.get(resolved_path)
        elif method == "POST":
            resp = anon_client.post(resolved_path, json={})
        elif method == "PUT":
            resp = anon_client.put(resolved_path, json={})
        elif method == "DELETE":
            resp = anon_client.delete(resolved_path)
        elif method == "PATCH":
            resp = anon_client.patch(resolved_path, json={})
        else:
            pytest.fail(f"Unhandled method {method} on route {path}")

        assert resp.status_code == 401, (
            f"Route ({method}, {path}) responded with {resp.status_code} instead of 401; "
            "all non-public routes must be authenticated"
        )
        body = resp.json()
        assert (
            "error" in body and body["error"].get("code") == "AUTH_ERROR"
        ), f"Route ({method}, {path}) did not return uniform AUTH_ERROR envelope"


def test_csrf_origin_guards(
    authed_client: TestClient,
    anon_client: TestClient,
) -> None:
    """Cross-Site Request Forgery is thwarted by strict Origin checking on state-changing requests."""
    # 1. POST from browser-like request with evil origin returns 403 even WITH token
    resp_bad_origin = authed_client.post(
        "/api/projects",
        headers={"Origin": "http://evil.example"},
        json={"name": "csrf_project", "repo_path": "csrf_repo"},
    )
    assert resp_bad_origin.status_code == 403
    assert resp_bad_origin.json()["error"]["code"] == "BAD_ORIGIN"

    # 2. text/plain cross-site form post without token returns 401
    resp_text_plain = anon_client.post(
        "/api/projects",
        headers={"Content-Type": "text/plain"},
        content=b"name=evil&repo_path=evil",
    )
    assert resp_text_plain.status_code == 401
    assert resp_text_plain.json()["error"]["code"] == "AUTH_ERROR"

    # 3. Preflight OPTIONS from evil origin carries no access-control-allow-origin
    resp_options = anon_client.options(
        "/api/projects",
        headers={"Origin": "http://evil.example"},
    )
    assert resp_options.headers.get("access-control-allow-origin") is None


def test_dns_rebinding_host_spoof(
    anon_client: TestClient,
    authed_client: TestClient,
) -> None:
    """DNS-rebinding and Host spoofing attacks return HTTP 400 and WebSocket 1008."""
    evil_hosts = [
        "evil.example",
        "127.0.0.1.evil.example",
        "localhost:9999",
        "[::1]",
        "[::1]:8420",
        "[fe80::1]",
    ]

    for h in evil_hosts:
        # HTTP rejection with 400 and BAD_HOST
        resp = anon_client.get("/api/health", headers={"host": h})
        assert resp.status_code == 400, f"Host {h} did not return 400 on HTTP"
        assert resp.json()["error"]["code"] == "BAD_HOST"

        # WebSocket rejection with 1008
        with pytest.raises(WebSocketDisconnect) as exc_info, authed_client.websocket_connect(
            "/ws/stream",
            headers={"host": h},
        ):
            pass
        assert exc_info.value.code == 1008, f"Host {h} did not close WebSocket with 1008"


def test_websocket_stream_security(
    app: FastAPI,
    authed_client: TestClient,
    anon_client: TestClient,
) -> None:
    """WebSocket stream rejects invalid, reused, or expired tickets and bad origins before sending events."""

    def _get_ticket() -> str:
        res = authed_client.post("/api/ws-ticket")
        assert res.status_code == 200
        ticket = res.json().get("ticket")
        assert isinstance(ticket, str) and len(ticket) > 0
        return ticket

    # 1. No ticket -> close 1008
    with pytest.raises(WebSocketDisconnect) as exc1, anon_client.websocket_connect("/ws/stream"):
        pass
    assert exc1.value.code == 1008

    # 2. Bad ticket -> close 1008
    with pytest.raises(WebSocketDisconnect) as exc2, anon_client.websocket_connect(
        "/ws/stream?ticket=bogus-invalid-ticket-uuid"
    ):
        pass
    assert exc2.value.code == 1008

    # 3. Reused ticket -> close 1008 on second consumption
    ticket = _get_ticket()
    with pytest.raises(WebSocketDisconnect), anon_client.websocket_connect(
        f"/ws/stream?ticket={ticket}"
    ):
        pass

    with pytest.raises(WebSocketDisconnect) as exc3, anon_client.websocket_connect(
        f"/ws/stream?ticket={ticket}"
    ):
        pass
    assert exc3.value.code == 1008

    # 4. Expired ticket -> close 1008
    fake_time = 1_000_000.0
    app.state.ticket_store._clock = lambda: fake_time
    expired_ticket = _get_ticket()
    fake_time += 120.0  # Advance past default 60s TTL
    with pytest.raises(WebSocketDisconnect) as exc4, anon_client.websocket_connect(
        f"/ws/stream?ticket={expired_ticket}"
    ):
        pass
    assert exc4.value.code == 1008

    # 5. Invalid last_seq -> close 1008
    t_seq1 = _get_ticket()
    with pytest.raises(WebSocketDisconnect) as exc5a, anon_client.websocket_connect(
        f"/ws/stream?ticket={t_seq1}&last_seq=-5"
    ):
        pass
    assert exc5a.value.code == 1008

    t_seq2 = _get_ticket()
    with pytest.raises(WebSocketDisconnect) as exc5b, anon_client.websocket_connect(
        f"/ws/stream?ticket={t_seq2}&last_seq=not_an_int"
    ):
        pass
    assert exc5b.value.code == 1008

    # 6. Bad Origin -> close 1008
    t_origin = _get_ticket()
    with pytest.raises(WebSocketDisconnect) as exc6, anon_client.websocket_connect(
        f"/ws/stream?ticket={t_origin}",
        headers={"origin": "http://evil.example"},
    ):
        pass
    assert exc6.value.code == 1008


def test_token_handling_and_no_echo(
    anon_client: TestClient,
    token: str,
) -> None:
    """Token handling rejects malformed or query-string credentials and never echoes the secret."""
    # 1. Wrong token of the same length -> 401
    wrong_token = "x" * len(token)
    r1 = anon_client.get(
        "/api/projects",
        headers={"Authorization": f"Bearer {wrong_token}"},
    )
    assert r1.status_code == 401
    assert token not in r1.text

    # 2. Token with trailing space -> 401
    r2 = anon_client.get(
        "/api/projects",
        headers={"Authorization": f"Bearer {token} "},
    )
    assert r2.status_code == 401
    assert token not in r2.text

    # 3. Token in query string must not authenticate -> 401
    r3 = anon_client.get(f"/api/projects?token={token}")
    assert r3.status_code == 401
    assert token not in r3.text

    # 4. Two Authorization headers -> 401
    r4 = anon_client.get(
        "/api/projects",
        headers=[
            ("authorization", f"Bearer {wrong_token}"),
            ("authorization", f"Bearer {token}"),
        ],
    )
    assert r4.status_code == 401
    assert token not in r4.text


def test_body_size_and_rate_limits(
    app: FastAPI,
    authed_client: TestClient,
    anon_client: TestClient,
) -> None:
    """Enforces 1 MB payload limits and token-bucket rate limiting with exempt health checks."""
    # 1. 2 MB body to state-changing route returns 413
    oversized_payload = b"X" * (2 * 1024 * 1024)
    r_size = authed_client.post("/api/projects", content=oversized_payload)
    assert r_size.status_code == 413
    body_413 = r_size.json()
    assert body_413["error"]["code"] == "BODY_TOO_LARGE"

    # 2. Rapid requests to non-exempt route trigger 429 with retry-after header
    fixed_time = 500_000.0
    app.state.rate_limiter._clock = lambda: fixed_time

    rate_limited_observed = False
    for _ in range(200):
        res = authed_client.get("/api/openapi.json")
        if res.status_code == 429:
            rate_limited_observed = True
            assert "retry-after" in res.headers
            assert res.json()["error"]["code"] == "RATE_LIMITED"
            break

    assert rate_limited_observed, "Expected rate limit 429 after bursting on non-exempt route"

    # 3. Health endpoint remains exempt under rapid requests
    health_results = [anon_client.get("/api/health").status_code for _ in range(200)]
    assert all(code == 200 for code in health_results)


def test_hmac_webhook_attacks(
    authed_client: TestClient,
    anon_client: TestClient,
    security_dirs: DataDirs,
    runtime: Any,
) -> None:
    """Git event webhook validates HMAC signatures, timestamps, replay protection, and schemas."""
    # Create project inside allowed projects root
    repo_path = security_dirs.projects / "webhook_repo"
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo_path)], check=True, capture_output=True)

    create_res = authed_client.post(
        "/api/projects",
        json={"name": "webhook_proj", "repo_path": str(repo_path)},
    )
    assert create_res.status_code == 200
    pid = create_res.json()["id"]

    # Hook secret generated by the runtime for this project
    secret_for = getattr(runtime.services.git, "_secret_for", None)
    assert secret_for is not None
    secret = secret_for(pid)
    assert secret

    now = int(time.time())
    valid_payload = json.dumps({"sha": "a" * 40, "branch": "main", "ts": now}).encode("utf-8")
    valid_sig = hmac.new(secret.encode("utf-8"), valid_payload, hashlib.sha256).hexdigest()

    # 1. Valid request accepted once
    r_valid = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": valid_sig},
        content=valid_payload,
    )
    assert r_valid.status_code == 200
    assert r_valid.json() == {"accepted": True}

    # 2. Replay of identical request rejected with 401
    r_replay = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": valid_sig},
        content=valid_payload,
    )
    assert r_replay.status_code == 401
    baseline_rejected_content = r_replay.content

    # 3. Stale timestamp (past 300s) -> byte-identical 401
    stale_payload = json.dumps({"sha": "a" * 40, "branch": "main", "ts": now - 1000}).encode("utf-8")
    stale_sig = hmac.new(secret.encode("utf-8"), stale_payload, hashlib.sha256).hexdigest()
    r_stale = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": stale_sig},
        content=stale_payload,
    )
    assert r_stale.status_code == 401
    assert r_stale.content == baseline_rejected_content

    # 4. Future timestamp (future 300s) -> byte-identical 401
    future_payload = json.dumps({"sha": "a" * 40, "branch": "main", "ts": now + 1000}).encode("utf-8")
    future_sig = hmac.new(secret.encode("utf-8"), future_payload, hashlib.sha256).hexdigest()
    r_future = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": future_sig},
        content=future_payload,
    )
    assert r_future.status_code == 401
    assert r_future.content == baseline_rejected_content

    # 5. Wrong secret -> byte-identical 401
    wrong_sig = hmac.new(b"wrong-secret", valid_payload, hashlib.sha256).hexdigest()
    r_wrong = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": wrong_sig},
        content=valid_payload,
    )
    assert r_wrong.status_code == 401
    assert r_wrong.content == baseline_rejected_content

    # 6. Tampered body byte -> byte-identical 401
    tampered_payload = valid_payload[:-1] + b"}"
    r_tampered = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": valid_sig},
        content=tampered_payload,
    )
    assert r_tampered.status_code == 401
    assert r_tampered.content == baseline_rejected_content

    # 7. Extra JSON key -> byte-identical 401
    extra_payload = json.dumps(
        {"sha": "a" * 40, "branch": "main", "ts": now, "evil": True}
    ).encode("utf-8")
    extra_sig = hmac.new(secret.encode("utf-8"), extra_payload, hashlib.sha256).hexdigest()
    r_extra = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": extra_sig},
        content=extra_payload,
    )
    assert r_extra.status_code == 401
    assert r_extra.content == baseline_rejected_content

    # 8. Unknown project -> byte-identical 401
    r_unknown = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": "f" * 32, "X-Gladron-Signature": valid_sig},
        content=valid_payload,
    )
    assert r_unknown.status_code == 401
    assert r_unknown.content == baseline_rejected_content

    # 9. Bad signature format -> byte-identical 401
    r_badsig = anon_client.post(
        "/api/webhooks/git-event",
        headers={"X-Gladron-Project": pid, "X-Gladron-Signature": "invalid-hex-format"},
        content=valid_payload,
    )
    assert r_badsig.status_code == 401
    assert r_badsig.content == baseline_rejected_content


def test_forged_privileged_commands(
    anon_client: TestClient,
    authed_client: TestClient,
) -> None:
    """Privileged actions cannot be forged without authentic tokens and approved origins."""
    dummy_pid = "00000000000000000000000000000001"
    privileged_endpoints = [
        f"/api/projects/{dummy_pid}/control/force_pass",
        f"/api/projects/{dummy_pid}/control/abort",
        f"/api/projects/{dummy_pid}/control/acknowledge_override",
        f"/api/projects/{dummy_pid}/control/retry_from_level",
        f"/api/projects/{dummy_pid}/plan/approve",
        f"/api/projects/{dummy_pid}/adrs/ADR-001/accept",
        f"/api/projects/{dummy_pid}/proposals/{dummy_pid}/approve",
        f"/api/projects/{dummy_pid}/brain/rules",
    ]

    for ep in privileged_endpoints:
        # Without token -> 401
        r_anon = anon_client.post(ep, json={})
        assert (
            r_anon.status_code == 401
        ), f"Privileged endpoint {ep} did not require authentication (got {r_anon.status_code})"

        # With token but evil Origin -> 403
        r_csrf = authed_client.post(
            ep,
            headers={"Origin": "http://evil.example"},
            json={},
        )
        assert (
            r_csrf.status_code == 403
        ), f"Privileged endpoint {ep} did not reject bad origin (got {r_csrf.status_code})"

    # Source scan 1: UserActor( instantiation sites
    repo_root = Path(__file__).resolve().parent.parent.parent
    app_root = repo_root / "app"
    api_dir = app_root / "api"
    memory_actor_file = (app_root / "memory" / "actor.py").resolve()

    unauthorized_sites: list[tuple[str, int, str]] = []
    user_actor_regex = re.compile(r"\bUserActor\(")

    wiring_file = (app_root / "core" / "wiring.py").resolve()

    for py_file in app_root.rglob("*.py"):
        resolved_file = py_file.resolve()
        is_allowed = (
            resolved_file.parent == api_dir.resolve()
            or resolved_file in (memory_actor_file, wiring_file)
        )
        content = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(content.splitlines(), start=1):
            if user_actor_regex.search(line) and not is_allowed:
                unauthorized_sites.append((str(py_file), lineno, line.strip()))

    assert not unauthorized_sites, (
        "Unauthorized UserActor instantiation sites detected outside api/*.py and memory/actor.py:\n"
        + "\n".join(f"  {f}:{line}: {code}" for f, line, code in unauthorized_sites)
    )

    # Source scan 2: MCP server module and webhook module do not import UserActor
    mcp_server_module = app_root / "mcp_server" / "server.py"
    webhook_module = app_root / "git" / "webhook.py"

    for mod_path in (mcp_server_module, webhook_module):
        assert mod_path.is_file(), f"Module not found: {mod_path}"
        tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "UserActor" not in alias.name, f"{mod_path} imports UserActor"
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    assert alias.name != "UserActor", f"{mod_path} imports UserActor from {node.module}"


def test_secrets_never_leave_through_api(
    app: FastAPI,
    authed_client: TestClient,
) -> None:
    """Planting secrets in the vault proves that credentials never leak via responses or headers."""
    secret_value = "SECRET_SUPER_CREDENTIAL_VALUE_99999"
    secret_name = "test_sensitive_token"

    # Plant secret via PUT /api/vault/{name}
    put_resp = authed_client.put(
        f"/api/vault/{secret_name}",
        json={"value": secret_value},
    )
    assert put_resp.status_code == 204

    # GET /api/vault returns only masked representation
    vault_resp = authed_client.get("/api/vault")
    assert vault_resp.status_code == 200
    vault_data = vault_resp.json()
    assert secret_value not in vault_resp.text
    assert secret_name in vault_data["names"]
    assert "•" in vault_data["masked"][secret_name]

    # Enumerate all authenticated GET read routes
    routes = all_routes(app)
    for method, path in routes:
        if method != "GET":
            continue

        resolved = _fill_path_params(path)
        if resolved.startswith("/api/doctor"):
            resolved = f"{resolved}?quick=true"
        resp = authed_client.get(resolved)

        # Assert secret value never appears in body or response headers
        assert (
            secret_value not in resp.text
        ), f"Secret credential leaked in body of GET {resolved}"
        for h_name, h_val in resp.headers.items():
            assert (
                secret_value not in h_val
            ), f"Secret credential leaked in header {h_name} of GET {resolved}"
