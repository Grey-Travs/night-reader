"""Empty tabs are not chapters, and ignoring them never moves a real one."""

import json

import pytest
from fastapi.testclient import TestClient

import server.app as A
import server.projects as pj
from translation_bot.chapter_numbers import infer_mapping
from translation_bot.config import Config
from translation_bot.docs_extract import extract_chapters
from translation_bot.state import State

BODY = "그는 천천히 고개를 돌려 나를 바라보았다. " * 12


def _tab(text):
    content = [{"paragraph": {"elements": [{"textRun": {"content": t}}]}} for t in text.split("|")]
    return {"tabProperties": {"title": "Tab"}, "documentTab": {"body": {"content": content}}}


def _doc(*texts):
    return extract_chapters({"tabs": [_tab(t) for t in texts]})


def test_empty_tabs_at_the_end_are_dropped():
    assert [c.index for c in _doc(BODY, BODY + "2", "", "\u200b| ")] == [1, 2]


def test_an_empty_tab_in_the_middle_keeps_every_later_chapter_in_place():
    # Real: one novel has empty tabs 6 to 9 and a hundred chapters filed by position.
    chapters = _doc(BODY, "", "", BODY + "4", "")
    assert [c.index for c in chapters] == [1, 2, 3, 4]
    rows = infer_mapping(chapters, start_hint=101)
    assert [r.global_number for r in rows] == [101, None, None, 104]
    # Settled, not a question for the person; and two empty tabs are not "duplicates".
    assert [(r.kind, r.confidence) for r in rows[1:3]] == [("extra", "high")] * 2


def test_a_document_that_reads_as_entirely_empty_is_left_alone():
    assert len(_doc("", "")) == 2


@pytest.fixture
def novel(monkeypatch, tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setattr(pj, "PROJECTS_DIR", root)
    monkeypatch.setattr(A, "load_global_config", lambda: Config())
    A._chapter_cache.clear()
    A._offline_projects.clear()
    client = TestClient(A.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    pid = client.post("/api/projects/text", json={
        "name": "N", "text": "seed", "split_mode": "single"}).json()["id"]
    return client, pid


def _store(pid, *texts):
    (pj.PROJECTS_DIR / pid / "source.json").write_text(json.dumps(
        [{"title": f"Tab {i}", "paragraphs": [t] if t else []} for i, t in enumerate(texts, 1)]),
        encoding="utf-8")
    A._chapter_cache.clear()


def test_the_chapter_list_and_its_count_leave_empty_tabs_out(novel):
    client, pid = novel
    _store(pid, BODY, "", BODY + "3")
    out = client.get(f"/api/projects/{pid}/chapters").json()
    assert [r["index"] for r in out["chapters"]] == [1, 3]
    assert out["total"] == 2 and out["counts"] == {"pending": 2}


def test_an_old_snapshot_with_a_spare_tab_is_read_without_it(novel):
    _, pid = novel
    _store(pid, BODY, BODY + "2", "")
    assert [c.index for c in pj.load_cached_source(pid)] == [1, 2]


def test_file_names_follow_when_the_spare_hundredth_tab_stops_counting(novel):
    """100 tabs named files chapter-001; without the empty one there are 99."""
    _, pid = novel
    folder = pj.PROJECTS_DIR / pid / "chapters"
    (folder / "chapter-007.md").write_text("Seven.", encoding="utf-8")
    A._normalize_chapter_padding(pid, len(_doc(*[f"{BODY}{i}" for i in range(99)], "")))
    assert (folder / "chapter-07.md").read_text(encoding="utf-8") == "Seven."
