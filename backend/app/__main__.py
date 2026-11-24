"""CLI entry point and application runner for Gladron Core (M1.24)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import uvicorn
from fastapi import FastAPI

from app.core.auth import TokenAuth
from app.core.config import DataDirs, Settings, default_data_dir, ensure_data_dirs, load_settings
from app.core.errors import ConfigError
from app.core.event_log import EventBus
from app.core.logging_setup import configure_logging
from app.db.migrate import run_migrations
from app.main import create_app

_ALLOWED_LOOPBACKS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})


def assert_loopback(host: str) -> None:
    """Ensure host is a valid loopback address."""
    if host not in _ALLOWED_LOOPBACKS:
        raise ConfigError("the API may only bind to loopback")


def build_app(
    settings: Settings,
    dirs: DataDirs,
    *,
    token: str | None = None,
) -> tuple[FastAPI, TokenAuth]:
    """Run migrations, wire up core dependencies, and create the FastAPI application."""
    run_migrations(dirs.db_path)
    auth = TokenAuth(token)
    bus = EventBus()
    app = create_app(settings=settings, token_auth=auth, event_bus=bus)
    return app, auth


def main(argv: Sequence[str] | None = None) -> int:
    """Main CLI entry point for the backend server."""
    parser = argparse.ArgumentParser(description="Gladron Core API server")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to bind to (overrides settings.api_port)",
    )
    parser.add_argument(
        "--print-token",
        action="store_true",
        default=False,
        help="Print the generated or configured auth token to stdout",
    )
    parser.add_argument(
        "--production",
        action="store_true",
        default=False,
        help="Run full production application with background loops",
    )
    args = parser.parse_args(args=list(argv) if argv is not None else None)

    try:
        settings = load_settings()
        dirs = ensure_data_dirs(default_data_dir())
        configure_logging(dirs.logs)
        assert_loopback(settings.api_host)
        port = args.port if args.port is not None else settings.api_port
        if port > 0 and port != settings.api_port:
            settings = settings.model_copy(update={"api_port": port})
        if args.production:
            from app.bootstrap import create_production_app

            runtime, app = create_production_app(settings, dirs)
            auth = runtime.token_auth
        else:
            app, auth = build_app(settings, dirs)
        if args.print_token:
            sys.stdout.write(f"GLADRON_TOKEN={auth.token}\n")
            sys.stdout.flush()
        uvicorn.run(app, host=settings.api_host, port=port, log_config=None)
        return 0
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.stderr.flush()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
