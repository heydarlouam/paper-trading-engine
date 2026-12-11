"""The order id derived from an Idempotency-Key is the idempotency record itself.

Checking that a function returns the same thing twice proves only that it is pure. It does
not prove the contract, because a wrong derivation is also pure. So these tests pin the
contract three ways:

1. The derivation is re-implemented here from its specification, in the test, and compared.
2. A literal id, computed once from the specification and written down, is compared.
3. Properties the contract requires (separation, shape) are checked on their own.

If the namespace, the separator, or the hash ever changes, (1) and (2) fail together, and
the change is then a deliberate, reviewed decision rather than a silent one.
"""

from __future__ import annotations

import uuid

from tengine.api.routers.orders import _order_id_for
from tengine.core.events import AccountId

# The specification, written out independently of the implementation:
#   namespace = uuid5(NAMESPACE_URL, "https://tengine.local/orders/idempotency")
#   id        = uuid5(namespace, f"{account_id}" + "\x1f" + f"{key}").hex
_SPEC_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://tengine.local/orders/idempotency")

# Pinned: computed once from the specification above and fixed here.
PINNED_NAMESPACE = "a519e624-5a14-5489-8b6b-32f802a798cd"
PINNED_ID_ACCT1_KEY1 = "135ee8d78b705984a1f3ce30f9dc4cf0"


def test_the_namespace_matches_the_specification() -> None:
    assert str(_SPEC_NAMESPACE) == PINNED_NAMESPACE


def test_the_id_matches_an_independent_derivation_from_the_specification() -> None:
    account, key = "acct-1", "retry-key-0001"
    independent = uuid.uuid5(_SPEC_NAMESPACE, f"{account}\x1f{key}").hex
    assert _order_id_for(AccountId(account), key) == independent


def test_the_id_matches_the_pinned_literal() -> None:
    assert _order_id_for(AccountId("acct-1"), "retry-key-0001") == PINNED_ID_ACCT1_KEY1


def test_different_keys_or_accounts_name_different_orders() -> None:
    a = _order_id_for(AccountId("acct-1"), "key-aaaa1")
    assert a != _order_id_for(AccountId("acct-1"), "key-bbbb2")
    assert a != _order_id_for(AccountId("acct-2"), "key-aaaa1")


def test_the_separator_prevents_account_and_key_from_running_together() -> None:
    """``("ab", "cd")`` and ``("a", "bcd")`` must name different orders.

    Without the separator both would hash ``"abcd"``. This test fails if it is removed.
    """
    assert _order_id_for(AccountId("ab"), "cdefgh12") != _order_id_for(AccountId("a"), "bcdefgh12")


def test_the_id_has_the_shape_of_every_other_order_id() -> None:
    """Orders elsewhere use ``uuid4().hex``: 32 lowercase hex characters."""
    value = _order_id_for(AccountId("acct-1"), "retry-key-0001")
    assert len(value) == 32
    assert set(value) <= set("0123456789abcdef")
