"""Pure-Python PNG decoder and image comparison tools."""

from __future__ import annotations

import struct
import zlib
from collections import Counter
from dataclasses import dataclass
from typing import Final

from app.core.errors import ValidationFailure

__all__ = [
    "Image",
    "decode_png",
    "encode_png",
    "non_background_ratio",
    "pixel_diff_ratio",
]

PNG_SIGNATURE: Final[bytes] = b"\x89PNG\r\n\x1a\n"
MAX_DECOMPRESSED_SIZE: Final[int] = 64 * 1024 * 1024  # 64 MiB


@dataclass(frozen=True, slots=True)
class Image:
    """Row-major 8-bit uncompressed raster image."""

    width: int
    height: int
    channels: int
    pixels: bytes


def _paeth_predictor(a: int, b: int, c: int) -> int:
    """Paeth predictor algorithm as specified in RFC 2083."""
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png(data: bytes) -> Image:
    """Decode an 8-bit RGB or RGBA non-interlaced PNG image.

    Validates signature, chunks, CRC checksums, and un-filters all five
    standard PNG filter types. Rejects unsupported or corrupt files with
    ValidationFailure.
    """
    if len(data) < 8 or data[:8] != PNG_SIGNATURE:
        raise ValidationFailure("invalid PNG signature")

    offset = 8
    ihdr_seen = False
    iend_seen = False
    idat_chunks: list[bytes] = []

    width = 0
    height = 0
    channels = 0

    while offset < len(data):
        if offset + 8 > len(data):
            raise ValidationFailure("truncated PNG chunk header")

        chunk_len = struct.unpack_from(">I", data, offset)[0]
        offset += 4
        chunk_type = data[offset : offset + 4]
        offset += 4

        if offset + chunk_len + 4 > len(data):
            raise ValidationFailure("truncated PNG chunk data")

        chunk_data = data[offset : offset + chunk_len]
        offset += chunk_len

        expected_crc = struct.unpack_from(">I", data, offset)[0]
        offset += 4

        actual_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise ValidationFailure(f"corrupt PNG CRC in {chunk_type.decode('latin1', errors='replace')}")

        if chunk_type == b"IHDR":
            if ihdr_seen:
                raise ValidationFailure("duplicate IHDR chunk")
            if len(chunk_data) != 13:
                raise ValidationFailure("invalid IHDR length")

            w, h, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            if w <= 0 or h <= 0:
                raise ValidationFailure("invalid image dimensions in IHDR")
            if bit_depth != 8:
                raise ValidationFailure(f"unsupported PNG bit depth: {bit_depth}")
            if color_type == 2:
                channels = 3
            elif color_type == 6:
                channels = 4
            else:
                raise ValidationFailure(f"unsupported PNG color type: {color_type}")
            if compression != 0 or filter_method != 0:
                raise ValidationFailure("unsupported PNG compression or filter method")
            if interlace != 0:
                raise ValidationFailure("unsupported PNG: interlacing not supported")

            width = w
            height = h
            ihdr_seen = True

        elif chunk_type == b"IDAT":
            if not ihdr_seen:
                raise ValidationFailure("IDAT chunk before IHDR")
            idat_chunks.append(chunk_data)

        elif chunk_type == b"IEND":
            if not ihdr_seen:
                raise ValidationFailure("IEND chunk before IHDR")
            iend_seen = True
            break

    if not ihdr_seen:
        raise ValidationFailure("missing IHDR chunk")
    if not idat_chunks:
        raise ValidationFailure("missing IDAT chunk")
    if not iend_seen:
        raise ValidationFailure("missing IEND chunk")

    compressed_idat = b"".join(idat_chunks)
    row_bytes = width * channels
    expected_decompressed = height * (1 + row_bytes)

    if expected_decompressed > MAX_DECOMPRESSED_SIZE:
        raise ValidationFailure(
            f"decompressed size {expected_decompressed} exceeds 64 MiB limit"
        )

    try:
        decompressor = zlib.decompressobj()
        decompressed = decompressor.decompress(
            compressed_idat, max_length=MAX_DECOMPRESSED_SIZE + 1
        )
        if len(decompressed) > MAX_DECOMPRESSED_SIZE or (
            not decompressor.eof and decompressor.unconsumed_tail
        ):
            raise ValidationFailure("decompressed size exceeds 64 MiB limit")
    except zlib.error as exc:
        raise ValidationFailure(f"corrupt PNG zlib stream: {exc}") from exc

    if len(decompressed) != expected_decompressed:
        raise ValidationFailure(
            f"corrupt PNG data: decompressed size {len(decompressed)} != expected {expected_decompressed}"
        )

    # Un-filtering scanlines
    raw_pixels = bytearray(height * row_bytes)
    prev_row = bytearray(row_bytes)
    stride = 1 + row_bytes

    for y in range(height):
        row_start = y * stride
        filter_type = decompressed[row_start]
        row_data = decompressed[row_start + 1 : row_start + stride]
        curr_row = bytearray(row_bytes)

        if filter_type == 0:  # None
            curr_row[:] = row_data

        elif filter_type == 1:  # Sub
            for i in range(row_bytes):
                left = curr_row[i - channels] if i >= channels else 0
                curr_row[i] = (row_data[i] + left) & 0xFF

        elif filter_type == 2:  # Up
            for i in range(row_bytes):
                above = prev_row[i]
                curr_row[i] = (row_data[i] + above) & 0xFF

        elif filter_type == 3:  # Average
            for i in range(row_bytes):
                left = curr_row[i - channels] if i >= channels else 0
                above = prev_row[i]
                curr_row[i] = (row_data[i] + ((left + above) >> 1)) & 0xFF

        elif filter_type == 4:  # Paeth
            for i in range(row_bytes):
                left = curr_row[i - channels] if i >= channels else 0
                above = prev_row[i]
                above_left = prev_row[i - channels] if i >= channels else 0
                pred = _paeth_predictor(left, above, above_left)
                curr_row[i] = (row_data[i] + pred) & 0xFF

        else:
            raise ValidationFailure(f"unknown PNG filter type {filter_type}")

        raw_pixels[y * row_bytes : (y + 1) * row_bytes] = curr_row
        prev_row = curr_row

    return Image(
        width=width,
        height=height,
        channels=channels,
        pixels=bytes(raw_pixels),
    )


def encode_png(image: Image) -> bytes:
    """Encode an 8-bit RGB or RGBA Image into standard PNG bytes (filter type 0)."""
    if image.channels not in (3, 4):
        raise ValidationFailure(f"unsupported channels {image.channels}, expected 3 or 4")
    if image.width <= 0 or image.height <= 0:
        raise ValidationFailure("image dimensions must be positive")
    expected_len = image.width * image.height * image.channels
    if len(image.pixels) != expected_len:
        raise ValidationFailure(f"pixel buffer length {len(image.pixels)} != expected {expected_len}")

    color_type = 2 if image.channels == 3 else 6
    ihdr_data = struct.pack(">IIBBBBB", image.width, image.height, 8, color_type, 0, 0, 0)

    row_bytes = image.width * image.channels
    raw_scanlines = bytearray()
    for y in range(image.height):
        raw_scanlines.append(0)  # Filter type 0: None
        raw_scanlines.extend(image.pixels[y * row_bytes : (y + 1) * row_bytes])

    compressed = zlib.compress(bytes(raw_scanlines))

    def _make_chunk(chunk_type: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)

    return b"".join(
        [
            PNG_SIGNATURE,
            _make_chunk(b"IHDR", ihdr_data),
            _make_chunk(b"IDAT", compressed),
            _make_chunk(b"IEND", b""),
        ]
    )


def pixel_diff_ratio(a: Image, b: Image, *, channel_tolerance: int = 8) -> float:
    """Compute the ratio of pixels where any color channel differs beyond tolerance.

    Alpha channel is ignored in the comparison. Dimensions must match exactly.
    """
    if a.width != b.width or a.height != b.height:
        raise ValidationFailure(
            f"Image dimensions do not match: {a.width}x{a.height} vs {b.width}x{b.height}"
        )
    if a.channels not in (3, 4) or b.channels not in (3, 4):
        raise ValidationFailure("unsupported image channels for comparison")

    total_pixels = a.width * a.height
    if total_pixels == 0:
        return 0.0

    a_px = a.pixels
    b_px = b.pixels
    a_ch = a.channels
    b_ch = b.channels

    diff_pixels = 0
    for i in range(total_pixels):
        a_off = i * a_ch
        b_off = i * b_ch
        dr = abs(a_px[a_off] - b_px[b_off])
        dg = abs(a_px[a_off + 1] - b_px[b_off + 1])
        db = abs(a_px[a_off + 2] - b_px[b_off + 2])
        if dr > channel_tolerance or dg > channel_tolerance or db > channel_tolerance:
            diff_pixels += 1

    return diff_pixels / total_pixels


def non_background_ratio(image: Image, *, tolerance: int = 6) -> float:
    """Compute the share of pixels differing from the dominant border background color."""
    total_pixels = image.width * image.height
    if total_pixels == 0:
        return 0.0

    w = image.width
    h = image.height
    ch = image.channels
    px = image.pixels

    # Collect unique border pixel coordinates
    border_coords: set[tuple[int, int]] = set()
    for x in range(w):
        border_coords.add((x, 0))
        border_coords.add((x, h - 1))
    for y in range(h):
        border_coords.add((0, y))
        border_coords.add((w - 1, y))

    border_colors: list[tuple[int, int, int]] = []
    for x, y in border_coords:
        idx = (y * w + x) * ch
        border_colors.append((px[idx], px[idx + 1], px[idx + 2]))

    counts = Counter(border_colors)
    bg_r, bg_g, bg_b = counts.most_common(1)[0][0]

    diff_pixels = 0
    for i in range(total_pixels):
        off = i * ch
        dr = abs(px[off] - bg_r)
        dg = abs(px[off + 1] - bg_g)
        db = abs(px[off + 2] - bg_b)
        if dr > tolerance or dg > tolerance or db > tolerance:
            diff_pixels += 1

    return diff_pixels / total_pixels
