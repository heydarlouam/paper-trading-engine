"""Timestamps are nanoseconds, which do not fit in a 32-bit integer.

Revision ID: d4e5f6a7b8c9
Revises: c8d9e0f1a2b3

The initial schema declared every ``*_at_ns`` column as ``INTEGER``. SQLite ignores the
width, so nothing noticed; PostgreSQL does not, and a nanosecond timestamp since 1970
(about 1.79e18 today) is rejected by the driver before it reaches the server. Every
insert that carries a real clock reading -- a registration, an order, a fill -- failed
with "value out of int32 range". These columns are now ``BIGINT``, which is what the
Python type always meant.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e5f6a7b8c9"
down_revision: str | Sequence[str] | None = "c8d9e0f1a2b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Every nanosecond column that the initial schema declared too narrowly.
_COLUMNS: tuple[tuple[str, str], ...] = (
    ("users", "created_at_ns"),
    ("accounts", "created_at_ns"),
    ("user_status_events", "created_at_ns"),
    ("orders", "created_at_ns"),
    ("orders", "updated_at_ns"),
    ("fills", "executed_at_ns"),
    ("positions", "updated_at_ns"),
    ("ledger_entries", "created_at_ns"),
    ("admin_adjustments", "created_at_ns"),
    ("balances", "updated_at_ns"),
    ("withdrawal_requests", "created_at_ns"),
    ("withdrawal_requests", "updated_at_ns"),
    ("deposit_requests", "created_at_ns"),
    ("deposit_requests", "updated_at_ns"),
    ("close_requests", "created_at_ns"),
    ("hedge_positions", "updated_at_ns"),
)


def upgrade() -> None:
    for table, column in _COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(column, type_=sa.BigInteger(), existing_nullable=False)


def downgrade() -> None:
    """Narrow every column back to 32-bit.

    This will fail, loudly, on any database that holds a real nanosecond timestamp:
    PostgreSQL rejects the narrowing rather than truncating it. That is the intended
    failure -- a rollback that silently dropped the high bits of every timestamp would
    be worse than a rollback that refuses to run.
    """
    for table, column in _COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(column, type_=sa.Integer(), existing_nullable=False)
