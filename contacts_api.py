"""Contact suggestions and contact sync, proxied to the WhatsApp service (wa/server.mjs)."""
import urllib.parse

from fastapi import APIRouter

router = APIRouter()


def _wa(*args, **kwargs):
    # imported lazily: server.py imports this module, so a top-level import would be circular
    from server import _wa as wa
    return wa(*args, **kwargs)


@router.get("/api/contacts/search")
def contacts_search(q: str = ""):
    """Saved contacts of all linked numbers matching a name or part of a number (for the suggestion list)."""
    return _wa("GET", f"/contacts/search?q={urllib.parse.quote(q)}", timeout=10)


@router.post("/api/wa/accounts/{acc}/contacts/sync")
def contacts_sync(acc: str):
    """Download this sender's phone contacts again now (409 if the sender is not connected)."""
    return _wa("POST", f"/accounts/{urllib.parse.quote(acc)}/contacts/sync", {}, timeout=120)
