"""Tests for the series endpoints: linking split documents and resolving their numbering.

A novel longer than ~100 chapters arrives as several Google Docs. These endpoints group
them in reading order and resolve each chapter's global number. What has to hold:

* ``series_root()`` follows the suite's ``PROJECTS_DIR`` monkeypatch -- a module-level
  constant would have kept writing into the user's real library during tests;
* ``/api/series/suggest`` stays declared before ``/api/series/{sid}``, or FastAPI captures
  "suggest" as a series id and the request silently 404s;
* a resolved number is never silently recomputed, because the offline path cannot read
  chapter text and would quietly produce different answers;
* a document whose own headers restart at 1 is still numbered from its place in the
  series;
* and a novel in no series behaves exactly as it did before.

Runs under pytest (``pytest tests/``) and standalone
(``python tests/test_series_api.py``).
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import server.app as A  # noqa: E402
import server.pages as P  # noqa: E402
import server.projects as pj  # noqa: E402
import server.series as series_mod  # noqa: E402
from translation_bot.config import Config  # noqa: E402

# Long enough, and Korean enough, not to be classified as front/back matter.
BODY = "그는 천천히 고개를 돌려 나를 바라보았다. " * 12


@pytest.fixture
def client(monkeypatch, tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    for module in (pj, P):
        monkeypatch.setattr(module, "PROJECTS_DIR", root)
    monkeypatch.setattr(A, "load_global_config", lambda: Config())
    A._chapter_cache.clear()
    A._offline_projects.clear()
    return TestClient(A.app, base_url="http://localhost",
                      client=("127.0.0.1", 50000))


def _novel(client, name, numbers):
    """A text novel whose chapters carry source-export headers stating their numbers.

    ``numbers`` is one entry per tab: an int for a chapter that states its number, or
    None for one whose export lacked the header (30-85% coverage is normal in the real
    library). Text projects read from source.json, so this needs no network.
    """
    pid = client.post("/api/projects/text", json={
        "name": name, "text": "seed", "split_mode": "single"}).json()["id"]
    return _write_tabs(pid, numbers)


def _write_tabs(pid, numbers):
    """Replace a project's tabs, in the same shape ``_novel`` creates them.

    Split out so a test can GROW a document and re-resolve, which is the only way to
    check that preserving confirmed rows has not frozen the rest of the mapping.
    """
    records = []
    for i, n in enumerate(numbers, 1):
        head = f"ridibooks.com/books/{1000 + i}/view\n\n노벨 제목"
        if n is not None:
            head += f" {n}화"
        records.append({"title": f"Tab {i}", "paragraphs": [head, BODY]})
    pdir = pj.PROJECTS_DIR / pid
    (pdir / "source.json").write_text(
        json.dumps(records, ensure_ascii=False), encoding="utf-8")
    project = json.loads((pdir / "project.json").read_text(encoding="utf-8"))
    project["chapter_count"] = len(records)
    (pdir / "project.json").write_text(
        json.dumps(project, ensure_ascii=False), encoding="utf-8")
    A._chapter_cache.pop(pid, None)
    return pid


def _rows(mapping, pid):
    return mapping["members"][pid]["rows"]


def _series(client, name, pids, *, resolve=True):
    sid = client.post("/api/series", json={"name": name, "project_ids": pids}).json()["id"]
    if resolve:
        client.get(f"/api/series/{sid}/mapping")
    return sid


# ---- test isolation -------------------------------------------------------


def test_series_root_follows_the_monkeypatched_library(client, tmp_path):
    # The trap this guards: as a module-level constant computed at import time,
    # SERIES_DIR would ignore the patch and read and write the real library.
    assert series_mod.series_root() == tmp_path / "series"


def test_nothing_is_written_until_a_series_is_created(client, tmp_path):
    assert client.get("/api/series").json() == {"series": []}
    assert not (tmp_path / "series").exists()


# ---- route order ----------------------------------------------------------


def test_suggest_is_not_captured_as_a_series_id(client):
    # /api/series/suggest must be declared before /api/series/{sid}.
    r = client.get("/api/series/suggest")
    assert r.status_code == 200
    assert "groups" in r.json()


# ---- linking --------------------------------------------------------------


def test_suggest_groups_documents_of_one_novel(client):
    _novel(client, "Split Novel", [1, 2, 3])
    _novel(client, "Split Novel2", [4, 5])
    _novel(client, "Something Else", [1, 2])
    groups = client.get("/api/series/suggest").json()["groups"]
    assert len(groups) == 1
    assert len(groups[0]["members"]) == 2


def test_suggest_stops_offering_a_series_once_it_is_linked(client):
    a = _novel(client, "Linked Novel", [1, 2, 3])
    b = _novel(client, "Linked Novel2", [4, 5])
    client.post("/api/series", json={"name": "Linked Novel", "project_ids": [a, b]})
    assert client.get("/api/series/suggest").json()["groups"] == []


# ---- editing where a document starts --------------------------------------

# A member's start chapter decides how a whole document is numbered, and its numbers
# become the chapter TITLES that get published. Getting it wrong renumbers the document
# and publishes it under names nothing is watching for -- which is how one novel went up
# three times under three different numbers.
#
# resolve_mapping reads it as ``member.get("start_chapter") or (running + 1)``, so 0 is
# FALSY and silently means "number it automatically" rather than being rejected. None
# means that on purpose; 0 meant it by accident.


def _starts(client, sid, mapping):
    return client.post(f"/api/series/{sid}", json={"starts": mapping})


def test_a_member_can_be_told_where_it_starts(client):
    a = _novel(client, "Start Novel", [1, 2, 3])
    b = _novel(client, "Start Novel2", [4, 5])
    sid = _series(client, "Start Novel", [a, b])
    r = _starts(client, sid, {b: 40})
    assert r.status_code == 200
    got = {m["project_id"]: m["start_chapter"] for m in r.json()["members"]}
    assert got[b] == 40


def test_a_start_chapter_of_zero_is_refused(client):
    # Stored, it would read as falsy and quietly revert that document to automatic
    # numbering -- the failure looks like "my edit did nothing".
    a = _novel(client, "Zero Novel", [1, 2])
    sid = _series(client, "Zero Novel", [a])
    r = _starts(client, sid, {a: 0})
    assert r.status_code == 400
    # errors are wrapped: {code, title, what, fixes}
    assert "1 or more" in r.json()["detail"]["title"]
    assert client.get(f"/api/series/{sid}").json()["members"][0]["start_chapter"] == 1


def test_a_negative_start_chapter_is_refused(client):
    a = _novel(client, "Neg Novel", [1, 2])
    sid = _series(client, "Neg Novel", [a])
    assert _starts(client, sid, {a: -5}).status_code == 400


def test_a_start_can_be_cleared_back_to_carrying_on(client):
    # The way out of a wrong start. Without this there is no way to say "never mind,
    # just follow the document before it" once a number has been set.
    a = _novel(client, "Clear Novel", [1, 2, 3])
    b = _novel(client, "Clear Novel2", [4, 5])
    sid = _series(client, "Clear Novel", [a, b])
    _starts(client, sid, {b: 40})
    r = _starts(client, sid, {b: None})
    assert r.status_code == 200
    got = {m["project_id"]: m["start_chapter"] for m in r.json()["members"]}
    assert got[b] is None
    # and the numbering carries on from the member before it again
    doc = client.get(f"/api/series/{sid}/mapping", params={"refresh": True}).json()
    rows = doc["members"][b]["rows"]
    assert [row["global"] for row in rows] == [4, 5]


def test_create_seeds_each_member_start_chapter(client):
    a = _novel(client, "Test Novel", [1, 2, 3, 4, 5])
    b = _novel(client, "Test Novel2", [6, 7, 8])
    s = client.post("/api/series", json={
        "name": "Test Novel", "project_ids": [a, b]}).json()
    assert [m["project_id"] for m in s["members"]] == [a, b]
    assert [m["start_chapter"] for m in s["members"]] == [1, 6]
    assert s["resolved"] is False


def test_a_project_cannot_belong_to_two_series(client):
    # One set of chapters with two different global numbers would make the numbering --
    # and the glossary redirection -- ambiguous.
    a = _novel(client, "Once Novel", [1, 2])
    b = _novel(client, "Once Novel2", [3, 4])
    client.post("/api/series", json={"name": "Once", "project_ids": [a, b]})
    r = client.post("/api/series", json={"name": "Again", "project_ids": [a]})
    assert r.status_code == 400
    assert "already in a series" in r.json()["detail"]["title"].lower()


def test_unknown_project_is_rejected(client):
    r = client.post("/api/series", json={"name": "X", "project_ids": ["deadbeefcafe"]})
    assert r.status_code == 400


def test_reordering_must_list_exactly_the_current_members(client):
    a = _novel(client, "Order Novel", [1, 2])
    b = _novel(client, "Order Novel2", [3, 4])
    sid = client.post("/api/series", json={
        "name": "Order", "project_ids": [a, b]}).json()["id"]
    assert client.post(f"/api/series/{sid}", json={"members": [b]}).status_code == 400
    s = client.post(f"/api/series/{sid}", json={"members": [b, a]}).json()
    assert [m["project_id"] for m in s["members"]] == [b, a]


def test_deleting_a_series_leaves_the_novels_alone(client):
    a = _novel(client, "Keep Novel", [1, 2])
    b = _novel(client, "Keep Novel2", [3, 4])
    sid = client.post("/api/series", json={
        "name": "Keep", "project_ids": [a, b]}).json()["id"]
    assert client.delete(f"/api/series/{sid}").status_code == 200
    assert client.get(f"/api/series/{sid}").status_code == 404
    for pid in (a, b):
        assert pj.get_project(pid) is not None
        assert client.get(f"/api/projects/{pid}/chapters").status_code == 200


def test_deleting_a_novel_takes_it_out_of_its_series(client):
    a = _novel(client, "Gone Novel", [1, 2])
    b = _novel(client, "Gone Novel2", [3, 4])
    sid = _series(client, "Gone", [a, b])
    assert client.delete(f"/api/projects/{a}").status_code == 200
    assert series_mod.member_ids(series_mod.get_series(sid)) == [b]
    assert series_mod.series_for_project(a) is None
    # Its rows leave the numbering; the document that is left keeps its numbers.
    mapping = series_mod.load_mapping(sid)
    assert list(mapping["members"]) == [b]
    assert [r["global"] for r in _rows(mapping, b)] == [3, 4]
    assert client.get(f"/api/series/{sid}").status_code == 200


def test_removing_a_document_the_series_never_had_changes_nothing(client):
    a = _novel(client, "Kept Novel", [1, 2])
    sid = _series(client, "Kept", [a])
    before = series_mod.get_series(sid)
    assert series_mod.remove_member(sid, "aaaaaaaaaaaa") is None
    assert series_mod.remove_member("nosuchseries", a) is None
    assert series_mod.get_series(sid) == before


# ---- numbering ------------------------------------------------------------


def test_mapping_numbers_a_sequel_from_its_place_in_the_series(client):
    # THE important case: part 2's own headers restart at 1, so its measured offset is
    # negative. Its position in the series has to win, or the whole document is numbered
    # wrongly.
    a = _novel(client, "Numbered", [1, 2, 3, 4, 5])
    b = _novel(client, "Numbered2", [1, 2, 3])
    sid = client.post("/api/series", json={
        "name": "Numbered", "project_ids": [a, b]}).json()["id"]
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert [r["global"] for r in _rows(m, a)] == [1, 2, 3, 4, 5]
    assert [r["global"] for r in _rows(m, b)] == [6, 7, 8]
    assert (m["first"], m["last"], m["total"]) == (1, 8, 8)
    assert m["gaps"] == [] and m["duplicates"] == []


def test_mapping_keeps_headers_that_are_already_global(client):
    a = _novel(client, "Global", [1, 2, 3])
    b = _novel(client, "Global2", [4, 5])
    sid = client.post("/api/series", json={
        "name": "Global", "project_ids": [a, b]}).json()["id"]
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert [r["global"] for r in _rows(m, b)] == [4, 5]


def test_mapping_fills_tabs_whose_export_lacked_a_header(client):
    a = _novel(client, "Sparse", [1, None, None, 4])
    sid = client.post("/api/series", json={
        "name": "Sparse", "project_ids": [a]}).json()["id"]
    m = client.get(f"/api/series/{sid}/mapping").json()
    rows = _rows(m, a)
    assert [r["global"] for r in rows] == [1, 2, 3, 4]
    assert [r["confidence"] for r in rows] == ["high", "inferred", "inferred", "high"]


def test_a_real_gap_is_reported_across_the_whole_series(client):
    # Gap detection has to span members: a per-document check would never notice that
    # part 2 starts one too late.
    a = _novel(client, "Gappy", [1, 2, 3])
    b = _novel(client, "Gappy2", [5, 6])
    sid = client.post("/api/series", json={
        "name": "Gappy", "project_ids": [a, b]}).json()["id"]
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert m["gaps"] == [4]


def test_a_resolved_number_is_never_silently_recomputed(client):
    # The offline path cannot read chapter text, so re-deriving would quietly produce
    # different answers. Once resolved, the stored mapping is served as-is.
    a = _novel(client, "Frozen", [1, 2, 3])
    sid = client.post("/api/series", json={
        "name": "Frozen", "project_ids": [a]}).json()["id"]
    first = client.get(f"/api/series/{sid}/mapping").json()
    (pj.PROJECTS_DIR / a / "source.json").unlink()
    A._chapter_cache.pop(a, None)
    again = client.get(f"/api/series/{sid}/mapping").json()
    assert [r["global"] for r in _rows(again, a)] == [r["global"] for r in _rows(first, a)]


def test_an_unreadable_member_does_not_blank_the_series(client):
    a = _novel(client, "Partial", [1, 2, 3])
    b = _novel(client, "Partial2", [4, 5])
    sid = client.post("/api/series", json={
        "name": "Partial", "project_ids": [a, b]}).json()["id"]
    client.get(f"/api/series/{sid}/mapping")
    (pj.PROJECTS_DIR / b / "source.json").unlink()
    A._chapter_cache.pop(b, None)
    m = client.get(f"/api/series/{sid}/mapping?refresh=true").json()
    # Member a still resolves; member b keeps the rows it already had.
    assert [r["global"] for r in _rows(m, a)] == [1, 2, 3]
    assert [r["global"] for r in _rows(m, b)] == [4, 5]


# ---- confirming the review table ------------------------------------------


def test_confirming_a_row_marks_it_manual_and_high_confidence(client):
    a = _novel(client, "Review", [1, None, 3])
    sid = client.post("/api/series", json={
        "name": "Review", "project_ids": [a]}).json()["id"]
    client.get(f"/api/series/{sid}/mapping")
    m = client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 2, "global": 99},
    ]}).json()
    row = next(r for r in _rows(m, a) if r["index"] == 2)
    assert row["global"] == 99
    assert row["source"] == "manual" and row["confidence"] == "high"


def test_clearing_a_global_takes_a_row_out_of_the_sequence(client):
    a = _novel(client, "Exclude", [1, 2, 3])
    sid = client.post("/api/series", json={
        "name": "Exclude", "project_ids": [a]}).json()["id"]
    client.get(f"/api/series/{sid}/mapping")
    m = client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 3, "global": None, "kind": "extra",
         "label": "Author note"},
    ]}).json()
    row = next(r for r in _rows(m, a) if r["index"] == 3)
    assert row["global"] is None and row["kind"] == "extra"
    assert m["total"] == 2 and m["last"] == 2
    # The index itself is untouched: it keys state.json and chapter-NNN.md.
    assert [r["index"] for r in _rows(m, a)] == [1, 2, 3]


def test_an_override_survives_a_refresh(client):
    a = _novel(client, "Sticky", [1, 2, 3])
    sid = client.post("/api/series", json={
        "name": "Sticky", "project_ids": [a]}).json()["id"]
    client.get(f"/api/series/{sid}/mapping")
    client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 3, "global": None, "kind": "side"},
    ]})
    m = client.get(f"/api/series/{sid}/mapping").json()
    row = next(r for r in _rows(m, a) if r["index"] == 3)
    assert row["global"] is None and row["kind"] == "side"


def test_confirming_before_resolving_is_refused(client):
    a = _novel(client, "Early", [1, 2])
    sid = client.post("/api/series", json={
        "name": "Early", "project_ids": [a]}).json()["id"]
    r = client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 1, "global": 5}]})
    assert r.status_code == 400


# ---- reading straight across a document boundary --------------------------
#
# The whole point of the feature: a Google Doc holds about 100 tabs, so the story carries
# on in a second document, and the reader has to step from the last chapter of one into
# the first chapter of the next without the user opening anything.


def _detail(client, pid, index):
    return client.get(f"/api/projects/{pid}/chapters/{index}").json()


def test_the_last_chapter_of_a_document_leads_into_the_next_one(client):
    a = _novel(client, "Flow", [1, 2, 3])
    b = _novel(client, "Flow2", [4, 5])
    sid = _series(client, "Flow", [a, b])
    d = _detail(client, a, 3)
    assert d["next"]["project_id"] == b      # a DIFFERENT Google Doc
    assert d["next"]["index"] == 1           # its first tab
    assert d["next"]["global"] == 4          # presented as chapter 4
    assert d["global"] == 3
    assert d["series"]["name"] == "Flow" and d["series"]["part"] == 1


def test_the_first_chapter_of_a_sequel_leads_back(client):
    a = _novel(client, "Back", [1, 2, 3])
    b = _novel(client, "Back2", [4, 5])
    sid = _series(client, "Back", [a, b])
    d = _detail(client, b, 1)
    assert d["prev"]["project_id"] == a and d["prev"]["index"] == 3
    assert d["global"] == 4
    assert d["series"]["part"] == 2


def test_the_ends_of_a_series_have_nowhere_to_go(client):
    a = _novel(client, "Ends", [1, 2])
    b = _novel(client, "Ends2", [3, 4])
    _series(client, "Ends", [a, b])
    assert _detail(client, a, 1)["prev"] is None
    assert _detail(client, b, 2)["next"] is None


def test_stepping_skips_a_tab_that_is_not_a_chapter(client):
    # A duplicate is the same text again and an extra is an author note — turning a page
    # onto either would be a bug. A side story is different: see the next test.
    a = _novel(client, "Skip", [1, 2, 3])
    sid = _series(client, "Skip", [a])
    client.get(f"/api/series/{sid}/mapping")
    client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 2, "global": None, "kind": "extra"}]})
    assert _detail(client, a, 1)["next"]["index"] == 3
    assert _detail(client, a, 3)["prev"]["index"] == 1


def test_stepping_does_not_skip_a_side_story(client):
    # Side stories are real content the reader wants — they just do not take a chapter
    # number. Skipping them would hide 19 chapters of one real novel.
    a = _novel(client, "Side", [1, 2, 3])
    sid = _series(client, "Side", [a])
    client.get(f"/api/series/{sid}/mapping")
    client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 2, "global": None, "kind": "side"}]})
    step = _detail(client, a, 1)["next"]
    assert step["index"] == 2 and step["kind"] == "side"


def test_the_chapter_list_carries_global_numbers(client):
    a = _novel(client, "Listed", [1, 2])
    b = _novel(client, "Listed2", [3, 4])
    sid = _series(client, "Listed", [a, b])
    rows = client.get(f"/api/projects/{b}/chapters").json()
    assert [r["global"] for r in rows["chapters"]] == [3, 4]
    # `number` is what the source header claimed and is left alone — it is not always
    # the global number.
    assert [r["number"] for r in rows["chapters"]] == ["3", "4"]
    assert rows["series"]["id"] == sid and rows["series"]["parts"] == 2


def test_an_unresolved_series_still_reads_one_document_at_a_time(client):
    # Linked but numbering not resolved yet: no global numbers and no cross-document
    # step, but the novel must stay perfectly readable on its own.
    a = _novel(client, "Unres", [1, 2, 3])
    b = _novel(client, "Unres2", [4, 5])
    client.post("/api/series", json={"name": "Unres", "project_ids": [a, b]})
    d = _detail(client, a, 3)
    assert d["next"] is None and d["global"] is None
    assert d["series"]["resolved"] is False
    assert d["translation"] is None or isinstance(d["translation"], str)


# ---- the novels that are in no series -------------------------------------


def test_a_novel_in_no_series_is_unaffected(client):
    pid = _novel(client, "Lonely Novel", [1, 2, 3])
    assert series_mod.series_for_project(pid) is None
    r = client.get(f"/api/projects/{pid}/chapters")
    assert r.status_code == 200
    assert r.json()["total"] == 3


# ---- adding a document to a series ----------------------------------------
#
# How a novel carries on once its document is full. It matters most for an IMPORTED
# novel, which has no document at all: the importer puts each one in a series of its own,
# so adding the continuation document to that series is the only way it ever gets a next
# chapter. Nothing is converted and nothing is rewritten -- the numbering, the merged
# glossary and the publishing ledger all live on the series already.


def test_unlinked_is_not_captured_as_a_series_id(client):
    # Same trap as /api/series/suggest: it must be declared before /api/series/{sid}.
    r = client.get("/api/series/unlinked")
    assert r.status_code == 200 and "novels" in r.json()


def test_unlinked_lists_only_novels_in_no_series(client):
    a = _novel(client, "Joined", [1, 2])
    b = _novel(client, "Spare", [1, 2])
    _series(client, "Joined", [a])
    ids = [n["id"] for n in client.get("/api/series/unlinked").json()["novels"]]
    assert b in ids and a not in ids


def test_a_novel_stops_being_offered_once_it_is_added(client):
    a = _novel(client, "Gone", [1, 2])
    b = _novel(client, "Gone Next", [3, 4])
    sid = _series(client, "Gone", [a])
    client.post(f"/api/series/{sid}/members", json={"project_id": b})
    ids = [n["id"] for n in client.get("/api/series/unlinked").json()["novels"]]
    assert b not in ids


def test_adding_a_document_puts_it_last_in_reading_order(client):
    a = _novel(client, "Carry", [1, 2, 3])
    b = _novel(client, "Carry Next", [1, 2])
    sid = _series(client, "Carry", [a])
    out = client.post(f"/api/series/{sid}/members", json={"project_id": b}).json()
    assert [m["project_id"] for m in out["members"]] == [a, b]
    # The stored mapping predates this document, so the page has to be told to re-resolve
    # rather than render a series that looks like it lost chapters.
    assert out["needs_resolve"] is True


def test_the_added_document_starts_where_the_series_left_off(client):
    a = _novel(client, "Cont", [1, 2, 3])
    b = _novel(client, "Cont Next", [1, 2])
    sid = _series(client, "Cont", [a])
    out = client.post(f"/api/series/{sid}/members", json={"project_id": b}).json()
    assert out["members"][1]["start_chapter"] == 4


def test_the_start_skips_rows_confirmed_out_of_the_sequence(client):
    # The resolved mapping wins over counting tabs, because only it knows which rows a
    # person took out of the sequence. Counting tabs would start the next document one
    # number too high and leave a phantom gap behind it.
    a = _novel(client, "Side", [1, 2, 3])
    sid = _series(client, "Side", [a])
    client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 3, "global": None, "kind": "side"}]})
    b = _novel(client, "Side Next", [1, 2])
    out = client.post(f"/api/series/{sid}/members", json={"project_id": b}).json()
    assert out["members"][1]["start_chapter"] == 3


def test_a_range_in_the_documents_own_name_wins(client):
    a = _novel(client, "Named", [1, 2, 3])
    sid = _series(client, "Named", [a])
    b = _novel(client, "Named 101-124", [None, None])
    out = client.post(f"/api/series/{sid}/members", json={"project_id": b}).json()
    assert out["members"][1]["start_chapter"] == 101


def test_a_novel_already_in_another_series_is_refused(client):
    a = _novel(client, "Owned", [1, 2])
    b = _novel(client, "Spoken For", [1, 2])
    sid = _series(client, "Owned", [a])
    _series(client, "Another Story", [b])
    r = client.post(f"/api/series/{sid}/members", json={"project_id": b})
    assert r.status_code == 400
    # The OTHER series is named, so the message says where to go and undo it. detail is
    # the shaped error object the whole API returns, not a bare string.
    assert "Another Story" in r.json()["detail"]["title"]


def test_a_novel_already_in_this_series_is_refused(client):
    a = _novel(client, "Twice", [1, 2])
    sid = _series(client, "Twice", [a])
    r = client.post(f"/api/series/{sid}/members", json={"project_id": a})
    assert r.status_code == 400
    assert len(client.get(f"/api/series/{sid}").json()["members"]) == 1


def test_an_unknown_project_cannot_be_added(client):
    a = _novel(client, "Ghost", [1, 2])
    sid = _series(client, "Ghost", [a])
    r = client.post(f"/api/series/{sid}/members", json={"project_id": "0" * 12})
    assert r.status_code == 400


def test_adding_did_not_loosen_the_reorder_guard(client):
    # Adding got its own endpoint precisely so that reordering still cannot drop a
    # document: a member list that is not a permutation is still refused.
    a = _novel(client, "Keep", [1, 2])
    b = _novel(client, "Keep2", [3, 4])
    sid = _series(client, "Keep", [a, b])
    assert client.post(f"/api/series/{sid}", json={"members": [a]}).status_code == 400


def test_the_series_numbers_straight_through_the_added_document(client):
    # The continuation document states no numbers of its own -- a hand-pasted Doc often
    # does not -- so this is the seeded start doing the work.
    a = _novel(client, "Through", [1, 2, 3])
    b = _novel(client, "Through Next", [None, None])
    sid = _series(client, "Through", [a])
    client.post(f"/api/series/{sid}/members", json={"project_id": b})
    m = client.get(f"/api/series/{sid}/mapping?refresh=true").json()
    assert [r["global"] for r in _rows(m, b)] == [4, 5]
    assert m["last"] == 5 and m["gaps"] == []


def test_reading_crosses_into_the_added_document(client):
    a = _novel(client, "Seam", [1, 2, 3])
    b = _novel(client, "Seam Next", [None, None])
    sid = _series(client, "Seam", [a])
    client.post(f"/api/series/{sid}/members", json={"project_id": b})
    client.get(f"/api/series/{sid}/mapping?refresh=true")
    d = _detail(client, a, 3)
    assert d["next"]["project_id"] == b and d["next"]["index"] == 1
    assert d["next"]["global"] == 4


# ---- a confirmed row survives re-resolving --------------------------------
#
# ``apply_overrides`` promises that a human decision is final and that a later re-resolve
# leaves it alone. That was NOT true: re-resolving rebuilt every row from the document
# and silently renumbered the confirmed ones. It went unnoticed because the only test of
# it re-READ the stored mapping instead of re-resolving, and because re-resolving was
# rare. Adding a document makes it routine, so it would have fired on first use.


def test_a_confirmed_row_survives_a_real_re_resolve(client):
    a = _novel(client, "Final", [1, 2, 3])
    sid = _series(client, "Final", [a])
    client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 3, "global": None, "kind": "side"}]})
    m = client.get(f"/api/series/{sid}/mapping?refresh=true").json()
    row = next(r for r in _rows(m, a) if r["index"] == 3)
    assert row["global"] is None and row["kind"] == "side"
    assert row["source"] == "manual" and row["confidence"] == "high"


def test_preserving_confirmed_rows_does_not_freeze_the_rest(client):
    # The other half, and the reason this is not just "never re-resolve": rows nobody
    # confirmed are still re-read from the document, including tabs added since.
    a = _novel(client, "Grow", [1, 2, 3])
    sid = _series(client, "Grow", [a])
    client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 1, "global": 1}]})
    _write_tabs(a, [1, 2, 3, 4])
    m = client.get(f"/api/series/{sid}/mapping?refresh=true").json()
    assert [r["global"] for r in _rows(m, a)] == [1, 2, 3, 4]
    assert [r["source"] == "manual" for r in _rows(m, a)] == [True, False, False, False]


# ---- chapters added to the end of a document ------------------------------
#
# The real case: tabs 17-35 were added to the third document of a three-document novel
# and translated, but the stored numbering stopped at 216, so the new chapters never
# reached the Series or Posting pages until someone pressed "Re-read documents".


def test_chapters_added_at_the_end_are_numbered_on_their_own(client):
    a = _novel(client, "Grows", [1, 2, 3])
    sid = _series(client, "Grows", [a])
    _write_tabs(a, [1, 2, 3, 4, 5])
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert [r["global"] for r in _rows(m, a)] == [1, 2, 3, 4, 5]
    assert m["auto_numbered"] == [4, 5] and m["unnumbered"] == []
    assert m["last"] == 5
    # Saved, so the next visit finds nothing new to do.
    again = client.get(f"/api/series/{sid}/mapping").json()
    assert again["auto_numbered"] == [] and [r["global"] for r in _rows(again, a)] == [1, 2, 3, 4, 5]


def test_numbering_new_chapters_leaves_every_existing_row_exactly_as_it_was(client):
    a = _novel(client, "Kept", [1, 2, 3])
    sid = _series(client, "Kept", [a])
    client.put(f"/api/series/{sid}/mapping", json={"overrides": [
        {"project_id": a, "index": 2, "label": "a person's label"}]})
    before = _rows(client.get(f"/api/series/{sid}/mapping").json(), a)
    _write_tabs(a, [1, 2, 3, 4])
    after = _rows(client.get(f"/api/series/{sid}/mapping").json(), a)
    assert after[:3] == before


def test_a_later_document_gets_its_new_chapters_too(client):
    a = _novel(client, "Two Docs", [1, 2])
    b = _novel(client, "Two Docs 2", [3, 4])
    sid = _series(client, "Two Docs", [a, b])
    _write_tabs(b, [3, 4, 5, 6])
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert m["auto_numbered"] == [5, 6]
    assert [r["global"] for r in _rows(m, b)] == [3, 4, 5, 6]


def test_a_chapter_slipped_in_mid_document_is_flagged_not_numbered(client):
    # Inserting a tab shifts every tab after it, so the old rows would no longer describe
    # the same chapters. That needs a person, not a guess.
    a = _novel(client, "Shifted", [1, 2, 3])
    sid = _series(client, "Shifted", [a])
    first = _rows(client.get(f"/api/series/{sid}/mapping").json(), a)
    _write_tabs(a, [1, 2, 99, 3])
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert m["auto_numbered"] == []
    assert [(w["project_id"], w["count"]) for w in m["unnumbered"]] == [(a, 1)]
    assert _rows(m, a) == first


def test_a_new_number_already_taken_by_the_next_document_is_flagged(client):
    a = _novel(client, "Clash", [1, 2])
    b = _novel(client, "Clash 2", [3, 4])
    sid = _series(client, "Clash", [a, b])
    _write_tabs(a, [1, 2, 3])
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert m["auto_numbered"] == []
    assert [w["project_id"] for w in m["unnumbered"]] == [a]
    assert m["duplicates"] == []


def test_a_recorded_empty_tab_does_not_block_the_chapter_later_typed_into_it(client):
    a = _novel(client, "Spare Tab", [1, 2, 3])
    sid = _series(client, "Spare Tab", [a])
    path = series_mod.mapping_path(sid)
    doc = json.loads(path.read_text(encoding="utf-8"))
    # As it was stored when empty tabs were still counted.
    doc["members"][a]["rows"].append({"index": 4, "global": None, "kind": "extra",
                                      "source": "inferred", "confidence": "low", "label": "Tab 4"})
    path.write_text(json.dumps(doc), encoding="utf-8")
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert [r["index"] for r in _rows(m, a)] == [1, 2, 3] and m["unnumbered"] == []
    _write_tabs(a, [1, 2, 3, 4])
    m = client.get(f"/api/series/{sid}/mapping").json()
    assert m["auto_numbered"] == [4] and m["unnumbered"] == []


def test_re_reading_still_numbers_everything(client):
    a = _novel(client, "Reread", [1, 2])
    sid = _series(client, "Reread", [a])
    _write_tabs(a, [1, 2, 3])
    m = client.get(f"/api/series/{sid}/mapping?refresh=true").json()
    assert [r["global"] for r in _rows(m, a)] == [1, 2, 3]
    assert m["auto_numbered"] == [] and m["unnumbered"] == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
