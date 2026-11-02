"""Verification pipeline gate G7: UI visual and accessibility verification gate."""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

import httpx

from app.core.enums import GateId, GateStatus, Severity
from app.core.errors import ExecError
from app.core.types import Finding, make_fingerprint
from app.llm.plan import ModuleView
from app.memory.actor import UserActor, require_user
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import Gate, GateContext, Runner, run_coro_sync
from app.pipeline.png_decode import (
    Image,
    decode_png,
    encode_png,
    non_background_ratio,
    pixel_diff_ratio,
)
from app.pipeline.report import GateOutcome
from app.pipeline.ui_visual import (
    BrowserDriver,
    UiExpectation,
    evaluate_snapshot,
)
from app.workers.process import ManagedProcess

__all__ = [
    "BaselineStore",
    "UiGate",
    "UiServer",
]

DEFAULT_BUILD_CMD: Final[tuple[str, ...]] = ("npm", "run", "build")
DEFAULT_SERVE_CMD: Final[tuple[str, ...]] = (
    "npm",
    "run",
    "preview",
    "--",
    "--host",
    "127.0.0.1",
    "--port",
    "<port>",
    "--strictPort",
)


class BaselineStore:
    """Manages reference UI visual baselines and unapproved candidate screenshots in the Brain."""

    def __init__(self, brain: BrainStore) -> None:
        self.brain = brain

    def path_for(self, module_order: int, viewport: tuple[int, int]) -> str:
        """Return relative Brain path for approved baseline PNG."""
        return f"ui-baselines/mod-{module_order}/{viewport[0]}x{viewport[1]}.png"

    def candidate_path_for(self, module_order: int, viewport: tuple[int, int]) -> str:
        """Return relative Brain path for candidate screenshot PNG."""
        return f"ui-baselines/mod-{module_order}/{viewport[0]}x{viewport[1]}.candidate.png"

    def has_baseline(self, module_order: int, viewport: tuple[int, int]) -> bool:
        """Check if an approved baseline exists in the Brain for the given viewport."""
        return self.brain.exists(self.path_for(module_order, viewport))

    def load(self, module_order: int, viewport: tuple[int, int]) -> Image | None:
        """Load approved baseline Image from the Brain, or None if missing."""
        path = self.path_for(module_order, viewport)
        if not self.brain.exists(path):
            return None
        data = self.brain.read_bytes(path)
        return decode_png(data)

    def save_candidate(
        self,
        module_order: int,
        viewport: tuple[int, int],
        image: Image | bytes,
    ) -> str:
        """Save a new unapproved candidate screenshot in the Brain (never overwrites baseline)."""
        data = encode_png(image) if isinstance(image, Image) else image
        path = self.candidate_path_for(module_order, viewport)
        self.brain.write_bytes(path, data)
        return path

    def approve(self, module_order: int, *, actor: UserActor) -> list[str]:
        """Promote all candidate screenshots to approved baselines. Requires an authenticated UserActor."""
        require_user(actor)
        dir_rel = f"ui-baselines/mod-{module_order}"
        candidates = self.brain.list_files(dir_rel, suffix=".candidate.png")
        promoted: list[str] = []

        for cand in sorted(candidates):
            baseline_path = cand.replace(".candidate.png", ".png")
            data = self.brain.read_bytes(cand)
            self.brain.write_bytes(baseline_path, data)
            self.brain.delete(cand)
            promoted.append(baseline_path)

        return promoted


class UiServer:
    """Manages the UI build and preview web server lifecycle in the test worktree."""

    def __init__(
        self,
        worktree: Path,
        *,
        runner: Runner,
        process_factory: Callable[..., Any] = ManagedProcess,
        port: int | None = None,
        build_cmd: Sequence[str] = DEFAULT_BUILD_CMD,
        serve_cmd: Sequence[str] = DEFAULT_SERVE_CMD,
        poll_timeout_s: float = 20.0,
    ) -> None:
        self.worktree = worktree
        self.runner = runner
        self.process_factory = process_factory
        self.port = port
        self.build_cmd = tuple(build_cmd)
        self.serve_cmd = tuple(serve_cmd)
        self.poll_timeout_s = max(0.1, poll_timeout_s)

        self._proc: Any | None = None
        self._port: int | None = None

    async def start(self) -> str:
        """Build frontend assets, launch preview server, poll until ready, and return base URL."""
        # 1. Run build command with 180 s timeout
        if self.build_cmd:
            res = self.runner(list(self.build_cmd), cwd=self.worktree, timeout_s=180.0)
            code = (
                res.returncode
                if getattr(res, "returncode", None) is not None
                else getattr(res, "exit_code", 1)
            )
            if code != 0 or res.timed_out:
                output = (res.stdout + "\n" + res.stderr).strip()[-1000:]
                raise ExecError(f"UI build command failed (exit code {code}): {output}")

        # 2. Select free port if None
        if self.port is None:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                self._port = s.getsockname()[1]
        else:
            self._port = self.port

        # 3. Substitute <port> and start preview server process
        cmd_args = [arg.replace("<port>", str(self._port)) for arg in self.serve_cmd]
        self._proc = self.process_factory(cmd_args, cwd=self.worktree)
        self._proc.start()

        # 4. Poll readiness up to poll_timeout_s
        deadline = time.monotonic() + self.poll_timeout_s
        ready = False
        url = f"http://127.0.0.1:{self._port}/"

        async with httpx.AsyncClient(timeout=1.0) as client:
            while time.monotonic() < deadline:
                if self._proc is not None and self._proc.poll() is not None:
                    tail = self._proc.stderr_tail() or self._proc.stdout_tail() or ""
                    raise ExecError(f"UI server process terminated prematurely: {tail}")
                try:
                    resp = await client.get(url)
                    if resp.status_code < 500:
                        ready = True
                        break
                except (httpx.ConnectError, httpx.TimeoutException, OSError) as exc:
                    _ = exc
                await asyncio.sleep(0.05)

        if not ready:
            tail = self._proc.stderr_tail() or self._proc.stdout_tail() if self._proc else ""
            await self.stop()
            raise ExecError(f"UI server failed to become ready within {self.poll_timeout_s}s: {tail}")

        return f"http://127.0.0.1:{self._port}"

    async def stop(self) -> None:
        """Terminate server process tree idempotently."""
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception as exc:
                _ = exc
            self._proc = None


class UiGate(Gate):
    """Gate G7: UI visual regression, accessibility, and console error verification."""

    id: GateId = GateId.G7
    required: bool = True

    def __init__(
        self,
        *,
        mode: Literal["off", "auto", "on"],
        driver_factory: Callable[[], BrowserDriver],
        server_factory: Callable[[GateContext], UiServer],
        baselines: BaselineStore,
        expectation_for: Callable[[ModuleView], UiExpectation],
        diff_threshold: float = 0.02,
    ) -> None:
        self.mode = mode
        self.driver_factory = driver_factory
        self.server_factory = server_factory
        self.baselines = baselines
        self.expectation_for = expectation_for
        self.diff_threshold = diff_threshold

    def run(self, ctx: GateContext) -> GateOutcome:
        """Execute Gate G7 visual verification synchronously wrapping async driver tasks."""
        start_time = time.perf_counter()

        # 1. Mode evaluation
        if self.mode == "off":
            return GateOutcome(
                gate=GateId.G7,
                status=GateStatus.ADVISORY,
                findings=(),
                duration_ms=0,
                output_excerpt="",
                degraded_reason=None,
                data=MappingProxyType({"reason": "skipped: mode off"}),
            )

        if self.mode == "auto" and "frontend" not in ctx.module.risk_tags:
            return GateOutcome(
                gate=GateId.G7,
                status=GateStatus.ADVISORY,
                findings=(),
                duration_ms=0,
                output_excerpt="",
                degraded_reason=None,
                data=MappingProxyType({"reason": "skipped: not tagged frontend in auto mode"}),
            )

        # 2. Check for package.json
        if not (ctx.worktree / "package.json").is_file():
            return GateOutcome.skipped(GateId.G7, "no package.json found in worktree")

        # 3. Create driver and server
        try:
            driver = self.driver_factory()
        except Exception as exc:
            if "browser" in str(exc).lower() or "playwright" in str(exc).lower():
                return GateOutcome.skipped(
                    GateId.G7,
                    "Playwright browser not installed. Run 'npx playwright install chromium'",
                )
            raise

        server = self.server_factory(ctx)

        async def _run_async() -> GateOutcome:
            findings: list[Finding] = []
            viewport_stats: dict[str, object] = {}
            browser_missing = False
            browser_missing_reason = ""

            try:
                # Start web server
                try:
                    base_url = await server.start()
                except Exception as exc:
                    err_msg = f"UI server failed to start: {exc}"
                    findings.append(
                        Finding(
                            gate=GateId.G7,
                            rule_id="G7_SERVER_FAILED",
                            severity=Severity.HIGH,
                            file="package.json",
                            line=None,
                            message=err_msg,
                            evidence=str(exc)[:400],
                            fingerprint=make_fingerprint(
                                GateId.G7, "G7_SERVER_FAILED", "package.json", err_msg
                            ),
                        )
                    )
                    duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
                    return GateOutcome(
                        gate=GateId.G7,
                        status=GateStatus.FAILED,
                        findings=tuple(findings),
                        duration_ms=duration_ms,
                        output_excerpt=err_msg,
                        degraded_reason=None,
                        data=MappingProxyType({"error": str(exc)}),
                    )

                expectation = self.expectation_for(ctx.module)

                # Iterate through viewports
                for vp in expectation.viewports:
                    try:
                        snapshot = await driver.snapshot(base_url, expectation, vp)
                    except Exception as exc:
                        if "browser" in str(exc).lower() or "playwright" in str(exc).lower():
                            browser_missing = True
                            browser_missing_reason = str(exc)
                            break
                        raise

                    # Evaluate snapshot
                    vp_findings = evaluate_snapshot(snapshot, expectation)
                    findings.extend(vp_findings)

                    # Baseline comparison
                    img: Image | None = None
                    if snapshot.screenshot_png:
                        try:
                            img = decode_png(snapshot.screenshot_png)
                        except Exception as exc:
                            _ = exc

                    nb_ratio = non_background_ratio(img) if img is not None else 0.0
                    diff_val: float | None = None

                    has_base = self.baselines.has_baseline(ctx.module.order_index, vp)
                    if has_base and img is not None:
                        base_img = self.baselines.load(ctx.module.order_index, vp)
                        if base_img is not None:
                            if base_img.width != img.width or base_img.height != img.height:
                                msg = (
                                    f"viewport dimensions changed ({base_img.width}x{base_img.height} "
                                    f"vs {img.width}x{img.height}) ({vp[0]}x{vp[1]})"
                                )
                                findings.append(
                                    Finding(
                                        gate=GateId.G7,
                                        rule_id="G7_VISUAL_REGRESSION",
                                        severity=Severity.HIGH,
                                        file=snapshot.url,
                                        line=None,
                                        message=msg,
                                        evidence=(
                                            f"expected {base_img.width}x{base_img.height}, "
                                            f"got {img.width}x{img.height}"
                                        ),
                                        fingerprint=make_fingerprint(
                                            GateId.G7, "G7_VISUAL_REGRESSION", snapshot.url, msg
                                        ),
                                    )
                                )
                                self.baselines.save_candidate(ctx.module.order_index, vp, img)
                            else:
                                diff = pixel_diff_ratio(base_img, img)
                                diff_val = diff
                                if diff > self.diff_threshold:
                                    msg = (
                                        f"visual regression exceeds threshold: {diff:.4f} > "
                                        f"{self.diff_threshold} ({vp[0]}x{vp[1]})"
                                    )
                                    findings.append(
                                        Finding(
                                            gate=GateId.G7,
                                            rule_id="G7_VISUAL_REGRESSION",
                                            severity=Severity.HIGH,
                                            file=snapshot.url,
                                            line=None,
                                            message=msg,
                                            evidence=f"diff={diff:.4f}",
                                            fingerprint=make_fingerprint(
                                                GateId.G7, "G7_VISUAL_REGRESSION", snapshot.url, msg
                                            ),
                                        )
                                    )
                                    self.baselines.save_candidate(ctx.module.order_index, vp, img)
                    else:
                        if img is not None:
                            self.baselines.save_candidate(ctx.module.order_index, vp, img)
                        msg = f"baseline missing for viewport {vp[0]}x{vp[1]} (candidate saved)"
                        findings.append(
                            Finding(
                                gate=GateId.G7,
                                rule_id="G7_BASELINE_MISSING",
                                severity=Severity.MEDIUM,
                                file=snapshot.url,
                                line=None,
                                message=msg,
                                evidence=f"viewport={vp[0]}x{vp[1]}",
                                fingerprint=make_fingerprint(
                                    GateId.G7, "G7_BASELINE_MISSING", snapshot.url, msg
                                ),
                            )
                        )

                    vp_key = f"{vp[0]}x{vp[1]}"
                    viewport_stats[vp_key] = {
                        "non_background_ratio": nb_ratio,
                        "diff": diff_val,
                        "console_errors_count": (
                            len(snapshot.console_errors) + len(snapshot.page_errors)
                        ),
                    }

            finally:
                await server.stop()
                await driver.close()

            if browser_missing:
                return GateOutcome.skipped(
                    GateId.G7,
                    "Playwright browser not installed. Run 'npx playwright install chromium': "
                    f"{browser_missing_reason}",
                )

            # Determine status: FAILED if blocking HIGH findings exist, else PASSED
            has_blocking = any(f.severity in (Severity.HIGH, Severity.CRITICAL) for f in findings)
            status = GateStatus.FAILED if has_blocking else GateStatus.PASSED

            duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
            out_data: dict[str, object] = dict(viewport_stats)
            out_data["viewports"] = viewport_stats

            return GateOutcome(
                gate=GateId.G7,
                status=status,
                findings=tuple(findings),
                duration_ms=duration_ms,
                output_excerpt="",
                degraded_reason=None,
                data=MappingProxyType(out_data),
            )

        return run_coro_sync(_run_async())
