"""Automatic tenant filtering, and the repository base that depends on it.

Postgres would do this with row-level security: a policy on the table, enforced by the
database, that no query can forget. SQLite has nothing equivalent, so the predicate
moves up a layer -- and the whole design problem is making it something that *cannot*
be forgotten rather than something a developer is expected to remember.

Two mechanisms, deliberately overlapping
----------------------------------------
1. **A global ``do_orm_execute`` hook** that appends ``account_id IN (...)`` to every
   SELECT through ``with_loader_criteria``. Because it hangs off the session rather
   than the query, it reaches relationship loads and aliased joins too -- the places a
   hand-written filter is most often missed. This is the structural analogue of RLS.
2. **``ScopedRepository``**, which filters explicitly as well. Belt and braces: if the
   hook is ever bypassed, the repository still narrows the query.

Fail closed
-----------
A session with no declared scope **raises** rather than returning unfiltered rows.
Defaulting to "no filter when nobody said otherwise" is the failure mode that matters
here: it turns forgetting to set the tenant -- a silent omission, in one line, in a
dependency -- into a full cross-account data leak that no test would notice. Making it
loud costs one explicit call on the handful of internal sessions that genuinely need to
see everything.

What is still lost against real RLS
-----------------------------------
A raw ``session.execute(text("SELECT ..."))`` bypasses the ORM entirely and therefore
bypasses this. That is exactly what ``ADR-0004`` says the tradeoff is, and why a test
fails the build if raw session access appears outside ``persistence/``. Postgres would
close that hole because the database, not the application, would be enforcing it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria
from sqlalchemy.sql.base import ExecutableOption

from tengine.persistence.models import AccountScoped, Base
from tengine.tenancy.context import TenantContext

__all__ = [
    "SKIP_TENANT_SCOPE",
    "TenantScopeMissing",
    "bind_tenant",
    "mark_unscoped",
    "owned_ids",
    "scoped_models",
    "tenant_criteria",
    "tenant_of",
]

_TENANT_KEY: Final = "tengine.tenant"
_UNSCOPED_KEY: Final = "tengine.unscoped"

SKIP_TENANT_SCOPE: Final = "tengine_skip_tenant_scope"
"""Execution option that bypasses the hook for a single statement.

Used only by ``persistence`` -- the projection writer legitimately reads and writes
across accounts, because it is applying the engine's own output rather than serving a
user. Every use is a hole, so there are as few as possible and they are all in one
package.
"""


class TenantScopeMissing(RuntimeError):
    """Raised when a session runs a query without declaring its tenant scope."""

    def __init__(self) -> None:
        super().__init__(
            "this session has no tenant scope: call bind_tenant(session, tenant) to "
            "restrict it to one user's accounts, or mark_unscoped(session) if it is an "
            "internal session that must see every account. Refusing to run the query "
            "unfiltered, because guessing here leaks other users' data."
        )


def bind_tenant(session: Session | AsyncSession, tenant: TenantContext) -> None:
    """Restrict every subsequent ORM query on this session to ``tenant``'s accounts."""
    session.info[_TENANT_KEY] = tenant
    session.info.pop(_UNSCOPED_KEY, None)


def mark_unscoped(session: Session | AsyncSession) -> None:
    """Declare that this session may see every account.

    For internal sessions only: the projection writer applying engine output, startup
    recovery, and migrations. Never for a session serving a request.
    """
    session.info[_UNSCOPED_KEY] = True
    session.info.pop(_TENANT_KEY, None)


def tenant_of(session: Session | AsyncSession) -> TenantContext | None:
    scope = session.info.get(_TENANT_KEY)
    return scope if isinstance(scope, TenantContext) else None


def _set_postgres_rls_context(session: Session) -> None:
    """Set transaction-local PostgreSQL row-level-security context."""
    if session.get_bind().dialect.name != "postgresql":
        return

    info = session.info
    tenant = info.get(_TENANT_KEY)
    if tenant is None:
        if not info.get(_UNSCOPED_KEY, False):
            raise TenantScopeMissing
        unrestricted = True
        user_id = ""
        account_ids = ""
    elif isinstance(tenant, TenantContext):
        unrestricted = tenant.unrestricted
        user_id = tenant.user_id
        account_ids = (
            ""
            if unrestricted
            else ",".join(sorted(str(account_id) for account_id in tenant.account_ids))
        )
    else:  # pragma: no cover - defensive
        raise TenantScopeMissing

    result = session.connection().execute(
        text(
            "SELECT set_config('tengine.unscoped', :unscoped, true), "
            "set_config('tengine.user_id', :user_id, true), "
            "set_config('tengine.account_ids', :account_ids, true)"
        ),
        {
            "unscoped": "1" if unrestricted else "0",
            "user_id": user_id,
            "account_ids": account_ids,
        },
    )
    result.close()


@event.listens_for(Session, "before_flush")
def _apply_rls_before_flush(session: Session, _flush_context: object, _instances: object) -> None:
    _set_postgres_rls_context(session)


@event.listens_for(Session, "do_orm_execute")
def _apply_tenant_scope(state: ORMExecuteState) -> None:
    """Apply PostgreSQL RLS context and SQLite ORM filtering."""
    _set_postgres_rls_context(state.session)
    if not state.is_select or state.is_column_load:
        return
    if state.execution_options.get(SKIP_TENANT_SCOPE, False):
        return

    info = state.session.info
    tenant = info.get(_TENANT_KEY)
    if tenant is None:
        if info.get(_UNSCOPED_KEY, False):
            return
        raise TenantScopeMissing
    if not isinstance(tenant, TenantContext):  # pragma: no cover - defensive
        raise TenantScopeMissing
    if tenant.unrestricted:
        return
    state.statement = state.statement.options(*tenant_criteria(tenant))


_SCOPED_MODELS: list[type[AccountScoped]] | None = None


def scoped_models() -> Sequence[type[AccountScoped]]:
    """Every mapped class carrying ``AccountScoped``, derived from the registry.

    ``with_loader_criteria`` resolves its lambda against the class it is given, so it
    cannot be pointed at a bare marker mixin -- the mixin has no mapped ``account_id``
    to build an expression from. Applying it once per concrete entity works, and
    deriving the list from the mixin keeps the ergonomics that matter: a new
    tenant-scoped table is still declared by inheriting ``AccountScoped``, with no
    second list to remember to update.

    Computed once, after the models module has finished importing and the registry is
    populated.
    """
    global _SCOPED_MODELS
    if _SCOPED_MODELS is None:
        _SCOPED_MODELS = sorted(
            (
                mapper.class_
                for mapper in Base.registry.mappers
                if issubclass(mapper.class_, AccountScoped)
            ),
            key=lambda model: model.__name__,
        )
    return _SCOPED_MODELS


def tenant_criteria(tenant: TenantContext) -> tuple[ExecutableOption, ...]:
    """Loader criteria restricting every tenant-scoped entity to ``tenant``'s accounts."""
    if tenant.unrestricted:
        return ()

    # A sorted tuple rather than the frozenset: the rendered SQL then depends only on
    # the values and not on set iteration order, which keeps the statement cache
    # effective and the emitted SQL stable enough to assert on.
    allowed: tuple[str, ...] = tuple(sorted(str(account) for account in tenant.account_ids))

    return tuple(
        with_loader_criteria(
            model,
            # ``track_closure_variables=False`` is essential, not tuning. With it on,
            # SQLAlchemy caches the compiled criteria against the lambda's code object
            # and treats the closed-over account list as part of that cache key only if
            # it can track it -- and a silently stale predicate here means one tenant
            # running a query the shape of another's would receive *their* rows. Turning
            # tracking off makes the values ordinary bound parameters, which is both
            # correct and what the isolation tests verify.
            lambda cls: cls.account_id.in_(allowed),
            include_aliases=True,
            track_closure_variables=False,
        )
        for model in scoped_models()
    )


def owned_ids(tenant: TenantContext) -> Sequence[str]:
    """The account ids a tenant may read, as plain strings for use in a predicate."""
    return tuple(sorted(str(account) for account in tenant.account_ids))
