"""Read guests from the invite Excel and mark rows as sent."""
import csv
import re
import shutil
from datetime import datetime
from pathlib import Path

import openpyxl

APP = Path(__file__).parent
STATUS_HEADERS = ["Status", "Sent At", "Invite", "Sent To", "Sender"]  # columns C..G
STATUS_COL = 3
PENDING = APP / "pending_marks.csv"   # marks that could not be written because Excel had the file open
SENT_LOG = APP / "sent_log.csv"       # permanent record of every successful send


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
    for part in re.split(r"[/,;|\n]+", str(raw)):
        p = normalize_phone(part)
        if p and p not in found:
            found.append(p)
    return found


def read_guests(path: str) -> dict:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    result = {}
    for ws in wb.worksheets:
        guests = []
        for r, row in enumerate(ws.iter_rows(min_row=2, max_col=7, values_only=True), start=2):
            name = (str(row[0]).strip() if row[0] is not None else "")
            if not name:
                continue
            raw = row[1] if len(row) > 1 else None
            guests.append({
                "row": r,
                "name": name,
                "phone_raw": "" if raw is None else str(raw),
                "phones": phone_options(raw),
                "status": (row[2] or "") if len(row) > 2 else "",
                "sent_at": str(row[3] or "") if len(row) > 3 else "",
            })
        result[ws.title] = guests
    wb.close()
    return result


def _backup_once(path: Path) -> None:
    backup = path.with_name(f"{path.stem}.backup-{datetime.now():%Y%m%d}{path.suffix}")
    if not backup.exists():
        shutil.copy2(path, backup)


def _write_marks(path: Path, marks: list[dict]) -> None:
    """Raises PermissionError if Excel has the file open."""
    _backup_once(path)
    wb = openpyxl.load_workbook(path)
    for m in marks:
        ws = wb[m["sheet"]]
        for i, h in enumerate(STATUS_HEADERS):
            if ws.cell(1, STATUS_COL + i).value != h:
                ws.cell(1, STATUS_COL + i).value = h
        values = ["Sent", m["sent_at"], m["invite"], m["sent_to"], m["sender"]]
        for i, v in enumerate(values):
            ws.cell(int(m["row"]), STATUS_COL + i).value = v
    wb.save(path)


def _read_pending() -> list[dict]:
    if not PENDING.exists():
        return []
    with PENDING.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


FIELDS = ["sheet", "row", "name", "sent_at", "invite", "sent_to", "sender"]


def _write_csv(path: Path, rows: list[dict], append: bool) -> None:
    new = not path.exists() or not append
    with path.open("a" if append else "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def log_sent(mark: dict) -> None:
    _write_csv(SENT_LOG, [mark], append=True)


def mark_sent(path: str, mark: dict) -> bool:
    """Write the mark (plus any earlier pending ones). Returns False if the file is locked; the mark is kept pending."""
    marks = _read_pending() + [mark]
    try:
        _write_marks(Path(path), marks)
    except PermissionError:
        _write_csv(PENDING, marks, append=False)
        return False
    PENDING.unlink(missing_ok=True)
    return True


def flush_pending(path: str) -> int:
    """Retry pending marks. Returns how many are still pending."""
    marks = _read_pending()
    if not marks:
        return 0
    try:
        _write_marks(Path(path), marks)
    except PermissionError:
        return len(marks)
    PENDING.unlink(missing_ok=True)
    return 0


def pending_rows() -> set[tuple[str, int]]:
    return {(m["sheet"], int(m["row"])) for m in _read_pending()}
