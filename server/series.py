"""Series: several Google Docs that are really one novel.

Google Docs caps a document at ~100 tabs and this app reads one tab per chapter
(``docs_extract.extract_chapters``), so a 400-chapter novel arrives as four separate
documents -- "Collateral Kitty", "Collateral Kitty2", ... -- which the library sees as
four unrelated novels. Two things break as a result:

  * reading stops dead at every 100-chapter boundary, and
  * each document keeps its OWN glossary, so the locked spelling of a character name
    resets at chapter 101 and can silently drift -- exactly what the glossary exists
    to prevent.

A series fixes both by owning an ORDERED list of existing projects plus one shared
glossary. Projects are never moved or merged: ``projects/<id>/`` stays where it is and
keeps its own state.json, chapters/ and audit/, so linking is reversible and nothing
already translated is touched.

Series ids are server-generated hex, like project ids, so a pasted name can never
become a filesystem path.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

from translation_bot.atomic import atomic_write_text, quarantine_unreadable

import server.projects as pj


def series_root() -> Path:
    """Where series manifests live: ``series/``, beside ``projects/``.

    A FUNCTION rather than a module constant on purpose. The test suite isolates itself
    by monkeypatching ``pj.PROJECTS_DIR`` at a tmp_path (a dozen tests do this), and a
    constant computed at import time would ignore the patch and keep reading and writing
    the user's real library.
    """
    return pj.PROJECTS_DIR.parent / "series"


_SERIES_ID_RE = re.compile(r"^[a-f0-9]{12}$")

# ---------------------------------------------------------------------------
# Title matching
#
# The convention is described as "[NOVEL]" then "[NOVEL]2". The 52 documents actually on
# disk use six, and "strip the trailing digit" gets several of them wrong:
#
#   glued digit      Collateral Kitty2
#   space + digit    I Unleashed a Mad Dog on the Raid Party That Abandoned Me 2
#   TWO spaces       Do Not Pick Up the Crown Prince Who Became a Frog!  2
#   "pt." form       The Abandoned Guide Enjoys an Easy Life pt.2
#   digit after "?"  Are You Out Of Your Mind?2
#   chapter range    Unintentional Transmigration Operations 101-124
#
# on top of three traps that defeat exact comparison: case drift ("Deflower Me If You
# Can" vs "Deflower me if you can 2"), the Korean title present on one member and absent
# on its sequel, and one document whose Korean parenthetical is missing its closing
# bracket.
# ---------------------------------------------------------------------------

_HANGUL = "가-힣"

# A trailing parenthetical containing Hangul, i.e. the Korean title. It has to come off
# before titles can be compared because it appears on some members and not others
# ("Paste; Feeding My Guide (...)" vs "Paste; Feeding My Guide2"). The closing bracket is
# OPTIONAL: one real document is missing it entirely -- "I am the Convenience Store Owner
# Next to the Esper Management Bureau (...". Hangul is required so that an English
# parenthetical such as "(Side Story)" is left alone.
_KO_PARENS_RE = re.compile(rf"\s*\([^()]*[{_HANGUL}][^()]*\)?\s*$")

# A trailing volume marker, with or without "pt." and with any amount of space.
_VOL_RE = re.compile(r"\s*(?:pt\.?\s*)?(\d{1,4})\s*$", re.IGNORECASE)

# "Unintentional Transmigration Operations 101-124" states its global chapter range in
# the name. Good as a START hint only: that document now holds 34 tabs, not the 24 the
# name claims, so the end is already stale.
_RANGE_RE = re.compile(r"\s*(\d{2,4})\s*[-–—]\s*(\d{2,4})\s*$")

# A trailing number at or below this is read as a volume ("...2"); anything larger is
# read as a chapter number ("... 101"), which tells us where the document starts.
_MAX_VOLUME = 20

# Trailing characters that carry no meaning for comparison. "!" and "?" are in here
# because on real documents they sit between the base title and the volume digit
# ("Are You Out Of Your Mind?2"), and they come off both members alike.
_TRIM = " \t　-–—:;,.!?"

_PASSES = 6  # bounded; each pass removes at most one marker


def split_title(name: str) -> tuple[str, int | None, int | None]:
    """Split a project name into ``(base, volume, start_chapter_hint)``.

    Markers are stripped in a loop rather than once, because they nest in both orders:
    the digit can sit outside the Korean parenthetical ("... (...) 2") or be glued to
    its closing bracket ("...)2").
    """
    s = unicodedata.normalize("NFKC", name or "").strip()
    volume: int | None = None
    start: int | None = None
    for _ in range(_PASSES):
        m = _RANGE_RE.search(s)
        if m:
            if start is None:
                start = int(m.group(1))
            s = s[: m.start()].rstrip()
            continue
        m = _VOL_RE.search(s)
        if m:
            n = int(m.group(1))
            if n <= _MAX_VOLUME:
                if volume is None:
                    volume = n
            elif start is None:
                start = n
            s = s[: m.start()].rstrip()
            continue
        m = _KO_PARENS_RE.search(s)
        if m:
            s = s[: m.start()].rstrip()
            continue
        break
    return s, volume, start


def normalize_title(name: str) -> str:
    """The comparison key that groups sibling documents."""
    base, _, _ = split_title(name)
    base = re.sub(r"\s+", " ", base)  # "Frog!  2" leaves a double space behind
    return base.strip(_TRIM).casefold()


def _sort_key(member: dict) -> tuple:
    # Volume when the name states one, else the start hint, else creation order. Every
    # fallback matters: part 1 usually carries no marker at all.
    return (
        member.get("volume") or 0,
        member.get("start_hint") or 0,
        member.get("created_at") or "",
    )


def seed_start_chapters(members: list[dict]) -> list[dict]:
    """Fill in each member's ``start_chapter``, in order.

    Priority: a range stated in the name, else one past the running total of the members
    before it. Both are only seeds -- the user confirms them in the mapping review table,
    and the confirmed numbers are what gets persisted.
    """
    running = 0
    for m in members:
        hint = m.get("start_hint")
        m["start_chapter"] = hint if hint else running + 1
        running = m["start_chapter"] - 1 + int(m.get("chapter_count") or 0)
    return members


def suggest_series(projects: list[dict] | None = None) -> list[dict]:
    """Group existing projects into proposed series.

    A suggestion only -- never applied on its own. The naming is inconsistent enough
    that a human confirms the grouping and the chapter offsets before anything is
    written.
    """
    rows = pj.list_projects() if projects is None else projects
    groups: dict[str, list[dict]] = {}
    for p in rows:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        # A one-chapter project is a scratch/test document, not a volume of anything.
        if int(p.get("chapter_count") or 0) <= 1:
            continue
        base, volume, start = split_title(name)
        key = normalize_title(name)
        if not key:
            continue
        groups.setdefault(key, []).append(
            {
                "project_id": p.get("id"),
                "name": name,
                "chapter_count": int(p.get("chapter_count") or 0),
                "volume": volume,
                "start_hint": start,
                "created_at": p.get("created_at") or "",
                "_base": base,
            }
        )

    out = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        members.sort(key=_sort_key)
        seed_start_chapters(members)
        out.append(
            {
                "key": key,
                # Display name comes from the first member in reading order, which is the
                # one that carries the full title including the Korean parenthetical.
                "name": members[0]["_base"] or members[0]["name"],
                "members": [
                    {k: v for k, v in m.items() if k != "_base"} for m in members
                ],
                "total_chapters": sum(m["chapter_count"] for m in members),
            }
        )
    out.sort(key=lambda g: g["name"].casefold())
    return out


# ---------------------------------------------------------------------------
# Manifest storage
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        # Same contract as get_project: a truncated manifest reads as missing rather than
        # turning every request into a 500. Keep the bytes aside first -- the caller may
        # well write a fresh manifest straight over them.
        quarantine_unreadable(path)
        return None


def list_series() -> list[dict]:
    root = series_root()
    if not root.exists():
        return []
    out = []
    for sj in root.glob("*/series.json"):
        data = _read_json(sj)
        if data:
            out.append(data)
    out.sort(key=lambda s: (s.get("name") or "").casefold())
    return out


def get_series(sid: str) -> dict | None:
    if not _SERIES_ID_RE.match(sid or ""):
        return None
    sj = series_root() / sid / "series.json"
    if not sj.exists():
        return None
    return _read_json(sj)


def member_ids(series: dict) -> list[str]:
    return [
        m.get("project_id") for m in series.get("members") or [] if m.get("project_id")
    ]


def create_series(name: str, project_ids: list[str], *, sid: str | None = None) -> dict:
    sid = sid or uuid.uuid4().hex[:12]
    if not _SERIES_ID_RE.match(sid):
        raise ValueError("invalid series id")
    if not project_ids:
        raise ValueError("a series needs at least one project")
    if len(set(project_ids)) != len(project_ids):
        raise ValueError("the same project cannot appear twice in a series")
    known = {p.get("id") for p in pj.list_projects()}
    missing = [p for p in project_ids if p not in known]
    if missing:
        raise ValueError(f"unknown project(s): {', '.join(missing)}")
    # A project in two series would give one set of chapters two different global
    # numbers, and the glossary redirection could not resolve which series owns it.
    taken = {m for s in list_series() for m in member_ids(s)}
    clash = [p for p in project_ids if p in taken]
    if clash:
        raise ValueError(f"already in a series: {', '.join(clash)}")

    series = {
        "id": sid,
        "name": (name or "").strip() or "Untitled series",
        "created_at": _now(),
        # start_chapter is seeded from suggest_series and confirmed by the user; sealed
        # stays False until the refresh path sets it.
        "members": [
            {"project_id": pid, "start_chapter": None, "sealed": False}
            for pid in project_ids
        ],
        "publish_targets": [],
    }
    _atomic_write_json(series_root() / sid / "series.json", series)
    _invalidate_index()
    return series


def write_series(series: dict) -> dict:
    _atomic_write_json(series_root() / series["id"] / "series.json", series)
    _invalidate_index()
    return series


def next_start_chapter(sid: str, series: dict) -> int:
    """The global number a document added to the end of this series would start at.

    The resolved mapping wins when there is one, because it is the only source that knows
    which rows were confirmed as side stories and excluded from the sequence -- counting
    tabs would put the new document several numbers too high. Otherwise this walks the
    members exactly as ``seed_start_chapters`` does.
    """
    last = (load_mapping(sid) or {}).get("last")
    if isinstance(last, int):
        return last + 1
    running = 0
    for m in series.get("members") or []:
        project = pj.get_project(m.get("project_id")) or {}
        start = m.get("start_chapter") or (running + 1)
        running = start - 1 + int(project.get("chapter_count") or 0)
    return running + 1


def add_member(sid: str, pid: str) -> dict:
    """Attach an existing novel to a series, at the end of the reading order.

    This is how a novel carries on once its document is full -- and, since the importer
    puts every imported novel in a series of its own, it is the only way an imported
    novel gets a next chapter at all. Everything that makes a chapter continue rather
    than restart lives on the series (the numbering, the merged glossary, the publishing
    ledger), so joining one is the whole of it: no conversion, and nothing rewritten.

    The new member's ``start_chapter`` is a SEED, like every other one -- it is what the
    mapping review table then confirms. The caller must re-resolve afterwards, because
    the stored mapping does not know this document exists.
    """
    series = get_series(sid)
    if not series:
        raise ValueError(f"no such series: {sid}")
    project = pj.get_project(pid)
    if not project:
        raise ValueError(f"unknown project: {pid}")
    name = project.get("name") or pid
    if pid in member_ids(series):
        raise ValueError(f"{name} is already in this series")
    # One project, one series. Two would give one set of chapters two different global
    # numbers, and the glossary redirection could not resolve which series owns it.
    other = series_for_project(pid)
    if other:
        raise ValueError(
            f"{name} is already in the series "
            f"{other.get('name') or other.get('id')} — remove it from that one first")

    # A range stated in the document's own name wins, exactly as it does on create:
    # "Unintentional Transmigration Operations 101-124" knows where it starts better
    # than any arithmetic does.
    _, _, hint = split_title(project.get("name") or "")
    start = hint or next_start_chapter(sid, series)
    series.setdefault("members", []).append({
        "project_id": pid, "start_chapter": start, "sealed": False,
    })
    write_series(series)
    return series


def delete_series(sid: str) -> bool:
    """Unlink a series. The member novels are never touched.

    Because each member's own glossary.json was left in place and never rewritten by the
    merge, removing the series is the whole rollback: project_config stops redirecting and
    every novel is back on the glossary it had before. The tradeoff is that terms approved
    while the novels were linked stay in the series glossary.
    """
    import shutil

    if not _SERIES_ID_RE.match(sid or ""):
        return False
    sdir = series_root() / sid
    if not sdir.exists():
        return False
    shutil.rmtree(sdir, ignore_errors=True)
    _invalidate_index()
    return True


def remove_member(sid: str, pid: str) -> dict | None:
    """Take one document out of a series, and its rows out of the numbering.

    For a novel that has been deleted. Left in, the series kept pointing at a folder that
    no longer existed, and every page that walks the members answered "project not
    found". Everything else the series holds -- the posting ledger, the glossary, the
    other members and every number they already have -- is left exactly as it was.

    Returns the updated series, or None when there is no such series or it never had
    this document.
    """
    series = get_series(sid)
    if not series or pid not in member_ids(series):
        return None
    series["members"] = [m for m in series.get("members") or []
                         if m.get("project_id") != pid]
    write_series(series)
    doc = load_mapping(sid)
    if doc and pid in (doc.get("members") or {}):
        doc["members"].pop(pid)
        doc.update(_series_totals(doc))
        save_mapping(sid, doc)
    return series


def now() -> str:
    """A timestamp in the format every manifest here uses."""
    return _now()


# pid -> sid, built once and dropped on any write. project_config() calls into this for
# EVERY novel on every library load, and walking series/*/series.json each time costs ~50
# extra stat calls per render on Windows -- measurable, and _safe_summary would swallow
# any error rather than show it. The app is single-process, so an in-memory index is safe.
# Cached against the library root it was built from, so that pointing the app at a
# different library -- which the test suite does constantly via monkeypatched
# PROJECTS_DIR -- rebuilds it instead of answering from the previous one.
_pid_index: tuple[Path, dict[str, str]] | None = None


def _invalidate_index() -> None:
    global _pid_index
    _pid_index = None


def _project_index() -> dict[str, str]:
    global _pid_index
    root = series_root()
    if _pid_index is None or _pid_index[0] != root:
        _pid_index = (root, {m: s["id"] for s in list_series() for m in member_ids(s)})
    return _pid_index[1]


def series_for_project(pid: str) -> dict | None:
    """The series a project belongs to, if any.

    Every project not in a series must keep working exactly as before, so callers treat
    ``None`` as "behave the old way" rather than as an error.
    """
    sid = _project_index().get(pid)
    return get_series(sid) if sid else None


def glossary_dir_for_project(pid: str) -> Path | None:
    """The series directory whose glossary this project should read and write, or None.

    Deliberately returns None until the merge has actually run. Pointing a member at an
    empty series glossary the moment it was linked would look exactly like every locked
    name and term had been wiped, and the next translation would drift immediately.
    """
    sid = _project_index().get(pid)
    if not sid:
        return None
    sdir = series_root() / sid
    return sdir if (sdir / "glossary.json").exists() else None


# ---------------------------------------------------------------------------
# Resolved chapter numbering
#
# Stored per series in mapping.json. The rows carry more than the bare global number --
# kind, confidence and duplicate_of -- because the review table has to show WHY a row is
# what it is, and because a number that was merely inferred must be visibly different
# from one the document stated outright.
# ---------------------------------------------------------------------------

MAPPING_VERSION = 1


def mapping_path(sid: str) -> Path:
    return series_root() / sid / "mapping.json"


def load_mapping(sid: str) -> dict | None:
    path = mapping_path(sid)
    if not path.exists():
        return None
    return _read_json(path)


def save_mapping(sid: str, doc: dict) -> dict:
    doc["version"] = MAPPING_VERSION
    doc["resolved_at"] = _now()
    _atomic_write_json(mapping_path(sid), doc)
    return doc


def _keep_manual(fresh: list[dict], previous: dict | None) -> list[dict]:
    """Carry a member's confirmed rows through a re-resolve.

    ``apply_overrides`` promises that "a human decision is final: a later re-resolve has
    to leave it alone", and until this existed that was simply not true -- re-resolving
    rebuilt every row from the document and silently renumbered the ones a person had
    already settled. Nobody noticed because the only test of it re-READ the stored
    mapping rather than re-resolving, and re-resolving is rare. Adding a document to a
    series makes it routine, which is what turned this from a latent bug into one that
    would fire on the first use of the feature.

    Matched on ``index``, which is the one field that never moves: it keys ``state.json``,
    ``chapter-NNN.md``, ``previous/``, ``audit/`` and ``variants/``. A confirmed row whose
    index is no longer in the document has lost its chapter, so it is dropped with it.
    """
    manual = {
        row.get("index"): row
        for row in (previous or {}).get("rows") or []
        if row.get("source") == "manual"
    }
    if not manual:
        return fresh
    out = []
    for row in fresh:
        kept = manual.get(row.get("index"))
        if not kept:
            out.append(row)
            continue
        # The decision, not the whole stored row: everything else (the label the
        # resolver derives, the duplicate it detected) is re-read from the document,
        # which is the point of re-resolving.
        out.append({
            **row,
            "global": kept.get("global"),
            "kind": kept.get("kind", row.get("kind")),
            "label": kept.get("label", row.get("label")),
            "source": "manual",
            "confidence": "high",
        })
    return out


def resolve_mapping(series: dict, chapters_by_pid: dict[str, list],
                    previous: dict | None = None) -> dict:
    """Resolve every member's chapters to global numbers.

    ``chapters_by_pid`` maps a member's project id to its ``Chapter`` list. It is passed
    in rather than fetched here so this module stays free of network and cache concerns --
    the caller already has ``get_chapters`` and knows about the offline/degraded path.

    A member missing from ``chapters_by_pid`` (offline, or never fetched) keeps whatever
    rows the stored mapping already had, so one unreachable document cannot blank out the
    numbering for the whole series.

    ``previous`` stands in for the stored members, for one whose tabs have just moved.
    """
    from translation_bot.chapter_numbers import infer_mapping

    if previous is None:
        previous = (load_mapping(series["id"]) or {}).get("members") or {}
    members: dict[str, dict] = {}
    running = 0
    # Every global the members BEFORE this one already hold. It is what lets infer_mapping
    # tell a document that restarted its numbering from one that genuinely holds earlier
    # chapters -- the start hint alone cannot, because it is only ever "carry on from the
    # member before", and a member that no longer exists on disk still contributes one.
    taken: set[int] = set()

    for member in series.get("members") or []:
        pid = member.get("project_id")
        if not pid:
            continue
        chapters = chapters_by_pid.get(pid)
        # An explicitly confirmed start wins; otherwise carry on from the member before.
        start = member.get("start_chapter") or (running + 1)

        # An EMPTY list counts as unreadable too, not as a document that genuinely lost
        # every chapter. A read failure is far likelier than a real edit of that size, and
        # blanking a member's numbering is destructive -- the posting feature and the
        # reader both depend on it.
        if not chapters:
            kept = previous.get(pid) or {"rows": []}
            kept["offline"] = True
            members[pid] = kept
            numbers = [
                r.get("global") for r in kept.get("rows") or []
                if isinstance(r.get("global"), int)
            ]
            running = max(numbers) if numbers else running
            taken.update(numbers)
            continue

        inferred = infer_mapping(chapters, start_hint=start, taken=taken)
        rows = _keep_manual([r.as_dict() for r in inferred], previous.get(pid))
        members[pid] = {
            "offline": False,
            "start_chapter": start,
            "rows": rows,
        }
        # From the FINAL rows rather than the freshly inferred ones, so a confirmed
        # exclusion actually lowers where the next member starts. Taking it from the
        # inference would ignore every human decision made on this member.
        numbers = [r.get("global") for r in rows if isinstance(r.get("global"), int)]
        running = max(numbers) if numbers else running
        taken.update(numbers)

    doc = {"members": members}
    doc.update(_series_totals(doc))
    return doc


def number_new_chapters(series: dict, chapters_by_pid: dict[str, list]) -> dict:
    """Number chapters added to the END of a member document since the numbering was
    resolved, without touching a single row that already has a number.

    Why this exists: a novel split across documents is numbered once, and from then on
    the Series and Posting pages go by that stored numbering. Adding tabs 17-35 to the
    third document translated them, but nothing numbered them, so chapters 217-235 were
    invisible to posting until someone thought to press "Re-read documents".

    Appending is safe to do unasked only when it is unambiguous, so a member is extended
    only if ALL of these hold; otherwise its new chapters are reported as ``waiting`` and
    left for a person to re-read:
      - the document still holds every chapter that already had a row,
      - every new chapter sits after the last numbered one (nothing inserted mid-way),
      - re-reading gives every existing row the same number and kind as before,
      - no new number is a guess (low confidence) or collides with one already in use.

    Pure: reads the stored mapping, writes nothing. Returns ``{"doc": updated mapping or
    None, "added": [new global numbers], "waiting": {project_id: count}}``.
    """
    stored = load_mapping(series["id"])
    result = {"doc": None, "added": [], "waiting": {}}
    if not stored:
        return result
    stored_members = stored.get("members") or {}
    fresh_members = resolve_mapping(series, chapters_by_pid).get("members") or {}
    taken = {
        r.get("global")
        for m in stored_members.values() for r in m.get("rows") or []
        if isinstance(r.get("global"), int)
    }
    members = {pid: dict(m) for pid, m in stored_members.items()}
    extended = False

    for member in series.get("members") or []:
        pid = member.get("project_id")
        chapters = chapters_by_pid.get(pid)
        if not pid or not chapters:
            continue
        old_member = stored_members.get(pid) or {}
        doc_idx = {c.index for c in chapters}
        # A tab that never had a number and is gone from the end of the document was an
        # empty one, recorded back when those were counted. Left in, its row would make the
        # chapter later typed into that tab look like one that had been changed.
        stored_rows = old_member.get("rows") or []
        old_rows = [r for r in stored_rows if r.get("index") in doc_idx or not (
            r.get("kind") == "extra" and r.get("global") is None
            and r.get("source") != "manual" and r.get("index") > max(doc_idx))]
        if len(old_rows) != len(stored_rows):
            old_member = {**old_member, "rows": old_rows}
            members[pid] = old_member
            extended = True
        old_idx = {r.get("index") for r in old_rows}
        new_idx = sorted(doc_idx - old_idx)
        if not new_idx:
            continue
        fresh_rows = {r.get("index"): r for r in (fresh_members.get(pid) or {}).get("rows") or []}
        additions = [fresh_rows.get(i) for i in new_idx]
        numbers = [r.get("global") for r in additions if r and isinstance(r.get("global"), int)]
        safe = (
            old_idx <= doc_idx
            and (not old_idx or min(new_idx) > max(old_idx))
            and all(
                (fresh_rows.get(r.get("index")) or {}).get("global") == r.get("global")
                and (fresh_rows.get(r.get("index")) or {}).get("kind") == r.get("kind")
                for r in old_rows
            )
            and all(r is not None and r.get("confidence") != "low" for r in additions)
            and len(set(numbers)) == len(numbers)
            and not (set(numbers) & taken)
        )
        if not safe:
            result["waiting"][pid] = len(new_idx)
            continue
        base = old_member or {"offline": False,
                              "start_chapter": (fresh_members.get(pid) or {}).get("start_chapter")}
        members[pid] = {**base, "rows": [*old_rows, *additions]}
        taken.update(numbers)
        result["added"].extend(numbers)
        extended = True

    # Saved even when the new tabs took no number (an author's note, a cover tab): their
    # rows still have to be recorded, or every visit would find them "new" and re-check.
    if extended:
        doc = {**stored, "members": members}
        doc.update(_series_totals(doc))
        result["doc"] = doc
    result["added"].sort()
    return result


def _series_totals(doc: dict) -> dict:
    """Gaps and duplicates across the whole series, not just within one document.

    A boundary is exactly where numbering mistakes hide, so this has to span members --
    a per-document check would never notice that part 2 starts at 102.
    """
    numbers: list[int] = []
    for member in (doc.get("members") or {}).values():
        for row in member.get("rows") or []:
            n = row.get("global")
            # A side story numbered in its own sequence ("외전 1화" beside chapter 1) is
            # neither a duplicate of that chapter nor a chapter of the count. Posting
            # already keeps them apart by kind (see posting.plan_run); this did not, so
            # such a series showed every side story as a duplicated chapter.
            if isinstance(n, int) and row.get("kind") != "side":
                numbers.append(n)
    if not numbers:
        return {"first": None, "last": None, "gaps": [], "duplicates": [], "total": 0}
    seen: dict[int, int] = {}
    for n in numbers:
        seen[n] = seen.get(n, 0) + 1
    return {
        "first": min(numbers),
        "last": max(numbers),
        "gaps": sorted(set(range(min(numbers), max(numbers) + 1)) - set(numbers)),
        "duplicates": sorted(n for n, c in seen.items() if c > 1),
        "total": len(numbers),
    }


def apply_overrides(doc: dict, overrides: list[dict]) -> dict:
    """Apply the user's confirmed edits from the review table.

    Each override is ``{project_id, index, global?, kind?, label?}``. Only these fields
    can be changed: ``index`` is never touched, because it is the key that ties a row to
    ``state.json``, ``chapter-NNN.md``, ``previous/``, ``audit/`` and ``variants/``.
    """
    members = doc.get("members") or {}
    for item in overrides or []:
        pid = item.get("project_id")
        member = members.get(pid)
        if not member:
            continue
        for row in member.get("rows") or []:
            if row.get("index") != item.get("index"):
                continue
            if "global" in item:
                row["global"] = item["global"]
            if "kind" in item:
                row["kind"] = item["kind"]
            if "label" in item:
                row["label"] = item["label"] or ""
            # A human decision is final: it must not be marked as guessed, and a later
            # re-resolve has to leave it alone.
            row["source"] = "manual"
            row["confidence"] = "high"
            break
    doc.update(_series_totals(doc))
    return doc



# Kinds you would never turn a page onto. A DUPLICATE is literally the same text again,
# and an EXTRA is an author note or cover tab. A side story is left in: it is real content
# the reader wants, it just does not take a chapter number.
_UNREADABLE_KINDS = ("duplicate", "extra")


def reading_order(series: dict, mapping: dict | None) -> list[dict]:
    """The series' chapters in the order you would actually read them."""
    return [
        row for row in series_chapters(series, mapping)
        if row.get("kind") not in _UNREADABLE_KINDS
    ]


def neighbours(series: dict, mapping: dict | None, pid: str,
               index: int) -> tuple[dict | None, dict | None]:
    """The chapters either side of this one, crossing document boundaries.

    This is what makes chapter 100 of one Google Doc flow into chapter 1 of the next
    without the reader having to know they are different novels.
    """
    order = reading_order(series, mapping)
    pos = next(
        (i for i, r in enumerate(order)
         if r.get("project_id") == pid and r.get("index") == index),
        None,
    )
    if pos is None:
        return None, None
    return (
        order[pos - 1] if pos > 0 else None,
        order[pos + 1] if pos < len(order) - 1 else None,
    )


def globals_by_index(mapping: dict | None, pid: str) -> dict[int, dict]:
    """``{local index: row}`` for one member, for decorating a chapter list."""
    rows = ((mapping or {}).get("members") or {}).get(pid, {}).get("rows") or []
    return {r["index"]: r for r in rows if r.get("index") is not None}


def series_chapters(series: dict, mapping: dict | None) -> list[dict]:
    """The series' chapters as one flat list, in reading order.

    Reading order is ``(member position, index)`` rather than sorted by global number, so
    side stories and extras sit where they actually live in the document instead of
    needing fractional numbers. ``global`` is a label, not the sort key.
    """
    out: list[dict] = []
    members = (mapping or {}).get("members") or {}
    for position, member in enumerate(series.get("members") or []):
        pid = member.get("project_id")
        rows = (members.get(pid) or {}).get("rows") or []
        for row in sorted(rows, key=lambda r: r.get("index") or 0):
            out.append({
                "project_id": pid,
                "member_position": position,
                "index": row.get("index"),
                "global": row.get("global"),
                "kind": row.get("kind"),
                "label": row.get("label") or "",
                "confidence": row.get("confidence"),
                "duplicate_of": row.get("duplicate_of"),
            })
    return out
