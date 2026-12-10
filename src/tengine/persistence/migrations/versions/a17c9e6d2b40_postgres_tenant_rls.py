"""Enforce tenant isolation inside PostgreSQL with row-level security.

Revision ID: a17c9e6d2b40
Revises: 9a31d7c4e6f2
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a17c9e6d2b40"
down_revision: str | Sequence[str] | None = "9a31d7c4e6f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACCOUNT_TABLES = (
    ("accounts", "id"),
    ("orders", "account_id"),
    ("fills", "account_id"),
    ("positions", "account_id"),
    ("balances", "account_id"),
    ("ledger_entries", "account_id"),
    ("admin_adjustments", "account_id"),
)


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    op.execute("ALTER TABLE users ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE users FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY tengine_user_isolation ON users
        USING (
            current_setting('tengine.unscoped', true) = '1'
            OR id::text = current_setting('tengine.user_id', true)
        )
        WITH CHECK (
            current_setting('tengine.unscoped', true) = '1'
            OR id::text = current_setting('tengine.user_id', true)
        )
        """
    )

    for table, account_column in _ACCOUNT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY tengine_tenant_isolation ON {table}
            USING (
                current_setting('tengine.unscoped', true) = '1'
                OR {account_column}::text = ANY(
                    string_to_array(
                        coalesce(current_setting('tengine.account_ids', true), ''), ','
                    )
                )
            )
            WITH CHECK (
                current_setting('tengine.unscoped', true) = '1'
                OR {account_column}::text = ANY(
                    string_to_array(
                        coalesce(current_setting('tengine.account_ids', true), ''), ','
                    )
                )
            )
            """
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for table, _account_column in _ACCOUNT_TABLES:
        op.execute(f"DROP POLICY tengine_tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP POLICY tengine_user_isolation ON users")
    op.execute("ALTER TABLE users NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE users DISABLE ROW LEVEL SECURITY")
