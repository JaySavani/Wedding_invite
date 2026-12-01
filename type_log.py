"""After each successful send, add the guest (Name, Number) to the Excel file that lists guests by wedding card.

Tab = which wedding card was sent (config "type_log.tabs" maps a card label to a tab name; an unmapped card
gets a tab named after its label). Sends without a wedding card (Sangeet or message only) are skipped. A number already in
that tab is updated instead of added twice. If Excel has the file open, the entry waits in
type_log_pending.json and is written on the next send.
"""
import json
import threading
import zipfile
from pathlib import Path

import openpyxl
from openpyxl.styles import Font

import pdfgen

APP = Path(__file__).parent
PENDING = APP.parent / "invite-app" / "type_log_pending.json"   # shared with the main folder
DEFAULTS = {
    "path": "J:/Janvi&Akshit/Sent invites by type.xlsx",
    "tabs": {"Sarvo+Sarvo": "Sarvo", "Sajode+Sarvo": "Sajode+Sarvo",
             "Mandap+Sajode": "Sajode", "Sajode+Sajode": "Sajode+Sajode"},
}
_lock = threading.Lock()


def settings() -> dict:
    return {**DEFAULTS, **pdfgen.load_config().get("type_log", {})}


def tab_for(card_label: str) -> str:
    return settings()["tabs"].get(card_label, card_label)[:31]   # Excel tab names: max 31 characters


def _read_pending() -> list[dict]:
    try:
        return json.loads(PENDING.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _write(entries: list[dict]) -> None:
    path = Path(settings()["path"])
    wb = openpyxl.load_workbook(path) if path.exists() else openpyxl.Workbook()
    if not path.exists():
        wb.remove(wb.active)
    for e in entries:
        tab = e["tab"]
        if tab not in wb.sheetnames:
            ws = wb.create_sheet(tab)
            ws.append(["Name", "Number"])
            for c in ws[1]:
                c.font = Font(bold=True)
            ws.column_dimensions["A"].width = 42
            ws.column_dimensions["B"].width = 14
        ws = wb[tab]
        row = next((r for r in range(2, ws.max_row + 1)
                    if str(ws.cell(r, 2).value or "").strip() == e["phone"]), None)
        if row is None:
            row = ws.max_row + 1
        ws.cell(row, 1).value = e["name"]
        ws.cell(row, 2).value = e["phone"]
        ws.cell(row, 2).number_format = "@"
    wb.save(path)


def record(name: str, phone: str, card_label: str | None) -> bool:
    """Add/update the guest in the right tab. Returns False if it had to wait (file open in Excel)."""
    if not card_label:          # no wedding card sent (Sangeet or message only): not listed
        return True
    with _lock:
        entries = _read_pending() + [{"tab": tab_for(card_label), "name": " ".join(name.split()), "phone": phone}]
        try:
            _write(entries)
        except (OSError, zipfile.BadZipFile):   # Excel has the file open (locked)
            PENDING.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
            return False
        PENDING.unlink(missing_ok=True)
        return True
