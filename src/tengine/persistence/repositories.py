"""Repositories: the only sanctioned way to read tenant data.

An ``AsyncSession`` is never handed above this package. That is the third of the four
compensating controls in ADR-0004, and it is what makes the other three meaningful: a
router that cannot reach a session cannot write a query that forgets to filter.

Every repository here takes a ``TenantContext`` and applies the tenant predicate
*explicitly*, on top of the global hook that already applies it. The duplication is
deliberate. The hook is the strong mechanism because it cannot be forgotten; the
explicit filter is the one a reviewer can see. They fail independently, and tenant
isolation is the single place in this system where one point of failure is not good
enough.

Reads only
----------
Writes to tenant tables happen in ``projections.py``, driven by the engine rather than
by a request. Keeping the two apart means a repository never needs a code path that
crosses accounts, so it never grows one.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.core.events import AccountId, OrderStatus
from tengine.core.fixed import Money, Quantity
from tengine.ledger.accounts import LedgerAccount, balance_of
from tengine.persistence.models import (
    Account,
    AdminAdjustment,
    Balance,
    CloseRequest,
    DepositRequest,
    Fill,
    HedgePositionRecord,
    Instrument,
    LedgerEntry,
    Order,
    Position,
    User,
    WithdrawalRequest,
)
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import bind_tenant, mark_unscoped, tenant_criteria, tenant_of

__all__ = [
    "AccountRepository",
    "AdminRepository",
    "AuthRepository",
    "CloseRequestRepository",
    "InstrumentRepository",
    "LedgerRepository",
    "OrderRepository",
    "PortfolioRepository",
    "RequestRepository",
    "ScopedRepository",
    "UserRepository",
]


class ScopedRepository:
    """Base for repositories restricted to one tenant's rows.

    Constructing one **binds the session** to its tenant, so the global hook is armed
    even if the caller forgot. Re-binding a session to a *different* tenant is refused
    rather than silently allowed: two repositories sharing a session under different
    identities would give one of them the other's predicate, which is the exact failure
    the whole layer exists to prevent.
    """

    __slots__ = ("_session", "_tenant")

    def __init__(self, session: AsyncSession, tenant: TenantContext) -> None:
        existing = tenant_of(session)
        if existing is not None and existing != tenant:
            raise ValueError(
                f"session is already bound to {existing.user_id}; refusing to rebind it "
                f"to {tenant.user_id}. Use one session per request."
            )
        bind_tenant(session, tenant)
        self._session = session
        self._tenant = tenant

    @property
    def tenant(self) -> TenantContext:
        return self._tenant

    def _scoped[S: Select[Any]](self, statement: S) -> S:
        """Narrow a statement to the tenant, on top of what the hook already did."""
        return statement.options(*tenant_criteria(self._tenant))


class UserRepository:
    """Users are not tenant-scoped: authentication happens before a tenant exists."""

    __slots__ = ("_session",)

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def by_email(self, email: str) -> User | None:
        result = await self._session.execute(select(User).where(User.email == email.lower()))
        return result.scalar_one_or_none()

    async def by_id(self, user_id: str) -> User | None:
        result = await self._session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def exists(self, email: str) -> bool:
        return await self.by_email(email) is not None

    def add(self, user: User) -> User:
        self._session.add(user)
        return user


class AccountRepository:
    """Accounts are scoped by *ownership*, not by ``account_id``.

    ``Account`` deliberately does not carry the ``AccountScoped`` mixin: its tenant
    column is its own primary key, not an ``account_id`` foreign key, so the global hook
    has nothing to bind to. Filtering is therefore explicit here, which is why this is
    the one repository whose predicate is worth reading closely.
    """

    __slots__ = ("_session", "_tenant")

    def __init__(self, session: AsyncSession, tenant: TenantContext) -> None:
        bind_tenant(session, tenant)
        self._session = session
        self._tenant = tenant

    async def for_user(self) -> Sequence[Account]:
        statement = select(Account).order_by(Account.name)
        if not self._tenant.unrestricted:
            statement = statement.where(Account.user_id == self._tenant.user_id)
        return (await self._session.execute(statement)).scalars().all()

    async def by_id(self, account_id: AccountId) -> Account | None:
        statement = select(Account).where(Account.id == str(account_id))
        if not self._tenant.unrestricted:
            statement = statement.where(Account.user_id == self._tenant.user_id)
        return (await self._session.execute(statement)).scalar_one_or_none()

    def add(self, account: Account) -> Account:
        self._session.add(account)
        return account


class OrderRepository(ScopedRepository):
    __slots__ = ()

    async def list(
        self,
        *,
        account_id: AccountId | None = None,
        open_only: bool = False,
        limit: int = 100,
    ) -> Sequence[Order]:
        statement = select(Order).order_by(Order.created_at_ns.desc(), Order.id).limit(limit)
        if account_id is not None:
            statement = statement.where(Order.account_id == str(self._tenant.require(account_id)))
        if open_only:
            statement = statement.where(
                Order.status.in_([OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED])
            )
        return (await self._session.execute(self._scoped(statement))).scalars().all()

    async def by_id(self, order_id: str) -> Order | None:
        statement = self._scoped(select(Order).where(Order.id == order_id))
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def fills(
        self, *, account_id: AccountId | None = None, limit: int = 100
    ) -> Sequence[Fill]:
        statement = select(Fill).order_by(Fill.executed_at_ns.desc(), Fill.id).limit(limit)
        if account_id is not None:
            statement = statement.where(Fill.account_id == str(self._tenant.require(account_id)))
        return (await self._session.execute(self._scoped(statement))).scalars().all()

    async def all_fills(self, account_id: AccountId) -> Sequence[Fill]:
        """All executions for one owned account, used for complete lifetime fee totals."""
        statement = (
            select(Fill)
            .where(Fill.account_id == str(self._tenant.require(account_id)))
            .order_by(Fill.executed_at_ns, Fill.id)
        )
        return (await self._session.execute(self._scoped(statement))).scalars().all()


class PortfolioRepository(ScopedRepository):
    __slots__ = ()

    async def positions(self, account_id: AccountId | None = None) -> Sequence[Position]:
        """Open positions. Flat rows are excluded -- a closed position is not a holding."""
        # Compared against Quantity.zero(), not 0: the column's type decorator refuses a
        # bare int, which is the unit safety of `tengine.core.fixed` reaching into the
        # query layer rather than stopping at the object boundary.
        statement = (
            select(Position)
            .where(Position.quantity != Quantity.zero())
            .order_by(Position.instrument_id)
        )
        if account_id is not None:
            statement = statement.where(
                Position.account_id == str(self._tenant.require(account_id))
            )
        return (await self._session.execute(self._scoped(statement))).scalars().all()

    async def hedge_positions(
        self, account_id: AccountId | None = None, *, include_closed: bool = False
    ) -> Sequence[HedgePositionRecord]:
        statement = select(HedgePositionRecord).order_by(
            HedgePositionRecord.account_id,
            HedgePositionRecord.instrument_id,
            HedgePositionRecord.position_id,
        )
        if not include_closed:
            statement = statement.where(HedgePositionRecord.quantity != Quantity.zero())
        if account_id is not None:
            statement = statement.where(
                HedgePositionRecord.account_id == str(self._tenant.require(account_id))
            )
        return (await self._session.execute(self._scoped(statement))).scalars().all()

    async def balances(self, account_id: AccountId) -> Sequence[Balance]:
        statement = self._scoped(
            select(Balance).where(Balance.account_id == str(self._tenant.require(account_id)))
        )
        return (await self._session.execute(statement)).scalars().all()


class LedgerRepository(ScopedRepository):
    __slots__ = ()

    async def entries(
        self,
        account_id: AccountId,
        *,
        limit: int = 200,
    ) -> Sequence[LedgerEntry]:
        statement = self._scoped(
            select(LedgerEntry)
            .where(LedgerEntry.account_id == str(self._tenant.require(account_id)))
            .order_by(LedgerEntry.created_at_ns.desc(), LedgerEntry.id)
            .limit(limit)
        )
        return (await self._session.execute(statement)).scalars().all()

    async def balances(self, account_id: AccountId) -> dict[LedgerAccount, Money]:
        """Balances computed from the entries themselves, not from the cache.

        The ``balances`` table is a cache; this is the authoritative derivation. Both
        exist so the API can serve the cheap one and the tests can prove it right.
        """
        owned = str(self._tenant.require(account_id))
        statement = self._scoped(
            select(
                LedgerEntry.account_type,
                func.sum(LedgerEntry.debit),
                func.sum(LedgerEntry.credit),
            )
            .where(LedgerEntry.account_id == owned)
            .group_by(LedgerEntry.account_type)
        )
        rows = (await self._session.execute(statement)).all()

        totals = {account: Money.zero() for account in LedgerAccount}
        for account_type, debits, credits in rows:
            account = LedgerAccount(account_type)
            # SUM() comes back already typed: the column's TypeDecorator applies to the
            # aggregate too, so these are Money, not raw integers. NULL only appears for
            # a group with no rows, which cannot happen here but costs nothing to guard.
            totals[account] = balance_of(
                account,
                debits=Money.zero() if debits is None else debits,
                credits=Money.zero() if credits is None else credits,
            )
        return totals


class RequestRepository(ScopedRepository):
    """A trader's own deposit and withdrawal requests.

    Separate from ``AdminRepository`` on purpose: the same two tables are read under two
    very different predicates, and keeping them in one class would put an unscoped
    session and a tenant-scoped one one attribute away from each other.
    """

    __slots__ = ()

    async def withdrawals(
        self, account_id: AccountId, *, limit: int = 100
    ) -> Sequence[WithdrawalRequest]:
        statement = self._scoped(
            select(WithdrawalRequest)
            .where(WithdrawalRequest.account_id == str(self._tenant.require(account_id)))
            .order_by(WithdrawalRequest.created_at_ns.desc())
            .limit(limit)
        )
        return (await self._session.execute(statement)).scalars().all()

    async def deposits(
        self, account_id: AccountId, *, limit: int = 100
    ) -> Sequence[DepositRequest]:
        statement = self._scoped(
            select(DepositRequest)
            .where(DepositRequest.account_id == str(self._tenant.require(account_id)))
            .order_by(DepositRequest.created_at_ns.desc())
            .limit(limit)
        )
        return (await self._session.execute(statement)).scalars().all()


class AdminRepository:
    """Cross-tenant reads and writes performed by an administrator.

    Every method here serves an operator acting on accounts they do not own, so the
    session is marked unscoped when the repository is built. That is a deliberate hole
    and it is confined to this class: the architecture guard bans session statements in
    routers, so the privileged queries live in exactly one place where they can be
    read and reviewed as a whole.

    The caller must have checked ``user.is_admin`` first. This class is a query surface,
    not an authorisation boundary, and it does not pretend otherwise.
    """

    __slots__ = ("_session",)

    def __init__(self, session: AsyncSession) -> None:
        mark_unscoped(session)
        self._session = session

    async def users_with_accounts(self) -> Sequence[tuple[User, Account | None]]:
        """List users and optional paper accounts for the administrator console."""
        statement = (
            select(User, Account)
            .outerjoin(Account, Account.user_id == User.id)
            .order_by(User.created_at_ns.desc(), Account.created_at_ns.asc())
        )
        rows = (await self._session.execute(statement)).all()
        return [(row[0], row[1]) for row in rows]

    async def adjustments(self, account_id: str, *, limit: int = 100) -> Sequence[AdminAdjustment]:
        statement = (
            select(AdminAdjustment)
            .where(AdminAdjustment.account_id == account_id)
            .order_by(AdminAdjustment.created_at_ns.desc(), AdminAdjustment.id)
            .limit(limit)
        )
        return (await self._session.execute(statement)).scalars().all()

    async def withdrawals(
        self, *, status: str | None = None, limit: int = 100
    ) -> Sequence[WithdrawalRequest]:
        statement = (
            select(WithdrawalRequest).order_by(WithdrawalRequest.created_at_ns.desc()).limit(limit)
        )
        if status is not None:
            statement = statement.where(WithdrawalRequest.status == status)
        return (await self._session.execute(statement)).scalars().all()

    async def deposits(
        self, *, status: str | None = None, limit: int = 100
    ) -> Sequence[DepositRequest]:
        statement = (
            select(DepositRequest).order_by(DepositRequest.created_at_ns.desc()).limit(limit)
        )
        if status is not None:
            statement = statement.where(DepositRequest.status == status)
        return (await self._session.execute(statement)).scalars().all()

    async def withdrawal(
        self, request_id: str, *, for_update: bool = False
    ) -> WithdrawalRequest | None:
        """One request, optionally locked for the duration of the transaction.

        The row lock is what stops two administrators approving the same withdrawal at
        the same time; on SQLite it is a no-op and the status transitions carry the
        weight, which is why they are written as a state machine rather than a flag.
        """
        statement = select(WithdrawalRequest).where(WithdrawalRequest.id == request_id)
        if for_update:
            statement = statement.with_for_update()
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def deposit(self, request_id: str, *, for_update: bool = False) -> DepositRequest | None:
        statement = select(DepositRequest).where(DepositRequest.id == request_id)
        if for_update:
            statement = statement.with_for_update()
        return (await self._session.execute(statement)).scalar_one_or_none()


class CloseRequestRepository(ScopedRepository):
    """The idempotency records for one tenant's position closes.

    Tenant-scoped like every other user-facing read: a key belongs to one account, and a
    caller must not be able to discover another account's key by guessing it.
    """

    __slots__ = ()

    async def by_key(self, account_id: AccountId, key: str) -> CloseRequest | None:
        owned = str(self._tenant.require(account_id))
        statement = self._scoped(
            select(CloseRequest).where(
                CloseRequest.account_id == owned,
                CloseRequest.idempotency_key == key,
            )
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    def add(
        self,
        *,
        account_id: AccountId,
        key: str,
        instrument_id: str,
        position_id: str | None = None,
        fingerprint: str,
        order_id: str,
        ts_ns: int,
    ) -> CloseRequest:
        """Record a key, its request fingerprint, and the order it produced."""
        row = CloseRequest(
            id=hashlib.sha256(f"{account_id}:{key}".encode()).hexdigest(),
            account_id=str(self._tenant.require(account_id)),
            idempotency_key=key,
            instrument_id=instrument_id,
            position_id=position_id,
            fingerprint=fingerprint,
            order_id=order_id,
            created_at_ns=ts_ns,
        )
        self._session.add(row)
        return row


class InstrumentRepository:
    """Instruments are reference data, shared by every tenant."""

    __slots__ = ("_session",)

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def by_symbol(self, symbol: str) -> Instrument | None:
        statement = select(Instrument).where(
            Instrument.symbol == symbol.upper(), Instrument.is_active
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def active(self) -> Sequence[Instrument]:
        statement = select(Instrument).where(Instrument.is_active).order_by(Instrument.symbol)
        return (await self._session.execute(statement)).scalars().all()


class AuthRepository:
    """Lookups that happen *before* a tenant exists.

    Authentication is a bootstrap problem: resolving which accounts a user owns needs a
    query, but the tenancy hook refuses to run a query on a session with no declared
    scope. Something has to go first, and it is this.

    Collecting those lookups in one named class inside ``persistence`` is what lets the
    architecture guard stay strict: raw session access is banned everywhere else, and
    every pre-tenant query is here, keyed by an id that came out of a signed token.
    """

    __slots__ = ("_session",)

    def __init__(self, session: AsyncSession) -> None:
        mark_unscoped(session)
        self._session = session

    async def user_by_id(self, user_id: str) -> User | None:
        return (
            await self._session.execute(select(User).where(User.id == user_id))
        ).scalar_one_or_none()

    async def user_by_email(self, email: str) -> User | None:
        return (
            await self._session.execute(select(User).where(User.email == email.lower()))
        ).scalar_one_or_none()

    async def email_taken(self, email: str) -> bool:
        return await self.user_by_email(email) is not None

    async def tenant_for(self, user: User) -> TenantContext:
        """The caller's reach: every account they own, or unrestricted for an admin."""
        if user.is_admin:
            return TenantContext.for_admin(user.id)
        rows = await self._session.execute(select(Account.id).where(Account.user_id == user.id))
        return TenantContext.for_user(user.id, frozenset(AccountId(row) for row in rows.scalars()))

    def add(self, *rows: object) -> None:
        self._session.add_all(list(rows))
