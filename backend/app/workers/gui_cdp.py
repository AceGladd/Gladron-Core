"""Chrome DevTools Protocol (CDP) worker adapter and remote debugging session management."""

from __future__ import annotations

import asyncio
import contextlib
import json
import tomllib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

import httpx

from app.core.errors import ExecError, ValidationFailure
from app.core.types import ProbeResult
from app.llm.prompts import build_gui_nudge
from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerAdapter,
    WorkerPoll,
    WorkerState,
    write_task_file,
)
from app.workers.mcp_file import NudgeChannel


@dataclass(frozen=True, slots=True)
class CdpFacts:
    """Configuration facts describing CDP remote debugging endpoint and UI selectors."""

    endpoint: str
    selector_input: str
    selector_submit: str
    frame_hint: str
    reviewed: bool


def load_cdp_facts(path: Path | None = None) -> CdpFacts:
    """Load CDP endpoint and selector configuration facts from TOML file."""
    target_path = path if path is not None else Path(__file__).parent / "cdp_facts.toml"
    if not target_path.is_file():
        return CdpFacts(
            endpoint="http://127.0.0.1:9222",
            selector_input="",
            selector_submit="",
            frame_hint="",
            reviewed=False,
        )

    with target_path.open("rb") as f:
        data = tomllib.load(f)

    meta = data.get("meta", {})
    reviewed = bool(meta.get("reviewed", False))

    cdp = data.get("cdp", {})
    endpoint = str(cdp.get("endpoint", "http://127.0.0.1:9222"))
    selector_input = str(cdp.get("selector_input", ""))
    selector_submit = str(cdp.get("selector_submit", ""))
    frame_hint = str(cdp.get("frame_hint", ""))

    return CdpFacts(
        endpoint=endpoint,
        selector_input=selector_input,
        selector_submit=selector_submit,
        frame_hint=frame_hint,
        reviewed=reviewed,
    )


class CdpSession(Protocol):
    """Protocol for interacting with a remote Chromium DevTools target page."""

    async def connect(self) -> None: ...

    async def type_and_submit(
        self,
        selector_input: str,
        selector_submit: str,
        text: str,
    ) -> None: ...

    async def close(self) -> None: ...


class PlaywrightCdpSession:
    """Playwright-backed CDP session connecting to Chromium remote debugging endpoint."""

    def __init__(self, endpoint: str) -> None:
        self._endpoint: Final[str] = endpoint
        self._playwright: object = None
        self._browser: object = None
        self._page: object = None

    async def connect(self) -> None:
        """Connect over CDP to the remote debugging port."""
        # UNVERIFIED: live CDP interaction requires Antigravity launched with --remote-debugging-port=9222
        try:
            from playwright.async_api import async_playwright

            pw = await async_playwright().start()
            self._playwright = pw
            browser = await pw.chromium.connect_over_cdp(self._endpoint)
            self._browser = browser
            contexts = browser.contexts
            if contexts and contexts[0].pages:
                self._page = contexts[0].pages[0]
        except Exception as exc:
            raise ExecError(f"Failed to connect to CDP endpoint: {exc}") from exc

    async def type_and_submit(
        self,
        selector_input: str,
        selector_submit: str,
        text: str,
    ) -> None:
        """Inject text into chat input and submit without stealing desktop focus."""
        # UNVERIFIED: CDP Input.insertText avoids stealing window focus
        if self._page is None:
            raise ExecError("No active page found in CDP session")

        try:
            fill_fn = getattr(self._page, "fill", None)
            click_fn = getattr(self._page, "click", None)
            if callable(fill_fn) and callable(click_fn):
                await fill_fn(selector_input, text)
                await click_fn(selector_submit)
        except Exception as exc:
            raise ExecError(f"CDP type and submit failed: {exc}") from exc

    async def close(self) -> None:
        """Clean up and close browser and playwright driver."""
        browser_close = getattr(self._browser, "close", None)
        if callable(browser_close):
            with contextlib.suppress(Exception):
                await browser_close()

        pw_stop = getattr(self._playwright, "stop", None)
        if callable(pw_stop):
            with contextlib.suppress(Exception):
                await pw_stop()


def _default_http_fetch(url: str) -> tuple[int, str]:
    """Fetch URL over HTTP using standard httpx client."""
    try:
        resp = httpx.get(url, timeout=5.0)
        return resp.status_code, resp.text
    except Exception as exc:
        return 0, str(exc)


class CdpAdapter(WorkerAdapter, NudgeChannel):
    """Worker adapter delivering prompts via Chrome DevTools Protocol remote debugging."""

    name: Final[str] = "gui_cdp"

    def __init__(
        self,
        *,
        facts: CdpFacts,
        session_factory: Callable[[], CdpSession] | None = None,
        fetch: Callable[[str], tuple[int, str]] | None = None,
    ) -> None:
        self._facts: Final[CdpFacts] = facts
        self._session_factory: Final[Callable[[], CdpSession]] = (
            session_factory
            if session_factory is not None
            else (lambda: PlaywrightCdpSession(facts.endpoint))
        )
        self._fetch: Final[Callable[[str], tuple[int, str]]] = (
            fetch if fetch is not None else _default_http_fetch
        )

    def available(self) -> bool:
        """Report availability based on whether required selectors are configured."""
        return bool(self._facts.selector_input and self._facts.selector_submit)

    def probe(self) -> ProbeResult:
        """Probe CDP endpoint readiness and verify required selectors are configured."""
        url = f"{self._facts.endpoint.rstrip('/')}/json/version"
        status_code, body = self._fetch(url)
        if status_code != 200:
            return ProbeResult(
                name=self.name,
                ok=False,
                detail=f"UNVERIFIED: CDP endpoint returned status {status_code}",
            )

        browser_ver = "unknown"
        with contextlib.suppress(Exception):
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                browser_ver = str(parsed.get("Browser", "unknown"))

        if not self._facts.selector_input or not self._facts.selector_submit:
            return ProbeResult(
                name=self.name,
                ok=False,
                detail="UNVERIFIED: CDP selectors not configured in cdp_facts.toml",
                version=browser_ver,
            )

        return ProbeResult(
            name=self.name,
            ok=True,
            detail="CDP endpoint and selectors ready",
            version=browser_ver,
        )

    async def nudge(self, task: TaskPackage, text: str) -> None:
        """Deliver nudge text via CDP session without stealing desktop focus."""
        if len(text) > 500:
            raise ValidationFailure(f"text length {len(text)} exceeds 500 characters")

        has_ctrl = any(
            (ord(c) < 32 and c not in ("\n", "\t")) or ord(c) == 127
            for c in text
        )
        if has_ctrl:
            raise ValidationFailure("text contains control characters")

        if not self._facts.selector_input or not self._facts.selector_submit:
            raise ValidationFailure("CDP selectors not configured")

        session = self._session_factory()
        await session.connect()
        try:
            await session.type_and_submit(
                self._facts.selector_input,
                self._facts.selector_submit,
                text,
            )
        finally:
            await session.close()

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        """Write task prompt file and deliver notification nudge via CDP."""
        await asyncio.to_thread(write_task_file, task)

        try:
            rel_prompt = task.prompt_path.relative_to(task.cwd).as_posix()
        except ValueError:
            rel_prompt = str(task.prompt_path)

        nudge_text = build_gui_nudge(rel_prompt)
        await self.nudge(task, nudge_text)

        handle_id = f"cdp_{uuid.uuid4().hex[:12]}"
        return DispatchHandle(
            handle_id=handle_id,
            adapter=self.name,
            started_at=datetime.now(UTC),
            pid=None,
            extra={
                "mode": "file+cdp",
                "cwd": str(task.cwd),
                "handoff": str(task.handoff_path),
            },
        )

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        """Poll for handoff file presence indicating task completion."""
        handoff_str = handle.extra.get("handoff")
        if not handoff_str:
            return WorkerPoll(
                state=WorkerState.UNKNOWN,
                failure_class=None,
                detail="missing handoff path in handle",
                exit_code=None,
                output_tail="",
            )

        handoff_path = Path(handoff_str)
        is_file = await asyncio.to_thread(handoff_path.is_file)
        if is_file:
            return WorkerPoll(
                state=WorkerState.FINISHED,
                failure_class=None,
                detail="handoff file detected",
                exit_code=0,
                output_tail="",
            )

        return WorkerPoll(
            state=WorkerState.RUNNING,
            failure_class=None,
            detail="waiting for handoff file or commit signal",
            exit_code=None,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        """Write CANCEL marker file into .gladron/ for task abort."""
        cwd_str = handle.extra.get("cwd")
        if cwd_str:
            def _write_cancel() -> None:
                cancel_file = Path(cwd_str) / ".gladron" / "CANCEL"
                cancel_file.parent.mkdir(parents=True, exist_ok=True)
                cancel_file.write_text("CANCELLED\n", encoding="utf-8")

            await asyncio.to_thread(_write_cancel)
