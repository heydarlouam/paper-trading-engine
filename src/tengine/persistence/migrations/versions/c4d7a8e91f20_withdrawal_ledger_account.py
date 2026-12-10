"""Add the withdrawals contra-cash account to the chart of accounts.

Revision ID: c4d7a8e91f20
Revises: a17c9e6d2b40
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c4d7a8e91f20"
down_revision: str | Sequence[str] | None = "a17c9e6d2b40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("ledger_entries") as batch:
        batch.drop_constraint("ck_ledger_account_type", type_="check")
        batch.create_check_constraint(
            "ck_ledger_account_type",
            "account_type IN ('CASH', 'SECURITIES', 'SECURITIES_SOLD_SHORT', "
            "'REALIZED_PNL', 'FEES', 'OPENING_BALANCE', 'ADMIN_ADJUSTMENTS', 'WITHDRAWALS')",
        )


def downgrade() -> None:
    with op.batch_alter_table("ledger_entries") as batch:
        batch.drop_constraint("ck_ledger_account_type", type_="check")
        batch.create_check_constraint(
            "ck_ledger_account_type",
            "account_type IN ('CASH', 'SECURITIES', 'SECURITIES_SOLD_SHORT', "
            "'REALIZED_PNL', 'FEES', 'OPENING_BALANCE', 'ADMIN_ADJUSTMENTS')",
        )
