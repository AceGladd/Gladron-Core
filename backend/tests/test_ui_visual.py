"""Tests for pure-Python PNG decoder, visual metrics, and UI visual verification."""

from __future__ import annotations

import struct
import threading
import zlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import Final

import pytest

from app.core.enums import Severity
from app.core.errors import ValidationFailure
from app.pipeline.png_decode import (
    PNG_SIGNATURE,
    Image,
    decode_png,
    encode_png,
    non_background_ratio,
    pixel_diff_ratio,
)
from app.pipeline.ui_visual import (
    BrowserDriver,
    PageSnapshot,
    PlaywrightDriver,
    UiExpectation,
    evaluate_snapshot,
)

# ---------------------------------------------------------------------------
# Test Helpers: Synthetic Images & Custom Filter PNG Encoder
# ---------------------------------------------------------------------------


def _paeth_predictor(a: int, b: int, c: int) -> int:
    """Paeth predictor algorithm for reference filter encoder."""
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _encode_png_with_filter(image: Image, filter_type: int) -> bytes:
    """Encode an Image into PNG bytes using a specific scanline filter type."""
    color_type = 2 if image.channels == 3 else 6
    ihdr = struct.pack(">IIBBBBB", image.width, image.height, 8, color_type, 0, 0, 0)

    row_bytes = image.width * image.channels
    raw_scanlines = bytearray()
    prev_row = bytearray(row_bytes)

    for y in range(image.height):
        orig_row = image.pixels[y * row_bytes : (y + 1) * row_bytes]
        filtered = bytearray(row_bytes)

        if filter_type == 0:  # None
            filtered[:] = orig_row

        elif filter_type == 1:  # Sub
            for i in range(row_bytes):
                left = orig_row[i - image.channels] if i >= image.channels else 0
                filtered[i] = (orig_row[i] - left) & 0xFF

        elif filter_type == 2:  # Up
            for i in range(row_bytes):
                above = prev_row[i]
                filtered[i] = (orig_row[i] - above) & 0xFF

        elif filter_type == 3:  # Average
            for i in range(row_bytes):
                left = orig_row[i - image.channels] if i >= image.channels else 0
                above = prev_row[i]
                filtered[i] = (orig_row[i] - ((left + above) >> 1)) & 0xFF

        elif filter_type == 4:  # Paeth
            for i in range(row_bytes):
                left = orig_row[i - image.channels] if i >= image.channels else 0
                above = prev_row[i]
                above_left = prev_row[i - image.channels] if i >= image.channels else 0
                pred = _paeth_predictor(left, above, above_left)
                filtered[i] = (orig_row[i] - pred) & 0xFF

        raw_scanlines.append(filter_type)
        raw_scanlines.extend(filtered)
        prev_row = bytearray(orig_row)

    compressed = zlib.compress(bytes(raw_scanlines))

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    return b"".join(
        [
            PNG_SIGNATURE,
            _chunk(b"IHDR", ihdr),
            _chunk(b"IDAT", compressed),
            _chunk(b"IEND", b""),
        ]
    )


def _make_gradient_image(width: int, height: int, channels: int) -> Image:
    """Generate a deterministic gradient Image for testing filters and channels."""
    pixels = bytearray(width * height * channels)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * channels
            pixels[idx] = (x * 17 + y * 7) & 0xFF
            pixels[idx + 1] = (x * 5 + y * 23) & 0xFF
            pixels[idx + 2] = (x * 11 + y * 13) & 0xFF
            if channels == 4:
                pixels[idx + 3] = 255
    return Image(width=width, height=height, channels=channels, pixels=bytes(pixels))


# ---------------------------------------------------------------------------
# 1. Synthetic PNG Round Trips with All Filter Types (RGB & RGBA)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("channels", [3, 4])
@pytest.mark.parametrize("filter_type", [0, 1, 2, 3, 4])
def test_png_roundtrip_all_filters(channels: int, filter_type: int) -> None:
    """All 5 PNG filter types (None, Sub, Up, Average, Paeth) round trip identically."""
    original = _make_gradient_image(width=12, height=8, channels=channels)
    png_data = _encode_png_with_filter(original, filter_type)
    decoded = decode_png(png_data)

    assert decoded.width == original.width
    assert decoded.height == original.height
    assert decoded.channels == original.channels
    assert decoded.pixels == original.pixels


def test_baseline_encode_png_roundtrip() -> None:
    """Baseline encode_png helper encodes valid PNGs decodable by decode_png."""
    original = _make_gradient_image(width=10, height=10, channels=3)
    encoded = encode_png(original)
    decoded = decode_png(encoded)
    assert decoded == original


# ---------------------------------------------------------------------------
# 2. PNG Decoder Rejection & Validation
# ---------------------------------------------------------------------------


def test_decode_png_invalid_signature() -> None:
    """Invalid 8-byte PNG signature is rejected."""
    bad_data = b"NOT_PNG_HEADER"
    with pytest.raises(ValidationFailure, match="invalid PNG signature"):
        decode_png(bad_data)


def test_decode_png_corrupt_crc() -> None:
    """Corrupted chunk CRC is detected and rejected."""
    image = _make_gradient_image(4, 4, 3)
    valid_png = bytearray(encode_png(image))
    # Flip a byte in the IHDR CRC (bytes 29-32)
    valid_png[30] ^= 0xFF
    with pytest.raises(ValidationFailure, match="corrupt PNG CRC"):
        decode_png(bytes(valid_png))


def test_decode_png_truncated_data() -> None:
    """Truncated PNG stream raises ValidationFailure."""
    image = _make_gradient_image(4, 4, 3)
    valid_png = encode_png(image)
    for cut in [4, 12, 20, len(valid_png) - 5]:
        with pytest.raises(ValidationFailure):
            decode_png(valid_png[:cut])


def test_decode_png_interlaced_rejected() -> None:
    """Interlaced PNGs (interlace method != 0) are rejected."""
    ihdr_interlaced = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 1)  # interlace = 1
    crc = zlib.crc32(b"IHDR" + ihdr_interlaced) & 0xFFFFFFFF
    png = (
        PNG_SIGNATURE
        + struct.pack(">I", len(ihdr_interlaced))
        + b"IHDR"
        + ihdr_interlaced
        + struct.pack(">I", crc)
    )
    with pytest.raises(ValidationFailure, match="unsupported PNG: interlacing not supported"):
        decode_png(png)


def test_decode_png_oversize_rejected() -> None:
    """PNGs with decompressed size > 64 MiB are rejected."""
    # 5000 x 5000 x 3 = 75 MB > 64 MB
    ihdr_oversize = struct.pack(">IIBBBBB", 5000, 5000, 8, 2, 0, 0, 0)
    crc_ihdr = zlib.crc32(b"IHDR" + ihdr_oversize) & 0xFFFFFFFF
    compressed = zlib.compress(b"dummy")
    crc_idat = zlib.crc32(b"IDAT" + compressed) & 0xFFFFFFFF
    crc_iend = zlib.crc32(b"IEND") & 0xFFFFFFFF
    png = (
        PNG_SIGNATURE
        + struct.pack(">I", len(ihdr_oversize))
        + b"IHDR"
        + ihdr_oversize
        + struct.pack(">I", crc_ihdr)
        + struct.pack(">I", len(compressed))
        + b"IDAT"
        + compressed
        + struct.pack(">I", crc_idat)
        + struct.pack(">I", 0)
        + b"IEND"
        + struct.pack(">I", crc_iend)
    )
    with pytest.raises(ValidationFailure, match="exceeds 64 MiB limit"):
        decode_png(png)


def test_decode_png_unsupported_bit_depth_or_color() -> None:
    """Bit depth != 8 and color type != (2, 6) are rejected."""
    ihdr_depth16 = struct.pack(">IIBBBBB", 4, 4, 16, 2, 0, 0, 0)
    crc = zlib.crc32(b"IHDR" + ihdr_depth16) & 0xFFFFFFFF
    png1 = PNG_SIGNATURE + struct.pack(">I", 13) + b"IHDR" + ihdr_depth16 + struct.pack(">I", crc)
    with pytest.raises(ValidationFailure, match="unsupported PNG bit depth"):
        decode_png(png1)

    ihdr_indexed = struct.pack(">IIBBBBB", 4, 4, 8, 3, 0, 0, 0)  # color type 3: indexed
    crc2 = zlib.crc32(b"IHDR" + ihdr_indexed) & 0xFFFFFFFF
    png2 = PNG_SIGNATURE + struct.pack(">I", 13) + b"IHDR" + ihdr_indexed + struct.pack(">I", crc2)
    with pytest.raises(ValidationFailure, match="unsupported PNG color type"):
        decode_png(png2)


# ---------------------------------------------------------------------------
# 3. pixel_diff_ratio & non_background_ratio
# ---------------------------------------------------------------------------


def test_pixel_diff_ratio_identical_and_disjoint() -> None:
    """pixel_diff_ratio is 0.0 for identical images and 1.0 for disjoint images."""
    black = Image(width=2, height=2, channels=3, pixels=bytes([0, 0, 0] * 4))
    white = Image(width=2, height=2, channels=3, pixels=bytes([255, 255, 255] * 4))

    assert pixel_diff_ratio(black, black) == 0.0
    assert pixel_diff_ratio(black, white) == 1.0


def test_pixel_diff_ratio_tolerance() -> None:
    """Tolerance parameter allows small channel shifts without counting as diff."""
    base = Image(width=1, height=1, channels=3, pixels=bytes([100, 100, 100]))
    near = Image(width=1, height=1, channels=3, pixels=bytes([105, 105, 105]))
    far = Image(width=1, height=1, channels=3, pixels=bytes([115, 100, 100]))

    assert pixel_diff_ratio(base, near, channel_tolerance=8) == 0.0
    assert pixel_diff_ratio(base, near, channel_tolerance=4) == 1.0
    assert pixel_diff_ratio(base, far, channel_tolerance=8) == 1.0


def test_pixel_diff_ratio_mismatched_dimensions() -> None:
    """Mismatched image dimensions raise ValidationFailure."""
    img1 = Image(width=2, height=2, channels=3, pixels=bytes(12))
    img2 = Image(width=2, height=3, channels=3, pixels=bytes(18))
    with pytest.raises(ValidationFailure, match="dimensions do not match"):
        pixel_diff_ratio(img1, img2)


def test_non_background_ratio_blank_vs_content() -> None:
    """non_background_ratio detects dominant border color and computes content ratio."""
    # 1. Blank solid white image
    blank = Image(width=4, height=4, channels=3, pixels=bytes([255, 255, 255] * 16))
    assert non_background_ratio(blank) == 0.0

    # 2. 4x4 image with white border and 2x2 black center
    # Total pixels = 16. Center 4 pixels differ from white background -> 4/16 = 0.25
    px = bytearray([255, 255, 255] * 16)
    for y in (1, 2):
        for x in (1, 2):
            idx = (y * 4 + x) * 3
            px[idx : idx + 3] = b"\x00\x00\x00"

    content = Image(width=4, height=4, channels=3, pixels=bytes(px))
    assert non_background_ratio(content) == 0.25


# ---------------------------------------------------------------------------
# 4. evaluate_snapshot Gate G7 Findings
# ---------------------------------------------------------------------------


def _sample_valid_png() -> bytes:
    """Generate a tiny valid PNG image for snapshot testing."""
    # 4x4 image with 25% non-background content
    px = bytearray([255, 255, 255] * 16)
    px[15:18] = b"\x00\x00\x00"  # 1 non-bg pixel -> 1/16 = 0.0625 > 0.01
    return encode_png(Image(width=4, height=4, channels=3, pixels=bytes(px)))


def test_evaluate_snapshot_healthy() -> None:
    """Healthy snapshot with valid content produces no Gate G7 findings."""
    png = _sample_valid_png()
    snap = PageSnapshot(
        url="http://127.0.0.1:8000/app",
        status=200,
        console_errors=(),
        page_errors=(),
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=150,
        visible_element_count=12,
        horizontal_overflow=False,
        screenshot_png=png,
        blocked_targets=(),
    )
    expectation = UiExpectation(selectors=("#app", "#btn"))
    findings = evaluate_snapshot(snap, expectation)
    assert len(findings) == 0


def test_evaluate_snapshot_blank_screen_dom() -> None:
    """Low DOM text and visible elements trigger G7_BLANK_SCREEN."""
    snap = PageSnapshot(
        url="http://127.0.0.1:8000/app",
        status=200,
        console_errors=(),
        page_errors=(),
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=5,  # < 20
        visible_element_count=2,  # < 5
        horizontal_overflow=False,
        screenshot_png=_sample_valid_png(),
        blocked_targets=(),
    )
    findings = evaluate_snapshot(snap, UiExpectation(selectors=()))
    assert any(f.rule_id == "G7_BLANK_SCREEN" and f.severity == Severity.HIGH for f in findings)


def test_evaluate_snapshot_blank_screen_visual() -> None:
    """Solid color screenshot triggers G7_BLANK_SCREEN via non_background_ratio."""
    solid_white_png = encode_png(Image(4, 4, 3, bytes([255, 255, 255] * 16)))
    snap = PageSnapshot(
        url="http://127.0.0.1:8000/app",
        status=200,
        console_errors=(),
        page_errors=(),
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=200,
        visible_element_count=15,
        horizontal_overflow=False,
        screenshot_png=solid_white_png,
        blocked_targets=(),
    )
    findings = evaluate_snapshot(snap, UiExpectation(selectors=()))
    assert any(f.rule_id == "G7_BLANK_SCREEN" for f in findings)


def test_evaluate_snapshot_console_and_page_errors() -> None:
    """Console and page errors produce G7_CONSOLE_ERROR findings up to 10 max."""
    snap = PageSnapshot(
        url="http://127.0.0.1:8000/app",
        status=200,
        console_errors=("Uncaught Error: Crash", "TypeError: bad prop"),
        page_errors=("Unhandled rejection", "Uncaught Error: Crash"),  # duplicates deduplicated
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=100,
        visible_element_count=10,
        horizontal_overflow=False,
        screenshot_png=_sample_valid_png(),
        blocked_targets=(),
    )
    findings = evaluate_snapshot(snap, UiExpectation(selectors=()))
    err_findings = [f for f in findings if f.rule_id == "G7_CONSOLE_ERROR"]
    assert len(err_findings) == 3
    assert all(f.severity == Severity.HIGH for f in err_findings)


def test_evaluate_snapshot_overlay_blocked_target() -> None:
    """Blocked target selector generates G7_TARGET_BLOCKED with exact message."""
    snap = PageSnapshot(
        url="http://127.0.0.1:8000/app",
        status=200,
        console_errors=(),
        page_errors=(),
        failed_requests=(),
        unexpected_hosts=(),
        body_text_length=100,
        visible_element_count=10,
        horizontal_overflow=False,
        screenshot_png=_sample_valid_png(),
        blocked_targets=("#submit-btn", "#modal-bg"),
    )
    findings = evaluate_snapshot(snap, UiExpectation(selectors=("#submit-btn", "#modal-bg")))
    blocked = [f for f in findings if f.rule_id == "G7_TARGET_BLOCKED"]
    assert len(blocked) == 2
    assert "an overlay covers #submit-btn" in blocked[0].message
    assert "an overlay covers #modal-bg" in blocked[1].message
    assert blocked[0].severity == Severity.HIGH


def test_evaluate_snapshot_overflow_and_status_and_hosts() -> None:
    """Horizontal overflow, non-2xx status, and unexpected hosts emit findings."""
    snap = PageSnapshot(
        url="http://127.0.0.1:8000/app",
        status=500,
        console_errors=(),
        page_errors=(),
        failed_requests=("http://127.0.0.1:8000/api/fail",),
        unexpected_hosts=("tracker.example.com",),
        body_text_length=100,
        visible_element_count=10,
        horizontal_overflow=True,
        screenshot_png=_sample_valid_png(),
        blocked_targets=(),
    )
    findings = evaluate_snapshot(snap, UiExpectation(selectors=()))
    assert any(f.rule_id == "G7_HTTP_STATUS" and f.severity == Severity.HIGH for f in findings)
    assert any(f.rule_id == "G7_OVERFLOW" and f.severity == Severity.MEDIUM for f in findings)
    assert any(f.rule_id == "G7_REQUEST_FAILED" and f.severity == Severity.MEDIUM for f in findings)
    assert any(f.rule_id == "G7_UNEXPECTED_HOST" and f.severity == Severity.HIGH for f in findings)


# ---------------------------------------------------------------------------
# 5. BrowserDriver Protocol Compliance
# ---------------------------------------------------------------------------


class FakeBrowserDriver:
    """Mock implementation of the BrowserDriver Protocol."""

    def __init__(self) -> None:
        self.closed: bool = False
        self.snapshots_taken: int = 0

    async def snapshot(
        self,
        url: str,
        expectation: UiExpectation,
        viewport: tuple[int, int],
    ) -> PageSnapshot:
        self.snapshots_taken += 1
        return PageSnapshot(
            url=url,
            status=200,
            console_errors=(),
            page_errors=(),
            failed_requests=(),
            unexpected_hosts=(),
            body_text_length=50,
            visible_element_count=5,
            horizontal_overflow=False,
            screenshot_png=_sample_valid_png(),
            blocked_targets=(),
        )

    async def close(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_fake_driver_satisfies_browser_driver_protocol() -> None:
    """FakeBrowserDriver conforms to the BrowserDriver Protocol."""
    driver: BrowserDriver = FakeBrowserDriver()
    expectation = UiExpectation(selectors=("#app",))
    snap = await driver.snapshot("http://127.0.0.1:8000", expectation, (1280, 800))
    assert snap.status == 200
    await driver.close()
    assert getattr(driver, "closed", False) is True


# ---------------------------------------------------------------------------
# 6. PlaywrightDriver Smoke Test (External)
# ---------------------------------------------------------------------------


class _TinyStaticServerHandler(SimpleHTTPRequestHandler):
    """Minimal HTTP handler serving a clean HTML page for Playwright smoke testing."""

    HTML_PAGE: Final[bytes] = (
        b"<!DOCTYPE html>\n"
        b"<html>\n"
        b"<head><meta charset='utf-8'><title>Gladron UI Visual Smoke Test</title></head>\n"
        b"<body style='margin: 0; padding: 24px; font-family: sans-serif; background: #ffffff;'>\n"
        b"  <h1 id='title' style='color: #111827;'>Gladron UI Visual Verification</h1>\n"
        b"  <p id='desc' style='color: #4b5563; font-size: 16px;'>"
        b"This is a smoke test confirming that headless Playwright captures DOM metrics and screenshots."
        b"</p>\n"
        b"  <button id='action-btn' "
        b"style='padding: 8px 16px; background: #2563eb; color: #ffffff; border: none;'>"
        b"Run Verification"
        b"</button>\n"
        b"</body>\n"
        b"</html>\n"
    )

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(self.HTML_PAGE)))
        self.end_headers()
        self.wfile.write(self.HTML_PAGE)

    def log_message(self, format: str, *args: object) -> None:
        _ = (format, args)


@pytest.mark.external
@pytest.mark.anyio
async def test_playwright_driver_smoke_external() -> None:
    """External smoke test verifying PlaywrightDriver against local static HTTP server."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TinyStaticServerHandler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    url = f"http://127.0.0.1:{port}/"
    driver = PlaywrightDriver()

    try:
        expectation = UiExpectation(
            selectors=("#title", "#desc", "#action-btn"),
            viewports=((1280, 800),),
            allowed_hosts=("127.0.0.1", "localhost"),
        )
        snapshot = await driver.snapshot(url, expectation, (1280, 800))

        assert snapshot.status == 200
        assert snapshot.url == url
        assert snapshot.body_text_length > 50
        assert snapshot.visible_element_count >= 3
        assert snapshot.horizontal_overflow is False
        assert len(snapshot.console_errors) == 0
        assert len(snapshot.page_errors) == 0
        assert len(snapshot.blocked_targets) == 0
        assert len(snapshot.screenshot_png) > 0

        # Decode snapshot screenshot
        image = decode_png(snapshot.screenshot_png)
        assert image.width == 1280
        assert image.height == 800

        # Gate G7 evaluation should be clean
        findings = evaluate_snapshot(snapshot, expectation)
        assert len(findings) == 0

    finally:
        await driver.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2.0)
