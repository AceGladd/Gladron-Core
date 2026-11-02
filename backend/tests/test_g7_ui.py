"""Tests for verification pipeline Gate G7 UI visual and accessibility gate."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from app.core.config import PolicyConfig, Settings
from app.core.enums import GateStatus, ModuleKind, Severity
from app.core.errors import AuthError, ExecError
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo
from app.llm.plan import ModuleView
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import GateContext
from app.pipeline.gates.g7_ui import (
    BaselineStore,
    UiGate,
    UiServer,
)
from app.pipeline.png_decode import Image, encode_png
from app.pipeline.stack import StackInfo
from app.pipeline.ui_visual import PageSnapshot, UiExpectation
from app.techintel.tech_lock import TechLock

# ---------------------------------------------------------------------------
# Test Helpers & Mock Classes
# ---------------------------------------------------------------------------


def _init_repo(path: Path) -> GitRepo:
    """Initialize a git repo for gate testing."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    return repo


def _make_sample_image(width: int, height: int, *, color: tuple[int, int, int] = (255, 255, 255)) -> Image:
    """Generate a test image with dominant border color and a distinct center."""
    pixels = bytearray([color[0], color[1], color[2]] * (width * height))
    # Make center pixels black so it has non-background content
    if width >= 4 and height >= 4:
        for y in range(height // 4, 3 * height // 4):
            for x in range(width // 4, 3 * width // 4):
                idx = (y * width + x) * 3
                pixels[idx : idx + 3] = b"\x00\x00\x00"
    return Image(width=width, height=height, channels=3, pixels=bytes(pixels))


def _make_context(
    worktree: Path,
    repo: GitRepo,
    *,
    risk_tags: Sequence[str] = ("frontend",),
    runner: Any | None = None,
) -> GateContext:
    if runner is None:
        def runner(cmd: Sequence[str], **kw: Any) -> ExecResult:
            return ExecResult(tuple(cmd), 0, "build success", "", False, False, 0.05)

    stack = StackInfo(
        kind="node",
        python=None,
        node=Path("node"),
        npm=("npm",),
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )

    mod = ModuleView(
        id="mod_ui",
        order_index=1,
        title="UI Module",
        kind=ModuleKind.FEATURE,
        description="Frontend component module",
        acceptance_criteria=("Component renders accurately",),
        allowed_paths=("**/*",),
        allowed_dependencies=(),
        risk_tags=tuple(risk_tags),
    )

    return GateContext(
        project_id="proj-g7-test",
        module=mod,
        attempt=1,
        worktree=worktree,
        base_ref="HEAD",
        head_sha="HEAD",
        settings=Settings(allowed_project_roots=[str(worktree)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=TechLock(
            schema_=1,
            generated_at="2026-01-01T00:00:00Z",
            policy_sha256="0" * 64,
            components=[],
        ),
        stack=stack,
        run=runner,
        progress=lambda msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )


class FakeDriver:
    """Mock implementation of BrowserDriver for testing UiGate."""

    def __init__(
        self,
        *,
        snapshot_override: PageSnapshot | None = None,
        exc_on_snapshot: Exception | None = None,
    ) -> None:
        self.snapshot_override = snapshot_override
        self.exc_on_snapshot = exc_on_snapshot
        self.closed: bool = False
        self.recorded_viewports: list[tuple[int, int]] = []

    async def snapshot(
        self,
        url: str,
        expectation: UiExpectation,
        viewport: tuple[int, int],
    ) -> PageSnapshot:
        self.recorded_viewports.append(viewport)
        if self.exc_on_snapshot is not None:
            raise self.exc_on_snapshot
        if self.snapshot_override is not None:
            return self.snapshot_override

        img = _make_sample_image(viewport[0], viewport[1])
        return PageSnapshot(
            url=url,
            status=200,
            console_errors=(),
            page_errors=(),
            failed_requests=(),
            unexpected_hosts=(),
            body_text_length=150,
            visible_element_count=10,
            horizontal_overflow=False,
            screenshot_png=encode_png(img),
            blocked_targets=(),
        )

    async def close(self) -> None:
        self.closed = True


class FakeServer:
    """Mock implementation of UiServer for testing UiGate."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:3000",
        exc_on_start: Exception | None = None,
    ) -> None:
        self.base_url = base_url
        self.exc_on_start = exc_on_start
        self.started: bool = False
        self.stopped: bool = False

    async def start(self) -> str:
        if self.exc_on_start is not None:
            raise self.exc_on_start
        self.started = True
        return self.base_url

    async def stop(self) -> None:
        self.stopped = True


class FakeProcess:
    """Mock ManagedProcess for testing UiServer."""

    def __init__(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        exit_code: int | None = None,
        stderr_tail: str = "",
    ) -> None:
        self.args = tuple(args)
        self.cwd = cwd
        self.exit_code = exit_code
        self._stderr = stderr_tail
        self.started: bool = False
        self.terminated: bool = False

    def start(self) -> int:
        self.started = True
        return 9999

    def poll(self) -> int | None:
        return self.exit_code

    def stderr_tail(self) -> str:
        return self._stderr

    def stdout_tail(self) -> str:
        return ""

    def terminate(self) -> None:
        self.terminated = True


# ---------------------------------------------------------------------------
# 1. BaselineStore Tests
# ---------------------------------------------------------------------------


def test_baseline_store_approve_requires_user_actor_and_promotes(tmp_path: Path) -> None:
    """BaselineStore saves candidates without overwriting baselines and requires UserActor to approve."""
    brain = BrainStore(tmp_path / "brain")
    store = BaselineStore(brain)
    vp = (1280, 800)
    mod_order = 1

    img = _make_sample_image(1280, 800)
    cand_path = store.save_candidate(mod_order, vp, img)
    assert cand_path == "ui-baselines/mod-1/1280x800.candidate.png"

    # Baseline does NOT exist yet; save_candidate never creates the approved baseline
    assert not store.has_baseline(mod_order, vp)
    assert store.load(mod_order, vp) is None

    # Approval without UserActor must raise AuthError
    with pytest.raises(AuthError):
        store.approve(mod_order, actor=cast(UserActor, "invalid-actor"))

    # Approval with authenticated UserActor promotes candidate to baseline
    actor = UserActor(name="operator", channel="api")
    promoted = store.approve(mod_order, actor=actor)
    assert promoted == ["ui-baselines/mod-1/1280x800.png"]

    # Now baseline exists and can be loaded
    assert store.has_baseline(mod_order, vp)
    loaded = store.load(mod_order, vp)
    assert loaded is not None
    assert loaded.width == 1280
    assert loaded.height == 800
    assert loaded.pixels == img.pixels

    # Candidate file has been cleaned up
    assert not brain.exists(cand_path)


# ---------------------------------------------------------------------------
# 2. UiGate: Healthy Snapshots & Missing Baseline
# ---------------------------------------------------------------------------


def test_gate_healthy_snapshot_missing_baseline(tmp_path: Path) -> None:
    """Healthy snapshot with no baseline saves candidate and yields PASSED (MEDIUM non-blocking)."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    driver = FakeDriver()
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=("#app",), viewports=((1280, 800),)),
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.PASSED
    assert len(outcome.findings) == 1
    f = outcome.findings[0]
    assert f.rule_id == "G7_BASELINE_MISSING"
    assert f.severity == Severity.MEDIUM
    assert brain.exists("ui-baselines/mod-1/1280x800.candidate.png")
    assert server.started is True
    assert server.stopped is True
    assert driver.closed is True
    assert "1280x800" in outcome.data


def test_gate_approved_baseline_identical(tmp_path: Path) -> None:
    """Approved baseline identical to snapshot produces PASSED with 0 findings."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    vp = (1280, 800)

    # Pre-populate and approve identical baseline
    img = _make_sample_image(1280, 800)
    baselines.save_candidate(1, vp, img)
    baselines.approve(1, actor=UserActor(name="tester", channel="api"))

    driver = FakeDriver()
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=("#app",), viewports=(vp,)),
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.PASSED
    assert len(outcome.findings) == 0


# ---------------------------------------------------------------------------
# 3. UiGate: Visual Regression & Dimension Mismatch
# ---------------------------------------------------------------------------


def test_gate_visual_regression_beyond_threshold(tmp_path: Path) -> None:
    """Screenshot deviating beyond diff_threshold emits G7_VISUAL_REGRESSION and FAILED status."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    vp = (1280, 800)

    # Pre-populate baseline with white background
    base_img = _make_sample_image(1280, 800, color=(255, 255, 255))
    baselines.save_candidate(1, vp, base_img)
    baselines.approve(1, actor=UserActor(name="tester", channel="api"))

    # Snapshot with completely different color (black background -> diff ~ 1.0)
    changed_img = _make_sample_image(1280, 800, color=(0, 0, 0))
    snap = PageSnapshot(
        url="http://127.0.0.1:3000",
        status=200,
        console_errors=(),
        page_errors=(),
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=200,
        visible_element_count=15,
        horizontal_overflow=False,
        screenshot_png=encode_png(changed_img),
        blocked_targets=(),
    )

    driver = FakeDriver(snapshot_override=snap)
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=("#app",), viewports=(vp,)),
        diff_threshold=0.02,
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G7_VISUAL_REGRESSION" and f.severity == Severity.HIGH for f in outcome.findings)
    assert brain.exists("ui-baselines/mod-1/1280x800.candidate.png")


def test_gate_dimension_mismatch(tmp_path: Path) -> None:
    """Mismatch between baseline dimensions and snapshot dimensions triggers G7_VISUAL_REGRESSION."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    vp = (1280, 800)

    # Baseline is 1280x800
    base_img = _make_sample_image(1280, 800)
    baselines.save_candidate(1, vp, base_img)
    baselines.approve(1, actor=UserActor(name="tester", channel="api"))

    # Snapshot is unexpectedly 1024x768
    changed_img = _make_sample_image(1024, 768)
    snap = PageSnapshot(
        url="http://127.0.0.1:3000",
        status=200,
        console_errors=(),
        page_errors=(),
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=200,
        visible_element_count=15,
        horizontal_overflow=False,
        screenshot_png=encode_png(changed_img),
        blocked_targets=(),
    )

    driver = FakeDriver(snapshot_override=snap)
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=(), viewports=(vp,)),
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.FAILED
    dim_finding = next(f for f in outcome.findings if f.rule_id == "G7_VISUAL_REGRESSION")
    assert "viewport dimensions changed" in dim_finding.message


# ---------------------------------------------------------------------------
# 4. UiGate: Blank Screen, Console Error, and Overlay
# ---------------------------------------------------------------------------


def test_gate_blank_screen_console_error_overlay(tmp_path: Path) -> None:
    """Snapshot with overlay blocking element, console errors, or blank screen fails Gate G7."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)

    bad_snap = PageSnapshot(
        url="http://127.0.0.1:3000",
        status=200,
        console_errors=("Uncaught TypeError: cannot read property of undefined",),
        page_errors=(),
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=5,  # blank DOM text
        visible_element_count=1,
        horizontal_overflow=False,
        screenshot_png=encode_png(_make_sample_image(1280, 800)),
        blocked_targets=("#checkout-btn",),
    )

    driver = FakeDriver(snapshot_override=bad_snap)
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=("#checkout-btn",), viewports=((1280, 800),)),
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.FAILED
    rule_ids = {f.rule_id for f in outcome.findings}
    assert "G7_CONSOLE_ERROR" in rule_ids
    assert "G7_BLANK_SCREEN" in rule_ids
    assert "G7_TARGET_BLOCKED" in rule_ids


# ---------------------------------------------------------------------------
# 5. UiGate: Modes (off, auto with/without tag, on)
# ---------------------------------------------------------------------------


def test_gate_mode_off_and_auto_skips(tmp_path: Path) -> None:
    """Gate G7 skips as ADVISORY under mode off or mode auto when not tagged frontend."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    driver = FakeDriver()
    server = FakeServer()

    # 1. Mode off
    gate_off = UiGate(
        mode="off",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=()),
    )
    ctx_front = _make_context(worktree, repo, risk_tags=("frontend",))
    outcome_off = gate_off.run(ctx_front)
    assert outcome_off.status == GateStatus.ADVISORY
    assert server.started is False

    # 2. Mode auto without "frontend" risk tag
    gate_auto = UiGate(
        mode="auto",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=()),
    )
    ctx_backend = _make_context(worktree, repo, risk_tags=("logic",))
    outcome_auto = gate_auto.run(ctx_backend)
    assert outcome_auto.status == GateStatus.ADVISORY
    assert server.started is False

    # 3. Mode auto with "frontend" risk tag runs gate
    outcome_auto_front = gate_auto.run(ctx_front)
    assert outcome_auto_front.status == GateStatus.PASSED
    assert server.started is True


# ---------------------------------------------------------------------------
# 6. Degradation & Failure Handling
# ---------------------------------------------------------------------------


def test_gate_no_package_json_degraded(tmp_path: Path) -> None:
    """Missing package.json in worktree yields SKIPPED_DEGRADED status."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "README.md").write_text("plain repo", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    driver = FakeDriver()
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=()),
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.SKIPPED_DEGRADED
    assert "package.json" in str(outcome.degraded_reason)


def test_gate_browser_missing_degraded(tmp_path: Path) -> None:
    """Driver raising ExecError with browser/playwright yields SKIPPED_DEGRADED with install hint."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    driver = FakeDriver(exc_on_snapshot=ExecError("browser binary missing on host system"))
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=()),
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.SKIPPED_DEGRADED
    assert "Playwright browser not installed" in str(outcome.degraded_reason)
    assert server.stopped is True
    assert driver.closed is True


def test_gate_server_start_failure(tmp_path: Path) -> None:
    """Server failing to start produces FAILED outcome with G7_SERVER_FAILED finding."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    driver = FakeDriver()
    server = FakeServer(exc_on_start=ExecError("Failed to compile assets"))

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=()),
    )

    ctx = _make_context(worktree, repo)
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G7_SERVER_FAILED" and f.severity == Severity.HIGH for f in outcome.findings)
    assert driver.closed is True
    assert server.stopped is True


def test_gate_driver_and_server_always_closed_on_unexpected_exception(tmp_path: Path) -> None:
    """Driver and server are guaranteed to be closed even on unexpected unhandled exceptions."""
    worktree = tmp_path / "worktree"
    repo = _init_repo(worktree)
    (worktree / "package.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    brain = BrainStore(tmp_path / "brain")
    baselines = BaselineStore(brain)
    driver = FakeDriver(exc_on_snapshot=RuntimeError("Unexpected unhandled CDP fault"))
    server = FakeServer()

    gate = UiGate(
        mode="on",
        driver_factory=lambda: driver,
        server_factory=lambda _: cast(UiServer, server),
        baselines=baselines,
        expectation_for=lambda _: UiExpectation(selectors=()),
    )

    ctx = _make_context(worktree, repo)
    with pytest.raises(RuntimeError, match="CDP fault"):
        gate.run(ctx)

    assert server.stopped is True
    assert driver.closed is True


# ---------------------------------------------------------------------------
# 7. UiServer Lifecycle & Readiness Polling Tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_ui_server_lifecycle(tmp_path: Path) -> None:
    """UiServer runs build command, substitutes port in serve command, and handles timeout."""
    worktree = tmp_path / "app"
    worktree.mkdir()

    build_ran = False

    def fake_runner(cmd: Sequence[str], **kwargs: Any) -> ExecResult:
        nonlocal build_ran
        build_ran = True
        return ExecResult(tuple(cmd), 0, "build ok", "", False, False, 0.01)

    created_proc: FakeProcess | None = None

    def fake_process_factory(cmd: Sequence[str], cwd: Path) -> FakeProcess:
        nonlocal created_proc
        created_proc = FakeProcess(cmd, cwd=cwd, exit_code=None, stderr_tail="server output")
        return created_proc

    server = UiServer(
        worktree=worktree,
        runner=fake_runner,
        process_factory=fake_process_factory,
        port=8765,
        build_cmd=("npm", "run", "build"),
        serve_cmd=("npm", "run", "preview", "--", "--host", "127.0.0.1", "--port", "<port>"),
        poll_timeout_s=0.1,  # Short timeout for testing failure
    )

    # Readiness polling will timeout because no real HTTP listener is on port 8765
    with pytest.raises(ExecError, match="UI server failed to become ready"):
        await server.start()

    assert build_ran is True
    assert created_proc is not None
    assert created_proc.started is True
    assert "127.0.0.1" in created_proc.args
    assert "8765" in created_proc.args
    assert created_proc.terminated is True

    # Stopping again must be idempotent
    await server.stop()
    assert server._proc is None
