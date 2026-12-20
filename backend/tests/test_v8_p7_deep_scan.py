"""Tests for V8-P7 Exhaustive 5-Tier Deep Scan Engine, AST Wiring Auditor, and Doctor API."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from app.api.doctor import build_doctor_router
from app.core.auth import TokenAuth
from app.doctor.checks_wiring import (
    scan_backend_wiring,
    scan_frontend_backend_routes,
)
from app.doctor.deep_scan import (
    DEEP_SCAN_LATEST_FILE,
    DeepScanItemResult,
    DeepScanManager,
    DeepScanRunView,
    generate_fix_prompt_markdown,
)
from app.doctor.engine import DoctorReport


def test_checks_wiring_detects_unwired_module_and_passes_when_wired(tmp_path: Path) -> None:
    app_dir = tmp_path / "backend" / "app"
    app_dir.mkdir(parents=True)
    (app_dir / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "main.py").write_text(
        "from app.wired_mod import helper\n\ndef run() -> int:\n    return helper()\n",
        encoding="utf-8",
    )
    (app_dir / "wired_mod.py").write_text(
        "def helper() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (app_dir / "orphan_mod.py").write_text(
        "def unused_fn() -> int:\n    return 0\n",
        encoding="utf-8",
    )

    audit1 = scan_backend_wiring(tmp_path)
    assert not audit1.ok
    assert any(i.source_file == "backend/app/orphan_mod.py" for i in audit1.issues)

    # Now wire orphan_mod into main.py
    (app_dir / "main.py").write_text(
        "from app.wired_mod import helper\n"
        "from app.orphan_mod import unused_fn\n\n"
        "def run() -> int:\n    return helper() + unused_fn()\n",
        encoding="utf-8",
    )
    audit2 = scan_backend_wiring(tmp_path)
    assert audit2.ok
    assert audit2.issues == []


def test_checks_wiring_detects_dead_frontend_route_and_passes_when_registered(
    tmp_path: Path,
) -> None:
    endpoints_path = tmp_path / "frontend" / "src" / "api" / "endpoints.ts"
    endpoints_path.parent.mkdir(parents=True)
    endpoints_path.write_text(
        'export const api = {\n'
        '  a: () => request("GET", "/api/health"),\n'
        '  b: () => request("POST", "/api/nonexistent/ghost"),\n'
        '};\n',
        encoding="utf-8",
    )

    app = FastAPI()

    @app.get("/api/health")
    def _health() -> dict[str, str]:
        return {"status": "ok"}

    res1 = scan_frontend_backend_routes(tmp_path, app)
    assert not res1.ok
    assert any("/api/nonexistent/ghost" in i.symbol_name for i in res1.issues)

    @app.post("/api/nonexistent/ghost")
    def _ghost() -> dict[str, bool]:
        return {"ok": True}

    res2 = scan_frontend_backend_routes(tmp_path, app)
    assert res2.ok
    assert res2.issues == []


def test_generate_fix_prompt_markdown_contains_only_fail_and_warn() -> None:
    items = [
        DeepScanItemResult(
            id="t1.pass",
            tier="T1_WIRING",
            category="wiring",
            title="Passing Check",
            status="PASS",
            input_summary="in_ok",
            output_summary="out_ok",
        ),
        DeepScanItemResult(
            id="t2.fail",
            tier="T2_SUBSYSTEMS",
            category="brain",
            title="Broken Brain Probe",
            status="FAIL",
            input_summary="query ADR-42",
            output_summary="0 hits",
            error_detail="AssertionError: expected hit",
            source_file="backend/app/memory/passage_retriever.py",
            fix_hint="Check FTS5 index build.",
        ),
        DeepScanItemResult(
            id="t3.warn",
            tier="T3_LIBRARIES_TOOLS",
            category="binary",
            title="Optional Binary Missing",
            status="WARN",
            input_summary="rtk --version",
            output_summary="not found",
            source_file="backend/app/doctor/deep_scan.py",
            fix_hint="Install rtk or ignore.",
        ),
    ]
    md = generate_fix_prompt_markdown(items)
    assert "Broken Brain Probe" in md
    assert "Optional Binary Missing" in md
    assert "Passing Check" not in md
    assert "backend/app/memory/passage_retriever.py" in md
    assert "AssertionError: expected hit" in md


def test_deep_scan_manager_live_models_and_persistence(tmp_path: Path) -> None:
    progress_events: list[DeepScanRunView] = []

    def _mock_prober(model_id: str) -> tuple[int, str, list[dict[str, object]]]:
        if model_id == "model-a":
            return (0, "GLADRON_OK", [])
        return (1, "Error: QUOTA_EXHAUSTED for model-b", [])

    async def _run() -> DeepScanRunView:
        mgr = DeepScanManager(
            repo_root=tmp_path,
            data_dir=tmp_path / "data",
            on_progress=lambda view: progress_events.append(view),
            live_model_prober=_mock_prober,
            model_catalog_fn=lambda: ["model-a", "model-b"],
        )
        started = mgr.start_scan(
            include_live_models=True,
            tiers=["T5_LIVE_MODELS"],
        )
        task = mgr._tasks[started.scan_id]
        await task
        final = mgr.get_scan(started.scan_id)
        assert final is not None
        return final

    final = asyncio.run(_run())
    assert final.status == "completed"
    assert len(progress_events) >= 2
    assert (tmp_path / "data" / DEEP_SCAN_LATEST_FILE).is_file()

    by_id = {r.id: r for r in final.results}
    assert by_id["t5.model.model-a"].status == "PASS"
    assert "GLADRON_OK" in by_id["t5.model.model-a"].output_summary
    assert by_id["t5.model.model-b"].status == "FAIL"
    assert by_id["t5.model.model-b"].error_detail is not None
    assert "QUOTA_EXHAUSTED" in by_id["t5.model.model-b"].error_detail
    assert "model-b" in final.fix_prompt_markdown
    assert "model-a" not in final.fix_prompt_markdown


def test_deep_scan_rest_api_start_poll_latest_and_cancel(tmp_path: Path) -> None:
    token = "test-doctor-token-" + "x" * 32
    auth = TokenAuth(token)

    def _fake_doctor(_quick: bool, _groups: Any) -> DoctorReport:
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        return DoctorReport(results=(), started_at=now, finished_at=now)

    def _slow_prober(model_id: str) -> tuple[int, str, list[dict[str, object]]]:
        import time

        time.sleep(0.05)
        return (0, "GLADRON_OK", [])

    mgr = DeepScanManager(
        repo_root=tmp_path,
        data_dir=tmp_path / "data",
        live_model_prober=_slow_prober,
        model_catalog_fn=lambda: [f"m-{i}" for i in range(12)],
    )
    app = FastAPI()
    app.include_router(
        build_doctor_router(
            token_auth=auth,
            run_doctor=_fake_doctor,
            deep_scan_manager=mgr,
        )
    )
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        # Initially latest is null
        latest_r = client.get("/api/doctor/deep-scan/latest", headers=headers)
        assert latest_r.status_code == 200
        assert latest_r.json() is None

        # Start T5 scan (HTTP 202)
        start_r = client.post(
            "/api/doctor/deep-scan/start",
            headers=headers,
            json={"include_live_models": True, "tiers": ["T5_LIVE_MODELS"]},
        )
        assert start_r.status_code == 202
        scan_id = start_r.json()["scan_id"]
        assert scan_id.startswith("ds_")

        # Poll scan
        poll_r = client.get(f"/api/doctor/deep-scan/{scan_id}", headers=headers)
        assert poll_r.status_code == 200
        assert poll_r.json()["scan_id"] == scan_id

        # Cancel mid-scan cleanly
        cancel_r = client.post(f"/api/doctor/deep-scan/{scan_id}/cancel", headers=headers)
        assert cancel_r.status_code == 200
        assert cancel_r.json()["scan_id"] == scan_id

        # Unknown scan returns 404
        missing_r = client.get("/api/doctor/deep-scan/ds_unknown", headers=headers)
        assert missing_r.status_code == 404


def test_checks_wiring_unwraps_included_routers_and_encoded_template_paths(
    tmp_path: Path,
) -> None:
    endpoints_path = tmp_path / "frontend" / "src" / "api" / "endpoints.ts"
    endpoints_path.parent.mkdir(parents=True)
    endpoints_path.write_text(
        "export const api = {\n"
        '  init: () => request("POST", "/api/builder/init"),\n'
        '  item: (pid: string, mid: string) => request(\n'
        '    "GET",\n'
        '    `/api/projects/${encodeURIComponent(pid)}/modules/${encodeURIComponent(mid)}/diff`,\n'
        "  ),\n"
        '  ghost: (pid: string) => request("POST", `/api/projects/${encodeURIComponent(pid)}/missing`),\n'
        "};\n",
        encoding="utf-8",
    )

    builder_router = APIRouter(prefix="/api/builder")

    @builder_router.post("/init")
    def _init() -> dict[str, bool]:
        return {"ok": True}

    projects_router = APIRouter(prefix="/api/projects")

    @projects_router.get("/{pid}/modules/{mid}/diff")
    def _diff(pid: str, mid: str) -> dict[str, str]:
        return {"pid": pid, "mid": mid}

    app = FastAPI()
    app.include_router(builder_router)
    app.include_router(projects_router)

    res1 = scan_frontend_backend_routes(tmp_path, app)
    assert not res1.ok
    assert res1.modules_scanned == 3
    assert [i.symbol_name for i in res1.issues] == ["/api/projects/{param}/missing"]

    @projects_router.post("/{pid}/missing")
    def _missing(pid: str) -> dict[str, str]:
        return {"pid": pid}

    res2 = scan_frontend_backend_routes(tmp_path, app)
    assert res2.ok
    assert res2.modules_scanned == 3
    assert res2.issues == []


def test_t3_optional_binaries_skip_when_absent_and_pass_when_resolved(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    import sys

    from app.doctor import deep_scan

    def _fake_resolve(bin_name: str, _repo_root: Path) -> list[str] | None:
        if bin_name == "graphify":
            return [sys.executable, "-c", "print('graphify 0.9.90')"]
        if bin_name == "bandit":
            return [sys.executable, "-c", "import sys; print('broken'); sys.exit(2)"]
        return None

    monkeypatch.setattr(deep_scan, "_resolve_binary_version_cmd", _fake_resolve)

    probes = dict(deep_scan._build_t3_probes(tmp_path))
    graphify_res = probes["Binary Tool: graphify (optional)"]()
    rtk_res = probes["Binary Tool: rtk (optional)"]()
    pyright_res = probes["Binary Tool: pyright-langserver (optional)"]()
    bandit_res = probes["Binary Tool: bandit (optional)"]()

    assert graphify_res.status == "PASS"
    assert "graphify 0.9.90" in graphify_res.output_summary
    assert rtk_res.status == "SKIPPED"
    assert "output_proxy" in rtk_res.output_summary
    assert pyright_res.status == "SKIPPED"
    assert "tree-sitter" in pyright_res.output_summary
    assert bandit_res.status == "WARN"
    assert bandit_res.error_detail is not None and "exited 2" in bandit_res.error_detail


def test_deep_scan_t2_subsystems_all_16_probes_pass() -> None:
    from app.doctor import deep_scan

    repo_root = Path(__file__).resolve().parents[2]
    results = deep_scan._run_t2_subsystems(repo_root)
    assert len(results) == 16
    failures = [
        f"{r.id}: {r.status} | {r.output_summary} | {r.error_detail}"
        for r in results
        if r.status != "PASS"
    ]
    assert failures == [], f"T2 subsystem probes failed: {failures}"
