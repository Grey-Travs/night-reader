"""The novel list: links, counts, pictures, and writing a synopsis when there is none."""

import io

from PIL import Image

import server.app as A
import server.posting as posting
import server.projects as pj
import server.setup_novel as setup_novel
from tests.test_today import client, linked, novel  # noqa: F401


def picture(w, h, kind="JPEG"):
    out = io.BytesIO()
    Image.new("RGB", (w, h), "navy").save(out, kind)
    return out.getvalue()


PNG, JPG = picture(30, 40, "PNG"), picture(30, 40)


def rows(client):  # noqa: F811
    return {r["name"]: r for r in client.get("/api/novels").json()["novels"]}


def test_lists_each_novel_once_with_its_counts_and_meiko_page(client):  # noqa: F811
    one, two, alone = novel("Alpha 1", 3, 3), novel("Alpha 2", 2, 1), novel("Beta", 2, 1)
    sid = linked(client, "Alpha", [one, two])
    posting.write_site(sid, "t1", ["Chapter 1", "Chapter 2", "Alpha"])
    got = rows(client)
    assert set(got) == {"Alpha", "Beta"}
    assert (got["Alpha"]["chapters"], got["Alpha"]["on_meiko"]) == (5, 2)
    assert got["Alpha"]["meiko_url"] == "https://meiko.studio/page/x/series/y/"
    assert (got["Beta"]["id"], got["Beta"]["meiko_url"]) == (alone, "")


def test_a_link_must_be_a_novelupdates_page_and_outlives_joining_a_series(client):  # noqa: F811
    pid = novel("Beta", 2, 1)
    for bad in ("https://example.com/series/beta/", "javascript:alert(1)",
                "https://www.novelupdates.com/", "https://www.novelupdates.com.example.com/series/b/"):
        assert client.put(f"/api/novels/{pid}", json={"nu_url": bad}).status_code == 400
    saved = client.put(f"/api/novels/{pid}", json={"nu_url": "http://novelupdates.com/series/beta?pg=2"})
    assert saved.json()["nu_url"] == "https://www.novelupdates.com/series/beta/"
    sid = linked(client, "Beta", [pid])
    assert rows(client)["Beta"]["nu_url"] == "https://www.novelupdates.com/series/beta/"
    assert client.put(f"/api/novels/{sid}", json={"nu_url": ""}).status_code == 200
    assert client.put(f"/api/novels/{pid}", json={"nu_url": ""}).status_code == 404
    assert "https://www.novelupdates.com" not in client.get("/api/novels.csv").text.split("\n")[0]


def test_a_synopsis_saved_here_is_offered_on_today(client):  # noqa: F811
    sid = client.post("/api/series", json={"name": "Alpha", "project_ids": [novel("Alpha 1", 2, 2)]}).json()["id"]
    client.put(f"/api/novels/{sid}", json={"synopsis": "A hook."})
    assert client.get("/api/today").json()["unlinked"][0]["synopsis"] == "A hook."


def test_a_picture_is_known_by_its_bytes_and_replaces_the_last(client):  # noqa: F811
    pid = novel("Beta", 1, 1)
    assert client.get(f"/api/novels/{pid}/picture").status_code == 404
    svg = client.post(f"/api/novels/{pid}/picture", content=b"<svg onload='x'/>", headers={"Content-Type": "image/png"})
    assert svg.status_code == 400
    client.post(f"/api/novels/{pid}/picture", content=PNG)
    assert client.post(f"/api/novels/{pid}/picture", content=JPG).json()["picture"]
    shown = client.get(f"/api/novels/{pid}/picture")
    assert (shown.content, shown.headers["content-type"]) == (JPG, "image/jpeg")
    assert [p.name for p in (pj.PROJECTS_DIR / pid).glob("cover.*")] == ["cover.jpg"]


def test_a_picture_is_cut_to_what_meiko_takes(client):  # noqa: F811
    pid = novel("Beta", 1, 1)
    for size, cut in (((300, 450), (300, 400)), ((300, 427), (300, 400)), ((900, 400), (300, 400)),
                      ((301, 402), (300, 400))):
        client.post(f"/api/novels/{pid}/picture", content=picture(*size))
        assert Image.open(io.BytesIO(client.get(f"/api/novels/{pid}/picture").content)).size == cut
    assert client.post(f"/api/novels/{pid}/picture", content=b"\xff\xd8\xff" + b"0" * 20).status_code == 400
    saved = client.get(f"/api/novels/{pid}/picture?download=true").headers["content-disposition"]
    assert saved == "attachment; filename*=UTF-8''Beta.jpg"


def test_a_picture_stays_when_the_document_joins_a_series(client):  # noqa: F811
    pid = novel("Beta", 1, 1)
    client.post(f"/api/novels/{pid}/picture", content=JPG)
    sid = linked(client, "Beta", [pid])
    assert rows(client)["Beta"]["picture"]
    assert client.get(f"/api/novels/{sid}/picture").content == JPG


def test_a_synopsis_is_written_from_the_first_chapters_and_not_saved(client, monkeypatch):  # noqa: F811
    asked = {}

    def write(_translator, **given):
        asked.update(given)
        return "Written."
    monkeypatch.setattr(setup_novel, "write_blurb", write)
    pid = novel("Beta", 5, 5)
    out = client.post(f"/api/novels/{pid}/synopsis", json={})
    assert out.json() == {"synopsis": "Written."}
    assert asked["opening"].count("Text.") == 3 and not asked["synopsis"]
    assert rows(client)["Beta"]["synopsis"] == ""
    client.post(f"/api/novels/{pid}/synopsis", json={"text": "한국어"})
    assert (asked["synopsis"], asked["opening"]) == ("한국어", "")
    client.post(f"/api/novels/{novel('Gamma', 2, 0)}/synopsis", json={})
    assert "그는 천천히" in asked["opening"]
    assert client.post(f"/api/novels/{novel('Empty', 0, 0)}/synopsis", json={}).status_code == 409
