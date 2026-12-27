"""A copy of the whole app — novels, settings and keys — put in a folder every week.

The code is on GitHub; the novels, the posting records and the keys are only on this
computer, which crashed again and again in November 2026. A backup that waits to be asked
for is a backup from last month, so this one runs by itself: point it at a folder another
service carries away (Google Drive for desktop) and it keeps the newest few zips there.

The rules it keeps:

- it waits for a quiet moment, because reading the whole library beside a translation is
  the kind of load that machine did not survive — but not forever (``PATIENCE_S``);
- the zip is made in the temp folder, read back in full, and only then moved into place,
  so a half-written file never looks like a backup;
- old zips are cleared only AFTER a good new one, and only files with this app's own name;
- a failure is said out loud, once a day. A backup that quietly stopped is worse than none.

Settings and the last result are in ``backup.json`` (gitignored). Nothing here imports app.py.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from translation_bot.atomic import atomic_write_text

ROOT = Path(__file__).resolve().parent.parent
DAY = 86400.0
DEFAULTS = {"on": False, "folder": "", "every_days": 7, "keep": 4}
RANGE = {"every_days": (1, 60), "keep": (1, 20)}
PATIENCE_S = 2 * DAY       # overdue by this much, it stops waiting for a quiet moment
RETRY_S = 3 * 3600.0       # after a failure
TELL_EVERY_S = DAY

# Setup rebuilds all of these, and they are most of the files.
SKIP_DIRS = {".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "logs"}
SKIP_PATHS = {("web", "dist")}
STORED = {".jpg", ".jpeg", ".png", ".webp", ".zip", ".pdf"}  # already compressed
NAME_RE = re.compile(r"night-reader-\d{4}-\d{2}-\d{2}-\d{4}\.zip")
PART_PREFIX = "night-reader-making-"

RESTORE = """NIGHT READER BACKUP
===================
Each zip here is the whole app as it was on the date in its name: the code, every novel,
the posting records, your settings and your keys. KEEP THIS FOLDER PRIVATE.

To set it up on another Windows computer:
1. Install Python 3.11 or newer (tick "Add python.exe to PATH"), Node.js 20.19 or newer,
   and Claude Code. Sign in to Claude Code with your Claude account.
2. Unzip the newest zip into Documents.
3. Double-click setup.bat in the night-reader folder, then start.bat.
4. Chrome extension: chrome://extensions, Developer mode, "Load unpacked", and pick the
   extension folder inside night-reader.
5. Phone: install Tailscale, then Settings > Use from your phone, and scan the new code.
"""

_lock = threading.Lock()       # backup.json
_running = threading.Lock()    # one backup at a time


class BackupFailed(Exception):
    """Why there is no new backup, in words for the person whose novels they are."""


# ---- settings and the last result ----------------------------------------------------

def settings_path() -> Path:
    return Path(os.environ.get("NR_BACKUP_SETTINGS") or (ROOT / "backup.json"))


def load() -> dict:
    try:
        doc = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    out = {k: doc[k] if type(doc.get(k)) is type(v) else v for k, v in DEFAULTS.items()}
    for key, (low, high) in RANGE.items():
        out[key] = min(max(out[key], low), high)
    out["last"] = doc.get("last") if isinstance(doc.get("last"), dict) else {}
    return out


def _save(**change) -> dict:
    with _lock:
        doc = {**load(), **change}
        atomic_write_text(settings_path(), json.dumps(doc, indent=2, ensure_ascii=False))
        return doc


def update(change: dict) -> dict:
    for key, value in change.items():
        if key not in DEFAULTS or type(value) is not type(DEFAULTS[key]):
            raise ValueError(f"There is no backup setting like {key}.")
        if key in RANGE and not RANGE[key][0] <= value <= RANGE[key][1]:
            raise ValueError(f"{key} must be between {RANGE[key][0]} and {RANGE[key][1]}.")
    want = {**load(), **change}
    want["folder"] = want["folder"].strip().strip('"')
    if want["on"] or change.get("folder"):
        _check_folder(want["folder"])
    return _save(**{k: want[k] for k in DEFAULTS})


def _check_folder(folder: str) -> Path:
    """The folder, made if its parent is there. A missing drive is never made up."""
    if not folder:
        raise ValueError("Choose a folder for the backups first.")
    path = Path(folder)
    if not path.is_absolute():
        raise ValueError("Give the folder's full path, like G:\\My Drive\\Night Reader Backups.")
    if path.resolve() == ROOT or ROOT in path.resolve().parents:
        raise ValueError("Choose a folder outside Night Reader's own.")
    if not path.is_dir():
        if not path.parent.is_dir():
            raise ValueError(f"{path.parent} isn't there. If it is Google Drive, check that "
                             "Drive is open and signed in.")
        path.mkdir()
    return path


def suggested_folder() -> str:
    """Google Drive for desktop's folder on this computer, when there is one."""
    if sys.platform != "win32":
        return ""
    for letter in "GHIJKLMNOPQRSTUVWXYZDEF":
        drive = Path(f"{letter}:\\My Drive")
        try:
            if drive.is_dir():
                return str(drive / "Night Reader Backups")
        except OSError:
            continue
    return ""


# ---- making one ----------------------------------------------------------------------

def _files(root: Path):
    for folder, dirs, names in os.walk(root):
        here = Path(folder).relative_to(root).parts
        dirs[:] = sorted(d for d in dirs
                         if d not in SKIP_DIRS and (*here, d) not in SKIP_PATHS)
        for name in sorted(names):
            if not name.endswith((".pyc", ".tmp")):
                yield Path(folder) / name


def _read(path: Path) -> bytes | None:
    """The file's bytes, or None if it has gone. Files here are replaced whole while the
    app runs, so one can be missing or held for an instant."""
    for attempt in range(4):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            if attempt:
                return None
        except OSError:
            if attempt == 3:
                raise
        time.sleep(0.2 * (attempt + 1))
    return None


def write_zip(root: Path, target: Path) -> int:
    """Zip ``root`` into ``target`` and read every byte back. Returns how many novels."""
    novels = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=4,
                         strict_timestamps=False) as z:
        for path in _files(root):
            data = _read(path)
            if data is None:
                continue
            rel = path.relative_to(root)
            info = zipfile.ZipInfo((Path(root.name) / rel).as_posix(),
                                   time.localtime(max(path.stat().st_mtime, 315619200))[:6]
                                   if path.exists() else time.localtime()[:6])
            info.compress_type = (zipfile.ZIP_STORED if path.suffix.lower() in STORED
                                  else zipfile.ZIP_DEFLATED)
            z.writestr(info, data)
            novels += len(rel.parts) == 3 and rel.parts[0] == "projects" and rel.name == "project.json"
    with zipfile.ZipFile(target) as z:
        bad = z.testzip()
        if bad:
            raise BackupFailed(f"The new zip was damaged ({bad}), so it was thrown away.")
    return novels


def _prune(folder: Path, keep: int) -> list[str]:
    ours = sorted((p for p in folder.iterdir() if NAME_RE.fullmatch(p.name)),
                  key=lambda p: p.name, reverse=True)
    gone = []
    for old in ours[keep:]:
        try:
            old.unlink()
            gone.append(old.name)
        except OSError:
            pass  # one extra old backup is harmless
    return gone


def run(root: Path | None = None, now: float | None = None) -> dict:
    """Make a backup now, and record how it went. Raises :class:`BackupFailed`."""
    root, now = root or ROOT, time.time() if now is None else now
    if not _running.acquire(blocking=False):
        raise BackupFailed("A backup is already being made.")
    part = None
    try:
        conf = load()
        try:
            folder = _check_folder(conf["folder"])
            for left in Path(tempfile.gettempdir()).glob(PART_PREFIX + "*"):
                left.unlink(missing_ok=True)  # the computer went off halfway through one
            handle, name = tempfile.mkstemp(prefix=PART_PREFIX, suffix=".zip")
            os.close(handle)
            part = Path(name)
            novels = write_zip(root, part)
            size = part.stat().st_size
            if shutil.disk_usage(folder).free < size:
                raise BackupFailed(f"There isn't enough room left in {folder}.")
            final = folder / time.strftime("night-reader-%Y-%m-%d-%H%M.zip", time.localtime(now))
            arriving = final.with_suffix(".zip.part")
            shutil.copyfile(part, arriving)
            if arriving.stat().st_size != size:
                raise BackupFailed("The copy came out a different size, so it wasn't kept.")
            os.replace(arriving, final)
            if not (folder / "RESTORE.txt").exists():
                (folder / "RESTORE.txt").write_text(RESTORE, encoding="utf-8")
            _prune(folder, conf["keep"])
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            raise BackupFailed(str(exc)) from exc
        last = {"ok_at": now, "file": str(final), "bytes": size, "novels": novels}
        _save(last=last)
        return last
    except BackupFailed as exc:
        _save(last={**load()["last"], "failed_at": now, "error": str(exc)})
        raise
    finally:
        if part is not None:
            part.unlink(missing_ok=True)
        _running.release()


def uploaded(file: str) -> bool | None:
    """Whether Google has the file, or None when that can't be told (not a Drive folder).

    Drive for desktop keeps each file's Google id in a side stream of the file, and it
    starts with "local" until the upload is done."""
    if sys.platform != "win32" or not file:
        return None
    try:
        with open(f"{file}:user.drive.id", encoding="utf-8") as stream:
            found = stream.read().strip()
    except (OSError, ValueError):
        return None
    return bool(found) and not found.startswith("local")


def state() -> dict:
    conf = load()
    last = conf["last"]
    return {**conf, "running": _running.locked(),
            "suggested": suggested_folder() if not conf["folder"] else "",
            "uploaded": uploaded(last.get("file", ""))}


# ---- when ----------------------------------------------------------------------------

def due(conf: dict, now: float, *, busy: bool) -> bool:
    if not conf["on"]:
        return False
    last = conf["last"]
    if now - (last.get("failed_at") or 0) < RETRY_S:
        return False
    late = now - (last.get("ok_at") or 0) - conf["every_days"] * DAY
    return late >= 0 and (not busy or (bool(last.get("ok_at")) and late >= PATIENCE_S))


class Keeper:
    """Looks every so often whether a backup is due, on a thread of its own."""

    def __init__(self, busy, tell, *, first: float = 300.0, every: float = 900.0):
        self.busy, self.tell, self.first, self.every = busy, tell, first, every
        self._stop = threading.Event()
        self._told_at = 0.0

    def tick(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        try:
            if not due(load(), now, busy=bool(self.busy())):
                return False
            run(now=now)
            return True
        except BackupFailed as exc:
            if now - self._told_at >= TELL_EVERY_S:
                self._told_at = now
                self.tell("Night Reader's backup didn't work",
                          f"{exc} Your older backups are still there. It will try again by itself.")
        except Exception:  # noqa: BLE001 — looking must never end the thread
            pass
        return False

    def _loop(self) -> None:
        wait = self.first
        while not self._stop.wait(wait):
            self.tick()
            wait = self.every

    def start(self) -> None:
        threading.Thread(target=self._loop, name="auto-backup", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
