"""SQLAlchemy models -- the §6 schema.

Two conventions worth stating up front, because they are what make the rest of the
system's guarantees hold:

**Money is never a float.** Every monetary column uses ``FixedColumn``, which stores
the scale-9 integer. There is no ``Float`` anywhere in this file and there never
should be.

**Tenant-scoped rows carry ``account_id``.** SQLite has no row-level security, so
isolation is enforced one layer up (``tengine.tenancy``). That only works if the
predicate has something to bind to, which is why ``account_id`` is denormalised onto
``fills`` even though it is reachable via ``orders``.

Relationships and async
-----------------------
Every foreign key gets a ``relationship()`` with ``lazy="raise"``. Both halves matter:

* The ORM derives **flush ordering** from relationships, not from raw ``ForeignKey``
  columns. Without them, ``session.add_all([user, account])`` can emit the child INSERT
  first and trip the foreign key.
* ``lazy="raise"`` forbids implicit lazy loading. Under asyncio a lazy load fires I/O
  from a non-async attribute access and fails as ``MissingGreenlet`` far from the
  cause; raising at the access point instead turns a confusing runtime error into an
  obvious "you forgot to eager-load this".

Projections vs. source of truth
-------------------------------
``positions`` and ``balances`` are **caches**, derivable from ``fills`` and
``ledger_entries`` respectively. The append-only tables are authoritative. This is
stated here rather than only in the docs because it is the thing a reader will get
wrong: seeing a ``balances`` row and treating it as the truth is how the "money
appears/disappears" bug class starts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    Enum as SqlEnum,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from tengine.core.events import OrderStatus, OrderType, Side, TimeInForce
from tengine.core.fixed import Money, Price, Quantity
from tengine.ledger.accounts import LedgerAccount
from tengine.persistence.types import MoneyColumn, PriceColumn, QuantityColumn

__all__ = [
    "Account",
    "AccountScoped",
    "AdminAdjustment",
    "Balance",
    "Base",
    "DepositRequest",
    "Fill",
    "HedgePositionRecord",
    "Instrument",
    "LedgerEntry",
    "Order",
    "Position",
    "User",
    "UserStatusEvent",
    "WithdrawalRequest",
]

_ID: Final = String(36)


def _enum(enum_type: type, name: str) -> SqlEnum:
    """Store enums as their string ``value``, not the Python member name.

    ``native_enum=False`` keeps them as TEXT with a CHECK constraint, which SQLite
    handles and which stays readable when someone opens the file in a SQL browser.
    """
    return SqlEnum(
        enum_type,
        name=name,
        native_enum=False,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )


class Base(DeclarativeBase):
    pass


class AccountScoped:
    """Marker: rows of this model belong to exactly one account.

    Every model carrying it is automatically filtered by the tenant predicate that
    ``tengine.tenancy.scoping`` installs, including through relationship loads and
    aliases. That is the closest structural analogue to Postgres row-level security
    available on SQLite, and it works precisely because membership is declared on the
    class rather than remembered at each call site.

    The mixin declares no columns -- each model already defines ``account_id`` with the
    foreign key and indexes it needs. It exists only so ``with_loader_criteria`` has one
    superclass to target, and so that adding a tenant-scoped table is a matter of
    inheriting from it rather than of remembering to filter.
    """

    if TYPE_CHECKING:
        # Declared for the type checker only. A real annotation here would be picked up
        # by declarative and turned into a duplicate column definition.
        account_id: Mapped[str]


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_admin: Mapped[bool] = mapped_column(default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    accounts: Mapped[list[Account]] = relationship(back_populates="user", lazy="raise")


class UserStatusEvent(Base):
    """Append-only audit of administrator account access changes."""

    __tablename__ = "user_status_events"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    target_user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    is_active: Mapped[bool] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(96), nullable=False, unique=True)
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    target: Mapped[User] = relationship(foreign_keys=[target_user_id], lazy="raise")
    actor: Mapped[User] = relationship(foreign_keys=[actor_user_id], lazy="raise")

    __table_args__ = (Index("ix_user_status_target_created", "target_user_id", "created_at_ns"),)


class Account(Base):
    """A paper trading account. One user may hold several (e.g. a cash and a margin one)."""

    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="CASH")
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    user: Mapped[User] = relationship(back_populates="accounts", lazy="raise")

    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_accounts_user_name"),
        CheckConstraint("mode IN ('CASH', 'MARGIN')", name="ck_accounts_mode"),
    )


class Instrument(Base):
    """One table for every asset class.

    Class-specific fields (option strike/expiry, FX pair, crypto tick size) live in the
    JSON ``contract_specs`` rather than in per-class tables. An options chain adds
    thousands of rows that differ only in strike and expiry -- separate tables per class
    would mean a schema migration for every new asset class, which is exactly the
    coupling the provider-adapter design is meant to avoid.
    """

    __tablename__ = "instruments"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(16), nullable=False)
    contract_specs: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    multiplier: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)

    __table_args__ = (
        UniqueConstraint("symbol", "asset_class", name="uq_instruments_symbol_class"),
        CheckConstraint("multiplier > 0", name="ck_instruments_multiplier_positive"),
    )


class Order(AccountScoped, Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), nullable=False)

    side: Mapped[Side] = mapped_column(_enum(Side, "side"), nullable=False)
    order_type: Mapped[OrderType] = mapped_column(_enum(OrderType, "order_type"), nullable=False)
    time_in_force: Mapped[TimeInForce] = mapped_column(
        _enum(TimeInForce, "time_in_force"), nullable=False
    )
    status: Mapped[OrderStatus] = mapped_column(_enum(OrderStatus, "order_status"), nullable=False)

    quantity: Mapped[Quantity] = mapped_column(QuantityColumn(), nullable=False)
    filled_quantity: Mapped[Quantity] = mapped_column(QuantityColumn(), nullable=False)
    limit_price: Mapped[Price | None] = mapped_column(PriceColumn(), nullable=True)
    stop_price: Mapped[Price | None] = mapped_column(PriceColumn(), nullable=True)
    position_id: Mapped[str | None] = mapped_column(String(160), nullable=True)

    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    account: Mapped[Account] = relationship(lazy="raise")
    instrument: Mapped[Instrument] = relationship(lazy="raise")

    __table_args__ = (
        # The blotter query: an account's orders, newest first.
        Index("ix_orders_account_created", "account_id", "created_at_ns"),
        # The engine's working set: resting orders awaiting a market event.
        Index("ix_orders_open", "instrument_id", "status"),
        CheckConstraint("quantity > 0", name="ck_orders_quantity_positive"),
        CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= quantity",
            name="ck_orders_filled_within_quantity",
        ),
        CheckConstraint(
            "(order_type IN ('LIMIT', 'STOP_LIMIT')) = (limit_price IS NOT NULL)",
            name="ck_orders_limit_price_iff_limit_type",
        ),
        CheckConstraint(
            "(order_type IN ('STOP', 'STOP_LIMIT')) = (stop_price IS NOT NULL)",
            name="ck_orders_stop_price_iff_stop_type",
        ),
    )


class Fill(AccountScoped, Base):
    """An execution. Append-only: the authoritative record from which positions derive."""

    __tablename__ = "fills"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), nullable=False, index=True)
    # Denormalised so the tenant predicate has a column on this table to bind to.
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), nullable=False)

    side: Mapped[Side] = mapped_column(_enum(Side, "side"), nullable=False)
    price: Mapped[Price] = mapped_column(PriceColumn(), nullable=False)
    quantity: Mapped[Quantity] = mapped_column(QuantityColumn(), nullable=False)
    fees: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    position_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    executed_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    order: Mapped[Order] = relationship(lazy="raise")
    account: Mapped[Account] = relationship(lazy="raise")
    instrument: Mapped[Instrument] = relationship(lazy="raise")

    __table_args__ = (
        Index("ix_fills_account_executed", "account_id", "executed_at_ns"),
        CheckConstraint("quantity > 0", name="ck_fills_quantity_positive"),
        CheckConstraint("price > 0", name="ck_fills_price_positive"),
    )


class CloseRequest(AccountScoped, Base):
    """The durable record that makes a position close idempotent.

    The order id alone cannot carry this. It is derived from the account and the
    caller's key, so it says nothing about *what* was asked for, and a retry with the
    same key but a different volume is a different intent: replaying the first order
    would silently ignore the new request. The fingerprint of the canonical request sits
    here, next to the order it produced, and a mismatch is a conflict.

    Rows are only written after the close was accepted. A refused or failed request
    records nothing, so a later retry cannot replay a success that never happened.
    """

    __tablename__ = "close_requests"

    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(96), nullable=False)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), nullable=False)
    position_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), nullable=False)
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint("account_id", "idempotency_key", name="uq_close_requests_account_key"),
    )


_LEDGER_ACCOUNTS: Final = tuple(account.value for account in LedgerAccount)
"""The chart of accounts, taken from the domain enum rather than restated here.

Phase 0 duplicated these as string constants in this file. Phase 2 introduced
``tengine.ledger.accounts.LedgerAccount``, which carries the normal-balance rules as
well as the names, so this is now derived from it -- a chart of accounts defined in two
places is one that will eventually disagree with itself.
"""


class LedgerEntry(AccountScoped, Base):
    """Double-entry posting. Append-only -- never updated, never deleted.

    Every transaction writes at least two rows whose debits and credits sum equal.
    ``idempotency_key`` is derived from the originating fill, so a retried post is
    rejected by the unique index rather than double-counted.
    """

    __tablename__ = "ledger_entries"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    txn_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)

    account_type: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    debit: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    credit: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)

    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    account: Mapped[Account] = relationship(lazy="raise")

    __table_args__ = (
        Index("ix_ledger_account_created", "account_id", "created_at_ns"),
        CheckConstraint("debit >= 0 AND credit >= 0", name="ck_ledger_amounts_non_negative"),
        # Exactly one side of each row is populated -- the classic double-entry shape.
        CheckConstraint(
            "(debit = 0) != (credit = 0) OR (debit = 0 AND credit = 0)",
            name="ck_ledger_single_sided",
        ),
        CheckConstraint(
            "account_type IN (" + ", ".join(f"'{name}'" for name in _LEDGER_ACCOUNTS) + ")",
            name="ck_ledger_account_type",
        ),
    )


class AdminAdjustment(AccountScoped, Base):
    """Immutable audit projection of an administrator cash adjustment."""

    __tablename__ = "admin_adjustments"
    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    amount: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(96), nullable=False, unique=True)
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)
    account: Mapped[Account] = relationship(lazy="raise")
    actor: Mapped[User] = relationship(lazy="raise")
    __table_args__ = (
        Index("ix_admin_adjustments_account_created", "account_id", "created_at_ns"),
        CheckConstraint("direction IN ('CREDIT', 'DEBIT')", name="ck_admin_adjustment_direction"),
        CheckConstraint("amount > 0", name="ck_admin_adjustment_amount_positive"),
    )


class WithdrawalRequest(AccountScoped, Base):
    """Durable user withdrawal request and administrator decision lifecycle."""

    __tablename__ = "withdrawal_requests"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    requester_user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    amount: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(96), nullable=False)
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    account: Mapped[Account] = relationship(lazy="raise")
    requester: Mapped[User] = relationship(foreign_keys=[requester_user_id], lazy="raise")
    decision_maker: Mapped[User | None] = relationship(foreign_keys=[decision_by], lazy="raise")

    __table_args__ = (
        Index("ix_withdrawal_account_created", "account_id", "created_at_ns"),
        Index("ix_withdrawal_status_created", "status", "created_at_ns"),
        UniqueConstraint(
            "requester_user_id", "idempotency_key", name="uq_withdrawal_requester_key"
        ),
        CheckConstraint("amount > 0", name="ck_withdrawal_amount_positive"),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'APPROVED', 'REJECTED')",
            name="ck_withdrawal_status",
        ),
    )


class DepositRequest(AccountScoped, Base):
    """Durable user deposit request and administrator decision lifecycle."""

    __tablename__ = "deposit_requests"

    id: Mapped[str] = mapped_column(_ID, primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    requester_user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    amount: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(96), nullable=False)
    created_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    account: Mapped[Account] = relationship(lazy="raise")
    requester: Mapped[User] = relationship(foreign_keys=[requester_user_id], lazy="raise")
    decision_maker: Mapped[User | None] = relationship(foreign_keys=[decision_by], lazy="raise")

    __table_args__ = (
        Index("ix_deposit_account_created", "account_id", "created_at_ns"),
        Index("ix_deposit_status_created", "status", "created_at_ns"),
        UniqueConstraint("requester_user_id", "idempotency_key", name="uq_deposit_requester_key"),
        CheckConstraint("amount > 0", name="ck_deposit_amount_positive"),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'APPROVED', 'REJECTED')",
            name="ck_deposit_status",
        ),
    )


class Position(AccountScoped, Base):
    """Cache derived from ``fills``. Rebuildable; never the source of truth."""

    __tablename__ = "positions"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), primary_key=True)

    quantity: Mapped[Quantity] = mapped_column(QuantityColumn(), nullable=False)
    cost_basis: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    """Total cost of the units held, not an average price.

    Phase 2 stores the total because an average price multiplied back out does not
    reproduce the cash that moved -- see ``tengine.portfolio.positions``. The average is
    derived for display.
    """

    realized_pnl: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    updated_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    account: Mapped[Account] = relationship(lazy="raise")
    instrument: Mapped[Instrument] = relationship(lazy="raise")


class HedgePositionRecord(AccountScoped, Base):
    """Read model for one independent Hedge Mode position; fills remain authoritative."""

    __tablename__ = "hedge_positions"

    position_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), nullable=False)
    quantity: Mapped[Quantity] = mapped_column(QuantityColumn(), nullable=False)
    cost_basis: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    realized_pnl: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    updated_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    account: Mapped[Account] = relationship(lazy="raise")
    instrument: Mapped[Instrument] = relationship(lazy="raise")

    __table_args__ = (
        Index("ix_hedge_positions_account_instrument", "account_id", "instrument_id"),
        CheckConstraint("position_id <> ''", name="ck_hedge_positions_id_nonempty"),
    )


class Balance(AccountScoped, Base):
    """Cache derived from ``ledger_entries``. Rebuildable; never the source of truth."""

    __tablename__ = "balances"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    currency: Mapped[str] = mapped_column(String(8), primary_key=True)
    amount: Mapped[Money] = mapped_column(MoneyColumn(), nullable=False)
    updated_at_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)

    account: Mapped[Account] = relationship(lazy="raise")
