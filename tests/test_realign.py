"""A document's tabs are rearranged, and everything made for each chapter follows its tab.

It happened: a chapter 114 missing from a 93-tab document was put between 113 and 115, and 81
finished chapters were left one tab short of their own text, the posting list with them.
"""

import json
import types

import pytest

import server.app as A
import server.posting as posting
import server.projects as pj
import server.realign as realign
import server.series as series_mod
from tests.test_today import KO, client, linked, novel  # noqa: F401
from translation_bot.config import Config
from translation_bot.docs_extract import Chapter
from translation_bot.state import State


def ch(i, n, text=None):
    """Tab ``i`` holding chapter ``n``, written as ``novel`` writes it."""
    return Chapter(index=i, title=f"T{n}", paragraphs=[f"노벨 제목 {n}화", text or f"Alpha {KO * 5}{n}"])


def tabs(*numbers):
    return [ch(i, n) for i, n in enumerate(numbers, 1)]


@pytest.fixture
def alpha(client, monkeypatch):  # noqa: F811
    """Chapters 1-9 without a 4, all translated, numbered and in the ledger."""
    pid = novel("Alpha", 1, 0)
    pdir = pj.PROJECTS_DIR / pid
    start = tabs(1, 2, 3, 5, 6, 7, 8, 9)
    pj.cache_source(pid, start)
    A._chapter_cache[pid] = start
    state = State()
    for folder in realign.FOLDERS:
        (pdir / folder).mkdir(exist_ok=True)
    for c, n in zip(start, (1, 2, 3, 5, 6, 7, 8, 9)):
        state.update(c.index, status="validated", source_hash=c.metrics.content_hash)
        for folder in ("chapters", "previous", "audit"):
            (pdir / folder / f"chapter-{c.index:02d}.md").write_text(f"English {n}", encoding="utf-8")
        (pdir / "variants" / f"chapter-{c.index:02d}.json").write_text(json.dumps({"n": n}))
        (pdir / "story" / f"{c.index}.json").write_text(json.dumps({"n": n}))
    state.save(pdir / "state.json")
    sid = linked(client, "Alpha", [pid])
    for row in series_mod.load_mapping(sid)["members"][pid]["rows"]:
        posting.record(sid, "t1", {"title": f"Chapter {row['global']}", "project_id": pid, "index": row["index"],
                                   "global": row["global"], "status": "posted",
                                   "source_hash": start[row["index"] - 1].metrics.content_hash})
    doc = {"now": start}
    monkeypatch.setattr(A, "load_saved_credentials", lambda _f: None)
    monkeypatch.setattr(A, "build_docs_service", lambda _c: None)
    monkeypatch.setattr(A, "fetch_document", lambda _s, _id: None)
    monkeypatch.setattr(A, "extract_chapters", lambda _d, **_k: doc["now"])
    for known in (A._tabs_waiting, A._tabs_unclear, A._tabs_moving, A._tabs_moved):
        known.clear()
    return types.SimpleNamespace(pid=pid, sid=sid, dir=pdir, doc=doc, client=client)


def read(a, *numbers):
    if numbers:
        a.doc["now"] = tabs(*numbers)
    return a.client.get(f"/api/projects/{a.pid}/chapters?refresh=true").json()


def filed(a):
    """What each tab's English says, from every folder at once: they must agree."""
    out = {}
    for f in (a.dir / "chapters").glob("*.md"):
        i = int(f.stem[8:])
        text = f.read_text(encoding="utf-8")
        for other in ("previous", "audit"):
            assert (a.dir / other / f.name).read_text(encoding="utf-8") == text
        n = int(text.split()[1])
        assert json.loads((a.dir / "variants" / f"{f.stem}.json").read_text())["n"] == n
        assert json.loads((a.dir / "story" / f"{i}.json").read_text())["n"] == n
        out[i] = n
    return dict(sorted(out.items()))


def numbers(a):
    return {r["index"]: r["global"] for r in series_mod.load_mapping(a.sid)["members"][a.pid]["rows"]}


def everything(a):
    return {str(f.relative_to(a.dir)): f.read_bytes() for f in sorted(a.dir.rglob("*"))
            if f.is_file() and f.name not in ("source.json", "project.json")}


def test_a_missing_chapter_put_in_the_middle(alpha):
    got = read(alpha, 1, 2, 3, 4, 5, 6, 7, 8, 9)
    assert filed(alpha) == {1: 1, 2: 2, 3: 3, 5: 5, 6: 6, 7: 7, 8: 8, 9: 9}
    assert numbers(alpha) == {n: n for n in range(1, 10)}
    assert got["index_drift"] is None
    assert [c["index"] for c in got["chapters"] if c["source_changed"] or c["status"] != "validated"] == [4]
    assert (got["tabs_moved"]["count"], got["tabs_moved"]["numbered"]) == (5, [4])
    assert all(e["index"] == e["global"] for e in posting.load_ledger(alpha.sid, "t1")["entries"])
    ready = [i["global"] for i in posting.plan_run(alpha.sid, "t1")["items"] if "ledger" not in str(i["blockers"])]
    assert ready == [4]
    before = everything(alpha)
    read(alpha)                                        # and nothing more the next time
    assert everything(alpha) == before


def test_a_chapter_added_at_the_end_then_dragged_into_place(alpha):
    read(alpha, 1, 2, 3, 5, 6, 7, 8, 9, 4)
    alpha.client.put(f"/api/series/{alpha.sid}/mapping", json={
        "overrides": [{"project_id": alpha.pid, "index": 9, "global": None}]})
    state = State.load(alpha.dir / "state.json")
    state.update(9, status="validated", source_hash=ch(9, 4).metrics.content_hash)
    state.save(alpha.dir / "state.json")
    for folder in ("chapters", "previous", "audit"):
        (alpha.dir / folder / "chapter-09.md").write_text("English 4", encoding="utf-8")
    (alpha.dir / "variants" / "chapter-09.json").write_text('{"n": 4}')
    (alpha.dir / "story" / "9.json").write_text('{"n": 4}')
    read(alpha, 1, 2, 3, 4, 5, 6, 7, 8, 9)
    assert filed(alpha) == numbers(alpha) == {n: n for n in range(1, 10)}


def test_a_copy_replaced_by_the_real_chapter_moves_nothing(alpha):
    """Tab 5 held chapter 5 again, translated twice; the real one is pasted over it."""
    double = [*tabs(1, 2, 3, 5), ch(5, 5), *[ch(i, n) for i, n in ((6, 7), (7, 8), (8, 9))]]
    state = State.load(alpha.dir / "state.json")
    state.update(5, source_hash=double[3].metrics.content_hash)
    state.save(alpha.dir / "state.json")
    pj.cache_source(alpha.pid, double)
    A._chapter_cache[alpha.pid] = double
    alpha.client.get(f"/api/series/{alpha.sid}/mapping?refresh=true")
    assert numbers(alpha)[5] is None
    before = everything(alpha)
    for _ in range(2):
        read(alpha, 1, 2, 3, 5, 6, 7, 8, 9)
        assert everything(alpha) == before and alpha.pid not in A._tabs_unclear
    assert numbers(alpha) == {1: 1, 2: 2, 3: 3, 4: 5, 5: 6, 6: 7, 7: 8, 8: 9}


def test_a_deleted_tab_an_edited_one_and_a_swap(alpha):
    alpha.doc["now"] = [ch(1, 1), ch(2, 3), ch(3, 5, "고친 글 " * 30), ch(4, 6), ch(5, 8), ch(6, 7), ch(7, 9)]
    read(alpha)
    assert filed(alpha) == {1: 1, 2: 3, 3: 5, 4: 6, 5: 8, 6: 7, 7: 9}
    assert numbers(alpha) == {1: 1, 2: 3, 3: 5, 4: 6, 5: 8, 6: 7, 7: 9}
    (kept,) = realign.backups_root().iterdir()         # the deleted chapter's English
    assert (kept / "before" / "chapters" / "chapter-02.md").read_text() == "English 2"


def test_file_names_follow_when_the_count_reaches_a_hundred(alpha):
    alpha.doc["now"] = [ch(1, 1), *[ch(i, 1000 + i) for i in range(2, 94)],
                        *[ch(93 + k, n) for k, n in enumerate((2, 3, 5, 6, 7, 8, 9), 1)]]
    read(alpha)
    assert filed(alpha) == {1: 1, 94: 2, 95: 3, 96: 5, 97: 6, 98: 7, 99: 8, 100: 9}
    assert (alpha.dir / "chapters" / "chapter-094.md").exists()


def test_nothing_moves_when_the_text_does_not_settle_it(alpha):
    """Two tabs edited and one put in at the same time: which is which is a guess."""
    before = everything(alpha)
    alpha.doc["now"] = [ch(1, 1), ch(2, 91), ch(3, 92), ch(4, 93), *[ch(i, n) for i, n in
                        ((5, 5), (6, 6), (7, 7), (8, 8), (9, 9))]]
    read(alpha)
    assert everything(alpha) == before
    refused = alpha.client.post(f"/api/projects/{alpha.pid}/translate", json={})
    assert refused.status_code == 409 and "rearranged" in refused.text
    assert everything(alpha) == before
    read(alpha, 1, 2, 3, 5, 6, 7, 8, 9)
    assert alpha.pid not in A._tabs_unclear


def test_it_waits_for_work_in_progress(alpha, monkeypatch):
    before = everything(alpha)
    job = types.SimpleNamespace(done=False)
    monkeypatch.setattr(A, "_is_working", lambda pid: not job.done)
    assert read(alpha, 1, 2, 3, 4, 5, 6, 7, 8, 9)["tabs_waiting"]
    assert everything(alpha) == before and len(A._chapter_cache[alpha.pid]) == 8
    assert alpha.client.post(f"/api/projects/{alpha.pid}/translate", json={}).status_code == 409
    job.done = True
    alpha.client.get(f"/api/projects/{alpha.pid}/chapters")
    assert filed(alpha)[9] == 9 and numbers(alpha)[4] == 4


@pytest.mark.parametrize("fails_at", range(1, 13))
def test_an_error_part_way_puts_everything_back(alpha, monkeypatch, fails_at):
    before, mapping, ledger = everything(alpha), numbers(alpha), posting.load_ledger(alpha.sid, "t1")
    real, calls = realign._rename, []

    def rename(src, dst):
        calls.append(src)
        if len(calls) == fails_at and fails_at != 12:
            raise OSError("disk")   # the 11th is the first one of the undoing
        real(src, dst)
    monkeypatch.setattr(realign, "_rename", rename)
    if fails_at > 10:
        monkeypatch.setattr(realign, "_write", lambda p, d, w=realign._write: (
            w(p, d) if p.name == realign.JOURNAL else (_ for _ in ()).throw(OSError("full"))))
    read(alpha, 1, 2, 3, 4, 5, 6, 7, 8, 9)
    assert alpha.pid in A._tabs_unclear
    if fails_at == 11:
        assert realign.recover(alpha.pid)
    assert everything(alpha) == before
    assert (numbers(alpha), posting.load_ledger(alpha.sid, "t1")) == (mapping, ledger)


@pytest.mark.parametrize("stops_at", [1, 2, 5, 10, 11])
def test_a_crash_part_way_is_undone_at_the_next_start(alpha, monkeypatch, stops_at):
    before, mapping = everything(alpha), numbers(alpha)
    real_rename, real_write, real_undo, calls = realign._rename, realign._write, realign._undo, []

    class Crash(BaseException):
        pass

    def step(real):
        def run(a, b):
            if getattr(a, "name", "") != realign.JOURNAL:
                calls.append(a)
                if len(calls) == stops_at:
                    raise Crash
            real(a, b)
        return run
    monkeypatch.setattr(realign, "_rename", step(real_rename))
    monkeypatch.setattr(realign, "_write", step(real_write))
    monkeypatch.setattr(realign, "_undo", lambda work: None)
    with pytest.raises(Crash):
        A._store_reading(alpha.pid, pj.project_config(Config(), pj.get_project(alpha.pid)),
                         tabs(1, 2, 3, 4, 5, 6, 7, 8, 9))
    monkeypatch.setattr(realign, "_rename", real_rename)
    monkeypatch.setattr(realign, "_write", real_write)
    monkeypatch.setattr(realign, "_undo", real_undo)
    assert len(realign.recover()) == 1 and realign.recover() == []
    assert everything(alpha) == before and numbers(alpha) == mapping
    read(alpha, 1, 2, 3, 4, 5, 6, 7, 8, 9)
    assert filed(alpha)[9] == 9


def test_translating_after_a_move_queues_only_the_new_chapter(alpha, monkeypatch):
    queued = []
    monkeypatch.setattr(A, "_enqueue_task", lambda pid, cfg, items, **k: (queued.append(items), {"queued": []})[1])
    alpha.doc["now"] = tabs(1, 2, 3, 4, 5, 6, 7, 8, 9)
    stale = alpha.client.post(f"/api/projects/{alpha.pid}/translate", json={"indices": [5]})
    assert stale.status_code == 409 and "pick them again" in stale.text
    alpha.client.post(f"/api/projects/{alpha.pid}/translate", json={})
    assert [[i[0] for i in items] for items in queued] == [[4]]


def test_what_was_left_in_the_queue_goes_with_its_tab():
    from server.queue_file import QueueFile
    q = QueueFile()
    q.left = {"p": {"name": "N", "items": [(4, False, "translate"), (2, True, "translate")], "saved_at": 0}}
    q.renumber("p", {4: 5}, {2})
    assert q.left["p"]["items"] == [(5, False, "translate")]
