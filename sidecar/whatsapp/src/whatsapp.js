// The WhatsApp session (Baileys, unofficial multi-device protocol).
//
// States: connecting | qr_pending | connected | disconnected (retrying) |
//         logged_out | banned | replaced   (the last three are final: a person has to act)
//
// The login (QR scan) is kept in AUTH_DIR. Treat that folder like a password: whoever has it
// controls the WhatsApp account.

import * as baileys from '@whiskeysockets/baileys';
import qrcode from 'qrcode-terminal';
import { SendError } from './app.js';

const { useMultiFileAuthState, DisconnectReason, Browsers, fetchLatestBaileysVersion } = baileys;
const makeSocket = baileys.default ?? baileys.makeWASocket;

const FINAL = new Map([
  [DisconnectReason.loggedOut, 'logged_out'],
  [DisconnectReason.forbidden, 'banned'],
  [DisconnectReason.connectionReplaced, 'replaced'],
]);

export const RECONNECT_MIN_MS = 1000;
export const RECONNECT_MAX_MS = 60000;

export function backoff(attempt) {
  return Math.min(RECONNECT_MAX_MS, RECONNECT_MIN_MS * 2 ** Math.min(attempt, 10));
}

export async function createWhatsApp({ authDir, logger, log = () => {} }) {
  let state = 'connecting';
  let since = new Date().toISOString();
  let lastError = null;
  let socket = null;
  let attempt = 0;
  let timer = null;
  let stopped = false;

  function setState(next, error = null) {
    if (state !== next) since = new Date().toISOString();
    state = next;
    lastError = error;
    log('state', { state: next, ...(error ? { reason: error } : {}) });
  }

  async function connect() {
    if (stopped) return;
    const { state: auth, saveCreds } = await useMultiFileAuthState(authDir);
    let version;
    try {
      ({ version } = await fetchLatestBaileysVersion());
    } catch {
      version = undefined; // offline lookup failed: use the library's bundled version
    }
    socket = makeSocket({
      auth,
      version,
      logger,
      browser: Browsers.macOS('Lamsa'),
      markOnlineOnConnect: false,
      syncFullHistory: false,
    });
    socket.ev.on('creds.update', saveCreds);
    socket.ev.on('connection.update', ({ connection, lastDisconnect, qr }) => {
      if (qr) {
        setState('qr_pending');
        console.log('\nScan this QR code with WhatsApp on the dedicated phone (Linked devices > Link a device):\n');
        qrcode.generate(qr, { small: true });
      }
      if (connection === 'open') {
        attempt = 0;
        setState('connected');
      } else if (connection === 'connecting' && state !== 'qr_pending') {
        setState('connecting');
      } else if (connection === 'close') {
        const code = lastDisconnect?.error?.output?.statusCode;
        const final = FINAL.get(code);
        if (final) {
          setState(final, `status ${code}`);
          return;
        }
        setState('disconnected', `status ${code ?? 'unknown'}`);
        const delay = backoff(attempt++);
        timer = setTimeout(() => connect().catch((e) => setState('disconnected', e?.name ?? 'Error')), delay);
      }
    });
  }

  await connect();

  return {
    state: () => state,
    health: () => ({ state, since, ...(lastError ? { last_error: lastError } : {}) }),
    async send(phone, text) {
      if (!socket || state !== 'connected') throw new SendError('DISCONNECTED', 503);
      const jid = `${phone.slice(1)}@s.whatsapp.net`;
      const [found] = (await socket.onWhatsApp(jid)) ?? [];
      if (!found?.exists) throw new SendError('NOT_ON_WHATSAPP', 422);
      const sent = await socket.sendMessage(found.jid ?? jid, { text });
      return sent?.key?.id;
    },
    async stop() {
      stopped = true;
      clearTimeout(timer);
      socket?.end?.(undefined);
    },
  };
}
