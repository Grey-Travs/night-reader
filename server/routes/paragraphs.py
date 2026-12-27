"""Rewriting one paragraph of a finished chapter, keeping every version.

Moved out of server/app.py as it was. ``core`` is that module, looked up when a request
comes in, so what they share (the jobs, the chapter cache) stays in one place.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from translation_bot.config import Config
from translation_bot.docs_extract import Chapter, hangul_fraction
from translation_bot.glossary import Glossary
from translation_bot.paragraphs import (
    align_korean,
    check_paragraph_result,
    korean_window,
    locate_block,
    splice_block,
    split_blocks,
)
from translation_bot.pipeline import chapter_filename, stripped_chapter, write_chapter_file
from translation_bot.translator import RateLimitedError, TranslatorError
from translation_bot.validate import validate_translation
from .. import variants as variants_mod
from ..locks import file_lock

from server import app as core

router = APIRouter()


# ------------------------------------------------------------------- paragraph rewrites
# Retranslate or rephrase ONE paragraph of a finished chapter, keeping every version so
# the reader can compare and pick.
#
# Two design points carry the rest:
#   1. A paragraph is addressed by ordinal and PROVED by its exact text. The chapter
#      file stays the single source of truth, so nothing here can drift out of sync
#      with a whole-chapter edit, an AI resolve or a consistency rename.
#   2. Generating writes only to variants/. Only the reader's pick touches the chapter.
#      With no file to race, generation runs inline instead of queueing behind a
#      40-chapter translation — which would make an interactive action unusable.

MIN_ALIGNMENT_CONFIDENCE = 0.4


class ParagraphRef(BaseModel):
    paragraph: int
    expected_text: str
    group_id: str | None = None


class ParagraphRephrase(ParagraphRef):
    instruction: str = ""


class ParagraphPick(BaseModel):
    group_id: str
    variant_id: str


class ParagraphDiscard(BaseModel):
    group_id: str
    variant_id: str | None = None   # None discards the whole group's history


def _paragraph_context(pid: str, index: int):
    """(project, cfg, chapter, total, translation, blocks) or the right HTTP error."""
    project, cfg = core.project_cfg(pid)
    chapters = core.get_chapters(pid, cfg)
    total = core._output_total(pid, chapters)
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    # Resolves chapters/ first, then audit/ — a needs-review chapter's translation
    # lives only in audit/, and it is exactly the kind you want to fix a line of.
    text = core.current_translation(cfg, index, total)
    if not (text or "").strip():
        raise HTTPException(400, "That chapter hasn't been translated yet.")
    return project, cfg, ch, total, text, split_blocks(text)


def _require_block(blocks, paragraph: int, expected: str) -> int:
    k = locate_block(blocks, expected, paragraph)
    if k is None:
        raise HTTPException(
            409, "This chapter has changed since you opened it. Reload and try again.")
    return k


def _worker_owns_chapter(pid: str, index: int) -> bool:
    """Whether the novel's worker is about to rewrite this whole chapter.

    Not a file race — generating writes nothing to the chapter — but rewriting one
    paragraph of a chapter that is about to be replaced wholesale is wasted spend and
    instantly stale.
    """
    job = core._jobs.get(core._active_job_by_project.get(pid) or "")
    if job is None or job.done:
        return False
    if job.current == index and job.kind not in core.PAGE_TASK_KINDS:
        return True
    return any(i == index and k not in core.PAGE_TASK_KINDS
               for i, _f, k in job.snapshot_pending())


def _alignment_for(pid: str, cfg: Config, ch: Chapter, blocks, k: int):
    """(alignment, reason-it-is-unavailable). Rephrase never needs this."""
    if pid in core._offline_projects:
        return None, ("This novel is open as a saved copy, so its Korean source isn't "
                      "available here. You can still rephrase the English.")
    korean = stripped_chapter(ch).paragraphs
    if not korean:
        return None, "There's no Korean source stored for this chapter."
    # From config, like classify() and the pipeline both do. Hardcoding 0.15 here meant
    # a reader who changed min_hangul_fraction got one answer from the translator and a
    # different one from the rewrite panel on the same chapter.
    if hangul_fraction(ch.text) < cfg.translation.min_hangul_fraction:
        return None, "This chapter's source is already English."
    alignment = align_korean([b.text for b in blocks], k, korean)
    if alignment.index < 0 or alignment.confidence < MIN_ALIGNMENT_CONFIDENCE:
        return alignment, ("No reliable Korean match for this paragraph — the chapter's "
                           "paragraphs don't line up with the source. You can still "
                           "rephrase the English.")
    return alignment, None


@router.get("/api/projects/{pid}/chapters/{index}/variants")
def chapter_variants(pid: str, index: int) -> dict:
    """This chapter's paragraph history, re-anchored to the text as it stands now."""
    _project, cfg, ch, total, _text, blocks = _paragraph_context(pid, index)
    # Read-only: this is a GET, and it used to enter mutate_variants, which saves
    # unconditionally on exit. Every single chapter you opened therefore created and
    # rewrote projects/<id>/variants/chapter-NN.json — mkdir, serialise, fsync,
    # replace — even for a chapter with no rewrite history at all. Re-anchoring is
    # recomputed on every read anyway, so nothing is lost by not persisting it; the
    # paths that actually change something (generate, apply, discard) still do.
    path = variants_mod.variants_path(pid, index, total)
    doc = variants_mod.load_variants(path, index)
    # A whole-chapter edit may have moved paragraphs since these were written.
    variants_mod.relocate(doc, [b.text for b in blocks])
    groups = [dict(g) for g in doc.get("groups", [])]
    _alignment, reason = _alignment_for(pid, cfg, ch, blocks, 0)
    return {"index": index, "paragraph_count": len(blocks), "groups": groups,
            "retranslate_available": reason is None, "retranslate_reason": reason}


@router.post("/api/projects/{pid}/chapters/{index}/paragraph/source")
def paragraph_source(pid: str, index: int, body: ParagraphRef) -> dict:
    """The Korean this paragraph probably came from, as a window around the best guess."""
    _project, cfg, ch, _total, _text, blocks = _paragraph_context(pid, index)
    k = _require_block(blocks, body.paragraph, body.expected_text)
    alignment, reason = _alignment_for(pid, cfg, ch, blocks, k)
    if reason:
        return {"paragraph": k, "korean": [], "focus": 0, "alignment": None,
                "available": False, "reason": reason}
    window, focus = korean_window(stripped_chapter(ch).paragraphs, alignment)
    return {"paragraph": k, "korean": window, "focus": focus,
            "alignment": vars(alignment), "available": True, "reason": None}


async def _generate_paragraph(pid: str, index: int, body: ParagraphRef, mode: str) -> dict:
    _project, cfg, ch, total, _text, blocks = _paragraph_context(pid, index)
    if _worker_owns_chapter(pid, index):
        raise HTTPException(
            409, "That chapter is being worked on right now — try again when it finishes.")
    k = _require_block(blocks, body.paragraph, body.expected_text)
    before = blocks[k].text

    path = variants_mod.variants_path(pid, index, total)
    doc = variants_mod.load_variants(path, index)
    variants_mod.relocate(doc, [b.text for b in blocks])
    group = (variants_mod.find_group(doc, body.group_id) if body.group_id
             else variants_mod.group_for_paragraph(doc, k))
    # Everything already produced, so the model is told not to repeat itself. Without
    # this a regenerate returns near-identical text and the whole point is lost.
    prior = variants_mod.prior_texts(group) if group else [before]

    glossary = Glossary.load(cfg.paths.glossary_json)
    entries = glossary.relevant_to(ch.text)
    translator = core.Translator(cfg.anthropic, cfg.translation,
                            canonical_names=glossary.canonical())

    context_before = blocks[k - 1].text if k > 0 else ""
    context_after = blocks[k + 1].text if k + 1 < len(blocks) else ""

    alignment = None
    source_ko = None
    try:
        if mode == variants_mod.KIND_RETRANSLATE:
            alignment, reason = _alignment_for(pid, cfg, ch, blocks, k)
            if reason:
                raise HTTPException(400, reason)
            korean = stripped_chapter(ch).paragraphs
            window, focus = korean_window(korean, alignment)
            source_ko = korean[alignment.index]
            raw, usage, cost = await run_in_threadpool(
                translator.retranslate_paragraph,
                english=before, korean_window=window, focus=focus,
                context_before=context_before, context_after=context_after,
                glossary_entries=entries, avoid=prior,
                extra_instruction=cfg.translation.extra_instruction or "")
        else:
            raw, usage, cost = await run_in_threadpool(
                translator.rephrase_paragraph,
                english=before, instruction=getattr(body, "instruction", ""),
                context_before=context_before, context_after=context_after,
                glossary_entries=entries, avoid=prior)
    except RateLimitedError as exc:
        raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
    except TranslatorError as exc:
        raise HTTPException(502, f"Couldn't rewrite that paragraph: {exc}")

    # The attempt was billed whether or not the reply is usable, so record it either
    # way rather than dropping it from the novel's totals.
    with core.mutate_state(cfg.paths.state_file) as state:
        state.add_usage(index, usage, cost)

    check = check_paragraph_result(before, raw, mode=mode, source_ko=source_ko,
                                   glossary=entries, prior=tuple(prior))
    if not check.ok:
        # A malformed reply is a normal outcome, not an error dialog.
        return {"ok": False, "reasons": check.reasons, "usage": usage, "cost_usd": cost}

    # Re-resolved inside the lock: `path` above was resolved BEFORE the model call,
    # and a Refresh during it can re-pad this file out from under us.
    with variants_mod.mutate_variants(pid, index, total) as live:
        variants_mod.relocate(live, [b.text for b in blocks])
        target = (variants_mod.find_group(live, group["id"]) if group else None)
        if target is None:
            target = variants_mod.new_group(
                live, k, before, source_ko=source_ko,
                alignment=(vars(alignment) if alignment else None))
        variant = variants_mod.add_variant(
            target, kind=mode, text=check.text,
            instruction=(getattr(body, "instruction", "") or None
                         if mode == variants_mod.KIND_REPHRASE else None),
            usage=usage, cost=cost, warnings=tuple(check.warnings))
        variants_mod.prune(live)
        out_group = dict(target)

    return {"ok": True, "group": out_group, "variant_id": variant["id"],
            "duplicate": check.duplicate, "warnings": check.warnings,
            "alignment": (vars(alignment) if alignment else None),
            "usage": usage, "cost_usd": cost}


@router.post("/api/projects/{pid}/chapters/{index}/paragraph/retranslate")
async def retranslate_paragraph(pid: str, index: int, body: ParagraphRef) -> dict:
    """Translate this paragraph again from the Korean."""
    return await _generate_paragraph(pid, index, body, variants_mod.KIND_RETRANSLATE)


@router.post("/api/projects/{pid}/chapters/{index}/paragraph/rephrase")
async def rephrase_paragraph(pid: str, index: int, body: ParagraphRephrase) -> dict:
    """Reword this paragraph in English. Never needs the Korean, so it keeps working
    on saved-copy novels and chapters whose source doesn't line up."""
    return await _generate_paragraph(pid, index, body, variants_mod.KIND_REPHRASE)


@router.post("/api/projects/{pid}/chapters/{index}/paragraph/apply")
def apply_paragraph(pid: str, index: int, body: ParagraphPick) -> dict:
    """Put one version into the chapter. Picking v0 is revert-to-original."""
    # `_text` deliberately unused: the authoritative read happens inside the file lock
    # below. This one only serves the cheap pre-checks.
    _project, cfg, ch, total, _text, blocks = _paragraph_context(pid, index)
    if _worker_owns_chapter(pid, index):
        raise HTTPException(
            409, "That chapter is being worked on right now — try again when it finishes.")

    path = variants_mod.variants_path(pid, index, total)
    doc = variants_mod.load_variants(path, index)
    variants_mod.relocate(doc, [b.text for b in blocks])
    group = variants_mod.find_group(doc, body.group_id)
    if group is None:
        raise HTTPException(404, "That paragraph's history is gone.")
    if group.get("stale"):
        raise HTTPException(409, "That paragraph has changed since these versions were made.")
    variant = variants_mod.find_variant(group, body.variant_id)
    if variant is None:
        raise HTTPException(404, "That version is gone.")

    if not 0 <= group.get("paragraph", -1) < len(blocks):
        raise HTTPException(409, "That paragraph is no longer where it was.")

    out_path = cfg.paths.output_dir / chapter_filename(index, total)
    with file_lock(out_path):
        # Re-read INSIDE the lock and re-anchor against what is on disk NOW. The copy
        # fetched at the top of this request was taken before the lock was held, so a
        # translation, AI resolve, pronoun fix or manual save landing in between would
        # have been silently thrown away when this splice wrote the stale text back.
        fresh = core.current_translation(cfg, index, total)
        if not (fresh or "").strip():
            raise HTTPException(
                409, "That chapter's translation is no longer there. Reload and try again.")
        fresh_blocks = split_blocks(fresh)
        variants_mod.relocate(doc, [b.text for b in fresh_blocks])
        if group.get("stale"):
            raise HTTPException(
                409, "That paragraph changed while you were choosing. Reload and try again.")
        k = group.get("paragraph", -1)
        if not 0 <= k < len(fresh_blocks):
            raise HTTPException(409, "That paragraph is no longer where it was.")

        # A needs-review chapter lives only in audit/. Materialize it first — exactly
        # as accepting one does — or the splice would write a file the reader can see
        # while chapters/ stays empty.
        if not out_path.exists():
            write_chapter_file(cfg.paths.output_dir, index, total, fresh)
        try:
            updated = splice_block(fresh, k, variant.get("text", ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        # snapshot=False: this edit keeps its own history in variants/, and letting
        # every pick overwrite the single previous/ slot would destroy the
        # whole-chapter snapshot after one click.
        write_chapter_file(cfg.paths.output_dir, index, total, updated, snapshot=False)

    # Re-judge OUTSIDE the state lock (the mutate_state body must stay short), then
    # persist — the same order _recheck_saved uses.
    verdict = validate_translation(stripped_chapter(ch), updated, cfg.validation,
                                   core.glossary_for(cfg, ch))
    with core.mutate_state(cfg.paths.state_file) as state:
        rec = state.get(index) or {}
        # A pick is a user-approved edit, like saving the chapter by hand. It does NOT
        # clear a needs-review flag (that stays "Mark as fine"'s job), and it does not
        # touch source_hash: that fingerprints the KOREAN, which hasn't changed.
        state.update(index, manual_edit=True, validation=verdict.metrics)
    core._invalidate_consistency(pid)

    with variants_mod.mutate_variants(pid, index, total) as live:
        target = variants_mod.find_group(live, body.group_id)
        if target is not None:
            target["current_id"] = body.variant_id
            target["updated_at"] = variants_mod.now_iso()
            variants_mod.relocate(live, [b.text for b in split_blocks(updated)])
            out_group = dict(target)
        else:
            out_group = dict(group)

    return {"ok": True, "translation": updated, "group": out_group,
            "status": rec.get("status"), "validation": verdict.metrics}


@router.post("/api/projects/{pid}/chapters/{index}/paragraph/discard")
def discard_paragraph_history(pid: str, index: int, body: ParagraphDiscard) -> dict:
    """Throw away one version, or a paragraph's whole history. Never automatic."""
    _project, _cfg, _ch, total, _text, _blocks = _paragraph_context(pid, index)
    with variants_mod.mutate_variants(pid, index, total) as doc:
        group = variants_mod.find_group(doc, body.group_id)
        if group is None:
            raise HTTPException(404, "That paragraph's history is gone.")
        if body.variant_id is None:
            doc["groups"] = [g for g in doc["groups"] if g.get("id") != body.group_id]
        else:
            if body.variant_id in ("v0", group.get("current_id")):
                raise HTTPException(
                    400, "That version is either the original or the one currently in "
                         "the chapter, so it can't be discarded.")
            group["variants"] = [v for v in group.get("variants", [])
                                 if v.get("id") != body.variant_id]
        groups = [dict(g) for g in doc.get("groups", [])]
    return {"ok": True, "groups": groups}
