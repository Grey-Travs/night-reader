"""Posting to the site and reading published novels back: what the browser extension talks to.

Moved out of server/app.py as it was. ``core`` is that module, looked up when a request
comes in, so what they share (the jobs, the chapter cache) stays in one place.
"""

from __future__ import annotations

import re
from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from .. import errors, importing, posting, remote, series as series_mod, site_health

from server import app as core

router = APIRouter()


# ----------------------------------------------------------------------------- posting
# Publishing finished chapters to the site that hosts them. The clicking happens in a
# browser extension running inside the user's own Chrome — the account cannot be shared,
# and since Chrome 136 nothing outside the browser can drive its everyday session. These
# endpoints are what that extension talks to: Python decides WHAT to post and records what
# happened, the extension only drives the page.
#
# NOTE ON ROUTE ORDER: all of these are literal paths under /api/posting/, so they cannot
# collide with a {param} route. Keep it that way.

class PostResult(BaseModel):
    sid: str
    target_id: str = "default"
    title: str
    project_id: str = ""
    index: int | None = None
    global_number: int | None = Field(default=None, alias="global")
    # posted | failed | skipped | needs-attention | creating
    #
    # "creating" is written BEFORE the site is asked to make the chapter, and is the only
    # durable trace of an attempt whose reply never came back. It never blocks a post --
    # plan_run counts only "posted" -- and the later "posted" replaces it, because record()
    # upserts on the title.
    status: str = "posted"
    remote_url: str = ""
    # The site's own id for the chapter. Kept so a chapter posted in an earlier session can
    # be changed later without matching it by name against whatever list the page happens
    # to have fetched.
    remote_id: str = ""
    price_coins: int = 0
    error: str = ""
    model_config = ConfigDict(populate_by_name=True)


@router.get("/api/posting/adapter")
def posting_adapter(site: str = "meiko") -> dict:
    """The site's locators and limits.

    Served from a TOML file the user can edit, so a redesign on the site is a one-line fix
    here rather than a code change plus an extension reload.
    """
    try:
        return posting.load_adapter(site)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


class SiteHealth(BaseModel):
    status: str
    problems: list[str] = Field(default_factory=list)
    version: str = ""


@router.get("/api/posting/health")
def posting_health() -> dict:
    return site_health.load()


@router.post("/api/posting/health")
def record_posting_health(body: SiteHealth) -> dict:
    """What the extension saw when it checked that meiko still works as posting expects."""
    if site_health.record(body.status, body.problems, body.version):
        remote.notify("meiko has changed",
                      "Hold off posting. The Posting page says what is different.")
    return site_health.load()


class ImportTargets(BaseModel):
    # The site's own series export: Title, Type, Status, Views, Admin URL.
    csv: str = ""


class ApplyTargets(BaseModel):
    assignments: list[dict] = Field(default_factory=list)


@router.post("/api/posting/targets/match")
def posting_targets_match(body: ImportTargets) -> dict:
    """Pair each linked series with its admin page, from the site's own series export.

    Reports only — nothing is written. Exact title matches are safe to apply in bulk;
    near-matches are listed separately because a rule should not decide whether
    "The Loathsome Scapegoat" and "That Loathsome Scapegoat" are the same novel.
    """
    return posting.match_targets(body.csv)


@router.post("/api/posting/targets/apply")
def posting_targets_apply(body: ApplyTargets) -> dict:
    """Write the publishing URLs. Pricing on each series is left untouched."""
    return posting.apply_targets(body.assignments)


@router.get("/api/posting/match")
def posting_match(url: str) -> dict:
    """Which series, if any, publishes to the page the extension is looking at.

    The extension knows its own URL and nothing else, so this is how it finds out what it
    is standing in front of — rather than the user having to copy a series id into the
    browser. Matched on the target's stored series URL, ignoring a trailing slash.
    """
    wanted = (url or "").rstrip("/")
    for series in series_mod.list_series():
        for target in series.get("publish_targets") or []:
            stored = str(target.get("series_url") or "").rstrip("/")
            # startswith, because the extension may be on a chapter page BELOW the series
            # URL rather than on the series page itself.
            if stored and wanted.startswith(stored):
                mapping = series_mod.load_mapping(series["id"])
                return {
                    "found": True,
                    "sid": series["id"],
                    "name": series.get("name") or "",
                    "target_id": target.get("id") or "default",
                    "free_through": target.get("free_through") or 0,
                    "coin_price": target.get("coin_price") or 0,
                    "resolved": bool(mapping),
                }
    return {"found": False}


@router.get("/api/posting/plan")
async def posting_plan(sid: str, target_id: str | None = None,
                       start: int | None = None, end: int | None = None,
                       site: str = "meiko") -> dict:
    """Everything a run would post, and every reason a chapter might be held back.

    Opens no browser. The one thing it may write is the numbering for chapters newly
    added at the end of a document (see _number_new_chapters); the plan itself writes
    nothing. Reads each chapter off disk to measure it, hence the threadpool.
    """
    series = core.require_series(sid)
    # Before planning, so chapters just added to a document are in the plan rather than
    # silently missing from it. Planning itself still writes nothing.
    auto = await run_in_threadpool(core._number_new_chapters, sid, series)
    try:
        plan = await run_in_threadpool(
            posting.plan_run, sid, target_id, start=start, end=end, adapter_name=site
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**plan, "auto_numbered": auto["added"], "unnumbered": auto["waiting"]}


@router.get("/api/posting/available")
def posting_available() -> dict:
    """Every series with a publishing link, and how many chapters each has ready to post.

    The overview at the top of the Posting page. A quick count per series
    (posting.availability), not a plan: the plan for the series picked still decides what
    a run posts. Chapters newly added to the end of a document are numbered first, the
    same as on the Series and Posting pages, so they are counted. Views come from the
    studio's own series list the extension pushes, so the busiest novels sort first.
    """
    views = {}
    for row in importing.load_catalogue().get("series") or []:
        views[str(row.get("uid") or "")] = int(row.get("views") or 0)
    out = []
    for series in series_mod.list_series():
        for target in series.get("publish_targets") or []:
            if (target.get("site") or "meiko") != "meiko":
                continue
            sid = series["id"]
            try:
                auto = core._number_new_chapters(sid, series, quick=True)
                summary = posting.availability(sid, target.get("id"))
            except Exception as exc:  # noqa: BLE001 — one bad series must not hide the rest
                errors.log_error(errors.explain(exc), where=f"posting/available/{sid}")
                continue
            match = re.search(r"/series/([^/?#]+)", str(target.get("series_url") or ""))
            out.append({
                "sid": sid,
                "name": series.get("name") or "",
                "archived": bool(series.get("archived")),
                "views": views.get(match.group(1), 0) if match else 0,
                **summary,
                "auto_numbered": auto["added"],
                "unnumbered": auto["waiting"],
            })
    out.sort(key=lambda r: (-r["views"], r["name"].casefold()))
    return {"series": out, "fresh_seconds": posting.FRESH_READING_SECONDS}


@router.get("/api/posting/payload")
async def posting_payload(sid: str, project_id: str, index: int,
                          site: str = "meiko", target_id: str | None = None) -> dict:
    """One chapter's title and finished HTML, ready to paste."""
    core.require_series(sid)
    try:
        return await run_in_threadpool(
            posting.chapter_payload, sid, project_id, index, adapter_name=site,
            target_id=target_id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/posting/ledger")
def posting_ledger(sid: str, target_id: str = "default") -> dict:
    core.require_series(sid)
    return posting.load_ledger(sid, target_id)


@router.delete("/api/posting/ledger")
def forget_posting_entry(sid: str, target_id: str = "default", title: str | None = None,
                         project_id: str | None = None, index: int | None = None) -> dict:
    """Take a chapter back out of the ledger, so it can be posted again.

    Deliberately a separate route from recording one. Everything else here only ever adds
    to the ledger, and the only way past a stale "already posted" was to change the
    chapter's title -- the same title-keying that let one chapter go up three times under
    three different numbers. Repairing that by hand meant editing the JSON on disk.

    Removing an entry does NOT touch the site: the chapter stays published until it is
    deleted there. This only says "stop treating it as already done".
    """
    core.require_series(sid)
    try:
        return posting.forget(sid, target_id, title=title,
                              project_id=project_id, index=index)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/posting/result")
def posting_result(body: PostResult) -> dict:
    """Record what happened to one chapter.

    Keyed on the chapter's title, because that is what the site displays and what a resume
    has to match against the live chapter list. A failed attempt is recorded too, and with
    its title — that is what lets a retry find the half-finished chapter already on the
    site and continue into it instead of creating a second one, which matters because
    deleting a chapter there has to be confirmed by retyping its name.
    """
    core.require_series(body.sid)
    entry = {
        "title": body.title,
        "project_id": body.project_id,
        "index": body.index,
        # The Korean this chapter was translated from. Recorded so the ledger can still
        # recognise it after a renumber has changed the title it generates -- which is
        # the one thing every other guard here is blind to. Empty when the caller did not
        # say which chapter it was, and the title carries it as before.
        "source_hash": posting.source_digest(body.project_id, body.index),
        "global": body.global_number,
        "status": body.status,
        "remote_url": body.remote_url,
        "remote_id": body.remote_id,
        "price_coins": body.price_coins,
        "error": body.error,
        "at": series_mod.now(),
    }
    if body.status == "creating":
        # Held until no other tab is making a chapter; see posting.wait_to_create.
        posting.wait_to_create(body.sid, body.title)
        return posting.record(body.sid, body.target_id, entry)
    try:
        return posting.record(body.sid, body.target_id, entry)
    finally:
        posting.done_creating(body.sid, body.title)



# --- the run request -------------------------------------------------------
# How the app asks the browser to post, which it could not do before: the extension panel
# on the site's own tab was the only trigger, so the Posting page could preview a run but
# never start one.
#
# A queued run lives in a FILE rather than in the in-memory job registry, because it waits
# for a browser and so has to survive a restart of this process. That is also what makes
# triggering from a phone work — the run waits on disk, not in whatever tab pressed Start.
#
# Progress is polled, not streamed. See the long note on Job in this file: registration
# there is welded to spawning a Python coroutine, publish() must happen on the event loop,
# and the worker's own finally would close the stream before the extension began. Posting
# emits one event per chapter, roughly every ten to twenty seconds, so a durable file read
# every two seconds is both simpler and worth more than the latency.
#
# EVERY one of these is called from the extension's SERVICE WORKER, never its content
# script: MV3 grants the worker cross-origin access through host_permissions, so meiko can
# stay out of this app's CORS list. Adding a call from the content script would force that
# list open. Keep it in background.js.

class SiteSnapshot(BaseModel):
    sid: str
    target_id: str = "default"
    # The site's own chapter records: title plus paid/coins/state/remote_id. Richer than
    # titles alone, which is what lets the plan say a chapter went up at the wrong price
    # or is still private.
    rows: list[dict] = Field(default_factory=list)
    # How to fold this into what is already stored. Merge is the default and the safe
    # direction -- see write_site.
    mode: str = "merge"
    # Where the reading came from: "api" for the site's own records, "dom" for a scrape of
    # the page. Recorded so a thin reading is recognisable later.
    source: str = ""
    # Still accepted so an extension that has not been reloaded keeps working.
    titles: list[str] = Field(default_factory=list)
    # The coin value in each paid row. The site export carries no price anywhere, and this
    # is the only place it is visible, so this is how the app learns what a series charges
    # instead of the number being typed in once per series.
    prices: list[int] = Field(default_factory=list)


class RunOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int | None = None
    end: int | None = None
    up_to: int | None = None
    limit: int | None = None
    post_state: str = "public"


class RunRequest(BaseModel):
    sid: str
    target_id: str | None = None
    options: RunOptions = Field(default_factory=RunOptions)


class RunTarget(BaseModel):
    sid: str
    target_id: str | None = None


class ClaimRequest(BaseModel):
    # The tab's own URL, so a browser sitting on some other novel never picks up work.
    url: str = ""
    # Generated by the extension. The only thing stopping a second tab taking over a live
    # run, which on a coin platform is what stops a chapter being posted (and charged) twice.
    token: str = ""


class ProgressReport(BaseModel):
    sid: str
    target_id: str = "default"
    token: str = ""
    event: dict = Field(default_factory=dict)


@router.post("/api/posting/site")
def posting_site(body: SiteSnapshot) -> dict:
    """Record the chapter list the extension just read off the site.

    Python has no session on the site and no business having one, so this is the only way
    the plan can know what is already published. Without it, a series that was being posted
    by hand long before this app existed reads as entirely unposted.
    """
    core.require_series(body.sid)
    # Rows when the extension sends them, titles when it is an older build that does not.
    rows = body.rows or body.titles
    try:
        return posting.write_site(body.sid, body.target_id, rows,
                                  body.prices or None, mode=body.mode,
                                  source=body.source)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/posting/run")
async def posting_run_start(body: RunRequest) -> dict:
    """Queue a posting run. Writes nothing to the site.

    Reads every chapter in range off disk to work out what the run covers, hence the
    threadpool — the same reason /api/posting/plan is async.
    """
    core.require_series(body.sid)
    try:
        return await run_in_threadpool(
            posting.request_run, body.sid, body.target_id,
            options=body.options.model_dump(),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/posting/run")
def posting_run_get(sid: str, target_id: str = "default") -> dict:
    """The current run and its progress, or nothing. Polled by the Posting page.

    Cheap on purpose: one small JSON read, no chapter files touched, so a two-second poll
    costs nothing. ``stalled`` is worked out here rather than by any timer.
    """
    core.require_series(sid)
    return {"run": posting.run_view(posting.load_run(sid, target_id)),
            "stale_after": posting.STALE_AFTER_SECONDS,
            "poll_seconds": posting.CLAIM_POLL_SECONDS}


@router.delete("/api/posting/run")
def posting_run_cancel(sid: str, target_id: str | None = None) -> dict:
    """Stop a run. The browser finds out on its next report and stops there.

    A chapter already in flight finishes: interrupting between creating it and filling it
    is what leaves a half-made chapter on the site, and deleting one there has to be
    confirmed by retyping its name.
    """
    core.require_series(sid)
    try:
        return {"run": posting.cancel_run(sid, target_id)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/posting/run/resume")
def posting_run_resume(body: RunTarget) -> dict:
    """Put a stalled or stopped run back in the queue, keeping its progress."""
    core.require_series(body.sid)
    try:
        return {"run": posting.resume_run(body.sid, body.target_id)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/posting/claim")
def posting_claim(body: ClaimRequest) -> dict:
    """Hand this tab the queued run for the series it is on, once.

    Called on a timer by the extension while it sits on the site. A compare-and-set: only
    a queued run is handed out, and handing it out marks it as taken, so a second tab gets
    nothing rather than posting the same chapters in parallel.
    """
    try:
        return {"run": posting.claim_run(body.url, body.token)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/posting/progress")
def posting_progress(body: ProgressReport) -> dict:
    """A heartbeat and one thing that just happened, from the browser doing the posting.

    Answers with ``cancelled`` so a Cancel pressed in the app reaches the extension on its
    next report — the same cooperative stop a translation uses, polled instead of awaited.
    """
    core.require_series(body.sid)
    try:
        out = posting.record_progress(body.sid, body.target_id, body.token, body.event)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if (body.event or {}).get("kind") == "finished" and out["run"].get("state") == "done":
        from .today import archive_posted
        archive_posted(body.sid, body.target_id)
        summary = posting.batch_summary(body.sid, body.target_id)
        if summary:
            remote.notify(*summary)
    return out


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sids: list[str] = Field(default_factory=list)
    post_state: str = "public"


@router.post("/api/posting/batch/plan")
async def posting_batch_plan(body: Batch) -> dict:
    """What posting these novels one after another would do. Writes nothing."""
    return {"novels": await run_in_threadpool(posting.batch_plan, body.sids)}


@router.post("/api/posting/batch")
async def posting_batch(body: Batch) -> dict:
    try:
        return await run_in_threadpool(
            lambda: posting.request_batch(body.sids, post_state=body.post_state))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class NextPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str


@router.post("/api/posting/next")
def posting_next(body: NextPage) -> dict:
    """Where an idle meiko tab should go to carry a batch on, if anywhere."""
    return {"url": posting.next_page(body.token)}




# ----------------------------------------------------------------------------- importing
# Reading a novel that is already published back into the library.
#
# About 50 novels are live on the site with no local project, and picking one up meant
# copying every posted chapter into a Google Doc by hand. The site answers its whole
# chapter list, text included, in a single request -- so the Doc step disappears rather
# than being automated.
#
# Python cannot read the site: it has no session there and no business having one. The
# extension reads it from inside the logged-in browser and hands over plain records; every
# decision about what lands on disk is made in server/importing.py where it can be tested.
#
# As with the posting endpoints, the extension calls these from its SERVICE WORKER, never
# from its content script -- MV3 grants the worker cross-origin access through
# host_permissions, so meiko stays out of this app's CORS list.


class SiteChapter(BaseModel):
    title: str = ""
    html: str = ""
    # The site's own values, kept so the ledger can address a chapter this app never made.
    remote_id: str = ""
    remote_uid: str = ""
    paid: bool = False
    coins: int = 0
    state: str = ""


class SiteCatalogue(BaseModel):
    studio_uid: str = ""
    series: list[dict] = Field(default_factory=list)


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = ""
    series_uid: str = ""
    series_url: str = ""
    site: str = "meiko"
    chapters: list[SiteChapter] = Field(default_factory=list)


@router.post("/api/import/catalogue")
def import_catalogue(body: SiteCatalogue) -> dict:
    """Record the studio's own series list, so the Import page has something to offer."""
    try:
        importing.write_catalogue(body.series, studio_uid=body.studio_uid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return importing.candidates()


@router.get("/api/import/candidates")
def import_candidates() -> dict:
    """Every series on the site, each marked with whether it is already in the library.

    Marked rather than filtered: a list that silently omits rows cannot be checked, and
    "why is that novel missing" is a worse question than "why is that row greyed out".
    """
    return importing.candidates()


@router.post("/api/import/preview")
async def import_preview(body: ImportRequest) -> dict:
    """What importing these chapters would produce. Writes nothing.

    The gate in front of the write: how many chapters, in what order and how that was
    decided, what could not be represented in Markdown, which chapters Markdown would read
    back differently, and which ones the numbering resolver will refuse to number.
    """
    rows = [c.model_dump() for c in body.chapters]
    if not rows:
        raise HTTPException(400, "No chapters were sent.")
    out = await run_in_threadpool(importing.prepare, rows)
    already = importing.existing_import(body.series_uid)
    return {
        **out,
        # Dropped from the preview: a whole novel of HTML is megabytes and the page only
        # needs the counts and the warnings.
        "chapters": [{k: v for k, v in c.items() if k != "markdown"} for c in out["chapters"]],
        "chars": sum(len(c["markdown"]) for c in out["chapters"]),
        "already_imported": already.get("name") if already else None,
    }


@router.post("/api/import/site")
async def import_site(body: ImportRequest) -> dict:
    """Create a novel in the library from chapters already published on the site.

    Reads and writes a file per chapter, hence the threadpool -- the same reason
    /api/posting/plan is async.
    """
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Give the novel a name.")
    rows = [c.model_dump() for c in body.chapters]
    if not rows:
        raise HTTPException(400, "No chapters were sent.")
    try:
        out = await run_in_threadpool(
            importing.import_novel, name, rows,
            series_uid=body.series_uid, series_url=body.series_url, site=body.site,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # A brand-new project cannot be in either cache, but clearing them costs nothing and
    # means this does not become wrong if importing into an EXISTING novel is added later.
    core._chapter_cache.pop(out["pid"], None)
    core._invalidate_consistency(out["pid"])
    return {
        "pid": out["pid"],
        # The series the novel was linked into, so a caller can go straight to its
        # numbering and pricing rather than hunting for it.
        "sid": out["sid"],
        "name": out["project"]["name"],
        "imported": out["imported"],
        "numbered": out["numbered"],
        "pricing": out["pricing"],
        "order": out["order"],
        "losses": out["losses"],
        "unfaithful": out["unfaithful"],
        "empty": out["empty"],
        "demoted": out["demoted"],
        "unnumbered": out["unnumbered"],
        "names_queued": out["names_queued"],
    }
