"""Wedding invite app: preview personalized PDFs and send them via the local WhatsApp service."""
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import invites
import pdfgen
import settings_api
import queue_worker
import sheet
import type_log
from contacts_api import router as contacts_router

APP = Path(__file__).parent
OUT = APP / "out"
PREVIEW = OUT / "preview"
PAGES = OUT / "pages"
SENT = OUT / "sent"
for d in (PREVIEW, PAGES, SENT):
    d.mkdir(parents=True, exist_ok=True)
WA = os.environ.get("WA_URL", "http://127.0.0.1:3001")
WEDDING_FILENAME = "Savani Family - Wedding Invitation.pdf"
SANGEET_FILENAME = "Savani Family - Sangeet Invitation.pdf"

app = FastAPI()
app.mount("/out", StaticFiles(directory=OUT), name="out")
app.include_router(contacts_router)
app.include_router(settings_api.router)


class Stamp(BaseModel):
    name: str
    variant: str = "1"
    font: str = "noto"
    align: str = "center"
    size: float = 11.5
    bold: bool = False
    compressed: bool = False     # use the smaller compressed wedding PDF (compressed/ folder)
    dx: float = 0
    dy: float = 0
    box: list[float] | None = None   # preview only: name box override from the Settings editor (PDF points)


class SendReq(Stamp):
    phone: str
    caption: str = ""
    account: str
    sangeet: str | None = None   # Sangeet invite id ("s1", or old "1"/"2") to also send, None = no Sangeet
    send_msg: bool = True        # Manual mode can turn the message / wedding PDF off; sheet mode always sends both
    send_wedding: bool = True
    skip: list[str] = []         # retry: parts already delivered ("Message", "Wedding PDF", "Sangeet PDF")
    sheet: str | None = None     # set when sending from the Excel sheet
    sheet_name: str | None = None   # the guest's name as written in the sheet (before any edit in the app)
    sheet_phone_raw: str = ""       # the guest's number cell as written in the sheet
    row: int | None = None


def _sheet_edits(orig_name: str, sent_name: str, phone_raw: str, phone: str) -> dict:
    """New text for the sheet's Name / Number cells when they were edited in the app before sending.
    Name: "original (edited)". Number: just the number if the cell had none, else "original (number)"."""
    norm = lambda s: " ".join(str(s).split())
    name_cell = f"{norm(orig_name)} ({norm(sent_name)})" if norm(sent_name) != norm(orig_name) else ""
    raw = str(phone_raw or "").strip()
    if phone in sheet.phone_options(raw):
        phone_cell = ""
    elif not re.search(r"\d", raw):        # empty or "-": no number in the sheet yet
        phone_cell = phone
    else:
        phone_cell = f"{raw} ({phone})"
    return {"name_cell": name_cell, "phone_cell": phone_cell}


def _template(variant: str, compressed: bool = False) -> str:
    return invites.pdf_path(variant, compressed)


def _stamp(s: Stamp, out: Path, box=None) -> Path:
    """box None = the invite's own name box (Settings), else the given override."""
    try:
        return pdfgen.stamp(_template(s.variant, s.compressed), s.name, s.font, s.align, s.size, s.dx, s.dy, out,
                            bold=s.bold, box=box or invites.box(s.variant))
    except ValueError as e:
        raise HTTPException(400, str(e))


def _wa(method: str, path: str, body: dict | None = None, timeout: float = 30):
    req = urllib.request.Request(WA + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read())
        except Exception:
            j = {}
        # "sent" = parts already delivered before the failure/cancel, so a retry can skip them
        raise HTTPException(e.code, {"error": j.get("error", str(e)), "sent": j.get("sent", []),
                                     "cancelled": bool(j.get("cancelled"))})
    except (urllib.error.URLError, TimeoutError) as e:
        raise HTTPException(503, f"WhatsApp service not running ({e}). Start it with start.bat")


@app.get("/")
def index():
    return FileResponse(APP / "ui" / "index.html")


@app.get("/api/init")
def init():
    cfg = invites.load()
    return {
        "defaults": cfg["defaults"],
        "caption": cfg["caption"],
        "templates": {i["id"]: i["label"] for i in invites.list("wedding")},
        "sangeet": {i["id"]: i["label"] for i in invites.list("sangeet")},
        "invites": [{"id": i["id"], "kind": i["kind"], "label": i["label"], "compressed": bool(i["compressed"])}
                    for i in cfg["invites"]],   # ordered list (JS objects sort numeric keys first)
        "queue_gap_s": cfg.get("queue_gap_s", 5),
        "source": sheet.source_label(),
    }


@app.get("/api/guests")
def guests():
    still_pending = sheet.flush_pending()
    try:
        data = sheet.read_guests()
    except (OSError, RuntimeError) as e:
        raise HTTPException(502, f"Could not read the guest list ({sheet.source_label()}): {e}")
    pend = sheet.pending_rows()
    for name, rows in data.items():
        for g in rows:
            if (name, g["row"]) in pend:
                g["status"] = "Sent"
    return {"sheets": data, "pending": still_pending, "source": sheet.source_label()}


@app.post("/api/preview")
def preview(s: Stamp):
    key = hashlib.md5(s.model_dump_json().encode()).hexdigest()[:12]
    box = s.box or invites.box(s.variant)
    pdf = _stamp(s, PREVIEW / f"{key}.pdf", box)
    page1 = pdfgen.render_page(pdf, 0, 130, PREVIEW / f"{key}_p1.png")
    zoom = pdfgen.render_page(pdf, 0, 300, PREVIEW / f"{key}_zoom.png", clip=pdfgen.name_zoom_clip(box))
    # pages 2..n are identical to the template, render once per variant (and file version) and reuse
    with pdfgen.pymupdf.open(pdf) as d:
        count = d.page_count
    tpl = Path(_template(s.variant, s.compressed))
    ver = int(tpl.stat().st_mtime)
    pages = []
    for i in range(1, count):
        p = PAGES / f"v{s.variant}{'c' if s.compressed else ''}_{ver}_{i}.png"
        if not p.exists():
            pdfgen.render_page(tpl, i, 100, p)
        pages.append(f"/out/pages/{p.name}")
    return {"pdf": f"/out/preview/{pdf.name}", "page1": f"/out/preview/{page1.name}",
            "zoom": f"/out/preview/{zoom.name}", "pages": pages}


@app.post("/api/defaults")
def set_defaults(s: Stamp):
    pdfgen.save_defaults(font=s.font, align=s.align, font_size=s.size, bold=s.bold, compressed=s.compressed,
                         dx=s.dx, dy=s.dy)
    return {"ok": True}


def do_send(r: SendReq) -> dict:
    """One send (used by the send queue and /api/send). Raises HTTPException on any failure."""
    phone = sheet.normalize_phone(r.phone)
    if not phone:
        raise HTTPException(400, "Enter a valid 10-digit mobile number")
    if r.sheet:   # a sheet row is only marked Sent when message and wedding invite both went out
        r.send_msg = r.send_wedding = True
    if not (r.send_msg or r.send_wedding or r.sangeet):
        raise HTTPException(400, "Choose at least one: Message, Wedding or Sangeet")
    if r.send_msg and not r.caption.strip():
        raise HTTPException(400, "The message is empty")
    # Order is fixed: message, then wedding PDF, then Sangeet PDF.
    files, invite_parts = [], []
    if r.send_wedding:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        pdf = _stamp(r, SENT / f"{pdfgen.safe_name(r.name)}_{phone}_{stamp}.pdf")
        files.append({"path": str(pdf.resolve()), "name": WEDDING_FILENAME, "label": "Wedding PDF"})
        invite_parts.append(invites.get(r.variant)["label"] + (" (compressed)" if r.compressed else ""))
    if r.sangeet:
        sg_inv = invites.get(invites.norm_sangeet(r.sangeet))
        if not sg_inv or sg_inv["kind"] != "sangeet":
            raise HTTPException(400, f"unknown sangeet option {r.sangeet}")
        sg = invites.pdf_path(sg_inv["id"])
        # same file for every guest: "reuse" lets the WhatsApp service upload it once and reuse it
        files.append({"path": str(Path(sg).resolve()), "name": SANGEET_FILENAME, "label": "Sangeet PDF", "reuse": True})
        invite_parts.append("Sangeet " + sg_inv["label"])
    caption = r.caption.replace("{name}", r.name) if r.send_msg else ""

    # Retry: leave out the parts that already reached the guest on the failed attempt (no duplicates).
    skip = set(r.skip)
    if "Message" in skip:
        caption = ""
    files = [f for f in files if f["label"] not in skip]
    if caption or files:
        result = _wa("POST", "/send", {"account": r.account, "phone": phone, "files": files, "caption": caption,
                                    "minGapMs": int(queue_worker.gap_seconds() * 1000)},
                     timeout=1800)
    else:   # everything was already delivered earlier; only the Sent mark / log is left to do
        result = {"me": r.account}

    invite = " + ".join(invite_parts) or "Message only"
    if r.send_msg and invite_parts and not r.sheet:   # manual log shows when the message went too
        invite = "Msg + " + invite
    mark = {"sheet": r.sheet or "(manual)", "row": r.row or "", "name": r.name,
            "sent_at": datetime.now().strftime("%d-%m-%Y %H:%M"), "invite": invite,
            "sent_to": phone, "sender": result.get("me") or r.account}
    sheet.log_sent(mark)
    try:   # guests-by-card Excel file; never fails a send that already went out
        type_log.record(r.name, phone, invites.get(r.variant)["label"] if r.send_wedding else None)
    except Exception as e:
        print(f"type log: {e}")
    saved, mark_error = None, None
    if r.sheet and r.row:
        # The sheet finds the row by row number + the name as it is written in the sheet. If the name was
        # edited in the app before sending, match on the original sheet name so the row is still marked.
        orig = (r.sheet_name or r.name).strip()
        sheet_mark = {**mark, "name": orig, **_sheet_edits(orig, r.name, r.sheet_phone_raw, phone)}
        try:
            saved = sheet.mark_sent(sheet_mark)
        except sheet.MarkFailed as e:
            saved, mark_error = False, str(e)
    return {"ok": True, "sheetSaved": saved, "markError": mark_error, "source": sheet.source_label(),
            "account": result}


@app.post("/api/send")
def send(r: SendReq):
    return do_send(r)


queue_worker.init(OUT / "queue.json", do_send, SendReq, _wa)
app.include_router(queue_worker.router)


@app.on_event("startup")
def _start_queue():
    queue_worker.Q.start()


@app.get("/api/wa/accounts")
def wa_accounts():
    return _wa("GET", "/accounts")


class NewAccount(BaseModel):
    id: str


@app.post("/api/wa/accounts")
def wa_add(a: NewAccount):
    return _wa("POST", "/accounts", {"id": a.id})


@app.get("/api/wa/accounts/{acc}")
def wa_account(acc: str):
    return _wa("GET", f"/accounts/{acc}")


@app.post("/api/wa/accounts/{acc}/logout")
def wa_logout(acc: str):
    return _wa("POST", f"/accounts/{acc}/logout", {})


@app.get("/api/wa/accounts/{acc}/lookup")
def wa_lookup(acc: str, phone: str):
    """Name saved in the phone for this number, the guest's own WhatsApp name, About and photo."""
    return _wa("GET", f"/accounts/{urllib.parse.quote(acc)}/lookup?phone={urllib.parse.quote(phone)}", timeout=25)


@app.post("/api/wa/accounts/{acc}/cancel")
def wa_cancel(acc: str):
    """Stop the send in progress for this sender; parts not yet delivered are not sent."""
    return _wa("POST", f"/accounts/{acc}/cancel", {})
