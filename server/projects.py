"""Multi-novel project management.

Each novel is a self-contained project under ``projects/<id>/`` with its own
glossary, state, and outputs. Global ``config.toml`` holds shared defaults (model,
effort, validation) and the shared Google/Claude logins. A project's *effective*
config is the global config with the per-project paths and doc id overlaid, so the
whole existing engine works per-project unchanged.

Project ids are server-generated hex (never user-controlled), so a pasted novel
name can never become a filesystem path (no traversal).
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from translation_bot.atomic import atomic_write_text
from translation_bot.config import Config
from translation_bot.docs_extract import Chapter, without_blank_tail
from translation_bot.text_source import chapters_to_records, records_to_chapters

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = PROJECT_ROOT / "projects"

# Where a novel is in its life, as the person running this app thinks of it. Purely a
# label: nothing in the pipeline reads it, and a completed novel still translates, posts
# and exports exactly as before. It exists because a shelf of 58 documents gives no way to
# tell the three you are actively working on from the forty that are finished.
#
# Deliberately not ``archived``, which already exists and means something else -- archived
# hides a novel from the shelf. "Completed" is the opposite: a finished novel is the kind
# you most want to still see.
NOVEL_STATUSES = ("ongoing", "completed", "hiatus")
DEFAULT_STATUS = "ongoing"

# Project fields a user may edit at runtime (everything else is server-managed).
# ``archived`` is a bool: an archived novel is hidden from the main library shelf but
# otherwise behaves normally (still translates, reads, exports).
EDITABLE_FIELDS = {"name", "style_note", "instructions", "honorific_note", "archived",
                   "status", "notes", "synopsis"}

_DOC_ID_RE = re.compile(r"/d/([a-zA-Z0-9_-]{20,})")
_BARE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{20,}$")
_PROJECT_ID_RE = re.compile(r"^[a-f0-9]{12}$")


def extract_doc_id(url_or_id: str) -> str | None:
    """Pull a Google Doc id out of a pasted URL, or accept a bare id."""
    s = (url_or_id or "").strip()
    m = _DOC_ID_RE.search(s)
    if m:
        return m.group(1)
    if _BARE_ID_RE.match(s):
        return s
    return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON via a temp file + os.replace so a crash or a concurrent reader can
    never observe a half-written/truncated file."""
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def list_projects() -> list[dict]:
    if not PROJECTS_DIR.exists():
        return []
    out = []
    for pj in PROJECTS_DIR.glob("*/project.json"):
        try:
            out.append(json.loads(pj.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            continue
    out.sort(key=lambda p: p.get("created_at", ""))
    return out


def get_project(pid: str) -> dict | None:
    if not _PROJECT_ID_RE.match(pid or ""):
        return None
    pj = PROJECTS_DIR / pid / "project.json"
    if not pj.exists():
        return None
    try:
        return json.loads(pj.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        # A truncated/half-written project.json must not turn every request for this
        # project into a 500 — treat it as missing (the library list does the same).
        return None


def find_project_by_doc(doc_id: str) -> dict | None:
    for p in list_projects():
        if p.get("source_doc_id") == doc_id:
            return p
    return None


def create_project(name: str, doc_id: str, *, pid: str | None = None) -> dict:
    pid = pid or uuid.uuid4().hex[:12]
    if not _PROJECT_ID_RE.match(pid):
        raise ValueError("invalid project id")
    pdir = PROJECTS_DIR / pid
    (pdir / "chapters").mkdir(parents=True, exist_ok=True)
    (pdir / "audit").mkdir(parents=True, exist_ok=True)
    project = {
        "id": pid,
        "name": name.strip() or "Untitled novel",
        "source_doc_id": doc_id,
        "created_at": _now(),
    }
    _atomic_write_json(pdir / "project.json", project)
    return project


def _write_project(project: dict) -> dict:
    _atomic_write_json(PROJECTS_DIR / project["id"] / "project.json", project)
    return project


def save_project(project: dict) -> dict:
    """Write a project record the server itself changed (not a user edit -- that is
    ``update_project``, which only accepts the editable fields)."""
    return _write_project(project)


def update_project(pid: str, **fields) -> dict:
    """Patch editable project fields (name, style_note, instructions, honorific_note)."""
    project = get_project(pid)
    if project is None:
        raise KeyError(pid)
    for key, value in fields.items():
        if key not in EDITABLE_FIELDS:
            continue
        text = (value or "").strip() if isinstance(value, str) else value
        if key == "name":
            project["name"] = text or project.get("name") or "Untitled novel"
        else:
            project[key] = text
    return _write_project(project)


# ---- text-source projects (paste / .txt upload, no Google account) ----------
def create_text_project(name: str, chapters: list[Chapter], *, pid: str | None = None) -> dict:
    pid = pid or uuid.uuid4().hex[:12]
    if not _PROJECT_ID_RE.match(pid):
        raise ValueError("invalid project id")
    pdir = PROJECTS_DIR / pid
    (pdir / "chapters").mkdir(parents=True, exist_ok=True)
    (pdir / "audit").mkdir(parents=True, exist_ok=True)
    # Atomic, like every other persisted file — a crash mid-write must never leave a
    # half-written source snapshot behind.
    cache_source(pid, chapters)
    project = {
        "id": pid,
        "name": name.strip() or "Untitled novel",
        "source_type": "text",
        "source_doc_id": "",
        "chapter_count": len(chapters),
        "created_at": _now(),
    }
    _write_project(project)
    # Again now that the record exists: the snapshot above was written before there was
    # a novel to mark, so a finished novel imported whole would otherwise read "ongoing".
    _notice_ending(pid, chapters)
    return get_project(pid) or project


# ---- image-source projects (photographed / scanned pages) --------------------
def create_images_project(name: str, *, pid: str | None = None) -> dict:
    """Create an empty novel whose source is page images.

    It starts with no chapters: pages are uploaded and transcribed first, then built
    into ``source.json``. From that point it is an ordinary project — glossary,
    translation, validation, reader and export all work unchanged.
    """
    pid = pid or uuid.uuid4().hex[:12]
    if not _PROJECT_ID_RE.match(pid):
        raise ValueError("invalid project id")
    pdir = PROJECTS_DIR / pid
    (pdir / "chapters").mkdir(parents=True, exist_ok=True)
    (pdir / "audit").mkdir(parents=True, exist_ok=True)
    (pdir / "pages").mkdir(parents=True, exist_ok=True)
    project = {
        "id": pid,
        "name": name.strip() or "Untitled novel",
        "source_type": "images",
        "source_doc_id": "",
        "chapter_count": 0,
        "created_at": _now(),
    }
    return _write_project(project)


def load_text_chapters(pid: str) -> list[Chapter]:
    path = PROJECTS_DIR / pid / "source.json"
    if not path.exists():
        return []
    try:
        return records_to_chapters(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError):
        # A truncated/garbled source.json (e.g. killed mid-write) must not crash the
        # library or the offline fallback — treat it as "no cache" and degrade.
        return []


# ---- source caching (makes a Google-Doc novel self-contained / portable) ------
def cache_source(pid: str, chapters: list[Chapter]) -> None:
    """Snapshot a Google-Doc novel's extracted source to ``source.json`` so the
    project folder is fully self-contained: it can then be read (with the Korean
    source) on any device, copied, or backed up without re-fetching the doc."""
    path = PROJECTS_DIR / pid / "source.json"
    # Atomic write so a crash mid-write never leaves a half-written snapshot.
    atomic_write_text(
        path, json.dumps(chapters_to_records(chapters), ensure_ascii=False, indent=2)
    )
    # Every source -- a Google Doc re-read, a paste, an import, a page build -- passes
    # through here, so this is the one place that sees a finale arrive.
    _notice_ending(pid, chapters)


def _notice_ending(pid: str, chapters: list[Chapter]) -> None:
    """Mark the novel completed if its source shows the end. Best-effort, like the
    snapshot: noticing the end must never stop a novel from being read."""
    try:
        from server.completion import record_ending  # completion -> series -> this module
        record_ending(pid, chapters)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("could not check %s for its last chapter", pid)


def load_cached_source(pid: str) -> list[Chapter]:
    """Read the cached source snapshot, if one exists (same format as text novels).

    Snapshots taken before blank tabs were ignored still hold them, hence the trim."""
    return without_blank_tail(load_text_chapters(pid))


# ---- portable novel bundles (export / import / backup) ------------------------
# Files and folders that make up a portable copy of a novel. Tokens/configs are
# deliberately excluded — a bundle carries the novel, never the user's logins.
_BUNDLE_FILES = (
    "project.json", "state.json", "source.json", "pages.json",
    "glossary.json", "glossary.md", "glossary_pending.json",
)
# ``previous`` holds the one-click-revert copy taken before each overwrite — 2120
# files across the library, ~21 MB against 167 MB total. It was missing, so moving a
# novel to another device or restoring a backup silently dropped every revert point
# it had, and "Compare previous" then reported there was nothing to compare.
_BUNDLE_DIRS = ("chapters", "previous", "audit", "variants", "story")
# Page images travel only on request. A photographed novel is hundreds of megabytes,
# so including them by default would make an ordinary library backup unusable. The
# extracted text always travels (in ``pages.json``), so an image novel stays readable
# and translatable after a move even when its photos stayed behind.
_BUNDLE_IMAGE_DIRS = ("pages",)
# ``tools/repair_library.py`` parks superseded chapter files (an older generation
# stranded at a stale pad width) in a ``.superseded`` folder beside the live ones,
# rather than deleting them. They stay on the user's disk so the repair is reversible,
# but they are a repair artifact, not part of the novel — carrying a dead second copy
# of every chapter in every backup and every move to another device is not.
_BUNDLE_SKIP_DIRS = (".superseded",)


def export_bundle(pids: list[str], *, include_images: bool = False,
                  dest: Path | None = None) -> Path:
    """Zip one or more whole projects into a portable bundle, returning its path.

    Each project's files live under its own ``<id>/`` folder so a single bundle can
    hold many novels.

    Written straight to disk rather than assembled in memory: an image novel carries
    hundreds of page photos, and a whole-library backup would otherwise have to hold
    the entire archive in RAM before a single byte reached the browser. The caller
    owns the returned file and is responsible for deleting it.
    """
    if dest is None:
        handle, name = tempfile.mkstemp(prefix="night-reader-bundle-", suffix=".zip")
        os.close(handle)
        dest = Path(name)
    dirs = _BUNDLE_DIRS + (_BUNDLE_IMAGE_DIRS if include_images else ())
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for pid in pids:
            if not _PROJECT_ID_RE.match(pid or ""):
                continue
            pdir = PROJECTS_DIR / pid
            if not pdir.is_dir():
                continue
            for name in _BUNDLE_FILES:
                f = pdir / name
                if f.is_file():
                    z.write(f, arcname=f"{pid}/{name}")
            for sub in dirs:
                d = pdir / sub
                if d.is_dir():
                    # JPEG/PNG are already compressed; deflating them again burns CPU
                    # on hundreds of files to save almost nothing.
                    stored = sub in _BUNDLE_IMAGE_DIRS
                    for f in sorted(d.rglob("*")):
                        if not f.is_file():
                            continue
                        rel = f.relative_to(pdir)
                        if any(part in _BUNDLE_SKIP_DIRS for part in rel.parts):
                            continue
                        z.write(f, arcname=f"{pid}/{rel.as_posix()}",
                                compress_type=(zipfile.ZIP_STORED if stored else None))
    return dest


def bundle_has_images(pids: list[str]) -> bool:
    """Whether any of these novels has page images to offer in an export."""
    for pid in pids:
        if not _PROJECT_ID_RE.match(pid or ""):
            continue
        pages = PROJECTS_DIR / pid / "pages"
        if pages.is_dir() and any(f.is_file() for f in pages.iterdir()):
            return True
    return False


def import_bundle(data: bytes) -> list[dict]:
    """Restore one or more novels from a bundle created by :func:`export_bundle`.

    Keeps a novel's original id when it's free (so the same novel stays identified
    across devices); on a collision it lands as a new copy rather than clobbering
    existing work. Path-traversal entries in the zip are ignored.
    """
    imported: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        members = [n for n in z.namelist() if not n.endswith("/")]
        tops: dict[str, list[str]] = {}
        for n in members:
            head = n.split("/", 1)[0]
            if head:
                tops.setdefault(head, []).append(n)

        for top, names in tops.items():
            manifest = f"{top}/project.json"
            if manifest not in names:
                continue
            project = json.loads(z.read(manifest).decode("utf-8"))
            src_id = str(project.get("id") or top)
            # Reuse the id if valid and free; otherwise mint a new one (non-destructive).
            if _PROJECT_ID_RE.match(src_id) and not (PROJECTS_DIR / src_id).exists():
                pid = src_id
            else:
                pid = uuid.uuid4().hex[:12]
            project["id"] = pid
            pdir = (PROJECTS_DIR / pid).resolve()
            existed = pdir.exists()
            try:
                (pdir / "chapters").mkdir(parents=True, exist_ok=True)
                (pdir / "audit").mkdir(parents=True, exist_ok=True)
                for member in names:
                    rel = member[len(top) + 1:]
                    if not rel:
                        continue
                    target = (pdir / rel).resolve()
                    # Zip-slip guard: never write outside this project's folder.
                    if pdir not in target.parents and target != pdir:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if rel == "project.json":
                        target.write_text(
                            json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
                    else:
                        target.write_bytes(z.read(member))
            except Exception:
                # A corrupt/partial entry must not leave a half-written novel behind.
                if not existed:
                    shutil.rmtree(pdir, ignore_errors=True)
                raise
            imported.append(project)
    return imported


def delete_project(pid: str) -> bool:
    import shutil

    if not _PROJECT_ID_RE.match(pid or ""):
        return False
    pdir = PROJECTS_DIR / pid
    if not pdir.exists():
        return False
    shutil.rmtree(pdir)
    return True


def project_config(global_cfg: Config, project: dict) -> Config:
    """Global config with per-project paths, doc id, and style overrides overlaid."""
    cfg = global_cfg.model_copy(deep=True)
    pdir = PROJECTS_DIR / project["id"]
    cfg.google.source_doc_id = project.get("source_doc_id", "")
    cfg.paths.output_dir = pdir / "chapters"
    cfg.paths.glossary_json = pdir / "glossary.json"
    cfg.paths.glossary_md = pdir / "glossary.md"
    cfg.paths.glossary_pending = pdir / "glossary_pending.json"
    # A novel that is part of a series reads and writes the SERIES glossary, so a
    # character's locked spelling cannot reset at chapter 101 when the story carries on
    # into the next Google Doc. Every existing caller — glossary.py, the pipeline, the
    # pending-approval endpoints — picks this up with no change of its own, which is the
    # whole reason the redirect lives here. Returns None until the glossaries have
    # actually been merged, and for every novel that is in no series.
    #
    # Imported inside the function because server.series imports this module.
    from . import series as series_mod
    sdir = series_mod.glossary_dir_for_project(project["id"])
    if sdir is not None:
        cfg.paths.glossary_json = sdir / "glossary.json"
        cfg.paths.glossary_md = sdir / "glossary.md"
        cfg.paths.glossary_pending = sdir / "glossary_pending.json"
    cfg.paths.state_file = pdir / "state.json"
    cfg.paths.audit_dir = pdir / "audit"
    # Per-novel style overrides (genre/tone framing, free-form instructions, honorifics).
    if project.get("style_note"):
        cfg.translation.style_note = project["style_note"]
    if project.get("instructions"):
        cfg.translation.extra_instruction = project["instructions"]
    if project.get("honorific_note"):
        cfg.translation.honorific_note = project["honorific_note"]
    return cfg
