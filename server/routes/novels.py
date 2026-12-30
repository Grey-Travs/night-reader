"""The novel list: every novel with its links, chapter count, synopsis and picture.

A novel is a series, or a document still on its own. What is kept here (``nu_url`` and the
picture) sits in that novel's own folder, so it goes wherever the novel goes.

``core`` is server/app.py, looked up when it is needed, as in the other route files.
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict

from translation_bot.glossary import Glossary
from translation_bot.translator import RateLimitedError, Translator, TranslatorError

from .. import posting, projects as pj, series as series_mod, setup_novel
from .today import _glossary_file, _plain

from server import app as core

router = APIRouter()

_NU_RE = re.compile(r"https?://(?:www\.)?novelupdates\.com/series/([^/?#\s]+)/?(?:[?#]\S*)?", re.I)
_ON_SITE_RE = re.compile(r"\s*(?:chapter|side|extra|prologue|epilogue)\b", re.I)
_PICTURES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
_OPENING_CHAPTERS = 3
_OPENING_CHARS = 9000


def _novel(nid: str) -> tuple[dict, bool]:
    """``(record, is it a series)``. A document that belongs to a series is not a novel."""
    series = series_mod.get_series(nid)
    if series:
        return series, True
    project = pj.get_project(nid)
    if project is None or series_mod.series_for_project(nid):
        raise HTTPException(404, "That novel isn't in Night Reader.")
    return project, False


def _save(record: dict, is_series: bool) -> None:
    series_mod.write_series(record) if is_series else pj.save_project(record)


def _folder(nid: str, is_series: bool) -> Path:
    return (series_mod.series_root() if is_series else pj.PROJECTS_DIR) / nid


def _members(record: dict, is_series: bool) -> list[str]:
    return series_mod.member_ids(record) if is_series else [record["id"]]


def _picture(record: dict, is_series: bool) -> Path | None:
    """Its own, or the one a document had before it joined this series."""
    folders = [_folder(record["id"], is_series)]
    if is_series:
        folders += [pj.PROJECTS_DIR / pid for pid in series_mod.member_ids(record)]
    return next((p for folder in folders for ext in _PICTURES
                 if (p := folder / f"cover.{ext}").is_file()), None)


def _row(record: dict, is_series: bool) -> dict:
    pids = _members(record, is_series)
    parts = [p for p in map(pj.get_project, pids) if p] if is_series else [record]
    target = next((t for t in record.get("publish_targets") or [] if t.get("series_url")), None)
    site = posting.load_site(record["id"], target["id"]) if target else {"titles": []}
    picture = _picture(record, is_series)
    return {
        "id": record["id"], "series": is_series, "name": record.get("name") or "",
        "status": record.get("status") or pj.DEFAULT_STATUS,
        "archived": bool(record.get("archived")),
        # Kept from before the document joined its series, if the series has none of its own.
        "nu_url": record.get("nu_url") or next((p["nu_url"] for p in parts if p.get("nu_url")), ""),
        "meiko_url": target["series_url"] if target else "",
        "chapters": sum(int(p.get("chapter_count") or 0) for p in parts),
        "on_meiko": sum(1 for t in site["titles"] if _ON_SITE_RE.match(str(t))),
        "synopsis": next((p["synopsis"] for p in parts if p.get("synopsis")), ""),
        "picture": int(picture.stat().st_mtime) if picture else None,
    }


def _rows() -> list[dict]:
    everything = series_mod.list_series()
    taken = {pid for s in everything for pid in series_mod.member_ids(s)}
    # Put-away novels too: finished ones are archived on their own, and still have links.
    rows = [_row(s, True) for s in everything]
    rows += [_row(p, False) for p in pj.list_projects() if p["id"] not in taken]
    return sorted(rows, key=lambda r: r["name"].strip().casefold())


@router.get("/api/novels")
def novel_list() -> dict:
    return {"novels": _rows()}


@router.get("/api/novels.csv")
def novel_csv() -> Response:
    out = io.StringIO()
    sheet = csv.writer(out)
    sheet.writerow(["Title", "Status", "Chapters", "Chapters on meiko", "NovelUpdates", "meiko"])
    for r in _rows():
        sheet.writerow([r["name"], r["status"], r["chapters"], r["on_meiko"], r["nu_url"], r["meiko_url"]])
    # The mark at the front is what makes Excel read the curly quotes correctly.
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="novels.csv"'})


class NovelEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nu_url: str | None = None
    synopsis: str | None = None


@router.put("/api/novels/{nid}")
def edit_novel(nid: str, body: NovelEdit) -> dict:
    record, is_series = _novel(nid)
    if body.nu_url is not None:
        link = body.nu_url.strip()
        found = _NU_RE.fullmatch(link)
        if link and not found:
            raise HTTPException(400, "That isn't a novel's page on novelupdates.com.")
        record["nu_url"] = f"https://www.novelupdates.com/series/{found[1]}/" if found else ""
        _save(record, is_series)
    if body.synopsis is not None:
        # On the first document, where setting a novel up keeps it.
        first = next(iter(_members(record, is_series)), None)
        if first is None or pj.get_project(first) is None:
            raise HTTPException(409, "This novel has no document to keep a synopsis with.")
        pj.update_project(first, synopsis=body.synopsis)
        record, is_series = _novel(nid)
    return _row(record, is_series)


# ---- its picture --------------------------------------------------------------------------

def _kind(data: bytes) -> str | None:
    """From the bytes, never the name: what is stored here is served back to the browser."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    return "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None


def _three_by_four(data: bytes) -> tuple[bytes, str]:
    """The picture at 0.75:1, the only shape meiko takes, cut evenly from the long side."""
    with Image.open(io.BytesIO(data)) as raw:
        turned = raw.getexif().get(0x0112, 1) != 1
        picture = ImageOps.exif_transpose(raw) if turned else raw
        w, h = picture.size
        if w * 4 == h * 3 and not turned:
            return data, _kind(data) or "jpg"
        part = min(w // 3, h // 4)
        left, top = (w - part * 3) // 2, (h - part * 4) // 2
        out = io.BytesIO()
        picture.convert("RGB").crop((left, top, left + part * 3, top + part * 4)).save(
            out, "JPEG", quality=95, subsampling=0)
    return out.getvalue(), "jpg"


@router.post("/api/novels/{nid}/picture")
async def set_picture(nid: str, request: Request) -> dict:
    record, is_series = _novel(nid)
    data = await core._image_body(request)
    if _kind(data) is None:
        raise HTTPException(400, "The picture has to be a JPG, PNG or WebP.")
    try:
        data, kind = await run_in_threadpool(_three_by_four, data)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(400, "That picture can't be opened. Try another copy of it.") from exc

    def store() -> dict:
        folder = _folder(nid, is_series)
        fresh = folder / "cover.new"
        fresh.write_bytes(data)
        fresh.replace(folder / f"cover.{kind}")
        for ext in _PICTURES:
            if ext != kind:
                (folder / f"cover.{ext}").unlink(missing_ok=True)
        return _row(record, is_series)
    return await run_in_threadpool(store)


@router.get("/api/novels/{nid}/picture")
def get_picture(nid: str, download: bool = False) -> FileResponse:
    record, is_series = _novel(nid)
    path = _picture(record, is_series)
    if path is None:
        raise HTTPException(404, "This novel has no picture yet.")
    headers = {"Cache-Control": "private, max-age=31536000"}
    if download:
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", record.get("name") or "").strip(" .") or "cover"
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name + path.suffix)}"
    return FileResponse(path, media_type=_PICTURES[path.suffix[1:]], headers=headers)


# ---- a synopsis when there is none --------------------------------------------------------

def _opening(pids: list[str]) -> str:
    """The first translated chapters, in the parts' own order, or the document's own when
    none are translated (or it was in English to begin with)."""
    texts: list[str] = []
    for pid in pids:
        cfg = pj.project_config(core.load_global_config(), core.require_project(pid))
        numbered = sorted((int(m[1]), p) for p in cfg.paths.output_dir.glob("chapter-*.md")
                          if (m := re.fullmatch(r"chapter-(\d+)", p.stem)))
        for _n, path in numbered:
            text = path.read_text(encoding="utf-8").strip()
            if text:
                texts.append(text[:_OPENING_CHARS])
            if len(texts) == _OPENING_CHAPTERS:
                break
        if len(texts) == _OPENING_CHAPTERS:
            break
    if not texts:
        chapters = pj.load_cached_source(pids[0]) if pids else []
        texts = ["\n\n".join(c.paragraphs)[:_OPENING_CHARS] for c in chapters
                 if c.paragraphs][:_OPENING_CHAPTERS]
    return "\n\n-----\n\n".join(texts)


class Blurb(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # A Korean synopsis to put into English. Empty: write one from the first chapters.
    text: str = ""


@router.post("/api/novels/{nid}/synopsis")
def write_synopsis(nid: str, body: Blurb) -> dict:
    """An English synopsis to read over. Nothing is saved until the person saves it."""
    record, is_series = _novel(nid)
    pids = _members(record, is_series)
    opening = "" if body.text.strip() else _opening(pids)
    if not body.text.strip() and not opening:
        raise HTTPException(409, "There are no chapters yet to write a synopsis from.")
    cfg = pj.project_config(core.load_global_config(), core.require_project(pids[0]))
    names = [f"{e.english} ({e.korean}) {e.pronoun}".strip()
             for e in Glossary.load(_glossary_file(pids[0])).entries() if e.type == "name"]
    try:
        text = setup_novel.write_blurb(Translator(cfg.anthropic, cfg.translation).quick(),
                                       title=record.get("name") or "", synopsis=body.text,
                                       opening=opening, names="\n".join(names[:80]))
    except (RateLimitedError, TranslatorError) as exc:
        raise HTTPException(503, f"The synopsis wasn't written: {_plain(exc)}") from exc
    if not text:
        raise HTTPException(502, "Claude sent back nothing. Try again.")
    return {"synopsis": text}
