/**
 * Google Sheet bridge for the Wedding Invite Sender app.
 * Paste into the sheet: Extensions → Apps Script, replace everything, set SECRET, then
 * Deploy → New deployment → Web app (Execute as: Me, Who has access: Anyone).
 * Every tab with "Name" in A1 and the phone in column B is treated as a guest list.
 */
const SECRET = 'PASTE_YOUR_SECRET_KEY_HERE';
const STATUS_HEADERS = ['Status', 'Sent At', 'Invite', 'Sent To', 'Sender']; // columns C..G

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function doGet(e) {
  if (e.parameter.key !== SECRET) return json_({ error: 'bad key' });
  const sheets = {};
  for (const sh of SpreadsheetApp.getActive().getSheets()) {
    const values = sh.getDataRange().getDisplayValues();   // display text keeps phone numbers as typed
    if (!values.length || String(values[0][0]).trim().toLowerCase() !== 'name') continue;
    const guests = [];
    for (let i = 1; i < values.length; i++) {
      const r = values[i];
      const name = String(r[0] || '').trim();
      if (!name) continue;
      guests.push({ row: i + 1, name, phone_raw: String(r[1] || ''), status: String(r[2] || ''), sent_at: String(r[3] || '') });
    }
    sheets[sh.getName()] = guests;
  }
  return json_({ sheets });
}

function doPost(e) {
  const body = JSON.parse(e.postData.contents);
  if (body.key !== SECRET) return json_({ error: 'bad key' });
  const lock = LockService.getScriptLock();
  lock.waitLock(20000);
  try {
    const results = body.marks.map(mark_);
    return json_({ ok: true, results });
  } finally {
    lock.releaseLock();
  }
}

/** Write the Sent columns. Rows may have moved since the app loaded them, so match by name (and phone). */
function mark_(m) {
  const sh = SpreadsheetApp.getActive().getSheetByName(m.sheet);
  if (!sh) return { ok: false, error: 'tab not found: ' + m.sheet };
  const values = sh.getDataRange().getDisplayValues();
  const same = (i) => String(values[i][0]).trim() === m.name;
  const digits = (s) => String(s).replace(/\D/g, '');
  let idx = -1;
  const given = Number(m.row) - 1;
  if (given >= 1 && given < values.length && same(given)) idx = given;
  if (idx < 0) {
    const hits = [];
    for (let i = 1; i < values.length; i++) if (same(i)) hits.push(i);
    idx = hits.find((i) => digits(values[i][1]).includes(m.sent_to)) ?? (hits.length === 1 ? hits[0] : -1);
  }
  if (idx < 0) return { ok: false, error: 'guest not found: ' + m.name };
  sh.getRange(1, 3, 1, STATUS_HEADERS.length).setValues([STATUS_HEADERS]);
  sh.getRange(idx + 1, 3, 1, 5).setValues([['Sent', m.sent_at, m.invite, "'" + m.sent_to, m.sender]]);
  // Name / number edited in the app before sending: the app sends the full new cell text
  // ("original (edited)", or just the number when the cell was empty).
  if (m.name_cell) sh.getRange(idx + 1, 1).setValue(m.name_cell);
  if (m.phone_cell && !digits(values[idx][1]).includes(m.sent_to)) sh.getRange(idx + 1, 2).setValue("'" + m.phone_cell);
  return { ok: true, row: idx + 1 };
}
