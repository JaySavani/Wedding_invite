"""Invite PDFs list stored in config.json under "invites" (wedding + sangeet), with per-invite name box.

Entry: {id, kind: "wedding"|"sangeet", label, path, compressed: path|None, box: [x0,y0,x1,y1]|None}.
Old configs (templates / templates_compressed / sangeet dicts) are migrated on first read.
Ids are stable: migrated wedding ids stay "1".."5", sangeet become "s1","s2"; uploads get "w6", "s3", ...
"""
import json
import re
import threading
from pathlib import Path

from fastapi import HTTPException

import pdfgen

KINDS = ("wedding", "sangeet")
_lock = threading.RLock()
_list = list   # this module defines its own list(); keep the builtin reachable


def _label(path: str) -> str:
    return Path(path).stem.split("_")[-1]


def _migrate(cfg: dict) -> bool:
    changed = False
    if "invites" not in cfg:
        inv = []
        comp = cfg.get("templates_compressed") or {}
        for k, p in (cfg.get("templates") or {}).items():
            inv.append({"id": k, "kind": "wedding", "label": _label(p), "path": p,
                        "compressed": comp.get(k), "box": None})
        for k, p in (cfg.get("sangeet") or {}).items():
            inv.append({"id": f"s{k}" if k.isdigit() else k, "kind": "sangeet", "label": _label(p), "path": p,
                        "compressed": None, "box": None})
        cfg["invites"] = inv
        changed = True
    for old in ("templates", "templates_compressed", "sangeet"):
        if old in cfg:
            del cfg[old]
            changed = True
    if "queue_gap_s" not in cfg:
        cfg["queue_gap_s"] = 5
        changed = True
    return changed


def save(cfg: dict) -> None:
    with _lock:
        tmp = pdfgen.CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(pdfgen.CONFIG_PATH)


def load() -> dict:
    """The whole config, migrated to the invites format (written back once if it was old)."""
    with _lock:
        cfg = pdfgen.load_config()
        if _migrate(cfg):
            save(cfg)
        return cfg


def update(fn):
    """Load, apply fn(cfg) and save, atomically w.r.t. other updates. Returns fn's result."""
    with _lock:
        cfg = load()
        res = fn(cfg)
        save(cfg)
        return res


def list(kind: str | None = None) -> _list:  # noqa: A001 - name requested by the API
    return [i for i in load()["invites"] if kind is None or i["kind"] == kind]


def get(id: str) -> dict | None:  # noqa: A002
    return next((i for i in load()["invites"] if i["id"] == id), None)


def norm_sangeet(v: str | None) -> str | None:
    """Old UI sends Sangeet as "1"/"2": map a bare number n to "sn"."""
    if v is None:
        return None
    v = str(v)
    return f"s{v}" if v.isdigit() else v


def pdf_path(id: str, compressed: bool = False) -> str:  # noqa: A002
    inv = get(id)
    if not inv:
        raise HTTPException(400, f"unknown invite {id}")
    p = inv["compressed"] if compressed else inv["path"]
    if not p:
        raise HTTPException(400, f"no compressed PDF for {inv['label']} yet (compress it in Settings)")
    if not Path(p).exists():
        raise HTTPException(400, f"PDF not found: {p}")
    return p


def box(id: str | None) -> _list:  # noqa: A002
    inv = get(id) if id else None
    if inv and inv.get("box"):
        return inv["box"]
    return load()["box"]


def new_id(cfg: dict, kind: str) -> str:
    """Next free id for the kind ("w6", "s3"): one past the highest number used by that kind."""
    nums = [int(m.group(1)) for i in cfg["invites"] if i["kind"] == kind
            for m in [re.fullmatch(r"[ws]?(\d+)", i["id"])] if m]
    return ("w" if kind == "wedding" else "s") + str(max(nums, default=0) + 1)
