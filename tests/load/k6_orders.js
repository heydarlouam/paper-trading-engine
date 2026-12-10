import http from 'k6/http';
import { check, fail, sleep } from 'k6';
import { SharedArray } from 'k6/data';

const base = (__ENV.BASE_URL || '').replace(/\/$/, '');
const vus = Number(__ENV.VUS || 1000);
const duration = __ENV.DURATION || '5m';
const thinkTime = Number(__ENV.THINK_TIME || 5);
const symbol = __ENV.SYMBOL || 'XAUUSD';
const limitPrice = __ENV.LIMIT_PRICE || '0.01';

if (!base) throw new Error('Set BASE_URL to an isolated test deployment.');
if (__ENV.TENGINE_LOAD_TEST_ACK !== 'YES') {
  throw new Error('Set TENGINE_LOAD_TEST_ACK=YES to confirm this is not production.');
}

const users = new SharedArray('load-test-users', () => JSON.parse(open('./users.json')));
if (users.length < vus) {
  throw new Error(`Need at least ${vus} distinct users; users.json contains ${users.length}.`);
}

export const options = {
  scenarios: {
    tenant_order_writes: { executor: 'constant-vus', vus, duration, gracefulStop: '30s' },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<1500', 'p(99)<3000'],
  },
};

let accessToken = '';
let accountId = '';

export default function () {
  const user = users[__VU - 1];
  if (!accessToken) {
    const login = http.post(
      `${base}/auth/login`,
      JSON.stringify({ email: user.email, password: user.password }),
      { headers: { 'Content-Type': 'application/json' }, tags: { endpoint: 'login' } },
    );
    if (!check(login, { 'login succeeded': (r) => r.status === 200 })) {
      fail(`login failed for VU ${__VU}: ${login.status}`);
    }
    accessToken = login.json('access_token');
    const accounts = http.get(`${base}/accounts`, {
      headers: { Authorization: `Bearer ${accessToken}` },
      tags: { endpoint: 'accounts' },
    });
    if (!check(accounts, { 'account list succeeded': (r) => r.status === 200 })) {
      fail(`account list failed for VU ${__VU}: ${accounts.status}`);
    }
    const rows = accounts.json();
    if (!rows || rows.length !== 1) fail(`expected one demo account for VU ${__VU}`);
    accountId = rows[0].id;
  }

  const headers = {
    Authorization: `Bearer ${accessToken}`,
    'Content-Type': 'application/json',
  };
  const placed = http.post(
    `${base}/orders`,
    JSON.stringify({
      account_id: accountId,
      symbol,
      side: 'BUY',
      order_type: 'LIMIT',
      quantity: '0.01',
      time_in_force: 'GTC',
      limit_price: limitPrice,
    }),
    { headers, tags: { endpoint: 'order_submit' } },
  );
  if (!check(placed, { 'order accepted': (r) => r.status === 201 })) {
    fail(`order submit failed for VU ${__VU}: ${placed.status} ${placed.body}`);
  }
  const orderId = placed.json('id');
  if (!orderId) fail(`order response did not contain an id for VU ${__VU}`);

  const cancelled = http.del(`${base}/orders/${orderId}`, null, {
    headers,
    tags: { endpoint: 'order_cancel' },
  });
  check(cancelled, { 'order cancelled': (r) => r.status === 200 });
  sleep(thinkTime);
}
