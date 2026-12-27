"""Names and terms: consistency across a novel, upkeep across all of them, and the glossary.

Moved out of server/app.py as it was. ``core`` is that module, looked up when a request
comes in, so what they share (the jobs, the chapter cache) stays in one place.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict
from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from translation_bot.config import Config
from translation_bot.docs_extract import Chapter
from translation_bot.glossary import (
    Glossary,
    GlossaryEntry,
    VALID_TYPES,
    glossary_lock,
    load_pending,
    normalize_pronoun,
    save_pending,
)
from translation_bot.pipeline import chapter_filename, write_chapter_file
from translation_bot.translator import RateLimitedError, TranslatorError
from types import SimpleNamespace
from .. import errors, projects as pj, stats as stats_mod
from ..bulk import MAX_ROWS, MAX_UNTYPED, prepare_bulk_rows, split_flat

from server import app as core

router = APIRouter()


# --------------------------------------------------------------------- name consistency
# Proper-noun candidates: a capitalized word, or run of them ("Go Won"), not all-caps.
_PROPER_RE = re.compile(r"\b[A-Z][a-z]+(?:[ \-][A-Z][a-z]+)*\b")
# Common capitalized words (sentence starts, pronouns, etc.) that aren't names.
_NAME_STOP = {
    "The", "A", "An", "I", "He", "She", "It", "They", "We", "You", "His", "Her", "Its",
    "Their", "Our", "Your", "My", "Me", "Him", "Them", "Us", "This", "That", "These",
    "Those", "But", "And", "Or", "So", "Yet", "For", "Nor", "If", "Then", "When", "While",
    "As", "At", "By", "In", "On", "Of", "To", "Up", "Out", "No", "Yes", "Not", "Now",
    "What", "Why", "How", "Who", "Whom", "Whose", "Where", "Which", "Oh", "Ah", "Eh",
    "Hey", "Well", "Okay", "Ok", "Maybe", "Even", "Just", "Still", "After", "Before",
    "Because", "Since", "Though", "Although", "However", "Anyway", "Sir", "Madam",
    "Mr", "Mrs", "Ms", "Miss", "Lord", "Lady", "God", "Chapter",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
}


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


@router.get("/api/projects/{pid}/consistency")
def consistency_scan(pid: str) -> dict:
    """Scan a novel's translations for proper nouns spelled inconsistently across
    chapters, and frequent ones missing from the glossary. Lexical — no AI."""
    _, cfg = core.project_cfg(pid)
    return _consistency_report(pid, cfg)


def _consistency_report(pid: str, cfg: Config) -> dict:
    """The scan itself, callable per-novel or in a loop for the cross-novel Upkeep view.

    Reads from disk only (see ``_translated_chapters_local``): the scan looks at the
    English output, so fetching the Korean source document would be pure cost. Still
    I/O-heavy across a whole library, so the library-wide caller runs it off the event
    loop and caches the per-novel result.
    """
    chapters = core._translated_chapters_local(cfg)  # (index, title, markdown)
    g = Glossary.load(cfg.paths.glossary_json)
    gloss_norm: dict[str, str] = {}
    for e in g.entries():
        if e.english:
            gloss_norm.setdefault(_norm_name(e.english), e.english)

    spell_count: Counter = Counter()
    spell_chapters: dict[str, set] = defaultdict(set)
    for idx, _title, md in chapters:
        for spell, c in Counter(_PROPER_RE.findall(md)).items():
            if spell in _NAME_STOP or len(spell) < 2:
                continue
            spell_count[spell] += c
            spell_chapters[spell].add(idx)

    by_norm: dict[str, list] = defaultdict(list)
    for spell in spell_count:
        by_norm[_norm_name(spell)].append(spell)

    def opt(s: str) -> dict:
        return {"spelling": s, "count": spell_count[s], "chapters": sorted(spell_chapters[s])}

    variants, missing = [], []
    for normkey, spellings in by_norm.items():
        distinct = sorted(set(spellings), key=lambda s: -spell_count[s])
        canonical = gloss_norm.get(normkey)
        if canonical:
            if any(s != canonical for s in distinct):  # some chapter used a non-canonical spelling
                variants.append({"canonical": canonical, "glossary_spelling": canonical,
                                 "options": [opt(s) for s in distinct]})
        elif len(distinct) > 1:  # spelled multiple ways, none in glossary
            variants.append({"canonical": distinct[0], "glossary_spelling": None,
                             "options": [opt(s) for s in distinct]})
        elif spell_count[distinct[0]] >= 5:  # frequent single spelling, not in glossary
            missing.append(opt(distinct[0]))

    variants.sort(key=lambda v: -sum(o["count"] for o in v["options"]))
    missing.sort(key=lambda m: -m["count"])
    return {"scanned": len(chapters), "variants": variants[:200], "missing": missing[:200]}


class ReplaceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    froms: list[str] = Field(default_factory=list, alias="from")  # spellings to unify
    to: str
    chapters: list[int] = []


@router.post("/api/projects/{pid}/consistency/replace")
def consistency_replace(pid: str, body: ReplaceRequest) -> dict:
    """Whole-word replace one or more spellings → a canonical one across the given
    chapters' saved translations (instant, exact, free). ALL spellings are applied in a
    single pass per chapter, so each changed chapter is snapshotted to previous/ exactly
    once — keeping the edit cleanly revertible from the reader."""
    _, cfg = core.project_cfg(pid)
    to = (body.to or "").strip()
    if not to:
        raise HTTPException(400, "Replacement text is empty.")
    # Longest first so "Go Won" wins over "Go"; drop blanks and self-replacements.
    froms = sorted({f.strip() for f in body.froms if f and f.strip() and f.strip() != to},
                   key=len, reverse=True)
    if not froms:
        return {"replaced": 0, "chapters": []}
    # Bound the alternation so a huge/garbled request can't build a pathological regex.
    if len(froms) > 200 or any(len(f) > 200 for f in froms):
        raise HTTPException(400, "Too many or too-long spellings to replace at once.")
    chapters = core.get_chapters(pid, cfg)
    total = core._output_total(pid, chapters)
    pattern = re.compile(r"\b(" + "|".join(re.escape(f) for f in froms) + r")\b")
    targets = set(body.chapters) if body.chapters else None
    replaced, changed = 0, []
    for ch in chapters:
        if targets is not None and ch.index not in targets:
            continue
        path = cfg.paths.output_dir / chapter_filename(ch.index, total)
        text = core._safe_read(path)
        if text is None:
            continue
        new, n = pattern.subn(to, text)
        if n and new != text:
            write_chapter_file(cfg.paths.output_dir, ch.index, total, new)  # one snapshot per chapter
            replaced += n
            changed.append(ch.index)
    return {"replaced": replaced, "chapters": changed}


# --------------------------------------------------------------------- upkeep (all novels)
# Glossary approval and consistency checks used to exist only per-novel, which doesn't
# scale: with dozens of novels, staying on top of them meant opening every one by hand.
# These endpoints follow the /api/review pattern — walk every project, isolate each in its
# own try/except so one unreadable novel can't blank the page, and return flat rows.

# The consistency scan reads every translated chapter file, so a library-wide sweep is
# thousands of reads. Cache the per-novel summary and invalidate it when that novel's
# chapters change (translation completes, a unify runs, an edit is saved).
_consistency_cache: dict[str, dict] = {}


def _invalidate_consistency(pid: str) -> None:
    _consistency_cache.pop(pid, None)


def _each_project():
    """Yield (project, cfg) for every non-archived novel, skipping any that won't load."""
    for project in pj.list_projects():
        try:
            yield project, pj.project_config(core.load_global_config(), project)
        except Exception:  # noqa: BLE001 — one broken novel never breaks the sweep
            continue


@router.get("/api/glossary/pending")
def all_pending_terms() -> dict:
    """Every novel's unapproved glossary suggestions, grouped by novel. Cheap: one small
    JSON read per project."""
    novels = []
    for project, cfg in _each_project():
        try:
            pending = load_pending(cfg.paths.glossary_pending)
        except Exception:  # noqa: BLE001
            continue
        if pending:
            novels.append({"pid": project["id"],
                           "name": project.get("name", "Untitled novel"),
                           "pending": pending})
    novels.sort(key=lambda n: n["name"].lower())
    return {"novels": novels, "total": sum(len(n["pending"]) for n in novels)}


@router.get("/api/stats")
def library_stats() -> dict:
    """Totals across the whole library for the Stats page. Reads files; writes nothing."""
    return stats_mod.compute()


def _summarize_consistency(project: dict, cfg: Config) -> dict:
    report = _consistency_report(project["id"], cfg)
    return {
        "pid": project["id"],
        "name": project.get("name", "Untitled novel"),
        "scanned": report["scanned"],
        "variants": len(report["variants"]),
        "missing": len(report["missing"]),
        # Variants whose canonical spelling is already fixed by the glossary have an
        # unambiguous correct target, so they're the only ones safe to bulk-fix.
        "auto_fixable": sum(1 for v in report["variants"] if v.get("glossary_spelling")),
    }


_consistency_scan_task: asyncio.Task | None = None


async def _scan_consistency_missing(pids_to_scan: list[str]) -> None:
    """Fill the summary cache one novel at a time, off the event loop.

    Deliberately incremental rather than one big batch: each novel lands in the cache as
    soon as it's done, so the page fills in progressively instead of showing nothing for
    the whole sweep. A cold sweep of a large library is genuinely slow — thousands of
    files, and on Windows each read may be virus-scanned — so it must never block a
    request.
    """
    by_id = {p["id"]: (p, c) for p, c in _each_project()}
    for pid in pids_to_scan:
        entry = by_id.get(pid)
        if entry is None:
            continue
        try:
            _consistency_cache[pid] = await run_in_threadpool(
                _summarize_consistency, entry[0], entry[1]
            )
        except Exception as exc:  # noqa: BLE001 — one bad novel never stalls the sweep
            _consistency_cache[pid] = {
                "pid": pid, "name": entry[0].get("name", "Untitled novel"),
                "scanned": 0, "variants": 0, "missing": 0, "auto_fixable": 0,
                "error": errors.explain(exc).title,
            }


@router.get("/api/consistency/summary")
async def all_consistency_summary(refresh: bool = False) -> dict:
    """Per-novel COUNTS only, served from cache and filled in in the background.

    Two deliberate limits. First, counts rather than full reports: shipping every variant
    for every novel would be megabytes the user hasn't asked to see, so the page fetches
    one novel's full report from /api/projects/{pid}/consistency when a row is expanded.
    Second, this never blocks — it answers immediately with whatever is cached and reports
    how many novels are still being scanned, so the client can poll and watch rows appear.
    """
    global _consistency_scan_task

    projects = [p for p, _c in _each_project()]
    if refresh:
        _consistency_cache.clear()

    missing = [p["id"] for p in projects if p["id"] not in _consistency_cache]
    if missing and (_consistency_scan_task is None or _consistency_scan_task.done()):
        _consistency_scan_task = asyncio.create_task(_scan_consistency_missing(missing))
        core._running_tasks.add(_consistency_scan_task)
        _consistency_scan_task.add_done_callback(core._running_tasks.discard)

    rows = [_consistency_cache[p["id"]] for p in projects if p["id"] in _consistency_cache]
    rows.sort(key=lambda r: (-r["variants"], r["name"].lower()))
    return {"novels": rows,
            "scanning": len(missing) > 0,
            "remaining": len(missing),
            "total": len(projects),
            "total_variants": sum(r["variants"] for r in rows),
            "total_missing": sum(r["missing"] for r in rows),
            "total_auto_fixable": sum(r["auto_fixable"] for r in rows)}


class BulkGlossaryReview(BaseModel):
    # pid -> the same {approve, reject} payload the per-novel endpoint takes.
    by_project: dict[str, GlossaryReview] = {}


@router.post("/api/glossary/review-bulk")
def review_glossary_bulk(body: BulkGlossaryReview) -> dict:
    """Approve/reject terms across several novels in one request.

    One round trip instead of dozens of sequential ones from the browser, and each novel
    is isolated so a single failure is reported rather than aborting the whole batch.
    """
    results, failed = [], []
    for pid, review in body.by_project.items():
        try:
            res = review_glossary(pid, review)
            results.append({"pid": pid, **res})
        except HTTPException as exc:
            failed.append({"pid": pid, "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001
            failed.append({"pid": pid, "error": errors.explain(exc).title})
    return {"novels": results, "failed": failed,
            "approved": sum(r["approved"] for r in results),
            "rejected": sum(r["rejected"] for r in results)}


class BulkUnify(BaseModel):
    pids: list[str] = []       # empty = every novel with auto-fixable variants


@router.post("/api/consistency/unify-bulk")
async def consistency_unify_bulk(body: BulkUnify) -> dict:
    """Unify only the spellings with an unambiguous target — those where the glossary
    already fixes the canonical spelling and some chapters disagree with it.

    Variants with no glossary entry are deliberately skipped: picking a winner there is a
    judgement call (which spelling is right?) and belongs to the user, not a bulk button.
    """
    def run() -> tuple[list[dict], list[dict]]:
        done, failed = [], []
        wanted = set(body.pids) if body.pids else None
        for project, cfg in _each_project():
            pid = project["id"]
            if wanted is not None and pid not in wanted:
                continue
            try:
                report = _consistency_report(pid, cfg)
                fixed = 0
                for v in report["variants"]:
                    target = v.get("glossary_spelling")
                    if not target:
                        continue
                    others = [o for o in v["options"] if o["spelling"] != target]
                    if not others:
                        continue
                    chapters = sorted({c for o in others for c in o["chapters"]})
                    res = consistency_replace(pid, ReplaceRequest(
                        **{"from": [o["spelling"] for o in others], "to": target,
                           "chapters": chapters}))
                    fixed += res["replaced"]
                if fixed:
                    _invalidate_consistency(pid)
                    done.append({"pid": pid, "name": project.get("name", ""), "replaced": fixed})
            except Exception as exc:  # noqa: BLE001
                failed.append({"pid": pid, "error": errors.explain(exc).title})
        return done, failed

    done, failed = await run_in_threadpool(run)
    return {"novels": done, "failed": failed,
            "replaced": sum(d["replaced"] for d in done)}


# ----------------------------------------------------------------------------- glossary
@router.get("/api/projects/{pid}/glossary")
def glossary(pid: str) -> dict:
    _, cfg = core.project_cfg(pid)
    g = Glossary.load(cfg.paths.glossary_json)
    return {"locked": [asdict(e) for e in g.entries()],
            "pending": load_pending(cfg.paths.glossary_pending)}


class TermDecision(BaseModel):
    # Accept the wire key "register" but avoid shadowing a BaseModel attribute.
    model_config = ConfigDict(populate_by_name=True)
    korean: str
    english: str
    type: str = "other"
    note: str = ""
    pronoun: str = ""   # character profile: he / she / they
    speech_register: str = Field("", alias="register")


class GlossaryReview(BaseModel):
    approve: list[TermDecision] = []
    reject: list[str] = []  # korean keys to drop from pending


@router.post("/api/projects/{pid}/glossary/review")
def review_glossary(pid: str, review: GlossaryReview) -> dict:
    _, cfg = core.project_cfg(pid)
    # Under the glossary lock: the translation worker calls queue_new_terms on every
    # finished chapter, and it reads pending too. Without ordering, a chapter's newly
    # found names were discarded by whichever save landed last — approving three terms
    # at the wrong moment quietly threw away the six the worker had just queued.
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        for t in review.approve:
            g.add(GlossaryEntry(korean=t.korean, english=t.english, type=t.type, note=t.note,
                                pronoun=normalize_pronoun(t.pronoun),
                                register=t.speech_register.strip()))
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        decided = {t.korean for t in review.approve} | set(review.reject)
        remaining = [p for p in load_pending(cfg.paths.glossary_pending)
                     if p["korean"] not in decided]
        save_pending(cfg.paths.glossary_pending, remaining)
    return {"approved": len(review.approve), "rejected": len(review.reject), "pending": len(remaining)}


class TermUpsert(BaseModel):
    # Accept the wire/CSV key "register" but avoid shadowing a BaseModel attribute.
    model_config = ConfigDict(populate_by_name=True)
    korean: str = ""   # optional: an English-only canonical name has no Korean yet
    english: str
    type: str = "other"
    note: str = ""
    pronoun: str = ""   # character profile: he / she / they
    speech_register: str = Field("", alias="register")  # formal / casual / polite …
    original_korean: str | None = None    # the entry being edited, identified by Korean…
    original_english: str | None = None   # …or by English when it's a canonical name


class TermDelete(BaseModel):
    korean: str = ""
    english: str = ""


class TermsDelete(BaseModel):
    terms: list[TermDelete] = []


class GlossaryImport(BaseModel):
    entries: list[TermUpsert] = []
    mode: str = "merge"  # merge | replace


def _entry_from(body: TermUpsert) -> GlossaryEntry:
    typ = body.type.strip().lower()
    return GlossaryEntry(
        korean=body.korean.strip(),
        english=body.english.strip(),
        type=typ if typ in VALID_TYPES else "other",
        note=body.note.strip(),
        pronoun=body.pronoun.strip(),
        register=body.speech_register.strip(),
    )


def _affected_chapters(pid: str, cfg: Config, koreans: set[str]) -> list[dict]:
    """Already-translated chapters whose source contains any of these Korean terms —
    i.e. the chapters that would go stale after a glossary spelling change."""
    koreans = {k for k in koreans if k}
    if not koreans:
        return []
    chapters = core.get_chapters(pid, cfg)
    total = core._output_total(pid, chapters)
    out = []
    for ch in chapters:
        path = cfg.paths.output_dir / chapter_filename(ch.index, total)
        if path.exists() and any(k in ch.text for k in koreans):
            out.append({"index": ch.index, "title": ch.title})
    return out


def _locked_payload(g: Glossary) -> dict:
    return {"locked": [asdict(e) for e in g.entries()]}


@router.post("/api/projects/{pid}/glossary/term")
def upsert_glossary_term(pid: str, body: TermUpsert) -> dict:
    """Add a new locked glossary term, or edit/rename an existing one directly.

    Unlike the review queue, this commits straight to the master glossary — the
    user is the authority here. Renaming (changing the Korean key) drops the old
    entry so it can't linger as a stale duplicate. The response lists already-
    translated chapters that reference the term so the UI can offer to refresh them.
    """
    _, cfg = core.project_cfg(pid)
    if not body.english.strip():
        raise HTTPException(400, "An English spelling is required.")
    entry = _entry_from(body)
    original_k = (body.original_korean or "").strip()
    original_e = (body.original_english or "").strip()
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        # Drop the entry being edited (renamed Korean, or an English-only name being
        # remapped).
        if original_k and original_k != entry.korean:
            g.remove(original_k)
        elif original_e and not original_k and (entry.korean or original_e.lower() != entry.english.lower()):
            g.remove_english(original_e)
        g.add(entry)
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        payload = _locked_payload(g)
    # Reading the chapters is slow and needs no lock.
    return {**payload, "affected": _affected_chapters(pid, cfg, {entry.korean, original_k})}


@router.post("/api/projects/{pid}/glossary/term/delete")
def delete_glossary_term(pid: str, body: TermDelete) -> dict:
    _, cfg = core.project_cfg(pid)
    korean = body.korean.strip()
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        removed = g.remove(korean) if korean else g.remove_english(body.english.strip())
        if not removed:
            raise HTTPException(404, "term not found")
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return _locked_payload(g)


@router.post("/api/projects/{pid}/glossary/term/delete-bulk")
def delete_glossary_terms(pid: str, body: TermsDelete) -> dict:
    """Drop several locked terms in one save — the multi-select delete on the
    glossary page. A term that's already gone is counted as missing rather than
    failing the whole batch, so a stale selection can't block the rest."""
    _, cfg = core.project_cfg(pid)
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        removed, missing = 0, []
        for t in body.terms:
            korean = t.korean.strip()
            english = t.english.strip()
            if not korean and not english:
                continue
            if g.remove(korean) if korean else g.remove_english(english):
                removed += 1
            else:
                missing.append(korean or english)
        if removed:
            g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {**_locked_payload(g), "removed": removed, "missing": missing}


@router.post("/api/projects/{pid}/glossary/import")
def import_glossary(pid: str, body: GlossaryImport) -> dict:
    """Bulk add terms from a CSV/JSON the client parsed. mode=replace clears first."""
    _, cfg = core.project_cfg(pid)
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary([]) if body.mode == "replace" else Glossary.load(cfg.paths.glossary_json)
        imported = 0
        for t in body.entries:
            entry = _entry_from(t)
            if not entry.english:  # Korean optional (canonical names), English required
                continue
            g.add(entry)
            imported += 1
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {**_locked_payload(g), "imported": imported,
                "skipped": len(body.entries) - imported}


class GlossaryCopy(BaseModel):
    source_pid: str
    mode: str = "merge"  # merge | replace


@router.post("/api/projects/{pid}/glossary/copy")
def copy_glossary(pid: str, body: GlossaryCopy) -> dict:
    """Copy the locked glossary from another novel into this one — keeps character
    names/terms consistent across parts of the same series."""
    core.require_project(pid)
    if body.source_pid == pid:
        raise HTTPException(400, "Choose a different novel to copy from.")
    _, cfg = core.project_cfg(pid)
    _, src_cfg = core.project_cfg(body.source_pid)  # 404s if the source novel doesn't exist
    # The source is only read, so it needs no lock — and taking two glossary locks at
    # once would be the one place in this app where a deadlock could be built.
    src_entries = Glossary.load(src_cfg.paths.glossary_json).entries()
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary([]) if body.mode == "replace" else Glossary.load(cfg.paths.glossary_json)
        before = len(g.entries())
        for e in src_entries:
            g.add(e)
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {**_locked_payload(g), "copied": len(src_entries),
                "added": len(g.entries()) - before}


def _sample_english(chapters: list[Chapter], budget: int = 80000) -> str:
    """Sample the head of English chapters spread across the whole novel (not just the
    first few) up to a char budget, so the name extractor sees the full cast/places."""
    if not chapters:
        return ""
    # Pick up to ~40 chapters evenly spaced so late-introduced characters are covered.
    cap = min(len(chapters), 40)
    step = max(1, len(chapters) // cap)
    picked = chapters[::step][:cap]
    per = max(800, budget // len(picked))
    parts = []
    for ch in picked:
        parts.append(f"--- {ch.title} ---\n{ch.text[:per]}")
    return "\n\n".join(parts)


@router.post("/api/projects/{pid}/glossary/learn")
async def learn_glossary(pid: str) -> dict:
    """Read the already-English chapters and seed the glossary with their established
    names/terms, so newly translated chapters keep the same spellings."""
    _, cfg = core.project_cfg(pid)
    chapters = core.get_chapters(pid, cfg)
    english_chs = [ch for ch in chapters if core.classify(ch, cfg) == "english"]
    if not english_chs:
        raise HTTPException(400, "No already-English chapters were found to learn from.")
    sample = _sample_english(english_chs)
    translator = core.Translator(cfg.anthropic, cfg.translation)
    try:
        terms = await run_in_threadpool(translator.extract_glossary, sample)
    except RateLimitedError as exc:
        raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
    except TranslatorError as exc:
        raise HTTPException(502, f"Couldn't read the chapters: {exc}")

    # Load only now, after the model call, and under the lock: the worker queues newly
    # found terms on every finished chapter, and a load taken before a minutes-long
    # call would save a snapshot that predates them.
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        existing_english = {e.english.lower() for e in g.entries() if e.english}
        added = 0
        for t in terms:
            english = t.get("english", "").strip()
            if not english or english.lower() in existing_english:
                continue
            typ = t.get("type", "name")
            g.add(GlossaryEntry(korean="", english=english,
                                type=typ if typ in VALID_TYPES else "name",
                                note=t.get("note", ""),
                                pronoun=normalize_pronoun(t.get("pronoun", ""))))
            existing_english.add(english.lower())
            added += 1
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {"learned": added, "from_chapters": len(english_chs), **_locked_payload(g)}


def _sample_project_english(pid: str, cfg: Config) -> str:
    """English text for this novel: translated output chapters where they exist,
    plus source chapters that are already English. Same spread/budget approach as
    ``_sample_english`` so late-introduced characters are covered."""
    chapters = core.get_chapters(pid, cfg)
    total = core._output_total(pid, chapters)
    sampled = []  # Chapter or a title/text namespace — _sample_english reads only those
    for ch in chapters:
        translated = core._safe_read(cfg.paths.output_dir / chapter_filename(ch.index, total))
        if translated and translated.strip():
            sampled.append(SimpleNamespace(title=ch.title, text=translated))
        elif core.classify(ch, cfg) == "english":
            sampled.append(ch)
    return _sample_english(sampled)


@router.post("/api/projects/{pid}/glossary/detect-pronouns")
async def detect_pronouns(pid: str) -> dict:
    """Fill in the pronoun for character entries that don't have one yet, judged
    from the novel's own English text (translated chapters + already-English source).

    Only empty pronoun fields on `name` entries are filled — a value the user set
    by hand is never overwritten, and "unknown" results are left empty. Re-runnable;
    clearing a field in the table is the undo.
    """
    _, cfg = core.project_cfg(pid)
    g = Glossary.load(cfg.paths.glossary_json)
    targets = [e for e in g.entries() if e.type == "name" and e.english and not e.pronoun]
    if not targets:
        if any(e.type == "name" and e.english for e in g.entries()):
            raise HTTPException(400, "Every character already has a pronoun set.")
        raise HTTPException(400, "No character entries in the glossary yet.")
    sample = _sample_project_english(pid, cfg)
    if not sample.strip():
        raise HTTPException(400, "No English text yet — translate some chapters first.")
    translator = core.Translator(cfg.anthropic, cfg.translation)
    try:
        detected = await run_in_threadpool(
            translator.detect_pronouns, [e.english for e in targets], sample
        )
    except RateLimitedError as exc:
        raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
    except TranslatorError as exc:
        raise HTTPException(502, f"Couldn't read the chapters: {exc}")

    detections, unresolved = [], []
    for e in targets:
        pronoun = detected.get(e.english.lower(), "")
        if pronoun:
            detections.append({"english": e.english, "pronoun": pronoun})
        else:
            unresolved.append(e.english)

    # Re-load and apply by name rather than saving the `g` read above. That snapshot
    # predates a model call lasting minutes, during which the worker queues newly found
    # terms into this same file on every finished chapter — writing the snapshot back
    # would delete every one of them.
    filled = []
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        by_english = {e.english.lower(): e for e in g.entries() if e.english}
        for row in detections:
            entry = by_english.get(row["english"].lower())
            # Only still-empty fields. A pronoun the user typed while this was running
            # outranks a detected one, and the promise that a hand-set value is never
            # overwritten has to hold across the call, not just before it.
            if entry is not None and not entry.pronoun:
                entry.pronoun = row["pronoun"]
                filled.append(row)
        if filled:
            g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {"filled": filled, "unresolved": unresolved, **_locked_payload(g)}


class BulkTermIn(BaseModel):
    # Not TermUpsert: its `type = "other"` default would make "no type given"
    # unrepresentable, and here "" is the signal for "auto-classify this row".
    model_config = ConfigDict(populate_by_name=True)
    korean: str = ""
    english: str = ""  # validated per-row so bad rows are reported, not 422'd
    type: str = ""
    note: str = ""
    pronoun: str = ""
    speech_register: str = Field("", alias="register")


class GlossaryBulkAdd(BaseModel):
    text: str = ""                           # legacy flat paste (old clients / curl)
    entries: list[BulkTermIn] | None = None  # structured rows parsed client-side


@router.post("/api/projects/{pid}/glossary/bulk-add")
async def bulk_add_glossary(pid: str, body: GlossaryBulkAdd) -> dict:
    """Add a pasted batch of terms — full entries, per-type groups, or a flat list.

    Rows that arrive with a recognizable type are added directly and never touch
    the user's Claude plan; only unlabeled rows go through one classify_terms
    call. Typed rows are saved even if that call fails (the response then carries
    `classify_error` + `unclassified` so the client can offer a one-click retry);
    the legacy all-untyped path keeps its all-or-nothing 429/502 behavior.
    """
    _, cfg = core.project_cfg(pid)
    if body.entries is not None:
        rows = [{"korean": t.korean, "english": t.english, "type": t.type, "note": t.note,
                 "pronoun": t.pronoun, "register": t.speech_register} for t in body.entries]
    else:
        rows = [{"english": t} for t in split_flat(body.text)]
    if not rows:
        raise HTTPException(400, "Nothing to add — paste terms separated by commas, or a JSON/CSV block.")
    if len(rows) > MAX_ROWS:
        raise HTTPException(400, f"Too many rows at once (max {MAX_ROWS}) — split the paste.")

    g = Glossary.load(cfg.paths.glossary_json)
    plan = prepare_bulk_rows(rows, g.entries())
    if len(plan.untyped) > MAX_UNTYPED:
        raise HTTPException(400, f"{len(plan.untyped)} terms need type detection — max {MAX_UNTYPED} "
                                 "per paste. Add types to the rows, or split the paste.")
    if not (plan.typed or plan.untyped or plan.updated):
        return {**_locked_payload(g), "added": [], "updated": [], "skipped": plan.skipped}

    # Collected rather than applied to `g`: `g` is a snapshot used to plan against, and
    # the classify call below can take minutes. Everything is written to a freshly
    # loaded glossary at the end.
    to_write: list[GlossaryEntry] = []
    added, updated = [], []
    for e in plan.typed:
        to_write.append(e)
        added.append({"english": e.english, "type": e.type})
    for e in plan.updated:
        to_write.append(e)
        updated.append({"english": e.english, "korean": e.korean, "type": e.type})

    classify_error = None
    if plan.untyped:
        translator = core.Translator(cfg.anthropic, cfg.translation)  # constructed only when needed
        try:
            types = await run_in_threadpool(translator.classify_terms,
                                            [u["english"] for u in plan.untyped])
        except RateLimitedError as exc:
            if not (added or updated):
                raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
            classify_error = f"{exc} — try those again later, or add them with a type."
        except TranslatorError as exc:
            if not (added or updated):
                raise HTTPException(502, f"Couldn't classify the terms: {exc}")
            classify_error = f"Couldn't classify the terms: {exc}"
        if classify_error is None:
            for u in plan.untyped:
                typ = types.get(u["english"].lower(), "other")  # model omissions stay "other"
                e = GlossaryEntry(korean=u["korean"], english=u["english"], type=typ,
                                  note=u["note"], pronoun=u["pronoun"], register=u["register"])
                to_write.append(e)
                added.append({"english": e.english, "type": typ})

    if to_write:
        # Under the lock, onto a fresh load. The worker calls queue_new_terms on every
        # finished chapter; saving the pre-plan snapshot would discard whatever it
        # found while the user's paste was being classified.
        with glossary_lock(cfg.paths.glossary_json):
            g = Glossary.load(cfg.paths.glossary_json)
            for e in to_write:
                g.add(e)
            g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
    resp = {**_locked_payload(g), "added": added, "updated": updated, "skipped": plan.skipped}
    if classify_error:
        resp["classify_error"] = classify_error
        resp["unclassified"] = [u["english"] for u in plan.untyped]
    return resp


@router.get("/api/projects/{pid}/glossary/export")
def export_glossary(pid: str, format: str = "csv") -> Response:
    project, cfg = core.project_cfg(pid)
    entries = Glossary.load(cfg.paths.glossary_json).entries()
    name = core._safe_name(project.get("name", "glossary"))
    if (format or "csv").lower() == "json":
        content = json.dumps([asdict(e) for e in entries], ensure_ascii=False, indent=2)
        return Response(content, media_type="application/json",
                        headers={"Content-Disposition": core._attachment(f"{name}-glossary.json")})
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["korean", "english", "type", "pronoun", "register", "note"])
    for e in entries:
        writer.writerow([e.korean, e.english, e.type, e.pronoun, e.register, e.note])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": core._attachment(f"{name}-glossary.csv")})
