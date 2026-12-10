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
k6 run -e TENGINE_LOAD_TEST_ACK=YES -e BASE_URL="$BASE_URL" -e VUS=1000 -e DURATION=5m tests/load/k6.js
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

## Order-write profile

Use a separate disposable deployment for order-write testing. Set
`TENGINE_SEED_DEPOSIT=100000`, `TENGINE_FEED=none`, and
`TENGINE_INTERNAL_MATCHING=0` before provisioning users. This funds only the isolated
load-test accounts and keeps their low-priced limit orders resting until the script
cancels them. Never use this profile against production.

Run the authenticated submit/cancel loop:

```sh
k6 run -e TENGINE_LOAD_TEST_ACK=YES -e BASE_URL="$BASE_URL" \
  -e VUS=1000 -e DURATION=5m tests/load/k6_orders.js
```

The write profile uses a small valid XAUUSD limit order, waits for the API's durable
acceptance, and then cancels it. Its initial thresholds are a request error rate below
1%, p95 latency below 1.5 seconds, and p99 below 3 seconds. Tune think time only when
recording the workload profile; record the actual order/cancel rate and database
resource use alongside latency.

## Not covered by these profiles

The read and order-write profiles do not establish market-data fanout, feed recovery,
process restart during an in-flight financial event, or failover capacity. The current architecture intentionally permits one API process and
one EngineRunner writer; horizontal replicas are not safe. Those write, feed, recovery,
and restart scenarios need separate controlled runs before declaring 1,000-user production
capacity.
