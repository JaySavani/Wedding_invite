// WhatsApp sidecar (Baileys): one linked-device connection per sender account, linked once by QR.
// Local only (127.0.0.1:3001). Called by the Python app, never by the browser directly.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import express from 'express';
import QRCode from 'qrcode';
import pino from 'pino';
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestBaileysVersion, fetchLatestWaWebVersion, useMultiFileAuthState,
} from 'baileys';
import { countNamed, fileResolver, resolvePhones, searchContacts, socketResolver, userOf } from './contacts.mjs';

const PORT = +process.env.WA_PORT || 3001;
const AUTH_DIR = process.env.WA_AUTH_DIR || path.join(path.dirname(fileURLToPath(import.meta.url)), 'auth');
const OFFLINE = process.env.WA_OFFLINE === '1';   // testing: only load saved contacts, never connect to WhatsApp
const CONTACTS_MAX_AGE_MS = 24 * 60 * 60 * 1000;  // re-download the phone's contacts on connect when older
const MIN_GAP_MS = 5000;    // safety gap between two sends from the same number
const MAX_GAP_MS = 5000;
const DAILY_WARN = 120;
const CANCELLED = 'CANCELLED';
const ERROR_WAIT_MS = 8000; // after sending, watch this long for a rejection from WhatsApp
const logger = pino({ level: 'error' });

let waVersion;
/** WhatsApp refuses old client versions (error 405), so read the current one from web.whatsapp.com. */
async function currentWaVersion() {
  const live = await fetchLatestWaWebVersion().catch(() => null);
  if (live?.isLatest) return live.version;
  return (await fetchLatestBaileysVersion()).version;
}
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

/**
 * Contact names for the number lookup and the name/number suggestions, kept per account in
 * auth/<id>/contacts.json (never committed): {synced, syncedAt, list: {key: {name, notify, verifiedName, phone}}}.
 * "name" = the name saved in the phone's address book (synced from the phone),
 * "notify" = the name the person set on their own WhatsApp (known once they have messaged you),
 * "phone" = "91XXXXXXXXXX" (resolved from the LID mapping for contacts WhatsApp only gives by LID).
 * Keyed by the number ("91XXXXXXXXXX") or, for contacts WhatsApp only gives by LID, by the LID.
 */
const contactsFile = (id) => path.join(AUTH_DIR, id, 'contacts.json');
function loadContacts(id) {
  try { return JSON.parse(fs.readFileSync(contactsFile(id), 'utf8')); } catch { return { synced: false, list: {} }; }
}
function saveContactsSoon(id) {
  const a = accounts[id];
  clearTimeout(a.contactsTimer);
  a.contactsTimer = setTimeout(async () => {
    if (accounts[id] !== a) return;
    await resolveContactPhones(id);
    a.contactsCount = countNamed(a.contacts.list);
    try { fs.writeFileSync(contactsFile(id), JSON.stringify(a.contacts)); } catch { /* logged out meanwhile */ }
  }, 2000);
}
/** Fill in `phone` for entries that have none (LID-only contacts), via the LID store. Never throws. */
async function resolveContactPhones(id) {
  const a = accounts[id];
  const resolver = a.sock && a.keys ? socketResolver(a.sock, a.keys) : fileResolver(path.join(AUTH_DIR, id));
  try { return await resolvePhones(a.contacts.list, resolver); } catch (e) { logger.error({ err: e.message }, 'phone resolve failed'); return 0; }
}
function onContacts(id, list) {
  const a = accounts[id];
  for (const c of list) {
    const keys = [userOf(c.id), userOf(c.phoneNumber), userOf(c.lid)].filter(Boolean);
    const info = {};
    if (c.name) info.name = c.name;
    if (c.notify) info.notify = c.notify;
    if (c.verifiedName) info.verifiedName = c.verifiedName;
    if (!Object.keys(info).length) continue;
    const phone = c.phoneNumber ? userOf(c.phoneNumber) : /@s\.whatsapp\.net$/.test(c.id || '') ? userOf(c.id) : null;
    if (phone) info.phone = phone;
    for (const k of new Set(keys)) a.contacts.list[k] = { ...a.contacts.list[k], ...info };
  }
  saveContactsSoon(id);
}
/**
 * Download the phone's contact list again (WhatsApp only sends it when first linked). On connect this runs
 * when never synced or older than 24 h; `force` (Sync now) always runs. Resolves to the new contact count.
 */
function syncContacts(id, sock, keys, force = false) {
  const a = accounts[id];
  if (!force && a.contacts.syncedAt && Date.now() - a.contacts.syncedAt < CONTACTS_MAX_AGE_MS) return Promise.resolve(a.contactsCount);
  if (a.syncing) return a.syncing;
  a.syncing = (async () => {
    try {
      await keys.set({ 'app-state-sync-version': { critical_unblock_low: null } });   // start from a full snapshot
      await sock.resyncAppState(['critical_unblock_low'], false);
      await new Promise((r) => setTimeout(r, 1500));   // let the buffered contacts.upsert events arrive
      await resolveContactPhones(id);
      a.contacts.synced = true;
      a.contacts.syncedAt = Date.now();
      a.contactsCount = countNamed(a.contacts.list);
      saveContactsSoon(id);
      return a.contactsCount;
    } catch (e) {
      logger.error({ err: e.message }, 'contact sync failed');
      throw e;
    } finally { a.syncing = null; }
  })();
  return a.syncing;
}

async function connect(id) {
  const a = accounts[id];
  waVersion ??= await currentWaVersion();
  const { state, saveCreds } = await useMultiFileAuthState(path.join(AUTH_DIR, id));
  const sock = makeWASocket({
    auth: state, version: waVersion, logger, browser: Browsers.windows('Invite Sender'),
    markOnlineOnConnect: false, syncFullHistory: false,
    mediaCache: a.mediaCache, mediaUploadTimeoutMs: 10 * 60 * 1000,
    getMessage: async (key) => a.sent.get(key.id),   // lets WhatsApp re-request a message if decryption failed
  });
  a.sock = sock;
  a.keys = state.keys;
  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('contacts.upsert', (list) => onContacts(id, list));
  sock.ev.on('contacts.update', (list) => onContacts(id, list));
  sock.ev.on('connection.update', async (u) => {
    if (u.qr) { a.state = 'qr'; a.qr = await QRCode.toDataURL(u.qr); }
    if (u.connection === 'open') {
      a.state = 'ready'; a.qr = null; a.error = null;
      a.me = sock.user?.id?.split(/[:@]/)[0] || null;
      setTimeout(() => { if (a.sock === sock) syncContacts(id, sock, state.keys).catch(() => {}); }, 5000);
    }
    if (u.connection === 'close') {
      const code = u.lastDisconnect?.error?.output?.statusCode;
      if (code === DisconnectReason.loggedOut) {
        a.state = 'logged_out'; a.error = 'Logged out from phone. Link again.';
        fs.rmSync(path.join(AUTH_DIR, id), { recursive: true, force: true });
        return;
      }
      if (a.stopped) return;
      if (code === 405) waVersion = undefined;   // version too old for WhatsApp: fetch the current one on reconnect
      a.state = 'reconnecting'; a.error = u.lastDisconnect?.error?.message || null;
      setTimeout(() => connect(id).catch((e) => { a.state = 'error'; a.error = e.message; }), code === DisconnectReason.restartRequired ? 0 : 3000);
    }
  });
}

function startAccount(id) {
  if (accounts[id] && accounts[id].state !== 'logged_out') return accounts[id];
  accounts[id] = { state: 'starting', qr: null, me: null, error: null, nextAllowed: 0, day: today(), count: 0, sent: new Map(),
                   mediaCache: fileMediaCache(), progress: null, contacts: loadContacts(id) };
  const a = accounts[id];
  a.contactsCount = countNamed(a.contacts.list);
  resolveContactPhones(id).then((n) => {   // older contacts.json: add phones once
    a.contactsCount = countNamed(a.contacts.list);
    if (n) saveContactsSoon(id);
  });
  if (OFFLINE) { a.state = 'offline'; return a; }
  connect(id).catch((e) => { a.state = 'error'; a.error = e.message; });
  return a;
}

function view(id, a) {
  return { id, state: a.state, me: a.me, error: a.error, sentToday: a.day === today() ? a.count : 0,
           waitSeconds: Math.max(0, Math.ceil((a.nextAllowed - Date.now()) / 1000)), dailyWarn: DAILY_WARN,
           progress: a.progress, contactsCount: a.contactsCount || 0, contactsSyncedAt: a.contacts.syncedAt || null,
           contactsSyncing: !!a.syncing };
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

async function doSend({ account, phone, files, caption, minGapMs }, res) {
  const a = accounts[account];
  // optional per-send gap from the app's queue setting (never below 3 s)
  const gap = Number.isFinite(minGapMs) ? Math.max(3000, minGapMs) : null;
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
    a.nextAllowed = Date.now() + (gap ?? MIN_GAP_MS + Math.random() * (MAX_GAP_MS - MIN_GAP_MS));
    a.progress = null;
    res.json({ ok: true, to: phone, sent: done, ...view(account, a) });
  } catch (e) {
    if (done.length) a.nextAllowed = Date.now() + (gap ?? MIN_GAP_MS);   // something went out: keep the safety gap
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

/** Who is this number on WhatsApp? Saved contact name, their own WhatsApp name, About text and photo. */
app.get('/accounts/:id/lookup', async (req, res) => {
  const a = accounts[req.params.id];
  if (!a || a.state !== 'ready') return res.status(409).json({ error: 'Sender not connected' });
  const phone = String(req.query.phone || '').replace(/\D/g, '').slice(-10);
  if (!/^[6-9]\d{9}$/.test(phone)) return res.status(400).json({ error: 'Enter a 10-digit mobile number' });
  const timeout = (p, ms) => Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), ms))]);
  try {
    const [hit] = await timeout(a.sock.onWhatsApp('91' + phone), 10000);
    if (!hit?.exists) return res.json({ phone, exists: false });
    const jid = hit.jid;
    let c = a.contacts.list['91' + phone] || {};
    if (!c.name) {   // newer contacts may only be known by their LID
      const lid = await timeout(a.sock.signalRepository.lidMapping.getLIDForPN(jid), 5000).catch(() => null);
      c = { ...(lid && a.contacts.list[userOf(lid)]), ...c };
    }
    const [photo, status] = await Promise.allSettled([
      timeout(a.sock.profilePictureUrl(jid, 'image').catch(() => a.sock.profilePictureUrl(jid, 'preview')), 8000),   // full size
      timeout(a.sock.fetchStatus(jid), 6000),
    ]);
    const about = status.value?.[0]?.status;
    const real = (t) => (t && /\p{L}/u.test(t) ? t.trim() : null);   // a "name" that is only the number is no name
    res.json({ phone, exists: true, savedName: real(c.name), waName: real(c.notify || c.verifiedName),
               about: String((typeof about === 'string' ? about : about?.status) || '').trim() || null,
               photo: photo.value || null, contactsSynced: !!a.contacts.synced });
  } catch (e) {
    res.status(502).json({ error: e.message });
  }
});

/** Download this account's phone contacts again now. */
app.post('/accounts/:id/contacts/sync', async (req, res) => {
  const a = accounts[req.params.id];
  if (!a || a.state !== 'ready') return res.status(409).json({ error: 'Sender not connected' });
  try {
    const count = await syncContacts(req.params.id, a.sock, a.keys, true);
    res.json({ ok: true, contactsCount: count, contactsSyncedAt: a.contacts.syncedAt || null });
  } catch (e) { res.status(502).json({ error: `Contact sync failed: ${e.message}` }); }
});

/** Suggestions for the name / number fields: saved contacts of all linked numbers (works offline too). */
app.get('/contacts/search', (req, res) => {
  const sources = Object.entries(accounts).map(([id, a]) => ({ id, list: a.contacts?.list }));
  res.json(searchContacts(sources, String(req.query.q || '')));
});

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
