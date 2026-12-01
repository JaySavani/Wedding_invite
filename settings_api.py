"""Settings page backend: invite PDFs (upload, rename, reorder, delete, name box, compress) and send settings."""
import json
import re
import shutil
import threading
import time
from pathlib import Path

import pymupdf
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

import compress as compress_mod
import invites
import pdfgen

APP = Path(__file__).parent
PDFS = APP / "pdfs"
COMPRESSED = PDFS / "compressed"
OUT = APP / "out"
PAGES = OUT / "pages"
QUEUE = OUT / "queue.json"
PAGE1_DPI = 110

router = APIRouter()


@router.get("/settings")
def settings_page():
    return FileResponse(APP / "ui" / "settings.html")


# ---------- helpers ----------
def _size(p: str | None) -> int | None:
    try:
        return Path(p).stat().st_size if p else None
    except OSError:
        return None


def _inside_pdfs(p: str | None) -> bool:
    if not p:
        return False
    try:
        Path(p).resolve().relative_to(PDFS.resolve())
        return True
    except ValueError:
        return False


def _view(i: dict) -> dict:
    return {**i, "file": Path(i["path"]).name, "exists": Path(i["path"]).exists(), "size": _size(i["path"]),
            "compressed_size": _size(i["compressed"]), "compress": _job_state(i)}


def _need(id: str) -> dict:  # noqa: A002
    inv = invites.get(id)
    if not inv:
        raise HTTPException(404, f"unknown invite {id}")
    return inv


def _in_queue(id: str) -> bool:  # noqa: A002
    """True if a queued/running job in out/queue.json uses this invite."""
    try:
        jobs = json.loads(QUEUE.read_text(encoding="utf-8")).get("jobs", [])
    except (OSError, ValueError, AttributeError):
        return False
    for j in jobs:
        if not isinstance(j, dict) or j.get("status") not in ("queued", "running", "sending"):
            continue
        body = j.get("body") or {}
        if str(body.get("variant")) == id and body.get("send_wedding", True) is not False:
            return True
        if body.get("sangeet") and invites.norm_sangeet(body.get("sangeet")) == id:
            return True
    return False


def _check_box(b) -> list[float]:
    if not isinstance(b, list) or len(b) != 4:
        raise HTTPException(400, "box must be [x0, y0, x1, y1]")
    x0, y0, x1, y1 = (float(v) for v in b)
    if x1 - x0 < 5 or y1 - y0 < 3:
        raise HTTPException(400, "box is too small")
    return [round(v, 2) for v in (x0, y0, x1, y1)]


# ---------- settings ----------
@router.get("/api/settings")
def get_settings():
    cfg = invites.load()
    return {"invites": [_view(i) for i in cfg["invites"]], "box": cfg["box"], "defaults": cfg["defaults"],
            "caption": cfg["caption"], "queue_gap_s": cfg.get("queue_gap_s", 5), "fonts": list(pdfgen.FONTS)}


class SettingsReq(BaseModel):
    queue_gap_s: float | None = None
    caption: str | None = None
    font: str | None = None
    font_size: float | None = None
    bold: bool | None = None


@router.post("/api/settings")
def set_settings(r: SettingsReq):
    if r.queue_gap_s is not None and r.queue_gap_s < 3:
        raise HTTPException(400, "Queue gap must be at least 3 seconds")
    if r.font is not None and r.font not in pdfgen.FONTS:
        raise HTTPException(400, f"unknown font {r.font}")
    if r.font_size is not None and not 4 <= r.font_size <= 40:
        raise HTTPException(400, "font size must be between 4 and 40")
    if r.caption is not None and not r.caption.strip():
        raise HTTPException(400, "The message is empty")

    def apply(cfg):
        if r.queue_gap_s is not None:
            cfg["queue_gap_s"] = int(r.queue_gap_s) if float(r.queue_gap_s).is_integer() else r.queue_gap_s
        if r.caption is not None:
            cfg["caption"] = r.caption
        for k in ("font", "font_size", "bold"):
            v = getattr(r, k)
            if v is not None:
                cfg["defaults"][k] = v
    invites.update(apply)
    return get_settings()


# ---------- invites ----------
@router.post("/api/invites")
def upload_invite(file: UploadFile = File(...), kind: str = Form(...), label: str = Form("")):
    if kind not in invites.KINDS:
        raise HTTPException(400, f"kind must be one of {invites.KINDS}")
    PDFS.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r'[^\w+\-. ]+', "_", Path(file.filename or "invite").stem).strip(" ._") or "invite"
    stem = stem[:80]
    dst = PDFS / f"{stem}.pdf"
    n = 2
    while dst.exists():
        dst = PDFS / f"{stem} ({n}).pdf"
        n += 1
    tmp = dst.with_name(dst.name + ".part")
    with tmp.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    try:
        with tmp.open("rb") as f:
            if b"%PDF-" not in f.read(1024):
                raise ValueError("not a PDF")
        d = pymupdf.open(tmp, filetype="pdf")
        try:
            if d.page_count < 1:
                raise ValueError("empty PDF")
        finally:
            d.close()
    except Exception:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, "That file is not a valid PDF")
    tmp.replace(dst)
    label = " ".join(label.split()) or stem.split("_")[-1]

    def add(cfg):
        inv = {"id": invites.new_id(cfg, kind), "kind": kind, "label": label, "path": dst.as_posix(),
               "compressed": None, "box": None}
        cfg["invites"].append(inv)
        return inv
    return _view(invites.update(add))


class InvitePatch(BaseModel):
    label: str | None = None
    box: list[float] | None = None
    order: int | None = None     # new position within its kind's list (0 = first)


@router.patch("/api/invites/{id}")
def patch_invite(id: str, p: InvitePatch):  # noqa: A002
    _need(id)
    fields = p.model_fields_set
    box = _check_box(p.box) if "box" in fields and p.box is not None else None
    if "label" in fields and not (p.label or "").strip():
        raise HTTPException(400, "Name cannot be empty")

    def apply(cfg):
        inv = next(i for i in cfg["invites"] if i["id"] == id)
        if "label" in fields:
            inv["label"] = " ".join(p.label.split())
        if "box" in fields:
            inv["box"] = box     # None = back to the global default box
        if p.order is not None:
            same = [i for i in cfg["invites"] if i["kind"] == inv["kind"]]
            others = [i for i in cfg["invites"] if i["kind"] != inv["kind"]]
            same.remove(inv)
            same.insert(max(0, min(p.order, len(same))), inv)
            cfg["invites"] = (same + others) if inv["kind"] == "wedding" else (others + same)
        return inv
    return _view(invites.update(apply))


@router.delete("/api/invites/{id}")
def delete_invite(id: str):  # noqa: A002
    inv = _need(id)
    if _in_queue(id):
        raise HTTPException(409, f'"{inv["label"]}" is used by guests waiting in the send queue. '
                                 "Let the queue finish (or remove those guests) first.")
    with _jobs_lock:
        if _jobs.get(id, {}).get("state") == "running":
            raise HTTPException(409, "Compression is running for this PDF; wait for it to finish.")
    invites.update(lambda cfg: cfg.__setitem__("invites", [i for i in cfg["invites"] if i["id"] != id]))
    removed = []
    for p in (inv["path"], inv["compressed"]):
        # only files the app owns (inside pdfs/) are deleted; the user's own PDFs elsewhere are never touched
        if _inside_pdfs(p) and not any(p in (i["path"], i["compressed"]) for i in invites.list()):
            Path(p).unlink(missing_ok=True)
            removed.append(Path(p).name)
    return {"ok": True, "deleted_files": removed}


@router.get("/api/invites/{id}/pdf")
def invite_pdf(id: str, compressed: bool = False):  # noqa: A002
    _need(id)
    p = Path(invites.pdf_path(id, compressed))
    return FileResponse(p, media_type="application/pdf", filename=p.name, content_disposition_type="inline")


def _page1_png(inv: dict) -> Path:
    src = Path(invites.pdf_path(inv["id"]))
    PAGES.mkdir(parents=True, exist_ok=True)
    out = PAGES / f"p1_{inv['id']}_{int(src.stat().st_mtime)}.png"
    if not out.exists():
        pdfgen.render_page(src, 0, PAGE1_DPI, out)
    return out


@router.get("/api/invites/{id}/page1")
def invite_page1(id: str):  # noqa: A002
    inv = _need(id)
    with pymupdf.open(invites.pdf_path(id)) as d:
        r = d[0].rect
    png = _page1_png(inv)
    return {"width": r.width, "height": r.height, "dpi": PAGE1_DPI, "png": f"/api/invites/{id}/page1.png?v={png.stem}",
            "box": inv["box"], "default_box": invites.load()["box"]}


@router.get("/api/invites/{id}/page1.png")
def invite_page1_png(id: str):  # noqa: A002
    return FileResponse(_page1_png(_need(id)), media_type="image/png")


# ---------- compression (background thread, one at a time per invite) ----------
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _job_state(inv: dict) -> dict:
    with _jobs_lock:
        j = dict(_jobs.get(inv["id"]) or {})
    if not j or j["state"] == "done":
        base = {"state": j.get("state", "idle"), "progress": 1.0 if j else 0.0}
        return {**base, "before": _size(inv["path"]), "after": _size(inv["compressed"]), "path": inv["compressed"],
                "error": None}
    return j


def _run_compress(id: str, src: str, dst: Path):  # noqa: A002
    def prog(f):
        with _jobs_lock:
            _jobs[id]["progress"] = round(f, 3)
    try:
        compress_mod.compress(src, dst, prog)
        with pymupdf.open(src) as a, pymupdf.open(dst) as b:
            if a.page_count != b.page_count:
                raise RuntimeError("page count changed")

        def setc(cfg):
            for i in cfg["invites"]:
                if i["id"] == id:
                    i["compressed"] = dst.as_posix()
        invites.update(setc)
        with _jobs_lock:
            _jobs[id].update(state="done", progress=1.0, after=dst.stat().st_size, path=dst.as_posix(),
                             finished=time.time())
    except Exception as e:  # noqa: BLE001 - report any failure to the UI
        with _jobs_lock:
            _jobs[id].update(state="error", error=str(e))


@router.post("/api/invites/{id}/compress")
def start_compress(id: str):  # noqa: A002
    inv = _need(id)
    src = invites.pdf_path(id)
    dst = COMPRESSED / f"{Path(src).stem}.pdf"
    if dst.resolve() == Path(src).resolve():
        raise HTTPException(400, "This PDF is already a compressed copy")
    with _jobs_lock:
        if _jobs.get(id, {}).get("state") == "running":
            return _jobs[id]
        _jobs[id] = {"state": "running", "progress": 0.0, "before": _size(src), "after": None, "path": None,
                     "error": None}
    threading.Thread(target=_run_compress, args=(id, src, dst), daemon=True).start()
    return _job_state(inv)


@router.get("/api/invites/{id}/compress")
def compress_status(id: str):  # noqa: A002
    return _job_state(_need(id))
