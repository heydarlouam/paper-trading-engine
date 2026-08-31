# ADR-0004: Tenant isolation without Row-Level Security

**Status:** Accepted · Phase 0 (enforcement lands in Phase 3)

## Context

The system is genuinely multi-tenant: real user accounts and a public leaderboard.
Cross-account leakage is a real bug, not a hypothetical. PostgreSQL RLS would enforce
isolation inside the database, below any application error. SQLite has no equivalent
(ADR-0001).

## Decision

Shared schema with `account_id` on every tenant-scoped row, and isolation enforced in
the application through four layers:

1. **`ScopedRepository`** — requires a `TenantContext`; every query is filtered by
   `account_id`. The raw `AsyncSession` is not exported outside `persistence/`.
2. **`with_loader_criteria`**, applied per session, auto-appends the tenant predicate
   to every ORM query including relationship loads. This is the closest structural
   analogue to RLS available here.
3. **CI guard** — the build fails if `session.execute` appears outside `persistence/`.
4. **Property test** — over randomised multi-account data, every repository method's
   result set must be a subset of the calling tenant's rows.

`account_id` is denormalised onto `fills` (though reachable via `orders`) so the
predicate always has a local column to bind to.

## Consequences

**What is genuinely lost:** raw SQL written outside the repository layer can still
escape its tenant. Under RLS the database refuses regardless of application bugs.
Layers 3 and 4 make such an escape hard to write by accident and impossible to merge
silently — but they are compensating controls, not an equivalent.

**What is not a concern here:** the classic RLS pitfall, where a superuser database
role silently bypasses every policy, does not apply — SQLite has no role system at all.

Being able to state this tradeoff precisely is worth more than having reflexively
picked the "safer" database and never thought about it.
