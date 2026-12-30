"""What was still waiting to be translated, kept on disk so a crash or restart can't lose it.

Jobs live in memory. A chapter's own progress is safe in state.json, but the list of what
to do next was gone each time this computer went down, and the only way to know which
chapters were missing was to go through each novel. app.py writes the live queue here every
few seconds when it has changed; at the next start whatever is in the file is work nobody
finished, and the Activity page offers to carry on with it.

Offered, never started by itself: after a crash the first thing an unattended machine does
should not be the load it may have crashed under.

``queue.json`` (gitignored): {"saved_at": epoch, "novels": {pid: {"name", "items": [[index,
force, kind], ...], "saved_at"}}}. Nothing here imports app.py.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from translation_bot.atomic import atomic_write_text

ROOT = Path(__file__).resolve().parent.parent


def path() -> Path:
    return Path(os.environ.get("NR_QUEUE_FILE") or (ROOT / "queue.json"))


def _clean(novels) -> dict:
    out = {}
    for pid, entry in (novels.items() if isinstance(novels, dict) else ()):
        if not isinstance(entry, dict):
            continue
        items = [(i[0], i[1], i[2]) for i in entry.get("items") or []
                 if isinstance(i, list) and len(i) == 3 and type(i[0]) is int
                 and type(i[1]) is bool and isinstance(i[2], str)]
        if items:
            out[str(pid)] = {"name": str(entry.get("name") or "Novel"), "items": items,
                             "saved_at": float(entry.get("saved_at") or 0)}
    return out


class QueueFile:
    def __init__(self):
        self._lock = threading.Lock()
        self._written = None
        self.left: dict = {}      # from the last run, not yet carried on with or dismissed

    def open(self) -> dict:
        """Read what the last run left. Call once, before the first :meth:`save`."""
        try:
            doc = json.loads(path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
        with self._lock:
            self.left = _clean(doc.get("novels") if isinstance(doc, dict) else {})
            self._written = None
            return dict(self.left)

    def save(self, live: dict, now: float | None = None) -> bool:
        """Write the live queue beside whatever is still left over, if it has changed.
        ``live`` is {pid: {"name", "items"}}."""
        now = time.time() if now is None else now
        with self._lock:
            live = {pid: {**e, "items": [tuple(i) for i in e["items"]]}
                    for pid, e in live.items() if e["items"]}
            key = (live, {pid: e["items"] for pid, e in self.left.items()})
            if key == self._written:
                return False
            novels = {pid: dict(e) for pid, e in self.left.items()}
            for pid, entry in live.items():
                old = [i for i in novels.get(pid, {}).get("items", []) if i not in entry["items"]]
                novels[pid] = {**entry, "items": entry["items"] + old, "saved_at": now}
            if self._written is None and not novels and not path().exists():
                self._written = key
                return False
            atomic_write_text(path(), json.dumps({"saved_at": now, "novels": novels}))
            self._written = key
            return True

    def take(self, pid: str) -> dict | None:
        with self._lock:
            return self.left.pop(pid, None)

    def renumber(self, pid: str, moves: dict, deleted=()) -> None:
        """Its tabs moved: what is left over goes with them."""
        with self._lock:
            entry = self.left.get(pid)
            if entry:
                self.left[pid] = {**entry, "items": [
                    (moves.get(i, i), force, kind) for i, force, kind in entry["items"]
                    if i not in deleted]}

    def put_back(self, pid: str, entry: dict) -> None:
        with self._lock:
            self.left[pid] = entry


def _epoch(stamp) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return 0.0


def unfinished(entry: dict, chapters: dict) -> list[tuple[int, bool, str]]:
    """The items still worth doing: not one whose chapter was finished after the file was
    last written, which is the chapter that was in progress when the computer went down."""
    def finished_since(index: int) -> bool:
        rec = chapters.get(str(index)) or {}
        return (rec.get("status") in ("validated", "needs-review")
                and _epoch(rec.get("updated_at")) >= entry["saved_at"])
    return [item for item in entry["items"] if not finished_since(item[0])]
