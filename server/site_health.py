"""Whether meiko still works the way posting expects, as last seen by the browser extension.

Python has no session on the site, so it cannot look for itself. The extension looks
whenever a series page is open (``extension/health.js`` decides), and this keeps the last
answer in ``site_health.json`` (gitignored) for the Posting page.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from translation_bot.atomic import atomic_write_text

ROOT = Path(__file__).resolve().parent.parent
STATUSES = ("ok", "changed", "signed-out")
STALE_S = 3 * 86400.0

_lock = threading.Lock()


def path() -> Path:
    return Path(os.environ.get("NR_SITE_HEALTH") or (ROOT / "site_health.json"))


def _read() -> dict:
    try:
        doc = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def load(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    doc = _read()
    if doc.get("status") not in STATUSES:
        return {"status": "unknown", "problems": [], "checked_at": None, "stale": False}
    return {**doc, "stale": now - (doc.get("checked_at") or 0) > STALE_S}


def record(status: str, problems: list[str], version: str = "", now: float | None = None) -> bool:
    """Keep what the extension saw. True when meiko has just changed, so it is said once."""
    if status not in STATUSES:
        return False
    now = time.time() if now is None else now
    with _lock:
        before = _read()
        # Being signed out says nothing about the layout: a known change still stands.
        if status == "signed-out" and before.get("status") == "changed":
            return False
        doc = {
            "status": status, "checked_at": now, "version": version[:20],
            "problems": [str(p)[:300] for p in problems[:5]] if status == "changed" else [],
            "ok_at": now if status == "ok" else before.get("ok_at"),
        }
        atomic_write_text(path(), json.dumps(doc, indent=2, ensure_ascii=False))
    return status == "changed" and before.get("status") != "changed"
