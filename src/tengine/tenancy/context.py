"""Who is asking, and what they are allowed to see.

A ``TenantContext`` is built once per request from the access token and threaded
through everything below it. It is deliberately a *value*, not a global: an implicit
"current tenant" in a module-level variable or a ``ContextVar`` is exactly the thing
that leaks under asyncio, where one task's context can outlive the request that set it
if anything is ever forgotten.

Admins
------
An admin context carries ``is_admin`` and an empty account set, which reads as "no
restriction". That is a real hole and it is meant to be: the leaderboard and the
health endpoints need to aggregate across accounts. It is confined to one flag that
``ScopedRepository`` checks in one place, so the blast radius is a single predicate
rather than a scattering of special cases.
"""

from __future__ import annotations

from dataclasses import dataclass

from tengine.core.events import AccountId

__all__ = ["TenantContext"]


@dataclass(frozen=True, slots=True)
class TenantContext:
    """The identity and reach of whoever is making this request."""

    user_id: str
    account_ids: frozenset[AccountId] = frozenset()
    """Accounts this user owns. Empty for an admin, who is not restricted."""

    is_admin: bool = False

    @classmethod
    def for_user(cls, user_id: str, account_ids: frozenset[AccountId]) -> TenantContext:
        return cls(user_id=user_id, account_ids=account_ids, is_admin=False)

    @classmethod
    def for_admin(cls, user_id: str) -> TenantContext:
        return cls(user_id=user_id, account_ids=frozenset(), is_admin=True)

    @property
    def unrestricted(self) -> bool:
        """Whether queries should skip the tenant predicate entirely."""
        return self.is_admin

    def owns(self, account_id: AccountId) -> bool:
        return self.is_admin or account_id in self.account_ids

    def require(self, account_id: AccountId) -> AccountId:
        """Assert ownership, raising rather than silently returning nothing.

        Used where a caller names an account explicitly. Filtering to an empty result
        would be safe but confusing -- "your order does not exist" is a worse answer
        than "that is not your account" when the order plainly does exist.
        """
        if not self.owns(account_id):
            raise PermissionError(f"account {account_id} does not belong to this user")
        return account_id
