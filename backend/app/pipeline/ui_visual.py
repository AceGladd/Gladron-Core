"""UI visual verification tools, snapshot models, and Playwright driver."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol
from urllib.parse import urlparse

from app.core.enums import GateId, Severity
from app.core.types import Finding, make_fingerprint
from app.pipeline.png_decode import decode_png, non_background_ratio

__all__ = [
    "BrowserDriver",
    "PageSnapshot",
    "PlaywrightDriver",
    "UiExpectation",
    "evaluate_snapshot",
]

_JS_DOM_ANALYSIS: Final[str] = """
(selectors) => {
    const all = Array.from(document.querySelectorAll('*'));
    let visibleCount = 0;
    for (const el of all) {
        const r = el.getBoundingClientRect();
        const s = window.getComputedStyle(el);
        const isShown = s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
        if (r.width > 0 && r.height > 0 && isShown) {
            visibleCount++;
        }
    }

    const docElem = document.documentElement;
    const body = document.body;
    const scrollW = Math.max(docElem ? docElem.scrollWidth : 0, body ? body.scrollWidth : 0);
    const clientW = Math.max(docElem ? docElem.clientWidth : 0, body ? body.clientWidth : 0);
    const hOverflow = scrollW > (clientW + 1);

    const blocked = [];
    for (const sel of selectors) {
        try {
            const target = document.querySelector(sel);
            if (!target) {
                blocked.push(sel);
                continue;
            }
            const r = target.getBoundingClientRect();
            if (r.width === 0 || r.height === 0) {
                blocked.push(sel);
                continue;
            }
            const cx = r.left + r.width / 2;
            const cy = r.top + r.height / 2;
            const hit = document.elementFromPoint(cx, cy);
            if (!hit) {
                blocked.push(sel);
                continue;
            }
            const isDescendant = target.contains(hit);
            const isAncestor = hit.contains(target);
            if (!isDescendant && !isAncestor) {
                blocked.push(sel);
            }
        } catch (e) {
            blocked.push(sel);
        }
    }

    const text = (document.body ? (document.body.innerText || document.body.textContent || "") : "").trim();
    return {
        visibleElements: visibleCount,
        horizontalOverflow: hOverflow,
        blocked: blocked,
        bodyTextLength: text.length,
    };
}
"""


@dataclass(frozen=True, slots=True)
class PageSnapshot:
    """Captured browser state and screenshot for visual evaluation."""

    url: str
    status: int | None
    console_errors: tuple[str, ...]
    page_errors: tuple[str, ...]
    failed_requests: tuple[str, ...]
    unexpected_hosts: tuple[str, ...]
    body_text_length: int
    visible_element_count: int
    horizontal_overflow: bool
    screenshot_png: bytes
    blocked_targets: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UiExpectation:
    """Expectation suite for UI accessibility and visual health."""

    selectors: tuple[str, ...]
    viewports: tuple[tuple[int, int], ...] = ((1280, 800), (390, 844))
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")


class BrowserDriver(Protocol):
    """Protocol for browser drivers capturing page snapshots."""

    async def snapshot(
        self,
        url: str,
        expectation: UiExpectation,
        viewport: tuple[int, int],
    ) -> PageSnapshot:
        """Capture page metrics and screenshot under specified viewport."""
        ...

    async def close(self) -> None:
        """Close driver and clean up browser resources."""
        ...


def evaluate_snapshot(
    snapshot: PageSnapshot,
    expectation: UiExpectation,
    *,
    min_text_chars: int = 20,
    min_visible_elements: int = 5,
    min_non_background: float = 0.01,
) -> list[Finding]:
    """Evaluate a PageSnapshot against Gate G7 visual health criteria."""
    findings: list[Finding] = []

    # Determine viewport info and non-background ratio from screenshot if possible
    vp_str = ""
    nb_ratio = 1.0
    if snapshot.screenshot_png:
        try:
            img = decode_png(snapshot.screenshot_png)
            vp_str = f" ({img.width}x{img.height})"
            nb_ratio = non_background_ratio(img)
        except Exception as exc:
            _ = exc
            nb_ratio = 0.0

    # 1. Console & Page Errors (HIGH per distinct message, max 10)
    all_errors: list[str] = list(snapshot.console_errors) + list(snapshot.page_errors)
    distinct_errors: list[str] = list(dict.fromkeys(all_errors))[:10]
    for err in distinct_errors:
        msg = f"Console error: {err}{vp_str}"
        findings.append(
            Finding(
                gate=GateId.G7,
                rule_id="G7_CONSOLE_ERROR",
                severity=Severity.HIGH,
                file=snapshot.url,
                line=None,
                message=msg,
                evidence=err,
                fingerprint=make_fingerprint(GateId.G7, "G7_CONSOLE_ERROR", snapshot.url, msg),
            )
        )

    # 2. Failed Requests to allowed hosts (MEDIUM)
    for req in snapshot.failed_requests:
        msg = f"Failed request to {req}{vp_str}"
        findings.append(
            Finding(
                gate=GateId.G7,
                rule_id="G7_REQUEST_FAILED",
                severity=Severity.MEDIUM,
                file=snapshot.url,
                line=None,
                message=msg,
                evidence=req,
                fingerprint=make_fingerprint(GateId.G7, "G7_REQUEST_FAILED", snapshot.url, msg),
            )
        )

    # 3. Requests to unexpected hosts (HIGH)
    for host in snapshot.unexpected_hosts:
        msg = f"Request to unexpected host {host}{vp_str}"
        findings.append(
            Finding(
                gate=GateId.G7,
                rule_id="G7_UNEXPECTED_HOST",
                severity=Severity.HIGH,
                file=snapshot.url,
                line=None,
                message=msg,
                evidence=host,
                fingerprint=make_fingerprint(GateId.G7, "G7_UNEXPECTED_HOST", snapshot.url, msg),
            )
        )

    # 4. HTTP Status not 2xx (HIGH)
    if snapshot.status is None or not (200 <= snapshot.status <= 299):
        msg = f"HTTP status {snapshot.status}{vp_str}"
        findings.append(
            Finding(
                gate=GateId.G7,
                rule_id="G7_HTTP_STATUS",
                severity=Severity.HIGH,
                file=snapshot.url,
                line=None,
                message=msg,
                evidence=f"status={snapshot.status}",
                fingerprint=make_fingerprint(GateId.G7, "G7_HTTP_STATUS", snapshot.url, msg),
            )
        )

    # 5. Blank Screen (HIGH)
    is_dom_blank = (
        snapshot.body_text_length < min_text_chars
        and snapshot.visible_element_count < min_visible_elements
    )
    is_visual_blank = nb_ratio < min_non_background
    if is_dom_blank or is_visual_blank:
        msg = f"Blank screen detected{vp_str}"
        evidence = (
            f"text_len={snapshot.body_text_length}, "
            f"visible_elements={snapshot.visible_element_count}, "
            f"non_background_ratio={nb_ratio:.4f}"
        )
        findings.append(
            Finding(
                gate=GateId.G7,
                rule_id="G7_BLANK_SCREEN",
                severity=Severity.HIGH,
                file=snapshot.url,
                line=None,
                message=msg,
                evidence=evidence,
                fingerprint=make_fingerprint(GateId.G7, "G7_BLANK_SCREEN", snapshot.url, msg),
            )
        )

    # 6. Blocked Targets (HIGH per blocked selector)
    for sel in snapshot.blocked_targets:
        msg = f"an overlay covers {sel}{vp_str}"
        findings.append(
            Finding(
                gate=GateId.G7,
                rule_id="G7_TARGET_BLOCKED",
                severity=Severity.HIGH,
                file=snapshot.url,
                line=None,
                message=msg,
                evidence=f"selector={sel}",
                fingerprint=make_fingerprint(GateId.G7, "G7_TARGET_BLOCKED", snapshot.url, msg),
            )
        )

    # 7. Horizontal Overflow (MEDIUM)
    if snapshot.horizontal_overflow:
        msg = f"Horizontal overflow detected{vp_str}"
        findings.append(
            Finding(
                gate=GateId.G7,
                rule_id="G7_OVERFLOW",
                severity=Severity.MEDIUM,
                file=snapshot.url,
                line=None,
                message=msg,
                evidence="horizontal_overflow=True",
                fingerprint=make_fingerprint(GateId.G7, "G7_OVERFLOW", snapshot.url, msg),
            )
        )

    return findings


class PlaywrightDriver:
    """Headless Chromium browser driver backed by Playwright."""

    def __init__(self, *, browsers_path: Path | None = None) -> None:
        self.browsers_path = browsers_path
        self._playwright: Any | None = None
        self._browser: Any | None = None
        self._closed: bool = False

    async def _ensure_browser(self) -> Any:
        if self._browser is None:
            if self.browsers_path is not None:
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(self.browsers_path)
            from playwright.async_api import async_playwright

            pw = await async_playwright().start()
            self._playwright = pw
            self._browser = await pw.chromium.launch(headless=True)
        return self._browser

    async def snapshot(
        self,
        url: str,
        expectation: UiExpectation,
        viewport: tuple[int, int],
    ) -> PageSnapshot:
        """Capture PageSnapshot using headless Chromium."""
        browser = await self._ensure_browser()
        context = await browser.new_context(
            viewport={"width": viewport[0], "height": viewport[1]}
        )
        page = await context.new_page()

        console_errors: list[str] = []
        page_errors: list[str] = []
        failed_requests: list[str] = []
        unexpected_hosts: set[str] = set()
        allowed_hosts_set = set(expectation.allowed_hosts)

        async def _route_handler(route: Any) -> None:
            req_url = route.request.url
            host = urlparse(req_url).hostname or ""
            if not host or host in allowed_hosts_set:
                await route.continue_()
            else:
                unexpected_hosts.add(host)
                await route.abort()

        await page.route("**/*", _route_handler)

        def _on_console(msg: Any) -> None:
            if msg.type == "error":
                console_errors.append(msg.text)

        def _on_page_error(err: Any) -> None:
            page_errors.append(str(err))

        def _on_request_failed(request: Any) -> None:
            host = urlparse(request.url).hostname or ""
            if host in allowed_hosts_set:
                failed_requests.append(request.url)

        page.on("console", _on_console)
        page.on("pageerror", _on_page_error)
        page.on("requestfailed", _on_request_failed)

        try:
            response = await page.goto(url, wait_until="networkidle", timeout=20000)
            status = response.status if response is not None else None

            eval_res: dict[str, Any] = await page.evaluate(
                _JS_DOM_ANALYSIS, list(expectation.selectors)
            )

            screenshot_bytes = await page.screenshot(type="png", full_page=False)

            return PageSnapshot(
                url=url,
                status=status,
                console_errors=tuple(console_errors),
                page_errors=tuple(page_errors),
                failed_requests=tuple(failed_requests),
                unexpected_hosts=tuple(sorted(unexpected_hosts)),
                body_text_length=int(eval_res.get("bodyTextLength", 0)),
                visible_element_count=int(eval_res.get("visibleElements", 0)),
                horizontal_overflow=bool(eval_res.get("horizontalOverflow", False)),
                screenshot_png=screenshot_bytes,
                blocked_targets=tuple(eval_res.get("blocked", [])),
            )
        finally:
            await context.close()

    async def close(self) -> None:
        """Close browser resources idempotently."""
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception as exc:
                _ = exc
            self._browser = None

        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception as exc:
                _ = exc
            self._playwright = None

        self._closed = True
