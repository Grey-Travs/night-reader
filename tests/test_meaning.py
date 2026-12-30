"""The meaning check's answer is only believed when it quotes text that is really there."""

import json

from fastapi.testclient import TestClient

import server.app as A
import server.projects as pj
from translation_bot import pipeline
from translation_bot.config import Config
from translation_bot.docs_extract import Chapter
from translation_bot.glossary import Glossary, GlossaryEntry
from translation_bot.meaning import build_system, check_meaning, dismiss, open_issues, parse_issues
from translation_bot.state import State
from translation_bot.translator import RateLimitedError, TranslationAborted, TranslationResult
from translation_bot.validate import ValidationResult

KO = "그는 문을 열지 않았다.\n\n“가지 마.” 수아가 말했다."
EN = "He opened the door.\n\n“Don’t go,” Sua *said*."


def finding(**over):
    return {"kind": "wrong-meaning", "korean": "그는 문을 열지 않았다.",
            "english": "He opened the door.", "reason": "He did not open it.", **over}


def parse(*items):
    return parse_issues(json.dumps(list(items), ensure_ascii=False), KO, EN)


def test_a_finding_that_quotes_both_sides_is_kept():
    assert [i.reason for i in parse(finding())] == ["He did not open it."]


def test_an_invented_quote_is_dropped():
    assert parse(finding(english="He broke the window.")) == []
    assert parse(finding(korean="창문을 깼다.")) == []
    assert parse(finding(korean="")) == []


def test_quote_style_spacing_and_emphasis_do_not_matter():
    assert len(parse(finding(korean='"가지 마."  수아가', english="\"Don't go,\" Sua said."))) == 1


def test_missing_needs_only_the_korean_and_added_only_the_english():
    assert len(parse(finding(kind="missing", english=""))) == 1
    assert len(parse(finding(kind="added", korean=""))) == 1
    assert parse(finding(kind="missing", korean="")) == []


def test_unknown_kinds_junk_and_repeats_are_dropped():
    assert parse(finding(kind="style"), "text", 3) == []
    assert len(parse(finding(), finding())) == 1


def test_unreadable_is_not_the_same_as_clean():
    assert parse_issues("[]", KO, EN) == []
    assert parse_issues("Looks fine to me.", KO, EN) is None
    assert parse_issues("[{broken]", KO, EN) is None


def test_the_check_is_told_the_glossary_and_the_honorific_rule():
    system = build_system([GlossaryEntry(korean="수아", english="Sua", type="name")], "drop -ssi")
    assert "Sua" in system and "drop -ssi" in system
    assert '[{"kind"' in system, "the example must come out as real JSON"


def test_nothing_to_compare_makes_no_call():
    class NoCalls:
        def _call(self, *a, **k):
            raise AssertionError("should not be called")
    assert check_meaning(NoCalls(), KO, " ", [], "")[0] is None


# ---- what is kept, and what is still worth showing -----------------------------------

def record(*items, status="flagged"):
    return {"meaning": {"status": status, "issues": [dict(i) for i in items]}}


def test_a_finding_goes_away_once_its_sentence_is_rewritten():
    rec = record(finding(), finding(kind="missing", english=""))
    assert len(open_issues(rec, EN)) == 2
    assert [i["kind"] for i in open_issues(rec, "He left the door shut.")] == ["missing"]


def test_dismissing_one_finding_or_all_of_them():
    rec = record(finding(), finding(kind="missing", english=""))
    one = dismiss(rec["meaning"], finding()["korean"], finding()["english"])
    assert [i["kind"] for i in open_issues({"meaning": one})] == ["missing"]
    assert open_issues({"meaning": dismiss(rec["meaning"])}) == []
    assert open_issues(None) == [] and open_issues({"meaning": None}) == []


# ---- in the pipeline: the chapter is safe whatever the check does --------------------

def translate(tmp_path, monkeypatch, answer, on=True):
    prose = "He opened the door."
    cfg = Config()
    cfg.translation.meaning_check, cfg.translation.deep_check = on, "off"
    cfg.translation.polish = cfg.translation.story_memory = False  # tests/test_story_memory.py
    cfg.paths.output_dir, cfg.paths.audit_dir = tmp_path / "chapters", tmp_path / "audit"
    cfg.paths.glossary_pending = tmp_path / "pending.json"
    monkeypatch.setattr(pipeline, "_translate_with_retry", lambda *a: (
        TranslationResult(prose=prose), ValidationResult(ok=True)))

    class Model:
        calls = 0

        def _call(self, *a, **k):
            Model.calls += 1
            if isinstance(answer, Exception):
                raise answer
            return answer, {"output_tokens": 7}, 0.5

    state = State({"chapters": {"1": {"meaning": {"status": "flagged", "issues": [finding()]}}}})
    chapter = Chapter(index=1, title="One", paragraphs=["그는 문을 열지 않았다."])
    status = pipeline.process_chapter(chapter, 1, Model(), Glossary([]), cfg, state)
    assert status == "validated"
    assert (cfg.paths.output_dir / "chapter-01.md").read_text(encoding="utf-8").strip() == prose
    return state.get(1), Model.calls


def test_a_doubted_chapter_is_still_finished_and_its_cost_is_counted(tmp_path, monkeypatch):
    rec, _ = translate(tmp_path, monkeypatch, json.dumps([finding()], ensure_ascii=False))
    assert rec["status"] == "validated" and rec["failures"] == []
    assert rec["meaning"]["status"] == "flagged" and len(rec["meaning"]["issues"]) == 1
    assert rec["cost_usd"] == 0.5


def test_a_clean_answer_replaces_the_last_translations_findings(tmp_path, monkeypatch):
    rec, _ = translate(tmp_path, monkeypatch, "[]")
    assert rec["meaning"] == {"status": "clean", "issues": []}


def test_a_stop_or_a_limit_during_the_check_keeps_the_chapter(tmp_path, monkeypatch):
    for error in (TranslationAborted("stop"), RateLimitedError(None), RuntimeError("down")):
        rec, _ = translate(tmp_path, monkeypatch, error)
        assert rec["status"] == "validated"
        assert rec["meaning"]["status"] == "unchecked"


def test_switched_off_it_makes_no_call_and_clears_old_findings(tmp_path, monkeypatch):
    rec, calls = translate(tmp_path, monkeypatch, "[]", on=False)
    assert calls == 0 and rec["meaning"] is None


# ---- the server ----------------------------------------------------------------------

def test_the_reader_and_the_review_page_show_it_and_it_can_be_dismissed(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setattr(pj, "PROJECTS_DIR", root)
    monkeypatch.setattr(A, "load_global_config", lambda: Config())
    A._chapter_cache.clear()
    client = TestClient(A.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    pid = client.post("/api/projects/text", json={
        "name": "T", "text": KO, "split_mode": "single"}).json()["id"]
    cfg = pj.project_config(Config(), pj.get_project(pid))
    cfg.paths.output_dir.mkdir(parents=True, exist_ok=True)
    (cfg.paths.output_dir / "chapter-01.md").write_text(EN, encoding="utf-8")
    chapter = A.get_chapters(pid, cfg)[0]
    state = State({})
    state.update(1, status="validated", source_hash=chapter.metrics.content_hash,
                 **record(finding(), finding(kind="missing", english="")))
    state.save(cfg.paths.state_file)

    url = f"/api/projects/{pid}/chapters"
    assert client.get(url).json()["chapters"][0]["meaning_issues"] == 2
    detail = client.get(f"{url}/1").json()
    assert detail["status"] == "validated" and len(detail["meaning"]["issues"]) == 2
    inbox = client.get("/api/review").json()
    assert inbox["items"] == [] and len(inbox["meaning"][0]["issues"]) == 2

    first = detail["meaning"]["issues"][0]
    res = client.post(f"{url}/1/meaning/dismiss",
                      json={"korean": first["korean"], "english": first["english"]})
    assert res.json()["left"] == 1
    assert client.post(f"{url}/1/meaning/dismiss", json={}).json()["left"] == 0
    assert client.get("/api/review").json()["meaning"] == []
    assert client.post(f"{url}/9/meaning/dismiss", json={}).status_code == 404
