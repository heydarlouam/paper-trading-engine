"""add independent Hedge Mode positions

Revision ID: c8d9e0f1a2b3
Revises: b7c8d9e0f1a2
Create Date: 2026-12-11

The legacy positions table is intentionally retained as a compatibility projection.
The new hedge_positions table is keyed by position_id. Existing fills are tagged with
one synthetic legacy ID per account/instrument during journal replay and cutover.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8d9e0f1a2b3"
down_revision: str | Sequence[str] | None = "b7c8d9e0f1a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("position_id", sa.String(length=160), nullable=True))

    with op.batch_alter_table("fills") as batch:
        batch.add_column(sa.Column("position_id", sa.String(length=160), nullable=True))

    with op.batch_alter_table("close_requests") as batch:
        batch.add_column(sa.Column("position_id", sa.String(length=160), nullable=True))

    op.create_table(
        "hedge_positions",
        sa.Column("position_id", sa.String(length=160), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("instrument_id", sa.String(length=36), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("cost_basis", sa.BigInteger(), nullable=False),
        sa.Column("realized_pnl", sa.BigInteger(), nullable=False),
        sa.Column("updated_at_ns", sa.Integer(), nullable=False),
        sa.CheckConstraint("position_id <> ''", name="ck_hedge_positions_id_nonempty"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"]),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"]),
        sa.PrimaryKeyConstraint("position_id"),
    )
    op.create_index(
        "ix_hedge_positions_account_instrument",
        "hedge_positions",
        ["account_id", "instrument_id"],
        unique=False,
    )

    # The migration's persisted fills are from the legacy netted model. The cutover
    # marker and replay seed exactly one legacy leg per account/instrument.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE hedge_positions ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE hedge_positions FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY tengine_tenant_isolation ON hedge_positions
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

    op.execute(
        sa.text(
            "UPDATE fills SET position_id = "
            "'legacy:' || account_id || ':' || instrument_id"
        )
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP POLICY tengine_tenant_isolation ON hedge_positions")
        op.execute("ALTER TABLE hedge_positions NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE hedge_positions DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_hedge_positions_account_instrument", table_name="hedge_positions")
    op.drop_table("hedge_positions")
    with op.batch_alter_table("fills") as batch:
        batch.drop_column("position_id")
    with op.batch_alter_table("close_requests") as batch:
        batch.drop_column("position_id")
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("position_id")
