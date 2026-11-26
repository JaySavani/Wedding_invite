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
const MIN_GAP_MS = 5000;    // safety gap between two sends from the same number
const MAX_GAP_MS = 5000;
const DAILY_WARN = 120;
const CANCELLED = 'CANCELLED';
const ERROR_WAIT_MS = 8000; // after sending, watch this long for a rejection from WhatsApp
const logger = pino({ level: 'error' });

let waVersion;
const accounts = {}; // id -> {sock, state, qr, me, error, nextAllowed, day, count, sent: Map}

const today = () => new Date().toISOString().slice(0, 10);

/**
 * Remembers an uploaded file (e.g. the Sangeet PDF, the same for every guest), so the next guest reuses
 * the upload instead of sending the 12 MB again. Baileys keys it "document:<path>". An entry is dropped
 * if the file changed on disk or is older than CACHE_TTL_MS.
 */
const CACHE_TTL_MS = 6 * 60 * 60 * 1000;
function fileMediaCache() {
  const m = new Map();
  const mtime = (key) => { try { return fs.statSync(key.slice(key.indexOf(':') + 1)).mtimeMs; } catch { return -1; } };
  return {
    get: (key) => {
      const e = m.get(key);
      if (!e) return undefined;
      if (Date.now() - e.at > CACHE_TTL_MS || e.mtime !== mtime(key)) { m.delete(key); return undefined; }
      return e.value;
    },
    set: (key, value) => { m.set(key, { value, at: Date.now(), mtime: mtime(key) }); },
    del: (key) => { m.delete(key); },
    flushAll: () => m.clear(),
  };
}

async function connect(id) {
  const a = accounts[id];
  waVersion ??= (await fetchLatestBaileysVersion()).version;
  const { state, saveCreds } = await useMultiFileAuthState(path.join(AUTH_DIR, id));
  const sock = makeWASocket({
    auth: state, version: waVersion, logger, browser: Browsers.windows('Invite Sender'),
    markOnlineOnConnect: false, syncFullHistory: false,
    mediaCache: a.mediaCache, mediaUploadTimeoutMs: 10 * 60 * 1000,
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
  accounts[id] = { state: 'starting', qr: null, me: null, error: null, nextAllowed: 0, day: today(), count: 0, sent: new Map(),
                   mediaCache: fileMediaCache(), progress: null };
  connect(id).catch((e) => { accounts[id].state = 'error'; accounts[id].error = e.message; });
  return accounts[id];
}

function view(id, a) {
  return { id, state: a.state, me: a.me, error: a.error, sentToday: a.day === today() ? a.count : 0,
           waitSeconds: Math.max(0, Math.ceil((a.nextAllowed - Date.now()) / 1000)), dailyWarn: DAILY_WARN,
           progress: a.progress };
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
  // Strict order: text message first, then each PDF in the order given (wedding, then Sangeet).
  // Each part is awaited (upload included) and confirmed before the next one starts.
  const parts = [];
  if (caption && caption.trim()) parts.push({ label: 'Message', content: { text: caption } });
  for (const f of files || []) {
    // reusable files (Sangeet) go by path so Baileys can cache the upload; personalized ones by bytes
    const document = f.reuse ? { url: f.path } : fs.readFileSync(f.path);
    parts.push({ label: f.label || f.name, reuse: !!f.reuse,
                 content: { document, mimetype: 'application/pdf', fileName: f.name } });
  }
  if (!parts.length) return res.status(400).json({ error: 'Nothing to send: choose message, wedding or Sangeet.' });
  const done = [];
  const setProgress = (step, state) => { a.progress = { to: phone, step, total: parts.length, done: [...done],
                                                         label: parts[step]?.label, state, since: Date.now() }; };
  // Cancel: rejects `cancelled`. Every wait below races against it. A PDF is only delivered after its
  // upload finishes, so cancelling during the upload throws before delivery and that PDF never arrives.
  let cancel, isCancelled = false;
  const cancelled = new Promise((_, reject) => { cancel = () => { isCancelled = true; reject(new Error(CANCELLED)); }; });
  cancelled.catch(() => {});
  a.cancelSend = cancel;
  const orCancel = (p) => Promise.race([p, cancelled]);
  const upload = (file, opts) => orCancel(a.sock.waUploadToServer(file, opts));
  try {
    setProgress(0, 'checking number');
    const [hit] = await orCancel(a.sock.onWhatsApp('91' + phone));
    if (!hit?.exists) return res.status(404).json({ error: `+91 ${phone} is not on WhatsApp` });

    const wait = a.nextAllowed - Date.now();
    if (wait > 0) { setProgress(0, 'waiting'); await orCancel(new Promise((r) => setTimeout(r, wait))); }

    for (let i = 0; i < parts.length; i++) {
      if (isCancelled) throw new Error(CANCELLED);   // cancel pressed while the previous part went out
      const cached = parts[i].reuse && a.mediaCache.get('document:' + parts[i].content.document.url);
      setProgress(i, parts[i].content.text ? 'sending' : cached ? 'sending (already uploaded)' : 'uploading');
      const msg = await a.sock.sendMessage(hit.jid, parts[i].content, { upload });
      a.sent.set(msg.key.id, msg.message);
      if (!(await watchForRejection(a.sock, msg.key.id))) {
        return res.status(502).json({ error: `WhatsApp rejected: ${parts[i].label}.`, sent: done });
      }
      done.push(parts[i].label);
    }
    if (a.day !== today()) { a.day = today(); a.count = 0; }
    a.count += 1;
    a.nextAllowed = Date.now() + MIN_GAP_MS + Math.random() * (MAX_GAP_MS - MIN_GAP_MS);
    a.progress = null;
    res.json({ ok: true, to: phone, sent: done, ...view(account, a) });
  } catch (e) {
    if (done.length) a.nextAllowed = Date.now() + MIN_GAP_MS;   // something went out: keep the safety gap
    if (e.message === CANCELLED) {
      return res.status(409).json({ cancelled: true, sent: done,
        error: done.length ? `Cancelled. Already sent before cancel: ${done.join(', ')}.` : 'Cancelled. Nothing was sent.' });
    }
    res.status(500).json({ error: done.length ? `${e.message} (already sent: ${done.join(', ')})` : e.message, sent: done });
  } finally {
    a.progress = null;
    a.cancelSend = null;
  }
}

app.post('/accounts/:id/cancel', (req, res) => {
  const a = accounts[req.params.id];
  if (!a?.cancelSend) return res.json({ ok: false, error: 'Nothing is being sent right now.' });
  a.cancelSend();
  res.json({ ok: true });
});

// Reconnect accounts linked earlier (their auth folders survive restarts).
fs.mkdirSync(AUTH_DIR, { recursive: true });
for (const d of fs.readdirSync(AUTH_DIR)) startAccount(d);

app.listen(PORT, '127.0.0.1', () => console.log(`WhatsApp service on http://127.0.0.1:${PORT}`));
