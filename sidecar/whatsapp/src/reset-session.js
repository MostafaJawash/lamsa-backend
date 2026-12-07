// `npm run reset-session`: forget the saved WhatsApp login so the next start shows a new QR code.
// Use it after the number was logged out, or to link a different number.

import { rmSync } from 'node:fs';
import { resolve } from 'node:path';

const authDir = resolve(process.env.AUTH_DIR ?? './auth');
rmSync(authDir, { recursive: true, force: true });
console.log(`Removed ${authDir}. Start the sidecar again and scan the QR code.`);
