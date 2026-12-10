# 1,000-tenant load test

This is an acceptance harness, not a claim that the target has already been achieved.
It drives the authenticated read API with one distinct account per virtual user. The
script deliberately refuses to run unless the operator confirms it is not production.

## Prepare an isolated deployment

Use a disposable test environment with the same CPU/memory limits, database profile,
market feed, and storage settings intended for production. Do not point this test at a
production database. Keep TENGINE_SEED_DEPOSIT=0; this profile tests reads and does not
need funded accounts.

Install k6 and set:

```sh
export BASE_URL="https://your-isolated-test-host"
export LOAD_TEST_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export EMAIL_DOMAIN="load.example.com"
export COUNT=1000
```

Provision one account per user:

```sh
python tests/load/provision_users.py
```

The generated tests/load/users.json contains credentials and is git-ignored. Never
commit or reuse these credentials outside the disposable environment.

## Run

```sh
TENGINE_LOAD_TEST_ACK=YES VUS=1000 DURATION=5m \
  k6 run -e BASE_URL="$BASE_URL" -e VUS=1000 -e DURATION=5m tests/load/k6.js
```

The profile logs in each virtual user once, then repeatedly reads its account list,
balances, risk snapshot, and positions. It checks these initial acceptance thresholds:

- HTTP error rate below 1%.
- p95 response latency below 750 ms.
- p99 response latency below 1,500 ms.
- All 1,000 VUs use distinct pre-provisioned accounts.

Record CPU, memory, database connections, database I/O, and event-loop saturation with
the run. Repeat for at least 15 minutes after the five-minute smoke test. A passing run
is evidence only for this read-heavy profile and the exact tested deployment size.

## Not covered by this profile

This script does not yet establish 1,000-user order-write throughput, market-data fanout,
or failover capacity. The current architecture intentionally permits one API process and
one EngineRunner writer; horizontal replicas are not safe. Those write, feed, recovery,
and restart scenarios need separate controlled runs before declaring 1,000-user production
capacity.
