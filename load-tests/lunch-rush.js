// Lunch-rush load test for CampusRun: k6 run load-tests/lunch-rush.js
//
// Each virtual user (a requester) creates an order, waits for the saga to
// reserve the reward (RESERVING -> OPEN), then cancels it and waits for the
// compensating release (CANCELLING -> CANCELLED). Cancelling returns the
// credit, so users can keep ordering for the whole run.
//
// Environment variables (all optional):
//   BASE_HOST   host running the stack          default 127.0.0.1
//   USERS       requester accounts to create    default 200
//   PEAK_VUS    concurrent virtual users        default 100
//   RAMP, HOLD  ramp-up and peak durations      default 1m, 5m
//   POLL_S      status polling interval (s)     default 0.5 (the frontend polls every 1s)
import http from 'k6/http';
import { check, fail, sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const HOST = __ENV.BASE_HOST || '127.0.0.1';
const USER = `http://${HOST}:8000/api/v1/users`;
const SUPPLIER = `http://${HOST}:8001/api/v1/suppliers`;
const ORDER = `http://${HOST}:8003/api/v1/orders`;
const USERS = Number(__ENV.USERS || 200);
const PEAK_VUS = Number(__ENV.PEAK_VUS || 100);
const POLL_S = Number(__ENV.POLL_S || 0.5);
const PASSWORD = 'LoadTest!Passw0rd';
const SAGA_TIMEOUT_MS = 30000;

const orderOpenMs = new Trend('saga_reserve_ms', true);   // create -> OPEN
const orderCancelMs = new Trend('saga_release_ms', true); // cancel -> CANCELLED
const sagaCompleted = new Counter('sagas_completed');
const sagaFailed = new Counter('sagas_failed');

export const options = {
  setupTimeout: '10m',
  stages: [
    { duration: __ENV.RAMP || '1m', target: PEAK_VUS },
    { duration: __ENV.HOLD || '5m', target: PEAK_VUS },
    { duration: '30s', target: 0 },
  ],
  thresholds: {
    'http_req_duration{kind:api}': ['p(95)<500'],
    saga_reserve_ms: ['p(95)<3000'],
    saga_release_ms: ['p(95)<3000'],
    http_req_failed: ['rate<0.01'],
    sagas_failed: ['count<1'],
  },
};

function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
  });
}

const json = (token) => ({
  headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
});

export function setup() {
  // Create requester accounts in batches (password hashing is deliberately slow).
  const run = uuid().slice(0, 8);
  const emails = Array.from({ length: USERS }, (_, i) => `load_${run}_${i}@u.nus.edu`);
  for (let i = 0; i < emails.length; i += 20) {
    http.batch(emails.slice(i, i + 20).map((email) => ['POST', `${USER}/register`,
      JSON.stringify({ email, password: PASSWORD, display_name: email.split('@')[0] }), json()]));
  }
  const tokens = [];
  for (let i = 0; i < emails.length; i += 20) {
    for (const res of http.batch(emails.slice(i, i + 20).map((email) => ['POST', `${USER}/login`,
      JSON.stringify({ email, password: PASSWORD }), json()]))) {
      if (res.status !== 200) fail(`login failed: ${res.status} ${res.body}`);
      tokens.push(res.json('access_token'));
    }
  }
  // Starting credits arrive via user.registered; wait for the last account's.
  for (let i = 0; i < 60; i++) {
    if (http.get(`http://${HOST}:8002/api/v1/credits/me`, json(tokens[tokens.length - 1])).status === 200) break;
    sleep(1);
  }
  const suppliers = http.get(`${SUPPLIER}?page_size=100`, json(tokens[0])).json('items');
  // Prefer a supplier that never closes; otherwise one open for at least 30 more minutes.
  const open = suppliers.filter((s) => s.is_active && s.is_open_now);
  const supplier = open.find((s) => !s.closes_at)
    || open.find((s) => Date.parse(s.closes_at) - Date.now() > 30 * 60 * 1000);
  if (!supplier) fail('no supplier is open long enough right now');
  return { tokens, supplierId: supplier.id, closesAt: supplier.closes_at };
}

function waitFor(token, orderId, wanted) {
  const deadline = Date.now() + SAGA_TIMEOUT_MS;
  while (Date.now() < deadline) {
    sleep(POLL_S);
    const res = http.get(`${ORDER}/${orderId}`, { ...json(token), tags: { kind: 'poll' } });
    const status = res.status === 200 ? res.json('status') : null;
    if (wanted.includes(status)) return status;
  }
  return 'TIMEOUT';
}

export default function (data) {
  const token = data.tokens[(__VU - 1) % data.tokens.length];

  const started = Date.now();
  const created = http.post(ORDER, JSON.stringify({
    supplier_id: data.supplierId,
    item_description: 'Chicken rice',
    delivery_location: 'COM1',
    credit_amount: 1,
    // The API requires the deadline at least 10 minutes before the store closes.
    expires_at: new Date(Math.min(Date.now() + 3600 * 1000,
      data.closesAt ? Date.parse(data.closesAt) - 15 * 60 * 1000 : Infinity)).toISOString(),
  }), { headers: { ...json(token).headers, 'Idempotency-Key': uuid() }, tags: { kind: 'api' } });
  if (!check(created, { 'order accepted': (r) => r.status === 201 || r.status === 202 })) {
    sagaFailed.add(1);
    return;
  }
  const orderId = created.json('id');
  const opened = waitFor(token, orderId, ['OPEN', 'REJECTED', 'EXPIRING', 'EXPIRED']);
  if (opened !== 'OPEN') {
    sagaFailed.add(1, { step: 'reserve', outcome: opened });
    return;
  }
  orderOpenMs.add(Date.now() - started);

  const cancelStarted = Date.now();
  const cancelled = http.post(`${ORDER}/${orderId}/cancel`, null, { ...json(token), tags: { kind: 'api' } });
  check(cancelled, { 'cancel accepted': (r) => r.status === 200 || r.status === 202 });
  const released = waitFor(token, orderId, ['CANCELLED']);
  if (released !== 'CANCELLED') {
    sagaFailed.add(1, { step: 'release', outcome: released });
    return;
  }
  orderCancelMs.add(Date.now() - cancelStarted);
  sagaCompleted.add(1);
  sleep(1); // think time before the next order
}
