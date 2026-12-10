"""Durable idempotency records for position closes.

Revision ID: b7c8d9e0f1a2
Revises: f5b6c7d8e9f1
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7c8d9e0f1a2"
down_revision: str | Sequence[str] | None = "f5b6c7d8e9f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "close_requests",
        sa.Column("id", sa.String(length=160), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=96), nullable=False),
        sa.Column("instrument_id", sa.String(length=36), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=36), nullable=False),
        sa.Column("created_at_ns", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"]),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"]),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_id", "idempotency_key", name="uq_close_requests_account_key"),
    )

    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE close_requests ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE close_requests FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY tengine_tenant_isolation ON close_requests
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
        op.execute("DROP POLICY tengine_tenant_isolation ON close_requests")
        op.execute("ALTER TABLE close_requests NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE close_requests DISABLE ROW LEVEL SECURITY")
    op.drop_table("close_requests")
