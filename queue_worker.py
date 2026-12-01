"""Server-side send queue: one worker thread sends the queued invites one at a time, with a gap between them.

The queue is kept in out/queue.json (rewritten on every change), so it survives closing the browser tab or
restarting the app. server.py hands in its send function via init() (no import of server here).
"""
import csv
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import pdfgen
import sheet

DEFAULT_GAP_S = 5
MIN_GAP_S = 3
RESTART_ERROR = "App closed during sending — check WhatsApp before Retry"
ACTIVE = ("queued", "running")

router = APIRouter()


def gap_seconds() -> float:
    """Seconds between the end of one send and the start of the next (config.json "queue_gap_s", min 3)."""
    try:
        gap = float(pdfgen.load_config().get("queue_gap_s", DEFAULT_GAP_S))
    except (TypeError, ValueError, OSError):
        gap = DEFAULT_GAP_S
    return max(MIN_GAP_S, gap)


def _now() -> str:
    return datetime.now().strftime("%d-%m-%Y %H:%M:%S")


class SendQueue:
    def __init__(self, path: Path, send_fn, req_cls, wa_fn):
        self.path = Path(path)
        self.send_fn, self.req_cls, self.wa = send_fn, req_cls, wa_fn
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.jobs: list[dict] = []
        self.paused = False
        self.seq = 0
        self.last_end = 0.0          # time.monotonic() when the previous send finished
        self.thread = None
        self._load()

    # ---------- persistence ----------
    def _load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.jobs = data.get("jobs", [])
        self.paused = bool(data.get("paused"))
        self.seq = max([int(data.get("seq", 0))] + [int(j["id"]) for j in self.jobs])
        changed = False
        for j in self.jobs:   # a send cut off by closing the app: unknown what reached the guest
            if j["status"] == "running":
                j.update(status="failed", error=RESTART_ERROR, finished=_now(), cancelling=False)
                changed = True
        if changed:
            self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"seq": self.seq, "paused": self.paused, "jobs": self.jobs},
                                  ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---------- worker ----------
    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._run, name="send-queue", daemon=True)
        self.thread.start()

    def _next_job(self):
        with self.lock:
            if self.paused:
                return None
            return next((j for j in self.jobs if j["status"] == "queued"), None)

    def _run(self):
        while True:
            try:
                self._step()
            except Exception as e:   # never let the worker die
                print(f"[queue] worker error: {e!r}")
                time.sleep(1)

    def _step(self):
        if not self._next_job():
            self.wake.wait(1)
            self.wake.clear()
            return
        wait = self.last_end + gap_seconds() - time.monotonic()   # gap read before each job
        if self.last_end and wait > 0:
            self.wake.wait(min(wait, 1))   # re-check pause / removals while waiting
            self.wake.clear()
            return
        with self.lock:
            job = self._next_job()        # may have changed while waiting
            if not job:
                return
            job.update(status="running", started=_now(), started_ts=time.time(), error=None, cancelling=False)
            self._save()
            body = {**job["body"], "skip": list(job.get("sent", []))}
        try:
            r = self.send_fn(self.req_cls(**body))
            update = {"status": "done", "error": None,
                      "result": {"sheetSaved": r.get("sheetSaved"), "markError": r.get("markError"),
                                 "source": r.get("source")}}
        except HTTPException as e:
            d = e.detail
            if isinstance(d, dict):
                err, sent, cancelled = d.get("error") or str(d), d.get("sent") or [], bool(d.get("cancelled"))
            else:
                err, sent, cancelled = str(d), [], False
            update = {"status": "cancelled" if cancelled else "failed", "error": err,
                      "sent": list(dict.fromkeys(job.get("sent", []) + list(sent)))}
        except Exception as e:
            update = {"status": "failed", "error": str(e) or e.__class__.__name__}
        with self.lock:
            job.update(update, finished=_now(), cancelling=False)
            self.last_end = time.monotonic()
            self._save()

    # ---------- actions ----------
    def find(self, job_id: int) -> dict:
        j = next((j for j in self.jobs if j["id"] == job_id), None)
        if not j:
            raise HTTPException(404, "No such queue item")
        return j

    def add(self, body: dict, label: str, meta: str) -> dict:
        with self.lock:
            self.seq += 1
            job = {"id": self.seq, "body": body, "label": label, "meta": meta, "status": "queued",
                   "sent": list(body.get("skip") or []), "error": None, "created": _now(), "finished": None,
                   "result": None}
            self.jobs.append(job)
            self._save()
        self.wake.set()
        return job

    def duplicate(self, phone: str) -> dict | None:
        """Where this number was already queued or sent, or None."""
        with self.lock:
            for j in self.jobs:
                if j["status"] in ACTIVE and sheet.normalize_phone(j["body"].get("phone")) == phone:
                    b = j["body"]
                    return {"where": "queue", "status": j["status"], "sent_at": "", "sender": b.get("account", ""),
                            "sheet": b.get("sheet") or "(manual)", "row": b.get("row") or "", "name": b.get("name", "")}
        hit = None
        for log in (Path(sheet.SENT_LOG), Path(sheet.SENT_LOG_UNSAVED)):   # unsaved = logged while Excel had it open
            if not log.exists():
                continue
            try:
                with log.open(encoding="utf-8-sig", newline="") as f:
                    for row in csv.DictReader(f):
                        if sheet.normalize_phone(row.get("sent_to")) == phone:
                            hit = row   # keep the latest
            except OSError:
                pass
        if hit:
            return {"where": "sent", "sent_at": hit.get("sent_at", ""), "sender": hit.get("sender", ""),
                    "sheet": hit.get("sheet", ""), "row": hit.get("row", ""), "name": hit.get("name", "")}
        return None

    def cancel(self, job_id: int) -> dict:
        with self.lock:
            j = self.find(job_id)
            if j["status"] == "queued":
                j.update(status="cancelled", error="Cancelled. Nothing was sent.", finished=_now())
                self._save()
                return {"ok": True}
            if j["status"] != "running":
                raise HTTPException(409, "This item is not waiting or sending")
            j["cancelling"] = True
            account = j["body"]["account"]
        try:
            r = self.wa("POST", f"/accounts/{account}/cancel", {})
        except HTTPException as e:
            r = {"ok": False, "error": e.detail if isinstance(e.detail, str) else str(e.detail)}
        if not r.get("ok"):
            with self.lock:
                j["cancelling"] = False
        return r

    def retry(self, job_id: int) -> dict:
        with self.lock:
            j = self.find(job_id)
            if j["status"] not in ("failed", "cancelled"):
                raise HTTPException(409, "Only failed or cancelled items can be retried")
            # to the end of the queue; parts that already reached the guest are skipped
            self.jobs.remove(j)
            j.update(status="queued", error=None, finished=None, result=None)
            j["body"]["skip"] = list(j.get("sent", []))
            self.jobs.append(j)
            self._save()
        self.wake.set()
        return j

    def remove(self, job_id: int):
        with self.lock:
            j = self.find(job_id)
            if j["status"] == "running":
                raise HTTPException(409, "Cannot remove the item that is sending now — cancel it first")
            self.jobs.remove(j)
            self._save()

    def set_paused(self, paused: bool):
        with self.lock:
            self.paused = paused
            self._save()
        self.wake.set()

    def clear_done(self):
        with self.lock:
            self.jobs = [j for j in self.jobs if j["status"] not in ("done", "cancelled")]
            self._save()

    def snapshot(self) -> dict:
        with self.lock:
            # the message text is the same long caption for every job: leave it out of the 1 s poll
            jobs = [{**j, "body": {k: v for k, v in j["body"].items() if k != "caption"}} for j in self.jobs]
            running = next((j for j in self.jobs if j["status"] == "running"), None)
            paused = self.paused
        progress = None
        if running:
            try:
                progress = self.wa("GET", f"/accounts/{running['body']['account']}", None, 3).get("progress")
            except Exception:
                progress = None
        return {"jobs": jobs, "paused": paused, "gap": gap_seconds(), "progress": progress}


Q: SendQueue | None = None


def init(path: Path, send_fn, req_cls, wa_fn) -> SendQueue:
    """Called once by server.py: send_fn(req) does one send (raises HTTPException), wa_fn = sidecar call."""
    global Q
    Q = SendQueue(path, send_fn, req_cls, wa_fn)
    return Q


# ---------- HTTP ----------
class Enqueue(BaseModel):
    body: dict
    label: str = ""
    meta: str = ""
    force: bool = False


@router.get("/api/queue")
def queue_list():
    return Q.snapshot()


@router.post("/api/queue")
def queue_add(e: Enqueue):
    try:
        req = Q.req_cls(**e.body)
    except Exception as ex:
        raise HTTPException(400, f"Invalid send request: {ex}")
    phone = sheet.normalize_phone(req.phone)
    if not phone:
        raise HTTPException(400, "Enter a valid 10-digit mobile number")
    if not e.force:
        dup = Q.duplicate(phone)
        if dup:
            return JSONResponse(status_code=409, content={"detail": {"duplicate": {**dup, "phone": phone}}})
    return Q.add(req.model_dump(), e.label or req.name, e.meta)


@router.post("/api/queue/pause")
def queue_pause():
    Q.set_paused(True)
    return {"ok": True, "paused": True}


@router.post("/api/queue/resume")
def queue_resume():
    Q.set_paused(False)
    return {"ok": True, "paused": False}


@router.post("/api/queue/clear-done")
def queue_clear_done():
    Q.clear_done()
    return {"ok": True}


@router.post("/api/queue/{job_id}/cancel")
def queue_cancel(job_id: int):
    return Q.cancel(job_id)


@router.post("/api/queue/{job_id}/retry")
def queue_retry(job_id: int):
    return Q.retry(job_id)


@router.delete("/api/queue/{job_id}")
def queue_delete(job_id: int):
    Q.remove(job_id)
    return {"ok": True}
