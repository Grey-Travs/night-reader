"""Several documents read as one novel: membership, numbering and the shared glossary.

Moved out of server/app.py as it was. ``core`` is that module, looked up when a request
comes in, so what they share (the jobs, the chapter cache) stays in one place.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from .. import completion, errors, glossary_merge, projects as pj, series as series_mod

from server import app as core

router = APIRouter()


# ----------------------------------------------------------------------------- series
# A novel longer than ~100 chapters arrives as several Google Docs, which the library
# otherwise shows as unrelated novels. A series groups those documents in reading order
# and resolves each chapter's global number. See server/series.py.
#
# NOTE ON ROUTE ORDER: the literal path /api/series/suggest MUST stay declared before
# /api/series/{sid}, or FastAPI captures "suggest" as a series id and the request silently
# 404s. Same footgun as the scanned-pages block above.

class CreateSeries(BaseModel):
    name: str = ""
    project_ids: list[str] = Field(default_factory=list)


def _checked_starts(starts: dict) -> dict:
    """Each member's start chapter: a real chapter number, or None for "carry on".

    Validated rather than stored as given, because resolve_mapping reads it as
    ``member.get("start_chapter") or (running + 1)`` -- so a stored 0 is FALSY and
    silently means "number this document automatically" instead of being rejected, and a
    negative one seeds numbering below the document before it. None means auto on
    purpose; 0 meant it by accident, which is the kind of difference that renumbers a
    whole novel and publishes it under the wrong names.
    """
    for pid, value in (starts or {}).items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise HTTPException(
                400, f"A start chapter has to be 1 or more, or empty to carry on from "
                     f"the document before it ({pid} got {value!r}).")
    return starts


class UpdateSeries(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    archived: bool | None = None
    # The ongoing/completed/hiatus label. It belongs to the SERIES rather than only to the
    # project because a four-document series is one novel to the person reading it --
    # "This Priest ...", "...2", "...3" are not three stories with three separate fates.
    # A standalone project keeps its own.
    status: str | None = None
    # Member order IS reading order, so reordering is a first-class edit.
    members: list[str] | None = None
    starts: dict[str, int | None] | None = None
    publish_targets: list[dict] | None = None


class MappingOverride(BaseModel):
    """One confirmed edit from the review table.

    ``index`` identifies the row and is never changed: it is the key tying a chapter to
    state.json, chapter-NNN.md, previous/, audit/ and variants/.
    """

    model_config = ConfigDict(populate_by_name=True)
    project_id: str
    index: int
    global_number: int | None = Field(default=None, alias="global")
    kind: str | None = None
    label: str | None = None


class PutMapping(BaseModel):
    overrides: list[MappingOverride] = Field(default_factory=list)


def require_series(sid: str) -> dict:
    series = series_mod.get_series(sid)
    if series is None:
        raise HTTPException(404, "That series doesn't exist.")
    return series


def _series_summary(series: dict, mapping: dict | None) -> dict:
    members = []
    for m in series.get("members") or []:
        pid = m.get("project_id")
        project = pj.get_project(pid) or {}
        member_map = ((mapping or {}).get("members") or {}).get(pid) or {}
        members.append({
            "project_id": pid,
            "name": project.get("name") or "",
            "chapter_count": project.get("chapter_count") or 0,
            "start_chapter": m.get("start_chapter"),
            "sealed": bool(m.get("sealed")),
            # A member whose project folder has gone is shown rather than hidden: a
            # silently shorter series would look like missing chapters instead.
            "missing": not project,
            "offline": bool(member_map.get("offline")),
            "needs_review": sum(
                1 for r in member_map.get("rows") or [] if r.get("confidence") == "low"
            ),
        })
    return {
        "id": series["id"],
        "name": series.get("name") or "",
        "archived": bool(series.get("archived")),
        "status": series.get("status") or pj.DEFAULT_STATUS,
        "created_at": series.get("created_at") or "",
        "members": members,
        "publish_targets": series.get("publish_targets") or [],
        "resolved": bool(mapping),
        # Set once the glossaries have actually been merged. Until then each member still
        # reads its own, which is what project_config keys the redirect on.
        "glossary_merged_at": series.get("glossary_merged_at") or "",
        "first": (mapping or {}).get("first"),
        "last": (mapping or {}).get("last"),
        "total": (mapping or {}).get("total") or 0,
        "gaps": (mapping or {}).get("gaps") or [],
        "duplicates": (mapping or {}).get("duplicates") or [],
    }


@router.get("/api/series")
def list_series_route() -> dict:
    return {"series": [
        _series_summary(s, series_mod.load_mapping(s["id"]))
        for s in series_mod.list_series()
    ]}


@router.get("/api/series/suggest")
def suggest_series_route() -> dict:
    """Novels that look like several documents of one story, proposed for linking.

    A suggestion only — nothing is written until the caller confirms. Reads project.json
    alone, so it makes no Google API calls and works offline.
    """
    taken = {m for s in series_mod.list_series() for m in series_mod.member_ids(s)}
    groups = []
    for g in series_mod.suggest_series():
        free = [m for m in g["members"] if m["project_id"] not in taken]
        # Nothing to propose if the group is already linked, or only one document of it
        # is still unattached.
        if len(free) < 2:
            continue
        groups.append({**g, "members": free})
    return {"groups": groups}


@router.get("/api/series/unlinked")
def unlinked_novels_route() -> dict:
    """Novels in no series — what can be added to one.

    Declared before ``/api/series/{sid}`` on purpose. FastAPI matches in registration
    order, so the other way round "unlinked" is captured as a series id and this silently
    404s — the same trap ``/api/series/suggest`` already has a test for.
    """
    taken = {m for s in series_mod.list_series() for m in series_mod.member_ids(s)}
    rows = [p for p in pj.list_projects() if p.get("id") not in taken]
    rows.sort(key=lambda p: (p.get("name") or "").casefold())
    return {"novels": [{
        "id": p.get("id"),
        "name": p.get("name") or "",
        "chapter_count": int(p.get("chapter_count") or 0),
        # Worth showing: a continuation document is a Google Doc, so a text project in
        # this list is more likely to be an imported novel than the next volume.
        "source_type": p.get("source_type") or "gdoc",
    } for p in rows]}


@router.post("/api/series")
def create_series_route(body: CreateSeries) -> dict:
    try:
        series = series_mod.create_series(body.name, body.project_ids)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    # Seed each member's starting chapter so the series is usable immediately: a range
    # stated in the document's name wins, else it carries on from the member before.
    seeds = []
    for pid in body.project_ids:
        project = pj.get_project(pid) or {}
        _, _, hint = series_mod.split_title(project.get("name") or "")
        seeds.append({
            "chapter_count": project.get("chapter_count") or 0,
            "start_hint": hint,
        })
    series_mod.seed_start_chapters(seeds)
    for member, seed in zip(series["members"], seeds):
        member["start_chapter"] = seed["start_chapter"]
    series_mod.write_series(series)
    # The status now lives on the series, so a part whose source already shows the end
    # has to say so there.
    for pid in body.project_ids:
        completion.recheck(pid)
    return _series_summary(series_mod.get_series(series["id"]) or series, None)


@router.get("/api/series/{sid}")
def get_series_route(sid: str) -> dict:
    series = require_series(sid)
    return _series_summary(series, series_mod.load_mapping(sid))


@router.post("/api/series/{sid}")
def update_series_route(sid: str, body: UpdateSeries) -> dict:
    series = require_series(sid)
    if body.name is not None:
        series["name"] = body.name.strip() or series.get("name") or "Untitled series"
    if body.archived is not None:
        series["archived"] = bool(body.archived)
    if body.status is not None:
        series["status"] = core._checked_status(body.status)
    if body.publish_targets is not None:
        series["publish_targets"] = body.publish_targets
    if body.members is not None:
        current = {m.get("project_id"): m for m in series.get("members") or []}
        if set(body.members) != set(current):
            raise HTTPException(400, "Reordering must list exactly the current members.")
        series["members"] = [current[pid] for pid in body.members]
    if body.starts is not None:
        starts = _checked_starts(body.starts)
        for member in series.get("members") or []:
            if member.get("project_id") in starts:
                member["start_chapter"] = starts[member["project_id"]]
    series_mod.write_series(series)
    return _series_summary(series, series_mod.load_mapping(sid))


class AddMember(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str


@router.post("/api/series/{sid}/members")
def add_series_member_route(sid: str, body: AddMember) -> dict:
    """Attach an existing novel to the end of a series.

    Kept separate from the reorder in ``POST /api/series/{sid}`` rather than loosening
    that route's member-set check, because the two are different operations: reordering
    must not change who is in the series, and adding must seed a start chapter and refuse
    a project that already belongs somewhere else.
    """
    require_series(sid)
    try:
        series = series_mod.add_member(sid, body.project_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # A finished part 2 joining its series finishes the series.
    if completion.recheck(body.project_id):
        series = series_mod.get_series(sid) or series
    mapping = series_mod.load_mapping(sid)
    out = _series_summary(series, mapping)
    # The stored mapping was resolved before this document existed, so it has no rows for
    # it and the totals are short by a document. Said plainly, because a series that
    # silently looks shorter reads as lost chapters.
    out["needs_resolve"] = bool(mapping)
    return out


@router.delete("/api/series/{sid}")
def delete_series_route(sid: str) -> dict:
    """Unlink a series. The member novels themselves are never touched."""
    require_series(sid)
    series_mod.delete_series(sid)
    return {"ok": True}


class MergeGlossaries(BaseModel):
    # Conflict key -> chosen English spelling. The key is the Korean term, or for an
    # English-only name its case-folded English.
    picks: dict[str, str] = Field(default_factory=dict)
    dry_run: bool = True


@router.post("/api/series/{sid}/glossary/merge")
async def merge_series_glossary(sid: str, body: MergeGlossaries) -> dict:
    """Merge the members' glossaries into one for the series.

    The dry run is the point of the two-step: it reports every disagreement with its
    evidence and writes nothing, so the spellings that will be locked in for every future
    chapter get a human look first. Reads every translated chapter of the series to rank
    the candidates, hence the threadpool.
    """
    require_series(sid)
    try:
        return await run_in_threadpool(
            glossary_merge.merge_glossaries, sid, body.picks, dry_run=body.dry_run
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _local_member_chapters(pid: str) -> list:
    """A member's chapters as this computer already has them, without going online.

    The in-process cache first (it is the newest), then the stored source: pasted text
    and photo novels keep theirs, a Google Doc keeps the snapshot cache_source wrote the
    last time it was fetched. An empty list means "can't tell", never "no chapters".
    """
    if pid in core._chapter_cache:
        return core._chapter_cache[pid]
    project = pj.get_project(pid) or {}
    if project.get("source_type") in ("text", "images"):
        return pj.load_text_chapters(pid)
    return pj.load_cached_source(pid)


def _number_new_chapters(sid: str, series: dict, *, quick: bool = False) -> dict:
    """Give numbers to chapters added at the end of a series' documents, and say which
    new chapters could not be numbered safely.

    Runs when the Series or Posting page asks for this series, so chapters added to a
    document show up there without anyone pressing "Re-read documents". Cheap when nothing
    changed: it only re-reads the numbering when a member holds a different number of
    chapters than it has rows. series_mod.number_new_chapters decides what is safe.

    ``quick`` is for the overview of every series at once. It first compares the chapter
    count each document last reported (project.json, kept current whenever the app reads
    the document) and reads chapter text only for a series where that differs, because
    reading every document's text for 38 novels on each visit is too slow on this disk.
    """
    out = {"added": [], "waiting": []}
    stored = series_mod.load_mapping(sid)
    if not stored:
        return out
    rows_by_pid = {pid: len(m.get("rows") or [])
                   for pid, m in (stored.get("members") or {}).items()}
    if quick:
        def known(pid: str) -> int:
            cached = len(core._chapter_cache.get(pid) or [])
            return cached or int((pj.get_project(pid) or {}).get("chapter_count") or 0)
        if all(known(pid) in (0, rows_by_pid.get(pid, 0))
               for pid in series_mod.member_ids(series)):
            return out
    chapters_by_pid: dict[str, list] = {}
    for pid in series_mod.member_ids(series):
        try:
            chapters_by_pid[pid] = _local_member_chapters(pid)
        except Exception:  # noqa: BLE001 — a member that can't be read is left as it is
            continue
    if all(not chs or len(chs) == rows_by_pid.get(pid, 0)
           for pid, chs in chapters_by_pid.items()):
        return out
    result = series_mod.number_new_chapters(series, chapters_by_pid)
    if result["doc"] is not None:
        series_mod.save_mapping(sid, result["doc"])
    out["added"] = result["added"]
    out["waiting"] = [
        {"project_id": pid, "name": (pj.get_project(pid) or {}).get("name") or "", "count": n}
        for pid, n in result["waiting"].items()
    ]
    return out


@router.get("/api/series/{sid}/mapping")
async def series_mapping(sid: str, refresh: bool = False) -> dict:
    """The resolved chapter numbering, plus the flags the review table needs.

    Served from mapping.json when it exists, because a resolved number must never be
    silently recomputed — the offline path cannot read chapter text, so re-deriving would
    quietly produce different answers. Pass ``refresh=true`` to re-resolve.
    """
    series = require_series(sid)
    stored = series_mod.load_mapping(sid)
    if stored and not refresh:
        auto = await run_in_threadpool(_number_new_chapters, sid, series)
        # Always: a forgotten empty tab changes the rows without adding a number.
        stored = series_mod.load_mapping(sid) or stored
        return {"series": _series_summary(series, stored), **stored,
                "auto_numbered": auto["added"], "unnumbered": auto["waiting"]}

    chapters_by_pid: dict[str, list] = {}
    for pid in series_mod.member_ids(series):
        try:
            _, cfg = core.project_cfg(pid)
            chapters_by_pid[pid] = await run_in_threadpool(core.get_chapters, pid, cfg, False)
        except Exception as exc:  # noqa: BLE001 — one bad member must not fail the series
            # Unreachable or unreadable: resolve_mapping keeps this member's existing
            # rows rather than blanking it, so one bad document can't wipe the series.
            errors.log_error(errors.explain(exc), where=f"series/{sid}/{pid}")
    doc = series_mod.resolve_mapping(series, chapters_by_pid)
    series_mod.save_mapping(sid, doc)
    return {"series": _series_summary(series, doc), **doc,
            "auto_numbered": [], "unnumbered": []}


@router.put("/api/series/{sid}/mapping")
def put_series_mapping(sid: str, body: PutMapping) -> dict:
    series = require_series(sid)
    doc = series_mod.load_mapping(sid)
    if not doc:
        raise HTTPException(400, "Resolve the numbering before confirming it.")
    overrides = []
    for o in body.overrides:
        item = {"project_id": o.project_id, "index": o.index}
        # Only fields the client actually sent are applied, so omitting "global" leaves
        # the resolved number alone while sending null deliberately clears it (which is
        # how a row is taken out of the reading sequence).
        if "global_number" in o.model_fields_set:
            item["global"] = o.global_number
        if o.kind is not None:
            item["kind"] = o.kind
        if o.label is not None:
            item["label"] = o.label
        overrides.append(item)
    doc = series_mod.apply_overrides(doc, overrides)
    series_mod.save_mapping(sid, doc)
    return {"series": _series_summary(series, doc), **doc}
