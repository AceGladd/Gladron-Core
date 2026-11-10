"""CLI and programmatic sync helper for the Gladron LLM model catalog."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))
_BACKEND_SITE_PACKAGES = _BACKEND_DIR / ".venv" / "Lib" / "site-packages"
if _BACKEND_SITE_PACKAGES.is_dir() and str(_BACKEND_SITE_PACKAGES) not in sys.path:
    sys.path.append(str(_BACKEND_SITE_PACKAGES))

import httpx  # noqa: E402

from app.core.config import default_data_dir, ensure_data_dirs  # noqa: E402
from app.core.security import SecretVault  # noqa: E402
from app.llm.factory import PROVIDER_BRANDS, build_providers  # noqa: E402
from app.llm.registry import ModelRegistry  # noqa: E402


async def sync_all_models(
    registry: ModelRegistry,
    *,
    provider: str | None = None,
) -> dict[str, object]:
    """Refresh model catalogs on ``registry`` with ``force=True`` and return status summary."""
    refresh_statuses = await registry.refresh(provider=provider, force=True)
    cat_status = registry.catalog_status()

    target_brands = (
        [provider]
        if provider is not None
        else [
            b.id
            for b in PROVIDER_BRANDS
            if b.id in cat_status or b.id in refresh_statuses
        ]
    )
    for k in cat_status:
        if (provider is None or k == provider) and k not in target_brands:
            target_brands.append(k)

    providers_report: dict[str, dict[str, object]] = {}
    errors: list[str] = []
    for brand in target_brands:
        entry = dict(
            cat_status.get(
                brand,
                {
                    "models": 0,
                    "fetched_at": None,
                    "status": refresh_statuses.get(brand, "seed"),
                    "live": False,
                },
            )
        )
        if brand in refresh_statuses:
            st = refresh_statuses[brand]
            entry["status"] = st
            entry["live"] = st in ("ok", "cached") and entry.get("fetched_at") is not None
        st_str = str(entry.get("status", ""))
        if st_str.startswith("error:"):
            errors.append(brand)
        providers_report[brand] = entry

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "providers": providers_report,
    }


def _render_table(providers_report: dict[str, dict[str, object]]) -> str:
    header = f"{'brand':<12} | {'status':<24} | {'models':>6} | fetched_at"
    sep = "-" * len(header)
    lines = [header, sep]
    for brand, info in providers_report.items():
        status = str(info.get("status", ""))
        raw_models = info.get("models", 0)
        models = raw_models if isinstance(raw_models, int) else 0
        fetched_at = str(info.get("fetched_at") or "-")
        lines.append(f"{brand:<12} | {status:<24} | {models:>6} | {fetched_at}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for sync_models CLI."""
    parser = argparse.ArgumentParser(
        prog="sync_models",
        description="Synchronize LLM provider model catalogs with the local cache.",
    )
    parser.add_argument(
        "--provider",
        type=str,
        default=None,
        help="Optional provider brand id to refresh.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output machine-readable JSON instead of a table.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Path to the Gladron data directory.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """CLI entrypoint for synchronizing LLM model catalogs."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    root_dir: Path = args.data_dir if args.data_dir is not None else default_data_dir()
    dirs = ensure_data_dirs(root_dir)
    vault = SecretVault(index_path=dirs.root / "vault_index.json")

    providers = build_providers(vault, transport=transport)
    registry = ModelRegistry(
        cache_path=dirs.cache / "llm_models.json",
        providers=providers,
    )

    result = asyncio.run(sync_all_models(registry, provider=args.provider))
    providers_map = result.get("providers", {})
    if not isinstance(providers_map, dict):
        providers_map = {}

    if args.as_json:
        sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(_render_table(providers_map) + "\n")

    return 0 if bool(result.get("ok")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
