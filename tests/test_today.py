"""New chapters, setting a novel up, the queue's order, archiving, batches of posting."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

import server.app as A
import server.new_chapters as nc
import server.posting as posting
import server.projects as pj
import server.routes.today as today
import server.series as series_mod
import server.setup_novel as setup_novel
import server.tray as tray
from server import remote
from translation_bot import story
from translation_bot.config import Config
from translation_bot.docs_extract import Chapter
from translation_bot.glossary import Glossary, load_pending
from translation_bot.state import STATUS_VALIDATED, State

KO = "그는 천천히 고개를 돌려 나를 바라보았다. "


def tab(i, text=None):
    return Chapter(index=i, title=f"Tab {i}", paragraphs=[] if text == "" else [text or f"{KO}{i}"])


@pytest.fixture
def client(monkeypatch, tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    (tmp_path / "adapters").mkdir()
    (tmp_path / "adapters" / "meiko.toml").write_text(
        '[site]\nname = "meiko"\nlabel = "meiko"\nmax_chars = 100000\n'
        'title_template = "Chapter {n}"\nside_title_template = "Side Stories {n}"\n', encoding="utf-8")
    monkeypatch.setattr(pj, "PROJECTS_DIR", root)
    monkeypatch.setenv("NR_ACTIVITY_SETTINGS", str(tmp_path / "activity.json"))
    monkeypatch.setattr(A, "load_global_config", lambda: Config())
    A._chapter_cache.clear()
    A._offline_projects.clear()
    A._active_job_by_project.clear()
    A._jobs.clear()
    series_mod._invalidate_index()
    yield TestClient(A.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    A._active_job_by_project.clear()
    A._jobs.clear()


def novel(name, total, done, *, doc="d" * 24, side=False, first=1):
    """A Google Doc novel as it sits on disk, with the first ``done`` tabs translated."""
    p = pj.create_project(name, doc + name.replace(" ", ""))
    pid = p["id"]
    chapters = [Chapter(index=i, title=f"Tab {i}", paragraphs=[
        f"노벨 제목 {'외전 ' if side else ''}{i + first - 1}화", f"{name} {KO * 5}{i}"]) for i in range(1, total + 1)]
    pj.cache_source(pid, chapters)
    p["chapter_count"] = total
    pj._write_project(p)
    cfg = pj.project_config(Config(), p)
    cfg.paths.output_dir.mkdir(parents=True, exist_ok=True)
    state = State.load(cfg.paths.state_file)
    for c in chapters[:done]:
        (cfg.paths.output_dir / f"chapter-{c.index:02d}.md").write_text("Text.\n", encoding="utf-8")
        state.update(c.index, status=STATUS_VALIDATED, title=c.title,
                     source_hash=c.metrics.content_hash)
    state.save(cfg.paths.state_file)
    A._chapter_cache[pid] = chapters
    return pid


def linked(client, name, pids, page="y"):
    sid = client.post("/api/series", json={"name": name, "project_ids": pids}).json()["id"]
    client.get(f"/api/series/{sid}/mapping")
    client.post(f"/api/series/{sid}", json={"publish_targets": [{
        "id": "t1", "site": "meiko", "series_url": f"https://meiko.studio/page/x/series/{page}/",
        "free_through": 0, "coin_price": 55}]})
    return sid


# ---- what counts as new -----------------------------------------------------------------

def test_only_unseen_korean_on_an_untranslated_tab_is_new():
    old = [tab(1), tab(2), tab(3)]
    known, made = set(nc.keys(old)), {1: tab(1).metrics.content_hash, 2: tab(2).metrics.content_hash}
    fresh = [tab(1), tab(2, KO + "고침"), tab(3), tab(4), tab(5, ""), tab(6, "English already. " * 9)]
    got = nc.compare(fresh, known, made)
    assert [f["index"] for f in got["new"]] == [4]   # 3 was there before and is the user's to start
    assert got["changed"] == [2]                     # never translated over by itself


def test_a_tab_put_in_the_middle_does_not_queue_moved_chapters():
    old = [tab(1), tab(2)]
    made = {c.index: c.metrics.content_hash for c in old}
    moved = [tab(1), Chapter(2, "New", [KO + "새 글"]), Chapter(3, "Tab 2", tab(2).paragraphs)]
    got = nc.compare(moved, set(nc.keys(old)), made)
    assert got == {"new": [], "changed": [2]}


def test_what_is_found_waits_until_it_stops_changing():
    a, b = [{"index": 4, "key": "k"}], [{"index": 4, "key": "k2"}]
    rec = nc.note_found("p", a, [], now=1000.0)
    assert not nc.settled(rec, a, now=1000.0 + nc.SETTLE - 1)
    assert nc.settled(rec, a, now=1000.0 + nc.SETTLE)
    assert not nc.settled(rec, b, now=9e9)                 # still being pasted
    assert nc.note_found("p", b, [], now=2000.0)["found_at"] == 2000.0
    assert nc.note_found("p", b, [], now=2500.0)["found_at"] == 2000.0


def _look(monkeypatch, fresh_by_name, **kw):
    """Run a real look, with Google and the queue stubbed out."""
    sent, queued = [], []
    monkeypatch.setattr(today, "_docs_service", lambda cfg: object())
    monkeypatch.setattr(today, "_revision", lambda s, d: "")
    monkeypatch.setattr(today, "fetch_document", lambda s, doc_id: doc_id)

    def extract(doc_id, **_):
        return next(v for k, v in fresh_by_name.items() if doc_id.endswith(k))
    monkeypatch.setattr(today, "extract_chapters", extract)

    def refresh(pid, cfg, refresh=False):
        chapters = extract(pj.get_project(pid)["source_doc_id"])
        pj.cache_source(pid, chapters)
        return chapters
    monkeypatch.setattr(A, "get_chapters", refresh)
    monkeypatch.setattr(A, "_enqueue_task", lambda pid, cfg, items, **k: (
        queued.append((pid, items)), {"queued": [i[0] for i in items]})[1])
    monkeypatch.setattr(remote, "notify", lambda *a, **k: sent.append((a, k)))
    asyncio.run(today.look_everywhere(**kw))
    return sent, queued


def test_the_button_takes_new_chapters_in_and_out_of_the_archive(client, monkeypatch):
    pid = novel("Alpha", 2, 2)
    pj.update_project(pid, archived=True)
    fresh = [*pj.load_cached_source(pid), tab(3), tab(4, "")]
    sent, queued = _look(monkeypatch, {"Alpha": fresh}, now=True)
    assert queued == [(pid, [(3, False, A.TASK_TRANSLATE)])]
    assert pj.get_project(pid)["archived"] is False
    assert sent[0][0][1] == "Alpha: 1" and sent[0][1] == {"link": "/today"}
    _, again = _look(monkeypatch, {"Alpha": fresh}, now=True)
    assert again == []


def test_by_itself_it_waits_and_when_told_to_ask_it_only_tells(client, monkeypatch):
    pid = novel("Beta", 1, 1)
    fresh = [*pj.load_cached_source(pid), tab(2)]
    assert _look(monkeypatch, {"Beta": fresh}) == ([], [])
    client.put("/api/activity/settings", json={"new_chapters": "ask"})
    sent, queued = _look(monkeypatch, {"Beta": fresh})
    assert queued == [] and sent[0][0][0] == "New chapters found"
    assert _look(monkeypatch, {"Beta": fresh}) == ([], [])       # says it once
    assert client.get("/api/today").json()["new_chapters"]["found"][0]["count"] == 1


def test_a_novel_nobody_started_and_a_closed_document_are_no_trouble(client, monkeypatch):
    novel("Untouched", 3, 0)
    pid = novel("Gamma", 1, 1)
    _, queued = _look(monkeypatch, {}, now=True)     # the read raises for Gamma
    assert queued == [] and nc.load()["docs"][pid]["error"]
    assert len(nc.load()["docs"]) == 1


# ---- setting a novel up -----------------------------------------------------------------

def test_a_second_part_is_matched_to_its_series_or_its_first_novel(client):
    a, b = novel("Mad Dog", 3, 0), novel("Quiet House", 2, 0)
    sid = linked(client, "Mad Dog", [a])
    got = setup_novel.guess_series("Mad Dog 2")
    assert (got["kind"], got["id"], got["next_chapter"]) == ("series", sid, 4)
    assert setup_novel.guess_series("Quiet House2")["id"] == b
    assert setup_novel.guess_series("Something Else") is None


def test_the_synopsis_settles_names_and_leaves_guesses_to_the_user(client, monkeypatch):
    pid = novel("Delta", 1, 0)
    answer = {"title": "", "premise": "A mage teaches.", "entries": [
        {"korean": "민호", "english": "Minho", "type": "name", "pronoun": "he", "note": "lead", "sure": True},
        {"korean": "제오", "english": "Zeo", "type": "name", "pronoun": "he", "note": "", "sure": False}]}
    monkeypatch.setattr(today, "Translator", lambda *a, **k: type("T", (), {
        "_call": lambda self, *a, **k: (json.dumps(answer), {}, 0.0)})())
    got = today._start_names(pid, "Delta", "줄거리", "")
    assert got["names"] == 1 and got["unsure"] == ["Zeo"]
    d = pj.PROJECTS_DIR / pid
    assert [e.english for e in Glossary.load(d / "glossary.json").entries()] == ["Minho"]
    assert load_pending(d / "glossary_pending.json")[0]["english"] == "Zeo"
    assert story.load_memory(d, 0)["so_far"] == "A mage teaches."


# ---- the queue's order ------------------------------------------------------------------

def test_moving_a_novel_first_brings_the_parts_before_it(client):
    a, b, c = novel("One", 1, 1), novel("Two", 1, 1), novel("Two 2", 1, 1)
    client.post("/api/series", json={"name": "Two", "project_ids": [b, c]})
    for pid in (a, b, c):
        A._jobs[pid] = A.Job(pid, pid)
        A._active_job_by_project[pid] = pid
    assert client.put("/api/queue/order", json={"pids": [c]}).json()["order"] == [b, c, a]
    assert list(A._active_job_by_project) == [b, c, a]


def test_more_novels_run_at_once_when_asked_and_fall_back_when_memory_is_short(client, monkeypatch):
    from server import activity
    free = {"free_mb": 4000, "total_mb": 8000}
    monkeypatch.setattr(activity, "free_memory", lambda: free)
    for i in range(7):
        pid = novel(f"Many{i}", 9, 0)
        job = A._jobs[pid] = A.Job(pid, pid)
        job.pending.extend((n, False, A.TASK_TRANSLATE) for n in range(1, 10))
        A._active_job_by_project[pid] = pid

    def going():
        return sum(not A._must_wait_turn(A._jobs[p]) for p in A._active_job_by_project)
    assert going() == 2
    client.put("/api/activity/settings", json={"novels_at_once": 5})
    assert going() == 5
    free["free_mb"] = 600
    assert going() == 2
    assert client.put("/api/activity/settings", json={"novels_at_once": 40}).status_code == 400
    assert activity.load_settings()["novels_at_once"] == 5


def test_max_runs_as_many_novels_as_memory_has_room_for(client, monkeypatch):
    from server import activity
    free = {"free_mb": 2000, "total_mb": 8000}
    monkeypatch.setattr(activity, "free_memory", lambda: free)
    jobs = []
    for i in range(14):
        pid = novel(f"Max{i}", 9, 0)
        job = A._jobs[pid] = A.Job(pid, pid)
        job.pending.extend((n, False, A.TASK_TRANSLATE) for n in range(1, 10))
        A._active_job_by_project[pid] = pid
        jobs.append(job)

    def going():
        return sum(not A._must_wait_turn(j) for j in jobs)
    assert client.put("/api/activity/settings", json={"novels_at_once": 0}).status_code == 200
    assert activity.load_settings()["novels_at_once"] == 0
    assert going() == 6                      # (2000 - 500) / 250
    # Just started, nothing taken yet: no more are let in on the strength of it.
    for job in jobs[:6]:
        job.current, job.item_started_at = 1, time.time()
    assert going() == 6
    # Settled, and using what they were counted for: still the same six, none sent back.
    for job in jobs[:6]:
        job.item_started_at = time.time() - 120
    free["free_mb"] = 500
    assert going() == 6
    free["free_mb"] = 1000                   # they took less than that, so two more fit
    assert going() == 8
    free["free_mb"] = 100                    # something else took it: fewer next time round
    assert going() == 4
    free["free_mb"] = 7000
    assert going() == activity.MAX_NOVELS
    # Never none, or the queue would wait for ever; and the page can still say when.
    for job in jobs:
        job.current = None
    free["free_mb"] = 50
    assert going() == 2
    jobs[5].hold = {"reason": "turn", "since": 0}
    assert client.get("/api/activity").json()["at_once_now"] == 2
    monkeypatch.setattr(activity, "free_memory", lambda: None)
    assert going() == 2


# ---- posting ----------------------------------------------------------------------------

def test_side_stories_are_counted_in_the_overview(client):
    sid = linked(client, "Sides", [novel("Sides", 3, 2, side=True)])
    got = posting.availability(sid)
    assert (got["ready"], got["side_ready"]) == (0, 2)
    assert client.get("/api/today").json()["ready"][0]["side_ready"] == 2


def test_a_batch_goes_page_by_page_and_one_failure_calls_off_the_rest(client, monkeypatch):
    monkeypatch.setattr(remote, "notify", lambda *a, **k: None)
    sids = [linked(client, n, [novel(n, 1, 1)], page=n) for n in ("Aa", "Bb", "Cc")]
    page = "https://meiko.studio/page/x/series/{}/".format
    got = client.post("/api/posting/batch", json={"sids": sids}).json()
    assert [n["count"] for n in got["novels"]] == [1, 1, 1]
    assert posting.next_page("tab1") == page("Aa")
    assert posting.next_page("tab2") is None                    # one tab at a time
    posting.claim_run(page("Aa"), "tab1")
    assert posting.next_page("tab1") is None                    # not while one is going
    posting.record_progress(sids[0], "t1", "tab1", {"kind": "finished"})
    assert posting.next_page("tab1") == page("Bb")
    posting.claim_run(page("Bb"), "tab1")
    posting.record_progress(sids[1], "t1", "tab1", {"kind": "failed", "title": "x", "error": "no"})
    assert posting.load_run(sids[2], "t1")["state"] == "cancelled"
    assert posting.next_page("tab1") is None


def test_a_batch_that_goes_well_ends_with_one_summary(client, monkeypatch):
    sent = []
    monkeypatch.setattr(remote, "notify", lambda *a, **k: sent.append(a))
    sids = [linked(client, n, [novel(n, 1, 1)], page=n) for n in ("Dd", "Ee")]
    posting.request_batch(sids)
    for sid, name in zip(sids, ("Dd", "Ee")):
        posting.claim_run(f"https://meiko.studio/page/x/series/{name}/", "t")
        for event in ({"kind": "posted", "title": "Chapter 1"}, {"kind": "finished"}):
            assert client.post("/api/posting/progress", json={
                "sid": sid, "target_id": "t1", "token": "t", "event": event}).status_code == 200
    assert sent == [("Posted 2 chapters in 2 novels", "Dd: 1\nEe: 1")]


def test_a_batch_with_one_bad_novel_starts_nothing(client):
    good, bad = linked(client, "Good", [novel("Good", 1, 1)], "g"), linked(client, "Bad", [novel("Bad", 1, 0)], "b")
    assert client.post("/api/posting/batch", json={"sids": [good, bad]}).status_code == 400
    assert posting.load_run(good, "t1") is None


def test_a_single_run_is_never_offered_as_a_page_to_go_to(client):
    sid = linked(client, "Solo", [novel("Solo", 1, 1)])
    posting.request_run(sid, "t1")
    assert posting.next_page("tab") is None


def test_a_posted_part_is_put_away_and_an_unfinished_one_is_not(client):
    a, b = novel("Saga", 1, 1), novel("Saga 2", 2, 1, first=2)
    sid = linked(client, "Saga", [a, b])
    for title in ("Chapter 1", "Chapter 2"):
        posting.record(sid, "t1", {"title": title, "status": "posted"})
    assert today.archive_posted(sid) == ["Saga"]
    assert pj.get_project(a)["archived"] and not pj.get_project(b).get("archived")


def test_a_wrong_price_says_what_it_should_be():
    items = [{"title": "Chapter 5", "global": 5, "paid": True, "coins": 75}]
    row = {"title": "Chapter 5", "paid": False, "coins": 0, "state": "public"}
    assert posting.audit_pricing(items, {"rows": [row]})[0]["should_be"] == 75
    hidden = {**row, "paid": True, "coins": 75, "state": "private"}
    assert posting.audit_pricing(items, {"rows": [hidden]})[0]["should_be"] is None


def test_two_parts_with_the_same_chapter_names_are_both_left_alone(client):
    a, b = novel("Twin", 1, 1), novel("Twin 2", 1, 1)
    sid = linked(client, "Twin", [a, b])
    posting.record(sid, "t1", {"title": "Chapter 1", "status": "posted"})
    assert today.archive_posted(sid) == []


# ---- notices and notes ------------------------------------------------------------------

def test_a_finished_novel_leads_to_posting_and_an_unlinked_one_to_itself(client):
    a, b = novel("Linked", 1, 1), novel("Loose", 1, 1)
    sid = linked(client, "Linked", [a])
    assert today.link_for(a) == f"/posting?sid={sid}" and today.link_for(b) == f"/novel/{b}"


def test_the_box_opens_the_page_only_on_yes():
    import threading
    for answer in (True, False):
        opened, shown = [], threading.Event()

        def show(title, text, *, warning=False, ask=False):
            assert ask and "Open Posting now?" in text
            shown.set()
            return answer
        box = tray.Popups(show=show, gather=0.01, open_page=opened.append)
        box.add("Finished: N", "2 chapters", "/posting?sid=1")
        assert shown.wait(5)
        box.add("x", "y", "/posting?sid=1")   # handled after the first, so it is done by then
        shown.clear()
        assert shown.wait(5)
        assert bool(opened) is answer


def test_the_morning_summary_goes_once_a_day(client, monkeypatch):
    novel("Morning", 2, 2)
    sent = []
    monkeypatch.setattr(remote, "notify", lambda *a, **k: sent.append(a))
    client.put("/api/activity/settings", json={"morning_hour": today.datetime.now().hour})
    asyncio.run(today._maybe_good_morning())
    asyncio.run(today._maybe_good_morning())
    assert len(sent) == 1 and "2 chapters translated" in sent[0][1]


def test_notes_are_kept_and_shown(client):
    pid = novel("Noted", 1, 1)
    client.post(f"/api/projects/{pid}", json={"notes": "posts on Fridays"})
    assert client.get("/api/today").json()["notes"][0]["notes"] == "posts on Fridays"
    client.post(f"/api/projects/{pid}", json={"notes": ""})
    assert client.get("/api/today").json()["notes"] == []


# ---- a new novel's page on meiko ---------------------------------------------------------

def test_a_new_page_needs_its_price_and_links_to_the_real_one(client):
    pid = novel("Fresh", 1, 1)
    body = {"pid": pid, "title": "Fresh", "synopsis": "Words."}
    assert client.post("/api/meiko-pages", json=body).status_code == 422
    sid = client.post("/api/meiko-pages", json={**body, "free_through": 5, "coin_price": 55}).json()["sid"]
    assert client.get("/api/meiko-pages").json()["pages"][0]["title"] == "Fresh"
    link = "https://meiko.studio/page/x/series/new"
    assert client.post("/api/meiko-pages/link", json={"sid": sid, "url": "https://evil.test/page/x/series/new"}).status_code == 400
    assert client.post("/api/meiko-pages/link", json={"sid": sid, "url": link + "?tab=1"}).status_code == 200
    target = series_mod.get_series(sid)["publish_targets"][0]
    assert (target["series_url"], target["free_through"], target["coin_price"]) == (link + "/", 5, 55)
    assert client.get("/api/meiko-pages").json()["pages"] == []
    assert series_mod.load_mapping(sid), "posting refuses a novel whose chapters aren't numbered"


def test_a_novel_already_on_meiko_is_connected_not_made_again(client):
    from server import importing
    alone, new, away, twice = (novel(n, 3, 3) for n in ("Pop Star!", "Brand New", "Put Away", "Same"))
    pj.update_project(away, archived=True)
    known = client.post("/api/series", json={"name": "The Cat\u2019s Way", "project_ids": [novel("The Cat's Way", 2, 2)]}).json()["id"]
    linked(client, "Taken", [novel("Taken", 1, 1)], page="u9")
    importing.write_catalogue([{"uid": f"u{i}", "name": n} for i, n in enumerate(
        ["Pop star!", "The Cat's Way", "Put Away", "Same", "Same"])] + [{"uid": "u9", "name": "Taken"}], studio_uid="x")
    rows = {r["sid"] or r["pid"]: r["match"] for r in client.get("/api/today").json()["unlinked"]}
    assert rows == {alone: {"name": "Pop star!", "url": "https://meiko.studio/page/x/series/u0/"},
                    known: {"name": "The Cat's Way", "url": "https://meiko.studio/page/x/series/u1/"},
                    away: {"name": "Put Away", "url": "https://meiko.studio/page/x/series/u2/"},
                    new: None, twice: None}
    assert client.post("/api/meiko-pages/connect", json={"pid": new}).status_code == 409
    sid = client.post("/api/meiko-pages/connect", json={"pid": alone}).json()["sid"]
    assert client.post("/api/meiko-pages/connect", json={"pid": alone}).status_code == 409
    today = client.get("/api/today").json()
    assert alone not in [r["pid"] for r in today["unlinked"]]
    # Connected, but not offered as ready, and a run is refused, until it has a price.
    assert today["unpriced"] == [{"sid": sid, "name": "Pop star!", "read": False}]
    assert sid not in [r["sid"] for r in today["ready"]]
    assert "coin price" in str(client.post("/api/posting/run", json={"sid": sid}).json()["detail"])
    target = series_mod.get_series(sid)["publish_targets"][0]
    client.post(f"/api/series/{sid}", json={"publish_targets": [{**target, "coin_price": 75}]})
    today = client.get("/api/today").json()
    assert today["unpriced"] == [] and sid in [r["sid"] for r in today["ready"]]


def test_the_character_sheet_uses_the_settled_spelling(client):
    pid = novel("Cast", 1, 1)
    d = pj.PROJECTS_DIR / pid
    story.save_memory(d, 1, {"so_far": "x", "cast": [
        {"korean": "제오", "english": "Jeo", "pronoun": "she", "relations": "", "register": ""}]})
    g = Glossary.load(d / "glossary.json")
    from translation_bot.glossary import GlossaryEntry
    g.add(GlossaryEntry(korean="제오", english="Zeo", type="name", pronoun="he"))
    g.save(d / "glossary.json", d / "glossary.md")
    got = client.get(f"/api/projects/{pid}/cast").json()
    assert (got["chapter"], got["cast"][0]["english"], got["cast"][0]["pronoun"]) == (1, "Zeo", "he")


def test_the_extension_picks_the_right_boxes_and_only_wrong_prices():
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("needs Node")
    ext = Path(A.__file__).resolve().parent.parent / "extension" / "newpage.js"
    out = subprocess.run(["node", "-e", """
      const { nrFormField: f, nrPriceFixes: p } = require(process.argv[1])
      const site = { a: { paid: 0, coins: 1 }, b: { paid: 1, coins: 55 }, c: { paid: 1, coins: 5 } }
      const audit = [['a', 55], ['b', 55], ['c', 0], ['gone', 55], ['a', null]]
        .map(([title, should_be]) => ({ title, should_be }))
      console.log(JSON.stringify([
        ['Series Title', 'Description', 'Chapter name', 'Search by name', 'Author name'].map(f),
        p(audit, (t) => site[t]).map((x) => [x.title, x.now, x.to])]))
    """, str(ext)], capture_output=True, encoding="utf-8", check=True).stdout
    assert json.loads(out) == [["title", "synopsis", None, None, None], [["a", 0, 55], ["c", 5, 0]]]


def test_activity_shows_what_is_being_posted_and_what_waits(client):
    one = linked(client, "Alpha", [novel("Alpha 1", 4, 4)], "a")
    two = linked(client, "Beta", [novel("Beta 1", 2, 2)], "b")
    assert client.get("/api/activity").json()["posting"] == []
    assert not tray.jobs_running()
    client.post("/api/posting/batch", json={"sids": [one, two]})
    claimed = posting.claim_run("https://meiko.studio/page/x/series/a/", "tok")
    for n in (1, 2):
        posting.record_progress(one, "t1", "tok", {"kind": "posted", "title": f"Chapter {n}"})
    posting.record_progress(one, "t1", "tok", {"kind": "current", "title": "Chapter 3"})
    first, second = client.get("/api/activity?brief=true").json()["posting"]
    assert (first["name"], first["state"], first["current"]) == ("Alpha", "running", "Chapter 3")
    assert (first["posted"], first["total"]) == (2, claimed["progress"]["total"])
    assert (second["name"], second["state"]) == ("Beta", "queued")
    assert second["eta"] > first["eta"]
    assert tray.jobs_running() == 1
    posting.record_progress(one, "t1", "tok", {"kind": "failed", "title": "Chapter 3", "error": "Refused"})
    (stopped,) = client.get("/api/activity").json()["posting"]  # Beta was called off with it
    assert (stopped["state"], stopped["error"]) == ("failed", "Refused")
    run = posting.load_run(one, "t1")
    run["heartbeat_at"] = "2026-01-01T00:00:00+00:00"
    posting._write_json(posting.run_path(one, "t1"), run)
    assert client.get("/api/activity").json()["posting"] == []
