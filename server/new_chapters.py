"""Noticing chapters added to the Google Docs, so nobody has to go and look.

Only what is certainly NEW counts: Korean never seen before, on a tab with no translation.
A tab whose Korean changed after it was translated is reported and left alone, because the
usual cause is a tab moved or inserted, and translating it again would write one chapter's
English over another's.

A document is often still being filled in when it is looked at, so what is found waits until
the same chapters have sat unchanged for a while. This module decides; app.py fetches and
queues.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from translation_bot.atomic import atomic_write_text
from translation_bot.docs_extract import Chapter, hangul_fraction

ROOT = Path(__file__).resolve().parent.parent

EVERY = 3 * 3600.0       # between looks at every document
SETTLE = 10 * 60.0       # found chapters must sit unchanged this long before they are queued
FIRST_LOOK = 5 * 60.0    # after the app starts, so starting it isn't slowed down

_lock = threading.RLock()


def store_path() -> Path:
    return Path(os.environ.get("NR_NEW_CHAPTERS") or (ROOT / "new_chapters.json"))


def load() -> dict:
    try:
        doc = json.loads(store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    if not isinstance(doc.get("docs"), dict):
        doc["docs"] = {}
    return doc


def save(doc: dict) -> None:
    with _lock:
        atomic_write_text(store_path(), json.dumps(doc, ensure_ascii=False))


def record(pid: str, **fields) -> dict:
    """Merge ``fields`` into one document's record and save. Returns the record."""
    with _lock:
        doc = load()
        rec = doc["docs"].setdefault(pid, {})
        rec.update(fields)
        save(doc)
        return dict(rec)


def forget_missing(pids: set[str]) -> None:
    with _lock:
        doc = load()
        gone = [p for p in doc["docs"] if p not in pids]
        if gone:
            for p in gone:
                del doc["docs"][p]
            save(doc)


def key(chapter: Chapter) -> str:
    return chapter.metrics.content_hash[:16]


def keys(chapters: list[Chapter]) -> list[str]:
    return sorted({key(c) for c in chapters if c.paragraphs})


def compare(fresh: list[Chapter], known: set[str], translated: dict[int, str],
            min_hangul: float = 0.15) -> dict:
    """What one document holds that was not there before.

    ``known`` is every chapter seen so far; ``translated`` maps a translated tab to the hash
    of the Korean its English was made from. Returns ``new`` (safe to translate) and
    ``changed`` (translated tabs whose Korean is different now; to be looked at).
    """
    new, changed = [], []
    for c in fresh:
        if not c.paragraphs or hangul_fraction(c.text) < min_hangul:
            continue
        made_from = translated.get(c.index)
        if made_from is not None:
            if made_from and made_from != c.metrics.content_hash and key(c) not in known:
                changed.append(c.index)
        elif key(c) not in known:
            new.append({"index": c.index, "title": c.title, "key": key(c)})
    return {"new": new, "changed": changed}


def settled(rec: dict, found: list[dict], now: float | None = None) -> bool:
    """Whether these are the same chapters as were found last time, long enough ago."""
    now = time.time() if now is None else now
    before = {(f.get("index"), f.get("key")) for f in rec.get("found") or []}
    return (bool(found) and before == {(f["index"], f["key"]) for f in found}
            and now - float(rec.get("found_at") or now) >= SETTLE)


def note_found(pid: str, found: list[dict], changed: list[int],
               now: float | None = None, **fields) -> dict:
    """Remember what a look found. The clock starts again whenever it is different."""
    now = time.time() if now is None else now
    with _lock:
        rec = load()["docs"].get(pid, {})
        same = ({(f.get("index"), f.get("key")) for f in rec.get("found") or []}
                == {(f["index"], f["key"]) for f in found})
        return record(pid, found=found, changed=changed, checked_at=now, error="",
                      found_at=(rec.get("found_at") or now) if same and found else
                      (now if found else None), **fields)


def waiting(doc: dict) -> dict[str, dict]:
    return {pid: rec for pid, rec in doc["docs"].items() if rec.get("found")}
