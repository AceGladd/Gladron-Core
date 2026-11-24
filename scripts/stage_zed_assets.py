"""Stage the frontend fonts and preserve the bundled interface assets."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_SOURCE_DIR = _REPO_ROOT / "assets_zed"
_DEFAULT_DEST_DIR = _REPO_ROOT / "frontend" / "public" / "assets" / "zed"
_CUSTOM_LOGO_SRC = _REPO_ROOT / "gladron_core_logo.png"
_CUSTOM_LOGO_DEST = _REPO_ROOT / "frontend" / "public" / "gladron_core_logo.png"
_CUSTOM_ASSETS_LOGO_DEST = _REPO_ROOT / "frontend" / "public" / "assets" / "gladron_core_logo.png"

# (category, source_relative_to_assets_zed, dest_relative_to_public_assets_zed)
ASSET_SPECS: tuple[tuple[str, str, str], ...] = (
    ("fonts", "fonts/ibm-plex-sans/IBMPlexSans-Regular.ttf", "fonts/IBMPlexSans-Regular.ttf"),
    ("fonts", "fonts/ibm-plex-sans/IBMPlexSans-Italic.ttf", "fonts/IBMPlexSans-Italic.ttf"),
    ("fonts", "fonts/ibm-plex-sans/IBMPlexSans-SemiBold.ttf", "fonts/IBMPlexSans-SemiBold.ttf"),
    (
        "fonts",
        "fonts/ibm-plex-sans/IBMPlexSans-SemiBoldItalic.ttf",
        "fonts/IBMPlexSans-SemiBoldItalic.ttf",
    ),
    ("fonts", "fonts/lilex/Lilex-Regular.ttf", "fonts/Lilex-Regular.ttf"),
    ("fonts", "fonts/lilex/Lilex-Italic.ttf", "fonts/Lilex-Italic.ttf"),
    ("fonts", "fonts/lilex/Lilex-Bold.ttf", "fonts/Lilex-Bold.ttf"),
    ("fonts", "fonts/lilex/Lilex-BoldItalic.ttf", "fonts/Lilex-BoldItalic.ttf"),
)


def _sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _copy_custom_logo() -> None:
    if not _CUSTOM_LOGO_SRC.is_file():
        return
    for logo_dest in (_CUSTOM_LOGO_DEST, _CUSTOM_ASSETS_LOGO_DEST):
        logo_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_CUSTOM_LOGO_SRC, logo_dest)


def stage_assets(
    source_dir: Path = _DEFAULT_SOURCE_DIR,
    dest_dir: Path = _DEFAULT_DEST_DIR,
) -> dict[str, dict[str, dict[str, object]]]:
    """Copy the font files or use the existing manifest when sources are absent."""
    missing: list[Path] = []
    for _category, src_rel, _dst_rel in ASSET_SPECS:
        src_path = source_dir / src_rel
        if not src_path.is_file():
            missing.append(src_path)

    existing_manifest_path = dest_dir / "manifest.json"
    if missing:
        if existing_manifest_path.is_file():
            try:
                loaded = json.loads(existing_manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise FileNotFoundError(
                    f"Existing Zed asset manifest at {existing_manifest_path.as_posix()} "
                    "is unreadable and source assets are missing."
                ) from exc
            if isinstance(loaded, dict):
                if dest_dir == _DEFAULT_DEST_DIR:
                    _copy_custom_logo()
                return loaded
        raise FileNotFoundError(
            "Missing required Zed asset source file(s):\n"
            + "\n".join(f"  - {path.as_posix()}" for path in missing)
        )

    manifest: dict[str, dict[str, dict[str, object]]] = {
        "fonts": {},
        "icons": {},
        "sounds": {},
    }

    dest_dir.mkdir(parents=True, exist_ok=True)
    for category, src_rel, dst_rel in ASSET_SPECS:
        src_path = source_dir / src_rel
        dst_path = dest_dir / dst_rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst_path)
        manifest[category][dst_rel] = {
            "sha256": _sha256_file(dst_path),
            "size_bytes": dst_path.stat().st_size,
        }

    for category, pattern in (("icons", "*.svg"), ("sounds", "*.wav")):
        for bundled in sorted((dest_dir / category).glob(pattern)):
            manifest[category][f"{category}/{bundled.name}"] = {
                "sha256": _sha256_file(bundled),
                "size_bytes": bundled.stat().st_size,
            }

    manifest_path = dest_dir / "manifest.json"
    manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    manifest_path.write_text(manifest_text, encoding="utf-8", newline="\n")

    if dest_dir == _DEFAULT_DEST_DIR:
        _copy_custom_logo()

    return manifest


def main() -> int:
    """Run asset staging from repository assets_zed/ into frontend/public/assets/zed/."""
    try:
        manifest = stage_assets()
    except FileNotFoundError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1

    total = sum(len(entries) for entries in manifest.values())
    sys.stdout.write(f"Staged {total} Zed assets and wrote manifest.json\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
