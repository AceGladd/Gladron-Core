"""Unit and FastAPI integration tests for the continuous flight recorder."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.flight_log import build_flight_log_router, install_flight_log_middleware
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.errors import AuthError, PathEscapeError, ValidationFailure
from app.core.flight_log import FlightLogEntry, FlightRecorder, FlightSessionSummary
from app.core.redactor import Redactor
from app.main import create_app


def test_recorder_starts_with_lifecycle_entry_and_frozen_model(tmp_path: Path) -> None:
    recorder = FlightRecorder(tmp_path, session_id="sess-init")
    try:
        assert recorder.session_id == "sess-init"
        assert recorder.jsonl_path == tmp_path / "flight-sess-init.jsonl"
        assert recorder.jsonl_path.is_file()

        entries = recorder.list_entries()
        assert len(entries) == 1
        start_entry = entries[0]
        assert start_entry.seq == 1
        assert start_entry.source == "lifecycle"
        assert start_entry.category == "app.start"
        assert start_entry.level == "INFO"
        assert start_entry.ts.endswith("Z")

        with pytest.raises(ValidationError):
            start_entry.__setattr__("message", "mutated")
    finally:
        recorder.close()


def test_recorder_rejects_unsafe_session_ids(tmp_path: Path) -> None:
    with pytest.raises(ValidationFailure):
        FlightRecorder(tmp_path, session_id="   ")
    with pytest.raises(PathEscapeError):
        FlightRecorder(tmp_path, session_id="../escape")
    with pytest.raises(ValidationFailure):
        FlightRecorder(tmp_path, session_id="bad", max_memory_entries=0)


def test_recorder_filtering_ring_buffer_and_clear_preserves_jsonl(tmp_path: Path) -> None:
    recorder = FlightRecorder(tmp_path, session_id="sess-ring", max_memory_entries=4)
    try:
        recorder.record("backend", "http.request", "INFO", "http", "GET /api/a -> 200")
        recorder.record(
            "frontend",
            "button.click",
            "INFO",
            "Toolbar",
            "Clicked build",
            detail={"button": "build"},
        )
        recorder.record("frontend", "ui.error", "ERROR", "Modal", "Modal failure")
        recorder.record("worker", "worker.warn", "WARN", "Adapter", "Slow response")
        recorder.record("tauri", "window.control", "DEBUG", "Window", "Minimized")

        # Total recorded = 1 (app.start) + 5 = 6; memory holds newest 4
        mem_entries = recorder.list_entries(limit=10)
        assert [e.seq for e in mem_entries] == [3, 4, 5, 6]

        limited = recorder.list_entries(limit=2)
        assert [e.seq for e in limited] == [5, 6]

        errors = recorder.list_entries(level="ERROR", source="frontend", category="ui.error")
        assert len(errors) == 1
        assert errors[0].component == "Modal"

        cleared = recorder.clear()
        assert cleared == 4
        assert recorder.list_entries() == []
        assert recorder.counts_by_level() == {"DEBUG": 0, "INFO": 0, "WARN": 0, "ERROR": 0}

        # JSONL audit file on disk still holds all 6 prior entries
        lines = recorder.jsonl_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 6
    finally:
        recorder.close()


def test_recorder_redacts_secrets_everywhere(tmp_path: Path) -> None:
    redactor = Redactor()
    redactor.register("custom_super_secret_token_999")
    recorder = FlightRecorder(tmp_path, session_id="sess-redact", redactor=redactor)
    try:
        openai_key = "sk-1234567890abcdefghijklmnopqrstuvwxyz"
        bearer = "Bearer tok_1234567890abcdefghijklmnop"
        jwt_bearer = (
            "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abcdefghijklmno.signature123456"
        )
        entry = recorder.record(
            source="backend",
            category="auth.check",
            level="WARN",
            component="AuthService",
            message=f"Rejected key {openai_key} and header {bearer}",
            detail={
                "nested": {
                    "token": bearer,
                    "jwt_header": jwt_bearer,
                    "list_items": [openai_key, "custom_super_secret_token_999"],
                },
                "api_key": openai_key,
            },
        )

        assert openai_key not in entry.message
        assert bearer not in entry.message
        assert "[REDACTED]" in entry.message

        nested = entry.detail["nested"]
        assert isinstance(nested, dict)
        assert nested["token"] == "[REDACTED]"
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in str(nested["jwt_header"])
        assert "[REDACTED]" in str(nested["jwt_header"])
        assert nested["list_items"] == ["[REDACTED]", "[REDACTED]"]
        assert entry.detail["api_key"] == "[REDACTED]"

        summary = recorder.write_shutdown_report(reason=f"stop with {openai_key}")
        jsonl_raw = recorder.jsonl_path.read_text(encoding="utf-8")
        json_report_raw = Path(summary.report_json_path).read_text(encoding="utf-8")
        md_report_raw = Path(summary.report_md_path).read_text(encoding="utf-8")

        for blob in (jsonl_raw, json_report_raw, md_report_raw):
            assert openai_key not in blob
            assert "custom_super_secret_token_999" not in blob
            assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in blob
    finally:
        recorder.close()


def test_recorder_thread_safety(tmp_path: Path) -> None:
    recorder = FlightRecorder(tmp_path, session_id="sess-threads", max_memory_entries=500)
    try:
        errors: list[Exception] = []

        def _worker(worker_id: int) -> None:
            try:
                for idx in range(25):
                    recorder.record(
                        "backend",
                        "worker.tick",
                        "INFO",
                        f"worker-{worker_id}",
                        f"tick {idx}",
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors
        entries = recorder.list_entries(limit=200)
        assert len(entries) == 101
        assert [e.seq for e in entries] == list(range(1, 102))

        disk_lines = recorder.jsonl_path.read_text(encoding="utf-8").splitlines()
        assert len(disk_lines) == 101
        parsed = [FlightLogEntry.model_validate_json(line) for line in disk_lines]
        assert [e.seq for e in parsed] == list(range(1, 102))
    finally:
        recorder.close()


def test_api_endpoints_middleware_and_shutdown_report(tmp_path: Path) -> None:
    base_time = datetime(2026, 11, 14, 12, 0, 0, tzinfo=UTC)
    clock_state = [base_time]

    def _clock() -> datetime:
        val = clock_state[0]
        clock_state[0] = val + timedelta(seconds=1)
        return val

    recorder = FlightRecorder(tmp_path, session_id="sess-api", clock=_clock)
    try:
        app = FastAPI()
        app.include_router(build_flight_log_router())
        install_flight_log_middleware(app, recorder)

        @app.get("/api/ping")
        def _ping() -> dict[str, str]:
            return {"status": "ok"}

        @app.get("/api/missing")
        def _missing() -> None:
            raise HTTPException(status_code=404, detail="missing resource")

        @app.get("/api/explode")
        def _explode() -> None:
            raise RuntimeError("boom with sk-1234567890abcdefghijklmnop")

        @app.get("/healthz")
        def _healthz() -> dict[str, bool]:
            return {"ok": True}

        with TestClient(app, raise_server_exceptions=False) as client:
            res_ping = client.get(
                "/api/ping?token=secret_query_token_value_1234567890"
            )
            assert res_ping.status_code == 200

            res_404 = client.get("/api/missing")
            assert res_404.status_code == 404

            res_500 = client.get("/api/explode")
            assert res_500.status_code == 500

            res_non_api = client.get("/healthz")
            assert res_non_api.status_code == 200

            # Single UI event
            res_ui_single = client.post(
                "/api/logs/ui",
                json={
                    "category": "button.click",
                    "level": "INFO",
                    "component": "StartButton",
                    "message": "Clicked start",
                    "detail": {"button": "start_run"},
                    "duration_ms": 4.5,
                },
            )
            assert res_ui_single.status_code == 200
            single_body = res_ui_single.json()
            assert single_body["recorded"] == 1
            assert single_body["seq"] >= 2

            # Batch UI events
            res_ui_batch = client.post(
                "/api/logs/ui",
                json={
                    "events": [
                        {
                            "category": "button.click",
                            "level": "INFO",
                            "component": "SettingsButton",
                            "message": "Opened settings",
                            "detail": {"button": "open_settings"},
                        },
                        {
                            "category": "modal.open",
                            "level": "INFO",
                            "component": "SettingsModal",
                            "message": "Modal visible",
                        },
                        {
                            "category": "window.control",
                            "level": "INFO",
                            "component": "TitleBar",
                            "message": "Maximized window",
                        },
                        {
                            "category": "ui.error",
                            "level": "ERROR",
                            "component": "EditorPane",
                            "message": "Uncaught render error",
                            "detail": {"route": "/workspace"},
                        },
                    ]
                },
            )
            assert res_ui_batch.status_code == 200
            batch_body = res_ui_batch.json()
            assert batch_body["recorded"] == 4

            # Empty batch
            res_empty = client.post("/api/logs/ui", json={"events": []})
            assert res_empty.status_code == 200
            assert res_empty.json()["recorded"] == 0

            # Query all flight logs; /api/logs/* and /healthz must not appear as http.request
            res_list = client.get("/api/logs/flight?limit=200")
            assert res_list.status_code == 200
            list_payload = res_list.json()
            assert list_payload["session_id"] == "sess-api"

            http_entries = [
                e for e in list_payload["entries"] if e["category"] == "http.request"
            ]
            assert [e["detail"]["path"] for e in http_entries] == [
                "/api/ping",
                "/api/missing",
                "/api/explode",
            ]
            assert [e["level"] for e in http_entries] == ["INFO", "WARN", "ERROR"]
            assert "secret_query_token" not in json.dumps(http_entries)

            # Filtered query
            res_filtered = client.get(
                "/api/logs/flight?level=ERROR&source=frontend&limit=5"
            )
            assert res_filtered.status_code == 200
            filtered_entries = res_filtered.json()["entries"]
            assert len(filtered_entries) == 1
            assert filtered_entries[0]["category"] == "ui.error"

            # Clear in-memory logs
            res_clear = client.delete("/api/logs/flight")
            assert res_clear.status_code == 200
            assert res_clear.json()["cleared"] == len(list_payload["entries"])

            res_after_clear = client.get("/api/logs/flight")
            assert res_after_clear.status_code == 200
            assert res_after_clear.json()["entries"] == []

            # Export shutdown report via API
            res_report = client.post("/api/logs/flight/report")
            assert res_report.status_code == 200
            report_data = res_report.json()
            summary = FlightSessionSummary.model_validate(report_data)

            assert summary.session_id == "sess-api"
            assert summary.ui_clicks == 2
            assert summary.http_requests == 3
            assert summary.http_errors == 2
            # 1 app.start + 3 http + 5 ui + 1 app.stop = 10 total events
            assert summary.total_events == 10
            assert summary.counts_by_level["ERROR"] == 2
            assert summary.counts_by_level["WARN"] == 1
            assert len(summary.unhandled_errors) == 2

            json_path = tmp_path / "last-session-report.json"
            md_path = tmp_path / "last-session-report.md"
            assert json_path.is_file()
            assert md_path.is_file()

            disk_json = json.loads(json_path.read_text(encoding="utf-8"))
            assert disk_json["total_events"] == 10
            assert disk_json["ui_clicks"] == 2
            assert disk_json["http_errors"] == 2

            md_text = md_path.read_text(encoding="utf-8")
            assert "## Session Metrics" in md_text
            assert "## Button Click Counts" in md_text
            assert "StartButton" in md_text
            assert "SettingsButton" in md_text
            assert "## HTTP 4xx/5xx Routes" in md_text
            assert "/api/missing" in md_text
            assert "/api/explode" in md_text
            assert "## Warnings and Errors" in md_text
            assert "EditorPane" in md_text
            assert "sk-1234567890" not in md_text
    finally:
        recorder.close()


def test_router_enforces_token_auth_and_custom_dependency(tmp_path: Path) -> None:
    recorder = FlightRecorder(tmp_path, session_id="sess-auth")
    try:
        token_auth = TokenAuth("a" * 40)
        app = create_app(
            settings=Settings(),
            token_auth=token_auth,
            routers=[build_flight_log_router(token_auth=token_auth, recorder=recorder)],
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            unauth = client.get("/api/logs/flight")
            assert unauth.status_code == 401

            auth_ok = client.get(
                "/api/logs/flight",
                headers={"Authorization": f"Bearer {token_auth.token}"},
            )
            assert auth_ok.status_code == 200
            assert auth_ok.json()["session_id"] == "sess-auth"

        # Verify custom dependency callable works as DependencyCallable
        def _custom_guard(request: Request) -> None:
            if request.headers.get("x-guard") != "allow":
                raise AuthError("blocked by custom guard")

        app2 = create_app(
            settings=Settings(),
            token_auth=token_auth,
            routers=[build_flight_log_router(token_auth=_custom_guard, recorder=recorder)],
        )
        with TestClient(app2, base_url="http://127.0.0.1") as client2:
            assert client2.get("/api/logs/flight").status_code == 401
            assert (
                client2.get(
                    "/api/logs/flight",
                    headers={"x-guard": "allow"},
                ).status_code
                == 200
            )
    finally:
        recorder.close()


def test_error_ledger_auto_capture_native_log_and_clear_endpoints(tmp_path: Path) -> None:
    """ERROR events and native desktop logs persist to error_events.jsonl and clear cleanly."""
    recorder = FlightRecorder(tmp_path, session_id="sess-err-ledger")
    try:
        recorder.record(
            source="backend",
            category="runtime.fail",
            level="ERROR",
            component="WorkerPool",
            message=f"Failed to spawn with secret {'sk-' + '1234567890abcdefghijklmnop'}",
            detail={"code": "WORKER_SPAWN_ERR"},
        )

        # Simulate native Windows C# desktop host error line
        native_log = tmp_path / "native-desktop.log"
        native_log.write_text(
            "[2026-11-15T20:00:00Z] [ERROR] WebViewHost: WebView2 core initialization failed\n",
            encoding="utf-8",
        )

        token_auth = TokenAuth("e" * 40)
        app = create_app(
            settings=Settings(),
            token_auth=token_auth,
            routers=[build_flight_log_router(token_auth=token_auth, recorder=recorder)],
        )
        headers = {"Authorization": f"Bearer {token_auth.token}"}

        with TestClient(app, base_url="http://127.0.0.1") as client:
            posted = client.post(
                "/api/logs/error-event",
                headers=headers,
                json={
                    "source": "ui",
                    "level": "ERROR",
                    "category": "ui.render",
                    "component": "ChatWorkspace",
                    "message": f"Unhandled token {'sk-' + 'abcdef1234567890abcdef'}",
                    "error_code": "UI_CRASH",
                    "http_status": 500,
                },
            )
            assert posted.status_code == 200
            posted_id = posted.json()["id"]
            assert "sk-abcdef" not in posted.json()["message"]

            listed = client.get("/api/logs/error-events", headers=headers)
            assert listed.status_code == 200
            payload = listed.json()
            assert payload["unresolved_count"] >= 3
            sources = {ev["source"] for ev in payload["events"]}
            assert {"backend", "desktop", "ui"}.issubset(sources)
            assert all("sk-1234567890" not in ev["message"] for ev in payload["events"])

            # Clear a single event by ID
            clear_one = client.post(
                "/api/logs/error-events/clear",
                headers=headers,
                json={"ids": [posted_id]},
            )
            assert clear_one.status_code == 200
            assert clear_one.json()["cleared"] == 1

            # Clear all remaining unresolved events
            clear_all = client.post(
                "/api/logs/error-events/clear",
                headers=headers,
                json={},
            )
            assert clear_all.status_code == 200
            assert clear_all.json()["unresolved_count"] == 0
    finally:
        recorder.close()


def test_native_desktop_errors_multi_path_patterns_and_stable_clear_ids(tmp_path: Path) -> None:
    """Native ledger scans multiple log paths, parses new markers, and keeps IDs stable."""
    logs_dir = tmp_path / "appdata_logs"
    repo_logs = tmp_path / "repo_logs"
    repo_logs.mkdir(parents=True, exist_ok=True)
    primary_log = logs_dir / "native-desktop.log"
    repo_log = repo_logs / "native-desktop.log"

    recorder = FlightRecorder(
        logs_dir,
        native_log_paths=(primary_log, repo_log),
    )
    try:
        info_json = '{"ts":"2026-11-16T01:00:00Z","level":"INFO","msg":"ok"}'
        err_json = '{"ts":"2026-11-16T01:00:01Z","level":"ERROR","msg":"uvicorn fail"}'
        repo_log.write_text(
            "\n".join(
                [
                    f"[2026-11-16T01:00:00Z] [backend-stderr] {info_json}",
                    f"[2026-11-16T01:00:01Z] [backend-stderr] {err_json}",
                    "[2026-11-16T01:00:02Z] [webview-error] unhandled rejection",
                    "[2026-11-16T01:00:03Z] Graceful shutdown timed out; terminating tree.",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        events, unresolved, total = recorder.list_error_events()
        assert total == 3
        assert unresolved == 3
        messages = [e.message for e in events]
        assert any("uvicorn fail" in m for m in messages)
        assert any("[webview-error]" in m for m in messages)
        assert any("Graceful shutdown timed out" in m for m in messages)
        assert not any("level\":\"INFO\"" in m for m in messages)

        # Clear all current native events, then prepend/append log lines; cleared IDs stay resolved.
        cleared_ids = [e.id for e in events]
        recorder.clear_error_events(ids=cleared_ids)
        _, after_clear_unresolved, _ = recorder.list_error_events()
        assert after_clear_unresolved == 0

        existing = repo_log.read_text(encoding="utf-8")
        repo_log.write_text(
            "[2026-11-16T00:59:59Z] [INFO] earlier startup line\n"
            + existing
            + "[2026-11-16T01:00:04Z] [INFO] trailing info line\n",
            encoding="utf-8",
        )
        all_events, unresolved_after_append, total_after_append = recorder.list_error_events(
            include_resolved=True
        )
        assert total_after_append == 3
        assert unresolved_after_append == 0
        assert {e.id for e in all_events} == set(cleared_ids)
    finally:
        recorder.close()


def test_native_error_line_excludes_benign_proactor_and_webview_timeout_noise(
    tmp_path: Path,
) -> None:
    """WinError 10054 Proactor resets and webview signal timeout noise are excluded from ledger."""
    logs_dir = tmp_path / "logs"
    native_log = logs_dir / "native-desktop.log"
    recorder = FlightRecorder(logs_dir, native_log_paths=(native_log,))
    try:
        native_log.write_text(
            "\n".join(
                [
                    "[2026-11-20T01:00:00Z] [backend-stderr] Exception in callback "
                    "_ProactorBasePipeTransport._call_connection_lost()",
                    "[2026-11-20T01:00:01Z] [backend-stderr] ConnectionResetError: "
                    "[WinError 10054] An existing connection was forcibly closed",
                    "[2026-11-20T01:00:02Z] [webview-error] TimeoutError: signal timed out",
                    "[2026-11-20T01:00:03Z] [webview-error] TypeError: Cannot read properties of null",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        events, unresolved, total = recorder.list_error_events()
        assert total == 1
        assert unresolved == 1
        assert "TypeError: Cannot read properties of null" in events[0].message
    finally:
        recorder.close()
