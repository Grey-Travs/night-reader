"""A chapter is translated knowing what came before it, and checked after it is smoothed."""

import json
from types import SimpleNamespace

import pytest

from translation_bot import pipeline as P
from translation_bot import polish, story
from translation_bot.config import Config
from translation_bot.docs_extract import Chapter
from translation_bot.glossary import Glossary, GlossaryEntry, provisional_entries, save_pending
from translation_bot.state import State
from translation_bot.translator import RateLimitedError, TranslationResult, Translator
from translation_bot.validate import validate_translation

KO = ["민호가 문을 열었다. 오늘은 하늘이 맑았다.", "“어서 와.” 그가 말했다.", "그는 조용히 웃었다."]
EN = ["Minho opened the door. The sky was clear and bright today.",
      "“Come on in, you,” he said to him.", "He smiled quietly to himself there."]


def chapter(i, paras=None):
    return Chapter(index=i, title=f"Tab {i}", paragraphs=paras or [*KO, f"{i}번째 이야기였다."])


def english(extra="It was yet another story of theirs."):
    return "\n\n".join([*EN, extra])


NOTES = {"so_far": "Minho came home.", "scene": "At the door with Jun.",
         "cast": [{"english": "Minho", "korean": "민호", "pronoun": "he",
                   "relations": "Jun's older brother", "register": "blunt"}]}


class Fake:
    """Answers by which prompt it was given, and remembers what it was asked."""

    def __init__(self, prose=None, polish_answer="[]", fail=None):
        self.prose = list(prose or [english()])
        self.polish_answer, self.fail = polish_answer, fail
        self.asked, self.translated = [], []
        self.canonical_names = []

    def quick(self):
        return self

    def find_meta_leaks(self, text):
        return []

    def translate_chapter(self, ch, entries, **kw):
        self.translated.append((ch.index, entries, kw))
        return TranslationResult(self.prose.pop(0) if len(self.prose) > 1 else self.prose[0],
                                 [], {}, 0.0, 1, [])

    def _call(self, system, user, **_kw):
        kind = ("notes" if "running notes" in system else
                "polish" if "line editor" in system else "meaning")
        self.asked.append((kind, user))
        if self.fail == kind:
            raise RateLimitedError(SimpleNamespace(rate_limit_type="x", resets_at=None))
        return ({"notes": json.dumps(NOTES), "polish": self.polish_answer}.get(kind, "[]"),
                {}, 0.0)

    def kinds(self):
        return [k for k, _ in self.asked]


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    for name in ("output_dir", "audit_dir", "state_file", "glossary_json", "glossary_md",
                 "glossary_pending"):
        setattr(c.paths, name, tmp_path / getattr(c.paths, name))
    return c


def run(fake, cfg, tmp_path, i=2, previous=None, glossary=None, state=None):
    state = state or State.load(cfg.paths.state_file)
    status = P.process_chapter(chapter(i), 9, fake, glossary or Glossary([]), cfg, state,
                               previous=previous)
    return status, state


def test_notes_from_the_last_chapter_reach_the_next_and_new_ones_are_kept(cfg, tmp_path):
    one = chapter(1)
    story.save_memory(tmp_path, 1, NOTES, one.metrics.content_hash)
    fake = Fake()
    status, _ = run(fake, cfg, tmp_path, previous=lambda: [P.Previous(tmp_path, one, english())])
    assert status == "validated"
    before = fake.translated[0][2]["before"]
    assert "Minho came home." in before and "Jun's older brother" in before
    assert "another story of theirs" in before           # how the last chapter ended
    assert fake.kinds() == ["polish", "meaning", "notes"]   # no catching up was needed
    assert story.load_memory(tmp_path, 2, chapter(2).metrics.content_hash)["scene"]


def test_missing_notes_are_made_from_the_last_chapters_first(cfg, tmp_path):
    prev = [P.Previous(tmp_path, chapter(i), english(f"Ending number {i} of the tale.")) for i in (4, 3, 2, 1)]
    fake = Fake()
    run(fake, cfg, tmp_path, i=5, previous=lambda: prev)
    kind, asked = fake.asked[0]
    assert kind == "notes"
    assert asked.index("number 2") < asked.index("number 3") < asked.index("number 4")
    assert "number 1" not in asked
    assert story.load_memory(tmp_path, 4)


def test_notes_made_from_different_korean_are_not_used(cfg, tmp_path):
    story.save_memory(tmp_path, 1, NOTES, "some other chapter")
    assert story.load_memory(tmp_path, 1, chapter(1).metrics.content_hash) is None


def test_an_untranslated_previous_chapter_lends_its_korean(cfg, tmp_path):
    fake = Fake()
    run(fake, cfg, tmp_path, previous=lambda: [P.Previous(tmp_path, chapter(1), None)])
    assert "1번째 이야기였다" in fake.translated[0][2]["before"]


def test_someone_from_the_last_scene_keeps_their_pronoun(cfg, tmp_path):
    g = Glossary([GlossaryEntry("서준", "Seojun", "name", pronoun="he")])
    one = chapter(1, ["서준이 돌아보았다."])
    fake = Fake()
    run(fake, cfg, tmp_path, glossary=g, previous=lambda: [P.Previous(tmp_path, one, None)])
    assert [e.english for e in fake.translated[0][1]] == ["Seojun"]


def test_a_limit_while_catching_up_stops_before_the_chapter_starts(cfg, tmp_path):
    fake = Fake(fail="notes")
    with pytest.raises(RateLimitedError):
        run(fake, cfg, tmp_path, previous=lambda: [P.Previous(tmp_path, chapter(1), english())])
    assert not fake.translated


@pytest.mark.parametrize("kind", ["polish", "notes"])
def test_a_limit_after_translating_keeps_the_chapter(cfg, tmp_path, kind):
    status, _ = run(Fake(fail=kind), cfg, tmp_path)
    assert status == "validated"
    assert (cfg.paths.output_dir / "chapter-02.md").exists()


def test_switched_off_means_translated_as_before(cfg, tmp_path):
    cfg.translation.story_memory = cfg.translation.polish = False
    fake = Fake()
    run(fake, cfg, tmp_path, previous=lambda: [P.Previous(tmp_path, chapter(1), english())])
    assert fake.kinds() == ["meaning"] and "before" not in fake.translated[0][2]


# ---- names nobody has approved yet ------------------------------------------------------

def test_the_first_spelling_used_is_the_one_kept():
    g = Glossary([GlossaryEntry("제오", "Zeo", "name")])
    pending = [{"korean": "위든", "english": "Weeden (a guild)", "type": "name"},
               {"korean": "위든", "english": "Weeden", "type": "name", "pronoun": "unknown"},
               {"korean": "위든", "english": "Widen", "type": "name"},
               {"korean": "제오", "english": "Jeo", "type": "name"},
               {"korean": "Ending", "english": "<Ending>", "type": "other"}]
    assert [(e.korean, e.english, e.pronoun) for e in provisional_entries(g, pending)] == [
        ("위든", "Weeden", "")]


def test_only_waiting_names_in_this_chapter_are_sent(cfg, tmp_path):
    save_pending(cfg.paths.glossary_pending, [
        {"korean": "민호", "english": "Minho", "type": "name"},
        {"korean": "없음", "english": "Nobody", "type": "name"}])
    fake = Fake()
    run(fake, cfg, tmp_path)
    assert [e.english for e in fake.translated[0][2]["provisional"]] == ["Minho"]


def test_waiting_names_and_what_came_before_are_in_what_the_model_reads(monkeypatch):
    t = Translator(Config().anthropic, Config().translation)
    sent = []
    monkeypatch.setattr(t, "_call", lambda s, u, **k: (sent.append((s, u)), ("x", {}, 0.0))[1])
    t.translate_chapter(chapter(1), [], before="BEFORE\n",
                        provisional=[GlossaryEntry("위든", "Weeden", "name")])
    assert "위든 -> Weeden" in sent[0][0] and sent[0][1].startswith("BEFORE")


# ---- smoothing --------------------------------------------------------------------------

def test_a_smoother_line_is_used():
    got, n = polish.apply_edits("He did a smile. “Go.”", [("He did a smile.", "He smiled.")])
    assert (got, n) == ("He smiled. “Go.”", 1)


@pytest.mark.parametrize("old,new", [
    ("Not in the chapter.", "Whatever."),
    ("He ran.", "He ran.\n\nHe fell."),                       # splits a paragraph
    ("“Three days,” he said.", "Three days, he said."),       # speech became narration
    ("He paid 33 won.", "He paid 35 won."),
    ("Again.", "Once more."),                                 # appears twice
    ("He walked all the way home through the pouring rain.", "He went."),
])
def test_a_change_that_is_not_safe_is_not_made(old, new):
    prose = ("He ran.\n\n“Three days,” he said.\n\nHe paid 33 won.\n\nAgain. Again.\n\n"
             "He walked all the way home through the pouring rain.")
    assert polish.apply_edits(prose, [(old, new)]) == (prose, 0)


def test_smoothing_that_breaks_a_check_is_dropped(cfg, tmp_path):
    g = Glossary([GlossaryEntry("민호", "Minho", "name", pronoun="he")])
    fake = Fake(polish_answer=json.dumps([{"from": EN[0], "to": EN[0]}]))
    status, state = run(fake, cfg, tmp_path, glossary=g)
    assert status == "validated" and state.get(2)["polished"] == 0


# ---- trying again -----------------------------------------------------------------------

def test_a_retry_is_told_what_was_wrong_and_the_best_attempt_is_kept(cfg, tmp_path):
    cfg.validation.paragraph_tolerance = 0
    short, worse = "Too short.", "Short 한국어가 여기 남아 있다."
    fake = Fake(prose=[short, worse, worse])
    status, _ = run(fake, cfg, tmp_path)
    assert status == "needs-review" and len(fake.translated) == 3
    assert "too SHORT" in fake.translated[1][2]["extra_instruction"]
    audit = (cfg.paths.audit_dir / "chapter-02.md").read_text(encoding="utf-8")
    assert audit.rstrip().endswith(short)


# ---- counting paragraphs ----------------------------------------------------------------

def test_messages_kept_together_are_not_merged_paragraphs(cfg):
    ko = [f"문자 메시지 {i}번입니다 정말로" for i in range(20)]
    en = "\n\n".join("\n>\n".join(f"> This is text message number {i}, truly." for i in range(a, a + 5))
                     for a in range(0, 20, 5))
    assert validate_translation(chapter(1, ko), en, cfg.validation).ok


def test_rules_between_posts_are_not_extra_paragraphs(cfg):
    ko = [f"게시글 {i}번입니다 정말로 그래요" for i in range(20)]
    en = "\n\n---\n\n".join(f"This here is post number {i}, truly so." for i in range(20))
    assert validate_translation(chapter(1, ko), en, cfg.validation).ok


def test_paragraphs_really_merged_are_still_flagged(cfg):
    ko = [f"그가 {i}번째로 말했다 정말로" for i in range(40)]
    en = "\n\n".join(f"He spoke for the {i}th time, truly. He spoke once more, truly." for i in range(20))
    assert any("paragraph count" in f for f in validate_translation(chapter(1, ko), en, cfg.validation).failures)
