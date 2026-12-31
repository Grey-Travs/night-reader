"""The Today page and the housekeeping behind it: chapters added to the Google Docs, setting
a new novel up, the order novels translate in, putting posted parts away, and the morning
summary.

``core`` is server/app.py, looked up when it is needed, as in the other route files.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from translation_bot import state as state_mod
from translation_bot import story as story_mod
from translation_bot.docs_extract import extract_chapters, fetch_document
from translation_bot.glossary import (Glossary, GlossaryEntry, glossary_lock, load_pending,
                                      save_pending)
from translation_bot.google_auth import build_docs_service, load_saved_credentials
from translation_bot.pipeline import stripped_chapter
from translation_bot.state import State
from translation_bot.translator import RateLimitedError, Translator, TranslatorError

from .. import (activity, completion, errors, importing, new_chapters, posting, projects as pj, remote,
                series as series_mod, setup_novel)

from server import app as core

router = APIRouter()

TICK = 60.0


# ---- chapters added to the Google Docs --------------------------------------------------

_look = {"running": False, "done": 0, "total": 0, "error": ""}


def _docs_service(cfg):
    return build_docs_service(load_saved_credentials(cfg.google.token_file))


def _watched() -> list[dict]:
    """The novels worth looking at: Google Docs somebody has already started translating.
    A novel just added is started by whoever added it."""
    out = []
    for project in pj.list_projects():
        if project.get("source_type", "gdoc") != "gdoc" or not project.get("source_doc_id"):
            continue
        state = State.load(pj.PROJECTS_DIR / project["id"] / "state.json")
        if any(r.get("status") in state_mod.TRANSLATED_STATUSES for r in state.chapters.values()):
            out.append(project)
    return out


def _revision(service, doc_id: str) -> str:
    """A cheap "has this changed?", or "" for a document that won't say (view-only ones)."""
    try:
        return str(service.documents().get(documentId=doc_id, fields="revisionId")
                   .execute().get("revisionId") or "")
    except Exception:  # noqa: BLE001 — the full read that follows reports a real problem
        return ""


def look_at(project: dict, service) -> dict:
    """Read one document and note what is new in it. Blocking. Returns its record."""
    pid = project["id"]
    cfg = pj.project_config(core.load_global_config(), project)
    rec = new_chapters.load()["docs"].get(pid) or {}
    revision = _revision(service, project["source_doc_id"])
    if revision and revision == rec.get("revision") and not rec.get("found"):
        return new_chapters.record(pid, checked_at=time.time(), error="")
    fresh = extract_chapters(fetch_document(service, project["source_doc_id"]),
                             flatten_child_tabs=cfg.google.flatten_child_tabs)
    known = set(rec.get("known") or new_chapters.keys(pj.load_cached_source(pid)))
    translated = {int(i): r.get("source_hash") or "" for i, r in
                  State.load(cfg.paths.state_file).chapters.items()
                  if str(i).isdigit() and r.get("status") in state_mod.TRANSLATED_STATUSES}
    seen = new_chapters.compare(fresh, known, translated, cfg.translation.min_hangul_fraction)
    ready = new_chapters.settled(rec, seen["new"])
    out = new_chapters.note_found(pid, seen["new"], seen["changed"], revision=revision,
                                  known=sorted(known))
    return {**out, "ready": ready}


async def take_in(pid: str) -> dict:
    """Bring what was found in one novel into the app and queue it. On the event loop."""
    project = core.require_project(pid)
    rec = new_chapters.load()["docs"].get(pid) or {}
    found = rec.get("found") or []
    if not found:
        return {"queued": []}
    cfg = pj.project_config(core.load_global_config(), project)
    chapters = await run_in_threadpool(core.get_chapters, pid, cfg, True)
    if pid in core._offline_projects:
        raise HTTPException(409, "That document can't be opened right now.")
    if pid in core._tabs_waiting or pid in core._tabs_unclear:
        return {"queued": []}  # still found, for when its tabs are in order
    # Only what is still exactly where it was found; anything else is looked at again.
    keys = {(f["index"], f["key"]) for f in found}
    items = [(c.index, False, core.TASK_TRANSLATE) for c in chapters
             if c.paragraphs and (c.index, new_chapters.key(c)) in keys]
    if project.get("archived"):
        pj.update_project(pid, archived=False)
    series = series_mod.series_for_project(pid)
    if series:
        if series.get("archived"):
            series["archived"] = False
            series_mod.write_series(series)
        await run_in_threadpool(core._number_new_chapters, series["id"], series)
    out = core._enqueue_task(pid, cfg, items) if items else {"queued": []}
    new_chapters.record(pid, found=[], found_at=None, known=sorted(
        set(rec.get("known") or []) | {f["key"] for f in found}))
    return out


async def look_everywhere(*, now: bool = False) -> None:
    """Look at every document, one at a time, and act as the setting says.

    ``now`` is the button: the person pressing it has finished adding chapters, so nothing
    waits to settle. It still only queues by itself when the setting is "auto".
    """
    if _look["running"]:
        return
    _look.update(running=True, done=0, total=0, error="")
    try:
        mode = activity.load_settings()["new_chapters"]
        projects = await run_in_threadpool(_watched)
        new_chapters.forget_missing({p["id"] for p in pj.list_projects()})
        _look["total"] = len(projects)
        service = await run_in_threadpool(_docs_service, core.load_global_config())
        took: list[tuple[str, int]] = []
        waiting: list[tuple[str, int]] = []
        for project in projects:
            try:
                rec = await run_in_threadpool(look_at, project, service)
                n = len(rec.get("found") or [])
                if n and mode == "auto" and (now or rec.get("ready")):
                    if (await take_in(project["id"])).get("queued"):
                        took.append((project.get("name") or "A novel", n))
                elif n and mode == "ask" and not rec.get("told"):
                    waiting.append((project.get("name") or "A novel", n))
                    new_chapters.record(project["id"], told=True)
                elif not n and rec.get("told"):
                    new_chapters.record(project["id"], told=False)
            except Exception as exc:  # noqa: BLE001 — one closed document hides no other
                new_chapters.record(project["id"], error=errors.explain(exc).title,
                                    checked_at=time.time())
            _look["done"] += 1
        doc = new_chapters.load()
        new_chapters.save({**doc, "last_look": time.time()})
        for rows, title in ((took, "New chapters are being translated"),
                            (waiting, "New chapters found")):
            if rows:
                remote.notify(title, "\n".join(f"{name}: {n}" for name, n in rows), link="/today")
    except Exception as exc:  # noqa: BLE001 — not signed in to Google, or no internet
        _look["error"] = errors.explain(exc).title
        errors.log_error(errors.explain(exc), where="new-chapters")
        doc = new_chapters.load()
        new_chapters.save({**doc, "last_look": time.time()})
    finally:
        _look["running"] = False


async def _look_again_at_found() -> None:
    """Between the big looks, only at documents with something waiting to settle."""
    if activity.load_settings()["new_chapters"] != "auto" or _look["running"]:
        return
    due = [pid for pid, rec in new_chapters.waiting(new_chapters.load()).items()
           if time.time() - float(rec.get("found_at") or 0) >= new_chapters.SETTLE]
    if not due:
        return
    service = await run_in_threadpool(_docs_service, core.load_global_config())
    for pid in due:
        project = pj.get_project(pid)
        if project is None:
            continue
        try:
            rec = await run_in_threadpool(look_at, project, service)
            if rec.get("ready"):
                n = len(rec["found"])
                if (await take_in(pid)).get("queued"):
                    remote.notify("New chapters are being translated",
                                  f"{project.get('name') or 'A novel'}: {n}", link="/today")
        except Exception as exc:  # noqa: BLE001
            new_chapters.record(pid, error=errors.explain(exc).title, found_at=time.time())


@router.post("/api/new-chapters/look")
async def look_now() -> dict:
    if not _look["running"]:
        task = asyncio.create_task(look_everywhere(now=True))
        core._running_tasks.add(task)
        task.add_done_callback(core._running_tasks.discard)
        await asyncio.sleep(0)
    return dict(_look)


@router.post("/api/new-chapters/{pid}/take")
async def take_new(pid: str) -> dict:
    return await take_in(pid)


def _new_chapter_rows() -> dict:
    doc = new_chapters.load()
    found, changed, errors_ = [], [], []
    for pid, rec in doc["docs"].items():
        project = pj.get_project(pid)
        if project is None:
            continue
        row = {"id": pid, "name": project.get("name") or ""}
        if rec.get("found"):
            found.append({**row, "count": len(rec["found"]),
                          "first": rec["found"][0]["index"], "found_at": rec.get("found_at")})
        if rec.get("changed"):
            changed.append({**row, "chapters": rec["changed"]})
        if rec.get("error"):
            errors_.append({**row, "error": rec["error"]})
    return {"found": found, "changed": changed, "errors": errors_, "look": dict(_look),
            "last_look": doc.get("last_look")}


# ---- where a finished novel's notice leads ----------------------------------------------

def link_for(pid: str) -> str:
    """The page to open for a novel that just finished: Posting with it picked when it is
    on the site, else the novel itself."""
    series = series_mod.series_for_project(pid)
    if series and series.get("publish_targets"):
        return f"/posting?sid={series['id']}"
    return f"/novel/{pid}"


# ---- the queue's order ------------------------------------------------------------------

class QueueOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pids: list[str] = Field(default_factory=list)


@router.put("/api/queue/order")
async def set_queue_order(body: QueueOrder) -> dict:
    """The order novels take their turns in. Parts of one series keep their reading order:
    part 3 needs the names part 2 settles, so moving one brings the parts before it along."""
    active = dict(core._active_job_by_project)
    order: list[str] = []
    for pid in [*body.pids, *active]:
        if pid not in active or pid in order:
            continue
        series = series_mod.series_for_project(pid)
        for other in (series_mod.member_ids(series) if series else [pid]):
            if other in active and other not in order:
                order.append(other)
            if other == pid:
                break
    core._active_job_by_project.clear()
    core._active_job_by_project.update({pid: active[pid] for pid in order})
    for jid in active.values():
        job = core._jobs.get(jid)
        # Wake only what is holding: a rate-limit wait must not be cut short.
        if job is not None and not job.done and job.hold is not None:
            job.wake.set()
    return {"order": order}


# ---- putting posted parts away ----------------------------------------------------------

def archive_posted(sid: str, target_id: str | None = None) -> list[str]:
    """Archive the parts of a series with nothing left to do, after a posting run.

    Only then, never on a sweep: a novel the user keeps on the shelf, or takes back out of
    the archive, is theirs to place. New chapters bring a part back (see take_in).
    """
    if not activity.load_settings()["auto_archive"]:
        return []
    put_away = []
    try:
        for pid in posting.parts_all_posted(sid, target_id):
            project = pj.get_project(pid)
            jid = core._active_job_by_project.get(pid)
            busy = jid in core._jobs and not core._jobs[jid].done if jid else False
            if project and not project.get("archived") and not busy:
                pj.update_project(pid, archived=True)
                put_away.append(project.get("name") or pid)
    except Exception as exc:  # noqa: BLE001 — tidying up never fails a finished run
        errors.log_error(errors.explain(exc), where=f"auto-archive/{sid}")
    return put_away


# ---- the page ---------------------------------------------------------------------------

def _ready_rows() -> list[dict]:
    from .posting import posting_available
    unpriced = {r["sid"] for r in _unpriced_rows()}
    return [{"sid": r["sid"], "name": r["name"], "ready": r["ready"], "side_ready": r["side_ready"],
             "numbers": posting.number_runs(r["ready_numbers"]), "trusted": r["site"]["trusted"]}
            for r in posting_available()["series"]
            if (r["ready"] or r["side_ready"]) and r["sid"] not in unpriced]


def _unpriced_rows() -> list[dict]:
    """Novels connected to a page with no price given yet. Until the page has been read and
    the price set, their chapters are not "ready": most may be up there already."""
    return [{"sid": s["id"], "name": s.get("name") or "",
             "read": bool(posting.load_site(s["id"], t["id"]).get("fetched_at"))}
            for s in series_mod.list_series() if not s.get("archived")
            for t in (s.get("publish_targets") or [])[:1]
            if t.get("price_unset") and not t.get("coin_price") and not t.get("free_through")]


def _title_key(name: str) -> str:
    return series_mod.normalize_title(name).translate({0x2019: "'", 0x2018: "'", 0x201C: '"',
                                                       0x201D: '"'})


def _free_pages() -> dict[str, dict]:
    """The studio's own pages no novel here is connected to, by title. A title two pages
    share is left out: which one is meant is not for a rule to decide."""
    doc = importing.load_catalogue()
    used = importing._linked_series_uids()
    pages: dict[str, dict | None] = {}
    for row in doc["series"] if doc["studio_uid"] else []:
        key = _title_key(row.get("name") or "")
        pages[key] = None if key in pages else {
            "name": row["name"],
            "url": f"https://meiko.studio/page/{doc['studio_uid']}/series/{row['uid']}/"}
        if row["uid"] in used:
            pages[key] = None
    return {k: v for k, v in pages.items() if k and v}


def _unlinked_rows() -> list[dict]:
    """Translated novels no meiko page is connected to, so they can't be posted from here.

    ``match`` is the page of the same title already on meiko, if there is one: that novel
    needs connecting, not a second page. Put-away novels are listed only when they have one.
    """
    rows = []
    taken: set[str] = set()
    pages = _free_pages()
    for s in series_mod.list_series():
        taken.update(series_mod.member_ids(s))
        match = pages.get(_title_key(s.get("name") or ""))
        if s.get("publish_targets") or (s.get("archived") and not match):
            continue
        done = sum(_translated_count(pid) for pid in series_mod.member_ids(s))
        if done:
            first = pj.get_project(next(iter(series_mod.member_ids(s)), "")) or {}
            rows.append({"sid": s["id"], "pid": None, "name": s.get("name") or "", "done": done,
                         "synopsis": first.get("synopsis") or "", "page": s.get("new_page"),
                         "match": match})
    for p in pj.list_projects():
        match = pages.get(_title_key(p.get("name") or ""))
        if p["id"] in taken or (p.get("archived") and not match):
            continue
        done = _translated_count(p["id"])
        if done:
            rows.append({"sid": None, "pid": p["id"], "name": p.get("name") or "", "done": done,
                         "synopsis": p.get("synopsis") or "", "page": None, "match": match})
    return rows


def _translated_count(pid: str) -> int:
    return sum(1 for r in activity._chapters(pj.PROJECTS_DIR / pid / "state.json").values()
               if isinstance(r, dict) and r.get("status") in state_mod.TRANSLATED_STATUSES)


def _review_rows() -> list[dict]:
    by_novel: dict[str, dict] = {}
    for item in core.review_inbox()["items"]:
        row = by_novel.setdefault(item["project_id"], {
            "pid": item["project_id"], "name": item["project_name"], "chapters": []})
        row["chapters"].append(item["index"])
    return list(by_novel.values())


@router.get("/api/today")
def today() -> dict:
    """What there is to do, each with somewhere to do it."""
    return {
        "ready": _ready_rows(),
        "review": _review_rows(),
        "unlinked": _unlinked_rows(),
        "unpriced": _unpriced_rows(),
        "new_chapters": _new_chapter_rows(),
        "notes": [{"pid": p["id"], "name": p.get("name") or "", "notes": p["notes"]}
                  for p in pj.list_projects() if (p.get("notes") or "").strip()],
        "activity": core.activity_snapshot(brief=True),
    }


# ---- the morning summary ----------------------------------------------------------------

def _translated_since(since: float) -> int:
    n = 0
    for p in pj.list_projects():
        for r in activity._chapters(pj.PROJECTS_DIR / p["id"] / "state.json").values():
            if isinstance(r, dict) and r.get("status") in state_mod.TRANSLATED_STATUSES:
                at = activity._epoch(state_mod.translated_at(r))
                n += at is not None and at >= since
    return n


def morning_text(now: float) -> str:
    done = _translated_since(now - 86400)
    lines = [f"{done} chapter{'' if done == 1 else 's'} translated in the last day."]
    ready = _ready_rows()
    if ready:
        lines.append("Ready to post:")
        lines += [f"- {r['name']}: {r['ready'] + r['side_ready']}" for r in ready[:12]]
        if len(ready) > 12:
            lines.append(f"- and {len(ready) - 12} more")
    review = sum(len(r["chapters"]) for r in _review_rows())
    if review:
        lines.append(f"To look over: {review}.")
    left = core.activity_snapshot(brief=True)["queued"]
    if left:
        lines.append(f"Still translating: {left}.")
    return "\n".join(lines)


async def _maybe_good_morning() -> None:
    settings = activity.load_settings()
    now = datetime.now()
    if not settings["morning_summary"] or now.hour != settings["morning_hour"]:
        return
    doc = new_chapters.load()
    if doc.get("morning") == now.date().isoformat():
        return
    # Marked first: a summary that fails is skipped for the day, never sent every minute.
    new_chapters.save({**doc, "morning": now.date().isoformat()})
    text = await run_in_threadpool(morning_text, time.time())
    remote.notify("Good morning", text, link="/today")


async def keep_house() -> None:
    """Every minute: is a look due, has something settled, is it time for the summary."""
    started = time.time()
    while True:
        await asyncio.sleep(TICK)
        try:
            await _maybe_good_morning()
            last = float(new_chapters.load().get("last_look") or 0)
            if (activity.load_settings()["new_chapters"] != "off"
                    and time.time() - started >= new_chapters.FIRST_LOOK
                    and time.time() - last >= new_chapters.EVERY):
                await look_everywhere()
            else:
                await _look_again_at_found()
        except Exception as exc:  # noqa: BLE001 — a bad minute must not end the loop
            errors.log_error(errors.explain(exc), where="housekeeping")


# ---- setting a novel up -----------------------------------------------------------------

class SetupLook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str


@router.post("/api/setup/look")
async def setup_look(body: SetupLook) -> dict:
    """What a pasted link is, and what it seems to carry on from. Writes nothing."""
    doc_id = pj.extract_doc_id(body.url)
    if not doc_id:
        raise HTTPException(400, "Could not find a Google Doc id in that link.")
    existing = pj.find_project_by_doc(doc_id)
    if existing:
        raise HTTPException(409, {"message": "A novel with this document already exists.",
                                  "project_id": existing["id"]})

    def read() -> tuple[str, int]:
        cfg = core.load_global_config()
        document = fetch_document(_docs_service(cfg), doc_id)
        chapters = extract_chapters(document, flatten_child_tabs=cfg.google.flatten_child_tabs)
        return str(document.get("title") or "").strip(), sum(1 for c in chapters if c.paragraphs)
    try:
        title, count = await run_in_threadpool(read)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, "Couldn't open that document. Check it's a Google Doc you can "
                                 "open, and that Google is connected in Settings.") from exc
    return {"title": title, "chapters": count, "series": setup_novel.guess_series(title, doc_id)}


class SetupNovel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    name: str = ""
    synopsis: str = ""
    # {"kind": "series" | "novel", "id": ...} it carries on from, or None for a new story.
    continues: dict | None = None
    translate: bool = True


def _join(pid: str, continues: dict) -> str:
    """Put the new document after what it carries on from. Returns the series' id."""
    from . import series as series_routes
    if continues.get("kind") == "series":
        series_routes.add_series_member_route(
            continues["id"], series_routes.AddMember(project_id=pid))
        return continues["id"]
    first = pj.get_project(str(continues.get("id") or ""))
    if first is None:
        raise HTTPException(400, "The novel it carries on from is gone.")
    base, _, _ = series_mod.split_title(first.get("name") or "")
    made = series_routes.create_series_route(series_routes.CreateSeries(
        name=base or first.get("name") or "", project_ids=[first["id"], pid]))
    return made["id"]


def _share_glossary(sid: str) -> bool:
    """One glossary for the series, when its parts don't disagree. A disagreement is left
    for the person to settle on the series page; until then each part keeps its own."""
    from .. import glossary_merge
    if series_mod.get_series(sid).get("glossary_merged_at"):
        return True
    if glossary_merge.merge_glossaries(sid, {}, dry_run=True).get("conflicts"):
        return False
    glossary_merge.merge_glossaries(sid, {}, dry_run=False)
    return True


def _start_names(pid: str, title: str, synopsis: str, opening: str) -> dict:
    """Names, pronouns and the premise from the synopsis. What the author settled goes into
    the glossary; a spelling that is only a guess waits in Pending for the user."""
    cfg = pj.project_config(core.load_global_config(), core.require_project(pid))
    read = setup_novel.read_synopsis(Translator(cfg.anthropic, cfg.translation),
                                     title=title, synopsis=synopsis, opening=opening)
    if read is None:
        return {"names": 0, "unsure": [], "title": ""}
    sure = [e for e in read["entries"] if e["sure"]]
    unsure = [e for e in read["entries"] if not e["sure"] and e["korean"]]
    with glossary_lock(cfg.paths.glossary_json):
        glossary = Glossary.load(cfg.paths.glossary_json)
        added = 0
        for e in sure:
            if e["korean"] and e["korean"] in glossary:
                continue  # an earlier part of the series settled it
            glossary.add(GlossaryEntry(**{k: e[k] for k in
                                          ("korean", "english", "type", "note", "pronoun")}))
            added += 1
        glossary.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        pending = load_pending(cfg.paths.glossary_pending)
        have = {p.get("korean") for p in pending}
        waiting = [e for e in unsure if e["korean"] not in glossary and e["korean"] not in have]
        save_pending(cfg.paths.glossary_pending, [
            *[{**{k: e[k] for k in ("korean", "english", "type", "note", "pronoun")},
               "register": "", "chapter": 1} for e in waiting], *pending])
    cast = [{"english": e["english"], "korean": e["korean"], "pronoun": e["pronoun"],
             "relations": e["note"], "register": ""} for e in read["entries"] if e["type"] == "name"]
    notes = story_mod.clean_memory({"so_far": read["premise"], "cast": cast})
    if notes:
        story_mod.save_memory(pj.PROJECTS_DIR / pid, 0, notes)
    return {"names": added, "unsure": [e["english"] for e in waiting], "title": read["title"]}


@router.post("/api/setup")
async def setup_novel_route(body: SetupNovel) -> dict:
    """Add a novel and do the rest: its series, numbering, shared glossary, starting names,
    and the translation itself. Each step after adding it can fail without undoing the ones
    before; ``problems`` says what is left to do by hand."""
    project = await core.create_project(core.CreateProject(url=body.url, name=body.name))
    pid = project["id"]
    problems: list[str] = []
    cfg = pj.project_config(core.load_global_config(), project)
    chapters = await run_in_threadpool(core.get_chapters, pid, cfg, True)
    project = core.require_project(pid)
    project["chapter_count"] = len(chapters)
    pj._write_project(project)
    sid = None
    if body.continues:
        try:
            sid = await run_in_threadpool(_join, pid, body.continues)
            from .series import series_mapping
            await series_mapping(sid, refresh=True)
            if not await run_in_threadpool(_share_glossary, sid):
                problems.append("The parts spell some names differently, so they don't share a "
                                "glossary yet. Settle it on the series page.")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"It wasn't added to its series: {_plain(exc)}")
    names = {"names": 0, "unsure": [], "title": ""}
    if body.synopsis.strip():
        pj.update_project(pid, synopsis=body.synopsis)
        opening = next((stripped_chapter(c).text for c in chapters if c.paragraphs), "")
        try:
            names = await run_in_threadpool(_start_names, pid, project["name"], body.synopsis,
                                            opening)
        except (RateLimitedError, TranslatorError) as exc:
            problems.append(f"The synopsis wasn't read: {_plain(exc)}")
    queued: list = []
    if body.translate:
        project = core.require_project(pid)
        cfg = pj.project_config(core.load_global_config(), project)
        items = core._resolve_items(pid, cfg, core.TranslateRequest())
        queued = core._enqueue_task(pid, cfg, items)["queued"] if items else []
    return {"id": pid, "series_id": sid, "names": names["names"], "unsure": names["unsure"],
            "suggested_title": names["title"], "queued": len(queued), "problems": problems}


# ---- a novel's page on meiko --------------------------------------------------------------
#
# Night Reader never makes the page. It keeps what goes on it, the extension types that into
# the site's own form, and the person presses the site's button.

class MeikoPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sid: str | None = None
    pid: str | None = None
    title: str
    synopsis: str = ""
    # Always asked, never guessed: a price is hard to take back once readers have paid.
    free_through: int = Field(ge=0)
    coin_price: int = Field(ge=0)


def _series_of(sid: str | None, pid: str | None, name: str) -> dict:
    """The series posting works on, made for a novel that is still on its own."""
    if not sid:
        core.require_project(pid or "")
        series = series_mod.series_for_project(pid)
        if series is None:
            from . import series as series_routes
            sid = series_routes.create_series_route(series_routes.CreateSeries(
                name=name, project_ids=[pid]))["id"]
        else:
            sid = series["id"]
    return core.require_series(sid)


class ConnectPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sid: str | None = None
    pid: str | None = None


@router.post("/api/meiko-pages/connect")
async def connect_known_page(body: ConnectPage) -> dict:
    """Connect a novel to the page of the same title already on meiko.

    The page is looked up again here rather than taken from the browser. No price is
    guessed: runs with paid chapters are refused until somebody sets one.
    """
    row = next((r for r in await run_in_threadpool(_unlinked_rows)
                if (body.sid and r["sid"] == body.sid) or (body.pid and r["pid"] == body.pid)), None)
    if row is None or not row["match"]:
        raise HTTPException(409, "No page with this title is waiting on meiko.")
    series = _series_of(row["sid"], row["pid"], row["match"]["name"])
    series["publish_targets"] = [{"id": "t1", "site": "meiko", "series_url": row["match"]["url"],
                                  "free_through": 0, "coin_price": 0, "price_unset": True}]
    series.pop("new_page", None)
    series_mod.write_series(series)
    # Posting needs the chapters numbered; this keeps a numbering already settled.
    from . import series as series_routes
    await series_routes.series_mapping(series["id"])
    return {"sid": series["id"], "series_url": row["match"]["url"]}


@router.post("/api/meiko-pages")
def save_meiko_page(body: MeikoPage) -> dict:
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "The page needs a title.")
    series = _series_of(body.sid, body.pid, title)
    sid = series["id"]
    if any(t.get("series_url") for t in series.get("publish_targets") or []):
        raise HTTPException(409, "This novel already has a page on meiko.")
    series["new_page"] = {"title": title, "synopsis": body.synopsis.strip(),
                          "free_through": body.free_through, "coin_price": body.coin_price}
    series_mod.write_series(series)
    return {"sid": sid, **series["new_page"]}


@router.get("/api/meiko-pages")
def meiko_pages() -> dict:
    """The new novels whose page is written here and not made there yet."""
    return {"pages": [{"sid": s["id"], **s["new_page"]} for s in series_mod.list_series()
                      if s.get("new_page")]}


class LinkPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sid: str
    url: str


@router.post("/api/meiko-pages/link")
async def link_meiko_page(body: LinkPage) -> dict:
    series = core.require_series(body.sid)
    page = series.get("new_page")
    if not page:
        raise HTTPException(409, "This novel isn't waiting for a page.")
    found = re.match(r"https://meiko\.studio/page/[^/?#]+/series/[^/?#]+", body.url)
    if not found:
        raise HTTPException(400, "That isn't a novel's page on meiko.")
    url = found[0] + "/"
    for other in series_mod.list_series():
        if any(posting._url_matches(t["series_url"], url)
               for t in other.get("publish_targets") or [] if t.get("series_url")):
            raise HTTPException(409, f"That page already belongs to {other.get('name')}.")
    series["publish_targets"] = [{"id": "t1", "site": "meiko", "series_url": url,
                                  "free_through": page["free_through"],
                                  "coin_price": page["coin_price"]}]
    series.pop("new_page")
    series_mod.write_series(series)
    # Posting needs the chapters numbered; this keeps a numbering already settled.
    from . import series as series_routes
    await series_routes.series_mapping(series["id"])
    return {"sid": body.sid, "series_url": url}


# ---- who is who --------------------------------------------------------------------------

@router.get("/api/projects/{pid}/cast")
def cast(pid: str) -> dict:
    """The newest story notes: who the characters are and what has happened so far."""
    core.require_project(pid)
    folder = pj.PROJECTS_DIR / pid
    numbers = sorted((int(p.stem) for p in (folder / "story").glob("*.json") if p.stem.isdigit()),
                     reverse=True)
    for index in numbers:
        notes = story_mod.load_memory(folder, index)
        if notes:
            glossary = Glossary.load(_glossary_file(pid))
            settled = {e.korean: e for e in glossary.entries() if e.korean}
            rows = []
            for c in notes.get("cast") or []:
                e = settled.get(c.get("korean") or "")
                rows.append({**c, "english": e.english if e else c["english"],
                             "pronoun": (e.pronoun if e else "") or c.get("pronoun") or ""})
            return {"chapter": index, "so_far": notes.get("so_far") or "", "cast": rows}
    return {"chapter": None, "so_far": "", "cast": []}


def _glossary_file(pid: str):
    return pj.project_config(core.load_global_config(), core.require_project(pid)).paths.glossary_json


def _plain(exc: Exception) -> str:
    return str(getattr(exc, "detail", None) or exc)[:300]
