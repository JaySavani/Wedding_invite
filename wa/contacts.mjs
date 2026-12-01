// Contact helpers for the WhatsApp sidecar: phone numbers for LID-only contacts, counting and search.
// Pure functions (plus a small file-based LID resolver) so they can be tested without a WhatsApp connection.
import fs from 'node:fs';
import path from 'node:path';

export const userOf = (jid) => String(jid || '').split(/[:@]/)[0];
const INDIAN = /^91[6-9]\d{9}$/;
const real = (t) => (t && /\p{L}/u.test(t) ? String(t).trim() : null);   // a "name" that is only the number is no name
export const norm = (s) => String(s || '').normalize('NFC').replace(/\s+/g, ' ').trim().toLowerCase();

/**
 * Sets `phone` ("91XXXXXXXXXX") on every entry of `list` that has none yet.
 * resolver.pnForLids(lids) -> {lid: pnUser} (Baileys reverse LID mapping); resolver.knownPns(keys) -> Set of keys
 * that are known phone numbers (forward mapping). A key that is neither resolved nor known is a phone only if it
 * looks like an Indian mobile number; otherwise it stays without phone (LID we cannot map yet).
 * Returns the number of entries that got a phone. Never throws: a failing resolver just resolves nothing.
 */
export async function resolvePhones(list, resolver, chunk = 300) {
  const todo = Object.keys(list).filter((k) => !list[k].phone);
  if (!todo.length) return 0;
  const pn = {};
  for (let i = 0; i < todo.length; i += chunk) {
    try { Object.assign(pn, await resolver.pnForLids(todo.slice(i, i + chunk))); } catch { /* tolerate */ }
  }
  let known = new Set();
  try { known = await resolver.knownPns(todo.filter((k) => !pn[k])); } catch { /* tolerate */ }
  let n = 0;
  for (const k of todo) {
    const phone = pn[k] ? userOf(pn[k]) : known.has(k) || INDIAN.test(k) ? k : null;
    if (phone) { list[k].phone = phone; n++; }
  }
  return n;
}

/** Reads Baileys' lid-mapping files of an auth folder directly (offline mode and tests). */
export function fileResolver(dir) {
  const read = (name) => {
    try { return JSON.parse(fs.readFileSync(path.join(dir, `lid-mapping-${name}.json`), 'utf8')); } catch { return null; }
  };
  return {
    pnForLids: async (lids) => Object.fromEntries(lids.map((l) => [l, read(`${l}_reverse`)]).filter(([, v]) => typeof v === 'string')),
    knownPns: async (keys) => new Set(keys.filter((k) => typeof read(k) === 'string')),
  };
}

/** Uses the live socket's LID store (memory cache + same files). `keys` = the auth state's key store. */
export function socketResolver(sock, keys) {
  return {
    pnForLids: async (lids) => {
      const res = await sock.signalRepository.lidMapping.getPNsForLIDs(lids.map((l) => `${l}@lid`));
      return Object.fromEntries((res || []).map(({ lid, pn }) => [userOf(lid), userOf(pn)]));
    },
    knownPns: async (ks) => {
      const got = ks.length ? await keys.get('lid-mapping', ks) : {};
      return new Set(ks.filter((k) => typeof got[k] === 'string'));
    },
  };
}

/** One group per person: same phone (or same LID when there is no phone). */
function groupKey(k, c) { return c.phone || `lid:${k}`; }

/** Number of distinct people with a saved (address-book) name. */
export function countNamed(list) {
  const seen = new Set();
  for (const [k, c] of Object.entries(list || {})) if (real(c.name)) seen.add(groupKey(k, c));
  return seen.size;
}

/**
 * Search contacts of all accounts. sources = [{id, list}].
 * Digits query (>= 2 digits, no letters) matches the phone; otherwise the saved name or the WhatsApp name.
 * Returns up to `limit` {name, waName, phone|null, accounts}, exact/prefix matches first.
 */
export function searchContacts(sources, q, limit = 15) {
  const raw = String(q || '').trim();
  let digits = raw.replace(/\D/g, '');
  const isDigits = !/\p{L}/u.test(raw) && digits.length >= 2;
  if (isDigits) {
    if (digits.length > 10 && digits.startsWith('91')) digits = digits.slice(2);
    else if (digits.length > 10 && digits.startsWith('0')) digits = digits.slice(1);
    else if (raw.startsWith('+') && digits.startsWith('91') && digits.length > 2) digits = digits.slice(2);
  }
  const nq = norm(raw);
  if (!isDigits && [...nq].filter((ch) => /\p{L}|\p{M}/u.test(ch)).length < 2) return [];

  // merge all accounts' entries by person
  const groups = new Map();
  for (const { id, list } of sources) {
    for (const [k, c] of Object.entries(list || {})) {
      const gk = groupKey(k, c);
      let g = groups.get(gk);
      if (!g) groups.set(gk, (g = { phone: c.phone || null, names: [], waNames: [], accounts: [] }));
      const name = real(c.name), wa = real(c.notify || c.verifiedName);
      if (name && !g.names.includes(name)) g.names.push(name);
      if (wa && !g.waNames.includes(wa)) g.waNames.push(wa);
      if (!g.accounts.includes(id)) g.accounts.push(id);
    }
  }

  const rankText = (t) => {
    const n = norm(t);
    if (!n) return 9;
    if (n === nq) return 0;
    if (n.startsWith(nq)) return 1;
    if (n.split(' ').some((w) => w.startsWith(nq))) return 2;
    return n.includes(nq) ? 3 : 9;
  };
  const hits = [];
  for (const g of groups.values()) {
    let rank = 9, name = g.names[0] || null, waName = g.waNames[0] || null;
    if (isDigits) {
      if (!g.phone) continue;
      const national = g.phone.startsWith('91') ? g.phone.slice(2) : g.phone;
      rank = national === digits ? 0 : national.startsWith(digits) ? 1 : g.phone.includes(digits) ? 3 : 9;
    } else {
      // show the name that matched best (accounts may have saved the same person differently)
      for (const n of g.names) { const r = rankText(n); if (r < rank) { rank = r; name = n; } }
      for (const n of g.waNames) { const r = rankText(n); if (r < rank) rank = r; if (r < 9 && rankText(waName) === 9) waName = n; }
    }
    if (rank < 9) hits.push({ rank, name, waName, phone: g.phone, accounts: g.accounts.sort() });
  }
  hits.sort((a, b) => a.rank - b.rank || (!a.name - !b.name) || (!a.phone - !b.phone)
    || String(a.name || a.waName || '').localeCompare(String(b.name || b.waName || '')));
  return hits.slice(0, limit).map(({ rank, ...h }) => h);
}
