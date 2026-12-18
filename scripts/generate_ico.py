"""Generate multi-resolution dark crimson and obsidian icon.ico for Tauri."""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

ICON_SIZES: tuple[tuple[int, int], ...] = (
    (16, 16),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
)

OBSIDIAN_BG = (5, 5, 7, 255)
RAISED_SURFACE = (18, 18, 26, 255)
CRIMSON_BORDER = (136, 19, 55, 255)
CRIMSON_PRIMARY = (225, 29, 72, 255)
CRIMSON_HIGHLIGHT = (251, 113, 133, 255)

DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "src-tauri" / "icons" / "icon.ico"
DEFAULT_LOGO = Path(__file__).resolve().parents[1] / "gladron_core_logo.png"


def load_logo_image(logo_path: Path = DEFAULT_LOGO, size: int = 256) -> Image.Image | None:
    """Load gladron_core_logo.png centered onto a transparent square RGBA canvas."""
    if not logo_path.is_file():
        return None
    with Image.open(logo_path) as raw:
        rgba = raw.convert("RGBA")
        canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        fitted = rgba.copy()
        fitted.thumbnail((size, size), resampling)
        offset = ((size - fitted.width) // 2, (size - fitted.height) // 2)
        canvas.paste(fitted, offset, fitted)
        return canvas


def render_emblem_image(size: int = 256) -> Image.Image:
    """Render a crisp Antigravity Dark Crimson & Obsidian Black geometric emblem."""
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    margin = max(2, size // 16)
    corner_radius = max(4, size // 5)
    outer_box = (margin, margin, size - margin - 1, size - margin - 1)
    draw.rounded_rectangle(
        outer_box,
        radius=corner_radius,
        fill=OBSIDIAN_BG,
        outline=CRIMSON_BORDER,
        width=max(2, size // 42),
    )

    inner_margin = margin + max(4, size // 18)
    inner_box = (inner_margin, inner_margin, size - inner_margin - 1, size - inner_margin - 1)
    draw.rounded_rectangle(
        inner_box,
        radius=max(3, corner_radius - size // 24),
        fill=RAISED_SURFACE,
    )

    center = size // 2
    outer_span = int(size * 0.29)
    diamond_outer = [
        (center, center - outer_span),
        (center + outer_span, center),
        (center, center + outer_span),
        (center - outer_span, center),
    ]
    draw.polygon(diamond_outer, fill=CRIMSON_PRIMARY)

    inner_span = int(size * 0.14)
    diamond_inner = [
        (center, center - inner_span),
        (center + inner_span, center),
        (center, center + inner_span),
        (center - inner_span, center),
    ]
    draw.polygon(diamond_inner, fill=OBSIDIAN_BG)

    core_span = int(size * 0.06)
    diamond_core = [
        (center, center - core_span),
        (center + core_span, center),
        (center, center + core_span),
        (center - core_span, center),
    ]
    draw.polygon(diamond_core, fill=CRIMSON_HIGHLIGHT)

    return canvas


def generate_icon(output_path: Path | None = None, logo_path: Path | None = None) -> Path:
    """Generate and write multi-resolution icon.ico sourced from gladron_core_logo.png."""
    target = output_path if output_path is not None else DEFAULT_OUTPUT
    target.parent.mkdir(parents=True, exist_ok=True)
    resolved_logo = logo_path if logo_path is not None else DEFAULT_LOGO
    emblem = load_logo_image(resolved_logo, 256) or render_emblem_image(256)
    temp = target.with_name(target.name + ".tmp")
    emblem.save(temp, format="ICO", sizes=list(ICON_SIZES))
    temp.replace(target)
    return target


def main() -> int:
    """Entry point for generating the Gladron Core Windows ICO asset."""
    target = generate_icon()
    with Image.open(target) as written:
        sizes = written.info.get("sizes", ())
    sys.stdout.write(f"Generated {target} ({target.stat().st_size} bytes, sizes={sizes})\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
