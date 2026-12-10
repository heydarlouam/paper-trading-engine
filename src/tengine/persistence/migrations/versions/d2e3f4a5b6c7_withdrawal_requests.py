"""Durable user withdrawal requests.

Revision ID: d2e3f4a5b6c7
Revises: c4d7a8e91f20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2e3f4a5b6c7"
down_revision: str | Sequence[str] | None = "c4d7a8e91f20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "withdrawal_requests",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("requester_user_id", sa.String(length=36), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("decision_by", sa.String(length=36), nullable=True),
        sa.Column("idempotency_key", sa.String(length=96), nullable=False),
        sa.Column("created_at_ns", sa.Integer(), nullable=False),
        sa.Column("updated_at_ns", sa.Integer(), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_withdrawal_amount_positive"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'APPROVED', 'REJECTED')",
            name="ck_withdrawal_status",
        ),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"]),
        sa.ForeignKeyConstraint(["requester_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["decision_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "requester_user_id", "idempotency_key", name="uq_withdrawal_requester_key"
        ),
    )
    op.create_index(
        "ix_withdrawal_account_created", "withdrawal_requests", ["account_id", "created_at_ns"]
    )
    op.create_index(
        "ix_withdrawal_status_created", "withdrawal_requests", ["status", "created_at_ns"]
    )

    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE withdrawal_requests ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE withdrawal_requests FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY tengine_tenant_isolation ON withdrawal_requests
            USING (
                current_setting('tengine.unscoped', true) = '1'
                OR account_id::text = ANY(
                    string_to_array(coalesce(current_setting('tengine.account_ids', true), ''), ',')
                )
            )
            WITH CHECK (
                current_setting('tengine.unscoped', true) = '1'
                OR account_id::text = ANY(
                    string_to_array(coalesce(current_setting('tengine.account_ids', true), ''), ',')
                )
            )
            """
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP POLICY tengine_tenant_isolation ON withdrawal_requests")
        op.execute("ALTER TABLE withdrawal_requests NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE withdrawal_requests DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_withdrawal_status_created", table_name="withdrawal_requests")
    op.drop_index("ix_withdrawal_account_created", table_name="withdrawal_requests")
    op.drop_table("withdrawal_requests")
