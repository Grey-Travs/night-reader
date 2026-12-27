"""The weekly backup: complete, checked, never in the way, and loud when it fails."""

import json
import zipfile

import pytest
from fastapi.testclient import TestClient

import server.app as A
import server.auto_backup as B
import server.remote as R

DAY = B.DAY
NOW = 1_800_000_000.0


@pytest.fixture
def place(tmp_path, monkeypatch):
    root = tmp_path / "night-reader"
    for name, text in {
        "projects/abc/project.json": "{}", "projects/abc/chapters/chapter-01.md": "Hello “you”",
        "series/s1/series.json": "{}", "token.json": "secret", ".git/HEAD": "ref",
        "web/src/a.js": "1", "web/dist/b.js": "2", "web/node_modules/x/c.js": "3",
        ".venv/d.py": "4", "logs/e.log": "5", "server/__pycache__/f.pyc": "6",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(B, "ROOT", root)
    monkeypatch.setenv("NR_BACKUP_SETTINGS", str(tmp_path / "backup.json"))
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(B.tempfile, "tempdir", str(temp))
    (tmp_path / "drive").mkdir()
    folder = tmp_path / "drive" / "Backups"
    B.update({"on": True, "folder": str(folder)})
    return root, folder, temp


def zips(folder):
    return sorted(p.name for p in folder.iterdir() if p.suffix == ".zip")


def test_a_backup_has_everything_that_cannot_be_rebuilt(place):
    _, folder, temp = place
    last = B.run(now=NOW)
    with zipfile.ZipFile(last["file"]) as z:
        names = set(z.namelist())
        assert z.read("night-reader/projects/abc/chapters/chapter-01.md").decode() == "Hello “you”"
    assert names == {f"night-reader/{n}" for n in (
        "projects/abc/project.json", "projects/abc/chapters/chapter-01.md",
        "series/s1/series.json", "token.json", ".git/HEAD", "web/src/a.js")}
    assert last["novels"] == 1
    assert (folder / "RESTORE.txt").exists()
    assert list(temp.iterdir()) == [] and not list(folder.glob("*.part"))


def test_only_the_newest_are_kept_and_nothing_else_is_touched(place):
    _, folder, _ = place
    B.update({"keep": 2})
    folder.mkdir(exist_ok=True)
    (folder / "my own.zip").write_text("mine")
    for day in range(4):
        B.run(now=NOW + day * DAY)
    kept = zips(folder)
    assert "my own.zip" in kept and len(kept) == 3
    assert B.load()["last"]["file"].endswith(kept[-1])


def test_a_failure_keeps_the_old_backups_and_is_remembered(place, monkeypatch):
    _, folder, temp = place
    B.run(now=NOW)
    before = zips(folder)

    def broken(*a, **k):
        raise OSError("disk trouble")
    monkeypatch.setattr(B, "write_zip", broken)
    B.update({"keep": 1})
    with pytest.raises(B.BackupFailed, match="disk trouble"):
        B.run(now=NOW + 9 * DAY)
    assert zips(folder) == before and list(temp.iterdir()) == []
    last = B.load()["last"]
    assert last["ok_at"] == NOW and last["error"] == "disk trouble"


def test_a_missing_drive_is_said_plainly_not_made_up(place, tmp_path):
    with pytest.raises(ValueError, match="Drive is open"):
        B.update({"folder": str(tmp_path / "gone" / "Backups")})
    assert not (tmp_path / "gone").exists()
    with pytest.raises(ValueError, match="outside"):
        B.update({"folder": str(B.ROOT / "projects")})


def test_when_one_is_due():
    conf = {"on": True, "every_days": 7, "keep": 4, "folder": "x", "last": {"ok_at": NOW}}
    assert not B.due(conf, NOW + 6 * DAY, busy=False)
    assert B.due(conf, NOW + 7 * DAY, busy=False)
    assert not B.due(conf, NOW + 8 * DAY, busy=True), "a translation is running"
    assert B.due(conf, NOW + 9 * DAY, busy=True), "but it doesn't wait forever"
    assert not B.due({**conf, "on": False}, NOW + 99 * DAY, busy=False)
    assert B.due({**conf, "last": {}}, NOW, busy=False)
    assert not B.due({**conf, "last": {}}, NOW, busy=True)
    failed = {**conf, "last": {"ok_at": NOW, "failed_at": NOW + 8 * DAY}}
    assert not B.due(failed, NOW + 8 * DAY + 60, busy=False), "not again straight away"


def test_a_failure_is_told_once_a_day(place, monkeypatch):
    told = []
    keeper = B.Keeper(lambda: False, lambda *a: told.append(a))
    monkeypatch.setattr(B, "write_zip", lambda *a: (_ for _ in ()).throw(OSError("full")))
    for hours in (0, 4, 8, 25):
        keeper.tick(NOW + hours * 3600)
    assert len(told) == 2 and "full" in told[0][1]


def test_damaged_settings_fall_back_to_off(place):
    B.settings_path().write_text("{not json", encoding="utf-8")
    assert B.load()["on"] is False
    B.settings_path().write_text(json.dumps({"on": 1, "keep": 999}), encoding="utf-8")
    assert B.load()["on"] is False and B.load()["keep"] == 20


def test_the_settings_page_can_change_it_and_run_one(place):
    client = TestClient(A.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    assert client.post("/api/auto-backup", json={"keep": 3}).json()["keep"] == 3
    assert client.post("/api/auto-backup", json={"keep": 0}).status_code == 400
    done = client.post("/api/auto-backup/run").json()
    assert done["last"]["novels"] == 1 and done["running"] is False
    assert client.get("/api/auto-backup").json()["last"]["ok_at"]


def test_the_phone_cannot_choose_where_the_keys_are_copied(place, monkeypatch):
    monkeypatch.setattr(R, "load", lambda: {**R._DEFAULTS, "enabled": True, "token": "k" * 32})
    phone = TestClient(A.app, base_url="http://localhost", client=("100.64.0.9", 50000))
    for url in ("/api/auto-backup", "/api/auto-backup/run"):
        assert phone.post(url, json={}, params={"k": "k" * 32}).status_code == 403
