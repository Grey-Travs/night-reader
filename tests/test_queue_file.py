"""The queue survives a crash: what was waiting is offered again, and nothing twice."""

import time

import pytest
from fastapi.testclient import TestClient

import server.app as A
import server.projects as pj
import server.queue_file as Q
from translation_bot.config import Config
from translation_bot.state import State

T = A.TASK_TRANSLATE


@pytest.fixture
def client(monkeypatch, tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setattr(pj, "PROJECTS_DIR", root)
    monkeypatch.setenv("NR_ACTIVITY_SETTINGS", str(tmp_path / "activity.json"))
    monkeypatch.setattr(A, "load_global_config", lambda: Config())
    monkeypatch.setattr(A, "_queue", Q.QueueFile())
    # Queue the work, but never run it: a worker would call Claude.
    monkeypatch.setattr(A, "_spawn_worker", lambda pid, cfg, job: (
        A._jobs.__setitem__(job.id, job), A._active_job_by_project.__setitem__(pid, job.id)))
    A._chapter_cache.clear()
    A._offline_projects.clear()
    yield TestClient(A.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    A._jobs.clear()
    A._active_job_by_project.clear()


def novel(client):
    return client.post("/api/projects/text", json={
        "name": "N", "text": "하나.\n---\n둘.\n---\n셋.\n---\n넷.", "split_mode": "separator"}).json()["id"]


def crash():
    """The process is gone: no jobs, and a new one reads what is on disk."""
    A._save_queue()
    A._jobs.clear()
    A._active_job_by_project.clear()
    A._queue = Q.QueueFile()
    A._queue.open()


def running(pid, items, current=None):
    job = A.Job("j-" + pid, pid)
    job.enqueue(items)
    if current:
        job.current, job.force, job.kind = current
    A._jobs[job.id] = job
    A._active_job_by_project[pid] = job.id
    return job


def left(client):
    return client.get("/api/activity").json()["left_over"]


def test_what_was_waiting_comes_back_and_can_be_carried_on_with(client):
    pid = novel(client)
    running(pid, [(2, False, T), (3, True, A.TASK_RESOLVE)], current=(1, True, T))
    crash()
    assert left(client) == [{"pid": pid, "name": "N", "count": 3, "indices": [1, 2, 3]}]
    assert client.post(f"/api/queue/left-over/{pid}/resume").json()["queued"] == [1, 2, 3]
    job = next(iter(A._jobs.values()))
    assert job.snapshot_pending() == [(1, True, T), (2, False, T), (3, True, A.TASK_RESOLVE)]
    assert left(client) == []


def test_the_chapter_that_finished_as_it_went_down_is_not_done_again(client):
    pid = novel(client)
    running(pid, [(2, False, T)], current=(1, True, T))
    A._save_queue()
    cfg = pj.project_config(Config(), pj.get_project(pid))
    time.sleep(0.02)
    state = State.load(cfg.paths.state_file)
    state.update(1, status="validated")
    state.save(cfg.paths.state_file)
    crash_without_saving = Q.QueueFile()
    crash_without_saving.open()
    A._jobs.clear()
    A._queue = crash_without_saving
    assert left(client)[0]["indices"] == [2]


def test_a_second_crash_before_continuing_still_keeps_it(client):
    pid = novel(client)
    running(pid, [(2, False, T)])
    crash()
    crash()
    assert left(client)[0]["indices"] == [2]


def test_stop_and_a_normal_finish_leave_nothing_behind(client):
    pid = novel(client)
    job = running(pid, [(2, False, T)], current=(1, False, T))
    A._save_queue()
    client.post(f"/api/projects/{pid}/translate/cancel", json={"stop_current": True})
    crash()
    assert left(client) == []
    job = running(pid, [(2, False, T)])
    A._save_queue()
    job.drain()
    job.done = True
    crash()
    assert left(client) == []


def test_pages_are_not_kept_as_chapters(client):
    pid = novel(client)
    running(pid, [(5, False, A.TASK_OCR), (2, False, T)])
    crash()
    assert left(client)[0]["indices"] == [2]


def test_not_now_and_a_deleted_novel_drop_off_the_list(client):
    first, second = novel(client), novel(client)
    for pid in (first, second):
        running(pid, [(2, False, T)])
    crash()
    assert client.post(f"/api/queue/left-over/{first}/dismiss").json()["dismissed"]
    client.delete(f"/api/projects/{second}")
    assert left(client) == []
    assert client.post(f"/api/queue/left-over/{first}/resume").status_code == 404
    crash()
    assert left(client) == []


def test_it_is_written_only_when_it_changes_and_junk_is_ignored(tmp_path):
    q = Q.QueueFile()
    q.open()
    assert not q.save({}) and not Q.path().exists()
    live = {"p": {"name": "N", "items": [(1, False, T)]}}
    assert q.save(live) and not q.save(live) and q.save({})
    Q.path().write_text('{"novels": {"p": {"items": [[1, 2], "x", [1, false, "translate"]]}, "q": 3}}')
    assert Q.QueueFile().open()["p"]["items"] == [(1, False, "translate")]
    Q.path().write_text("{broken")
    assert Q.QueueFile().open() == {}


def test_a_real_start_and_close_saves_the_queue(client, monkeypatch):
    pid = novel(client)
    with TestClient(A.app, base_url="http://localhost", client=("127.0.0.1", 50000)):
        running(pid, [(2, False, T)])
    A._jobs.clear()
    A._queue = Q.QueueFile()
    assert list(A._queue.open()) == [pid]
