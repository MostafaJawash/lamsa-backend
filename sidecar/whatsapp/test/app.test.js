import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createApp, createQueue, SendError, MAX_MESSAGE_CHARS } from '../src/app.js';
import { backoff, RECONNECT_MAX_MS, RECONNECT_MIN_MS } from '../src/whatsapp.js';

const TOKEN = 't'.repeat(24);
const PHONE = '+963933123456';

function fakeWa(overrides = {}) {
  const sent = [];
  return {
    sent,
    status: 'connected',
    state() {
      return this.status;
    },
    async send(phone, text) {
      sent.push({ phone, text });
      return 'MSG1';
    },
    ...overrides,
  };
}

async function start(wa, options = {}) {
  const server = createApp({
    wa,
    token: TOKEN,
    queue: createQueue({ minIntervalMs: 0, ...options.queue }),
    sendTimeoutMs: options.sendTimeoutMs ?? 500,
    log: options.log,
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const call = (path, { method = 'GET', body, token = TOKEN, raw } = {}) =>
    fetch(base + path, {
      method,
      headers: { ...(token ? { authorization: `Bearer ${token}` } : {}), 'content-type': 'application/json' },
      body: raw ?? (body === undefined ? undefined : JSON.stringify(body)),
    });
  return { call, close: () => new Promise((resolve) => server.close(resolve)) };
}

const send = (call, body) => call('/send', { method: 'POST', body });

test('refuses to start without a long enough token', () => {
  assert.throws(() => createApp({ wa: fakeWa(), token: 'short', queue: createQueue({ minIntervalMs: 0 }) }));
});

test('every route needs the bearer secret', async () => {
  const { call, close } = await start(fakeWa());
  for (const token of [null, 'wrong'.padEnd(24, 'x'), 'x']) {
    assert.equal((await call('/health', { token })).status, 401);
    assert.equal((await call('/send', { method: 'POST', body: { phone: PHONE, message: 'hi' }, token })).status, 401);
  }
  await close();
});

test('health reports the state', async () => {
  const wa = fakeWa({ health: () => ({ state: 'logged_out', since: 'x' }) });
  const { call, close } = await start(wa);
  const response = await call('/health');
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { state: 'logged_out', since: 'x' });
  await close();
});

test('send delivers the message and returns its id', async () => {
  const wa = fakeWa();
  const { call, close } = await start(wa);
  const response = await send(call, { phone: PHONE, message: 'code 123456' });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { ok: true, message_id: 'MSG1' });
  assert.deepEqual(wa.sent, [{ phone: PHONE, text: 'code 123456' }]);
  await close();
});

test('send validates its input', async () => {
  const wa = fakeWa();
  const { call, close } = await start(wa);
  const bad = [
    {},
    { phone: PHONE },
    { message: 'x' },
    { phone: '963933123456', message: 'x' }, // not E.164 with +
    { phone: '+0933123456', message: 'x' },
    { phone: '+96393312345678901234', message: 'x' },
    { phone: 123, message: 'x' },
    { phone: PHONE, message: '' },
    { phone: PHONE, message: 'x'.repeat(MAX_MESSAGE_CHARS + 1) },
  ];
  for (const body of bad) assert.equal((await send(call, body)).status, 400, JSON.stringify(body));
  assert.equal((await call('/send', { method: 'POST', raw: '{not json' })).status, 400);
  assert.equal((await call('/send', { method: 'POST', raw: JSON.stringify({ phone: PHONE, message: 'x'.repeat(5000) }) })).status, 413);
  assert.deepEqual(wa.sent, []);
  await close();
});

test('a number without WhatsApp is 422 NOT_ON_WHATSAPP', async () => {
  const wa = fakeWa({
    async send() {
      throw new SendError('NOT_ON_WHATSAPP', 422);
    },
  });
  const { call, close } = await start(wa);
  const response = await send(call, { phone: PHONE, message: 'x' });
  assert.equal(response.status, 422);
  assert.deepEqual(await response.json(), { code: 'NOT_ON_WHATSAPP' });
  await close();
});

test('a lost session is 503 DISCONNECTED and nothing is sent', async () => {
  const wa = fakeWa();
  wa.status = 'logged_out';
  const { call, close } = await start(wa);
  const response = await send(call, { phone: PHONE, message: 'x' });
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { code: 'DISCONNECTED' });
  assert.deepEqual(wa.sent, []);
  await close();
});

test('a send that hangs is 504 SEND_TIMEOUT', async () => {
  const wa = fakeWa({ send: () => new Promise(() => {}) });
  const { call, close } = await start(wa, { sendTimeoutMs: 50 });
  const response = await send(call, { phone: PHONE, message: 'x' });
  assert.equal(response.status, 504);
  assert.deepEqual(await response.json(), { code: 'SEND_TIMEOUT' });
  await close();
});

test('unexpected errors are 500 and the log never holds the number or the text', async () => {
  const lines = [];
  const wa = fakeWa({
    async send(phone, text) {
      throw new Error(`failed for ${phone} with ${text}`);
    },
  });
  const { call, close } = await start(wa, { log: (event, fields) => lines.push(JSON.stringify({ event, fields })) });
  const response = await send(call, { phone: PHONE, message: 'code 123456' });
  assert.equal(response.status, 500);
  assert.deepEqual(await response.json(), { code: 'INTERNAL' });
  const logged = lines.join('\n');
  assert.ok(!logged.includes(PHONE) && !logged.includes('123456'));
  await close();
});

test('unknown routes are 404 (after the auth check)', async () => {
  const { call, close } = await start(fakeWa());
  assert.equal((await call('/nope')).status, 404);
  assert.equal((await call('/send')).status, 404); // GET on /send
  await close();
});

test('the queue sends one at a time, in order, with a pause between messages', async () => {
  const events = [];
  const sleeps = [];
  const queue = createQueue({ minIntervalMs: 1500, sleep: async (ms) => sleeps.push(ms) });
  const task = (name, ms) => async () => {
    events.push(`start ${name}`);
    await new Promise((r) => setTimeout(r, ms));
    events.push(`end ${name}`);
    return name;
  };
  const results = await Promise.all([queue.run(task('a', 30)), queue.run(task('b', 1)), queue.run(task('c', 1))]);
  assert.deepEqual(results, ['a', 'b', 'c']);
  assert.deepEqual(events, ['start a', 'end a', 'start b', 'end b', 'start c', 'end c']);
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(sleeps, [1500, 1500, 1500]);
});

test('a failing task does not block the queue, and a full queue says BUSY', async () => {
  const queue = createQueue({ minIntervalMs: 0, maxPending: 2 });
  let release;
  const gate = new Promise((r) => (release = r));
  const first = queue.run(() => gate);
  const second = queue.run(async () => {
    throw new Error('boom');
  });
  await assert.rejects(queue.run(async () => 'third'), { code: 'BUSY', status: 503 });
  release('ok');
  assert.equal(await first, 'ok');
  await assert.rejects(second, /boom/);
  assert.equal(await queue.run(async () => 'after'), 'after');
});

test('reconnect backoff grows and is capped', () => {
  assert.equal(backoff(0), RECONNECT_MIN_MS);
  assert.ok(backoff(3) > backoff(2));
  assert.equal(backoff(50), RECONNECT_MAX_MS);
});
