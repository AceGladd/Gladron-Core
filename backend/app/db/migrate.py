"""Database migration execution and revision utilities."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext

from app.db.session import make_engine, sqlite_url


def alembic_config(db_url: str) -> Config:
    """Create a programmatic Alembic Config instance configured for this codebase."""
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    # % in the URL must be escaped as %% for ConfigParser interpolation
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    return cfg


def run_migrations(db_path: Path) -> None:
    """Apply all pending Alembic migrations up to head against the specified database."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = alembic_config(sqlite_url(db_path))
    command.upgrade(cfg, "head")


def current_revision(db_path: Path) -> str | None:
    """Inspect and return the current Alembic revision of the specified database."""
    if not db_path.exists():
        return None
    engine = make_engine(db_path)
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn)
            return context.get_current_revision()
    finally:
        engine.dispose()
