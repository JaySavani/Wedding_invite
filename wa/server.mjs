// WhatsApp sidecar (Baileys): one linked-device connection per sender account, linked once by QR.
// Local only (127.0.0.1:3001). Called by the Python app, never by the browser directly.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import express from 'express';
import QRCode from 'qrcode';
import pino from 'pino';
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestBaileysVersion, useMultiFileAuthState,
} from 'baileys';

const PORT = 3001;
const AUTH_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), 'auth');
const MIN_GAP_MS = 20000;   // safety gap between two sends from the same number
const MAX_GAP_MS = 40000;
const DAILY_WARN = 120;
const ERROR_WAIT_MS = 8000; // after sending, watch this long for a rejection from WhatsApp
const logger = pino({ level: 'error' });

let waVersion;
const accounts = {}; // id -> {sock, state, qr, me, error, nextAllowed, day, count, sent: Map}

const today = () => new Date().toISOString().slice(0, 10);

async function connect(id) {
  const a = accounts[id];
  waVersion ??= (await fetchLatestBaileysVersion()).version;
  const { state, saveCreds } = await useMultiFileAuthState(path.join(AUTH_DIR, id));
  const sock = makeWASocket({
    auth: state, version: waVersion, logger, browser: Browsers.windows('Invite Sender'),
    markOnlineOnConnect: false, syncFullHistory: false,
    getMessage: async (key) => a.sent.get(key.id),   // lets WhatsApp re-request a message if decryption failed
  });
  a.sock = sock;
  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('connection.update', async (u) => {
    if (u.qr) { a.state = 'qr'; a.qr = await QRCode.toDataURL(u.qr); }
    if (u.connection === 'open') {
      a.state = 'ready'; a.qr = null; a.error = null;
      a.me = sock.user?.id?.split(/[:@]/)[0] || null;
    }
    if (u.connection === 'close') {
      const code = u.lastDisconnect?.error?.output?.statusCode;
      if (code === DisconnectReason.loggedOut) {
        a.state = 'logged_out'; a.error = 'Logged out from phone. Link again.';
        fs.rmSync(path.join(AUTH_DIR, id), { recursive: true, force: true });
        return;
      }
      if (a.stopped) return;
      a.state = 'reconnecting'; a.error = u.lastDisconnect?.error?.message || null;
      setTimeout(() => connect(id).catch((e) => { a.state = 'error'; a.error = e.message; }), code === DisconnectReason.restartRequired ? 0 : 3000);
    }
  });
}

function startAccount(id) {
  if (accounts[id] && accounts[id].state !== 'logged_out') return accounts[id];
  accounts[id] = { state: 'starting', qr: null, me: null, error: null, nextAllowed: 0, day: today(), count: 0, sent: new Map() };
  connect(id).catch((e) => { accounts[id].state = 'error'; accounts[id].error = e.message; });
  return accounts[id];
}

function view(id, a) {
  return { id, state: a.state, me: a.me, error: a.error, sentToday: a.day === today() ? a.count : 0,
           waitSeconds: Math.max(0, Math.ceil((a.nextAllowed - Date.now()) / 1000)), dailyWarn: DAILY_WARN };
}

/** Resolve false if WhatsApp rejects the message (status ERROR) within ERROR_WAIT_MS, true otherwise. */
function watchForRejection(sock, msgId) {
  return new Promise((resolve) => {
    const done = (ok) => { clearTimeout(timer); sock.ev.off('messages.update', onUpdate); resolve(ok); };
    const onUpdate = (updates) => {
      for (const { key, update } of updates) {
        if (key.id !== msgId || update.status === undefined) continue;
        if (update.status === 0) done(false);          // ERROR
        else if (update.status >= 2) done(true);       // SERVER_ACK or later
      }
    };
    const timer = setTimeout(() => done(true), ERROR_WAIT_MS);
    sock.ev.on('messages.update', onUpdate);
  });
}

const app = express();
app.use(express.json());

app.get('/accounts', (_req, res) => res.json(Object.entries(accounts).map(([id, a]) => view(id, a))));

app.post('/accounts', (req, res) => {
  const id = String(req.body.id || '').trim().toLowerCase().replace(/[^a-z0-9_-]/g, '');
  if (!id) return res.status(400).json({ error: 'Account name: use letters/numbers only' });
  res.json(view(id, startAccount(id)));
});

app.get('/accounts/:id', (req, res) => {
  const a = accounts[req.params.id];
  if (!a) return res.status(404).json({ error: 'unknown account' });
  res.json({ ...view(req.params.id, a), qr: a.qr });
});

app.post('/accounts/:id/logout', async (req, res) => {
  const a = accounts[req.params.id];
  if (!a) return res.status(404).json({ error: 'unknown account' });
  a.stopped = true;
  try { await a.sock.logout(); } catch { /* already gone */ }
  fs.rmSync(path.join(AUTH_DIR, req.params.id), { recursive: true, force: true });
  delete accounts[req.params.id];
  res.json({ ok: true });
});

// One send at a time per account, so the safety gap holds even if two requests arrive together.
const queues = {};
app.post('/send', (req, res) => {
  const { account } = req.body;
  queues[account] = (queues[account] || Promise.resolve()).then(() => doSend(req.body, res));
});

async function doSend({ account, phone, files, caption }, res) {
  const a = accounts[account];
  if (!a || a.state !== 'ready') return res.status(409).json({ error: `Sender "${account}" is not connected (${a ? a.state : 'not started'})` });
  if (!/^[6-9]\d{9}$/.test(phone || '')) return res.status(400).json({ error: `Invalid 10-digit number: ${phone}` });
  try {
    const [hit] = await a.sock.onWhatsApp('91' + phone);
    if (!hit?.exists) return res.status(404).json({ error: `+91 ${phone} is not on WhatsApp` });

    const wait = a.nextAllowed - Date.now();
    if (wait > 0) await new Promise((r) => setTimeout(r, wait));

    for (let i = 0; i < files.length; i++) {
      const msg = await a.sock.sendMessage(hit.jid, {
        document: fs.readFileSync(files[i].path), mimetype: 'application/pdf',
        fileName: files[i].name, caption: i === 0 ? caption : undefined,
      });
      a.sent.set(msg.key.id, msg.message);
      if (!(await watchForRejection(a.sock, msg.key.id))) {
        return res.status(502).json({ error: 'WhatsApp rejected the message.', partial: i > 0 });
      }
    }
    if (a.day !== today()) { a.day = today(); a.count = 0; }
    a.count += 1;
    a.nextAllowed = Date.now() + MIN_GAP_MS + Math.random() * (MAX_GAP_MS - MIN_GAP_MS);
    res.json({ ok: true, to: phone, ...view(account, a) });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
}

// Reconnect accounts linked earlier (their auth folders survive restarts).
fs.mkdirSync(AUTH_DIR, { recursive: true });
for (const d of fs.readdirSync(AUTH_DIR)) startAccount(d);

app.listen(PORT, '127.0.0.1', () => console.log(`WhatsApp service on http://127.0.0.1:${PORT}`));
