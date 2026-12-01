"""Guest list: read guests and mark them as sent.

Source is the Google Sheet when private/secrets.json has a gsheet_url, otherwise the local Excel file.
"""
import csv
import json
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import openpyxl

APP = Path(__file__).parent
SECRETS = APP / "private" / "secrets.json"
STATUS_HEADERS = ["Status", "Sent At", "Invite", "Sent To", "Sender"]  # columns C..G
STATUS_COL = 3
PENDING = APP / "pending_marks.csv"   # marks not yet written (Excel open / no internet)
SENT_LOG = APP / "sent_log.csv"
SENT_LOG_UNSAVED = APP / "sent_log_unsaved.csv"   # sends logged while sent_log.csv was locked       # permanent record of every successful send
FIELDS = ["sheet", "row", "name", "sent_at", "invite", "sent_to", "sender", "name_cell", "phone_cell"]


class MarkFailed(Exception):
    """The sheet was reachable but the guest row could not be found; retrying will not help."""


# ---------- phone numbers ----------

def normalize_phone(raw) -> str | None:
    """Return a valid 10-digit Indian mobile number, or None."""
    if raw is None:
        return None
    if isinstance(raw, float):
        raw = str(int(raw))
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if re.fullmatch(r"[6-9]\d{9}", digits) else None


def phone_options(raw) -> list[str]:
    """A cell may hold several numbers separated by / , ; — return every valid one, in order."""
    if raw is None:
        return []
    if isinstance(raw, (int, float)):
        one = normalize_phone(float(raw))
        return [one] if one else []
    found = []
    for part in re.split(r"[/,;|\n()]+", str(raw)):   # "( )": a number added later in brackets
        p = normalize_phone(part)
        if p and p not in found:
            found.append(p)
    return found


# ---------- source selection ----------

def _secrets() -> dict:
    return json.loads(SECRETS.read_text(encoding="utf-8")) if SECRETS.exists() else {}


def source() -> dict:
    s = _secrets()
    if s.get("gsheet_url"):
        return {"kind": "gsheet", "url": s["gsheet_url"], "key": s.get("gsheet_key", "")}
    return {"kind": "excel", "path": json.loads((APP / "config.json").read_text(encoding="utf-8"))["sheet"]}


def source_label() -> str:
    src = source()
    return "Google Sheet" if src["kind"] == "gsheet" else f"Excel: {Path(src['path']).name}"


# ---------- reading ----------

def read_guests() -> dict:
    src = source()
    raw = _gsheet_read(src) if src["kind"] == "gsheet" else _excel_read(src["path"])
    for guests in raw.values():
        for g in guests:
            g["phones"] = phone_options(g["phone_raw"] or None)
            g["status"] = str(g.get("status") or "")
    return raw


def _gsheet_read(src: dict) -> dict:
    url = src["url"] + "?" + urllib.parse.urlencode({"key": src["key"]})
    with urllib.request.urlopen(url, timeout=30) as r:
        data = json.loads(r.read())
    if "error" in data:
        raise RuntimeError(f"Google Sheet: {data['error']}")
    return data["sheets"]


def _excel_read(path: str) -> dict:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    result = {}
    for ws in wb.worksheets:
        guests = []
        for r, row in enumerate(ws.iter_rows(min_row=2, max_col=7, values_only=True), start=2):
            name = str(row[0]).strip() if row[0] is not None else ""
            if not name:
                continue
            phone = row[1] if len(row) > 1 else None
            if isinstance(phone, float):
                phone = str(int(phone))
            guests.append({
                "row": r, "name": name, "phone_raw": "" if phone is None else str(phone),
                "status": (row[2] or "") if len(row) > 2 else "",
                "sent_at": str(row[3] or "") if len(row) > 3 else "",
            })
        result[ws.title] = guests
    wb.close()
    return result


# ---------- writing ----------

def _gsheet_write(src: dict, marks: list[dict]) -> list[str]:
    """Returns error messages for marks the sheet could not match. Raises OSError if unreachable."""
    body = json.dumps({"key": src["key"], "marks": marks}).encode()
    req = urllib.request.Request(src["url"], data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:   # Apps Script answers via a redirect; urllib follows it
        data = json.loads(r.read())
    if "error" in data:
        raise RuntimeError(f"Google Sheet: {data['error']}")
    return [res["error"] for res in data["results"] if not res.get("ok")]


def _excel_write(path: Path, marks: list[dict]) -> list[str]:
    """Raises PermissionError if Excel has the file open."""
    backup = path.with_name(f"{path.stem}.backup-{datetime.now():%Y%m%d}{path.suffix}")
    if not backup.exists():
        shutil.copy2(path, backup)
    wb = openpyxl.load_workbook(path)
    for m in marks:
        ws = wb[m["sheet"]]
        for i, h in enumerate(STATUS_HEADERS):
            ws.cell(1, STATUS_COL + i).value = h
        for i, v in enumerate(["Sent", m["sent_at"], m["invite"], m["sent_to"], m["sender"]]):
            ws.cell(int(m["row"]), STATUS_COL + i).value = v
        if m.get("name_cell"):
            ws.cell(int(m["row"]), 1).value = m["name_cell"]
        if m.get("phone_cell") and m["sent_to"] not in re.sub(r"\D", "", str(ws.cell(int(m["row"]), 2).value or "")):
            ws.cell(int(m["row"]), 2).value = m["phone_cell"]
    wb.save(path)
    return []


def _write(marks: list[dict]) -> list[str]:
    src = source()
    if src["kind"] == "gsheet":
        return _gsheet_write(src, marks)
    return _excel_write(Path(src["path"]), marks)


def _read_pending() -> list[dict]:
    if not PENDING.exists():
        return []
    with PENDING.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _write_csv(path: Path, rows: list[dict], append: bool) -> None:
    new = not path.exists() or not append
    # utf-8-sig: Excel shows Gujarati correctly (the marker is only written at the start of a new file)
    with path.open("a" if append else "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def log_sent(mark: dict) -> None:
    """Never fails a send that already reached WhatsApp: if sent_log.csv is locked (open in Excel),
    the line waits in sent_log_unsaved.csv and is moved into sent_log.csv on the next send."""
    rows = []
    if SENT_LOG_UNSAVED.exists():
        with SENT_LOG_UNSAVED.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    rows.append(mark)
    try:
        _write_csv(SENT_LOG, rows, append=True)
    except OSError:
        _write_csv(SENT_LOG_UNSAVED, [mark], append=True)
        return
    SENT_LOG_UNSAVED.unlink(missing_ok=True)


def mark_sent(mark: dict) -> bool:
    """Write the mark (plus earlier pending ones). Returns False if the sheet is unreachable/locked — the mark
    is kept pending and retried later. Raises MarkFailed if the guest row could not be found."""
    marks = _read_pending() + [mark]
    try:
        errors = _write(marks)
    except (OSError, RuntimeError):   # PermissionError (Excel open), URLError / timeout (no internet)
        _write_csv(PENDING, marks, append=False)
        return False
    PENDING.unlink(missing_ok=True)
    if errors:
        raise MarkFailed("; ".join(errors))
    return True


def flush_pending() -> int:
    """Retry pending marks. Returns how many are still pending."""
    marks = _read_pending()
    if not marks:
        return 0
    try:
        _write(marks)
    except (OSError, RuntimeError):
        return len(marks)
    PENDING.unlink(missing_ok=True)
    return 0


def pending_rows() -> set[tuple[str, int]]:
    return {(m["sheet"], int(m["row"])) for m in _read_pending()}
