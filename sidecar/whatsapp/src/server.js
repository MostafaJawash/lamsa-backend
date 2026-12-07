// Entry point: `npm start`. Configuration comes from the environment (or a .env file next to
// package.json, loaded with `node --env-file`; see README).

import { mkdirSync, chmodSync } from 'node:fs';
import { resolve } from 'node:path';
import pino from 'pino';
import { createApp, createQueue } from './app.js';
import { createWhatsApp } from './whatsapp.js';

const token = process.env.OTP_WHATSAPP_TOKEN ?? '';
if (token.length < 16) {
  console.error('OTP_WHATSAPP_TOKEN must be set (at least 16 characters) and equal to the backend\'s value.');
  process.exit(1);
}

const port = Number(process.env.PORT ?? 3100);
const host = process.env.HOST ?? '127.0.0.1'; // never expose this to the network
const authDir = resolve(process.env.AUTH_DIR ?? './auth');
const minIntervalMs = Number(process.env.MIN_SEND_INTERVAL_MS ?? 1500);
const sendTimeoutMs = Number(process.env.SEND_TIMEOUT_MS ?? 10000);

mkdirSync(authDir, { recursive: true, mode: 0o700 });
try {
  chmodSync(authDir, 0o700); // no effect on Windows; the folder stays inside your user profile
} catch {
  /* ignore */
}

const log = (event, fields = {}) => console.log(JSON.stringify({ time: new Date().toISOString(), event, ...fields }));
const wa = await createWhatsApp({ authDir, logger: pino({ level: 'silent' }), log });
const server = createApp({ wa, token, queue: createQueue({ minIntervalMs }), sendTimeoutMs, log });

server.listen(port, host, () => log('listening', { host, port }));

async function shutdown() {
  server.close();
  await wa.stop();
  process.exit(0);
}
process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
