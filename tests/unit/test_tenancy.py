"""Tenant context and the scoping machinery."""

from __future__ import annotations

import pytest

from tengine.core.events import AccountId
from tengine.persistence.models import (
    Account,
    AccountScoped,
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
from tengine.tenancy.scoping import owned_ids, scoped_models, tenant_criteria

ALICE = AccountId("acct-alice")
BOB = AccountId("acct-bob")


class TestTenantContext:
    def test_a_user_owns_their_accounts(self) -> None:
        tenant = TenantContext.for_user("u1", frozenset({ALICE}))
        assert tenant.owns(ALICE)
        assert not tenant.owns(BOB)

    def test_an_admin_owns_everything(self) -> None:
        admin = TenantContext.for_admin("root")
        assert admin.owns(ALICE)
        assert admin.unrestricted

    def test_a_user_is_restricted(self) -> None:
        assert not TenantContext.for_user("u1", frozenset({ALICE})).unrestricted

    def test_require_raises_rather_than_returning_nothing(self) -> None:
        """'That is not your account' beats 'your order does not exist' when it does."""
        tenant = TenantContext.for_user("u1", frozenset({ALICE}))
        with pytest.raises(PermissionError, match="does not belong"):
            tenant.require(BOB)

    def test_require_returns_the_id_when_owned(self) -> None:
        tenant = TenantContext.for_user("u1", frozenset({ALICE}))
        assert tenant.require(ALICE) == ALICE

    def test_a_context_is_immutable(self) -> None:
        """It is threaded through a whole request; a mutable one could be widened."""
        tenant = TenantContext.for_user("u1", frozenset({ALICE}))
        with pytest.raises((AttributeError, TypeError)):
            tenant.account_ids = frozenset({BOB})  # type: ignore[misc]

    def test_a_user_with_no_accounts_owns_nothing(self) -> None:
        """Importantly *not* the same as an admin, whose set is also empty."""
        tenant = TenantContext.for_user("u1", frozenset())
        assert not tenant.owns(ALICE)
        assert not tenant.unrestricted


class TestScopedModels:
    def test_every_model_with_an_account_id_is_scoped(self) -> None:
        """The list is derived from the mixin, so this is really asserting that nobody
        added a tenant table and forgot to inherit it."""
        assert set(scoped_models()) == {
            Balance,
            Fill,
            HedgePositionRecord,
            LedgerEntry,
            Order,
            Position,
            AdminAdjustment,
            CloseRequest,
            DepositRequest,
            WithdrawalRequest,
        }

    @pytest.mark.parametrize(
        "model",
        [
            Order,
            Fill,
            HedgePositionRecord,
            LedgerEntry,
            Position,
            Balance,
            AdminAdjustment,
            DepositRequest,
            WithdrawalRequest,
        ],
    )
    def test_scoped_models_carry_the_mixin(self, model: type) -> None:
        assert issubclass(model, AccountScoped)

    @pytest.mark.parametrize("model", [User, Account, Instrument])
    def test_reference_tables_are_not_scoped(self, model: type) -> None:
        """``Account``'s tenant column is its own primary key, so the hook has nothing
        to bind to; it is filtered explicitly in ``AccountRepository`` instead. ``User``
        and ``Instrument`` are genuinely not tenant data."""
        assert not issubclass(model, AccountScoped)


class TestCriteria:
    def test_a_restricted_tenant_gets_one_criterion_per_model(self) -> None:
        tenant = TenantContext.for_user("u1", frozenset({ALICE}))
        assert len(tenant_criteria(tenant)) == len(scoped_models())

    def test_an_admin_gets_none(self) -> None:
        assert tenant_criteria(TenantContext.for_admin("root")) == ()

    def test_owned_ids_are_sorted(self) -> None:
        """Stable ordering keeps the rendered SQL stable and the statement cache warm."""
        tenant = TenantContext.for_user("u1", frozenset({BOB, ALICE}))
        assert owned_ids(tenant) == ("acct-alice", "acct-bob")
