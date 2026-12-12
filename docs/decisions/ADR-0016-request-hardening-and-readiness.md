# ADR-0016 — Request hardening in the edge, and a readiness split from liveness

Status: accepted (Phase 1, 2026-12-12)

## Context

The audit found three gaps in the HTTP surface, and one operational gap beside them:

* no rate limiting of any kind (F-09). Sign-in and order placement were unbounded;
* no request body ceiling, so a large upload was read into memory before any handler
  could decide it was unwanted;
* no defensive response headers, and no `Content-Security-Policy`, on a dashboard that
  the API serves itself;
* `/health` mixed liveness with feed diagnostics (F-10). It answered `ok` while the
  writer task was dead, which is the one state a load balancer must not send traffic to.

## Decision

**Rate limiting lives in middleware, keyed per account where possible.** A fixed-window
counter per `(group, identity)` group; identity is the authenticated account, or the
client address when no valid access token is present. Groups are `auth`, `admin`,
`trade` and `general`, so the budgets can be tuned apart. `429` carries `Retry-After`
and a machine-readable `limit_group`.

**The counters are process-local, and that is correct for this architecture.** The
deployment is one API process holding `EngineState` in memory (ADR-0009), and the
PostgreSQL advisory lock refuses a second writer (ADR-0014). A process-local counter is
therefore a complete answer here — not because distributed state is hard, but because
there is no second process to share it with.

**Body size is enforced twice**: on the declared `Content-Length` (so an oversized
upload is refused without being read) and on the receive stream (so a chunked request
cannot bypass the check by declaring nothing). `413` closes the connection.

**Security headers are attached outermost**, so the `413` and `429` responses carry them
too. The CSP is written for this bundle: `script-src 'self'` because the built bundle
has no inline script, `style-src 'self' 'unsafe-inline'` because React writes inline
`style` attributes, and `connect-src` permits only `'self'` plus this request's
validated WebSocket origin (`ws://<host>` over HTTP or `wss://<host>` over HTTPS).
It does not permit arbitrary `ws:` or `wss:` destinations.

HSTS is opt-in via `TENGINE_HSTS=1` and is emitted only for a direct HTTPS request or
when `X-Forwarded-Proto: https` comes from a peer listed in
`TENGINE_TRUSTED_PROXIES`. The trusted-proxy list is empty by default, so an
untrusted client cannot assert HTTPS by supplying that header. The HSTS header contains
`max-age` only; it deliberately omits `includeSubDomains` because this service cannot
assert that every subdomain also serves HTTPS.

**Readiness is a separate endpoint.** `/health` keeps its existing shape for existing
consumers and stays a liveness/diagnostics answer. `/readyz` checks the three things a
request actually needs — a usable database connection, an open and writable journal, and
a running writer task — and answers `503` when any of them fails. A market feed is
reported but never required, because `TENGINE_FEED=none` is a supported deployment and
tying readiness to a venue's uptime would make an outage of theirs look like one of ours.

## Review amendments (same phase)

Five corrections came out of review, and each one replaced a weaker rule:

1. **The bucket table is hard-bounded.** `max_keys` was checked before adding a bucket
   but nothing stopped the add when every window was live, so a flood of novel addresses
   still grew the table. The bound is now enforced: with no expired window to reclaim, a
   new identity is refused (`429`, `Retry-After` set to when the oldest window expires).
   Refusing was chosen over evicting because eviction lets a caller erase its own usage
   by rotating identity — the bypass this control exists to prevent. Existing clients
   are unaffected, so saturation costs callers the table has never seen.
2. **HSTS no longer commits subdomains.** `includeSubDomains` binds every subdomain of
   the host to HTTPS; this service has no way to know that they all serve it.
3. **A forwarded scheme is believed only from a trusted peer.** `X-Forwarded-Proto` is
   client-supplied, so it is honoured only when the direct peer is in
   `TENGINE_TRUSTED_PROXIES` (empty by default). Otherwise the request is treated as
   plain HTTP and no HSTS is emitted.
4. **Readiness asks the journal, not the filesystem's permission bits.** `os.access`
   cannot see a closed descriptor, and it says nothing about the handle this process
   actually holds. `EventJournal.readiness()` checks that the handle is open, that
   `fstat` succeeds on it, and that the path can still be opened for append — without
   appending anything, so `last_seq` and the file contents are unchanged. A probe that
   wrote a record would corrupt the sequence it is measuring.
5. **The policy names one WebSocket origin.** `connect-src 'self' ws: wss:` allowed a
   connection to any WebSocket endpoint anywhere. It now carries
   `ws://<host>` (or `wss://`) derived from the request's Host, which is validated first;
   an unusable Host falls back to `'self'` alone.

Also tightened: rate-limit classification is by **method**, not by an allow-list of
known paths, so deposit requests, withdrawals, protection changes and administrator
financial actions cannot fall into the read budget. A test derives the classification
check from the application's OpenAPI document.

## Consequences

* Limits are per process. A horizontally scaled deployment would enforce N times the
  configured limit; that deployment does not exist, and creating it would break the
  single-writer guarantee first.
* Anonymous budgets are shared by everyone behind one address. That is the standard
  limitation of address-keyed limiting, and it is why the authenticated groups are keyed
  by account instead.
* A fixed window allows a burst across a boundary. Accepting that keeps memory O(clients)
  rather than O(requests), and the threat here is bulk abuse, not a shaped burst.
* `Retry-After` is why the limiter returns a wait rather than a boolean: a client told
  only "no" retries immediately and stays blocked.
* The defaults are deliberately generous (1200/600/300/240 per minute) so a shared demo
  and the automated suite are not throttled. An internet-facing deployment should lower
  the `auth` budget to the 20–60 range; that is a deployment decision, documented in
  `.env.example`, not something the code can guess.
