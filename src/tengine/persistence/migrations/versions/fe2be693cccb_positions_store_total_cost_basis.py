"""positions store total cost basis

Phase 2 changed ``positions`` to carry the **total** cost of the units held rather than
an average price per unit. Storing the average loses money: multiplying a rounded
average back out does not reproduce the cash that actually moved, so the position drifts
from the ledger's ``SECURITIES`` balance by a nanodollar per rounding. Storing the total
makes additions exact and closes exact by subtraction. See
``tengine.portfolio.positions`` for the worked example.

``positions`` is a cache derived from ``fills``, so there is nothing to preserve: the
column is replaced rather than converted, and the table is emptied so it will be rebuilt
from the authoritative fills rather than left holding numbers in the old units.

Revision ID: fe2be693cccb
Revises: 696b8f1d7712
Create Date: 2026-09-01 13:12:56.416379

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "fe2be693cccb"
down_revision: str | Sequence[str] | None = "696b8f1d7712"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Replace ``average_cost`` with ``cost_basis``.

    Money columns are ``BigInteger`` -- the scale-9 fixed-point representation, matching
    every other monetary column in the schema. Emptying the table first means the NOT
    NULL column needs no server default: there are no rows to satisfy it, and the cache
    rebuilds from ``fills``.
    """
    op.execute(sa.text("DELETE FROM positions"))
    # SQLite cannot ALTER a column in place; batch mode rebuilds the table around the
    # change, which is why every schema edit in this project goes through it.
    with op.batch_alter_table("positions") as batch:
        batch.drop_column("average_cost")
        batch.add_column(sa.Column("cost_basis", sa.BigInteger(), nullable=False))


def downgrade() -> None:
    """Restore ``average_cost``. The cache is dropped, not converted back."""
    op.execute(sa.text("DELETE FROM positions"))
    with op.batch_alter_table("positions") as batch:
        batch.drop_column("cost_basis")
        batch.add_column(sa.Column("average_cost", sa.BigInteger(), nullable=False))
