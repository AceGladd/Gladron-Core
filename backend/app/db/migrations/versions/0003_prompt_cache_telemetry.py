"""prompt_cache_telemetry

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-20 00:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_columns(inspector: sa.Inspector, table_name: str) -> set[str]:
    if table_name not in inspector.get_table_names():
        return set()
    return {str(col["name"]) for col in inspector.get_columns(table_name)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "cost_ledger" not in inspector.get_table_names():
        return

    existing = _existing_columns(inspector, "cost_ledger")
    missing = {
        "tokens_cache_read",
        "tokens_cache_write",
        "cache_savings_usd",
        "mode",
        "task_id",
    } - existing

    if missing:
        with op.batch_alter_table("cost_ledger", schema=None) as batch_op:
            if "tokens_cache_read" in missing:
                batch_op.add_column(
                    sa.Column(
                        "tokens_cache_read",
                        sa.Integer(),
                        nullable=False,
                        server_default=sa.text("0"),
                    )
                )
            if "tokens_cache_write" in missing:
                batch_op.add_column(
                    sa.Column(
                        "tokens_cache_write",
                        sa.Integer(),
                        nullable=False,
                        server_default=sa.text("0"),
                    )
                )
            if "cache_savings_usd" in missing:
                batch_op.add_column(
                    sa.Column(
                        "cache_savings_usd",
                        sa.Float(),
                        nullable=False,
                        server_default=sa.text("0.0"),
                    )
                )
            if "mode" in missing:
                batch_op.add_column(
                    sa.Column(
                        "mode",
                        sa.String(length=20),
                        nullable=False,
                        server_default=sa.text("'update'"),
                    )
                )
            if "task_id" in missing:
                batch_op.add_column(sa.Column("task_id", sa.String(length=64), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "cost_ledger" not in inspector.get_table_names():
        return

    existing = _existing_columns(inspector, "cost_ledger")
    to_drop = [
        name
        for name in (
            "task_id",
            "mode",
            "cache_savings_usd",
            "tokens_cache_write",
            "tokens_cache_read",
        )
        if name in existing
    ]
    if to_drop:
        with op.batch_alter_table("cost_ledger", schema=None) as batch_op:
            for name in to_drop:
                batch_op.drop_column(name)
