"""Track user activation state and immutable administrator decisions.

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3f4a5b6c7d8"
down_revision: str | Sequence[str] | None = "d2e3f4a5b6c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true())
        )

    op.create_table(
        "user_status_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("target_user_id", sa.String(length=36), nullable=False),
        sa.Column("actor_user_id", sa.String(length=36), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=96), nullable=False),
        sa.Column("created_at_ns", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["target_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_user_status_target_created",
        "user_status_events",
        ["target_user_id", "created_at_ns"],
        unique=False,
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE user_status_events ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE user_status_events FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY tengine_user_status_audit ON user_status_events
            USING (
                current_setting('tengine.unscoped', true) = '1'
                OR target_user_id::text = current_setting('tengine.user_id', true)
            )
            WITH CHECK (current_setting('tengine.unscoped', true) = '1')
            """
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP POLICY tengine_user_status_audit ON user_status_events")
        op.execute("ALTER TABLE user_status_events NO FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE user_status_events DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_user_status_target_created", table_name="user_status_events")
    op.drop_table("user_status_events")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("is_active")
