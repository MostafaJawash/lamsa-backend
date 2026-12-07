// HTTP layer of the sidecar. Knows nothing about Baileys: it talks to a `wa` object
// ({ state(), send(phone, text) }), so it is tested with a fake (test/app.test.js).
//
//   POST /send    {"phone": "+963...", "message": "..."}
//        200 {"ok": true, "message_id": "..."}
//        400 BAD_REQUEST | 401 UNAUTHORIZED | 413 | 422 NOT_ON_WHATSAPP
//        503 DISCONNECTED | BUSY | 504 SEND_TIMEOUT
//   GET  /health  {"state": "connected" | "connecting" | "qr_pending" | "logged_out" | ...}
//
// Every request needs `Authorization: Bearer <OTP_WHATSAPP_TOKEN>`. Phone numbers and message
// texts are never logged (they hold the codes).

import http from 'node:http';
import { timingSafeEqual } from 'node:crypto';

export const MAX_BODY_BYTES = 4096;
export const MAX_MESSAGE_CHARS = 1000;
export const MAX_QUEUE = 20;
export const PHONE_PATTERN = /^\+[1-9]\d{6,14}$/;

export class SendError extends Error {
  constructor(code, status) {
    super(code);
    this.code = code;
    this.status = status;
  }
}

// One message at a time with a pause between messages, so a burst of requests never becomes a
// burst of WhatsApp messages from the number (that is what gets numbers banned).
export function createQueue({ minIntervalMs, maxPending = MAX_QUEUE, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) }) {
  let tail = Promise.resolve();
  let pending = 0;
  return {
    get pending() {
      return pending;
    },
    run(task) {
      if (pending >= maxPending) return Promise.reject(new SendError('BUSY', 503));
      pending += 1;
      const result = tail.then(task);
      tail = result.then(
        () => sleep(minIntervalMs),
        () => sleep(minIntervalMs),
      ).finally(() => {
        pending -= 1;
      });
      return result;
    },
  };
}

function reply(res, status, body) {
  const text = JSON.stringify(body);
  res.writeHead(status, {
    'content-type': 'application/json',
    'content-length': Buffer.byteLength(text),
    ...(status === 413 ? { connection: 'close' } : {}),
  });
  res.end(text);
}

function authorized(req, token) {
  const header = req.headers.authorization ?? '';
  const given = Buffer.from(header);
  const expected = Buffer.from(`Bearer ${token}`);
  return given.length === expected.length && timingSafeEqual(given, expected);
}

function readJson(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        if (size - chunk.length <= MAX_BODY_BYTES) reject(new SendError('PAYLOAD_TOO_LARGE', 413));
        chunks.length = 0; // keep draining (the answer goes out first, then the connection closes)
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')));
      } catch {
        reject(new SendError('BAD_REQUEST', 400));
      }
    });
    req.on('error', () => reject(new SendError('BAD_REQUEST', 400)));
  });
}

export function createApp({ wa, token, queue, sendTimeoutMs = 10000, log = () => {} }) {
  if (!token || token.length < 16) throw new Error('token must be at least 16 characters');

  async function send(req, res) {
    const body = await readJson(req);
    const { phone, message } = body ?? {};
    if (typeof phone !== 'string' || !PHONE_PATTERN.test(phone)) throw new SendError('BAD_REQUEST', 400);
    if (typeof message !== 'string' || message.length === 0 || message.length > MAX_MESSAGE_CHARS) {
      throw new SendError('BAD_REQUEST', 400);
    }
    if (wa.state() !== 'connected') throw new SendError('DISCONNECTED', 503);

    const messageId = await queue.run(async () => {
      // The session can drop while the message waited in the queue.
      if (wa.state() !== 'connected') throw new SendError('DISCONNECTED', 503);
      let timer;
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new SendError('SEND_TIMEOUT', 504)), sendTimeoutMs);
      });
      try {
        return await Promise.race([wa.send(phone, message), timeout]);
      } finally {
        clearTimeout(timer);
      }
    });
    log('sent', { message_id: messageId });
    reply(res, 200, { ok: true, message_id: messageId ?? null });
  }

  return http.createServer(async (req, res) => {
    try {
      const path = new URL(req.url, 'http://localhost').pathname;
      if (!authorized(req, token)) throw new SendError('UNAUTHORIZED', 401);
      if (req.method === 'GET' && path === '/health') {
        reply(res, 200, wa.health ? wa.health() : { state: wa.state() });
      } else if (req.method === 'POST' && path === '/send') {
        await send(req, res);
      } else {
        throw new SendError('NOT_FOUND', 404);
      }
    } catch (error) {
      if (error instanceof SendError) {
        reply(res, error.status, { code: error.code });
      } else if (error?.code === 'NOT_ON_WHATSAPP') {
        reply(res, 422, { code: 'NOT_ON_WHATSAPP' });
      } else {
        log('error', { error: error?.name ?? 'Error' }); // class name only: messages can hold numbers
        reply(res, 500, { code: 'INTERNAL' });
      }
    }
  });
}
