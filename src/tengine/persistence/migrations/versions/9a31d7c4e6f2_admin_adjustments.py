"""Append-only audit projection for administrator cash adjustments.

Revision ID: 9a31d7c4e6f2
Revises: fe2be693cccb
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9a31d7c4e6f2"
down_revision: str | Sequence[str] | None = "fe2be693cccb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "admin_adjustments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("actor_user_id", sa.String(length=36), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=96), nullable=False),
        sa.Column("created_at_ns", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "direction IN ('CREDIT', 'DEBIT')", name="ck_admin_adjustment_direction"
        ),
        sa.CheckConstraint("amount > 0", name="ck_admin_adjustment_amount_positive"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"]),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_admin_adjustments_account_created",
        "admin_adjustments",
        ["account_id", "created_at_ns"],
        unique=False,
    )
    with op.batch_alter_table("ledger_entries") as batch:
        batch.drop_constraint("ck_ledger_account_type", type_="check")
        batch.create_check_constraint(
            "ck_ledger_account_type",
            "account_type IN ('CASH', 'SECURITIES', 'SECURITIES_SOLD_SHORT', "
            "'REALIZED_PNL', 'FEES', 'OPENING_BALANCE', 'ADMIN_ADJUSTMENTS')",
        )


def downgrade() -> None:
    with op.batch_alter_table("ledger_entries") as batch:
        batch.drop_constraint("ck_ledger_account_type", type_="check")
        batch.create_check_constraint(
            "ck_ledger_account_type",
            "account_type IN ('CASH', 'SECURITIES', 'SECURITIES_SOLD_SHORT', "
            "'REALIZED_PNL', 'FEES', 'OPENING_BALANCE')",
        )
    op.drop_index("ix_admin_adjustments_account_created", table_name="admin_adjustments")
    op.drop_table("admin_adjustments")
