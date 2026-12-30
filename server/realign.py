"""Keep a novel's translations on their own tabs when the document is rearranged.

A chapter's index is its tab's POSITION in the Google Doc, read afresh each time, and
everything made for a chapter is filed under it: the English, its records, its number in the
series. Put a tab in the middle and every chapter after it is filed one short of its own
text. The app then offers to translate a paid-for novel again.

So when a document is read, this works out where each old tab went and moves everything with
it. Never from an offset, which is a guess, but from the text: the hash each translation was
made from, and the document as it stood last time. It moves all of it or none of it, and
refuses when the text does not settle the matter.

A crash part-way must not leave half: the old folders are set aside, not deleted, and a
journal says so until the end. ``recover`` puts them back at the next start.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from translation_bot.atomic import atomic_write_text
from translation_bot.pipeline import chapter_filename
from translation_bot.state import State

from . import projects as pj
from . import series as series_mod

# Every folder whose files are named after the chapter's index.
FOLDERS = ("chapters", "previous", "audit", "variants", "story")
JOURNAL = "journal.json"


class Unclear(Exception):
    """The text does not say for certain where every chapter belongs."""


def backups_root() -> Path:
    """Beside ``projects/``, never inside it: a copy in there is listed as another novel."""
    return pj.PROJECTS_DIR.parent / "realign_backups"


def _hashes(chapters: list) -> dict[int, str]:
    return {c.index: c.metrics.content_hash for c in chapters}


def tab_moves(old: dict[int, str], new: dict[int, str]) -> tuple[dict[int, int], set[int]]:
    """``({old index: new index}, deleted)`` between two readings, ``{index: hash}`` each.

    A tab with the same text is the same tab. Several with one text pair up in order when
    there are as many as before. An edited tab is known by its place: between two known
    neighbours that still have exactly as many tabs between them. Where they now have none,
    the tab was deleted. Any other tab is in neither answer.
    """
    before, after = defaultdict(list), defaultdict(list)
    for i in sorted(old):
        before[old[i]].append(i)
    for i in sorted(new):
        after[new[i]].append(i)
    moves = {a: b for h, was in before.items() if len(was) == len(after.get(h, []))
             for a, b in zip(was, after[h])}
    known = dict(moves)
    known[0], known[max(old, default=0) + 1] = 0, max(new, default=0) + 1
    ends, taken, deleted = sorted(known), set(moves.values()), set()
    for a, b in zip(ends, ends[1:]):
        gap = b - a - 1
        if gap <= 0:
            continue
        room = known[b] - known[a] - 1
        if room == 0:
            deleted.update(range(a + 1, b))
        elif room == gap and not taken & set(range(known[a] + 1, known[b])):
            moves.update({a + n: known[a] + n for n in range(1, gap + 1)})
    return moves, deleted


def _files(folder: Path) -> dict[int, Path]:
    """The chapter files in one folder. ``story`` names them ``12.json``."""
    out = {}
    for f in folder.iterdir() if folder.is_dir() else ():
        tail = f.stem if folder.name == "story" else f.stem.removeprefix("chapter-")
        if f.is_file() and tail.isdigit():
            out[int(tail)] = f
    return out


def plan(pdir: Path, old: list, new: list) -> tuple[dict[int, int], set[int]]:
    """``(where everything goes, what goes away with a deleted tab)``.

    Raises :class:`Unclear` rather than guess where a finished chapter belongs.
    """
    was, now = _hashes(old), _hashes(new)
    moves, deleted = tab_moves(was, now) if was else ({}, set())
    where = defaultdict(list)
    for i, h in now.items():
        where[h].append(i)
    records = State.load(pdir / "state.json").chapters
    held = {int(k) for k in records if str(k).isdigit()}
    for name in FOLDERS:
        held |= set(_files(pdir / name)) if name != "story" else set()

    def made_from(i: int) -> str:
        return (records.get(str(i)) or {}).get("source_hash") or ""

    def one_each(moves: dict[int, int], gone: set[int]) -> bool:
        staying = held - gone
        return len({moves.get(i, i) for i in staying}) == len(staying)

    # An earlier rearrangement never put right: the English was already off its own text the
    # last time, so where its tab went says nothing, and the text it was made from does.
    # Not when that text's own tab has its own English: then this one's tab was a copy of it
    # whose text has since been replaced.
    astray = {}
    for i in held:
        at = where.get(made_from(i), [])
        if (made_from(i) and was.get(i) != made_from(i) and len(at) == 1 and at[0] != i
                and made_from(at[0]) != now[at[0]]):
            astray[i] = at[0]
    if astray:
        better, gone = {**moves, **astray}, deleted - set(astray)
        if one_each(better, gone):
            return better, gone & held
        if len(astray) >= 3:
            raise Unclear
    # A finished chapter whose edited tab could be any of several, among others that moved.
    lost = held & set(was) - set(moves) - deleted
    if not one_each(moves, deleted) or (lost and any(moves.get(i, i) != i for i in held)):
        raise Unclear
    return moves, deleted & held


# ---- numbers ------------------------------------------------------------------------------

def _carried(rows: list[dict], moves: dict[int, int], new: dict[int, str],
             old: dict[int, str]) -> list[dict]:
    """The stored numbering with each row still on its own tab."""
    out, taken = [], set(moves.values())
    for row in rows:
        i = row.get("index")
        to = moves.get(i)
        if to is None and i in new and i not in taken and (not old or old.get(i) == new[i]):
            to = i
        if to is not None:
            out.append({**row, "index": to, "moved": to != i})
    out.sort(key=lambda r: r["index"])
    for n, row in enumerate(out):
        # A tab first added at the end, and left out there because it broke the count, then
        # dragged to where its own heading says it goes. Being put there is the later word.
        near = [out[k].get("global") if 0 <= k < len(out) else None for k in (n - 1, n + 1)]
        own = row.get("header_number")
        if (row.pop("moved") and row.get("source") == "manual" and row.get("global") is None
                and row.get("kind") == "chapter" and own and near == [own - 1, own + 1]):
            row["source"] = "header"
    return out


def numbering(series: dict, pid: str, moves: dict[int, int], old: list, new: list,
              others: dict[str, list]) -> dict | None:
    """The series' numbering after a rearrangement, or None when there is none to keep.

    A chapter that had a number keeps exactly that number; it may be live under it. Tabs
    that had none are numbered only when nothing else shifts and no number is used twice.
    Otherwise they are left out, and the Series page says they are waiting.
    """
    stored = series_mod.load_mapping(series["id"])
    member = ((stored or {}).get("members") or {}).get(pid)
    if not member:
        return None
    base = _carried(member.get("rows") or [], moves, _hashes(new), _hashes(old))
    members = {**stored["members"], pid: {**member, "rows": base}}
    fresh = series_mod.resolve_mapping(series, {**others, pid: new}, previous=members)
    rows = (fresh["members"].get(pid) or {}).get("rows") or []
    at = {r["index"]: r for r in rows}
    kept = {**stored, "members": members}
    kept.update(series_mod._series_totals(kept))
    numbered = {**stored, "members": {**members, pid: {**member, "rows": rows}}}
    numbered.update(series_mod._series_totals(numbered))
    had = {r["index"]: r for r in base if isinstance(r.get("global"), int)}
    safe = (all((at.get(i) or {}).get("global") == r["global"] and at[i].get("kind") == r.get("kind")
                for i, r in had.items())
            and all(r.get("confidence") != "low" for i, r in at.items() if i not in had)
            and set(numbered["duplicates"]) <= set(kept["duplicates"]))
    return numbered if safe else kept


# ---- doing it -----------------------------------------------------------------------------

def _rename(src: Path, dst: Path) -> None:
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:  # a scanner or a reader holds a file open for a moment
            if attempt == 7:
                raise
            time.sleep(0.1 * (attempt + 1))


def _write(path: Path, doc: dict) -> None:
    atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2))


def apply(pid: str, moves: dict[int, int], deleted: set[int], total: int,
          documents: dict[Path, dict]) -> Path:
    """Move everything filed by index, and write ``documents`` (path: contents) with it.

    Returns the folder holding all of it as it was. On any error everything is put back.
    """
    pdir = pj.PROJECTS_DIR / pid
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    work = backups_root() / f"{pid}-{stamp}-{uuid.uuid4().hex[:4]}"
    before, stage = work / "before", work / "stage"
    before.mkdir(parents=True)
    state = State.load(pdir / "state.json").chapters
    documents = {**documents, pdir / "state.json": {"chapters": dict(sorted(
        ((str(moves.get(int(k), int(k))) if k.isdigit() else k, v) for k, v in state.items()
         if not (k.isdigit() and int(k) in deleted)),
        key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0))}}

    folders = [n for n in FOLDERS if (pdir / n).is_dir()]
    for name in folders:
        out = stage / name
        out.mkdir(parents=True)
        by_file = {f: i for i, f in _files(pdir / name).items()}
        # Notes with no chapter of their own give way to those that have one.
        order = sorted((pdir / name).iterdir(), key=lambda f: by_file.get(f) in moves)
        for f in order:
            i = by_file.get(f)
            if f.is_dir():
                shutil.copytree(f, out / f.name)
            elif i is None:
                shutil.copy2(f, out / f.name)
            elif i not in deleted:
                to = moves.get(i, i)
                shutil.copy2(f, out / (f"{to}{f.suffix}" if name == "story" else
                                       Path(chapter_filename(to, total)).stem + f.suffix))
    saved = {}
    for n, path in enumerate(documents):
        if path.exists():
            shutil.copy2(path, before / f"{n}.json")
        saved[str(path)] = f"{n}.json" if path.exists() else None
    _write(work / JOURNAL, {"pid": pid, "folders": folders, "documents": saved})
    try:
        for name in folders:
            _rename(pdir / name, before / name)
            _rename(stage / name, pdir / name)
        for path, doc in documents.items():
            _write(path, doc)
    except BaseException:
        _undo(work)
        raise
    (work / JOURNAL).replace(work / "done.json")
    shutil.rmtree(stage, ignore_errors=True)
    return work


def _undo(work: Path) -> None:
    journal = json.loads((work / JOURNAL).read_text(encoding="utf-8"))
    pdir = pj.PROJECTS_DIR / journal["pid"]
    for name in journal["folders"]:
        if (work / "before" / name).is_dir():
            if (pdir / name).is_dir():
                _rename(pdir / name, work / f"undone-{name}-{uuid.uuid4().hex[:4]}")
            _rename(work / "before" / name, pdir / name)
    for path, copy in journal["documents"].items():
        if copy:
            atomic_write_text(Path(path), (work / "before" / copy).read_text(encoding="utf-8"))
        else:
            Path(path).unlink(missing_ok=True)
    (work / JOURNAL).replace(work / "undone.json")


def recover(pid: str = "*") -> list[str]:
    """Put back whatever a crash, or an undo that failed too, left half-moved. Called at the
    start and before a novel is moved; the next reading of its document moves it again."""
    out = []
    for journal in sorted(backups_root().glob(f"{pid}-*/{JOURNAL}")):
        _undo(journal.parent)
        out.append(journal.parent.name)
    return out
