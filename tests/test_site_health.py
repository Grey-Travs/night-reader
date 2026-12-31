"""The meiko indicator: it speaks up when the site changes, and only then."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server.app as A
import server.site_health as H

EXT = Path(__file__).resolve().parent.parent / "extension"
RECORD = {"id": 1, "uid": "u", "series_uid": "s", "displayName": "Chapter 1",
          "state": "public", "type": "notes", "paid": 0, "coins": 1}


def without(field):
    return {k: v for k, v in RECORD.items() if k != field}


LOOKS = {
    "all well": ({"rows": ["Chapter  1"], "records": [RECORD]}, "ok"),
    "table not on screen": ({"rows": [], "records": [RECORD]}, "ok"),
    "a page of the table": ({"rows": ["Chapter 9", "chapter 1"], "records": [RECORD]}, "ok"),
    "one odd record": ({"rows": [], "records": [without("paid"), RECORD]}, "ok"),
    "table layout": ({"layoutError": "x", "rows": [], "records": [RECORD]}, "changed"),
    "wrong column": ({"rows": ["46", "12"], "records": [RECORD]}, "changed"),
    "field gone": ({"rows": [], "records": [without("coins")]}, "changed"),
    "new form": ({"rows": [], "records": {"items": []}}, "changed"),
    "address gone": ({"rows": [], "readError": "refused it (HTTP 404)"}, "changed"),
    "signed out": ({"rows": [], "readError": "Token not vaild", "signedOut": True}, "signed-out"),
    "a hiccup": ({"rows": [], "readError": "did not answer in time"}, "unknown"),
    "server trouble": ({"rows": [], "readError": "refused it (HTTP 502)"}, "unknown"),
    "no chapters yet": ({"rows": [], "records": []}, "unknown"),
}


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_what_counts_as_a_change():
    script = ("const fs=require('fs');const v=require('vm');const c=v.createContext({});"
              "for(const f of ['titles.js','health.js'])v.runInContext(fs.readFileSync(process.argv[1]+'/'+f,'utf8'),c);"
              "c.L=JSON.parse(fs.readFileSync(0,'utf8'));"
              "console.log(v.runInContext('JSON.stringify(L.map(nrSiteHealth))',c))")
    out = subprocess.run(["node", "-e", script, str(EXT)], capture_output=True, encoding="utf-8",
                         input=json.dumps([look for look, _ in LOOKS.values()]), check=True)
    for (name, (_, want)), got in zip(LOOKS.items(), json.loads(out.stdout)):
        assert got["status"] == want, name
        assert bool(got["problems"]) == (want == "changed"), name


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_a_table_still_showing_the_last_page_is_not_a_change():
    """Seen on the real site: the address changes a second before the table does."""
    script = """
const fs=require('fs'),v=require('vm');const c=v.createContext({});
for(const f of ['titles.js','health.js'])v.runInContext(fs.readFileSync(process.argv[1]+'/'+f,'utf8'),c);
const rec=JSON.parse(process.argv[2]);
const old={rows:['novel','novel'],records:[rec]}, good={rows:['Chapter 1'],records:[rec]}, early={rows:[],readError:'no API token seen yet'};
async function run(seq, left=99){let i=0,waits=0;
  const r=await c.nrSettledHealth(async()=>seq[Math.min(i++,seq.length-1)],()=>i<left,async()=>{waits++});
  return [r&&r.status,i,waits]}
(async()=>console.log(JSON.stringify([await run([old,good]),await run([good]),await run([old]),await run([old],1),await run([early,good])])))()
"""
    out = subprocess.run(["node", "-e", script, str(EXT), json.dumps(RECORD)],
                         capture_output=True, encoding="utf-8", check=True)
    assert json.loads(out.stdout) == [["ok", 2, 1], ["ok", 1, 0], ["changed", 4, 3], [None, 1, 0],
                                      ["ok", 2, 1]]


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_a_tab_left_open_across_a_reload_of_the_extension_says_so():
    """Chrome lists an unread lastError, or a throw nobody caught, as an extension error."""
    source = (EXT / "content.js").read_text(encoding="utf-8")
    ask = source[source.index("function ask("):]
    ask = ask[:ask.index("\n}\n") + 3]
    script = ask + """
let read = 0
const reply = (res, err) => ({ runtime: { id: 'x', get lastError() { read++; return err },
  sendMessage: (m, cb) => cb(res) } })
const go = async (c) => { globalThis.chrome = c; return ask('ping').then((d) => d, (e) => e.message) }
;(async () => console.log(JSON.stringify([await go({}), await go({ runtime: {} }),
  await go(reply(undefined, { message: 'port closed' })), read, await go(reply({ ok: true, data: 7 }))])))()
"""
    out = subprocess.run(["node", "-e", script], capture_output=True, encoding="utf-8", check=True)
    old, old2, lost, read, fine = json.loads(out.stdout)
    assert "refresh this tab" in old and old == old2
    assert "lost contact" in lost and read == 1 and fine == 7
    # Only where it is guarded: anywhere else it throws once the extension is reloaded.
    assert source.count("getManifest()") == 1


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_a_new_novel_can_get_its_first_chapter():
    """An empty novel was refused as "No chapter list on this page", so none could be started."""
    source = (EXT / "content.js").read_text(encoding="utf-8")
    code = source[source.index("function buildQueue("):].split("\n}\n")[0] + "\n}\n"
    script = """
const fs=require('fs'),v=require('vm');const c=v.createContext({});
for(const f of ['titles.js','health.js'])v.runInContext(fs.readFileSync(process.argv[1]+'/'+f,'utf8'),c);
c.table=[];c.scrapeChapterList=()=>c.table;c.readPending=()=>null;
v.runInContext(process.argv[2],c);
const item=(n,b=[])=>({title:'Chapter '+n,global:n,blockers:b});
const plan=(items,count=0)=>({items,site:{count},creating:[]});
const go=(p,site)=>{try{return c.buildQueue(p,{},9,0,site).queue.map((i)=>i.title)}catch(e){return e.message}};
const two=[item(1),item(2)];
const out=[go(plan(two),[]),go(plan(two),null),go(plan(two,5),[]),
  go(plan([item(1,['already posted']),item(2)]),[]),go(plan(two),[{title:'chapter 1'}])];
c.table=[{title:'Chapter 1'}];out.push(go(plan(two),null));
out.push([[[],0],[[],3],[null,0],[undefined,0],[{},0],[[{}],0]].map((a)=>v.runInContext('nrNothingPosted',c)(...a)));
console.log(JSON.stringify(out));
"""
    out = subprocess.run(["node", "-e", script, str(EXT), code], capture_output=True,
                         encoding="utf-8", check=True)
    fresh, unread, known, ledger, resumed, usual, verdicts = json.loads(out.stdout)
    assert fresh == ["Chapter 1", "Chapter 2"] and usual == resumed == ["Chapter 2"]
    assert "No chapter list" in unread and "5 down as posted" in known and "1 down" in ledger
    assert verdicts == [True, False, False, False, False, False]


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_the_list_of_novels_is_not_read_as_chapters():
    source = (EXT / "content.js").read_text(encoding="utf-8")
    code = "".join(source[source.index(f"function {name}("):].split("\n}\n")[0] + "\n}\n"
                   for name in ("scrapeChapterList", "columnIndex"))
    script = """
const v=require('vm');const cell=(t)=>({t});let heads=[],row=[];
const c=v.createContext({label:(e)=>e.t,visible:()=>true,document:{querySelectorAll:(q)=>
  q==='thead th'?heads.map(cell):[{cells:row.map(cell),querySelector:()=>null}]}});
v.runInContext(process.argv[1],c);
const cl={chapter_list:{name_header:'Select All Chapters',state_header:'State',novels_header:'Pinned'}};
const go=(h,r)=>{heads=h;row=r;return c.scrapeChapterList(cl).map((x)=>x.title)};
console.log(JSON.stringify([go(['Title','Type','Views','State','Pinned'],['A novel','Novel','1','Public','']),
  go(['','Select All Chapters','Views','State','Paid'],['','Chapter 1','1','Public',''])]));
"""
    out = subprocess.run(["node", "-e", script, code], capture_output=True, encoding="utf-8", check=True)
    assert json.loads(out.stdout) == [[], ["Chapter 1"]]


def test_the_extension_loads_the_check_before_the_code_that_uses_it():
    scripts = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))["content_scripts"][1]["js"]
    assert scripts.index("titles.js") < scripts.index("health.js") < scripts.index("content.js")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NR_SITE_HEALTH", str(tmp_path / "h.json"))
    return TestClient(A.app, base_url="http://localhost", client=("127.0.0.1", 50000))


def test_a_change_is_told_once_and_cleared_by_a_good_look(client, monkeypatch):
    told = []
    monkeypatch.setattr(A.remote, "notify", lambda *a: told.append(a))
    url = "/api/posting/health"
    assert client.get(url).json()["status"] == "unknown"
    client.post(url, json={"status": "ok"})
    for _ in range(3):
        got = client.post(url, json={"status": "changed", "problems": ["moved"]}).json()
    assert got["problems"] == ["moved"] and got["ok_at"] and len(told) == 1
    assert client.post(url, json={"status": "signed-out"}).json()["status"] == "changed"
    assert client.post(url, json={"status": "ok"}).json()["problems"] == []
    client.post(url, json={"status": "nonsense"})
    assert client.get(url).json()["status"] == "ok"


def test_an_old_answer_is_marked_old(tmp_path, monkeypatch):
    monkeypatch.setenv("NR_SITE_HEALTH", str(tmp_path / "h.json"))
    H.record("ok", [], now=1000.0)
    assert H.load(now=2000.0)["stale"] is False
    assert H.load(now=1000.0 + H.STALE_S + 1)["stale"] is True
