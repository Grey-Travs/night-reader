"""FastAPI backend for the Translation Bot — multi-novel.

Each novel is a project (``projects/<id>/``) with its own glossary, state, and
outputs. The shared Google/Claude logins and default model/validation settings
live in the global ``config.toml``. Long-running translation streams progress over
Server-Sent Events.

Run from the project root:  uvicorn server.app:app --port 8000
"""

from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import os
import re
import shutil
import socket
import threading
import time
import unicodedata
import urllib.parse
import uuid
import zipfile
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware

from translation_bot import meaning as meaning_mod
from translation_bot import ocr
from translation_bot import state as state_mod
from translation_bot.atomic import atomic_write_text
from translation_bot.config import Config
from translation_bot.docs_extract import (
    Chapter, ChapterMetrics, extract_chapters, fetch_document, hangul_fraction,
)
from translation_bot.epub import build_epub
from translation_bot.ocr_join import propose_join
from translation_bot.paragraphs import (
    align_korean,
    check_paragraph_result,
    korean_window,
    locate_block,
    splice_block,
    split_blocks,
)
from translation_bot.glossary import (
    VALID_TYPES,
    Glossary,
    GlossaryEntry,
    glossary_lock,
    load_pending,
    normalize_pronoun,
    save_pending,
)
from translation_bot import google_auth
from translation_bot.google_auth import build_docs_service, get_credentials, load_saved_credentials
from translation_bot.pipeline import (
    chapter_filename,
    current_translation,
    fix_pronouns_chapter,
    previous_chapter_path,
    process_chapter,
    read_audit_translation,
    repair_chapter,
    stripped_chapter,
    write_chapter_file,
)
from translation_bot.sanitize import (
    find_leaks, korean_fraction, remove_snippets, strip_export_footer, strip_reasoning,
    strip_source_header,
)
from translation_bot.state import State
from translation_bot.text_source import split_text_into_chapters
from translation_bot.translator import (
    RateLimitedError,
    StreamHooks,
    TranslationAborted,
    Translator,
    TranslatorError,
)
from translation_bot.validate import validate_translation

from . import auto_backup
from . import autostart
from . import console
from . import docexport as doc_export
from . import errors
from .locks import file_lock
from . import ocr_build
from . import glossary_merge
from . import hands_free
from . import importing
from . import intake
from . import activity
from . import completion
from . import keep_awake
from . import pages as pages_mod
from . import pdf_pages
from . import posting
from . import queue_file
from . import quick_look
from . import remote
from . import projects as pj
from . import series as series_mod
from . import site_health
from . import stats as stats_mod
from . import telegram_bot
from . import variants as variants_mod
from .bulk import MAX_ROWS, MAX_UNTYPED, prepare_bulk_rows, split_flat
from translation_bot.textsplit import SEP_RE

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.toml"
CLAUDE_CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
DIST_DIR = PROJECT_ROOT / "web" / "dist"
# Only so the app can hand out a link to ITSELF for a phone to open. launch.py
# serves on 8000; an override exists for anyone running uvicorn by hand.
PORT = int(os.environ.get("NR_PORT") or 8000)

# The loop the app is serving on, for threads that need to hand work back to it. They
# can't use anyio's from_thread helpers, which only work from threads anyio started.
# None whenever the app isn't serving, and anything that would use it then does nothing.
_LOOP: asyncio.AbstractEventLoop | None = None


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _LOOP
    _LOOP = asyncio.get_running_loop()
    # No job survives a restart, so a page the last run left queued or mid-read is
    # waiting for work that will never come. Hand those back before serving anything.
    await run_in_threadpool(_release_stranded_pages)
    await run_in_threadpool(_queue.open)
    # Then carry on with what the phone sent, without holding up the first request.
    background = [asyncio.ensure_future(_keep_queue_file()),
                  asyncio.ensure_future(_resume_hands_free()),
                  asyncio.ensure_future(_hands_free_watchdog()),
                  asyncio.ensure_future(_hosts_watch())]
    keeper = keep_awake.KeepAwake(_work_pending, kernel32=keep_awake.windows_kernel32())
    keeper.start()
    backups = auto_backup.Keeper(jobs_running, remote.notify)
    backups.start()
    # The Telegram bot, when one is set up. It asks Telegram for messages on threads of
    # its own, so nothing here waits on it.
    await run_in_threadpool(telegram_bot.start)
    try:
        yield
    finally:
        for task in background:
            task.cancel()
        _save_queue()  # what is running now is about to be cut off
        backups.stop()
        _drop_all_hands_free_timers()
        keeper.stop()
        telegram_bot.stop()
        _LOOP = None


app = FastAPI(title="Korean Web-Novel Translation Bot", lifespan=_lifespan)


# The names this app answers to, for the Host check. The tailnet name is only known once
# Tailscale is connected, and read once at startup, an app started before it — which
# starting with Windows makes likely — refused the phone until it was restarted. So the
# list catches up: a name not on it makes the check look again, at most every 30 seconds
# and off the event loop (it runs the tailscale command), and it is looked at every few
# minutes regardless.
_HOSTS_RECHECK_S = 30.0
_HOSTS_EVERY_S = 300.0
_hosts: dict = {"list": remote.allowed_hosts(), "looked": time.monotonic()}


def _host_allowed(host: str, allowed: list[str]) -> bool:
    return any(host == p or (p.startswith("*") and host.endswith(p[1:])) for p in allowed)


async def _refresh_hosts() -> None:
    _hosts["looked"] = time.monotonic()
    _hosts["list"] = list(await run_in_threadpool(remote.allowed_hosts))


async def _hosts_watch() -> None:
    while True:
        await asyncio.sleep(_HOSTS_EVERY_S)
        try:
            await _refresh_hosts()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — the list it had still stands
            pass


class _LiveHosts(TrustedHostMiddleware):
    """TrustedHostMiddleware whose list is _hosts, kept up to date as above. Still a
    whitelist, never "*": it is what stands between a DNS-rebinding page and a library
    that trusts loopback."""

    def __init__(self, app):
        super().__init__(app, allowed_hosts=_hosts["list"])

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            host = Headers(scope=scope).get("host", "").split(":")[0]
            if (host and not _host_allowed(host, _hosts["list"])
                    and time.monotonic() - _hosts["looked"] > _HOSTS_RECHECK_S):
                await _refresh_hosts()
            self.allowed_hosts = _hosts["list"]
            self.allow_any = False
        await super().__call__(scope, receive, send)

# This API acts on local data and has no accounts, so loopback binding IS its
# authentication. TrustedHost rejects foreign Host headers (DNS-rebinding defense); CORS
# is limited to the local dev origins (in production, frontend + API are same-origin).
#
# remote.allowed_hosts() returns exactly the two loopback names until "use from your phone"
# is switched on, at which point it adds this machine's own names and addresses - and
# removes them again when it is switched off. The Host check stays a whitelist either way;
# it is never opened to "*", because it is the only thing standing between a DNS-rebinding
# page and a library that trusts loopback. See server/remote.py.
app.add_middleware(_LiveHosts)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173", "http://127.0.0.1:5173",
        "http://localhost:8000", "http://127.0.0.1:8000",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- reaching this app from a phone ----------------------------------------
#
# Everything below loopback is unauthenticated on purpose: this API acts on local files and
# being bound to 127.0.0.1 IS the authentication. Starting a posting run from a phone needs
# the interface reachable from elsewhere, which retires that arrangement, so a token takes
# over the moment a request does not come from this machine.
#
# Loopback is left exactly as it was. That is the path that works today - the desktop app,
# the Vite dev proxy, and the browser extension's service worker all speak to
# localhost:8000 - and none of them should acquire a way to break.
#
# Added LAST, so it is the outermost middleware and the cheapest, most important check runs
# first. Note this does not weaken the Host check below it: a DNS-rebinding page's requests
# arrive FROM loopback and so skip the token, and TrustedHostMiddleware is what stops them.


@app.middleware("http")
async def _remote_gate(request: Request, call_next):
    client = request.client.host if request.client else None
    if remote.is_loopback(client):
        return await call_next(request)

    doc = remote.load()
    if not doc["enabled"]:
        return JSONResponse(status_code=403, content={"detail": errors.as_dict(
            errors.Explained(
                code="remote-disabled",
                title="This app is only reachable from the computer it runs on.",
                what=("Something outside this machine asked for a page. Night Reader acts "
                      "on local files and has no accounts, so it answers only the computer "
                      "it runs on until told otherwise."),
                fixes=["On that computer, open Settings and switch on 'Use from your "
                       "phone', then open the link it gives you."],
                status=403))})

    supplied = remote.token_from_request(
        request.headers, request.cookies, request.query_params)
    if not remote.token_matches(supplied, doc["token"]):
        return JSONResponse(status_code=403, content={"detail": errors.as_dict(
            errors.Explained(
                code="remote-token",
                title="That link is missing its access key.",
                what=("Reaching Night Reader from another device needs the key from its "
                      "Settings page. Without it the request is refused."),
                fixes=["On the computer running Night Reader, open Settings and copy the "
                       "phone link - it has the key in it.",
                       "If you changed the key recently, the old link stopped working and "
                       "you need the new one."],
                status=403))})

    response = await call_next(request)
    # Arrived in the query string, so plant it. This is what makes the phone need the link
    # ONCE rather than the frontend having to carry an auth header on every request - which
    # in turn is why no frontend code knows this exists and none of it can get it wrong.
    if request.query_params.get(remote.TOKEN_QUERY):
        # Secure only when this request itself came over https. Unconditional would be
        # wrong: the plain-http tailnet link is still a supported way in, and a Secure
        # cookie is simply not stored over http -- the phone would silently go back to
        # needing ?k= on every request, which is the one thing the cookie exists to avoid.
        #
        # What this does NOT do is give the cookie port isolation. Nothing can: RFC 6265
        # sec 8.5 says plainly that "cookies do not provide isolation by port", so a token
        # set on host:8443 is sent to host:443 as well. While this app shares a hostname
        # with another, that other app receives this key on every request the phone makes
        # to it. The only real fix is a hostname of our own; this just stops the key also
        # going out in clear text.
        response.set_cookie(
            remote.TOKEN_COOKIE, doc["token"], max_age=remote.COOKIE_MAX_AGE,
            httponly=True, secure=request.url.scheme == "https",
            samesite="lax", path="/")
    return response


class RemoteSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    # Replace the key. Only from the computer itself: doing it from the phone would revoke
    # the link that phone is holding.
    rotate: bool | None = None
    notify_url: str | None = None
    extra_hosts: list[str] | None = None


def _remote_state(request: Request) -> dict:
    """What the Settings page needs, minus anything a remote caller should not be handed.

    The key and the link containing it are shown only to the computer itself. A phone that
    is already connected has no need for them, and a page open on a phone is a page that
    can be over someone else's shoulder.
    """
    doc = remote.load()
    local = remote.is_loopback(request.client.host if request.client else None)
    state = {
        "enabled": doc["enabled"],
        "has_token": bool(doc["token"]),
        "notify_url": doc["notify_url"],
        "extra_hosts": doc["extra_hosts"],
        "hostname": socket.gethostname(),
        "addresses": remote.addresses(PORT),
        "local": local,
    }
    if local:
        state["token"] = doc["token"]
        state["phone_url"] = remote.phone_url(PORT)
        # Only on the computer, and only when the feature is on: this shells out to the
        # Tailscale CLI twice, which is not something to do on every poll from a phone.
        if doc["enabled"]:
            serve = remote.serve_state(PORT)
            # Built here rather than inside serve_state, which is a pure detector and
            # has no business knowing the key. Empty until something is served over
            # https, which is exactly when the UI has no link to offer either.
            serve["phone_url"] = remote.phone_link(serve["https_url"])
            state["serve"] = serve
    return state


@app.get("/api/remote")
def get_remote(request: Request) -> dict:
    return _remote_state(request)


@app.post("/api/remote")
def set_remote(request: Request, body: RemoteSettings) -> dict:
    local = remote.is_loopback(request.client.host if request.client else None)
    doc = remote.load()
    if body.rotate:
        if not local:
            raise HTTPException(403, "Change the access key on the computer itself - doing "
                                     "it from here would cut this device off.")
        doc["token"] = remote.new_token()
    if body.enabled is not None:
        doc["enabled"] = bool(body.enabled)
        # Switching it on with no key would mean "reachable, and nothing to prove", so the
        # key is created here rather than left for a second step somebody could skip.
        if doc["enabled"] and not doc["token"]:
            doc["token"] = remote.new_token()
    if body.notify_url is not None:
        url = body.notify_url.strip()
        if url and not url.startswith(("http://", "https://")):
            raise HTTPException(400, "A notification address should start with http:// or "
                                     "https://.")
        doc["notify_url"] = url
    if body.extra_hosts is not None:
        doc["extra_hosts"] = [h.strip() for h in body.extra_hosts if h.strip()]
    remote.save(doc)
    return _remote_state(request)


class TelegramSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str | None = None
    notify: bool | None = None


def _is_local(request: Request) -> bool:
    return remote.is_loopback(request.client.host if request.client else None)


@app.get("/api/telegram")
async def get_telegram(request: Request) -> dict:
    return await run_in_threadpool(telegram_bot.status, _is_local(request))


@app.post("/api/telegram")
async def set_telegram(request: Request, body: TelegramSettings) -> dict:
    """The bot's token, and whether notices go to the chat too. The token is the key to
    the bot, so it is set only on the computer itself and never handed back."""
    local = _is_local(request)
    if body.token is not None:
        if not local:
            raise HTTPException(403, "The bot's token can only be changed on the computer itself.")
        try:
            await run_in_threadpool(telegram_bot.save_token, body.token.strip())
        except telegram_bot.Refused as exc:
            raise HTTPException(exc.status, exc.message)
    if body.notify is not None:
        await run_in_threadpool(telegram_bot.set_notify, body.notify)
    return await run_in_threadpool(telegram_bot.status, local)


async def _telegram_change(request: Request, change) -> dict:
    # Who may send pages in is decided at the computer, never from a phone link.
    if not _is_local(request):
        raise HTTPException(403, "This can only be done on the computer itself.")
    try:
        await run_in_threadpool(change)
    except telegram_bot.Refused as exc:
        raise HTTPException(exc.status, exc.message)
    return await run_in_threadpool(telegram_bot.status, True)


@app.post("/api/telegram/pair")
async def pair_telegram(request: Request) -> dict:
    return await _telegram_change(request, telegram_bot.pair)


@app.post("/api/telegram/unpair")
async def unpair_telegram(request: Request) -> dict:
    return await _telegram_change(request, telegram_bot.unpair)


@app.post("/api/telegram/forget")
async def forget_telegram(request: Request) -> dict:
    return await _telegram_change(request, telegram_bot.forget)


@app.post("/api/telegram/test")
async def test_telegram() -> dict:
    try:
        await run_in_threadpool(telegram_bot.send_test)
    except telegram_bot.Refused as exc:
        raise HTTPException(exc.status, exc.message)
    return {"sent": True}


@app.get("/manifest.webmanifest")
def web_app_manifest(request: Request) -> Response:
    """What turns the phone link into an icon on the home screen.

    Served from here rather than as a static file for one reason: ``start_url`` can then
    carry the access key. A launcher icon is opened months after it was made, by which
    time the cookie planted on the first visit may well have been evicted -- and an app
    icon that opens onto "that link is missing its access key" is worse than no icon. So
    a request that already proved it has the key gets a start_url that carries it, and
    keeps working regardless of the cookie.

    That is also why the key is safe to put here: this response goes through the same
    gate as everything else, so an unauthenticated caller is refused before reaching it.
    The ``crossorigin="use-credentials"`` on the <link> in index.html is what makes the
    browser send the cookie -- a manifest is fetched WITHOUT credentials by default, and
    without that attribute this 403s on the phone and no install is ever offered.
    """
    doc = remote.load()
    supplied = remote.token_from_request(
        request.headers, request.cookies, request.query_params)
    keyed = doc["enabled"] and remote.token_matches(supplied, doc["token"])

    def inside(path: str) -> str:
        """A path in the app, carrying the key exactly when start_url does: a shortcut or
        a share opened months later must not land on "missing its access key"."""
        return f"{path}?{remote.TOKEN_QUERY}={doc['token']}" if keyed else path

    icon = [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"}]
    return JSONResponse(
        {
            "id": "/phone",
            "name": "Night Reader",
            "short_name": "Night Reader",
            "description": ("Photograph a chapter, check the pages Claude wasn't sure of, "
                            "and start posting runs, from anywhere."),
            "start_url": inside("/phone"),
            # Long-press on the icon. Inside the scope, like everything here.
            "shortcuts": [
                {"name": "Capture a chapter", "short_name": "Capture",
                 "url": inside("/phone/capture"), "icons": icon},
                {"name": "Pages to check", "short_name": "Check",
                 "url": inside("/phone/check"), "icons": icon},
            ],
            # Night Reader in the share sheet, for photos and scanner PDFs from Gallery or
            # Google Photos. The phone's service worker takes the POST (web/public/
            # phone-sw.js); the route below catches one it missed. `url` and `text` are
            # what a Google Drive "Share" sends: a link, not the file.
            "share_target": {
                "action": inside("/phone/share"),
                "method": "POST",
                "enctype": "multipart/form-data",
                "params": {"title": "title", "text": "text", "url": "url",
                           "files": [{"name": SHARE_FIELD,
                                      "accept": ["image/*", "application/pdf", ".pdf"]}]},
            },
            # "/phone", not "/". Installing this mints an Android WebAPK, and the
            # intent filter Chrome generates for it carries scheme, host and PATH PREFIX
            # but NO port -- so a scope of "/" would register this app as a handler for
            # every URL on this hostname, and start swallowing the OTHER app's links the
            # way its app currently swallows ours. Narrow scope keeps the filter to
            # /phone. start_url and id both sit inside it, and the page has no navigation
            # out of that route, so nothing is pushed into a browser tab.
            "scope": "/phone",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#181520",
            "theme_color": "#181520",
            "icons": [
                {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png",
                 "purpose": "any"},
                {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png",
                 "purpose": "any"},
                # Kept separate from the two above: a launcher crops a maskable icon to
                # its own shape, so the same artwork listed as both would get clipped.
                {"src": "/icon-maskable-512.png", "sizes": "512x512",
                 "type": "image/png", "purpose": "maskable"},
            ],
        },
        media_type="application/manifest+json",
        # The start_url can carry a secret, and it changes with the access key, so this
        # must never sit in a shared cache or survive a key rotation.
        headers={"Cache-Control": "no-store"},
    )


# The worker that keeps a copy of the phone app on the phone (web/public/phone-sw.js),
# served by a route of its own: through the page fallback, a missing file would come back
# as the app's HTML, and the phone's registration would fail with a type error that says
# nothing useful.
#
# An escape hatch, should the worker ever leave the phone stuck on a bad copy: with
# NR_PHONE_SW=off set, or a file named phone-sw.off beside start.bat, the phone is handed
# a worker that removes itself and its copies, and reloads the app from the computer.
_PHONE_SW_RESET = """self.addEventListener('install', () => self.skipWaiting())
self.addEventListener('activate', (event) => event.waitUntil((async () => {
  await self.registration.unregister()
  for (const name of await caches.keys()) if (name.startsWith('nr-phone-')) await caches.delete(name)
  for (const client of await self.clients.matchAll()) client.navigate(client.url)
})()))
"""


@app.get("/phone-sw.js")
def phone_service_worker() -> Response:
    headers = {"Cache-Control": "no-cache"}
    if os.environ.get("NR_PHONE_SW") == "off" or (PROJECT_ROOT / "phone-sw.off").exists():
        return Response(_PHONE_SW_RESET, media_type="text/javascript", headers=headers)
    path = DIST_DIR / "phone-sw.js"
    if not path.is_file():
        raise HTTPException(404, "The phone app's offline copy isn't built yet.")
    return FileResponse(path, media_type="text/javascript", headers=headers)


# The form field a share's files arrive in. web/public/phone-sw.js reads the same name.
SHARE_FIELD = "photos"


@app.post("/phone/share")
def share_missed(request: Request) -> Response:
    """A share that reached the computer instead of the phone's service worker: one made
    before the worker was ready, or after the phone's site data was cleared. The files
    are not read — they are on the phone still, and sharing again is the way — and the
    phone is sent somewhere that says so, rather than to a bare 405 with no way back."""
    key = request.query_params.get(remote.TOKEN_QUERY)
    where = "/phone/share?missed=1" + (f"&{remote.TOKEN_QUERY}={key}" if key else "")
    return Response(status_code=303, headers={"Location": where})


@app.post("/api/remote/test-notification")
def test_remote_notification(request: Request) -> dict:
    """Prove the notification address works, before a run depends on it at 3am."""
    if not remote.load()["notify_url"]:
        raise HTTPException(400, "There is no notification address set yet.")
    remote.notify("Night Reader", "Test notification - this is where a stopped run "
                                  "would tell you.")
    return {"sent": True}


# Every error leaves through one of these two handlers, so the frontend always receives
# `detail` as the SAME object shape (see server/errors.Explained) and the terminal gets
# one compact line instead of an uncaught-500 traceback dump.
@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException):
    e = errors.from_http_detail(exc.detail, exc.status_code)
    return JSONResponse(status_code=exc.status_code, content={"detail": errors.as_dict(e)},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    e = errors.explain(exc)
    errors.log_error(e, where=request.url.path)
    return JSONResponse(status_code=e.status, content={"detail": errors.as_dict(e)})


# Input validation for the settings endpoint (prevents corrupting config.toml).
_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
_DEEP_MODES = {"off", "flagged", "always"}

_chapter_cache: dict[str, list[Chapter]] = {}  # keyed by project id
# Projects whose source Google Doc can't be fetched on this device (no access /
# offline). They fall back to a read-only "saved copy" rebuilt from local files.
_offline_projects: set[str] = set()
_jobs: dict[str, "Job"] = {}
_active_job_by_project: dict[str, str] = {}     # pid -> job_id of the in-flight job
_running_tasks: set[asyncio.Task] = set()        # strong refs so tasks aren't GC'd

# One lock per file, from the shared registry in server.locks — the SAME registry
# server.pages and server.variants use, so two modules locking the same path can
# never end up holding two different locks. Kept under the old name because every
# state.json writer already calls it.
_state_lock = file_lock


@contextmanager
def mutate_state(path: str | Path):
    """Load → mutate → save state.json with no other thread interleaving.

    An unguarded load/mutate/save is a read-modify-write race: two threads each read the
    file, each apply their own change to their own copy, and whichever saves last silently
    discards the other's work — a chapter the worker just finished, erased because the
    user pressed Accept on a different one at the same moment. The atomic write alone
    can't prevent that; it makes each save all-or-nothing, not the pair of them ordered.

    Yields a FRESHLY LOADED State: anything read before the lock was taken is already
    stale by definition, so mutate what is yielded here, not an older copy.

    Keep the body short — it holds off the translation worker. Do any validating or
    fetching before entering, not inside.
    """
    with _state_lock(path):
        state = State.load(path)
        yield state
        state.save(path)


# ----------------------------------------------------------------------------- helpers
def load_global_config() -> Config:
    if not CONFIG_PATH.exists():
        raise HTTPException(400, "config.toml not found. Complete setup first.")
    try:
        return Config.load(CONFIG_PATH)
    except Exception as exc:
        # Malformed/hand-edited config.toml — surface a clean 400 instead of a 500
        # so the UI can prompt a fix rather than appearing broken.
        raise HTTPException(400, f"config.toml is invalid: {exc}") from exc


def require_project(pid: str) -> dict:
    project = pj.get_project(pid)
    if project is None:
        raise HTTPException(404, "project not found")
    return project


def project_cfg(pid: str) -> tuple[dict, Config]:
    project = require_project(pid)
    return project, pj.project_config(load_global_config(), project)


def classify(ch: Chapter, cfg: Config) -> str:
    # An offline-reconstructed chapter has no source text to measure, so it carries
    # the language it was saved with.
    saved_lang = getattr(ch, "language", None)
    if saved_lang:
        return saved_lang
    if not ch.paragraphs:
        return "empty"
    if hangul_fraction(ch.text) < cfg.translation.min_hangul_fraction:
        return "english"
    return "korean"


# A saved chapter's status implies its language when the source text is gone.
_STATUS_LANG = {
    state_mod.STATUS_ENGLISH: "english",
    state_mod.STATUS_EMPTY: "empty",
}


class LocalChapter(Chapter):
    """A chapter rebuilt from saved ``state.json`` when the source Google Doc can't
    be fetched (e.g. the novel was copied to a device without access to the doc).

    Titles, statuses, metrics, and the translated files are all local, so the novel
    stays fully readable. The Korean *source* text isn't recoverable offline, so it
    reports empty source and carries the saved language/metrics directly.
    """

    def __init__(self, index: int, title: str, metrics: ChapterMetrics, language: str):
        super().__init__(index=index, title=title, paragraphs=[])
        self._metrics = metrics
        self.language = language

    @property
    def text(self) -> str:
        return ""

    @property
    def metrics(self) -> ChapterMetrics:
        return self._metrics


def _local_chapters(pid: str) -> list[Chapter]:
    """Rebuild a readable chapter list from a project's saved state (no network)."""
    state = State.load(pj.PROJECTS_DIR / pid / "state.json")
    chapters: list[Chapter] = []
    for key, rec in state.chapters.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        val = rec.get("validation") or {}
        metrics = ChapterMetrics(
            paragraph_count=val.get("source_paragraphs", 0) or 0,
            dialogue_count=val.get("source_dialogue", 0) or 0,
            char_count=rec.get("source_chars") or val.get("source_chars", 0) or 0,
            content_hash=rec.get("source_hash", ""),
        )
        language = _STATUS_LANG.get(rec.get("status"), "korean")
        title = rec.get("title") or f"Chapter {idx}"
        chapters.append(LocalChapter(idx, title, metrics, language))
    chapters.sort(key=lambda c: c.index)
    return chapters


def get_chapters(pid: str, cfg: Config, refresh: bool = False) -> list[Chapter]:
    if refresh or pid not in _chapter_cache:
        project = pj.get_project(pid) or {}
        if project.get("source_type") in ("text", "images"):
            # Pasted/uploaded text, or chapters built from transcribed page images —
            # read from the stored source, no network. This one branch is the whole
            # integration: from here on an image novel is an ordinary novel.
            _chapter_cache[pid] = pj.load_text_chapters(pid)
            _offline_projects.discard(pid)
        else:
            try:
                # Non-interactive: never pops a browser sign-in inside the server.
                creds = load_saved_credentials(cfg.google.token_file)
                doc = fetch_document(build_docs_service(creds), cfg.google.source_doc_id)
                chapters = extract_chapters(
                    doc, flatten_child_tabs=cfg.google.flatten_child_tabs
                )
                # Snapshot the source so this novel is self-contained from now on
                # (readable with its Korean source on any device, copyable, backup-able).
                try:
                    pj.cache_source(pid, chapters)
                except OSError:
                    pass  # caching is best-effort; never block reading on it
                _chapter_cache[pid] = chapters
                _offline_projects.discard(pid)
            except Exception:
                # The source doc can't be fetched here (no access under this device's
                # Google login, revoked token, or no internet). Rather than 500, fall
                # back to the best local copy: a cached source snapshot (full Korean
                # source) if we have one, else a read-only list rebuilt from state.
                # A never-translated novel with no local data still surfaces the error.
                cached = pj.load_cached_source(pid)
                if cached:
                    _chapter_cache[pid] = cached
                    _offline_projects.add(pid)
                else:
                    local = _local_chapters(pid)
                    if not local:
                        raise
                    _chapter_cache[pid] = local
                    _offline_projects.add(pid)
        # MUST be _output_total, not len(): on the offline fallback above, the cache
        # can hold FEWER chapters than the novel really has (a state-only rebuild).
        # Passing the short count re-padded chapter-001.md down to chapter-01.md while
        # every reader still looked for the 3-digit name — a novel's finished
        # translations would vanish while state.json still called them validated, and
        # re-translating them re-billed the whole book.
        _normalize_chapter_padding(pid, _output_total(pid, _chapter_cache[pid]))
    return _chapter_cache[pid]


def _normalize_chapter_padding(pid: str, total: int) -> None:
    """Keep chapter-NN.md filenames at the width the current chapter count implies.

    The pad width is derived from the total (``max(2, len(str(total)))``), so a
    source doc that grows past a digit boundary — 96 tabs to 100 — silently
    orphans every existing translation: the app starts looking for
    ``chapter-001.md`` while the files on disk are still ``chapter-01.md``, and
    a fully translated novel reads as untranslated over its Korean source.
    Re-pad on load so the library heals itself instead. Idempotent, and it
    never overwrites a name that is already taken.

    ``variants/`` is included because per-paragraph history is named from the same
    ``chapter_filename`` stem. It was left out originally, so a novel crossing 99 to
    100 chapters silently orphaned every rewrite the reader had kept: the app looked
    for ``chapter-007.json`` while the file on disk was still ``chapter-07.json``."""
    if total <= 0:
        return
    width = max(2, len(str(total)))
    base = pj.PROJECTS_DIR / pid
    for sub, ext in (("chapters", "md"), ("previous", "md"), ("audit", "md"),
                     ("variants", "json")):
        d = base / sub
        if not d.is_dir():
            continue
        try:
            stale = list(d.glob(f"chapter-*.{ext}"))
        except OSError:
            continue
        for f in stale:
            tail = f.stem.split("-", 1)[-1]
            if not tail.isdigit() or len(tail) == width:
                continue
            index = int(tail)
            dest = d / f"chapter-{index:0{width}d}.{ext}"
            # Under the writer's own lock. This runs on a REQUEST thread (a Refresh
            # press, or starting a translation) while the worker may be mid-write on
            # the very file being renamed — and renaming between a writer's
            # os.replace and its temp file leaves two files for one chapter, the
            # newer one invisible, which the `dest.exists()` guard below then refuses
            # to reconcile forever.
            #
            # Variants lock by chapter index (their filename is what changes here);
            # chapter files lock by name, which is what write_chapter_file holds.
            lock = (variants_mod.variants_lock(pid, index) if sub == "variants"
                    else file_lock(f))
            with lock:
                if dest.exists():
                    continue  # a newer translation already owns the canonical name
                try:
                    f.rename(dest)
                except OSError:
                    pass  # never block reading a novel on a rename


def _safe_read(path: Path) -> str | None:
    """Read a saved chapter/translation file, returning None instead of raising on a
    transient FS error, a file removed mid-request (a concurrent re-translate), or a
    non-UTF-8 stray file — so a single bad file never 500s the reader/search."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _output_total(pid: str, chapters: list[Chapter]) -> int:
    """The chapter count whose zero-padding reproduces the chapter-NN.md files on
    disk. Online/cached novels carry the full list, so this is just len(chapters).
    A state-only offline rebuild can have FEWER records than the real doc, which
    would shrink the pad width and miss the files — so recover the true width from
    the saved chapter_count and the widest existing filename."""
    total = len(chapters)
    if pid in _offline_projects:
        project = pj.get_project(pid) or {}
        try:
            total = max(total, int(project.get("chapter_count") or 0))
        except (TypeError, ValueError):
            pass
        chdir = pj.PROJECTS_DIR / pid / "chapters"
        if chdir.is_dir():
            widest = 0
            for f in chdir.glob("chapter-*.md"):
                tail = f.stem.split("-", 1)[-1]
                if tail.isdigit():
                    widest = max(widest, len(tail))
            if widest:
                total = max(total, 10 ** (widest - 1))  # smallest int of that digit width
    return total


def fetch_doc_title(doc_id: str) -> str:
    cfg = load_global_config()
    creds = get_credentials(cfg.google.credentials_file, cfg.google.token_file)
    docs = build_docs_service(creds)
    meta = docs.documents().get(documentId=doc_id, fields="title").execute()
    return meta.get("title", "")


def source_changed(ch: Chapter, rec: dict) -> bool:
    """Whether this chapter's Korean has changed since its English was made.

    ``state.json`` fingerprints the source each translation was made from, and
    :meth:`State.is_done` already compares it — which is why a plain Translate
    re-queues such a chapter. Nothing READ that fingerprint, though, so the chapter
    went on reporting ``validated`` with its old English file intact.

    Two paths get a novel into that state, both on scanned books: rebuilding after
    deleting or reordering pages, and correcting a page that was already built into a
    chapter. Either replaces the Korean under a chapter while the English stays
    exactly where it was, so the reader showed one chapter's English beside another's
    Korean — presented as finished — and exports shipped it. The user had no reason to
    press the one button that would have fixed it.

    Only meaningful once a translation exists: an untranslated chapter has no stored
    hash to differ from.
    """
    stored = rec.get("source_hash") or ""
    return bool(stored
                and rec.get("status") in state_mod.DONE_STATUSES
                and stored != ch.metrics.content_hash)


# One or two stale chapters is editing. A BLOCK of them, each with its own source still
# in the document at a DIFFERENT index, is not editing -- it is the whole novel sitting
# some tabs off its own text. Two is a coincidence; three is a pattern.
DRIFT_MIN = 3


def index_drift(chapters: list, state, rows: list[dict]) -> dict | None:
    """Translations whose own source is still in the document, at ANOTHER index.

    A chapter's index is its tab's POSITION, re-derived on every read, and every finished
    translation is filed under it. So inserting tabs anywhere but the END leaves each
    translation one block short of its own source. ``source_changed`` compares a chapter
    against whatever now sits at its index, so they all read as stale at once and the list
    offers to re-translate a novel that is already paid for.

    Measured: 10 tabs added to the front of a 56-tab document did exactly that to 56
    validated chapters, and nothing in the app said so -- it had to be noticed by eye.

    What tells drift from a real edit is evidence the app already holds: the recorded
    ``source_hash`` turning up somewhere ELSE in the same document. This is the read-only
    half of ``tools/realign_chapter_indices.py::plan`` and keeps all THREE of its
    refusals, so the banner can never name a command that would then refuse to run.

    Costs nothing on a healthy novel: nothing stale means it returns before building
    anything, and a genuinely edited chapter's old hash is nowhere to be found.
    """
    if sum(1 for r in rows if r.get("source_changed")) < DRIFT_MIN:
        return None

    at: dict[str, list[int]] = {}
    for ch in chapters:
        at.setdefault(ch.metrics.content_hash, []).append(ch.index)

    # Counted from STATE, not from the stale rows. source_changed only fires for a
    # DONE status, so a needs-review chapter is misfiled without ever reading stale --
    # and the repair tool moves it regardless. Counting rows would promise a number the
    # tool then contradicts.
    moved: dict[int, int] = {}
    for key, rec in (getattr(state, "chapters", None) or {}).items():
        if not str(key).isdigit():
            continue
        where = at.get((rec or {}).get("source_hash") or "") or []
        # One home only. A hash on two tabs has two answers, and the repair refuses that
        # rather than guessing, so this must not claim it either.
        if len(where) == 1 and where[0] != int(key):
            moved[int(key)] = where[0]

    # The repair empties its whole move set when two chapters would land on one index,
    # and then does nothing. A banner naming it has to refuse on the same terms.
    if len(moved) < DRIFT_MIN or len(set(moved.values())) != len(moved):
        return None

    shifts = {new - old for old, new in moved.items()}
    return {
        "count": len(moved),
        # Saying "+10" out loud is what makes the diagnosis recognisable. None when the
        # rearrangement is not uniform: the repair handles that too, but the banner
        # should not claim a number it cannot name.
        "shift": shifts.pop() if len(shifts) == 1 else None,
    }


def series_of(pid: str) -> tuple[dict | None, dict | None]:
    """``(series, mapping)`` for a novel that is part of one, else ``(None, None)``.

    Every novel that is in no series must keep behaving exactly as it did, so callers
    treat ``None`` as "the old way" rather than as an error.
    """
    series = series_mod.series_for_project(pid)
    if series is None:
        return None, None
    return series, series_mod.load_mapping(series["id"])


def chapter_row(ch: Chapter, cfg: Config, state: State, total: int,
                mapped: dict | None = None) -> dict:
    lang = classify(ch, cfg)
    rec = state.get(ch.index) or {}
    m = ch.metrics
    status_val = rec.get("status") or (
        "empty" if lang == "empty" else ("english-source" if lang == "english" else "pending")
    )
    # A translation whose source has moved on is not done, whatever the record says.
    # Reporting it as pending is what the queue already believes (is_done compares the
    # same hash), so this makes the list agree with the button.
    stale = source_changed(ch, rec)
    if stale:
        status_val = "pending"
    return {
        "index": ch.index,
        "title": ch.title,
        "source_changed": stale,
        "number": strip_source_header(ch.text)[1],  # real chapter number from the source header
        "language": lang,
        "paragraphs": m.paragraph_count,
        "dialogue": m.dialogue_count,
        "chars": m.char_count,
        "status": status_val,
        "cost_usd": rec.get("cost_usd", 0.0),
        # Recorded per chapter by State.add_usage since forever; surfaced in the UI now.
        "usage": rec.get("usage", {}),
        "failures": rec.get("failures", []),
        # The KINDS of problem flagged (e.g. ["pronoun"]), so lists can badge and filter
        # by what is actually wrong instead of re-parsing failure sentences client-side.
        "flags": failure_flags(rec.get("failures", [])),
        # How many places the meaning check doubts. From the record alone, so the count can
        # briefly include one already rewritten; opening the chapter checks the text.
        "meaning_issues": 0 if stale else len(meaning_mod.open_issues(rec)),
        "has_output": (cfg.paths.output_dir / chapter_filename(ch.index, total)).exists(),
        # The chapter's number within the whole SERIES, when this novel is part of one.
        # Read from the stored mapping and never recomputed here: the offline path has no
        # chapter text to read, so re-deriving would quietly give a different answer.
        # `number` above is left alone — it is what the source header claimed, which is
        # not always the global number.
        "global": (mapped or {}).get("global"),
        "kind": (mapped or {}).get("kind"),
    }


# ----------------------------------------------------------------------------- status / settings
def _google_can_write(token_file) -> bool:
    """Whether the saved token was actually granted permission to write, not just read.

    Every failure answers False on purpose: this feeds a status flag, and a token that
    cannot be read is, for the purpose of offering an export, one that cannot write.
    """
    try:
        creds = google_auth._load_token(Path(token_file))
        return bool(creds) and not google_auth.missing_scopes(
            creds, google_auth.WRITE_SCOPES)
    except Exception:  # noqa: BLE001 — a status flag must never break the first call
        return False


@app.get("/api/status")
def status() -> dict:
    cfg_exists = CONFIG_PATH.exists()
    cfg = None
    config_error = None
    if cfg_exists:
        try:
            cfg = Config.load(CONFIG_PATH)
        except Exception as exc:
            # A broken config must not 500 the very first call the UI makes, or the
            # whole app (including the setup screen meant to fix it) appears dead.
            config_error = str(exc)
    creds_file = cfg.google.credentials_file if cfg else Path("client_secret.json")
    token_file = cfg.google.token_file if cfg else Path("token.json")
    return {
        "config_present": cfg_exists,
        "config_error": config_error,
        "google_client_secret_present": Path(creds_file).exists(),
        "google_logged_in": Path(token_file).exists(),
        # Separate from being signed in, because they are genuinely different states: the
        # app has always asked Google for read access only, so every existing token is
        # signed in and unable to write. Offering an export behind the same green dot
        # would promise something that fails at the last step.
        "google_can_write": _google_can_write(token_file),
        "claude_logged_in": CLAUDE_CREDENTIALS.exists(),
        "model": cfg.anthropic.model if cfg else None,
    }


class Settings(BaseModel):
    model: str | None = None
    effort: str | None = None
    deep_check: str | None = None
    meaning_check: bool | None = None
    quick_look: bool | None = None
    keep_awake: bool | None = None


@app.get("/api/settings")
def get_settings() -> dict:
    cfg = load_global_config()
    return {
        "model": cfg.anthropic.model,
        "effort": cfg.anthropic.effort,
        "deep_check": cfg.translation.deep_check,
        "meaning_check": cfg.translation.meaning_check,
        "chunk_threshold": cfg.translation.chunk_threshold,
        "length_ratio_min": cfg.validation.length_ratio_min,
        "length_ratio_max": cfg.validation.length_ratio_max,
        "quick_look": cfg.phone.quick_look,
    }


@app.post("/api/settings")
def update_settings(s: Settings) -> dict:
    if not CONFIG_PATH.exists():
        raise HTTPException(400, "config.toml not found.")
    # Validate strictly so a bad value can never corrupt the global TOML.
    if s.model is not None and not _MODEL_RE.match(s.model):
        raise HTTPException(400, "Invalid model id.")
    if s.effort is not None and s.effort not in _EFFORTS:
        raise HTTPException(400, "Invalid effort level.")
    if s.deep_check is not None and s.deep_check not in _DEEP_MODES:
        raise HTTPException(400, "Invalid deep-check mode.")
    text = CONFIG_PATH.read_text(encoding="utf-8")

    def setkey(t: str, key: str, value: str, section: str | None = None) -> str:
        # Values are already restricted to safe characters above; inserted literally.
        pattern = rf'(?m)^(\s*{re.escape(key)}\s*=\s*)"[^"]*"'
        if re.search(pattern, t):
            return re.sub(pattern, lambda m: m.group(1) + '"' + value + '"', t)
        if section:  # key missing (older config) — insert it under its section header
            sec = rf'(?m)^(\[{re.escape(section)}\]\s*\n)'
            if re.search(sec, t):
                return re.sub(sec, lambda m: m.group(1) + f'{key} = "{value}"\n', t, count=1)
            return t.rstrip() + f'\n\n[{section}]\n{key} = "{value}"\n'
        return t

    def setflag(t: str, key: str, value: bool, section: str) -> str:
        word = "true" if value else "false"
        pattern = rf'(?m)^(\s*{re.escape(key)}\s*=\s*)(?:true|false)\b'
        if re.search(pattern, t):
            return re.sub(pattern, lambda m: m.group(1) + word, t)
        sec = rf'(?m)^(\[{re.escape(section)}\]\s*\n)'
        if re.search(sec, t):
            return re.sub(sec, lambda m: m.group(1) + f'{key} = {word}\n', t, count=1)
        return t.rstrip() + f'\n\n[{section}]\n{key} = {word}\n'

    if s.model is not None:
        text = setkey(text, "model", s.model, section="anthropic")
    if s.effort is not None:
        text = setkey(text, "effort", s.effort, section="anthropic")
    if s.deep_check is not None:
        text = setkey(text, "deep_check", s.deep_check, section="translation")
    if s.meaning_check is not None:
        text = setflag(text, "meaning_check", s.meaning_check, section="translation")
    if s.quick_look is not None:
        text = setflag(text, "quick_look", s.quick_look, section="phone")
    if s.keep_awake is not None:
        text = setflag(text, "keep_awake", s.keep_awake, section="phone")
    # Atomic: a half-written config.toml makes load_global_config raise, and every
    # request after that answers 400 — the app becomes unusable until the file is
    # repaired by hand. This is the one file atomic_write_text exists for that wasn't
    # using it.
    atomic_write_text(CONFIG_PATH, text)
    return {"ok": True}


def _computer_state() -> dict:
    try:
        keep = load_global_config().phone.keep_awake
    except HTTPException:
        keep = True
    return {"autostart": autostart.state(), "keep_awake": keep}


@app.get("/api/computer")
def computer_settings() -> dict:
    """Whether this computer is always ready for the phone: started with Windows, and
    kept awake while there is work."""
    return _computer_state()


class ComputerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    autostart: bool | None = None
    keep_awake: bool | None = None


@app.post("/api/computer")
def update_computer_settings(body: ComputerSettings, request: Request) -> dict:
    # Only from the computer itself: how it starts and sleeps is not for the phone link.
    if not remote.is_loopback(request.client.host if request.client else None):
        raise HTTPException(403, "These can only be changed on the computer itself.")
    if body.autostart is not None:
        if not autostart.supported():
            raise HTTPException(400, "Starting with the computer is only set up on Windows.")
        try:
            autostart.set_on(body.autostart)
        except OSError as exc:
            raise HTTPException(500, f"Windows refused the change: {exc}")
    if body.keep_awake is not None:
        update_settings(Settings(keep_awake=body.keep_awake))
    return _computer_state()


class BackupSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool | None = None
    folder: str | None = None
    every_days: int | None = None
    keep: int | None = None


def _only_here(request: Request) -> None:
    # The zip holds the keys, so where it goes is never for the phone link to say.
    if not remote.is_loopback(request.client.host if request.client else None):
        raise HTTPException(403, "Backups can only be changed on the computer itself.")


@app.get("/api/auto-backup")
def auto_backup_state() -> dict:
    return auto_backup.state()


@app.post("/api/auto-backup")
def update_auto_backup(body: BackupSettings, request: Request) -> dict:
    _only_here(request)
    try:
        auto_backup.update(body.model_dump(exclude_none=True))
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return auto_backup.state()


@app.post("/api/auto-backup/run")
def run_auto_backup(request: Request) -> dict:
    _only_here(request)
    if jobs_running():
        raise HTTPException(409, "Something is being translated. Back up when it has finished.")
    try:
        auto_backup.run()
    except auto_backup.BackupFailed as exc:
        raise HTTPException(500, str(exc)) from exc
    return auto_backup.state()


@app.post("/api/init")
def init_config() -> dict:
    """Create config.toml from the example if it doesn't exist (first-run setup)."""
    example = PROJECT_ROOT / "config.example.toml"
    if not CONFIG_PATH.exists() and example.exists():
        import shutil

        shutil.copyfile(example, CONFIG_PATH)
    return status()


@app.post("/api/google/login")
async def google_login(write: bool = False) -> dict:
    """Sign in to Google. ``write=true`` also asks for permission to create documents.

    Kept opt-in rather than always asking, because the two are genuinely different
    promises: reading source documents is what this app has always done, and creating
    files in someone's Drive is not something to start requesting of everyone because one
    optional export exists. The export's own error asks for it by name when it is wanted.

    There is one trap this closes. A cached read-only token stays perfectly VALID, so
    widening the scope list alone changes nothing at all — ``get_credentials`` short-
    circuits and the consent screen is never reached. Passing the wider scopes down is
    what actually opens the browser; see the note in ``google_auth.get_credentials``.
    """
    cfg = load_global_config()
    scopes = google_auth.WRITE_SCOPES if write else google_auth.SCOPES
    await run_in_threadpool(
        get_credentials, cfg.google.credentials_file, cfg.google.token_file, scopes)
    return {"ok": True, "can_write": _google_can_write(cfg.google.token_file)}


# ----------------------------------------------------------------------------- projects
class CreateProject(BaseModel):
    url: str  # a pasted Google Docs URL or a bare doc id
    name: str | None = None


def project_summary(project: dict) -> dict:
    """Light per-project progress from saved state (no network)."""
    cfg = pj.project_config(load_global_config(), project)
    state = State.load(cfg.paths.state_file)
    counts: dict[str, int] = {}
    for rec in state.chapters.values():
        s = rec.get("status", "pending")
        counts[s] = counts.get(s, 0) + 1
    return {
        **project,
        "counts": counts,
        "translated": counts.get("validated", 0),
        "needs_review": counts.get("needs-review", 0),
        "cost_usd": state.totals().get("cost_usd", 0.0),
        "tokens": state.totals().get("tokens", {}),
        "chapter_count": project.get("chapter_count"),
        "source_type": project.get("source_type", "gdoc"),
        # Effective per-novel style (project override, else global default) so the
        # novel-settings UI shows what's actually in force.
        "style_note": cfg.translation.style_note,
        "instructions": cfg.translation.extra_instruction,
        "honorific_note": cfg.translation.honorific_note,
        # The EFFECTIVE status, which for a series member is the series'. A four-document
        # novel shows four cards on the shelf and they must not be able to disagree about
        # whether the story is finished. ``status_from`` lets the UI say where it is set
        # instead of silently ignoring an edit. Spread after ``**project`` deliberately,
        # so a stale per-project status left on a member cannot win.
        **_effective_status(project),
    }


def _effective_status(project: dict) -> dict:
    """A novel's status, taken from its series when it has one.

    Kept next to ``project_summary`` because the same rule has to hold on the way back in:
    ``update_project`` writes to whichever of the two this reads from.
    """
    series = series_mod.series_for_project(project.get("id") or "")
    source = series if series else project
    return {
        "status": source.get("status") or pj.DEFAULT_STATUS,
        "status_from": "series" if series else "novel",
        "series_id": series["id"] if series else None,
        "series_name": (series.get("name") or "") if series else "",
    }


def _safe_summary(project: dict) -> dict:
    """project_summary, but a single broken project never breaks the whole library."""
    try:
        return project_summary(project)
    except Exception as exc:  # noqa: BLE001 — defensive: keep the library loading
        return {**project, "counts": {}, "translated": 0, "needs_review": 0,
                "cost_usd": 0.0, "chapter_count": project.get("chapter_count"),
                "status": project.get("status") or pj.DEFAULT_STATUS,
                "status_from": "novel", "series_id": None, "series_name": "",
                "error": f"could not load: {exc}"}


@app.get("/api/projects")
def list_projects() -> dict:
    return {"projects": [_safe_summary(p) for p in pj.list_projects()]}


# --- turning the cryptic validation failures into human guidance + an action ------

# A pronoun failure as validate.py writes it. Chapters validated before the conflict
# was stored structurally only have this sentence, so parsing it back is what lets the
# repair work on records already on disk — no state.json migration needed.
_PRONOUN_FAILURE_RE = re.compile(
    r"^(?P<name>.+?) is tagged '(?P<expected>he|she|they)' in the glossary "
    r"but the chapter uses the opposite pronoun (?P<hits>\d+)x$")

# What the chapter wrongly called them, for the plain-English explanation.
_OPPOSITE_OF = {"he": "she/her", "she": "he/him", "they": "he/him or she/her"}


def pronoun_conflicts(rec: dict | None) -> list[dict]:
    """The mis-gendered characters in a chapter record, as ``{name, expected, hits}``.

    Prefers the structured list written by the validator; falls back to parsing the
    failure sentences so chapters flagged before that existed are still repairable.
    """
    rec = rec or {}
    stored = rec.get("pronoun_conflicts")
    if isinstance(stored, list) and stored:
        return [c for c in stored if isinstance(c, dict) and c.get("name")]
    out: list[dict] = []
    for f in rec.get("failures") or []:
        m = _PRONOUN_FAILURE_RE.match(str(f).strip())
        if m:
            out.append({"name": m["name"], "expected": m["expected"],
                        "hits": int(m["hits"])})
    return out


def glossary_for(cfg: Config, chapter: Chapter) -> list:
    """The glossary entries the validator should judge this chapter against.

    Matches what the pipeline passes during translation (``relevant_to``), so the
    scan path reaches the same verdict rather than a stricter or looser one."""
    try:
        return Glossary.load(cfg.paths.glossary_json).relevant_to(chapter.text)
    except Exception:  # noqa: BLE001 — a broken glossary must never 500 a scan
        return []


def diagnose(failures: list[str], metrics: dict | None = None) -> list[dict]:
    """Map each raw validation failure to a plain-language explanation + a suggested
    action (autofix | ai_resolve | fix_pronouns | retranslate | accept) the UI can act on."""
    out: list[dict] = []
    for f in failures or []:
        fl = f.lower()
        pron = _PRONOUN_FAILURE_RE.match(str(f).strip())
        if pron:
            # Mis-gendering is its own problem with its own repair: the glossary already
            # knows the right pronoun, so rewriting them beats re-translating the chapter.
            wrong = _OPPOSITE_OF.get(pron["expected"], "the opposite pronoun")
            times = int(pron["hits"])
            out.append({"message": f"{pron['name']} is {pron['expected']} in your glossary, "
                                   f"but this chapter refers to them as {wrong} "
                                   f"{times} time{'' if times == 1 else 's'}.",
                        "kind": "pronoun", "action": "fix_pronouns"})
        elif "leaked" in fl:
            out.append({"message": "The AI left some of its own notes/reasoning in the text.",
                        "kind": "leak", "action": "autofix"})
        elif "untranslated korean" in fl:
            out.append({"message": "Some Korean was left untranslated.",
                        "kind": "korean", "action": "autofix"})
        elif "length ratio" in fl and "below" in fl:
            out.append({"message": "The translation looks shorter than the original — a passage may have been skipped or summarized.",
                        "kind": "omission", "action": "ai_resolve"})
        elif "length ratio" in fl and "above" in fl:
            out.append({"message": "The translation looks longer than the original — content may have been added or over-expanded.",
                        "kind": "embellishment", "action": "ai_resolve"})
        elif "paragraph count" in fl:
            out.append({"message": "The paragraph structure drifted from the source (paragraphs merged, split, or dropped).",
                        "kind": "structure", "action": "ai_resolve"})
        elif "dialogue" in fl:
            out.append({"message": "The number of dialogue lines differs from the source — usually minor.",
                        "kind": "dialogue", "action": "accept"})
        else:
            out.append({"message": f, "kind": "other", "action": "ai_resolve"})
    return out


def failure_flags(failures: list[str]) -> list[str]:
    """The distinct problem kinds in a failure list, in first-seen order."""
    seen: list[str] = []
    for d in diagnose(failures):
        if d["kind"] not in seen:
            seen.append(d["kind"])
    return seen


def _corrective_instruction(failures: list[str], conflicts: list[dict] | None = None) -> str:
    """Build a failure-targeted correction to feed the AI re-translation."""
    joined = " ".join(failures or []).lower()
    parts: list[str] = []
    # Gender first: it is the most common flag, and the one the model cannot recover
    # from on its own — Korean drops the subject, so without being told outright it
    # just re-guesses and reproduces the same mistake.
    for c in conflicts or []:
        forms = Translator._PRONOUN_FORMS.get(c.get("expected", ""))
        if not forms or not c.get("name"):
            continue
        parts.append(
            f"GENDER: {c['name']} is {c['expected']}. Use {forms} for EVERY reference to "
            f"{c['name']}, in narration and in dialogue, for the whole chapter. The "
            f"previous attempt used the opposite pronoun {c.get('hits', 0)} time(s). "
            f"Never contradict this.")
    if "length ratio" in joined and "below" in joined:
        parts.append("The previous attempt was too SHORT — it likely omitted or summarized content. "
                     "Translate the chapter COMPLETELY: render every sentence and detail, omit nothing, condense nothing.")
    if "length ratio" in joined and "above" in joined:
        parts.append("The previous attempt was too LONG — it likely added or over-expanded content. "
                     "Translate faithfully and tightly: do not add, embellish, or pad anything not in the source.")
    if "paragraph count" in joined:
        parts.append("Match the source's paragraph structure exactly — keep the same paragraph breaks; do not merge or split paragraphs.")
    if "untranslated korean" in joined:
        parts.append("Translate ALL Korean into English — leave no Korean in the output except intentional sound effects.")
    if "leaked" in joined:
        parts.append("Output ONLY the finished translation — no notes, reasoning, or meta-commentary of any kind.")
    if not parts:
        parts.append("The previous attempt failed an automated fidelity check. Translate completely and faithfully — "
                     "omit nothing, add nothing, and match the source structure.")
    return "CORRECTION REQUIRED. " + " ".join(parts)


@app.get("/api/review")
def review_inbox() -> dict:
    """Every chapter flagged needs-review or failed, across all novels — assembled
    purely from saved state (no network, no source needed)."""
    flagged = {"needs-review", "failed"}
    items = []
    meaning = []  # finished chapters the meaning check has doubts about: nothing is blocked
    for project in pj.list_projects():
        try:
            cfg = pj.project_config(load_global_config(), project)
            state = State.load(cfg.paths.state_file)
        except Exception:  # noqa: BLE001 — one broken project never breaks the inbox
            continue
        chapters = state.chapters if isinstance(state.chapters, dict) else {}
        for idx_str, rec in chapters.items():
            if not isinstance(rec, dict):
                continue
            try:
                index = int(idx_str)
            except (TypeError, ValueError):
                continue
            if rec.get("status") not in flagged:
                issues = meaning_mod.open_issues(rec)
                if issues:
                    meaning.append({
                        "project_id": project["id"],
                        "project_name": project.get("name", "Untitled novel"),
                        "index": index,
                        "title": rec.get("title") or f"Chapter {index}",
                        "issues": issues,
                    })
                continue
            val = rec.get("validation") or {}
            failures = rec.get("failures", [])
            items.append({
                "project_id": project["id"],
                "project_name": project.get("name", "Untitled novel"),
                "index": index,
                "title": rec.get("title") or f"Chapter {index}",
                "status": rec.get("status"),
                "failures": failures,
                "diagnosis": diagnose(failures, val),
                "flags": failure_flags(failures),
                "length_ratio": val.get("length_ratio"),
            })
    for rows in (items, meaning):
        rows.sort(key=lambda r: (r["project_name"].lower(), r["index"]))
    return {"items": items, "meaning": meaning}


# ----------------------------------------------------------------------------- backup / move
def _unlink_quietly(path: str | Path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass  # a leftover temp file is harmless; a failed download is not


def _bundle_response(path: Path, filename: str) -> Response:
    """Stream a bundle from disk, removing the temp file once it has been sent."""
    return FileResponse(path, media_type="application/zip", filename=filename,
                        background=BackgroundTask(_unlink_quietly, path))


@app.get("/api/backup")
def export_all_bundle(images: bool = False) -> Response:
    """Download every novel as one portable .zip (a full library backup).

    Page images are left out unless asked for: a photographed library runs to
    gigabytes, and the extracted text (which is what makes a novel readable and
    translatable) always travels regardless.
    """
    pids = [p["id"] for p in pj.list_projects()]
    if not pids:
        raise HTTPException(400, "No novels to back up yet.")
    path = pj.export_bundle(pids, include_images=images)
    return _bundle_response(path, "night-reader-backup.zip")


@app.post("/api/import")
async def import_projects(request: Request) -> dict:
    """Restore novels from a bundle made by Export/Backup. The .zip is sent as the
    raw request body (no multipart dependency needed)."""
    data = await request.body()
    if not data:
        raise HTTPException(400, "No file was uploaded.")
    try:
        imported = pj.import_bundle(data)
    except zipfile.BadZipFile:
        raise HTTPException(400, "That doesn't look like a novel backup (.zip).")
    except Exception as exc:  # noqa: BLE001 — surface a friendly message, not a 500
        raise HTTPException(400, f"Couldn't read that backup: {exc}")
    if not imported:
        raise HTTPException(400, "No novels were found in that file.")
    for p in imported:
        _chapter_cache.pop(p["id"], None)
        _offline_projects.discard(p["id"])
    return {"imported": [_safe_summary(p) for p in imported]}


@app.get("/api/search")
def search_all(q: str = "") -> dict:
    """Search translated text across ALL novels. Reads the saved chapter files on
    disk, so it needs no network and works fully offline."""
    needle = (q or "").strip().lower()
    if not needle:
        return {"results": []}
    results: list[dict] = []
    for project in pj.list_projects():
        pid = project["id"]
        chdir = pj.PROJECTS_DIR / pid / "chapters"
        if not chdir.is_dir():
            continue
        state = State.load(pj.PROJECTS_DIR / pid / "state.json")
        for f in sorted(chdir.glob("chapter-*.md")):
            try:
                text = f.read_text(encoding="utf-8")
            except OSError:
                continue
            pos = text.lower().find(needle)
            if pos == -1:
                continue
            m = re.search(r"chapter-(\d+)", f.stem)
            idx = int(m.group(1)) if m else 0
            rec = state.get(idx) or {}
            start, end = max(0, pos - 40), min(len(text), pos + len(needle) + 60)
            snippet = (("…" if start else "") + text[start:end].replace("\n", " ").strip()
                       + ("…" if end < len(text) else ""))
            results.append({"project_id": pid, "project_name": project.get("name", "?"),
                            "index": idx, "title": rec.get("title") or f"Chapter {idx}",
                            "snippet": snippet})
            if len(results) >= 300:
                return {"results": results, "truncated": True}
    return {"results": results}


@app.post("/api/projects")
async def create_project(body: CreateProject) -> dict:
    doc_id = pj.extract_doc_id(body.url)
    if not doc_id:
        raise HTTPException(400, "Could not find a Google Doc id in that link.")
    existing = pj.find_project_by_doc(doc_id)
    if existing:
        raise HTTPException(409, {"message": "A novel with this document already exists.",
                                  "project_id": existing["id"]})
    name = (body.name or "").strip()
    if not name:
        try:
            name = await run_in_threadpool(fetch_doc_title, doc_id)
        except FileNotFoundError as exc:
            # Missing OAuth client secret — point at setup.
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            msg = str(exc)
            if "invalid_grant" in msg or "RefreshError" in type(exc).__name__ or "renewing" in msg:
                raise HTTPException(
                    400,
                    "Your Google sign-in has expired or was revoked. Click "
                    "“Connect Google” / Login to reconnect, then try the link again.",
                ) from exc
            # Don't leak raw internals; give a friendly, actionable message.
            raise HTTPException(
                400,
                "Couldn't open that document. Check the link is a Google Doc you can "
                "access, then make sure Google is connected in setup.",
            ) from exc
    project = pj.create_project(name or "Untitled novel", doc_id)
    return project


@app.get("/api/projects/{pid}")
def get_project(pid: str) -> dict:
    return project_summary(require_project(pid))


@app.delete("/api/projects/{pid}")
def delete_project(pid: str) -> dict:
    series = series_mod.series_for_project(pid)
    if not pj.delete_project(pid):
        raise HTTPException(404, "project not found")
    _chapter_cache.pop(pid, None)
    # A deleted document leaves its series too. Otherwise the series goes on pointing at
    # a folder that is gone, and every page that walks its members fails with "project
    # not found" -- which the error layer then dresses up as a missing Google Doc.
    if series:
        series_mod.remove_member(series["id"], pid)
    return {"ok": True}


class CreateTextProject(BaseModel):
    name: str = ""
    text: str
    split_mode: str = "separator"  # separator | heading | single
    separator: str = "---"


@app.post("/api/projects/text")
def create_text_project(body: CreateTextProject) -> dict:
    """Create a novel from pasted/uploaded text (no Google account needed)."""
    chapters = split_text_into_chapters(body.text, body.split_mode, body.separator)
    if not chapters:
        raise HTTPException(400, "Couldn't find any chapters in that text.")
    project = pj.create_text_project(body.name or "Untitled novel", chapters)
    _chapter_cache[project["id"]] = chapters
    return project_summary(project)


class CreateImagesProject(BaseModel):
    name: str = ""


@app.get("/api/scans")
def scans_overview() -> dict:
    """Every photographed novel and how much of it still wants attention.

    Cheap: one small JSON read per image novel, the same shape the Review inbox uses.
    """
    novels = []
    for project in pj.list_projects():
        if project.get("source_type") != "images" or project.get("archived"):
            continue
        doc = pages_mod.load_pages(project["id"])
        numbers = [n for n in pages_mod.box_numbers(doc).values() if n]
        novels.append({
            "id": project["id"],
            "name": project.get("name", "Untitled novel"),
            "counts": pages_mod.counts(doc),
            "built": bool(doc.get("build")),
            "chapter_count": project.get("chapter_count", 0),
            "cost_usd": (doc.get("totals") or {}).get("cost_usd", 0.0),
            # The number a chapter photographed now would get: what the phone shows as
            # "Capture Chapter N" before its box exists.
            "next_number": max(numbers + [pages_mod.chapter_count(doc)]) + 1,
        })
    novels.sort(key=lambda n: (-(n["counts"]["needs-check"] + n["counts"]["new"]), n["name"]))
    return {"novels": novels}


@app.post("/api/projects/images")
def create_images_project(body: CreateImagesProject) -> dict:
    """Create an empty novel whose source is photographed or scanned pages.

    It has no chapters yet: pages are uploaded and transcribed first, then built.
    """
    project = pj.create_images_project(body.name or "Untitled novel")
    _chapter_cache[project["id"]] = []
    return project_summary(project)


# ----------------------------------------------------------------------------- scanned pages
# NOTE ON ROUTE ORDER: every literal path below (/pages/move, /pages/batches,
# /pages/build, ...) MUST stay declared before /pages/{page_id}, or FastAPI captures
# "move" as a page id and the action silently 404s. For the same reason
# /pages/batches/order must come before /pages/batches/{batch_id}.

def require_images_project(pid: str) -> dict:
    project = require_project(pid)
    if project.get("source_type") != "images":
        raise HTTPException(400, "That novel doesn't use page images.")
    return project


def _page_by_id(pid: str, page_id: str) -> tuple[dict, dict]:
    doc = pages_mod.load_pages(pid)
    page = pages_mod.find_page(doc, page_id)
    if page is None:
        raise HTTPException(404, "That page isn't in this novel.")
    return doc, page


@contextmanager
def _box_errors():
    """Answer a refused box change with the status and message it was refused with.

    Wrap it OUTSIDE mutate_pages — ``with _box_errors(), pages_mod.mutate_pages(pid)``
    — so the refusal leaves mutate_pages as an exception, which skips the save: a
    half-applied change is never written.
    """
    try:
        yield
    except pages_mod.BoxError as exc:
        raise HTTPException(exc.status, exc.message) from None


def _require_box_id(batch_id: str) -> None:
    """A box id from the URL is only ever a lookup key; one that can't be a box id is
    refused before the manifest is even opened."""
    if not pages_mod.is_box_id(batch_id):
        raise HTTPException(404, pages_mod.BOX_GONE)


def _rail(doc: dict, slim: bool = False) -> dict:
    """What a change to the pages answers with: the rail exactly as it was saved.

    Taken from the doc after mutate_pages has exited, so ``rev`` is the one this change
    was saved under. The client keeps whichever answer is newest, which is what stops
    a slow answer to an earlier change putting the old order back on screen.

    ``slim`` leaves the rail out. The phone sends photos one at a time over mobile data
    and never shows the rail, and a whole novel's summary on every photo is most of
    what it would download.
    """
    if slim:
        return {"rev": doc["rev"]}
    return {"rev": doc["rev"], "pages": pages_mod.summary(doc)}


def _box_answer(doc: dict, box_id: str, slim: bool = False) -> dict:
    rail = _rail(doc, slim)
    rows = pages_mod.box_rows(doc) if slim else rail["pages"]["batches"]
    return {"batch": next(row for row in rows if row["id"] == box_id), **rail}


def _unlink_page_files(pid: str, removed: list[dict]) -> None:
    folder = pages_mod.pages_dir(pid)
    for page in removed:
        try:
            (folder / str(page.get("file") or "")).unlink(missing_ok=True)
        except OSError:
            pass  # the manifest entry is gone; a stray file is harmless


# When a photo last arrived, by any way in: the phone may be about to send more, so the
# computer stays awake a while after (see _work_pending).
_last_photo_at = 0.0
_PHOTO_AWAKE_S = 30 * 60


def _work_pending() -> bool:
    """Whether the computer should stay awake: a job running or waiting out the plan's
    limit, a hands-free retry timed for later, or a photo in the last half hour."""
    try:
        if not load_global_config().phone.keep_awake:
            return False
    except Exception:  # noqa: BLE001 — no readable config: nothing to keep awake for
        return False
    if any(not job.done for job in list(_jobs.values())) or _retry_timers:
        return True
    return time.time() - _last_photo_at < _PHOTO_AWAKE_S


def jobs_running() -> int:
    """How many jobs are still working: what Quit on the icon by the clock would cut
    short (server/tray.py)."""
    return sum(1 for job in list(_jobs.values()) if not job.done)


def _photo_arrived() -> None:
    global _last_photo_at
    _last_photo_at = time.time()


def _quick_look(pid: str, doc: dict, page: dict) -> None:
    """A photo the phone app just took gets a fast first look (server/quick_look.py)."""
    if quick_look.from_the_phone(pages_mod.find_box(doc, page.get("batch"))):
        quick_look.request(pid, page["id"], page.get("sha256") or "")


async def _image_body(request: Request) -> bytes:
    """The raw request body, refused once it grows past the image size cap, so an
    oversized upload is turned away before it is all in memory."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > pages_mod.MAX_IMAGE_BYTES:
            raise HTTPException(
                413, f"That image is bigger than "
                     f"{pages_mod.MAX_IMAGE_BYTES // (1024 * 1024)} MB.")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/projects/{pid}/pages")
async def upload_page(pid: str, request: Request, batch: str = "",
                      label: str = "", name: str = "", slim: bool = False) -> dict:
    """Add one page image, sent as the raw request body, at the end of chapter box
    ``batch`` — or of a new box at the end of the novel when ``batch`` is empty.

    One image per request rather than a multipart batch: it keeps the app free of the
    python-multipart dependency (the same reasoning as /api/import), gives per-file
    progress for free, and means one unreadable photo fails on its own instead of
    taking a sixty-file drop down with it.

    A box this novel doesn't have is refused, never quietly replaced by a new one: the
    client sends the rest of a drop to the box it started in, so a box deleted
    mid-drop used to split that one chapter into two.

    The bytes decide what the photo is, and the rest is server/intake.py, which every way
    a photo comes in shares. It runs on a worker thread: it waits on the manifest lock,
    and waiting on that here stalled every other request.
    """
    require_images_project(pid)
    data = await _image_body(request)
    with _box_errors():
        arrival = await run_in_threadpool(intake.add_photo, pid, data, batch=batch,
                                          label=label, name=name)
    doc = arrival.doc
    if not arrival.duplicate:
        _photo_arrived()
        _nudge_hands_free(pid, doc=doc)   # read it now, while it can still be shot again
        _quick_look(pid, doc, arrival.page)
    numbers = pages_mod.box_numbers(doc)
    rail = {"total": len(doc["pages"]), **_rail(doc, slim)}
    if arrival.duplicate:
        # Re-dropping the same folder is a no-op, not a doubled novel. Where the photo
        # already is goes under names of its own, never "batch": a client that takes
        # the drop's box from each answer would send the rest of the drop there.
        existing = arrival.page
        return {"page": existing, "duplicate": True,
                "existing_batch": existing["batch"],
                "existing_number": numbers.get(existing["batch"]), **rail}
    page = arrival.page
    # `reopened`: the photo went into a finished phone chapter, which waits for Done
    # again. The desktop finishes it again once its drop is all in.
    return {"page": page, "duplicate": False, "batch": page["batch"],
            "number": numbers[page["batch"]], "reopened": arrival.reopened, **rail}


MAX_PDF_BYTES = 150 * 1024 * 1024
MAX_PDF_PAGES = 150


@app.post("/api/projects/{pid}/pages/pdf")
async def upload_pdf(pid: str, request: Request, batch: str = "", hands_free: bool = False,
                     origin: str = "", name: str = "", slim: bool = False) -> dict:
    """A scanner app's PDF, sent as the raw request body: its pages go in, in order, at
    the end of box ``batch`` — or of a new box — in one save (server/pdf_pages.py splits
    it). With no ``batch`` and ``hands_free``, the new box is finished at once: one PDF is
    one chapter. A page already in the novel is left out, so the same PDF twice adds
    nothing the second time.

    The image endpoint still refuses PDFs: a PDF is many pages, and needs this one.
    """
    require_images_project(pid)
    incoming = pj.PROJECTS_DIR / pid / ".incoming"
    stem = uuid.uuid4().hex
    pdf, out = incoming / f"{stem}.pdf", incoming / stem
    try:
        incoming.mkdir(parents=True, exist_ok=True)
        size = 0
        head = b""
        with open(pdf, "wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    raise HTTPException(
                        413, f"That PDF is bigger than {MAX_PDF_BYTES // (1024 * 1024)} MB. "
                             f"Send it in parts.")
                if len(head) < 5:
                    head += chunk[:5]
                fh.write(chunk)
        if not head.startswith(b"%PDF"):
            raise HTTPException(400, "That isn't a PDF.")
        out.mkdir()
        try:
            files = await run_in_threadpool(pdf_pages.split_in_child, pdf, out, MAX_PDF_PAGES)
        except pdf_pages.PdfError as exc:
            raise HTTPException(exc.status, exc.message)
        base = Path(name or "scan").stem[:60] or "scan"
        items = [(f"{base}-{i:03d}{path.suffix}", path.read_bytes())
                 for i, path in enumerate(files, start=1)]
        with _box_errors():
            bundle = await run_in_threadpool(
                intake.add_photos, pid, items, batch=batch, origin=origin or None,
                hands_free=hands_free, captured=hands_free and not batch)
    finally:
        pdf.unlink(missing_ok=True)
        shutil.rmtree(out, ignore_errors=True)
    doc = bundle.doc
    if bundle.added:
        _photo_arrived()
        _nudge_hands_free(pid, doc=doc)
    numbers = pages_mod.box_numbers(doc)
    return {"added_ids": [p["id"] for p in bundle.added], "duplicates": len(bundle.duplicates),
            "batch": bundle.batch, "number": numbers.get(bundle.batch) if bundle.batch else None,
            "reopened": bundle.reopened, "total": len(doc.get("pages", [])), **_rail(doc, slim)}


@app.post("/api/projects/{pid}/pages/{page_id}/replace")
async def replace_page(pid: str, page_id: str, request: Request, name: str = "",
                       slim: bool = False) -> dict:
    """Retake in place: a new photo, sent as the raw request body, for page ``page_id``.

    It becomes a new page in the old one's place, and the old page goes (see
    intake.replace_page). The answer's ``replaced`` names the page that went; sending
    the same photo again answers with the page as it is, ``replaced`` null.
    """
    require_images_project(pid)
    data = await _image_body(request)
    with _box_errors():
        arrival = await run_in_threadpool(intake.replace_page, pid, page_id, data, name=name)
    doc = arrival.doc
    if arrival.replaced:
        _photo_arrived()
        _nudge_hands_free(pid, doc=doc)
        _quick_look(pid, doc, arrival.page)
    numbers = pages_mod.box_numbers(doc)
    return {"page": arrival.page, "replaced": arrival.replaced,
            "batch": arrival.page["batch"], "number": numbers.get(arrival.page["batch"]),
            "total": len(doc["pages"]), **_rail(doc, slim)}


@app.get("/api/projects/{pid}/pages")
def list_pages(pid: str) -> dict:
    """The page rail's payload. Page text is omitted — a few hundred pages of Korean
    would be several megabytes on every tab switch."""
    require_project(pid)
    return pages_mod.summary(pages_mod.load_pages(pid))


class DeletePages(BaseModel):
    ids: list[str]


@app.post("/api/projects/{pid}/pages/delete")
def delete_pages(pid: str, body: DeletePages) -> dict:
    require_images_project(pid)
    with pages_mod.mutate_pages(pid) as doc:
        removed = pages_mod.delete_pages(doc, body.ids)
    _unlink_page_files(pid, removed)
    return {"ok": True, "removed": len(removed), **_rail(doc)}


class MovePages(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[str]
    batch: str
    before: str | None = None


@app.post("/api/projects/{pid}/pages/move")
def move_pages(pid: str, body: MovePages) -> dict:
    """Move photos, as one block in the order given, into chapter box ``batch`` just
    before the photo ``before`` — or at the end of the box. Every seam whose neighbour
    changes is reset; a photo put back where it already was changes nothing."""
    require_images_project(pid)
    with _box_errors(), pages_mod.mutate_pages(pid) as doc:
        changed = pages_mod.move_pages(doc, body.ids, body.batch, body.before)
    _nudge_hands_free(pid, _SETTLE_STRUCTURE, doc)
    return {"ok": True, "changed": changed, **_rail(doc)}


class NewBox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = ""
    after: str | None = None
    ids: list[str] = Field(default_factory=list)
    # Set by the phone, a share or Telegram, never by the desktop: a hands-free box
    # builds and translates by itself once its photos are all in.
    origin: str | None = None
    hands_free: bool = False


@app.post("/api/projects/{pid}/pages/batches")
def create_page_batch(pid: str, body: NewBox, slim: bool = False) -> dict:
    """Add a chapter box — at the end, or straight after the box ``after`` — and move
    the photos ``ids`` into it, all in one step (see pages.create_box).

    With an ``origin`` this novel already has, it answers with that box and ``created``
    false, so a phone resending after a lost answer never makes a second chapter."""
    require_images_project(pid)
    with _box_errors(), pages_mod.mutate_pages(pid) as doc:
        had = pages_mod.find_box_by_origin(doc, body.origin or "")
        box = pages_mod.create_box(doc, body.label, after=body.after, ids=body.ids,
                                   origin=body.origin or None, hands_free=body.hands_free)
    _nudge_hands_free(pid, _SETTLE_STRUCTURE, doc)
    return {"created": had is None, **_box_answer(doc, box["id"], slim)}


class BoxOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[str]


@app.post("/api/projects/{pid}/pages/batches/order")
def order_page_batches(pid: str, body: BoxOrder) -> dict:
    """Put the chapter boxes in a new order. ``ids`` names every box; the built ones at
    the front keep their place."""
    require_images_project(pid)
    with _box_errors(), pages_mod.mutate_pages(pid) as doc:
        pages_mod.reorder_boxes(doc, body.ids)
    _nudge_hands_free(pid, _SETTLE_STRUCTURE, doc)
    return {"ok": True, **_rail(doc)}


class BoxRename(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str


@app.post("/api/projects/{pid}/pages/batches/{batch_id}")
def rename_page_batch(pid: str, batch_id: str, body: BoxRename) -> dict:
    """Retitle a chapter box. The title becomes the chapter's title when it builds."""
    require_images_project(pid)
    _require_box_id(batch_id)
    with _box_errors(), pages_mod.mutate_pages(pid) as doc:
        pages_mod.rename_box(doc, batch_id, body.label)
    _nudge_hands_free(pid, _SETTLE_STRUCTURE, doc)
    return _box_answer(doc, batch_id)


class DeleteBox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The photos the reader was shown when they confirmed (see pages.delete_box).
    expect_page_ids: list[str] | None = None


@app.post("/api/projects/{pid}/pages/batches/{batch_id}/delete")
def delete_page_batch(pid: str, batch_id: str, body: DeleteBox | None = None,
                      slim: bool = False) -> dict:
    """Delete an unbuilt chapter box and its photos."""
    require_images_project(pid)
    _require_box_id(batch_id)
    expect = body.expect_page_ids if body is not None else None
    with _box_errors(), pages_mod.mutate_pages(pid) as doc:
        removed = pages_mod.delete_box(doc, batch_id, expect)
    _unlink_page_files(pid, removed)
    _nudge_hands_free(pid, _SETTLE_STRUCTURE, doc)
    return {"ok": True, "removed": len(removed), **_rail(doc, slim)}


class Captured(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The chapter number the sender showed while shooting (see pages.set_captured).
    expect_number: int | None = None


@app.post("/api/projects/{pid}/pages/batches/{batch_id}/captured")
def finish_page_batch(pid: str, batch_id: str, body: Captured | None = None,
                      slim: bool = False) -> dict:
    """A hands-free chapter's photos are all in, so it may build. Safe to send twice."""
    require_images_project(pid)
    _require_box_id(batch_id)
    with _box_errors(), pages_mod.mutate_pages(pid) as doc:
        pages_mod.set_captured(doc, batch_id, body.expect_number if body else None)
    _nudge_hands_free(pid, doc=doc)
    return _box_answer(doc, batch_id, slim)


class PageWork(BaseModel):
    ids: list[str] = Field(default_factory=list)
    only_new: bool = False


# Statuses this pipeline sets on itself while work is in flight. Neither is a state
# a page can be left in: the default sweep selects only new/failed, so a page stuck in
# one is invisible to "Read all unread" and can only be recovered by hand.
_TRANSIENT_PAGE_STATUSES = (pages_mod.STATUS_QUEUED, pages_mod.STATUS_RUNNING)


def _resting_status(page: dict) -> str:
    """What a page goes back to when its work never completes.

    NEVER a transient status. ``_run_page_item`` used to read the page's CURRENT
    status as the thing to restore — but by then the page had already been marked
    ``queued`` when the work was accepted, so Stop and a refusal both "restored" it to
    ``queued``, permanently. The page then showed Queued forever while nothing was
    coming for it, and "Read N pages" answered *"There are no pages to do that to"*.

    ``prior_status`` is stashed at queue time and is only trusted while the page is
    actually in flight; once it is at rest again that stash is stale, and the page's
    own status is the truth. That is what keeps a re-read of an already-approved page
    from being downgraded to "not read yet" when it is aborted.
    """
    status = page.get("status") or pages_mod.STATUS_NEW
    if status not in _TRANSIENT_PAGE_STATUSES:
        return status
    prior = page.get("prior_status")
    if prior and prior not in _TRANSIENT_PAGE_STATUSES:
        return prior
    return pages_mod.STATUS_NEW


def _release_queued_pages(pid: str, seqs: set[int] | None = None) -> int:
    """Hand back pages whose work will never run.

    A page is marked ``queued`` when work is accepted for it, and ``ocr-running``
    while it is in flight. If that work is then dropped — Stop, a rate-limit give-up,
    or a worker that died mid-page — nothing used to reset it, and the default sweep
    only selects ``new``/``failed``.

    Covers ``ocr-running`` too, not just ``queued``: when the worker dies partway
    through a page (an OSError applying its result), that page is the one item NOT in
    the pending queue, so releasing only the queue left the single page that was
    actually mid-flight stranded forever.

    Reads before opening the manifest for writing, so a novel with no pages at all
    never gets a ``pages.json`` created as a side effect of pressing Stop.
    """
    doc = pages_mod.load_pages(pid)
    stranded = [p for p in doc.get("pages", [])
                if p.get("status") in _TRANSIENT_PAGE_STATUSES
                and (seqs is None or int(p.get("seq") or -1) in seqs)]
    if not stranded:
        return 0
    # Back to what each page was before, not a blanket "new": re-reading a page that
    # was already approved and then pressing Stop must not discard its approval.
    resting = {p.get("id"): _resting_status(p) for p in stranded}
    with pages_mod.mutate_pages(pid) as live:
        for rec in live.get("pages", []):
            if rec.get("id") in resting:
                rec["status"] = resting[rec["id"]]
                rec.pop("prior_status", None)
    return len(stranded)


def _release_stranded_pages() -> int:
    """Hand back every page the last run left queued or mid-read, in every novel.

    Run once at startup. One unreadable novel is logged and skipped rather than
    stopping the app from starting.
    """
    released = 0
    for project in pj.list_projects():
        if project.get("source_type") != "images" or not project.get("id"):
            continue
        try:
            released += _release_queued_pages(project["id"])
        except Exception as exc:  # noqa: BLE001 — startup must not fail on one novel
            errors.log_error(errors.explain(exc), where=f"startup/{project['id']}")
    return released


def _queue_page_work(pid: str, body: PageWork, kind: str) -> dict:
    project = require_images_project(pid)
    cfg = pj.project_config(load_global_config(), project)
    doc = pages_mod.load_pages(pid)

    if body.ids:
        wanted = [p for p in doc.get("pages", []) if p.get("id") in set(body.ids)]
    elif kind == TASK_OCR:
        wanted = [p for p in doc.get("pages", [])
                  if p.get("status") in (pages_mod.STATUS_NEW, pages_mod.STATUS_FAILED)]
    else:
        # Verifying every page of a long novel roughly doubles the spend, so the
        # default sweep only re-reads the pages the model was unsure about.
        wanted = [p for p in doc.get("pages", [])
                  if p.get("status") == pages_mod.STATUS_NEEDS_CHECK]

    wanted = [p for p in wanted if p.get("status") != pages_mod.STATUS_SKIPPED]
    if not wanted:
        raise HTTPException(400, "There are no pages to do that to.")

    items = [(int(p["seq"]), True, kind) for p in wanted]
    result = _enqueue_task(pid, cfg, items)
    accepted = {int(i) for i in (result.get("queued") or [])}

    # Mark ONLY what the queue actually took. Marking everything up front stranded
    # every page the dedup rejected: it read "Queued" forever while nothing was
    # coming for it, and the default sweep skips that status.
    if accepted:
        with pages_mod.mutate_pages(pid) as live:
            for page in wanted:
                if int(page.get("seq") or -1) in accepted:
                    rec = pages_mod.find_page(live, page["id"])
                    if rec is not None:
                        # Stash what to fall back to BEFORE overwriting it. Marking
                        # the page queued destroys the only record of its real
                        # status, and the abort path then read that back and
                        # "restored" queued — see _resting_status.
                        if rec.get("status") not in _TRANSIENT_PAGE_STATUSES:
                            rec["prior_status"] = rec.get("status") or pages_mod.STATUS_NEW
                        rec["status"] = pages_mod.STATUS_QUEUED
    elif wanted:
        # One operation per page at a time is deliberate (it stops two model calls
        # racing on one page), but silently answering 200 with an empty queue looked
        # like the button was broken.
        raise HTTPException(
            409, "Those pages are already queued or being read. Wait for the current "
                 "run to finish, or press Stop first.")

    result["skipped_busy"] = len(wanted) - len(accepted)
    return result


@app.post("/api/projects/{pid}/pages/ocr")
async def run_page_ocr(pid: str, body: PageWork) -> dict:
    """Read the Korean out of the selected pages (or every unread page)."""
    return _queue_page_work(pid, body, TASK_OCR)


@app.post("/api/projects/{pid}/pages/verify")
async def run_page_verify(pid: str, body: PageWork) -> dict:
    """Proof-read the selected pages against their photos (or every flagged page)."""
    return _queue_page_work(pid, body, TASK_OCR_VERIFY)


class StitchRequest(BaseModel):
    use_model: bool = True
    max_model_seams: int = 25


@app.post("/api/projects/{pid}/pages/stitch")
async def stitch_pages(pid: str, body: StitchRequest) -> dict:
    """Work out how each page joins to the one before it in its chapter box.

    Cheapest first: deterministic rules settle most seams for free, and only the
    genuinely ambiguous ones are batched into a single text-only model call. A seam
    the reader has decided by hand is never revisited, and neither is one the model
    has already decided — re-asking those meant every press spent its call on the same
    first few dozen seams, and the ones after them never reached the model at all.

    Only pages inside one box are paired. A box's first photo starts a chapter, so it
    joins nothing, and a legacy box, built from one pile, is left as it was built.

    A seam carried over from a version-1 build ("migrated") is left alone too. It is
    how that chapter's text was built and translated; re-deciding it would rewrite an
    untouched chapter on the next build and ask for it to be translated again.
    """
    project = require_images_project(pid)
    cfg = pj.project_config(load_global_config(), project)
    doc = pages_mod.load_pages(pid)
    by_id = {p["id"]: p for p in doc.get("pages", [])}
    texts = {page_id: page.get("text") or "" for page_id, page in by_id.items()}
    locked = {b["id"] for b in doc.get("batches", []) if b.get("legacy")}
    seams = pages_mod.seam_neighbours(doc)

    decided: dict[str, dict] = {}
    unsure: list[tuple[str, str, str]] = []
    for page_id, prev_id in seams.items():
        page = by_id[page_id]
        if (prev_id is None or page.get("batch") in locked
                or page.get("join_prev_source") in ("user", "model", "migrated")):
            continue
        if not (pages_mod.page_has_text(by_id[prev_id]) and pages_mod.page_has_text(page)):
            continue  # nothing to read on one side; the seam waits for its text
        join = propose_join(texts[prev_id], texts[page_id], by_id[prev_id], page)
        decided[page_id] = {"join_prev": join.kind, "join_glue": join.glue,
                            "join_prev_source": "auto", "join_reason": join.reason}
        if join.needs_model:
            unsure.append((page_id, texts[prev_id], texts[page_id]))

    usage, cost, asked = {}, 0.0, 0
    if body.use_model and unsure:
        batch = unsure[:max(1, body.max_model_seams)]
        asked = len(batch)
        translator = Translator(cfg.anthropic, cfg.translation)
        decisions, usage, cost = await run_in_threadpool(
            ocr.stitch_boundaries, translator, [(a, b) for _id, a, b in batch])
        for decision in decisions:
            page_id = batch[decision.i - 1][0]
            decided[page_id] = {"join_prev": decision.join, "join_glue": decision.glue,
                                "join_prev_source": "model",
                                "join_reason": decision.note or "decided by reading both pages"}

    # The model call takes a while, and the reader can move, retype or decide pages
    # meanwhile. A decision only lands on a seam that is still the one it was made for:
    # the same two pages, the same two texts, and not since decided by hand. Written
    # anyway, it would describe a page break that no longer exists.
    written: list[dict] = []
    with pages_mod.mutate_pages(pid) as live:
        now = pages_mod.seam_neighbours(live)
        live_by_id = {p["id"]: p for p in live.get("pages", [])}
        for page_id, fields in decided.items():
            rec, prev_id = live_by_id.get(page_id), seams[page_id]
            if (rec is None or now.get(page_id) != prev_id
                    or rec.get("join_prev_source") == "user"
                    or (rec.get("text") or "") != texts[page_id]
                    or (live_by_id[prev_id].get("text") or "") != texts[prev_id]):
                continue
            rec.update(fields)
            rec["join_prev_id"] = prev_id
            written.append(fields)
        totals = live.setdefault("totals", {})
        totals["cost_usd"] = round(float(totals.get("cost_usd") or 0.0) + cost, 6)

    gaps = sum(1 for f in written if f["join_prev"] == "gap")
    _nudge_hands_free(pid, doc=live)
    return {"ok": True, "seams": len(written), "asked_model": asked,
            "gaps": gaps, "remaining": len(unsure) - asked, "cost_usd": cost,
            "usage": usage, "pages": pages_mod.summary(live)}


class BuildChapters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include: str = "approved"     # approved | all
    append: bool = True
    force: bool = False
    # A dry run: the answer a build would give, with nothing written.
    preview: bool = False
    # Each chapter box is one chapter, so there is nothing to choose. Still accepted
    # as "batch"/"boxes", the only ones that meant that; a pile mode is refused.
    mode: str | None = None


# A chapter whose English exists, whatever its checks said: what the Chapters tab and
# the Build dialog show as translated.
_HAS_ENGLISH = (state_mod.STATUS_TRANSLATED, state_mod.STATUS_VALIDATED,
                state_mod.STATUS_NEEDS_REVIEW)


def _box_as_shown(waiting: dict, shown: dict[str, int | None]) -> str:
    """A waiting box named as the Pages tab names it now, and, when starting over will
    renumber it, as what it will become. Named only by its new number, it pointed at
    whichever box shows that number now — a built chapter with nothing wrong with it."""
    now, then = shown.get(waiting["batch"]), waiting["number"]
    if now == then:
        return f"Chapter {then}"
    if now is None:
        return f"The chapters built before chapter boxes (would become chapter {then})"
    return f"Chapter {now} (would become chapter {then})"


def _english_filed(cfg: Config, state: State):
    """Whether any English is filed under a chapter number: by its status, or by a
    translation on disk whatever the status says now. A re-translate that was stopped or
    that failed leaves the old English in place, marked pending or failed, and the reader
    still shows it beside whatever Korean that number holds."""
    on_disk: set[int] = set()
    for folder in (cfg.paths.output_dir, cfg.paths.audit_dir):
        try:
            names = [f.stem.split("-", 1)[-1] for f in folder.glob("chapter-*.md")]
        except OSError:
            continue
        on_disk |= {int(tail) for tail in names if tail.isdigit()}
    return lambda index: (index in on_disk
                          or (state.get(index) or {}).get("status") in _HAS_ENGLISH)


def _plan_build(pid: str, cfg: Config, doc: dict, body: BuildChapters, *,
                hold=None) -> tuple[ocr_build.BoxBuild, list[str]]:
    """Work out what a build does, and what it has to say about it.

    One path for a real build and a preview, so the dialog shows exactly what pressing
    Build will do. A real build raises where it has to refuse; a preview reports the
    same thing and carries on, since showing why is its whole job.
    """
    existing = pj.load_text_chapters(pid)
    recorded = (doc.get("build") or {}).get("chapters") or 0
    # source.json is unreadable, or an earlier build stopped halfway. Adding to it now
    # would put a chapter under the wrong number.
    cannot_add = recorded != len(existing)
    if body.append and cannot_add:
        raise HTTPException(
            409, f"The chapter list holds {len(existing)} chapter(s), but the chapter "
                 f"boxes were last built into {recorded}. Use Start over to rebuild the "
                 f"chapters from the boxes.")
    state = State.load(cfg.paths.state_file)
    has_english = _english_filed(cfg, state)
    # Counted up to the chapters the boxes were built into as well. An unreadable
    # source.json reads as no chapters, which is exactly when an append is refused and
    # sends the reader to Start over — and counted from it alone, starting over then
    # renumbered translated chapters without asking.
    built = max(len(existing), pages_mod.chapter_count(doc))
    # Taken before the build: starting over drops the empty boxes and numbers the rest
    # again, so the number a box is about to get can be another box's on the Pages tab.
    shown = pages_mod.box_numbers(doc)
    was_chapter = {box["id"]: box.get("chapter") for box in doc["batches"]}

    res = ocr_build.build_boxes(doc, existing, include=body.include, append=body.append,
                                hold=hold)
    warnings = list(res.warnings)

    # Whether the English filed under chapter k was made from the Korean it holds now.
    # Starting over adds every chapter again, and most keep their number and text, so
    # their English is still their own.
    def made_from(k: int) -> bool:
        stored = (state.get(k) or {}).get("source_hash")
        return (k <= len(res.chapters) and bool(stored)
                and stored == res.chapters[k - 1].metrics.content_hash)

    # The translated chapters a start over would leave beside other Korean: a number that
    # now holds another chapter's text, or one no box builds any more. Any English counts,
    # not only validated English: a chapter its check flagged, one not checked yet, or one
    # whose re-translate was stopped was renumbered all the same. A chapter that keeps its
    # number and its Korean isn't: counted, retiring an emptied last chapter warned of
    # renumbering every chapter before it, and invited the reader to pay for them again.
    finished = [] if body.append else [
        i for i in range(1, built + 1) if has_english(i) and not made_from(i)]

    if not body.append:
        # Starting over with a box that isn't ready would stop there and quietly drop
        # every chapter after it — a shorter novel, re-padded chapter files, and
        # exports missing their ends.
        not_ready = [w for w in res.waiting if w["blocked_by"] is None]
        if not_ready and not body.preview:
            raise HTTPException(
                400, "Starting over rebuilds every chapter, so every box has to be ready "
                     "first. " + " ".join(f"{_box_as_shown(w, shown)}: {w['reasons'][0]}"
                                          for w in not_ready))
        if finished and not body.force:
            # Says what to press in the confirm it is shown in, which has nothing called
            # "append". Never Build: starting over is often how a reader retires an
            # emptied chapter, when Build has nothing to add and points back here, and
            # the two messages sent them back and forth.
            way_on = ("The chapter list no longer matches the boxes, so it can't be "
                      "added to: Start over anyway is the way to rebuild it."
                      if cannot_add else
                      "Cancel to keep their numbers, or Start over anyway to redo them.")
            refusal = (f"Rebuilding would renumber {len(finished)} chapter(s) you've "
                       f"already translated. {way_on}")
            if not body.preview:
                raise HTTPException(400, refusal)
            warnings.append(refusal)

    if not body.preview and not (res.added or res.refreshed or res.updated):
        if res.waiting:
            first = res.waiting[0]
            raise HTTPException(400, f"No chapter is ready to build yet. Chapter "
                                     f"{first['number']}: {first['reasons'][0]}")
        if not doc.get("pages"):
            raise HTTPException(400, "There are no photos to build yet. Add each "
                                     "chapter's photos first.")
        raise HTTPException(400, "Every chapter is already up to date.")

    # A chapter added again over English that isn't its own: from the same box, it is this
    # chapter with its text changed since; from another box, a new chapter on a number
    # whose English is another chapter's — Start over anyway leaves the translations of
    # the chapters it moved or dropped where they were. Said nowhere, the new chapter's
    # Korean sat beside another chapter's English.
    box_of = {box["chapter"]: box["id"] for box in doc["batches"] if box.get("chapter")}
    unmade = [k for k in res.added if has_english(k) and not made_from(k)]
    same_box = [k for k in unmade if was_chapter.get(box_of.get(k)) == k]
    new_here = [k for k in unmade if k not in same_box]

    # Only a chapter that has English to go stale is worth a warning. Said of every
    # refreshed chapter, it kept the dialog open after adding a photo to a chapter
    # nobody had translated, to claim a translation that doesn't exist.
    stale = [k for k in res.refreshed if has_english(k)] + same_box
    if stale:
        which = ", ".join(str(i) for i in stale)
        warnings.append(
            f"Chapter {which} updated from pages you corrected. Their English was "
            f"translated from the old text, so re-translate them when you're ready."
            if len(stale) == 1 else
            f"Chapters {which} were updated from pages you corrected. Their English "
            f"was translated from the old text, so re-translate them when you're ready."
        )
    for k in new_here:
        warnings.append(
            f"Chapter {k} is new, but the English of an earlier chapter {k} is still filed "
            f"under its number. Translate chapter {k} before reading it.")
    return res, warnings


def _build_answer(res: ocr_build.BoxBuild, warnings: list[str], *, preview: bool) -> dict:
    return {"ok": True, "preview": preview, "chapters": len(res.chapters),
            "added": res.added, "refreshed": res.refreshed, "updated": res.updated,
            "waiting": res.waiting, "warnings": warnings,
            "unworked_seams": res.unworked_seams}


@app.post("/api/projects/{pid}/pages/build")
def build_pages_into_chapters(pid: str, body: BuildChapters) -> dict:
    """Turn the chapter boxes into chapters (source.json): each box is one chapter, in
    box order.

    After this the novel is ordinary: translate, validate, read and export all work
    unchanged. Appending is the default so photographing chapter 13 never renumbers
    chapters 1-12 or orphans their finished translations, and a built chapter whose
    photos changed since is rebuilt in place.
    """
    project = require_images_project(pid)
    if body.mode not in (None, "", "batch", "boxes"):
        raise HTTPException(
            400, "Each chapter box builds one chapter now, so there are no build modes "
                 "to choose from. Reload the page.")
    if body.include not in ("approved", "all"):
        raise HTTPException(400, "include must be 'approved' or 'all'.")
    cfg = pj.project_config(load_global_config(), project)

    if body.preview:
        res, warnings = _plan_build(pid, cfg, pages_mod.load_pages(pid), body)
        return _build_answer(res, warnings, preview=True)

    res, warnings, project = _run_build(pid, cfg, project, body)
    # A phone chapter built here by hand is translated by itself, as it would have been.
    _nudge_hands_free(pid)
    return {**_build_answer(res, warnings, preview=False),
            "project": project_summary(project)}


def _run_build(pid: str, cfg: Config, project: dict, body: BuildChapters, *, hold=None
               ) -> tuple[ocr_build.BoxBuild, list[str], dict]:
    """Build the boxes into chapters and record it: the desktop's Build, and the
    automatic one, which passes hands-free's ``hold``. Raises where a build refuses."""
    # The whole build holds the manifest lock: read, work out, write source.json,
    # record. Built from a copy read without it, an upload, a move or an OCR result
    # landing meanwhile was recorded as built without ever reaching a chapter, and two
    # builds at once could both append the same chapter.
    with pages_mod.mutate_pages(pid) as doc:
        res, warnings = _plan_build(pid, cfg, doc, body, hold=hold)
        pj.cache_source(pid, res.chapters)
        # A stale cache would translate the PREVIOUS build's chapters.
        _chapter_cache.pop(pid, None)
        legacy = {b["id"] for b in doc["batches"] if b.get("legacy")}
        doc["build"] = {
            "mode": "boxes", "at": pages_mod.now_iso(),
            "chapters": len(res.chapters), "warnings": warnings,
            # The only record of which photos each chapter came from: the reader's
            # Photo view shows them, in this order.
            "page_map": res.page_map,
            # The boxes say what is built now. Kept because an older copy of the app
            # reads it to tell built pages from new ones.
            "used_page_ids": sorted({i for ids in res.page_map.values() for i in ids}
                                    | {p["id"] for p in doc["pages"] if p["batch"] in legacy}),
        }

    # After the lock, which also orders the saves: an error writing project.json can
    # no longer leave source.json written and the manifest not. Outside it, two builds'
    # tails can finish in either order, so this records the chapter list as it is now
    # rather than as this build left it — the earlier build finishing last used to write
    # its smaller count, and pad the chapter files to its narrower width. project.json
    # is read again for the same reason: the copy from before the lock would undo a
    # rename made during the build. A build that got here wrote at least one chapter,
    # so none read back means the read failed, and this build's count stands.
    total = len(pj.load_text_chapters(pid)) or len(res.chapters)
    project = pj.get_project(pid) or project
    project["chapter_count"] = total
    pj._atomic_write_json(pj.PROJECTS_DIR / pid / "project.json", project)
    _normalize_chapter_padding(pid, total)
    _invalidate_consistency(pid)
    return res, warnings, project


@app.get("/api/projects/{pid}/pages/{page_id}")
def get_page(pid: str, page_id: str) -> dict:
    require_project(pid)
    _doc, page = _page_by_id(pid, page_id)
    return page


@app.get("/api/projects/{pid}/pages/{page_id}/image")
def get_page_image(pid: str, page_id: str) -> Response:
    """Serve one page photo.

    The path comes from the manifest, never from the URL — a page id is only ever a
    lookup key. File bytes are never rewritten, so the response is immutable.
    """
    require_project(pid)
    path = pages_mod.resolve_page_file(pid, page_id)
    if path is None:
        raise HTTPException(404, "That page image isn't here.")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})


class PageUpdate(BaseModel):
    text: str | None = None
    status: str | None = None
    join_prev: str | None = None
    join_glue: str | None = None
    heading: str | None = None
    hint: str | None = None


@app.post("/api/projects/{pid}/pages/{page_id}")
def update_page(pid: str, page_id: str, body: PageUpdate) -> dict:
    """Save a reader's corrections to one page."""
    require_images_project(pid)
    _page_by_id(pid, page_id)

    if body.status is not None and body.status not in pages_mod.STATUSES:
        raise HTTPException(400, "Unknown page status.")
    if body.join_prev is not None and body.join_prev not in pages_mod.JOIN_KINDS:
        raise HTTPException(400, "Unknown page join.")

    with pages_mod.mutate_pages(pid) as doc:
        rec = pages_mod.find_page(doc, page_id)
        if rec is None:
            raise HTTPException(404, "That page isn't in this novel.")
        before = pages_mod.seam_inputs(rec)
        if body.text is not None:
            rec["text"] = body.text
            rec["chars"] = len(body.text)
            rec["hangul_fraction"] = round(hangul_fraction(body.text), 3)
            # A hand-edited page is the reader's word, so it stops being "needs check"
            # unless they explicitly said otherwise in the same request. A skipped page
            # stays skipped: tidying a cover's text put the cover into the next build of
            # its chapter, and clearing it held the chapter back, telling the reader to
            # do the Skip they had already done.
            if body.status is None and rec.get("status") != pages_mod.STATUS_SKIPPED:
                rec["status"] = pages_mod.STATUS_EDITED
        if body.heading is not None:
            rec["heading"] = body.heading.strip() or None
        if pages_mod.seam_inputs(rec) != before:
            pages_mod.reopen_seams(doc, rec)
        if body.status is not None:
            rec["status"] = body.status
        if body.join_prev is not None:
            rec["join_prev"] = body.join_prev
            rec["join_prev_source"] = "user"  # never overwritten by a later re-run
            rec["join_reason"] = "set by you"
            # Decided against the photo before it NOW, so moving either of them later
            # clears the decision instead of leaving it on a page break it wasn't
            # made for.
            rec["join_prev_id"] = pages_mod.seam_neighbours(doc).get(page_id)
        if body.join_glue is not None:
            rec["join_glue"] = body.join_glue
        if body.hint is not None:
            rec["hint"] = body.hint[:500]
        # A skip or un-skip moves a seam, and a join set on a chapter's first photo has
        # nothing to join; settle both now, so the answer is what was saved.
        pages_mod.normalize(doc)
    # A correction arrives as several autosaves, and a typed page counts as approved, so
    # a chapter waits a while after the last one rather than building half-corrected.
    _nudge_hands_free(pid, _SETTLE_TEXT if body.text is not None else _SETTLE_STATUS, doc)
    return {**rec, "rev": doc["rev"]}


def _checked_status(value: str | None) -> str | None:
    """Refuse a status this app does not define, rather than storing it.

    An unknown value would persist happily, show as a blank pill, and match no filter --
    a typo that looks like data loss. One shared check because the same field is settable
    on a project and on a series.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if text not in pj.NOVEL_STATUSES:
        raise HTTPException(
            400, f"status must be one of {', '.join(pj.NOVEL_STATUSES)}")
    return text


class ProjectUpdate(BaseModel):
    name: str | None = None
    style_note: str | None = None
    instructions: str | None = None
    honorific_note: str | None = None
    archived: bool | None = None
    status: str | None = None


@app.post("/api/projects/{pid}")
def update_project(pid: str, body: ProjectUpdate) -> dict:
    """Rename a novel and/or edit its per-novel translation style settings."""
    project = require_project(pid)
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if "status" in fields:
        fields["status"] = _checked_status(fields["status"])
        # A member's status lives on its series, so write it there instead of onto the
        # document. Otherwise marking part 2 "completed" would leave parts 1, 3 and 4
        # saying "ongoing", and the shelf would contradict itself about one novel.
        series = series_mod.series_for_project(pid)
        if series:
            series["status"] = fields.pop("status")
            series_mod.write_series(series)
    project = pj.update_project(pid, **fields) if fields else project
    return project_summary(project)


@app.get("/api/projects/{pid}/search")
def search_chapters(pid: str, q: str = "") -> dict:
    """Case-insensitive substring search over the translated chapter text."""
    _, cfg = project_cfg(pid)
    needle = (q or "").strip().lower()
    if not needle:
        return {"results": []}
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    results = []
    for ch in chapters:
        path = cfg.paths.output_dir / chapter_filename(ch.index, total)
        text = _safe_read(path)
        if text is None:
            continue
        pos = text.lower().find(needle)
        if pos == -1:
            continue
        start, end = max(0, pos - 40), min(len(text), pos + len(needle) + 60)
        snippet = (("…" if start else "") + text[start:end].replace("\n", " ").strip()
                   + ("…" if end < len(text) else ""))
        results.append({"index": ch.index, "title": ch.title, "snippet": snippet})
    return {"results": results}


def _safe_name(name: str) -> str:
    base = re.sub(r"[^\w\- ]+", "", name or "novel").strip().replace(" ", "_")
    return base[:60] or "novel"


def _attachment(filename: str) -> str:
    """A Content-Disposition value that survives a non-latin-1 filename.

    HTTP headers are latin-1. ``_safe_name`` uses ``\\w``, which in Python is
    Unicode-aware and therefore KEEPS Hangul — so a hand-built
    ``filename="밥만_했는데.epub"`` raised UnicodeEncodeError inside the server and the
    download returned 500. That is most of this library: nearly every novel here has
    a Korean title.

    RFC 5987's ``filename*`` carries the real name, with a plain ASCII ``filename``
    as the fallback for anything that doesn't understand it. (FileResponse already
    does this for the epub and bundle downloads; these hand-built headers didn't.)
    """
    ascii_fallback = (unicodedata.normalize("NFKD", filename)
                      .encode("ascii", "ignore").decode("ascii").strip("_- ") or "novel")
    return (f'attachment; filename="{ascii_fallback}"; '
            f"filename*=UTF-8''{urllib.parse.quote(filename, safe='')}")


def _translated_chapters(pid: str, cfg: Config) -> list[tuple[int, str, str]]:
    """(index, title, markdown) for every chapter that has a written translation."""
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    out = []
    for ch in chapters:
        path = cfg.paths.output_dir / chapter_filename(ch.index, total)
        text = _safe_read(path)
        if text is not None:
            out.append((ch.index, ch.title, text))
    return out


_CHAPTER_FILE_RE = re.compile(r"^chapter-(\d+)\.md$")


def _translated_chapters_local(cfg: Config) -> list[tuple[int, str, str]]:
    """Same as ``_translated_chapters`` but from DISK ONLY — no source document fetch.

    ``_translated_chapters`` goes through ``get_chapters``, which on a cold cache fetches
    the live Google Doc (``includeTabsContent=True``) purely to enumerate indices and
    titles. That's a multi-second network round trip per novel, so a library-wide sweep
    across dozens of novels took minutes and hammered the Docs API for data it then threw
    away — the text being scanned is the English output, which is already on disk.

    Titles come from ``state.json`` (recorded there when each chapter was written), so
    this needs no network and works offline.
    """
    out_dir = cfg.paths.output_dir
    try:
        names = sorted(p.name for p in out_dir.iterdir() if p.is_file())
    except OSError:
        return []
    state = State.load(cfg.paths.state_file)
    out: list[tuple[int, str, str]] = []
    for name in names:
        m = _CHAPTER_FILE_RE.match(name)
        if not m:
            continue
        idx = int(m.group(1))
        text = _safe_read(out_dir / name)
        if text is None:
            continue
        title = (state.get(idx) or {}).get("title") or f"Chapter {idx}"
        out.append((idx, title, text))
    out.sort(key=lambda r: r[0])
    return out


@app.get("/api/projects/{pid}/export/doc")
def plan_doc_export(pid: str, content: str = "translation") -> dict:
    """What writing this novel to a Google Doc would produce. Writes nothing.

    Separate from doing it, for the same reason the posting plan is separate from a
    posting run: the chapter count, how many documents it needs and any chapter that
    would not come back byte-identical are all worth seeing first.
    """
    try:
        out = doc_export.plan(pid, content=content)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    out.pop("_parts", None)
    out["can_write"] = _google_can_write(load_global_config().google.token_file)
    return out


@app.post("/api/projects/{pid}/export/doc")
async def run_doc_export(pid: str, content: str = "translation") -> dict:
    """Write this novel out to a new Google Doc, one tab per chapter.

    Creates a document and points nothing at it — no project is flipped to it, no
    ``source.json`` is rewritten, no hash re-stamped. That is why this can be offered
    without the care the posting run needs: the worst outcome is a document in Drive that
    the user deletes.

    Uses the SAVED credentials rather than ``get_credentials``, so it can never open a
    consent window from inside a request. A token without the write scope is refused by
    ``require_scopes`` before anything is created, and the error layer explains it as a
    permission to grant rather than as a document to re-share.
    """
    cfg = load_global_config()
    creds = await run_in_threadpool(load_saved_credentials, cfg.google.token_file)
    google_auth.require_scopes(creds, google_auth.WRITE_SCOPES)
    service = build_docs_service(creds)
    try:
        return await run_in_threadpool(
            doc_export.export_novel, pid, service, content=content)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/projects/{pid}/export")
def export_novel(pid: str, format: str = "md") -> Response:
    """Download the finished translation as Markdown, plain text, or EPUB."""
    project, cfg = project_cfg(pid)
    items = _translated_chapters(pid, cfg)
    if not items:
        raise HTTPException(400, "No translated chapters to export yet.")
    name = project.get("name", "novel")
    fmt = (format or "md").lower()

    if fmt == "epub":
        out_path = pj.PROJECTS_DIR / pid / "export.epub"
        build_epub(name, "Night Reader", [(t, body) for _i, t, body in items], out_path)
        return FileResponse(out_path, media_type="application/epub+zip",
                            filename=f"{_safe_name(name)}.epub")
    if fmt == "txt":
        parts = [f"{t}\n\n{re.sub(r'[*_#>`]', '', body).strip()}\n" for _i, t, body in items]
        content, media, ext = "\n\n\n".join(parts) + "\n", "text/plain; charset=utf-8", "txt"
    else:
        parts = [f"# {t}\n\n{body.strip()}\n" for _i, t, body in items]
        content, media, ext = "\n\n".join(parts) + "\n", "text/markdown; charset=utf-8", "md"
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": _attachment(f"{_safe_name(name)}.{ext}")})


@app.get("/api/projects/{pid}/bundle")
def export_project_bundle(pid: str, images: bool = False) -> Response:
    """Download this one novel as a portable .zip (chapters, glossary, progress,
    and the cached source) — move it to another device or keep it as a backup.

    ``images=1`` also packs the original page photos of a scanned novel, so the
    copy can be re-read and re-checked against its sources on the other device.
    """
    project = require_project(pid)
    path = pj.export_bundle([pid], include_images=images)
    name = _safe_name(project.get("name", "novel"))
    return _bundle_response(path, f"{name}.novel.zip")


@app.get("/api/projects/{pid}/chapters")
def list_chapters(pid: str, refresh: bool = False) -> dict:
    project, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg, refresh=refresh)
    offline = pid in _offline_projects
    total = len(chapters)
    file_total = _output_total(pid, chapters)  # pad chapter-NN.md to match files on disk
    # Don't overwrite the saved chapter_count from an offline copy — it may be partial.
    if not offline and project.get("chapter_count") != total:  # cache total for the library
        project["chapter_count"] = total
        # Atomic write so a concurrent reader / crash can't truncate project.json
        # (a corrupt project.json would otherwise hide the whole novel).
        pj._atomic_write_json(pj.PROJECTS_DIR / pid / "project.json", project)
    state = State.load(cfg.paths.state_file)
    series, mapping = series_of(pid)
    mapped = series_mod.globals_by_index(mapping, pid) if series else {}
    rows = [chapter_row(ch, cfg, state, file_total, mapped.get(ch.index)) for ch in chapters]
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"project": project, "total": total, "chapters": rows,
            "counts": counts, "totals": state.totals(), "offline": offline,
            # None on every healthy novel. Never computed for an offline copy: that reads
            # from a cached source, so "drifted" there would be an artefact of the cache,
            # and the page has no Translate button to warn away from anyway.
            "index_drift": None if offline else index_drift(chapters, state, rows),
            "series": _series_brief(series, mapping, pid)}


def _series_brief(series: dict | None, mapping: dict | None, pid: str) -> dict | None:
    """Just enough about the series for a chapter list or reader header."""
    if series is None:
        return None
    members = series_mod.member_ids(series)
    position = members.index(pid) if pid in members else 0
    return {
        "id": series["id"],
        "name": series.get("name") or "",
        "part": position + 1,
        "parts": len(members),
        "resolved": bool(mapping),
        "first": (mapping or {}).get("first"),
        "last": (mapping or {}).get("last"),
    }


@app.get("/api/projects/{pid}/chapters/{index}")
def chapter_detail(pid: str, index: int) -> dict:
    project, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    out_path = cfg.paths.output_dir / chapter_filename(index, total)
    translation = _safe_read(out_path) if out_path.exists() else None
    if translation is None:
        # A needs-review chapter's translation lives only in audit/ — surface it so the
        # chapter is readable and reviewable instead of appearing untranslated.
        translation = read_audit_translation(cfg.paths.audit_dir, index, total)
    rec = State.load(cfg.paths.state_file).get(index) or {}
    series, mapping = series_of(pid)
    prev_ref = next_ref = None
    if series is not None:
        prev_ref, next_ref = series_mod.neighbours(series, mapping, pid, index)
    # Show the Korean AS THE MODEL SAW IT — export header (incl. the repeated chapter
    # number) and closing copyright notice removed — so the side-by-side view lines up.
    clean_source, number = strip_source_header(ch.text)
    clean_source = strip_export_footer(clean_source)
    return {
        "index": index,
        "title": ch.title,
        "number": number,
        "language": classify(ch, cfg),
        "source": clean_source,
        "translation": translation,
        "status": rec.get("status", "pending"),
        # The English below was made from DIFFERENT Korean than the source above — a
        # rebuild or a page correction moved it. The translation is still served (it
        # is real work the user paid for), but the reader has to say so rather than
        # present the two side by side as if they matched.
        "source_changed": source_changed(ch, rec),
        "validation": rec.get("validation"),
        "failures": rec.get("failures", []),
        "diagnosis": diagnose(rec.get("failures", []), rec.get("validation")),
        "flags": failure_flags(rec.get("failures", [])),
        "meaning": {"status": (rec.get("meaning") or {}).get("status"),
                    "issues": [] if source_changed(ch, rec)
                              else meaning_mod.open_issues(rec, translation or "")},
        "manual_edit": rec.get("manual_edit", False),
        "has_previous": previous_chapter_path(cfg.paths.output_dir, index, total).exists(),
        "offline": pid in _offline_projects,
        # In a series, the chapters either side of this one — which may live in a
        # DIFFERENT Google Doc. Handing the reader resolved refs is what lets chapter 100
        # flow into the next document's chapter 1 without the reader knowing or caring
        # that they are separate novels.
        "series": _series_brief(series, mapping, pid),
        "global": (series_mod.globals_by_index(mapping, pid).get(index) or {}).get("global")
                  if series else None,
        "prev": prev_ref,
        "next": next_ref,
        # For a scanned novel, the photos this chapter was built from — the truest
        # source there is, and what makes a translation traceable back to the page.
        # Each chapter box records its photos as it builds; chapters built from one
        # pile before chapter boxes existed genuinely can't say which photo went
        # where, so they return nothing rather than guessing.
        "page_ids": _chapter_page_ids(project, index),
    }


def _chapter_page_ids(project: dict, index: int) -> list[str]:
    if project.get("source_type") != "images":
        return []
    doc = pages_mod.load_pages(project["id"])
    present = {page["id"] for page in doc["pages"]}
    # The build record still lists a photo deleted since; it would only show as a
    # broken image.
    return [page_id for page_id in
            ((doc.get("build") or {}).get("page_map") or {}).get(str(index)) or []
            if page_id in present]


@app.get("/api/projects/{pid}/chapters/{index}/previous")
def chapter_previous(pid: str, index: int) -> dict:
    """The retained prior translation (kept when a re-translate/edit overwrites it),
    so the reader can show old-vs-new and offer a one-click revert."""
    project, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    prev = previous_chapter_path(cfg.paths.output_dir, index, total)
    if not prev.exists():
        raise HTTPException(404, "no previous version")
    return {"index": index, "translation": prev.read_text(encoding="utf-8")}


class ChapterEdit(BaseModel):
    translation: str


@app.put("/api/projects/{pid}/chapters/{index}")
def save_chapter(pid: str, index: int, body: ChapterEdit) -> dict:
    """Save a hand-edited translation. Marks the chapter validated (user-approved)."""
    project, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    text = body.translation.strip()
    if not text:
        raise HTTPException(400, "The translation is empty.")
    write_chapter_file(cfg.paths.output_dir, index, total, text)
    with mutate_state(cfg.paths.state_file) as state:
        state.update(
            index,
            status=state_mod.STATUS_VALIDATED,
            title=ch.title,
            source_hash=ch.metrics.content_hash,
            failures=[],
            manual_edit=True,
        )
    return {"ok": True, "status": state_mod.STATUS_VALIDATED}


def _chapter_problems(pid: str, cfg: Config, index: int) -> dict:
    """Scan a chapter's saved translation for problems: leaked AI reasoning,
    untranslated Korean, and the length/structure validation checks."""
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)  # match the on-disk chapter-NN.md pad width
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    path = cfg.paths.output_dir / chapter_filename(index, total)
    if not path.exists():
        return {"index": index, "translated": False, "ok": True, "auto_fixable": False, "problems": []}
    text = path.read_text(encoding="utf-8")

    problems: list[dict] = []
    leaks = find_leaks(text)
    if leaks:
        problems.append({"type": "reasoning_leak", "severity": "high", "auto_fixable": True,
                         "message": f"AI reasoning/notes left in the text — e.g. “{leaks[0][:90]}”"})
    kf = korean_fraction(text)
    if kf > 0.02:
        cleaned, _ = strip_reasoning(text)
        problems.append({"type": "untranslated_korean",
                         "severity": "high" if kf > 0.10 else "medium",
                         "auto_fixable": korean_fraction(cleaned) <= 0.02,
                         "message": f"Untranslated Korean remains (~{round(kf * 100)}% of the text)"})
    # Pass the glossary: without it the pronoun check is skipped entirely, so "Check
    # chapter" reported a mis-gendered chapter as clean — and Fix automatically could
    # re-mark it validated, silently clearing the flag.
    # Measure against the source WITHOUT the export header/footer — the same text the
    # pipeline validated against, so "Check chapter" can't disagree with the run that
    # produced the chapter (see pipeline.stripped_chapter).
    val = validate_translation(stripped_chapter(ch), text, cfg.validation, glossary_for(cfg, ch))
    for f in val.failures:
        if "leaked" in f or "untranslated Korean" in f:
            continue  # already reported above with a fix path
        if _PRONOUN_FAILURE_RE.match(f.strip()):
            problems.append({"type": "pronoun", "severity": "high", "auto_fixable": False,
                             "message": diagnose([f])[0]["message"]})
            continue
        problems.append({"type": "structure", "severity": "medium", "auto_fixable": False, "message": f})
    for w in val.warnings:
        problems.append({"type": "warning", "severity": "low", "auto_fixable": False, "message": w})

    return {"index": index, "translated": True, "problems": problems,
            "auto_fixable": any(p["auto_fixable"] for p in problems), "ok": not problems}


@app.get("/api/projects/{pid}/chapters/{index}/scan")
def scan_chapter(pid: str, index: int) -> dict:
    _, cfg = project_cfg(pid)
    return _chapter_problems(pid, cfg, index)


@app.post("/api/projects/{pid}/chapters/{index}/scan/deep")
async def scan_chapter_deep(pid: str, index: int) -> dict:
    """Deep check: have Claude read the whole chapter and flag any non-story text the
    regex can't anticipate (anywhere, not just the first line). Uses your plan."""
    _, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)  # match the on-disk chapter-NN.md pad width
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    path = cfg.paths.output_dir / chapter_filename(index, total)
    if not path.exists():
        raise HTTPException(400, "This chapter isn't translated yet.")
    text = path.read_text(encoding="utf-8")
    translator = Translator(cfg.anthropic, cfg.translation)
    try:
        snippets = await run_in_threadpool(translator.find_meta_leaks, text)
    except RateLimitedError as exc:
        raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
    except TranslatorError as exc:
        raise HTTPException(502, f"Deep check failed: {exc}")

    base = _chapter_problems(pid, cfg, index)  # include the fast regex findings too
    seen = {p["message"] for p in base["problems"]}
    for s in snippets:
        if s and s in text and s[:120] not in seen:
            base["problems"].append({"type": "ai_detected", "severity": "high",
                                     "auto_fixable": True, "snippet": s, "message": s[:120]})
    base["auto_fixable"] = any(p["auto_fixable"] for p in base["problems"])
    base["ok"] = not base["problems"]
    base["deep"] = True
    return base


class FixRequest(BaseModel):
    remove: list[str] = []  # exact snippets to delete (from the AI deep-check)


@app.post("/api/projects/{pid}/chapters/{index}/fix")
def fix_chapter(pid: str, index: int, body: FixRequest = FixRequest()) -> dict:
    """Auto-resolve what's safe to fix in place: strip leaked AI reasoning / source
    echoes, plus any exact snippets the deep-check flagged. Issues that need a
    re-translate are reported back unchanged."""
    _, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)  # match the on-disk chapter-NN.md pad width
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    path = cfg.paths.output_dir / chapter_filename(index, total)
    if not path.exists():
        raise HTTPException(400, "This chapter isn't translated yet.")

    text = path.read_text(encoding="utf-8")
    text, snip_removed = remove_snippets(text, body.remove)
    cleaned, removed = strip_reasoning(text)
    fixed = (snip_removed > 0 or bool(removed)) and bool(cleaned.strip())
    if fixed:
        # Preserve the original once, then write the cleaned version.
        bdir = pj.PROJECTS_DIR / pid / "chapters_preclean_backup"
        bdir.mkdir(exist_ok=True)
        bpath = bdir / chapter_filename(index, total)
        if not bpath.exists():
            bpath.write_text(text, encoding="utf-8")
        write_chapter_file(cfg.paths.output_dir, index, total, cleaned)
        val = validate_translation(stripped_chapter(ch), cleaned, cfg.validation, glossary_for(cfg, ch))
        with mutate_state(cfg.paths.state_file) as state:
            state.update(index, title=ch.title,
                         status=state_mod.STATUS_VALIDATED if val.ok else state_mod.STATUS_NEEDS_REVIEW,
                         failures=val.failures, manual_edit=True)
    return {"fixed": fixed, "removed": len(removed) + snip_removed, **_chapter_problems(pid, cfg, index)}


@app.post("/api/projects/{pid}/chapters/{index}/resolve")
async def resolve_chapter(pid: str, index: int) -> dict:
    """AI resolve: re-translate a flagged chapter with a correction targeting its exact
    failures, always writing the result (the prior version is kept in previous/ so the
    reader can compare and revert). Uses your plan.

    Queued on the novel's worker rather than run inline, so it streams into the Activity
    view, survives the browser closing, and rides out a rate limit like any other work.
    """
    _, cfg = project_cfg(pid)
    # AI-resolve re-translates, so it must also see the CURRENT source: re-fetch the live
    # doc (same reason as start_translation) so resolving an edited chapter uses the edited
    # Korean, not the stale cached snapshot. Falls back to the local copy if unfetchable.
    chapters = await run_in_threadpool(get_chapters, pid, cfg, True)
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    if classify(ch, cfg) != "korean":
        raise HTTPException(400, "Only Korean chapters can be re-translated.")
    return _enqueue_task(pid, cfg, [(index, True, TASK_RESOLVE)])


def _recheck_saved(pid: str, cfg: Config, indices: list[int]) -> dict[int, list[dict]]:
    """Re-run validation on chapters' SAVED English and persist the verdict.

    Free — no model call and no source re-fetch — because the text being judged is
    already on disk. A flag stored in state.json is only ever a snapshot of what the
    checks said at translation time; the glossary has usually moved on since (pronouns
    filled in, a name's spelling fixed), and the checks themselves improve. Re-running
    them first means the repair is asked for only where a problem still exists, rather
    than spending a model call to "fix" a chapter that already reads correctly.

    Returns the pronoun conflicts that survive, keyed by chapter index.
    """
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    by_index = {c.index: c for c in chapters}
    state = State.load(cfg.paths.state_file)
    remaining: dict[int, list[dict]] = {}
    verdicts: dict[int, object] = {}
    # Judge first, persist second. Validation is pure CPU over text already on disk, and
    # "Fix all flagged" can hand us every flagged chapter in the novel — running it while
    # holding the state lock would stall the translation worker for the whole sweep.
    for index in indices:
        ch = by_index.get(index)
        rec = state.get(index)
        if ch is None or not rec:
            continue
        prose = current_translation(cfg, index, total)
        if not prose or not prose.strip():
            remaining[index] = pronoun_conflicts(rec)  # nothing to re-judge; leave as-is
            continue
        val = validate_translation(stripped_chapter(ch), prose, cfg.validation, glossary_for(cfg, ch))
        remaining[index] = val.pronoun_conflicts
        verdicts[index] = val
    if verdicts:
        # Re-read under the lock and compare against THAT: the records judged above are a
        # snapshot, and the worker may have rewritten one of these chapters since.
        with _state_lock(cfg.paths.state_file):
            fresh = State.load(cfg.paths.state_file)
            changed = False
            for index, val in verdicts.items():
                rec = fresh.get(index) or {}
                if val.failures == (rec.get("failures") or []):
                    continue  # verdict unchanged — don't rewrite state for nothing
                changed = True
                fresh.update(
                    index,
                    status=state_mod.STATUS_VALIDATED if val.ok else state_mod.STATUS_NEEDS_REVIEW,
                    validation=val.metrics,
                    failures=val.failures,
                    pronoun_conflicts=val.pronoun_conflicts,
                )
            if changed:
                fresh.save(cfg.paths.state_file)
    return remaining


@app.post("/api/projects/{pid}/chapters/{index}/fix-pronouns")
async def fix_chapter_pronouns(pid: str, index: int) -> dict:
    """Correct the pronouns of mis-gendered characters in ONE chapter.

    Unlike AI resolve this does not re-translate: the glossary already knows each
    character's pronoun, so the saved English is sent back to be rewritten with only
    the pronouns changed. Cheaper, and it keeps prose the user may have edited.

    The stored flag is re-checked against the saved text first, so a chapter that is
    already correct clears itself here instead of queueing a model call that would
    find nothing to change and leave it flagged all over again.
    """
    _, cfg = project_cfg(pid)
    state = State.load(cfg.paths.state_file)
    if not pronoun_conflicts(state.get(index)):
        raise HTTPException(400, "This chapter has no mis-gendered characters to fix. "
                                 "Pronouns are checked against the glossary, so a character "
                                 "needs a pronoun set on the Glossary tab first.")
    remaining = await run_in_threadpool(_recheck_saved, pid, cfg, [index])
    if not remaining.get(index):
        rec = State.load(cfg.paths.state_file).get(index) or {}
        return {"cleared": [index], "queued": [], "job_id": None,
                "status": rec.get("status"),
                "message": "This chapter's pronouns already read correctly — "
                           "the old flag was out of date and has been cleared."}
    return {"cleared": [], **_enqueue_task(pid, cfg, [(index, True, TASK_PRONOUNS)])}


@app.post("/api/projects/{pid}/pronouns/fix-flagged")
async def fix_flagged_pronouns(pid: str) -> dict:
    """Queue a pronoun fix for every chapter in this novel flagged as mis-gendered.

    Chapters whose flag no longer holds are cleared for free (see ``_recheck_saved``)
    and never reach the queue.
    """
    _, cfg = project_cfg(pid)
    state = State.load(cfg.paths.state_file)
    indices = sorted(
        int(k) for k, rec in (state.chapters or {}).items()
        if isinstance(rec, dict) and k.lstrip("-").isdigit() and pronoun_conflicts(rec)
    )
    if not indices:
        raise HTTPException(400, "No chapters are flagged for wrong pronouns.")
    remaining = await run_in_threadpool(_recheck_saved, pid, cfg, indices)
    todo = [i for i in indices if remaining.get(i)]
    cleared = [i for i in indices if i not in todo]
    if not todo:
        return {"cleared": cleared, "queued": [], "job_id": None,
                "message": f"All {len(cleared)} chapter{'' if len(cleared) == 1 else 's'} "
                           "already read correctly — the old flags were out of date and "
                           "have been cleared."}
    return {"cleared": cleared,
            **_enqueue_task(pid, cfg, [(i, True, TASK_PRONOUNS) for i in todo])}


@app.post("/api/projects/{pid}/chapters/{index}/accept")
def accept_chapter(pid: str, index: int) -> dict:
    """Mark a flagged chapter as fine (user override) — clears the failures and sets it
    validated, keeping the existing translation. For false positives (e.g. the
    paragraph-count check tripping on chat/SNS-format chapters)."""
    _, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    out_path = cfg.paths.output_dir / chapter_filename(index, total)
    if not out_path.exists():
        # An original needs-review chapter was written ONLY to audit/, never chapters/.
        # Accepting must MATERIALIZE its translation into chapters/, or it would become a
        # validated-but-empty chapter (the reader/search/export would still show nothing).
        prose = read_audit_translation(cfg.paths.audit_dir, index, total)
        if not prose:
            raise HTTPException(409, "No saved translation to accept — re-translate this chapter first.")
        write_chapter_file(cfg.paths.output_dir, index, total, prose)
    with mutate_state(cfg.paths.state_file) as state:
        state.update(index, status=state_mod.STATUS_VALIDATED, title=ch.title,
                     source_hash=ch.metrics.content_hash, failures=[], manual_edit=True)
    return {"ok": True, "status": state_mod.STATUS_VALIDATED}


class MeaningDismiss(BaseModel):
    # The finding's own quotes. Leave both out to set every finding aside.
    korean: str | None = None
    english: str | None = None


@app.post("/api/projects/{pid}/chapters/{index}/meaning/dismiss")
def dismiss_meaning(pid: str, index: int, body: MeaningDismiss = MeaningDismiss()) -> dict:
    """The reader looked and it's fine: stop showing this finding."""
    _, cfg = project_cfg(pid)
    with mutate_state(cfg.paths.state_file) as state:
        rec = state.get(index)
        if not rec or not rec.get("meaning"):
            raise HTTPException(404, "There is nothing flagged on this chapter.")
        state.update(index, meaning=meaning_mod.dismiss(rec["meaning"], body.korean, body.english))
        left = len(meaning_mod.open_issues(state.get(index)))
    return {"ok": True, "left": left}


# ------------------------------------------------------------------- paragraph rewrites
# Retranslate or rephrase ONE paragraph of a finished chapter, keeping every version so
# the reader can compare and pick.
#
# Two design points carry the rest:
#   1. A paragraph is addressed by ordinal and PROVED by its exact text. The chapter
#      file stays the single source of truth, so nothing here can drift out of sync
#      with a whole-chapter edit, an AI resolve or a consistency rename.
#   2. Generating writes only to variants/. Only the reader's pick touches the chapter.
#      With no file to race, generation runs inline instead of queueing behind a
#      40-chapter translation — which would make an interactive action unusable.

MIN_ALIGNMENT_CONFIDENCE = 0.4


class ParagraphRef(BaseModel):
    paragraph: int
    expected_text: str
    group_id: str | None = None


class ParagraphRephrase(ParagraphRef):
    instruction: str = ""


class ParagraphPick(BaseModel):
    group_id: str
    variant_id: str


class ParagraphDiscard(BaseModel):
    group_id: str
    variant_id: str | None = None   # None discards the whole group's history


def _paragraph_context(pid: str, index: int):
    """(project, cfg, chapter, total, translation, blocks) or the right HTTP error."""
    project, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    ch = next((c for c in chapters if c.index == index), None)
    if ch is None:
        raise HTTPException(404, f"chapter {index} not found")
    # Resolves chapters/ first, then audit/ — a needs-review chapter's translation
    # lives only in audit/, and it is exactly the kind you want to fix a line of.
    text = current_translation(cfg, index, total)
    if not (text or "").strip():
        raise HTTPException(400, "That chapter hasn't been translated yet.")
    return project, cfg, ch, total, text, split_blocks(text)


def _require_block(blocks, paragraph: int, expected: str) -> int:
    k = locate_block(blocks, expected, paragraph)
    if k is None:
        raise HTTPException(
            409, "This chapter has changed since you opened it. Reload and try again.")
    return k


def _worker_owns_chapter(pid: str, index: int) -> bool:
    """Whether the novel's worker is about to rewrite this whole chapter.

    Not a file race — generating writes nothing to the chapter — but rewriting one
    paragraph of a chapter that is about to be replaced wholesale is wasted spend and
    instantly stale.
    """
    job = _jobs.get(_active_job_by_project.get(pid) or "")
    if job is None or job.done:
        return False
    if job.current == index and job.kind not in PAGE_TASK_KINDS:
        return True
    return any(i == index and k not in PAGE_TASK_KINDS
               for i, _f, k in job.snapshot_pending())


def _alignment_for(pid: str, cfg: Config, ch: Chapter, blocks, k: int):
    """(alignment, reason-it-is-unavailable). Rephrase never needs this."""
    if pid in _offline_projects:
        return None, ("This novel is open as a saved copy, so its Korean source isn't "
                      "available here. You can still rephrase the English.")
    korean = stripped_chapter(ch).paragraphs
    if not korean:
        return None, "There's no Korean source stored for this chapter."
    # From config, like classify() and the pipeline both do. Hardcoding 0.15 here meant
    # a reader who changed min_hangul_fraction got one answer from the translator and a
    # different one from the rewrite panel on the same chapter.
    if hangul_fraction(ch.text) < cfg.translation.min_hangul_fraction:
        return None, "This chapter's source is already English."
    alignment = align_korean([b.text for b in blocks], k, korean)
    if alignment.index < 0 or alignment.confidence < MIN_ALIGNMENT_CONFIDENCE:
        return alignment, ("No reliable Korean match for this paragraph — the chapter's "
                           "paragraphs don't line up with the source. You can still "
                           "rephrase the English.")
    return alignment, None


@app.get("/api/projects/{pid}/chapters/{index}/variants")
def chapter_variants(pid: str, index: int) -> dict:
    """This chapter's paragraph history, re-anchored to the text as it stands now."""
    _project, cfg, ch, total, _text, blocks = _paragraph_context(pid, index)
    # Read-only: this is a GET, and it used to enter mutate_variants, which saves
    # unconditionally on exit. Every single chapter you opened therefore created and
    # rewrote projects/<id>/variants/chapter-NN.json — mkdir, serialise, fsync,
    # replace — even for a chapter with no rewrite history at all. Re-anchoring is
    # recomputed on every read anyway, so nothing is lost by not persisting it; the
    # paths that actually change something (generate, apply, discard) still do.
    path = variants_mod.variants_path(pid, index, total)
    doc = variants_mod.load_variants(path, index)
    # A whole-chapter edit may have moved paragraphs since these were written.
    variants_mod.relocate(doc, [b.text for b in blocks])
    groups = [dict(g) for g in doc.get("groups", [])]
    _alignment, reason = _alignment_for(pid, cfg, ch, blocks, 0)
    return {"index": index, "paragraph_count": len(blocks), "groups": groups,
            "retranslate_available": reason is None, "retranslate_reason": reason}


@app.post("/api/projects/{pid}/chapters/{index}/paragraph/source")
def paragraph_source(pid: str, index: int, body: ParagraphRef) -> dict:
    """The Korean this paragraph probably came from, as a window around the best guess."""
    _project, cfg, ch, _total, _text, blocks = _paragraph_context(pid, index)
    k = _require_block(blocks, body.paragraph, body.expected_text)
    alignment, reason = _alignment_for(pid, cfg, ch, blocks, k)
    if reason:
        return {"paragraph": k, "korean": [], "focus": 0, "alignment": None,
                "available": False, "reason": reason}
    window, focus = korean_window(stripped_chapter(ch).paragraphs, alignment)
    return {"paragraph": k, "korean": window, "focus": focus,
            "alignment": vars(alignment), "available": True, "reason": None}


async def _generate_paragraph(pid: str, index: int, body: ParagraphRef, mode: str) -> dict:
    _project, cfg, ch, total, _text, blocks = _paragraph_context(pid, index)
    if _worker_owns_chapter(pid, index):
        raise HTTPException(
            409, "That chapter is being worked on right now — try again when it finishes.")
    k = _require_block(blocks, body.paragraph, body.expected_text)
    before = blocks[k].text

    path = variants_mod.variants_path(pid, index, total)
    doc = variants_mod.load_variants(path, index)
    variants_mod.relocate(doc, [b.text for b in blocks])
    group = (variants_mod.find_group(doc, body.group_id) if body.group_id
             else variants_mod.group_for_paragraph(doc, k))
    # Everything already produced, so the model is told not to repeat itself. Without
    # this a regenerate returns near-identical text and the whole point is lost.
    prior = variants_mod.prior_texts(group) if group else [before]

    glossary = Glossary.load(cfg.paths.glossary_json)
    entries = glossary.relevant_to(ch.text)
    translator = Translator(cfg.anthropic, cfg.translation,
                            canonical_names=glossary.canonical())

    context_before = blocks[k - 1].text if k > 0 else ""
    context_after = blocks[k + 1].text if k + 1 < len(blocks) else ""

    alignment = None
    source_ko = None
    try:
        if mode == variants_mod.KIND_RETRANSLATE:
            alignment, reason = _alignment_for(pid, cfg, ch, blocks, k)
            if reason:
                raise HTTPException(400, reason)
            korean = stripped_chapter(ch).paragraphs
            window, focus = korean_window(korean, alignment)
            source_ko = korean[alignment.index]
            raw, usage, cost = await run_in_threadpool(
                translator.retranslate_paragraph,
                english=before, korean_window=window, focus=focus,
                context_before=context_before, context_after=context_after,
                glossary_entries=entries, avoid=prior,
                extra_instruction=cfg.translation.extra_instruction or "")
        else:
            raw, usage, cost = await run_in_threadpool(
                translator.rephrase_paragraph,
                english=before, instruction=getattr(body, "instruction", ""),
                context_before=context_before, context_after=context_after,
                glossary_entries=entries, avoid=prior)
    except RateLimitedError as exc:
        raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
    except TranslatorError as exc:
        raise HTTPException(502, f"Couldn't rewrite that paragraph: {exc}")

    # The attempt was billed whether or not the reply is usable, so record it either
    # way rather than dropping it from the novel's totals.
    with mutate_state(cfg.paths.state_file) as state:
        state.add_usage(index, usage, cost)

    check = check_paragraph_result(before, raw, mode=mode, source_ko=source_ko,
                                   glossary=entries, prior=tuple(prior))
    if not check.ok:
        # A malformed reply is a normal outcome, not an error dialog.
        return {"ok": False, "reasons": check.reasons, "usage": usage, "cost_usd": cost}

    # Re-resolved inside the lock: `path` above was resolved BEFORE the model call,
    # and a Refresh during it can re-pad this file out from under us.
    with variants_mod.mutate_variants(pid, index, total) as live:
        variants_mod.relocate(live, [b.text for b in blocks])
        target = (variants_mod.find_group(live, group["id"]) if group else None)
        if target is None:
            target = variants_mod.new_group(
                live, k, before, source_ko=source_ko,
                alignment=(vars(alignment) if alignment else None))
        variant = variants_mod.add_variant(
            target, kind=mode, text=check.text,
            instruction=(getattr(body, "instruction", "") or None
                         if mode == variants_mod.KIND_REPHRASE else None),
            usage=usage, cost=cost, warnings=tuple(check.warnings))
        variants_mod.prune(live)
        out_group = dict(target)

    return {"ok": True, "group": out_group, "variant_id": variant["id"],
            "duplicate": check.duplicate, "warnings": check.warnings,
            "alignment": (vars(alignment) if alignment else None),
            "usage": usage, "cost_usd": cost}


@app.post("/api/projects/{pid}/chapters/{index}/paragraph/retranslate")
async def retranslate_paragraph(pid: str, index: int, body: ParagraphRef) -> dict:
    """Translate this paragraph again from the Korean."""
    return await _generate_paragraph(pid, index, body, variants_mod.KIND_RETRANSLATE)


@app.post("/api/projects/{pid}/chapters/{index}/paragraph/rephrase")
async def rephrase_paragraph(pid: str, index: int, body: ParagraphRephrase) -> dict:
    """Reword this paragraph in English. Never needs the Korean, so it keeps working
    on saved-copy novels and chapters whose source doesn't line up."""
    return await _generate_paragraph(pid, index, body, variants_mod.KIND_REPHRASE)


@app.post("/api/projects/{pid}/chapters/{index}/paragraph/apply")
def apply_paragraph(pid: str, index: int, body: ParagraphPick) -> dict:
    """Put one version into the chapter. Picking v0 is revert-to-original."""
    # `_text` deliberately unused: the authoritative read happens inside the file lock
    # below. This one only serves the cheap pre-checks.
    _project, cfg, ch, total, _text, blocks = _paragraph_context(pid, index)
    if _worker_owns_chapter(pid, index):
        raise HTTPException(
            409, "That chapter is being worked on right now — try again when it finishes.")

    path = variants_mod.variants_path(pid, index, total)
    doc = variants_mod.load_variants(path, index)
    variants_mod.relocate(doc, [b.text for b in blocks])
    group = variants_mod.find_group(doc, body.group_id)
    if group is None:
        raise HTTPException(404, "That paragraph's history is gone.")
    if group.get("stale"):
        raise HTTPException(409, "That paragraph has changed since these versions were made.")
    variant = variants_mod.find_variant(group, body.variant_id)
    if variant is None:
        raise HTTPException(404, "That version is gone.")

    if not 0 <= group.get("paragraph", -1) < len(blocks):
        raise HTTPException(409, "That paragraph is no longer where it was.")

    out_path = cfg.paths.output_dir / chapter_filename(index, total)
    with file_lock(out_path):
        # Re-read INSIDE the lock and re-anchor against what is on disk NOW. The copy
        # fetched at the top of this request was taken before the lock was held, so a
        # translation, AI resolve, pronoun fix or manual save landing in between would
        # have been silently thrown away when this splice wrote the stale text back.
        fresh = current_translation(cfg, index, total)
        if not (fresh or "").strip():
            raise HTTPException(
                409, "That chapter's translation is no longer there. Reload and try again.")
        fresh_blocks = split_blocks(fresh)
        variants_mod.relocate(doc, [b.text for b in fresh_blocks])
        if group.get("stale"):
            raise HTTPException(
                409, "That paragraph changed while you were choosing. Reload and try again.")
        k = group.get("paragraph", -1)
        if not 0 <= k < len(fresh_blocks):
            raise HTTPException(409, "That paragraph is no longer where it was.")

        # A needs-review chapter lives only in audit/. Materialize it first — exactly
        # as accepting one does — or the splice would write a file the reader can see
        # while chapters/ stays empty.
        if not out_path.exists():
            write_chapter_file(cfg.paths.output_dir, index, total, fresh)
        try:
            updated = splice_block(fresh, k, variant.get("text", ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        # snapshot=False: this edit keeps its own history in variants/, and letting
        # every pick overwrite the single previous/ slot would destroy the
        # whole-chapter snapshot after one click.
        write_chapter_file(cfg.paths.output_dir, index, total, updated, snapshot=False)

    # Re-judge OUTSIDE the state lock (the mutate_state body must stay short), then
    # persist — the same order _recheck_saved uses.
    verdict = validate_translation(stripped_chapter(ch), updated, cfg.validation,
                                   glossary_for(cfg, ch))
    with mutate_state(cfg.paths.state_file) as state:
        rec = state.get(index) or {}
        # A pick is a user-approved edit, like saving the chapter by hand. It does NOT
        # clear a needs-review flag (that stays "Mark as fine"'s job), and it does not
        # touch source_hash: that fingerprints the KOREAN, which hasn't changed.
        state.update(index, manual_edit=True, validation=verdict.metrics)
    _invalidate_consistency(pid)

    with variants_mod.mutate_variants(pid, index, total) as live:
        target = variants_mod.find_group(live, body.group_id)
        if target is not None:
            target["current_id"] = body.variant_id
            target["updated_at"] = variants_mod.now_iso()
            variants_mod.relocate(live, [b.text for b in split_blocks(updated)])
            out_group = dict(target)
        else:
            out_group = dict(group)

    return {"ok": True, "translation": updated, "group": out_group,
            "status": rec.get("status"), "validation": verdict.metrics}


@app.post("/api/projects/{pid}/chapters/{index}/paragraph/discard")
def discard_paragraph_history(pid: str, index: int, body: ParagraphDiscard) -> dict:
    """Throw away one version, or a paragraph's whole history. Never automatic."""
    _project, _cfg, _ch, total, _text, _blocks = _paragraph_context(pid, index)
    with variants_mod.mutate_variants(pid, index, total) as doc:
        group = variants_mod.find_group(doc, body.group_id)
        if group is None:
            raise HTTPException(404, "That paragraph's history is gone.")
        if body.variant_id is None:
            doc["groups"] = [g for g in doc["groups"] if g.get("id") != body.group_id]
        else:
            if body.variant_id in ("v0", group.get("current_id")):
                raise HTTPException(
                    400, "That version is either the original or the one currently in "
                         "the chapter, so it can't be discarded.")
            group["variants"] = [v for v in group.get("variants", [])
                                 if v.get("id") != body.variant_id]
        groups = [dict(g) for g in doc.get("groups", [])]
    return {"ok": True, "groups": groups}


# --------------------------------------------------------------------- name consistency
# Proper-noun candidates: a capitalized word, or run of them ("Go Won"), not all-caps.
_PROPER_RE = re.compile(r"\b[A-Z][a-z]+(?:[ \-][A-Z][a-z]+)*\b")
# Common capitalized words (sentence starts, pronouns, etc.) that aren't names.
_NAME_STOP = {
    "The", "A", "An", "I", "He", "She", "It", "They", "We", "You", "His", "Her", "Its",
    "Their", "Our", "Your", "My", "Me", "Him", "Them", "Us", "This", "That", "These",
    "Those", "But", "And", "Or", "So", "Yet", "For", "Nor", "If", "Then", "When", "While",
    "As", "At", "By", "In", "On", "Of", "To", "Up", "Out", "No", "Yes", "Not", "Now",
    "What", "Why", "How", "Who", "Whom", "Whose", "Where", "Which", "Oh", "Ah", "Eh",
    "Hey", "Well", "Okay", "Ok", "Maybe", "Even", "Just", "Still", "After", "Before",
    "Because", "Since", "Though", "Although", "However", "Anyway", "Sir", "Madam",
    "Mr", "Mrs", "Ms", "Miss", "Lord", "Lady", "God", "Chapter",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
}


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


@app.get("/api/projects/{pid}/consistency")
def consistency_scan(pid: str) -> dict:
    """Scan a novel's translations for proper nouns spelled inconsistently across
    chapters, and frequent ones missing from the glossary. Lexical — no AI."""
    _, cfg = project_cfg(pid)
    return _consistency_report(pid, cfg)


def _consistency_report(pid: str, cfg: Config) -> dict:
    """The scan itself, callable per-novel or in a loop for the cross-novel Upkeep view.

    Reads from disk only (see ``_translated_chapters_local``): the scan looks at the
    English output, so fetching the Korean source document would be pure cost. Still
    I/O-heavy across a whole library, so the library-wide caller runs it off the event
    loop and caches the per-novel result.
    """
    chapters = _translated_chapters_local(cfg)  # (index, title, markdown)
    g = Glossary.load(cfg.paths.glossary_json)
    gloss_norm: dict[str, str] = {}
    for e in g.entries():
        if e.english:
            gloss_norm.setdefault(_norm_name(e.english), e.english)

    spell_count: Counter = Counter()
    spell_chapters: dict[str, set] = defaultdict(set)
    for idx, _title, md in chapters:
        for spell, c in Counter(_PROPER_RE.findall(md)).items():
            if spell in _NAME_STOP or len(spell) < 2:
                continue
            spell_count[spell] += c
            spell_chapters[spell].add(idx)

    by_norm: dict[str, list] = defaultdict(list)
    for spell in spell_count:
        by_norm[_norm_name(spell)].append(spell)

    def opt(s: str) -> dict:
        return {"spelling": s, "count": spell_count[s], "chapters": sorted(spell_chapters[s])}

    variants, missing = [], []
    for normkey, spellings in by_norm.items():
        distinct = sorted(set(spellings), key=lambda s: -spell_count[s])
        canonical = gloss_norm.get(normkey)
        if canonical:
            if any(s != canonical for s in distinct):  # some chapter used a non-canonical spelling
                variants.append({"canonical": canonical, "glossary_spelling": canonical,
                                 "options": [opt(s) for s in distinct]})
        elif len(distinct) > 1:  # spelled multiple ways, none in glossary
            variants.append({"canonical": distinct[0], "glossary_spelling": None,
                             "options": [opt(s) for s in distinct]})
        elif spell_count[distinct[0]] >= 5:  # frequent single spelling, not in glossary
            missing.append(opt(distinct[0]))

    variants.sort(key=lambda v: -sum(o["count"] for o in v["options"]))
    missing.sort(key=lambda m: -m["count"])
    return {"scanned": len(chapters), "variants": variants[:200], "missing": missing[:200]}


class ReplaceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    froms: list[str] = Field(default_factory=list, alias="from")  # spellings to unify
    to: str
    chapters: list[int] = []


@app.post("/api/projects/{pid}/consistency/replace")
def consistency_replace(pid: str, body: ReplaceRequest) -> dict:
    """Whole-word replace one or more spellings → a canonical one across the given
    chapters' saved translations (instant, exact, free). ALL spellings are applied in a
    single pass per chapter, so each changed chapter is snapshotted to previous/ exactly
    once — keeping the edit cleanly revertible from the reader."""
    _, cfg = project_cfg(pid)
    to = (body.to or "").strip()
    if not to:
        raise HTTPException(400, "Replacement text is empty.")
    # Longest first so "Go Won" wins over "Go"; drop blanks and self-replacements.
    froms = sorted({f.strip() for f in body.froms if f and f.strip() and f.strip() != to},
                   key=len, reverse=True)
    if not froms:
        return {"replaced": 0, "chapters": []}
    # Bound the alternation so a huge/garbled request can't build a pathological regex.
    if len(froms) > 200 or any(len(f) > 200 for f in froms):
        raise HTTPException(400, "Too many or too-long spellings to replace at once.")
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    pattern = re.compile(r"\b(" + "|".join(re.escape(f) for f in froms) + r")\b")
    targets = set(body.chapters) if body.chapters else None
    replaced, changed = 0, []
    for ch in chapters:
        if targets is not None and ch.index not in targets:
            continue
        path = cfg.paths.output_dir / chapter_filename(ch.index, total)
        text = _safe_read(path)
        if text is None:
            continue
        new, n = pattern.subn(to, text)
        if n and new != text:
            write_chapter_file(cfg.paths.output_dir, ch.index, total, new)  # one snapshot per chapter
            replaced += n
            changed.append(ch.index)
    return {"replaced": replaced, "chapters": changed}


# --------------------------------------------------------------------- upkeep (all novels)
# Glossary approval and consistency checks used to exist only per-novel, which doesn't
# scale: with dozens of novels, staying on top of them meant opening every one by hand.
# These endpoints follow the /api/review pattern — walk every project, isolate each in its
# own try/except so one unreadable novel can't blank the page, and return flat rows.

# The consistency scan reads every translated chapter file, so a library-wide sweep is
# thousands of reads. Cache the per-novel summary and invalidate it when that novel's
# chapters change (translation completes, a unify runs, an edit is saved).
_consistency_cache: dict[str, dict] = {}


def _invalidate_consistency(pid: str) -> None:
    _consistency_cache.pop(pid, None)


def _each_project():
    """Yield (project, cfg) for every non-archived novel, skipping any that won't load."""
    for project in pj.list_projects():
        try:
            yield project, pj.project_config(load_global_config(), project)
        except Exception:  # noqa: BLE001 — one broken novel never breaks the sweep
            continue


@app.get("/api/glossary/pending")
def all_pending_terms() -> dict:
    """Every novel's unapproved glossary suggestions, grouped by novel. Cheap: one small
    JSON read per project."""
    novels = []
    for project, cfg in _each_project():
        try:
            pending = load_pending(cfg.paths.glossary_pending)
        except Exception:  # noqa: BLE001
            continue
        if pending:
            novels.append({"pid": project["id"],
                           "name": project.get("name", "Untitled novel"),
                           "pending": pending})
    novels.sort(key=lambda n: n["name"].lower())
    return {"novels": novels, "total": sum(len(n["pending"]) for n in novels)}


@app.get("/api/stats")
def library_stats() -> dict:
    """Totals across the whole library for the Stats page. Reads files; writes nothing."""
    return stats_mod.compute()


def _summarize_consistency(project: dict, cfg: Config) -> dict:
    report = _consistency_report(project["id"], cfg)
    return {
        "pid": project["id"],
        "name": project.get("name", "Untitled novel"),
        "scanned": report["scanned"],
        "variants": len(report["variants"]),
        "missing": len(report["missing"]),
        # Variants whose canonical spelling is already fixed by the glossary have an
        # unambiguous correct target, so they're the only ones safe to bulk-fix.
        "auto_fixable": sum(1 for v in report["variants"] if v.get("glossary_spelling")),
    }


_consistency_scan_task: asyncio.Task | None = None


async def _scan_consistency_missing(pids_to_scan: list[str]) -> None:
    """Fill the summary cache one novel at a time, off the event loop.

    Deliberately incremental rather than one big batch: each novel lands in the cache as
    soon as it's done, so the page fills in progressively instead of showing nothing for
    the whole sweep. A cold sweep of a large library is genuinely slow — thousands of
    files, and on Windows each read may be virus-scanned — so it must never block a
    request.
    """
    by_id = {p["id"]: (p, c) for p, c in _each_project()}
    for pid in pids_to_scan:
        entry = by_id.get(pid)
        if entry is None:
            continue
        try:
            _consistency_cache[pid] = await run_in_threadpool(
                _summarize_consistency, entry[0], entry[1]
            )
        except Exception as exc:  # noqa: BLE001 — one bad novel never stalls the sweep
            _consistency_cache[pid] = {
                "pid": pid, "name": entry[0].get("name", "Untitled novel"),
                "scanned": 0, "variants": 0, "missing": 0, "auto_fixable": 0,
                "error": errors.explain(exc).title,
            }


@app.get("/api/consistency/summary")
async def all_consistency_summary(refresh: bool = False) -> dict:
    """Per-novel COUNTS only, served from cache and filled in in the background.

    Two deliberate limits. First, counts rather than full reports: shipping every variant
    for every novel would be megabytes the user hasn't asked to see, so the page fetches
    one novel's full report from /api/projects/{pid}/consistency when a row is expanded.
    Second, this never blocks — it answers immediately with whatever is cached and reports
    how many novels are still being scanned, so the client can poll and watch rows appear.
    """
    global _consistency_scan_task

    projects = [p for p, _c in _each_project()]
    if refresh:
        _consistency_cache.clear()

    missing = [p["id"] for p in projects if p["id"] not in _consistency_cache]
    if missing and (_consistency_scan_task is None or _consistency_scan_task.done()):
        _consistency_scan_task = asyncio.create_task(_scan_consistency_missing(missing))
        _running_tasks.add(_consistency_scan_task)
        _consistency_scan_task.add_done_callback(_running_tasks.discard)

    rows = [_consistency_cache[p["id"]] for p in projects if p["id"] in _consistency_cache]
    rows.sort(key=lambda r: (-r["variants"], r["name"].lower()))
    return {"novels": rows,
            "scanning": len(missing) > 0,
            "remaining": len(missing),
            "total": len(projects),
            "total_variants": sum(r["variants"] for r in rows),
            "total_missing": sum(r["missing"] for r in rows),
            "total_auto_fixable": sum(r["auto_fixable"] for r in rows)}


class BulkGlossaryReview(BaseModel):
    # pid -> the same {approve, reject} payload the per-novel endpoint takes.
    by_project: dict[str, GlossaryReview] = {}


@app.post("/api/glossary/review-bulk")
def review_glossary_bulk(body: BulkGlossaryReview) -> dict:
    """Approve/reject terms across several novels in one request.

    One round trip instead of dozens of sequential ones from the browser, and each novel
    is isolated so a single failure is reported rather than aborting the whole batch.
    """
    results, failed = [], []
    for pid, review in body.by_project.items():
        try:
            res = review_glossary(pid, review)
            results.append({"pid": pid, **res})
        except HTTPException as exc:
            failed.append({"pid": pid, "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001
            failed.append({"pid": pid, "error": errors.explain(exc).title})
    return {"novels": results, "failed": failed,
            "approved": sum(r["approved"] for r in results),
            "rejected": sum(r["rejected"] for r in results)}


class BulkUnify(BaseModel):
    pids: list[str] = []       # empty = every novel with auto-fixable variants


@app.post("/api/consistency/unify-bulk")
async def consistency_unify_bulk(body: BulkUnify) -> dict:
    """Unify only the spellings with an unambiguous target — those where the glossary
    already fixes the canonical spelling and some chapters disagree with it.

    Variants with no glossary entry are deliberately skipped: picking a winner there is a
    judgement call (which spelling is right?) and belongs to the user, not a bulk button.
    """
    def run() -> tuple[list[dict], list[dict]]:
        done, failed = [], []
        wanted = set(body.pids) if body.pids else None
        for project, cfg in _each_project():
            pid = project["id"]
            if wanted is not None and pid not in wanted:
                continue
            try:
                report = _consistency_report(pid, cfg)
                fixed = 0
                for v in report["variants"]:
                    target = v.get("glossary_spelling")
                    if not target:
                        continue
                    others = [o for o in v["options"] if o["spelling"] != target]
                    if not others:
                        continue
                    chapters = sorted({c for o in others for c in o["chapters"]})
                    res = consistency_replace(pid, ReplaceRequest(
                        **{"from": [o["spelling"] for o in others], "to": target,
                           "chapters": chapters}))
                    fixed += res["replaced"]
                if fixed:
                    _invalidate_consistency(pid)
                    done.append({"pid": pid, "name": project.get("name", ""), "replaced": fixed})
            except Exception as exc:  # noqa: BLE001
                failed.append({"pid": pid, "error": errors.explain(exc).title})
        return done, failed

    done, failed = await run_in_threadpool(run)
    return {"novels": done, "failed": failed,
            "replaced": sum(d["replaced"] for d in done)}


# ----------------------------------------------------------------------------- glossary
@app.get("/api/projects/{pid}/glossary")
def glossary(pid: str) -> dict:
    _, cfg = project_cfg(pid)
    g = Glossary.load(cfg.paths.glossary_json)
    return {"locked": [asdict(e) for e in g.entries()],
            "pending": load_pending(cfg.paths.glossary_pending)}


class TermDecision(BaseModel):
    # Accept the wire key "register" but avoid shadowing a BaseModel attribute.
    model_config = ConfigDict(populate_by_name=True)
    korean: str
    english: str
    type: str = "other"
    note: str = ""
    pronoun: str = ""   # character profile: he / she / they
    speech_register: str = Field("", alias="register")


class GlossaryReview(BaseModel):
    approve: list[TermDecision] = []
    reject: list[str] = []  # korean keys to drop from pending


@app.post("/api/projects/{pid}/glossary/review")
def review_glossary(pid: str, review: GlossaryReview) -> dict:
    _, cfg = project_cfg(pid)
    # Under the glossary lock: the translation worker calls queue_new_terms on every
    # finished chapter, and it reads pending too. Without ordering, a chapter's newly
    # found names were discarded by whichever save landed last — approving three terms
    # at the wrong moment quietly threw away the six the worker had just queued.
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        for t in review.approve:
            g.add(GlossaryEntry(korean=t.korean, english=t.english, type=t.type, note=t.note,
                                pronoun=normalize_pronoun(t.pronoun),
                                register=t.speech_register.strip()))
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        decided = {t.korean for t in review.approve} | set(review.reject)
        remaining = [p for p in load_pending(cfg.paths.glossary_pending)
                     if p["korean"] not in decided]
        save_pending(cfg.paths.glossary_pending, remaining)
    return {"approved": len(review.approve), "rejected": len(review.reject), "pending": len(remaining)}


class TermUpsert(BaseModel):
    # Accept the wire/CSV key "register" but avoid shadowing a BaseModel attribute.
    model_config = ConfigDict(populate_by_name=True)
    korean: str = ""   # optional: an English-only canonical name has no Korean yet
    english: str
    type: str = "other"
    note: str = ""
    pronoun: str = ""   # character profile: he / she / they
    speech_register: str = Field("", alias="register")  # formal / casual / polite …
    original_korean: str | None = None    # the entry being edited, identified by Korean…
    original_english: str | None = None   # …or by English when it's a canonical name


class TermDelete(BaseModel):
    korean: str = ""
    english: str = ""


class TermsDelete(BaseModel):
    terms: list[TermDelete] = []


class GlossaryImport(BaseModel):
    entries: list[TermUpsert] = []
    mode: str = "merge"  # merge | replace


def _entry_from(body: TermUpsert) -> GlossaryEntry:
    typ = body.type.strip().lower()
    return GlossaryEntry(
        korean=body.korean.strip(),
        english=body.english.strip(),
        type=typ if typ in VALID_TYPES else "other",
        note=body.note.strip(),
        pronoun=body.pronoun.strip(),
        register=body.speech_register.strip(),
    )


def _affected_chapters(pid: str, cfg: Config, koreans: set[str]) -> list[dict]:
    """Already-translated chapters whose source contains any of these Korean terms —
    i.e. the chapters that would go stale after a glossary spelling change."""
    koreans = {k for k in koreans if k}
    if not koreans:
        return []
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    out = []
    for ch in chapters:
        path = cfg.paths.output_dir / chapter_filename(ch.index, total)
        if path.exists() and any(k in ch.text for k in koreans):
            out.append({"index": ch.index, "title": ch.title})
    return out


def _locked_payload(g: Glossary) -> dict:
    return {"locked": [asdict(e) for e in g.entries()]}


@app.post("/api/projects/{pid}/glossary/term")
def upsert_glossary_term(pid: str, body: TermUpsert) -> dict:
    """Add a new locked glossary term, or edit/rename an existing one directly.

    Unlike the review queue, this commits straight to the master glossary — the
    user is the authority here. Renaming (changing the Korean key) drops the old
    entry so it can't linger as a stale duplicate. The response lists already-
    translated chapters that reference the term so the UI can offer to refresh them.
    """
    _, cfg = project_cfg(pid)
    if not body.english.strip():
        raise HTTPException(400, "An English spelling is required.")
    entry = _entry_from(body)
    original_k = (body.original_korean or "").strip()
    original_e = (body.original_english or "").strip()
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        # Drop the entry being edited (renamed Korean, or an English-only name being
        # remapped).
        if original_k and original_k != entry.korean:
            g.remove(original_k)
        elif original_e and not original_k and (entry.korean or original_e.lower() != entry.english.lower()):
            g.remove_english(original_e)
        g.add(entry)
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        payload = _locked_payload(g)
    # Reading the chapters is slow and needs no lock.
    return {**payload, "affected": _affected_chapters(pid, cfg, {entry.korean, original_k})}


@app.post("/api/projects/{pid}/glossary/term/delete")
def delete_glossary_term(pid: str, body: TermDelete) -> dict:
    _, cfg = project_cfg(pid)
    korean = body.korean.strip()
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        removed = g.remove(korean) if korean else g.remove_english(body.english.strip())
        if not removed:
            raise HTTPException(404, "term not found")
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return _locked_payload(g)


@app.post("/api/projects/{pid}/glossary/term/delete-bulk")
def delete_glossary_terms(pid: str, body: TermsDelete) -> dict:
    """Drop several locked terms in one save — the multi-select delete on the
    glossary page. A term that's already gone is counted as missing rather than
    failing the whole batch, so a stale selection can't block the rest."""
    _, cfg = project_cfg(pid)
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        removed, missing = 0, []
        for t in body.terms:
            korean = t.korean.strip()
            english = t.english.strip()
            if not korean and not english:
                continue
            if g.remove(korean) if korean else g.remove_english(english):
                removed += 1
            else:
                missing.append(korean or english)
        if removed:
            g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {**_locked_payload(g), "removed": removed, "missing": missing}


@app.post("/api/projects/{pid}/glossary/import")
def import_glossary(pid: str, body: GlossaryImport) -> dict:
    """Bulk add terms from a CSV/JSON the client parsed. mode=replace clears first."""
    _, cfg = project_cfg(pid)
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary([]) if body.mode == "replace" else Glossary.load(cfg.paths.glossary_json)
        imported = 0
        for t in body.entries:
            entry = _entry_from(t)
            if not entry.english:  # Korean optional (canonical names), English required
                continue
            g.add(entry)
            imported += 1
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {**_locked_payload(g), "imported": imported,
                "skipped": len(body.entries) - imported}


class GlossaryCopy(BaseModel):
    source_pid: str
    mode: str = "merge"  # merge | replace


@app.post("/api/projects/{pid}/glossary/copy")
def copy_glossary(pid: str, body: GlossaryCopy) -> dict:
    """Copy the locked glossary from another novel into this one — keeps character
    names/terms consistent across parts of the same series."""
    require_project(pid)
    if body.source_pid == pid:
        raise HTTPException(400, "Choose a different novel to copy from.")
    _, cfg = project_cfg(pid)
    _, src_cfg = project_cfg(body.source_pid)  # 404s if the source novel doesn't exist
    # The source is only read, so it needs no lock — and taking two glossary locks at
    # once would be the one place in this app where a deadlock could be built.
    src_entries = Glossary.load(src_cfg.paths.glossary_json).entries()
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary([]) if body.mode == "replace" else Glossary.load(cfg.paths.glossary_json)
        before = len(g.entries())
        for e in src_entries:
            g.add(e)
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {**_locked_payload(g), "copied": len(src_entries),
                "added": len(g.entries()) - before}


def _sample_english(chapters: list[Chapter], budget: int = 80000) -> str:
    """Sample the head of English chapters spread across the whole novel (not just the
    first few) up to a char budget, so the name extractor sees the full cast/places."""
    if not chapters:
        return ""
    # Pick up to ~40 chapters evenly spaced so late-introduced characters are covered.
    cap = min(len(chapters), 40)
    step = max(1, len(chapters) // cap)
    picked = chapters[::step][:cap]
    per = max(800, budget // len(picked))
    parts = []
    for ch in picked:
        parts.append(f"--- {ch.title} ---\n{ch.text[:per]}")
    return "\n\n".join(parts)


@app.post("/api/projects/{pid}/glossary/learn")
async def learn_glossary(pid: str) -> dict:
    """Read the already-English chapters and seed the glossary with their established
    names/terms, so newly translated chapters keep the same spellings."""
    _, cfg = project_cfg(pid)
    chapters = get_chapters(pid, cfg)
    english_chs = [ch for ch in chapters if classify(ch, cfg) == "english"]
    if not english_chs:
        raise HTTPException(400, "No already-English chapters were found to learn from.")
    sample = _sample_english(english_chs)
    translator = Translator(cfg.anthropic, cfg.translation)
    try:
        terms = await run_in_threadpool(translator.extract_glossary, sample)
    except RateLimitedError as exc:
        raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
    except TranslatorError as exc:
        raise HTTPException(502, f"Couldn't read the chapters: {exc}")

    # Load only now, after the model call, and under the lock: the worker queues newly
    # found terms on every finished chapter, and a load taken before a minutes-long
    # call would save a snapshot that predates them.
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        existing_english = {e.english.lower() for e in g.entries() if e.english}
        added = 0
        for t in terms:
            english = t.get("english", "").strip()
            if not english or english.lower() in existing_english:
                continue
            typ = t.get("type", "name")
            g.add(GlossaryEntry(korean="", english=english,
                                type=typ if typ in VALID_TYPES else "name",
                                note=t.get("note", ""),
                                pronoun=normalize_pronoun(t.get("pronoun", ""))))
            existing_english.add(english.lower())
            added += 1
        g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {"learned": added, "from_chapters": len(english_chs), **_locked_payload(g)}


def _sample_project_english(pid: str, cfg: Config) -> str:
    """English text for this novel: translated output chapters where they exist,
    plus source chapters that are already English. Same spread/budget approach as
    ``_sample_english`` so late-introduced characters are covered."""
    chapters = get_chapters(pid, cfg)
    total = _output_total(pid, chapters)
    sampled = []  # Chapter or a title/text namespace — _sample_english reads only those
    for ch in chapters:
        translated = _safe_read(cfg.paths.output_dir / chapter_filename(ch.index, total))
        if translated and translated.strip():
            sampled.append(SimpleNamespace(title=ch.title, text=translated))
        elif classify(ch, cfg) == "english":
            sampled.append(ch)
    return _sample_english(sampled)


@app.post("/api/projects/{pid}/glossary/detect-pronouns")
async def detect_pronouns(pid: str) -> dict:
    """Fill in the pronoun for character entries that don't have one yet, judged
    from the novel's own English text (translated chapters + already-English source).

    Only empty pronoun fields on `name` entries are filled — a value the user set
    by hand is never overwritten, and "unknown" results are left empty. Re-runnable;
    clearing a field in the table is the undo.
    """
    _, cfg = project_cfg(pid)
    g = Glossary.load(cfg.paths.glossary_json)
    targets = [e for e in g.entries() if e.type == "name" and e.english and not e.pronoun]
    if not targets:
        if any(e.type == "name" and e.english for e in g.entries()):
            raise HTTPException(400, "Every character already has a pronoun set.")
        raise HTTPException(400, "No character entries in the glossary yet.")
    sample = _sample_project_english(pid, cfg)
    if not sample.strip():
        raise HTTPException(400, "No English text yet — translate some chapters first.")
    translator = Translator(cfg.anthropic, cfg.translation)
    try:
        detected = await run_in_threadpool(
            translator.detect_pronouns, [e.english for e in targets], sample
        )
    except RateLimitedError as exc:
        raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
    except TranslatorError as exc:
        raise HTTPException(502, f"Couldn't read the chapters: {exc}")

    detections, unresolved = [], []
    for e in targets:
        pronoun = detected.get(e.english.lower(), "")
        if pronoun:
            detections.append({"english": e.english, "pronoun": pronoun})
        else:
            unresolved.append(e.english)

    # Re-load and apply by name rather than saving the `g` read above. That snapshot
    # predates a model call lasting minutes, during which the worker queues newly found
    # terms into this same file on every finished chapter — writing the snapshot back
    # would delete every one of them.
    filled = []
    with glossary_lock(cfg.paths.glossary_json):
        g = Glossary.load(cfg.paths.glossary_json)
        by_english = {e.english.lower(): e for e in g.entries() if e.english}
        for row in detections:
            entry = by_english.get(row["english"].lower())
            # Only still-empty fields. A pronoun the user typed while this was running
            # outranks a detected one, and the promise that a hand-set value is never
            # overwritten has to hold across the call, not just before it.
            if entry is not None and not entry.pronoun:
                entry.pronoun = row["pronoun"]
                filled.append(row)
        if filled:
            g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
        return {"filled": filled, "unresolved": unresolved, **_locked_payload(g)}


class BulkTermIn(BaseModel):
    # Not TermUpsert: its `type = "other"` default would make "no type given"
    # unrepresentable, and here "" is the signal for "auto-classify this row".
    model_config = ConfigDict(populate_by_name=True)
    korean: str = ""
    english: str = ""  # validated per-row so bad rows are reported, not 422'd
    type: str = ""
    note: str = ""
    pronoun: str = ""
    speech_register: str = Field("", alias="register")


class GlossaryBulkAdd(BaseModel):
    text: str = ""                           # legacy flat paste (old clients / curl)
    entries: list[BulkTermIn] | None = None  # structured rows parsed client-side


@app.post("/api/projects/{pid}/glossary/bulk-add")
async def bulk_add_glossary(pid: str, body: GlossaryBulkAdd) -> dict:
    """Add a pasted batch of terms — full entries, per-type groups, or a flat list.

    Rows that arrive with a recognizable type are added directly and never touch
    the user's Claude plan; only unlabeled rows go through one classify_terms
    call. Typed rows are saved even if that call fails (the response then carries
    `classify_error` + `unclassified` so the client can offer a one-click retry);
    the legacy all-untyped path keeps its all-or-nothing 429/502 behavior.
    """
    _, cfg = project_cfg(pid)
    if body.entries is not None:
        rows = [{"korean": t.korean, "english": t.english, "type": t.type, "note": t.note,
                 "pronoun": t.pronoun, "register": t.speech_register} for t in body.entries]
    else:
        rows = [{"english": t} for t in split_flat(body.text)]
    if not rows:
        raise HTTPException(400, "Nothing to add — paste terms separated by commas, or a JSON/CSV block.")
    if len(rows) > MAX_ROWS:
        raise HTTPException(400, f"Too many rows at once (max {MAX_ROWS}) — split the paste.")

    g = Glossary.load(cfg.paths.glossary_json)
    plan = prepare_bulk_rows(rows, g.entries())
    if len(plan.untyped) > MAX_UNTYPED:
        raise HTTPException(400, f"{len(plan.untyped)} terms need type detection — max {MAX_UNTYPED} "
                                 "per paste. Add types to the rows, or split the paste.")
    if not (plan.typed or plan.untyped or plan.updated):
        return {**_locked_payload(g), "added": [], "updated": [], "skipped": plan.skipped}

    # Collected rather than applied to `g`: `g` is a snapshot used to plan against, and
    # the classify call below can take minutes. Everything is written to a freshly
    # loaded glossary at the end.
    to_write: list[GlossaryEntry] = []
    added, updated = [], []
    for e in plan.typed:
        to_write.append(e)
        added.append({"english": e.english, "type": e.type})
    for e in plan.updated:
        to_write.append(e)
        updated.append({"english": e.english, "korean": e.korean, "type": e.type})

    classify_error = None
    if plan.untyped:
        translator = Translator(cfg.anthropic, cfg.translation)  # constructed only when needed
        try:
            types = await run_in_threadpool(translator.classify_terms,
                                            [u["english"] for u in plan.untyped])
        except RateLimitedError as exc:
            if not (added or updated):
                raise HTTPException(429, f"{exc} (this used your plan's allowance — try again later)")
            classify_error = f"{exc} — try those again later, or add them with a type."
        except TranslatorError as exc:
            if not (added or updated):
                raise HTTPException(502, f"Couldn't classify the terms: {exc}")
            classify_error = f"Couldn't classify the terms: {exc}"
        if classify_error is None:
            for u in plan.untyped:
                typ = types.get(u["english"].lower(), "other")  # model omissions stay "other"
                e = GlossaryEntry(korean=u["korean"], english=u["english"], type=typ,
                                  note=u["note"], pronoun=u["pronoun"], register=u["register"])
                to_write.append(e)
                added.append({"english": e.english, "type": typ})

    if to_write:
        # Under the lock, onto a fresh load. The worker calls queue_new_terms on every
        # finished chapter; saving the pre-plan snapshot would discard whatever it
        # found while the user's paste was being classified.
        with glossary_lock(cfg.paths.glossary_json):
            g = Glossary.load(cfg.paths.glossary_json)
            for e in to_write:
                g.add(e)
            g.save(cfg.paths.glossary_json, cfg.paths.glossary_md)
    resp = {**_locked_payload(g), "added": added, "updated": updated, "skipped": plan.skipped}
    if classify_error:
        resp["classify_error"] = classify_error
        resp["unclassified"] = [u["english"] for u in plan.untyped]
    return resp


@app.get("/api/projects/{pid}/glossary/export")
def export_glossary(pid: str, format: str = "csv") -> Response:
    project, cfg = project_cfg(pid)
    entries = Glossary.load(cfg.paths.glossary_json).entries()
    name = _safe_name(project.get("name", "glossary"))
    if (format or "csv").lower() == "json":
        content = json.dumps([asdict(e) for e in entries], ensure_ascii=False, indent=2)
        return Response(content, media_type="application/json",
                        headers={"Content-Disposition": _attachment(f"{name}-glossary.json")})
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["korean", "english", "type", "pronoun", "register", "note"])
    for e in entries:
        writer.writerow([e.korean, e.english, e.type, e.pronoun, e.register, e.note])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": _attachment(f"{name}-glossary.csv")})


# ----------------------------------------------------------------------------- series
# A novel longer than ~100 chapters arrives as several Google Docs, which the library
# otherwise shows as unrelated novels. A series groups those documents in reading order
# and resolves each chapter's global number. See server/series.py.
#
# NOTE ON ROUTE ORDER: the literal path /api/series/suggest MUST stay declared before
# /api/series/{sid}, or FastAPI captures "suggest" as a series id and the request silently
# 404s. Same footgun as the scanned-pages block above.

class CreateSeries(BaseModel):
    name: str = ""
    project_ids: list[str] = Field(default_factory=list)


def _checked_starts(starts: dict) -> dict:
    """Each member's start chapter: a real chapter number, or None for "carry on".

    Validated rather than stored as given, because resolve_mapping reads it as
    ``member.get("start_chapter") or (running + 1)`` -- so a stored 0 is FALSY and
    silently means "number this document automatically" instead of being rejected, and a
    negative one seeds numbering below the document before it. None means auto on
    purpose; 0 meant it by accident, which is the kind of difference that renumbers a
    whole novel and publishes it under the wrong names.
    """
    for pid, value in (starts or {}).items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise HTTPException(
                400, f"A start chapter has to be 1 or more, or empty to carry on from "
                     f"the document before it ({pid} got {value!r}).")
    return starts


class UpdateSeries(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    archived: bool | None = None
    # The ongoing/completed/hiatus label. It belongs to the SERIES rather than only to the
    # project because a four-document series is one novel to the person reading it --
    # "This Priest ...", "...2", "...3" are not three stories with three separate fates.
    # A standalone project keeps its own.
    status: str | None = None
    # Member order IS reading order, so reordering is a first-class edit.
    members: list[str] | None = None
    starts: dict[str, int | None] | None = None
    publish_targets: list[dict] | None = None


class MappingOverride(BaseModel):
    """One confirmed edit from the review table.

    ``index`` identifies the row and is never changed: it is the key tying a chapter to
    state.json, chapter-NNN.md, previous/, audit/ and variants/.
    """

    model_config = ConfigDict(populate_by_name=True)
    project_id: str
    index: int
    global_number: int | None = Field(default=None, alias="global")
    kind: str | None = None
    label: str | None = None


class PutMapping(BaseModel):
    overrides: list[MappingOverride] = Field(default_factory=list)


def require_series(sid: str) -> dict:
    series = series_mod.get_series(sid)
    if series is None:
        raise HTTPException(404, "That series doesn't exist.")
    return series


def _series_summary(series: dict, mapping: dict | None) -> dict:
    members = []
    for m in series.get("members") or []:
        pid = m.get("project_id")
        project = pj.get_project(pid) or {}
        member_map = ((mapping or {}).get("members") or {}).get(pid) or {}
        members.append({
            "project_id": pid,
            "name": project.get("name") or "",
            "chapter_count": project.get("chapter_count") or 0,
            "start_chapter": m.get("start_chapter"),
            "sealed": bool(m.get("sealed")),
            # A member whose project folder has gone is shown rather than hidden: a
            # silently shorter series would look like missing chapters instead.
            "missing": not project,
            "offline": bool(member_map.get("offline")),
            "needs_review": sum(
                1 for r in member_map.get("rows") or [] if r.get("confidence") == "low"
            ),
        })
    return {
        "id": series["id"],
        "name": series.get("name") or "",
        "archived": bool(series.get("archived")),
        "status": series.get("status") or pj.DEFAULT_STATUS,
        "created_at": series.get("created_at") or "",
        "members": members,
        "publish_targets": series.get("publish_targets") or [],
        "resolved": bool(mapping),
        # Set once the glossaries have actually been merged. Until then each member still
        # reads its own, which is what project_config keys the redirect on.
        "glossary_merged_at": series.get("glossary_merged_at") or "",
        "first": (mapping or {}).get("first"),
        "last": (mapping or {}).get("last"),
        "total": (mapping or {}).get("total") or 0,
        "gaps": (mapping or {}).get("gaps") or [],
        "duplicates": (mapping or {}).get("duplicates") or [],
    }


@app.get("/api/series")
def list_series_route() -> dict:
    return {"series": [
        _series_summary(s, series_mod.load_mapping(s["id"]))
        for s in series_mod.list_series()
    ]}


@app.get("/api/series/suggest")
def suggest_series_route() -> dict:
    """Novels that look like several documents of one story, proposed for linking.

    A suggestion only — nothing is written until the caller confirms. Reads project.json
    alone, so it makes no Google API calls and works offline.
    """
    taken = {m for s in series_mod.list_series() for m in series_mod.member_ids(s)}
    groups = []
    for g in series_mod.suggest_series():
        free = [m for m in g["members"] if m["project_id"] not in taken]
        # Nothing to propose if the group is already linked, or only one document of it
        # is still unattached.
        if len(free) < 2:
            continue
        groups.append({**g, "members": free})
    return {"groups": groups}


@app.get("/api/series/unlinked")
def unlinked_novels_route() -> dict:
    """Novels in no series — what can be added to one.

    Declared before ``/api/series/{sid}`` on purpose. FastAPI matches in registration
    order, so the other way round "unlinked" is captured as a series id and this silently
    404s — the same trap ``/api/series/suggest`` already has a test for.
    """
    taken = {m for s in series_mod.list_series() for m in series_mod.member_ids(s)}
    rows = [p for p in pj.list_projects() if p.get("id") not in taken]
    rows.sort(key=lambda p: (p.get("name") or "").casefold())
    return {"novels": [{
        "id": p.get("id"),
        "name": p.get("name") or "",
        "chapter_count": int(p.get("chapter_count") or 0),
        # Worth showing: a continuation document is a Google Doc, so a text project in
        # this list is more likely to be an imported novel than the next volume.
        "source_type": p.get("source_type") or "gdoc",
    } for p in rows]}


@app.post("/api/series")
def create_series_route(body: CreateSeries) -> dict:
    try:
        series = series_mod.create_series(body.name, body.project_ids)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    # Seed each member's starting chapter so the series is usable immediately: a range
    # stated in the document's name wins, else it carries on from the member before.
    seeds = []
    for pid in body.project_ids:
        project = pj.get_project(pid) or {}
        _, _, hint = series_mod.split_title(project.get("name") or "")
        seeds.append({
            "chapter_count": project.get("chapter_count") or 0,
            "start_hint": hint,
        })
    series_mod.seed_start_chapters(seeds)
    for member, seed in zip(series["members"], seeds):
        member["start_chapter"] = seed["start_chapter"]
    series_mod.write_series(series)
    # The status now lives on the series, so a part whose source already shows the end
    # has to say so there.
    for pid in body.project_ids:
        completion.recheck(pid)
    return _series_summary(series_mod.get_series(series["id"]) or series, None)


@app.get("/api/series/{sid}")
def get_series_route(sid: str) -> dict:
    series = require_series(sid)
    return _series_summary(series, series_mod.load_mapping(sid))


@app.post("/api/series/{sid}")
def update_series_route(sid: str, body: UpdateSeries) -> dict:
    series = require_series(sid)
    if body.name is not None:
        series["name"] = body.name.strip() or series.get("name") or "Untitled series"
    if body.archived is not None:
        series["archived"] = bool(body.archived)
    if body.status is not None:
        series["status"] = _checked_status(body.status)
    if body.publish_targets is not None:
        series["publish_targets"] = body.publish_targets
    if body.members is not None:
        current = {m.get("project_id"): m for m in series.get("members") or []}
        if set(body.members) != set(current):
            raise HTTPException(400, "Reordering must list exactly the current members.")
        series["members"] = [current[pid] for pid in body.members]
    if body.starts is not None:
        starts = _checked_starts(body.starts)
        for member in series.get("members") or []:
            if member.get("project_id") in starts:
                member["start_chapter"] = starts[member["project_id"]]
    series_mod.write_series(series)
    return _series_summary(series, series_mod.load_mapping(sid))


class AddMember(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str


@app.post("/api/series/{sid}/members")
def add_series_member_route(sid: str, body: AddMember) -> dict:
    """Attach an existing novel to the end of a series.

    Kept separate from the reorder in ``POST /api/series/{sid}`` rather than loosening
    that route's member-set check, because the two are different operations: reordering
    must not change who is in the series, and adding must seed a start chapter and refuse
    a project that already belongs somewhere else.
    """
    require_series(sid)
    try:
        series = series_mod.add_member(sid, body.project_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # A finished part 2 joining its series finishes the series.
    if completion.recheck(body.project_id):
        series = series_mod.get_series(sid) or series
    mapping = series_mod.load_mapping(sid)
    out = _series_summary(series, mapping)
    # The stored mapping was resolved before this document existed, so it has no rows for
    # it and the totals are short by a document. Said plainly, because a series that
    # silently looks shorter reads as lost chapters.
    out["needs_resolve"] = bool(mapping)
    return out


@app.delete("/api/series/{sid}")
def delete_series_route(sid: str) -> dict:
    """Unlink a series. The member novels themselves are never touched."""
    require_series(sid)
    series_mod.delete_series(sid)
    return {"ok": True}


class MergeGlossaries(BaseModel):
    # Conflict key -> chosen English spelling. The key is the Korean term, or for an
    # English-only name its case-folded English.
    picks: dict[str, str] = Field(default_factory=dict)
    dry_run: bool = True


@app.post("/api/series/{sid}/glossary/merge")
async def merge_series_glossary(sid: str, body: MergeGlossaries) -> dict:
    """Merge the members' glossaries into one for the series.

    The dry run is the point of the two-step: it reports every disagreement with its
    evidence and writes nothing, so the spellings that will be locked in for every future
    chapter get a human look first. Reads every translated chapter of the series to rank
    the candidates, hence the threadpool.
    """
    require_series(sid)
    try:
        return await run_in_threadpool(
            glossary_merge.merge_glossaries, sid, body.picks, dry_run=body.dry_run
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _local_member_chapters(pid: str) -> list:
    """A member's chapters as this computer already has them, without going online.

    The in-process cache first (it is the newest), then the stored source: pasted text
    and photo novels keep theirs, a Google Doc keeps the snapshot cache_source wrote the
    last time it was fetched. An empty list means "can't tell", never "no chapters".
    """
    if pid in _chapter_cache:
        return _chapter_cache[pid]
    project = pj.get_project(pid) or {}
    if project.get("source_type") in ("text", "images"):
        return pj.load_text_chapters(pid)
    return pj.load_cached_source(pid)


def _number_new_chapters(sid: str, series: dict, *, quick: bool = False) -> dict:
    """Give numbers to chapters added at the end of a series' documents, and say which
    new chapters could not be numbered safely.

    Runs when the Series or Posting page asks for this series, so chapters added to a
    document show up there without anyone pressing "Re-read documents". Cheap when nothing
    changed: it only re-reads the numbering when a member holds a different number of
    chapters than it has rows. series_mod.number_new_chapters decides what is safe.

    ``quick`` is for the overview of every series at once. It first compares the chapter
    count each document last reported (project.json, kept current whenever the app reads
    the document) and reads chapter text only for a series where that differs, because
    reading every document's text for 38 novels on each visit is too slow on this disk.
    """
    out = {"added": [], "waiting": []}
    stored = series_mod.load_mapping(sid)
    if not stored:
        return out
    rows_by_pid = {pid: len(m.get("rows") or [])
                   for pid, m in (stored.get("members") or {}).items()}
    if quick:
        def known(pid: str) -> int:
            cached = len(_chapter_cache.get(pid) or [])
            return cached or int((pj.get_project(pid) or {}).get("chapter_count") or 0)
        if all(known(pid) in (0, rows_by_pid.get(pid, 0))
               for pid in series_mod.member_ids(series)):
            return out
    chapters_by_pid: dict[str, list] = {}
    for pid in series_mod.member_ids(series):
        try:
            chapters_by_pid[pid] = _local_member_chapters(pid)
        except Exception:  # noqa: BLE001 — a member that can't be read is left as it is
            continue
    if all(not chs or len(chs) == rows_by_pid.get(pid, 0)
           for pid, chs in chapters_by_pid.items()):
        return out
    result = series_mod.number_new_chapters(series, chapters_by_pid)
    if result["doc"] is not None:
        series_mod.save_mapping(sid, result["doc"])
    out["added"] = result["added"]
    out["waiting"] = [
        {"project_id": pid, "name": (pj.get_project(pid) or {}).get("name") or "", "count": n}
        for pid, n in result["waiting"].items()
    ]
    return out


@app.get("/api/series/{sid}/mapping")
async def series_mapping(sid: str, refresh: bool = False) -> dict:
    """The resolved chapter numbering, plus the flags the review table needs.

    Served from mapping.json when it exists, because a resolved number must never be
    silently recomputed — the offline path cannot read chapter text, so re-deriving would
    quietly produce different answers. Pass ``refresh=true`` to re-resolve.
    """
    series = require_series(sid)
    stored = series_mod.load_mapping(sid)
    if stored and not refresh:
        auto = await run_in_threadpool(_number_new_chapters, sid, series)
        if auto["added"]:
            stored = series_mod.load_mapping(sid) or stored
        return {"series": _series_summary(series, stored), **stored,
                "auto_numbered": auto["added"], "unnumbered": auto["waiting"]}

    chapters_by_pid: dict[str, list] = {}
    for pid in series_mod.member_ids(series):
        try:
            _, cfg = project_cfg(pid)
            chapters_by_pid[pid] = await run_in_threadpool(get_chapters, pid, cfg, False)
        except Exception as exc:  # noqa: BLE001 — one bad member must not fail the series
            # Unreachable or unreadable: resolve_mapping keeps this member's existing
            # rows rather than blanking it, so one bad document can't wipe the series.
            errors.log_error(errors.explain(exc), where=f"series/{sid}/{pid}")
    doc = series_mod.resolve_mapping(series, chapters_by_pid)
    series_mod.save_mapping(sid, doc)
    return {"series": _series_summary(series, doc), **doc,
            "auto_numbered": [], "unnumbered": []}


@app.put("/api/series/{sid}/mapping")
def put_series_mapping(sid: str, body: PutMapping) -> dict:
    series = require_series(sid)
    doc = series_mod.load_mapping(sid)
    if not doc:
        raise HTTPException(400, "Resolve the numbering before confirming it.")
    overrides = []
    for o in body.overrides:
        item = {"project_id": o.project_id, "index": o.index}
        # Only fields the client actually sent are applied, so omitting "global" leaves
        # the resolved number alone while sending null deliberately clears it (which is
        # how a row is taken out of the reading sequence).
        if "global_number" in o.model_fields_set:
            item["global"] = o.global_number
        if o.kind is not None:
            item["kind"] = o.kind
        if o.label is not None:
            item["label"] = o.label
        overrides.append(item)
    doc = series_mod.apply_overrides(doc, overrides)
    series_mod.save_mapping(sid, doc)
    return {"series": _series_summary(series, doc), **doc}


# ----------------------------------------------------------------------------- posting
# Publishing finished chapters to the site that hosts them. The clicking happens in a
# browser extension running inside the user's own Chrome — the account cannot be shared,
# and since Chrome 136 nothing outside the browser can drive its everyday session. These
# endpoints are what that extension talks to: Python decides WHAT to post and records what
# happened, the extension only drives the page.
#
# NOTE ON ROUTE ORDER: all of these are literal paths under /api/posting/, so they cannot
# collide with a {param} route. Keep it that way.

class PostResult(BaseModel):
    sid: str
    target_id: str = "default"
    title: str
    project_id: str = ""
    index: int | None = None
    global_number: int | None = Field(default=None, alias="global")
    # posted | failed | skipped | needs-attention | creating
    #
    # "creating" is written BEFORE the site is asked to make the chapter, and is the only
    # durable trace of an attempt whose reply never came back. It never blocks a post --
    # plan_run counts only "posted" -- and the later "posted" replaces it, because record()
    # upserts on the title.
    status: str = "posted"
    remote_url: str = ""
    # The site's own id for the chapter. Kept so a chapter posted in an earlier session can
    # be changed later without matching it by name against whatever list the page happens
    # to have fetched.
    remote_id: str = ""
    price_coins: int = 0
    error: str = ""
    model_config = ConfigDict(populate_by_name=True)


@app.get("/api/posting/adapter")
def posting_adapter(site: str = "meiko") -> dict:
    """The site's locators and limits.

    Served from a TOML file the user can edit, so a redesign on the site is a one-line fix
    here rather than a code change plus an extension reload.
    """
    try:
        return posting.load_adapter(site)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


class SiteHealth(BaseModel):
    status: str
    problems: list[str] = Field(default_factory=list)
    version: str = ""


@app.get("/api/posting/health")
def posting_health() -> dict:
    return site_health.load()


@app.post("/api/posting/health")
def record_posting_health(body: SiteHealth) -> dict:
    """What the extension saw when it checked that meiko still works as posting expects."""
    if site_health.record(body.status, body.problems, body.version):
        remote.notify("meiko has changed",
                      "Hold off posting. The Posting page says what is different.")
    return site_health.load()


class ImportTargets(BaseModel):
    # The site's own series export: Title, Type, Status, Views, Admin URL.
    csv: str = ""


class ApplyTargets(BaseModel):
    assignments: list[dict] = Field(default_factory=list)


@app.post("/api/posting/targets/match")
def posting_targets_match(body: ImportTargets) -> dict:
    """Pair each linked series with its admin page, from the site's own series export.

    Reports only — nothing is written. Exact title matches are safe to apply in bulk;
    near-matches are listed separately because a rule should not decide whether
    "The Loathsome Scapegoat" and "That Loathsome Scapegoat" are the same novel.
    """
    return posting.match_targets(body.csv)


@app.post("/api/posting/targets/apply")
def posting_targets_apply(body: ApplyTargets) -> dict:
    """Write the publishing URLs. Pricing on each series is left untouched."""
    return posting.apply_targets(body.assignments)


@app.get("/api/posting/match")
def posting_match(url: str) -> dict:
    """Which series, if any, publishes to the page the extension is looking at.

    The extension knows its own URL and nothing else, so this is how it finds out what it
    is standing in front of — rather than the user having to copy a series id into the
    browser. Matched on the target's stored series URL, ignoring a trailing slash.
    """
    wanted = (url or "").rstrip("/")
    for series in series_mod.list_series():
        for target in series.get("publish_targets") or []:
            stored = str(target.get("series_url") or "").rstrip("/")
            # startswith, because the extension may be on a chapter page BELOW the series
            # URL rather than on the series page itself.
            if stored and wanted.startswith(stored):
                mapping = series_mod.load_mapping(series["id"])
                return {
                    "found": True,
                    "sid": series["id"],
                    "name": series.get("name") or "",
                    "target_id": target.get("id") or "default",
                    "free_through": target.get("free_through") or 0,
                    "coin_price": target.get("coin_price") or 0,
                    "resolved": bool(mapping),
                }
    return {"found": False}


@app.get("/api/posting/plan")
async def posting_plan(sid: str, target_id: str | None = None,
                       start: int | None = None, end: int | None = None,
                       site: str = "meiko") -> dict:
    """Everything a run would post, and every reason a chapter might be held back.

    Opens no browser. The one thing it may write is the numbering for chapters newly
    added at the end of a document (see _number_new_chapters); the plan itself writes
    nothing. Reads each chapter off disk to measure it, hence the threadpool.
    """
    series = require_series(sid)
    # Before planning, so chapters just added to a document are in the plan rather than
    # silently missing from it. Planning itself still writes nothing.
    auto = await run_in_threadpool(_number_new_chapters, sid, series)
    try:
        plan = await run_in_threadpool(
            posting.plan_run, sid, target_id, start=start, end=end, adapter_name=site
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**plan, "auto_numbered": auto["added"], "unnumbered": auto["waiting"]}


@app.get("/api/posting/available")
def posting_available() -> dict:
    """Every series with a publishing link, and how many chapters each has ready to post.

    The overview at the top of the Posting page. A quick count per series
    (posting.availability), not a plan: the plan for the series picked still decides what
    a run posts. Chapters newly added to the end of a document are numbered first, the
    same as on the Series and Posting pages, so they are counted. Views come from the
    studio's own series list the extension pushes, so the busiest novels sort first.
    """
    views = {}
    for row in importing.load_catalogue().get("series") or []:
        views[str(row.get("uid") or "")] = int(row.get("views") or 0)
    out = []
    for series in series_mod.list_series():
        for target in series.get("publish_targets") or []:
            if (target.get("site") or "meiko") != "meiko":
                continue
            sid = series["id"]
            try:
                auto = _number_new_chapters(sid, series, quick=True)
                summary = posting.availability(sid, target.get("id"))
            except Exception as exc:  # noqa: BLE001 — one bad series must not hide the rest
                errors.log_error(errors.explain(exc), where=f"posting/available/{sid}")
                continue
            match = re.search(r"/series/([^/?#]+)", str(target.get("series_url") or ""))
            out.append({
                "sid": sid,
                "name": series.get("name") or "",
                "archived": bool(series.get("archived")),
                "views": views.get(match.group(1), 0) if match else 0,
                **summary,
                "auto_numbered": auto["added"],
                "unnumbered": auto["waiting"],
            })
    out.sort(key=lambda r: (-r["views"], r["name"].casefold()))
    return {"series": out, "fresh_seconds": posting.FRESH_READING_SECONDS}


@app.get("/api/posting/payload")
async def posting_payload(sid: str, project_id: str, index: int,
                          site: str = "meiko", target_id: str | None = None) -> dict:
    """One chapter's title and finished HTML, ready to paste."""
    require_series(sid)
    try:
        return await run_in_threadpool(
            posting.chapter_payload, sid, project_id, index, adapter_name=site,
            target_id=target_id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/posting/ledger")
def posting_ledger(sid: str, target_id: str = "default") -> dict:
    require_series(sid)
    return posting.load_ledger(sid, target_id)


@app.delete("/api/posting/ledger")
def forget_posting_entry(sid: str, target_id: str = "default", title: str | None = None,
                         project_id: str | None = None, index: int | None = None) -> dict:
    """Take a chapter back out of the ledger, so it can be posted again.

    Deliberately a separate route from recording one. Everything else here only ever adds
    to the ledger, and the only way past a stale "already posted" was to change the
    chapter's title -- the same title-keying that let one chapter go up three times under
    three different numbers. Repairing that by hand meant editing the JSON on disk.

    Removing an entry does NOT touch the site: the chapter stays published until it is
    deleted there. This only says "stop treating it as already done".
    """
    require_series(sid)
    try:
        return posting.forget(sid, target_id, title=title,
                              project_id=project_id, index=index)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/posting/result")
def posting_result(body: PostResult) -> dict:
    """Record what happened to one chapter.

    Keyed on the chapter's title, because that is what the site displays and what a resume
    has to match against the live chapter list. A failed attempt is recorded too, and with
    its title — that is what lets a retry find the half-finished chapter already on the
    site and continue into it instead of creating a second one, which matters because
    deleting a chapter there has to be confirmed by retyping its name.
    """
    require_series(body.sid)
    entry = {
        "title": body.title,
        "project_id": body.project_id,
        "index": body.index,
        # The Korean this chapter was translated from. Recorded so the ledger can still
        # recognise it after a renumber has changed the title it generates -- which is
        # the one thing every other guard here is blind to. Empty when the caller did not
        # say which chapter it was, and the title carries it as before.
        "source_hash": posting.source_digest(body.project_id, body.index),
        "global": body.global_number,
        "status": body.status,
        "remote_url": body.remote_url,
        "remote_id": body.remote_id,
        "price_coins": body.price_coins,
        "error": body.error,
        "at": series_mod.now(),
    }
    return posting.record(body.sid, body.target_id, entry)



# --- the run request -------------------------------------------------------
# How the app asks the browser to post, which it could not do before: the extension panel
# on the site's own tab was the only trigger, so the Posting page could preview a run but
# never start one.
#
# A queued run lives in a FILE rather than in the in-memory job registry, because it waits
# for a browser and so has to survive a restart of this process. That is also what makes
# triggering from a phone work — the run waits on disk, not in whatever tab pressed Start.
#
# Progress is polled, not streamed. See the long note on Job in this file: registration
# there is welded to spawning a Python coroutine, publish() must happen on the event loop,
# and the worker's own finally would close the stream before the extension began. Posting
# emits one event per chapter, roughly every ten to twenty seconds, so a durable file read
# every two seconds is both simpler and worth more than the latency.
#
# EVERY one of these is called from the extension's SERVICE WORKER, never its content
# script: MV3 grants the worker cross-origin access through host_permissions, so meiko can
# stay out of this app's CORS list. Adding a call from the content script would force that
# list open. Keep it in background.js.

class SiteSnapshot(BaseModel):
    sid: str
    target_id: str = "default"
    # The site's own chapter records: title plus paid/coins/state/remote_id. Richer than
    # titles alone, which is what lets the plan say a chapter went up at the wrong price
    # or is still private.
    rows: list[dict] = Field(default_factory=list)
    # How to fold this into what is already stored. Merge is the default and the safe
    # direction -- see write_site.
    mode: str = "merge"
    # Where the reading came from: "api" for the site's own records, "dom" for a scrape of
    # the page. Recorded so a thin reading is recognisable later.
    source: str = ""
    # Still accepted so an extension that has not been reloaded keeps working.
    titles: list[str] = Field(default_factory=list)
    # The coin value in each paid row. The site export carries no price anywhere, and this
    # is the only place it is visible, so this is how the app learns what a series charges
    # instead of the number being typed in once per series.
    prices: list[int] = Field(default_factory=list)


class RunOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int | None = None
    end: int | None = None
    up_to: int | None = None
    limit: int | None = None
    post_state: str = "public"


class RunRequest(BaseModel):
    sid: str
    target_id: str | None = None
    options: RunOptions = Field(default_factory=RunOptions)


class RunTarget(BaseModel):
    sid: str
    target_id: str | None = None


class ClaimRequest(BaseModel):
    # The tab's own URL, so a browser sitting on some other novel never picks up work.
    url: str = ""
    # Generated by the extension. The only thing stopping a second tab taking over a live
    # run, which on a coin platform is what stops a chapter being posted (and charged) twice.
    token: str = ""


class ProgressReport(BaseModel):
    sid: str
    target_id: str = "default"
    token: str = ""
    event: dict = Field(default_factory=dict)


@app.post("/api/posting/site")
def posting_site(body: SiteSnapshot) -> dict:
    """Record the chapter list the extension just read off the site.

    Python has no session on the site and no business having one, so this is the only way
    the plan can know what is already published. Without it, a series that was being posted
    by hand long before this app existed reads as entirely unposted.
    """
    require_series(body.sid)
    # Rows when the extension sends them, titles when it is an older build that does not.
    rows = body.rows or body.titles
    try:
        return posting.write_site(body.sid, body.target_id, rows,
                                  body.prices or None, mode=body.mode,
                                  source=body.source)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/posting/run")
async def posting_run_start(body: RunRequest) -> dict:
    """Queue a posting run. Writes nothing to the site.

    Reads every chapter in range off disk to work out what the run covers, hence the
    threadpool — the same reason /api/posting/plan is async.
    """
    require_series(body.sid)
    try:
        return await run_in_threadpool(
            posting.request_run, body.sid, body.target_id,
            options=body.options.model_dump(),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/posting/run")
def posting_run_get(sid: str, target_id: str = "default") -> dict:
    """The current run and its progress, or nothing. Polled by the Posting page.

    Cheap on purpose: one small JSON read, no chapter files touched, so a two-second poll
    costs nothing. ``stalled`` is worked out here rather than by any timer.
    """
    require_series(sid)
    return {"run": posting.run_view(posting.load_run(sid, target_id)),
            "stale_after": posting.STALE_AFTER_SECONDS,
            "poll_seconds": posting.CLAIM_POLL_SECONDS}


@app.delete("/api/posting/run")
def posting_run_cancel(sid: str, target_id: str | None = None) -> dict:
    """Stop a run. The browser finds out on its next report and stops there.

    A chapter already in flight finishes: interrupting between creating it and filling it
    is what leaves a half-made chapter on the site, and deleting one there has to be
    confirmed by retyping its name.
    """
    require_series(sid)
    try:
        return {"run": posting.cancel_run(sid, target_id)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/posting/run/resume")
def posting_run_resume(body: RunTarget) -> dict:
    """Put a stalled or stopped run back in the queue, keeping its progress."""
    require_series(body.sid)
    try:
        return {"run": posting.resume_run(body.sid, body.target_id)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/posting/claim")
def posting_claim(body: ClaimRequest) -> dict:
    """Hand this tab the queued run for the series it is on, once.

    Called on a timer by the extension while it sits on the site. A compare-and-set: only
    a queued run is handed out, and handing it out marks it as taken, so a second tab gets
    nothing rather than posting the same chapters in parallel.
    """
    try:
        return {"run": posting.claim_run(body.url, body.token)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/posting/progress")
def posting_progress(body: ProgressReport) -> dict:
    """A heartbeat and one thing that just happened, from the browser doing the posting.

    Answers with ``cancelled`` so a Cancel pressed in the app reaches the extension on its
    next report — the same cooperative stop a translation uses, polled instead of awaited.
    """
    require_series(body.sid)
    try:
        return posting.record_progress(body.sid, body.target_id, body.token, body.event)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc




# ----------------------------------------------------------------------------- importing
# Reading a novel that is already published back into the library.
#
# About 50 novels are live on the site with no local project, and picking one up meant
# copying every posted chapter into a Google Doc by hand. The site answers its whole
# chapter list, text included, in a single request -- so the Doc step disappears rather
# than being automated.
#
# Python cannot read the site: it has no session there and no business having one. The
# extension reads it from inside the logged-in browser and hands over plain records; every
# decision about what lands on disk is made in server/importing.py where it can be tested.
#
# As with the posting endpoints, the extension calls these from its SERVICE WORKER, never
# from its content script -- MV3 grants the worker cross-origin access through
# host_permissions, so meiko stays out of this app's CORS list.


class SiteChapter(BaseModel):
    title: str = ""
    html: str = ""
    # The site's own values, kept so the ledger can address a chapter this app never made.
    remote_id: str = ""
    remote_uid: str = ""
    paid: bool = False
    coins: int = 0
    state: str = ""


class SiteCatalogue(BaseModel):
    studio_uid: str = ""
    series: list[dict] = Field(default_factory=list)


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = ""
    series_uid: str = ""
    series_url: str = ""
    site: str = "meiko"
    chapters: list[SiteChapter] = Field(default_factory=list)


@app.post("/api/import/catalogue")
def import_catalogue(body: SiteCatalogue) -> dict:
    """Record the studio's own series list, so the Import page has something to offer."""
    try:
        importing.write_catalogue(body.series, studio_uid=body.studio_uid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return importing.candidates()


@app.get("/api/import/candidates")
def import_candidates() -> dict:
    """Every series on the site, each marked with whether it is already in the library.

    Marked rather than filtered: a list that silently omits rows cannot be checked, and
    "why is that novel missing" is a worse question than "why is that row greyed out".
    """
    return importing.candidates()


@app.post("/api/import/preview")
async def import_preview(body: ImportRequest) -> dict:
    """What importing these chapters would produce. Writes nothing.

    The gate in front of the write: how many chapters, in what order and how that was
    decided, what could not be represented in Markdown, which chapters Markdown would read
    back differently, and which ones the numbering resolver will refuse to number.
    """
    rows = [c.model_dump() for c in body.chapters]
    if not rows:
        raise HTTPException(400, "No chapters were sent.")
    out = await run_in_threadpool(importing.prepare, rows)
    already = importing.existing_import(body.series_uid)
    return {
        **out,
        # Dropped from the preview: a whole novel of HTML is megabytes and the page only
        # needs the counts and the warnings.
        "chapters": [{k: v for k, v in c.items() if k != "markdown"} for c in out["chapters"]],
        "chars": sum(len(c["markdown"]) for c in out["chapters"]),
        "already_imported": already.get("name") if already else None,
    }


@app.post("/api/import/site")
async def import_site(body: ImportRequest) -> dict:
    """Create a novel in the library from chapters already published on the site.

    Reads and writes a file per chapter, hence the threadpool -- the same reason
    /api/posting/plan is async.
    """
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Give the novel a name.")
    rows = [c.model_dump() for c in body.chapters]
    if not rows:
        raise HTTPException(400, "No chapters were sent.")
    try:
        out = await run_in_threadpool(
            importing.import_novel, name, rows,
            series_uid=body.series_uid, series_url=body.series_url, site=body.site,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # A brand-new project cannot be in either cache, but clearing them costs nothing and
    # means this does not become wrong if importing into an EXISTING novel is added later.
    _chapter_cache.pop(out["pid"], None)
    _invalidate_consistency(out["pid"])
    return {
        "pid": out["pid"],
        # The series the novel was linked into, so a caller can go straight to its
        # numbering and pricing rather than hunting for it.
        "sid": out["sid"],
        "name": out["project"]["name"],
        "imported": out["imported"],
        "numbered": out["numbered"],
        "pricing": out["pricing"],
        "order": out["order"],
        "losses": out["losses"],
        "unfaithful": out["unfaithful"],
        "empty": out["empty"],
        "demoted": out["demoted"],
        "unnumbered": out["unnumbered"],
        "names_queued": out["names_queued"],
    }


# ----------------------------------------------------------------------------- translation jobs
class TranslateRequest(BaseModel):
    indices: list[int] | None = None  # None = all Korean chapters not yet done
    force: bool = False


# What a queued item asks the worker to do. All of these run through the same Job so
# they show up in the Activity view, stream to the live console, and honour Stop and
# the rate-limit auto-resume without any of that being reimplemented per operation.
TASK_TRANSLATE = "translate"   # translate the Korean source (the original behaviour)
TASK_RESOLVE = "resolve"       # AI resolve: re-translate, corrected for what failed
TASK_PRONOUNS = "pronouns"     # rewrite only the pronouns of mis-gendered characters
TASK_OCR = "ocr"               # read Korean text out of one scanned page image
TASK_OCR_VERIFY = "ocr-verify"  # proof-read one page's text against its photo
TASK_KINDS = (TASK_TRANSLATE, TASK_RESOLVE, TASK_PRONOUNS, TASK_OCR, TASK_OCR_VERIFY)

# Kinds whose index is a PAGE sequence number rather than a chapter index.
PAGE_TASK_KINDS = (TASK_OCR, TASK_OCR_VERIFY)

# How each kind is described in the UI and the terminal.
TASK_LABEL = {
    TASK_TRANSLATE: "Translating",
    TASK_RESOLVE: "AI resolve on",
    TASK_PRONOUNS: "Fixing pronouns in",
    TASK_OCR: "Reading page",
    TASK_OCR_VERIFY: "Double-checking page",
}


def _queue_key(idx: int, kind: str) -> str:
    """Dedup key for the pending set.

    Pages and chapters share one worker but NOT one number space: once a scanned
    novel has been built, page 5 and chapter 5 both exist and are different things.
    Deduping on the bare index would make queueing a page silently drop a chapter (or
    the reverse). ``queue_state()`` still reports plain integer indices, so the
    Activity views and /api/queue are unaffected.
    """
    return f"{'pg' if kind in PAGE_TASK_KINDS else 'ch'}:{idx}"


class TaskRefused(Exception):
    """A repair declined to write anything, leaving the chapter exactly as it was.

    Distinct from a failure: nothing broke and nothing changed, so the chapter must
    keep its existing status rather than being marked failed. Raised when the pronoun
    rewrite comes back having altered more than pronouns, or when there is nothing
    saved to correct.
    """


def _run_task(
    kind: str,
    ch: Chapter,
    total: int,
    translator: Translator,
    glossary: Glossary,
    cfg: Config,
    state: State,
    hooks: StreamHooks,
) -> str:
    """Run one queued item. Blocking — always called via run_in_threadpool."""
    if kind == TASK_RESOLVE:
        rec = state.get(ch.index) or {}
        instruction = _corrective_instruction(rec.get("failures", []), pronoun_conflicts(rec))
        return repair_chapter(ch, total, translator, glossary, cfg, state,
                              instruction=instruction)
    if kind == TASK_PRONOUNS:
        try:
            return fix_pronouns_chapter(ch, total, translator, glossary, cfg, state,
                                        conflicts=pronoun_conflicts(state.get(ch.index)),
                                        hooks=hooks)
        except ValueError as exc:
            # The guard rejected the rewrite, or there was nothing to correct. Either
            # way the chapter on disk is untouched — say so instead of failing it.
            raise TaskRefused(str(exc)) from exc
    return process_chapter(ch, total, translator, glossary, cfg, state, hooks)


class Job:
    """A per-project translation worker fed by an APPENDABLE FIFO queue. Chapters can
    be enqueued while it runs, so the user never has to wait for one to finish before
    queuing the next. One worker per project keeps writes to state.json serialized."""

    def __init__(self, job_id: str, pid: str):
        self.id = job_id
        self.pid = pid
        # (chapter index, force, kind). `kind` is what to DO with the chapter:
        # "translate" (the default), "resolve" (AI re-translate targeting its failures),
        # or "pronouns" (rewrite only the mis-gendered pronouns). Routing them all
        # through this one queue is what puts them in the Activity view for free, and
        # keeps one worker per novel so writes to state.json stay serialized.
        self.pending: deque[tuple[int, bool, str]] = deque()
        # Namespaced "ch:<i>" / "pg:<i>" keys pending or in-flight (for dedup) — see
        # _queue_key: a page and a chapter can share a number.
        self.queued: set[str] = set()
        self.current: int | None = None       # chapter being worked on right now
        self.kind: str = TASK_TRANSLATE       # what is being done to it
        self.force = False                    # and whether it was asked for again
        self.history: list[dict] = []         # every event so far, replayed on (re)connect
        self.subscribers: list[asyncio.Queue] = []  # one queue per live SSE consumer
        self.done = False
        self.cancelled = False
        self.terminal: dict | None = None      # final event, replayable for late consumers
        # Live view of the chapter in flight: the Korean the model was given plus the
        # English streamed back so far. Replayed as one frame when a stream (re)connects
        # mid-chapter, so a reload doesn't drop the user into a blank console.
        self.live: dict | None = None
        # Cooperative stop for the in-flight chapter. The translator polls this between
        # streamed messages; a threadpool thread can't be killed from out here.
        self.abort = threading.Event()
        # Set while the worker sleeps out a rate limit, waiting for the plan's usage
        # window to refresh: {resume_at, resets_at, message, since}. None otherwise.
        self.waiting: dict | None = None
        self.wake = asyncio.Event()            # cancel/resume-now interrupts the sleep
        # The worker mutates `pending` on the event loop while request THREADS read it
        # (/api/queue polls every few seconds, and Apply checks whether this chapter is
        # busy). Iterating a deque that changes size raises RuntimeError, which surfaced
        # as intermittent 500s that blanked the dashboard. Every touch of `pending` goes
        # through the helpers below.
        self._pending_lock = threading.Lock()
        # Hands-free: whether a look put work on this job, the chapters it queued to
        # translate (checked again before each starts, and told about when it ends), and
        # whether the phone was told this job is waiting for the plan.
        self.hands_free = False
        self.hands_free_chapters: set[int] = set()
        self.told_waiting = False
        self.novel = ""
        # When the item in progress started, for "how long has this taken" and for
        # learning how long a chapter usually takes.
        self.item_started_at: float | None = None
        # Pause: finish the chapter in progress, then wait with the queue kept, until
        # Continue. Not Stop, which empties the queue. And while waiting, why:
        # {reason: "paused" | "memory", since}. None when not holding.
        self.user_paused = False
        self.hold: dict | None = None
        self.notices = activity.JobNotices()

    # ---- queue access (always under _pending_lock) ----
    def enqueue(self, items: list[tuple[int, bool, str]], *,
                ahead_of_chapters: bool = False) -> list[int]:
        """Append (index, force, kind) triples, skipping ones already queued/in-flight.

        ``ahead_of_chapters`` puts them before the first chapter waiting, in order:
        a photo needs reading while the book is still open, and a translation can wait.
        """
        added = []
        with self._pending_lock:
            at = next((i for i, (_idx, _f, kind) in enumerate(self.pending)
                       if kind not in PAGE_TASK_KINDS), len(self.pending))
            for idx, force, kind in items:
                key = _queue_key(idx, kind)
                if key in self.queued:
                    continue
                self.queued.add(key)
                if ahead_of_chapters:
                    self.pending.insert(at, (idx, force, kind))
                    at += 1
                else:
                    self.pending.append((idx, force, kind))
                added.append(idx)
        return added

    def snapshot_pending(self) -> list[tuple[int, bool, str]]:
        """A stable copy, safe to iterate from any thread."""
        with self._pending_lock:
            return list(self.pending)

    def take_next(self) -> tuple[int, bool, str] | None:
        with self._pending_lock:
            return self.pending.popleft() if self.pending else None

    def put_back(self, item: tuple[int, bool, str]) -> None:
        """Return an interrupted item to the head so it is retried first."""
        with self._pending_lock:
            self.pending.appendleft(item)

    def move_to_front(self, index: int) -> bool:
        """Make a waiting chapter the next one done. It goes behind any photos still
        waiting to be read, which go first for the same reason ``enqueue`` puts them
        there: the book is open now, and a translation can wait."""
        with self._pending_lock:
            at = next((pos for pos, (idx, _f, kind) in enumerate(self.pending)
                       if idx == index and kind not in PAGE_TASK_KINDS), None)
            if at is None:
                return False
            item = self.pending[at]
            del self.pending[at]
            front = next((pos for pos, (_i, _f, kind) in enumerate(self.pending)
                          if kind not in PAGE_TASK_KINDS), len(self.pending))
            self.pending.insert(front, item)
            return True

    def drain(self) -> list[tuple[int, bool, str]]:
        """Remove and return everything still waiting."""
        with self._pending_lock:
            dropped = list(self.pending)
            self.pending.clear()
            return dropped

    def resumable(self) -> list[dict]:
        """The queued chapter work a client may queue again once this job has stopped.

        A paused job is over on the server, so the tab's Resume re-queues what was still
        waiting. That used to be ``pending``, which mixes in page sequence numbers: queued
        again as chapters, page 5 became "re-translate chapter 5". And every item went back
        as a forced translation, so a chapter that was already finished — queued without
        force, and about to be skipped — was translated again. So only chapter items are
        listed, each keeping its own kind and force. Nor is a chapter hands-free queued:
        the server tries those again itself, and a Resume in a tab would translate them
        twice.
        """
        return [{"index": i, "kind": kind, "force": force}
                for i, force, kind in self.snapshot_pending()
                if kind not in PAGE_TASK_KINDS
                and not (kind == TASK_TRANSLATE and i in self.hands_free_chapters)]

    def queue_state(self) -> dict:
        pending = self.snapshot_pending()
        # Before anything starts, `kind` is the default and would mislabel a queued
        # repair as "Translating" until its start event lands — so fall back to what
        # is at the head of the queue.
        kind = self.kind if self.current is not None else (
            pending[0][2] if pending else self.kind)
        return {"current": self.current, "kind": kind,
                "pending": [i for i, _, _ in pending],
                "resumable": self.resumable(),
                "waiting": self.waiting,
                "paused": self.user_paused,
                "hold": self.hold}

    def publish(self, ev: dict) -> None:
        """Fan an event out to every connected stream and remember it for replay.

        Non-terminal events are stamped with the live queue state; terminal
        (paused/done) events carry their own. Multiple consumers (two tabs, a
        reconnect, dev StrictMode) each get their own copy — no event splitting."""
        if ev.get("type") not in ("paused", "done"):
            ev = {**ev, **self.queue_state()}
        else:
            self.terminal = ev
        self.history.append(ev)
        if len(self.history) > 1000:
            self.history = self.history[-1000:]
        console.print_event(self.pid, ev)
        for q in list(self.subscribers):
            q.put_nowait(ev)
        # Before hands-free, which forgets a chapter once it has told the phone about it.
        try:
            _activity_heard(self, ev)
        except Exception as exc:  # noqa: BLE001 — a notice never breaks a job
            errors.log_error(errors.explain(exc), where=f"activity/{self.pid}")
        if self.hands_free:
            try:
                _hands_free_heard(self, ev)
            except Exception as exc:  # noqa: BLE001 — telling the phone never breaks a job
                errors.log_error(errors.explain(exc), where=f"hands-free/{self.pid}")

    def publish_live(self, ev: dict) -> None:
        """Fan out a high-frequency streaming event WITHOUT recording it in history.

        Deltas arrive many times per chapter; appending them would fill the 1000-event
        replay buffer with fragments and evict the real start/chapter/done events. A
        (re)connecting consumer gets ``self.live`` as a single catch-up frame instead.

        Must be called on the event loop — the translator runs in a worker thread and
        marshals here via ``loop.call_soon_threadsafe``.
        """
        console.print_event(self.pid, ev)
        for q in list(self.subscribers):
            q.put_nowait(ev)

    def live_frame(self) -> dict | None:
        """The current chapter's accumulated state as a replayable single event."""
        return {"type": "live", **self.live, **self.queue_state()} if self.live else None


def _persist_chapter_state(state: State, path: Path, idx: int) -> State:
    """Persist ONLY chapter ``idx``'s record without clobbering concurrent edits.

    The worker holds one in-memory ``state`` for the whole job, but the user can
    edit/accept/resolve OTHER chapters while it runs (each via its own load→save).
    Saving the worker's stale whole-state would discard those edits. So reload the
    on-disk state, overlay just this chapter, save atomically, and hand the merged
    state back for the worker to keep using (so later is_done/cost reads are current)."""
    rec = state.chapters.get(str(idx))
    with mutate_state(path) as fresh:
        if rec is not None:
            fresh.chapters[str(idx)] = rec
    return fresh


# Rate-limit waiting policy: how the worker rides out an exhausted usage window.
_RATE_LIMIT_BUFFER = 60          # sec past resets_at before retrying (clock skew slack)
_FALLBACK_WAIT = 5 * 60          # first retry when the SDK gave no resets_at
_FALLBACK_WAIT_MAX = 60 * 60     # backoff cap for unknown reset times
_MAX_WAIT = 12 * 3600            # sanity cap: distrust reset times further out than this
_MAX_STRIKES = 6                 # consecutive rate-limited retries before giving up


_HOLD_RECHECK = 15.0             # sec between looks while holding for memory


def _hold_reason(job: Job, *, holding: str | None = None) -> str | None:
    """Why this job should not start its next item now: ``"paused"`` by the user,
    ``"memory"`` when the hold is switched on and memory is short, else None."""
    if job.user_paused:
        return "paused"
    settings = activity.load_settings()
    if activity.memory_low(settings, activity.free_memory(), holding=holding == "memory"):
        return "memory"
    return None


async def _wait_while_held(job: Job) -> None:
    """Wait, keeping the queue, while the job is paused or held for memory.

    Woken early by Continue (``job.wake``). Rate-limit waiting is separate, in
    ``_sleep_until``: Continue must not cut a rate-limit wait short, and doesn't, because
    it only wakes a job that is holding here.
    """
    told: str | None = None
    while not job.cancelled and job.pending:
        reason = _hold_reason(job, holding=told)
        if reason is None:
            break
        if reason != told:
            job.hold = {"reason": reason, "since": time.time()}
            job.publish({"type": "hold", "reason": reason})
            told = reason
        job.wake.clear()
        try:
            await asyncio.wait_for(job.wake.wait(), timeout=_HOLD_RECHECK)
        except asyncio.TimeoutError:
            pass
    if told is not None:
        job.hold = None
        job.publish({"type": "released"})


async def _sleep_until(job: Job, when: float) -> None:
    """Sleep until ``when`` (epoch sec), waking early if the job is cancelled,
    resume-now is clicked (job.wake), or the queue empties. Chunked so a laptop
    sleeping through the deadline or a cleared queue is noticed within a minute."""
    job.wake.clear()
    while time.time() < when and job.pending and not job.cancelled:
        try:
            await asyncio.wait_for(job.wake.wait(), timeout=min(when - time.time(), 60))
            return  # woken explicitly
        except asyncio.TimeoutError:
            continue


def _build_hooks(job: Job, loop: asyncio.AbstractEventLoop) -> tuple[StreamHooks, Callable[[], None]]:
    """Live-progress hooks for one chapter.

    ``process_chapter`` runs in a threadpool, so every callback here executes on a
    WORKER THREAD while ``job.publish_live`` touches asyncio queues that belong to the
    event loop. Each hook therefore marshals across with ``call_soon_threadsafe`` and
    does no other work inline.

    Deltas are coalesced on the worker-thread side: the SDK emits many small text
    blocks, and scheduling a loop callback plus an SSE frame for each one would flood
    both. We flush on a size or time threshold instead.

    Returns the hooks plus a ``flush()`` the caller MUST invoke once the chapter ends —
    otherwise the final sub-threshold fragment stays buffered and the live view is
    permanently missing the chapter's last couple of sentences.
    """
    buf: list[str] = []
    pending = {"chars": 0, "last": 0.0}
    lock = threading.Lock()

    FLUSH_CHARS = 200
    FLUSH_SECONDS = 0.1

    def _apply_text(text: str) -> None:
        # Runs on the loop: mutate job.live, then fan out the accumulated snapshot.
        if job.live is None:
            return
        job.live["english"] = job.live.get("english", "") + text
        job.publish_live({
            "type": "delta", "index": job.live.get("index"), "text": text,
            "paragraphs": _paragraph_count(job.live["english"]),
            "chunk": job.live.get("chunk", [1, 1]),
        })

    def _flush(force: bool = False) -> None:
        with lock:
            now = time.monotonic()
            if not buf:
                return
            if not force and pending["chars"] < FLUSH_CHARS \
                    and now - pending["last"] < FLUSH_SECONDS:
                return
            text = "".join(buf)
            buf.clear()
            pending["chars"] = 0
            pending["last"] = now
        loop.call_soon_threadsafe(_apply_text, text)

    def on_text(chunk: str) -> None:
        with lock:
            buf.append(chunk)
            pending["chars"] += len(chunk)
        _flush()

    def on_source(paragraphs: list[str]) -> None:
        def apply() -> None:
            if job.live is None:
                return
            job.live["source"] = paragraphs
            job.publish_live({"type": "source", "index": job.live.get("index"),
                              "source": paragraphs, "paragraphs": len(paragraphs)})
        loop.call_soon_threadsafe(apply)

    def on_reset(reason: str) -> None:
        _flush(force=True)

        def apply() -> None:
            if job.live is None:
                return
            # "retry" redoes the whole chapter, so everything streamed is void. A
            # reconnect/restart only lost the current chunk, so keep what earlier
            # chunks committed (see StreamHooks' docstring).
            job.live["english"] = "" if reason == "retry" else job.live.get("committed", "")
            if reason == "retry":
                job.live["attempt"] = job.live.get("attempt", 1) + 1
            job.publish_live({"type": "reset", "index": job.live.get("index"),
                              "reason": reason, "english": job.live["english"]})
        loop.call_soon_threadsafe(apply)

    def on_chunk(i: int, n: int) -> None:
        _flush(force=True)

        def apply() -> None:
            if job.live is None:
                return
            # Chunk boundary = commit point: prose from completed chunks is final.
            job.live["committed"] = job.live.get("english", "")
            job.live["chunk"] = [i, n]
            job.publish_live({"type": "chunk", "index": job.live.get("index"),
                              "chunk": [i, n]})
        loop.call_soon_threadsafe(apply)

    def on_stage(name: str) -> None:
        _flush(force=True)

        def apply() -> None:
            if job.live is not None:
                job.live["stage"] = name
        loop.call_soon_threadsafe(apply)

    hooks = StreamHooks(on_source=on_source, on_text=on_text, on_reset=on_reset,
                        on_chunk=on_chunk, on_stage=on_stage, abort=job.abort)
    return hooks, lambda: _flush(force=True)


def _paragraph_count(text: str) -> int:
    """Complete paragraphs in the streamed English so far — drives the progress bar
    and the source-alignment highlight."""
    if not text:
        return 0
    return len([p for p in SEP_RE.split(text) if p.strip()])


def _rate_limit_resume_at(exc: Exception, strikes: int) -> tuple[float, float | None]:
    """When to resume after a rate limit, plus the plan's own reset time if known.

    One copy of the policy, so the chapter and page paths can never drift on how long
    they wait out a limit.
    """
    resets_at = getattr(getattr(exc, "info", None), "resets_at", None)
    now = time.time()
    if resets_at and now < resets_at <= now + _MAX_WAIT:
        return resets_at + _RATE_LIMIT_BUFFER, resets_at
    # No or stale reset time (e.g. a bare 429): back off instead.
    return now + min(_FALLBACK_WAIT * (2 ** (strikes - 1)), _FALLBACK_WAIT_MAX), resets_at


def _run_page_task(kind: str, pid: str, page: dict, cfg: Config,
                   translator: Translator, hooks: StreamHooks) -> dict:
    """Run one queued page item. Blocking — always called via run_in_threadpool.

    Returns the fields to merge into the page's record in pages.json.
    """
    image = pages_mod.resolve_page_file(pid, page.get("id", ""))
    if image is None:
        raise TaskRefused("that page's image file is missing")

    if kind == TASK_OCR_VERIFY:
        text = (page.get("text") or "").strip()
        if not text:
            raise TaskRefused("there is nothing transcribed on that page to check yet")
        result = ocr.verify_page(translator, image, text, hooks)
        return {
            "verify": {
                "at": pages_mod.now_iso(),
                "verdict": result.verdict,
                "issues": [vars(i) for i in result.issues],
                "cost_usd": result.cost_usd,
            },
            # "unclear" means the check gave no answer, which approves nothing.
            "status": (pages_mod.STATUS_NEEDS_CHECK
                       if result.verdict in ("discrepancies", "unclear")
                       else pages_mod.STATUS_OK),
            "_usage": result.usage,
            "_cost": result.cost_usd,
        }

    result = ocr.transcribe_page(translator, image, hint=page.get("hint") or None,
                                 hooks=hooks)
    text = result.text
    attempts = int(((page.get("ocr") or {}).get("attempts") or 0)) + 1
    return {
        "text": text,
        "raw_text": text,
        "confidence": result.confidence,
        "notes": result.notes,
        "heading": result.heading,
        "starts_mid_sentence": result.starts_mid_sentence,
        "ends_mid_sentence": result.ends_mid_sentence,
        "ends_mid_word": result.ends_mid_word,
        "hangul_fraction": round(hangul_fraction(text), 3),
        "chars": len(text),
        "hint": "",
        "verify": None,
        "error": None,
        # A page the model itself was unsure about goes to the reader, not straight
        # into the novel. Everything else is provisionally fine.
        "status": (pages_mod.STATUS_OK if result.confidence == "high"
                   else pages_mod.STATUS_NEEDS_CHECK),
        "ocr": {"at": pages_mod.now_iso(), "attempts": attempts,
                "usage": result.usage, "cost_usd": result.cost_usd},
        "_usage": result.usage,
        "_cost": result.cost_usd,
    }


def _apply_page_result(pid: str, page_id: str, fields: dict) -> dict:
    """Merge a finished page result into pages.json and return the updated record.

    OCR spend is accumulated HERE rather than in state.json: that file is keyed by
    chapter index, and a page sequence number would corrupt a real chapter's totals.
    """
    usage = fields.pop("_usage", {}) or {}
    cost = float(fields.pop("_cost", 0.0) or 0.0)
    with pages_mod.mutate_pages(pid) as doc:
        rec = pages_mod.find_page(doc, page_id)
        if rec is None:
            return {}
        before = pages_mod.seam_inputs(rec)
        rec.update(fields)
        if pages_mod.seam_inputs(rec) != before:
            pages_mod.reopen_seams(doc, rec)
        totals = doc.setdefault("totals", {})
        totals["cost_usd"] = round(float(totals.get("cost_usd") or 0.0) + cost, 6)
        for key, value in (usage or {}).items():
            if isinstance(value, (int, float)):
                totals[key] = (totals.get(key) or 0) + value
        return dict(rec)


def _set_page_status(pid: str, page_id: str, status: str, **fields) -> None:
    with pages_mod.mutate_pages(pid) as doc:
        rec = pages_mod.find_page(doc, page_id)
        if rec is not None:
            rec["status"] = status
            rec.update(fields)


async def _run_page_item(job: Job, cfg: Config, idx: int, force: bool, kind: str,
                         translator: Translator, loop, strikes: int) -> tuple[int, str]:
    """Run one queued PAGE item on the shared worker.

    Pages ride the same Job as chapters so Stop, the live console, the Activity view
    and the rate-limit auto-resume all work without being reimplemented — but their
    bookkeeping lives in pages.json, and ``idx`` is a page sequence number, not a
    chapter index. Returns ``(strikes, outcome)`` with outcome
    ``"continue" | "break" | "return"``.
    """
    key = _queue_key(idx, kind)
    doc = pages_mod.load_pages(job.pid)
    page = next((p for p in doc.get("pages", []) if p.get("seq") == idx), None)
    if page is None:
        job.queued.discard(key)
        job.current = None
        return strikes, "continue"

    page_id = page.get("id", "")
    # NOT page["status"] — that already reads "queued", because this item was marked
    # when the work was accepted. Restoring it left the page queued forever.
    prior_status = _resting_status(page)
    label = page.get("name") or f"Page {idx}"

    job.abort.clear()
    job.live = {"index": idx, "title": label, "chars": 0, "source": [], "english": "",
                "committed": "", "chunk": [1, 1], "started_at": time.time(),
                "page_id": page_id}
    hooks, flush_live = _build_hooks(job, loop)
    _set_page_status(job.pid, page_id, pages_mod.STATUS_RUNNING)
    job.publish({"type": "start", "index": idx, "title": label, "chars": 0,
                 "kind": kind, "page_id": page_id,
                 "started_at": job.live["started_at"],
                 "model": cfg.anthropic.model, "effort": cfg.anthropic.effort})

    def done(status: str, **extra) -> None:
        job.live = None
        job.current = None
        job.publish({"type": "chapter", "index": idx, "kind": kind,
                     "page_id": page_id, "title": label, "status": status, **extra})

    try:
        fields = await run_in_threadpool(
            _run_page_task, kind, job.pid, page, cfg, translator, hooks)
    except TranslationAborted:
        flush_live()
        _set_page_status(job.pid, page_id, prior_status)
        job.queued.discard(key)
        done(prior_status, aborted=True)
        return strikes, ("break" if job.cancelled else "continue")
    except RateLimitedError as exc:
        flush_live()
        job.live = None
        # Nothing was written, so the page simply goes back to what it was and is
        # re-queued at the head to be retried when the window refreshes.
        _set_page_status(job.pid, page_id, prior_status)
        job.put_back((idx, force, kind))
        job.current = None
        strikes += 1
        resume_at, resets_at = _rate_limit_resume_at(exc, strikes)
        if strikes >= _MAX_STRIKES:
            job.done = True
            job.publish({"type": "paused", "index": idx, "message": str(exc),
                         "resets_at": resets_at, "current": None,
                         "pending": [i for i, _, _ in job.snapshot_pending()],
                         "resumable": job.resumable()})
            return strikes, "return"
        job.waiting = {"resume_at": resume_at, "resets_at": resets_at,
                       "message": str(exc), "since": time.time()}
        job.publish({"type": "waiting", "index": idx, "message": str(exc),
                     "resets_at": resets_at, "resume_at": resume_at})
        await _sleep_until(job, resume_at)
        job.waiting = None
        if job.cancelled or not job.pending:
            return strikes, "break"
        job.publish({"type": "resumed"})
        return strikes, "continue"
    except TaskRefused as exc:
        flush_live()
        _set_page_status(job.pid, page_id, prior_status)
        job.queued.discard(key)
        done(prior_status, refused=True, error=str(exc))
        return 0, "continue"
    except Exception as exc:  # isolation: one bad page never kills the queue
        flush_live()
        _set_page_status(job.pid, page_id, pages_mod.STATUS_FAILED,
                         error=f"{type(exc).__name__}: {exc}")
        job.queued.discard(key)
        done(pages_mod.STATUS_FAILED, error=str(exc),
             explain=errors.as_dict(errors.explain(exc)))
        return 0, "continue"

    flush_live()
    rec = _apply_page_result(job.pid, page_id, fields)
    job.queued.discard(key)
    done(rec.get("status", pages_mod.STATUS_NEEDS_CHECK),
         confidence=rec.get("confidence", ""), notes=rec.get("notes", []),
         chars=rec.get("chars", 0))
    return 0, "continue"


async def _run_worker(job: Job, cfg: Config) -> None:
    loop = asyncio.get_running_loop()
    chapters = get_chapters(job.pid, cfg)
    total = _output_total(job.pid, chapters)  # match the on-disk chapter-NN.md pad width
    by_index = {c.index: c for c in chapters}
    glossary = Glossary.load(cfg.paths.glossary_json)
    state = State.load(cfg.paths.state_file)
    translator = Translator(cfg.anthropic, cfg.translation, canonical_names=glossary.canonical())

    # Drain the queue. The awaits are run_in_threadpool and the rate-limit sleep, so
    # an enqueue arriving mid-flight is always observed on a later iteration (no lost
    # work — start_translation keeps appending to this job while it waits).
    strikes = 0  # consecutive rate-limit hits; any completed chapter resets it
    while not job.cancelled:
        # Between chapters only: Pause lets the chapter in progress finish.
        if job.pending:
            await _wait_while_held(job)
            if job.cancelled:
                break
        item = job.take_next()
        if item is None:
            # Hands-free: the queue ran dry, so look for what the work just done made
            # possible. Anything found goes on this job, and the queue is checked again
            # with no await before the job ends, so nothing queued meanwhile is dropped.
            await _look_now(job.pid)
            if job.pending and not job.cancelled:
                continue
            break
        idx, force, kind = item
        job.current = idx
        job.kind = kind
        job.force = force
        job.item_started_at = time.time()
        # A page item's index is a page sequence number, so it must NOT be looked up
        # in the chapter map below — after a build, page 5 and chapter 5 both exist.
        if kind in PAGE_TASK_KINDS:
            strikes, outcome = await _run_page_item(
                job, cfg, idx, force, kind, translator, loop, strikes)
            if outcome == "return":
                return
            if outcome == "break":
                break
            # A page just read can finish a chapter, or need a double-check.
            await _look_now(job.pid)
            continue
        # Refreshed on EVERY item, not only for repairs. `total` decides the pad width
        # of the file this chapter is written to, and a Refresh button press, a newly
        # added tab or another queued job can re-pad every file on disk while this
        # worker runs. Holding the job-start count meant writing chapter-50.md beside
        # an already-re-padded chapter-050.md: two files for one chapter, the reader
        # seeing the wrong one, and no previous/ snapshot of either.
        # get_chapters is cached and _output_total only globs for offline projects, so
        # this is negligible next to a model call.
        chapters = get_chapters(job.pid, cfg)
        total = _output_total(job.pid, chapters)
        by_index = {c.index: c for c in chapters}
        ch = by_index.get(idx)
        if ch is None:
            job.queued.discard(_queue_key(idx, kind))
            job.current = None
            continue
        # A phone chapter queued to translate is checked again now: a photo that arrived
        # since opened its box again or changed it, and translated now it would be half a
        # chapter, or yesterday's text. The next look queues it again once it's rebuilt.
        if (kind == TASK_TRANSLATE and idx in job.hands_free_chapters
                and not await run_in_threadpool(_still_translatable, job.pid, idx)):
            job.hands_free_chapters.discard(idx)
            job.queued.discard(_queue_key(idx, kind))
            job.current = None
            job.publish({"type": "chapter", "index": idx, "kind": kind,
                         "status": (state.get(idx) or {}).get("status", state_mod.STATUS_PENDING),
                         "title": ch.title, "refused": True,
                         "error": "its photos changed after it was queued, so it waits to "
                                  "be built again"})
            continue
        # Whether this chapter was ALREADY validated on disk before this attempt. Used
        # both to skip non-forced re-runs and to protect a good translation from being
        # clobbered if a forced re-translate is interrupted by a rate limit below.
        already_done = state.is_done(idx, ch.metrics.content_hash)
        # Only a plain translation may be skipped as already-done. A resolve or a
        # pronoun fix is explicitly requested ON an already-translated chapter, so
        # skipping it there would silently do nothing.
        if kind == TASK_TRANSLATE and not force and already_done:
            job.queued.discard(_queue_key(idx, kind))
            job.current = None
            job.publish({"type": "chapter", "index": idx, "kind": kind,
                         "status": "validated",
                         "title": ch.title, "skipped": True})
            continue
        # A fresh live buffer per chapter, so a reconnecting stream replays THIS
        # chapter's text and never the previous one's.
        job.abort.clear()
        job.live = {"index": idx, "title": ch.title, "chars": ch.metrics.char_count,
                    "source": [], "english": "", "committed": "", "chunk": [1, 1],
                    "started_at": time.time()}
        hooks, flush_live = _build_hooks(job, loop)
        job.publish({"type": "start", "index": idx, "title": ch.title,
                     "chars": ch.metrics.char_count, "kind": kind,
                     "started_at": job.live["started_at"],
                     "model": cfg.anthropic.model, "effort": cfg.anthropic.effort})
        try:
            status_val = await run_in_threadpool(
                _run_task, kind, ch, total, translator, glossary, cfg, state, hooks
            )
        except TranslationAborted:
            # A deliberate stop, not a failure. Leave a chapter that already had a good
            # translation on disk marked validated (same reasoning as the rate-limit
            # branch below); only revert one that was genuinely unfinished.
            flush_live()
            # Only a stopped TRANSLATION leaves the chapter unfinished. A stopped repair
            # never touched the saved text, so resetting it to "pending" would throw away
            # a needs-review status and its failure list for no reason.
            if kind == TASK_TRANSLATE and not already_done:
                state.update(idx, status=state_mod.STATUS_PENDING, title=ch.title)
                state = _persist_chapter_state(state, cfg.paths.state_file, idx)
            job.queued.discard(_queue_key(idx, kind))
            job.current = None
            job.live = None
            rec = state.get(idx) or {}
            job.publish({"type": "chapter", "index": idx, "kind": kind,
                         "status": rec.get("status", state_mod.STATUS_PENDING),
                         "title": ch.title, "aborted": True})
            if job.cancelled:
                break
            continue
        except RateLimitedError as exc:
            flush_live()
            job.live = None
            # A rate limit mid-flight must NOT downgrade a chapter that was already
            # validated on disk (e.g. an interrupted force-retranslate): that would
            # revert it to "pending"/"Queued" even though its finished English file
            # is still on disk. Only mark genuinely-unfinished chapters pending so
            # they resume; a done chapter keeps its validated status. A repair likewise
            # left the saved text alone, so it keeps whatever status it already had.
            if kind == TASK_TRANSLATE and not already_done:
                state.update(idx, status=state_mod.STATUS_PENDING, title=ch.title)
                state = _persist_chapter_state(state, cfg.paths.state_file, idx)
            # Put the interrupted chapter back at the head (it stays in job.queued)
            # and ride out the limit HERE — the worker stays alive and resumes by
            # itself when the plan's window refreshes, no browser needed.
            job.put_back((idx, force, kind))
            job.current = None
            strikes += 1
            resume_at, resets_at = _rate_limit_resume_at(exc, strikes)
            if strikes >= _MAX_STRIKES:
                # Something is off (limit hit right back N times in a row) — stop
                # burning retries and hand resumption to the user/client instead.
                remaining = [i for i, _, _ in job.snapshot_pending()]
                job.done = True
                job.publish({"type": "paused", "index": idx, "message": str(exc),
                             "resets_at": resets_at,
                             "current": None, "pending": remaining,
                             "resumable": job.resumable()})
                return
            job.waiting = {"resume_at": resume_at, "resets_at": resets_at,
                           "message": str(exc), "since": time.time()}
            job.publish({"type": "waiting", "index": idx, "message": str(exc),
                         "resets_at": resets_at, "resume_at": resume_at})
            await _sleep_until(job, resume_at)
            job.waiting = None
            if job.cancelled or not job.pending:
                break  # cancelled/cleared during the wait → normal terminal 'done'
            job.publish({"type": "resumed"})
            continue
        except TaskRefused as exc:
            # Nothing was written and nothing broke: keep the chapter's current status
            # and report why, so the user sees "not applied" rather than "failed".
            flush_live()
            job.live = None
            strikes = 0
            job.queued.discard(_queue_key(idx, kind))
            job.current = None
            # The attempt was still billed even though nothing was written, so persist
            # the usage rather than silently dropping it from the novel's totals.
            state = _persist_chapter_state(state, cfg.paths.state_file, idx)
            rec = state.get(idx) or {}
            job.publish({"type": "chapter", "index": idx, "kind": kind,
                         "status": rec.get("status", state_mod.STATUS_NEEDS_REVIEW),
                         "title": ch.title, "refused": True, "error": str(exc),
                         "totals": state.totals()})
            continue
        except Exception as exc:  # isolation: one bad chapter never kills the queue
            flush_live()
            job.live = None
            strikes = 0  # Claude answered (badly) — the rate limit isn't the problem
            state.update(idx, status=state_mod.STATUS_FAILED, title=ch.title,
                         error=f"{type(exc).__name__}: {exc}")
            state = _persist_chapter_state(state, cfg.paths.state_file, idx)
            job.queued.discard(_queue_key(idx, kind))
            job.current = None
            # Carry the same plain-English explanation the HTTP layer produces, so a
            # mid-queue failure opens the identical "what went wrong / how to fix it"
            # dialog instead of dumping a raw exception string into the log.
            job.publish({"type": "chapter", "index": idx, "kind": kind,
                         "status": "failed",
                         "title": ch.title, "error": str(exc),
                         "explain": errors.as_dict(errors.explain(exc))})
            continue
        flush_live()
        job.live = None
        strikes = 0
        state = _persist_chapter_state(state, cfg.paths.state_file, idx)
        rec = state.get(idx) or {}
        job.queued.discard(_queue_key(idx, kind))
        job.current = None
        # Only a full translation that got somewhere teaches how long one takes: a repair
        # or an empty/English tab would skew "done around".
        if (kind == TASK_TRANSLATE and job.item_started_at
                and status_val in state_mod.TRANSLATED_STATUSES):
            activity.record_duration(time.time() - job.item_started_at)
        totals = state.totals()
        job.publish({"type": "chapter", "index": idx, "kind": kind,
                     "status": status_val,
                     "title": ch.title, "cost_usd": totals["cost_usd"],
                     "tokens": rec.get("usage", {}), "totals": totals,
                     "failures": rec.get("failures", [])})

    job.done = True
    job.publish({"type": "done", "totals": State.load(cfg.paths.state_file).totals(),
                 "current": None, "pending": []})


async def _run_worker_guarded(job: Job, cfg: Config) -> None:
    """Run the worker, guaranteeing it always terminates VISIBLY.

    ``_run_worker`` handles errors per item, but a few steps sit outside that try —
    persisting chapter state, applying a page result. An OSError there (on Windows,
    an antivirus holding pages.json for a moment is the realistic one) escaped and
    killed the asyncio task outright. Nothing then published a terminal event, so
    every open SSE stream sat on keep-alives forever still showing "translating"; the
    page stayed "ocr-running"; and because ``job.done`` was never set, the job could
    not be evicted either, so its history leaked for the life of the process.

    Whatever happens, this leaves the job finished, says so on the stream, and hands
    back any pages whose work will now never run.
    """
    try:
        await _run_worker(job, cfg)
    except asyncio.CancelledError:
        raise  # shutdown, not a failure — let it propagate
    except Exception as exc:  # noqa: BLE001 — a worker must never die silently
        explained = errors.explain(exc)
        errors.log_error(explained, where=f"worker/{job.pid}")
        job.publish({"type": "chapter", "index": job.current, "kind": job.kind,
                     "status": "failed", "title": "",
                     "error": str(exc), "explain": errors.as_dict(explained)})
    finally:
        # Capture the in-flight item BEFORE clearing it. When the worker dies partway
        # through a page, that page is the one item NOT in the pending queue — so
        # draining the queue alone released everything except the page that was
        # actually mid-flight, which sat on "ocr-running" forever.
        in_flight = job.current if job.kind in PAGE_TASK_KINDS else None
        job.live = None
        job.current = None
        stranded = {i for i, _f, k in job.drain() if k in PAGE_TASK_KINDS}
        if in_flight is not None:
            stranded.add(in_flight)
        if stranded:
            try:
                _release_queued_pages(job.pid, stranded)
            except Exception:  # noqa: BLE001 — cleanup must not mask the real error
                pass
        job.done = True
        if job.terminal is None:
            # A normal finish and the rate-limit give-up both publish their own
            # terminal event; this only fires when the worker died on the way there.
            job.publish({"type": "done", "totals": None, "current": None, "pending": []})


# ---- the queue on disk: a crash or a restart must not lose what was waiting -----------
_QUEUE_SAVE_EVERY = 3.0
_QUEUE_TELL_AFTER = 20.0      # the icon by the clock needs a moment before it can pop up
_queue = queue_file.QueueFile()


def _live_queue() -> dict:
    """Every chapter in progress or waiting. Pages are left out: they go back to "not read"
    at startup by themselves, and so does what hands-free queued."""
    out = {}
    for job in list(_jobs.values()):
        if job.done or job.cancelled:
            continue
        items = [(r["index"], r["force"], r["kind"]) for r in job.resumable()]
        if (job.current is not None and job.kind not in PAGE_TASK_KINDS
                and not (job.kind == TASK_TRANSLATE and job.current in job.hands_free_chapters)):
            items.insert(0, (job.current, job.force, job.kind))
        if items:
            out[job.pid] = {"name": _novel_name(job), "items": items}
    return out


def _save_queue() -> None:
    try:
        _queue.save(_live_queue())
    except Exception as exc:  # noqa: BLE001 — a full disk must not stop translating
        errors.log_error(errors.explain(exc), where="queue-file")


async def _keep_queue_file() -> None:
    started, told = time.monotonic(), False
    while True:
        await asyncio.sleep(_QUEUE_SAVE_EVERY)
        await run_in_threadpool(_save_queue)
        if not told and time.monotonic() - started > _QUEUE_TELL_AFTER:
            told = True
            n = sum(e["count"] for e in await run_in_threadpool(_left_over))
            if n:
                remote.notify("Unfinished chapters",
                              f"{n} chapter{'' if n == 1 else 's'} still waiting from before "
                              "Night Reader closed. Open Activity to carry on.")


def _left_over() -> list[dict]:
    """What the last run didn't get to, novel by novel, less what turned out finished."""
    out = []
    for pid, entry in list(_queue.left.items()):
        project = pj.get_project(pid)
        if project is None:
            _queue.take(pid)
            continue
        cfg = pj.project_config(load_global_config(), project)
        items = queue_file.unfinished(entry, State.load(cfg.paths.state_file).chapters)
        if not items:
            _queue.take(pid)
            continue
        out.append({"pid": pid, "name": project.get("name") or entry["name"],
                    "count": len(items), "indices": [i for i, _f, _k in items]})
    return out


@app.post("/api/queue/left-over/{pid}/resume")
async def resume_left_over(pid: str) -> dict:
    """Queue again what a crash or a restart cut off."""
    _, cfg = project_cfg(pid)
    if pid not in _queue.left:
        raise HTTPException(404, "Nothing is left over for this novel.")
    # As start_translation does: the document may have changed since.
    await run_in_threadpool(get_chapters, pid, cfg, True)
    if pid in _offline_projects:
        raise HTTPException(409, "This novel's source document can't be reached right now, so "
                            "its chapters can't be translated. Try again when it can.")
    entry = _queue.take(pid)
    if entry is None:
        raise HTTPException(404, "Nothing is left over for this novel.")
    try:
        state = await run_in_threadpool(State.load, cfg.paths.state_file)
        items = [i for i in queue_file.unfinished(entry, state.chapters) if i[2] in TASK_KINDS]
        return _enqueue_task(pid, cfg, items) if items else {"queued": []}
    except Exception:
        _queue.put_back(pid, entry)
        raise


@app.post("/api/queue/left-over/{pid}/dismiss")
def dismiss_left_over(pid: str) -> dict:
    return {"ok": True, "dismissed": _queue.take(pid) is not None}


def _spawn_worker(pid: str, cfg: Config, job: Job) -> None:
    # Bound memory: a long-lived server accrues a Job per run. Drop old finished jobs,
    # keeping the active ones plus the few most recent for a late stream's replay.
    if len(_jobs) > 40:
        finished = [jid for jid, j in _jobs.items() if j.done]
        for jid in finished[:-10]:
            _jobs.pop(jid, None)
    _jobs[job.id] = job
    _active_job_by_project[pid] = job.id
    task = asyncio.create_task(_run_worker_guarded(job, cfg))
    _running_tasks.add(task)  # strong ref so the task isn't garbage-collected

    def _cleanup(t: asyncio.Task) -> None:
        _running_tasks.discard(t)
        if _active_job_by_project.get(pid) == job.id:
            _active_job_by_project.pop(pid, None)

    task.add_done_callback(_cleanup)


def _resolve_items(pid: str, cfg: Config, req: TranslateRequest) -> list[tuple[int, bool, str]]:
    if req.indices:
        return [(i, req.force, TASK_TRANSLATE) for i in req.indices]
    chapters = get_chapters(pid, cfg)
    state = State.load(cfg.paths.state_file)
    korean = [c for c in chapters if classify(c, cfg) == "korean"]
    # A forced run with no explicit indices means "re-translate this whole novel", so the
    # already-done filter must NOT apply — otherwise every validated chapter is skipped
    # and the request appears to succeed while queuing nothing. Already-English and empty
    # tabs are still excluded: forcing those has no meaning.
    if req.force:
        return [(c.index, True, TASK_TRANSLATE) for c in korean]
    return [
        (c.index, False, TASK_TRANSLATE) for c in korean
        if not state.is_done(c.index, c.metrics.content_hash)
    ]


@app.post("/api/projects/{pid}/translate")
async def start_translation(pid: str, req: TranslateRequest) -> dict:
    _, cfg = project_cfg(pid)
    # Re-fetch the live source at the moment a translation is requested, so an edited
    # Google Doc is translated AS EDITED instead of a stale cached/snapshot copy. Without
    # this, get_chapters returns the in-memory _chapter_cache captured when the project
    # was first opened, so fixing the Korean in the doc and re-translating produced the
    # SAME OLD English (the source the model saw never changed, and its content_hash never
    # moved, so the done-guard also kept skipping it). Refreshing here updates the cache
    # AND the on-disk snapshot before BOTH _resolve_items (the done-guard) and the worker
    # read it, so a changed chapter re-translates and an unchanged one still short-circuits.
    # Run off the event loop: the fetch is blocking network I/O. Falls back to the local
    # snapshot + offline flag (below) if the doc genuinely can't be fetched here.
    await run_in_threadpool(get_chapters, pid, cfg, True)
    if pid in _offline_projects:
        raise HTTPException(409, "This novel is in read-only saved mode — its source "
                            "document isn't available on this device, so it can't be "
                            "translated here.")
    items = _resolve_items(pid, cfg, req)
    return _enqueue_task(pid, cfg, items)


def _enqueue_task(pid: str, cfg: Config, items: list[tuple[int, bool, str]], *,
                  ahead: bool = False) -> dict:
    """Queue work on this novel's single worker, starting one if none is running.

    MUST be called from an ``async def`` endpoint: starting a worker schedules an
    asyncio task, and a sync endpoint runs in a threadpool with no running loop.

    Every operation — translate, AI resolve, pronoun fix — comes through here, which is
    why they all appear in Activity and why only one of them can touch a novel's
    state.json at a time. A repair requested while a translation runs simply queues
    behind it rather than racing it.
    """
    existing_id = _active_job_by_project.get(pid)
    if existing_id and existing_id in _jobs and not _jobs[existing_id].done:
        job = _jobs[existing_id]
        added = job.enqueue(items, ahead_of_chapters=ahead)
        if added:
            job.publish({"type": "queued", "added": added})
        return {"job_id": job.id, "queued": added, "already_running": True, **job.queue_state()}

    job = Job(uuid.uuid4().hex, pid)
    added = job.enqueue(items, ahead_of_chapters=ahead)
    _spawn_worker(pid, cfg, job)
    return {"job_id": job.id, "queued": added, **job.queue_state()}


class CancelRequest(BaseModel):
    # Default false preserves the original semantics ("clear the queue, let the running
    # chapter finish"); true also stops the chapter in flight.
    stop_current: bool = False


@app.post("/api/projects/{pid}/translate/cancel")
def cancel_queue(pid: str, req: CancelRequest = CancelRequest()) -> dict:
    """Drop the not-yet-started chapters from the queue.

    With ``stop_current`` the chapter being translated right now is stopped too. That
    can't be done by killing the worker thread, so it sets ``job.abort``, which the
    translator polls between streamed messages and turns into ``TranslationAborted``.
    A stopped chapter is never marked failed and never overwrites good output.
    """
    require_project(pid)
    # Stop also stops what the phone sent from carrying on by itself, until Resume —
    # here or on the phone. Set even with nothing running: Stop means stop.
    _pause_hands_free(pid)
    jid = _active_job_by_project.get(pid)
    if jid and jid in _jobs and not _jobs[jid].done:
        job = _jobs[jid]
        # Pages whose work is about to be dropped have to come off "Queued", or they
        # sit there forever and the default sweep can't see them again.
        dropped_pages = {i for i, _f, k in job.drain() if k in PAGE_TASK_KINDS}
        if dropped_pages:
            _release_queued_pages(pid, dropped_pages)
        stopped = None
        if req.stop_current:
            stopped = job.current
            job.cancelled = True     # ends the drain loop after the current chapter unwinds
            job.abort.set()          # cooperative stop inside the in-flight agent call
            job.queued.clear()
        else:
            job.queued = ({_queue_key(job.current, job.kind)}
                          if job.current is not None else set())
        job.wake.set()  # a worker waiting out a rate limit exits promptly
        return {"ok": True, "current": None if req.stop_current else job.current,
                "pending": [], "stopped": stopped}
    return {"ok": True, "current": None, "pending": [], "stopped": None}


@app.post("/api/projects/{pid}/translate/resume")
def resume_translation(pid: str) -> dict:
    """Wake a worker that is waiting out a rate limit and retry immediately."""
    require_project(pid)
    jid = _active_job_by_project.get(pid)
    if jid and jid in _jobs and not _jobs[jid].done and _jobs[jid].waiting:
        _jobs[jid].wake.set()
        return {"ok": True, "resumed": True, **_jobs[jid].queue_state()}
    return {"ok": True, "resumed": False}


# ---- hands-free: the chapters the phone sends build and translate by themselves -------
#
# Nothing here does anything for a novel with no hands-free box. What to read, what holds
# a chapter and what to say is server/hands_free.py; this is the plumbing. A "look" works
# out what can happen next and queues it on the novel's one worker, so it streams to the
# same console and obeys the same Stop. Anything that changes a hands-free novel nudges a
# look; the worker looks after each page and when its queue runs dry; and a watchdog
# catches a nudge that was missed, so nudges only decide how soon things happen.

_SETTLE_TEXT = 120.0       # after a text edit: a correction arrives as several autosaves
_SETTLE_STATUS = 2.0       # after a status change: Looks good, Skip
_SETTLE_STRUCTURE = 5.0    # after a move, a split, a rename or a delete
_WATCH_SECONDS = 30.0      # the phone is watching a chapter this long after it last asked
_WATCH_RECHECK = 45.0      # a problem left to the badges is pushed once nobody is watching
_WAIT_TOLD_EVERY = 12 * 3600.0   # "waiting for your plan", at most this often per novel
_RESUME_RECENT = 24 * 3600.0     # at startup, only novels with photos this recent carry on
_WATCHDOG_EVERY = 600.0          # a missed nudge is caught within this long

_looks: dict[str, asyncio.Future] = {}
_look_again: set[str] = set()
_settle_timers: dict[str, tuple[float, asyncio.TimerHandle]] = {}
_retry_timers: dict[str, asyncio.TimerHandle] = {}
_watching: dict[str, dict[str, float]] = {}      # pid -> box -> when the phone last asked
_limit_told: dict[str, float] = {}
_gave_up: dict[str, dict] = {}


@dataclass
class _Look:
    cfg: Config
    novel: str
    work: list[tuple[str, str, str, dict]]   # page id, the status planned on, kind, marks
    translate: list[int]
    notices: list[tuple[str, str]]
    recheck: bool


def _live_job(pid: str) -> "Job | None":
    job = _jobs.get(_active_job_by_project.get(pid) or "")
    return job if job is not None and not job.done else None


def _nudge_hands_free(pid: str, settle: float = 0.0, doc: dict | None = None) -> None:
    """Ask for a look at this novel, now or ``settle`` seconds after the last change.

    Safe from any thread, and never blocks: it only schedules. Does nothing when the app
    isn't serving, or when ``doc`` shows the novel has no hands-free box. Never call it
    while holding the manifest lock — a look takes that lock.
    """
    if doc is not None and not hands_free.any_boxes(doc):
        return
    loop = _LOOP
    if loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(_schedule_look, pid, settle)
    except RuntimeError:
        pass  # the loop is closing


def _schedule_look(pid: str, settle: float) -> None:
    """On the loop. A settle delay holds the build back, never the reading: while one
    is pending, looks still queue reads and translations but build nothing. A later
    deadline wins, so a quick status change can't cut short the wait after a text edit."""
    if settle <= 0:
        _start_look(pid)
        return
    loop = asyncio.get_running_loop()
    due = loop.time() + settle
    pending = _settle_timers.get(pid)
    if pending is not None:
        if pending[0] >= due:
            return
        pending[1].cancel()
    _settle_timers[pid] = (due, loop.call_later(settle, _settled, pid))


def _settled(pid: str) -> None:
    _settle_timers.pop(pid, None)
    _start_look(pid)


def _start_look(pid: str) -> None:
    task = asyncio.ensure_future(_look_now(pid))
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)


def _drop_hands_free_timers(pid: str) -> None:
    pending = _settle_timers.pop(pid, None)
    if pending is not None:
        pending[1].cancel()
    retry = _retry_timers.pop(pid, None)
    if retry is not None:
        retry.cancel()
    _gave_up.pop(pid, None)


def _drop_all_hands_free_timers() -> None:
    for pid in list(_settle_timers) + list(_retry_timers):
        _drop_hands_free_timers(pid)


async def _look_now(pid: str) -> tuple[int, int]:
    """One look at this novel: or, if one is already running, wait for it — it looks
    once more, so what changed meanwhile is seen. Returns (pages, chapters) queued."""
    running = _looks.get(pid)
    if running is not None and not running.done():
        _look_again.add(pid)
        try:
            return await asyncio.shield(running)
        except Exception:  # noqa: BLE001 — logged by the look itself
            return 0, 0
    task = asyncio.ensure_future(_look_loop(pid))
    _looks[pid] = task
    task.add_done_callback(lambda t: _looks.pop(pid, None) if _looks.get(pid) is t else None)
    try:
        return await asyncio.shield(task)
    except Exception:  # noqa: BLE001
        return 0, 0


async def _look_loop(pid: str) -> tuple[int, int]:
    pages_queued = chapters_queued = 0
    while True:
        _look_again.discard(pid)
        try:
            more_pages, more_chapters = await _look_once(pid)
        except Exception as exc:  # noqa: BLE001 — one bad look must not stop the next
            errors.log_error(errors.explain(exc), where=f"hands-free/{pid}")
            more_pages = more_chapters = 0
        pages_queued += more_pages
        chapters_queued += more_chapters
        if pid not in _look_again:
            return pages_queued, chapters_queued


async def _look_once(pid: str) -> tuple[int, int]:
    job = _live_job(pid)
    busy: set[int] = set()
    if job is not None:
        if job.current is not None and job.kind == TASK_TRANSLATE:
            busy.add(job.current)
        busy |= {i for i, _f, kind in job.snapshot_pending() if kind == TASK_TRANSLATE}
    now = time.time()
    watched = {box for box, at in (_watching.get(pid) or {}).items()
               if now - at < _WATCH_SECONDS}
    look = await run_in_threadpool(_hands_free_plan, pid, build_allowed=pid not in _settle_timers,
                                   busy=busy, watched=watched)
    if look is None:
        return 0, 0
    # Claimed under the lock, after checking Stop again: the plan took a while, and a
    # page the reader approved meanwhile must not be double-checked back to "to check".
    claimed, stopped = await run_in_threadpool(_claim_hands_free_pages, pid, look.work)
    if stopped:
        return 0, 0
    pages_queued = chapters_queued = 0
    if claimed:
        try:
            result = _enqueue_task(pid, look.cfg, [(seq, True, kind) for seq, kind in claimed],
                                   ahead=True)
        except Exception:
            await run_in_threadpool(_release_queued_pages, pid, {seq for seq, _k in claimed})
            raise
        took = {int(i) for i in result.get("queued") or []}
        missed = {seq for seq, _k in claimed if seq not in took}
        if missed:
            await run_in_threadpool(_release_queued_pages, pid, missed)
        pages_queued = len(took)
        _adopt_job(result, look.novel)
    if look.translate:
        result = _enqueue_task(pid, look.cfg, [(k, False, TASK_TRANSLATE) for k in look.translate])
        added = [int(i) for i in result.get("queued") or []]
        job = _adopt_job(result, look.novel)
        if job is not None:
            job.hands_free_chapters.update(added)
        chapters_queued = len(added)
    for title, body in look.notices:
        remote.notify(title, body)
    if look.recheck:
        _nudge_hands_free(pid, _WATCH_RECHECK)
    if pages_queued or chapters_queued:
        _gave_up.pop(pid, None)
    return pages_queued, chapters_queued


def _adopt_job(result: dict, novel: str) -> "Job | None":
    job = _jobs.get(result.get("job_id") or "")
    if job is not None:
        job.hands_free = True
        job.novel = novel
    return job


def _hands_free_plan(pid: str, *, build_allowed: bool, busy: set[int],
                     watched: set[str]) -> _Look | None:
    """Work out what can happen next for this novel's hands-free chapters. Blocking:
    always run in the thread pool. Builds what is ready (unless a settle delay is
    pending), and records what the phone is about to be told."""
    project = pj.get_project(pid)
    if not project or project.get("source_type") != "images":
        return None
    doc = pages_mod.load_pages(pid)
    if not hands_free.any_boxes(doc) or hands_free.paused(doc):
        return None
    cfg = pj.project_config(load_global_config(), project)
    novel = project.get("name") or "Your novel"
    state = State.load(cfg.paths.state_file)
    has_english = _english_filed(cfg, state)

    def hold(box: dict, pages: list[dict], number: int) -> str | None:
        return hands_free.auto_hold(box, pages, number, has_english=has_english,
                                    translating=busy)

    refused = ""
    if build_allowed and hands_free.worth_building(doc):
        try:
            _run_build(pid, cfg, project, BuildChapters(), hold=hold)
        except HTTPException as exc:
            if exc.status_code == 409:
                refused = str(exc.detail)
        doc = pages_mod.load_pages(pid)
        state = State.load(cfg.paths.state_file)
        has_english = _english_filed(cfg, state)
    # Where every box stands now, with the same holds. A preview writes nothing.
    try:
        preview, _warnings = _plan_build(pid, cfg, copy.deepcopy(doc),
                                         BuildChapters(preview=True), hold=hold)
        waiting = preview.waiting
    except HTTPException as exc:
        waiting = []
        refused = refused or str(exc.detail)

    def image_exists(page: dict) -> bool:
        return pages_mod.resolve_page_file(pid, page["id"], doc) is not None

    work = hands_free.page_work(doc, image_exists=image_exists)
    items = ([(p["id"], pages_mod.STATUS_NEW, TASK_OCR, {}) for p in work.reads]
             + [(p["id"], pages_mod.STATUS_FAILED, TASK_OCR, {"auto_retried": True})
                for p in work.retries]
             + [(p["id"], p.get("status") or "", TASK_OCR_VERIFY, {}) for p in work.verifies])
    chapters = {c.index: c for c in get_chapters(pid, cfg)}
    translate = [k for k in hands_free.to_translate(
        doc, chapters=chapters, is_korean=lambda c: classify(c, cfg) == "korean",
        has_english=has_english, state_of=lambda k: (state.get(k) or {}).get("status"))
        if k not in busy]

    held = hands_free.needs_reader(doc, waiting, image_exists=image_exists, refused=refused)
    fresh = hands_free.untold(doc, held)
    # A problem in a chapter the phone is showing right now is on its badges already.
    # It is pushed if it is still there once nobody is watching.
    later = [h for h in fresh if h.box in watched]
    now = [h for h in fresh if h.box not in watched]
    notices = []
    if now:
        with pages_mod.mutate_pages(pid) as live:
            hands_free.mark_told(live, now)
        notices.append(hands_free.notice_needs_you(novel, now))
    return _Look(cfg=cfg, novel=novel, work=items, translate=translate, notices=notices,
                 recheck=bool(later))


def _claim_hands_free_pages(pid: str, work: list[tuple[str, str, str, dict]]
                            ) -> tuple[list[tuple[int, str]], bool]:
    """Mark the planned pages queued, each only if it still has the status it was
    planned on and is still in a hands-free box. Returns what was claimed, and whether
    Stop was pressed meanwhile."""
    if hands_free.paused(pages_mod.load_pages(pid)):
        return [], True
    if not work:
        return [], False
    claimed: list[tuple[int, str]] = []
    with pages_mod.mutate_pages(pid) as doc:
        if hands_free.paused(doc):
            return [], True
        for page_id, status, kind, marks in work:
            rec = pages_mod.find_page(doc, page_id)
            box = pages_mod.find_box(doc, rec.get("batch")) if rec is not None else None
            if (rec is None or box is None or not pages_mod.is_hands_free(box)
                    or (rec.get("status") or pages_mod.STATUS_NEW) != status):
                continue
            rec["prior_status"] = status
            rec["status"] = pages_mod.STATUS_QUEUED
            rec.update(marks)
            claimed.append((int(rec["seq"]), kind))
    return claimed, False


def _still_translatable(pid: str, k: int) -> bool:
    return hands_free.still_translatable(pages_mod.load_pages(pid), k)


def _hands_free_heard(job: "Job", ev: dict) -> None:
    """What a hands-free job's events mean for the phone. On the loop, from publish."""
    kind = ev.get("type")
    if kind == "chapter":
        idx = ev.get("index")
        if (ev.get("kind") != TASK_TRANSLATE or idx not in job.hands_free_chapters
                or ev.get("aborted") or ev.get("skipped") or ev.get("refused")):
            return
        job.hands_free_chapters.discard(idx)
        if ev.get("status") == "failed":
            remote.notify(*hands_free.notice_failed(job.novel, idx, ev.get("error") or ""))
        else:
            flagged = (len(ev.get("failures") or [])
                       if ev.get("status") == state_mod.STATUS_NEEDS_REVIEW else 0)
            remote.notify(*hands_free.notice_translated(job.novel, idx, ev.get("title") or "",
                                                        flagged))
    elif kind == "waiting":
        now = time.time()
        if job.told_waiting or now - _limit_told.get(job.pid, 0.0) < _WAIT_TOLD_EVERY:
            return
        job.told_waiting = True
        _limit_told[job.pid] = now
        at = ev.get("resume_at")
        remote.notify(*hands_free.notice_waiting(
            job.novel, time.strftime("%H:%M", time.localtime(at)) if at else ""))
    elif kind == "paused":
        retry_at = _schedule_hands_free_retry(job.pid, ev.get("resets_at"))
        remote.notify(*hands_free.notice_gave_up(
            job.novel, time.strftime("%H:%M", time.localtime(retry_at)) if retry_at else ""))


def _schedule_hands_free_retry(pid: str, resets_at: float | None) -> float | None:
    """After the plan's limit made a job give up, try once more when it should have
    reset, or in six hours. On the loop."""
    loop = _LOOP
    if loop is None:
        return None
    now = time.time()
    if resets_at and now < resets_at <= now + 7 * 86400:
        delay = resets_at + _RATE_LIMIT_BUFFER - now
    else:
        delay = 6 * 3600.0
    old = _retry_timers.pop(pid, None)
    if old is not None:
        old.cancel()
    _retry_timers[pid] = loop.call_later(delay, _retry_hands_free, pid)
    _gave_up[pid] = {"retry_at": now + delay}
    return now + delay


def _retry_hands_free(pid: str) -> None:
    _retry_timers.pop(pid, None)
    _start_look(pid)


def _pause_hands_free(pid: str) -> bool:
    """Stop: what the phone sent stops carrying on by itself until Resume. Kept in
    pages.json, so a restart doesn't undo it. Any thread."""
    if not hands_free.any_boxes(pages_mod.load_pages(pid)):
        return False
    with pages_mod.mutate_pages(pid) as doc:
        if not doc.get("hands_free_paused_at"):
            doc["hands_free_paused_at"] = pages_mod.now_iso()
    loop = _LOOP
    if loop is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(_drop_hands_free_timers, pid)
        except RuntimeError:
            pass
    return True


def _unpause_hands_free(pid: str) -> None:
    if not pages_mod.load_pages(pid).get("hands_free_paused_at"):
        return
    with pages_mod.mutate_pages(pid) as doc:
        doc.pop("hands_free_paused_at", None)


@app.post("/api/projects/{pid}/hands-free/resume")
async def resume_hands_free(pid: str) -> dict:
    """Let what the phone sent carry on by itself again: after Stop, or now rather than
    later after the plan's limit made it give up."""
    require_images_project(pid)
    await run_in_threadpool(_unpause_hands_free, pid)
    _drop_hands_free_timers(pid)
    pages_queued, chapters_queued = await _look_now(pid)
    return {"ok": True, "queued_pages": pages_queued, "queued_chapters": chapters_queued}


def _hands_free_novels(recent: float | None = None) -> list[str]:
    """Novels with hands-free work that isn't stopped; with ``recent``, only those whose
    photos changed within that many seconds."""
    out = []
    now = time.time()
    for project in pj.list_projects():
        pid = project.get("id")
        if project.get("source_type") != "images" or not pid:
            continue
        if recent is not None:
            try:
                if now - pages_mod.pages_file(pid).stat().st_mtime > recent:
                    continue
            except OSError:
                continue
        doc = pages_mod.load_pages(pid)
        if hands_free.any_boxes(doc) and not hands_free.paused(doc):
            out.append(pid)
    return out


async def _resume_hands_free() -> None:
    """At startup: carry on with what the phone sent before the app stopped. Only novels
    active in the last day, and never one that was stopped, so a restart never starts
    spending on work nobody is waiting for."""
    try:
        pids = await run_in_threadpool(_hands_free_novels, _RESUME_RECENT)
    except Exception as exc:  # noqa: BLE001
        errors.log_error(errors.explain(exc), where="hands-free/startup")
        return
    for pid in pids:
        pages_queued, chapters_queued = await _look_now(pid)
        if pages_queued or chapters_queued:
            project = pj.get_project(pid) or {}
            remote.notify(*hands_free.notice_back(project.get("name") or "Your novel",
                                                  pages_queued, chapters_queued))


async def _hands_free_watchdog() -> None:
    """Every few minutes, look at hands-free novels with nothing running. A request cut
    off after it saved but before it nudged would otherwise leave a chapter waiting."""
    while True:
        await asyncio.sleep(_WATCHDOG_EVERY)
        try:
            for pid in await run_in_threadpool(_hands_free_novels):
                if _live_job(pid) is None and pid not in _settle_timers:
                    await _look_now(pid)
            cutoff = time.time() - _WATCH_SECONDS
            for pid in list(_watching):
                _watching[pid] = {b: t for b, t in _watching[pid].items() if t > cutoff}
                if not _watching[pid]:
                    _watching.pop(pid, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.log_error(errors.explain(exc), where="hands-free/watchdog")


def _progress_for(project: dict, box: str | None = None) -> dict | None:
    """Where each of one novel's hands-free chapters stands, and with ``box`` each photo
    of that chapter. Blocking."""
    pid = project["id"]
    doc = pages_mod.load_pages(pid)
    if not hands_free.any_boxes(doc):
        return None
    cfg = pj.project_config(load_global_config(), project)
    state = State.load(cfg.paths.state_file)
    has_english = _english_filed(cfg, state)
    job = _live_job(pid)
    translating = ({job.current} if job is not None and job.current is not None
                   and job.kind == TASK_TRANSLATE else set())
    queued = ({i for i, _f, kind in job.snapshot_pending() if kind == TASK_TRANSLATE}
              if job is not None else set())

    def hold(box: dict, pages: list[dict], number: int) -> str | None:
        return hands_free.auto_hold(box, pages, number, has_english=has_english,
                                    translating=translating | queued)

    refused = ""
    try:
        preview, _warnings = _plan_build(pid, cfg, copy.deepcopy(doc),
                                         BuildChapters(preview=True), hold=hold)
        waiting = preview.waiting
    except HTTPException as exc:
        waiting, refused = [], str(exc.detail)

    def image_exists(page: dict) -> bool:
        return pages_mod.resolve_page_file(pid, page["id"], doc) is not None

    held = hands_free.needs_reader(doc, waiting, image_exists=image_exists, refused=refused)
    rows = hands_free.status_rows(
        doc, waiting, held, translating=translating, queued=queued,
        state_of=lambda k: (state.get(k) or {}).get("status"), has_english=has_english)
    out = {"pid": pid, "name": project.get("name") or "", "stopped": hands_free.paused(doc),
           "paused_at": doc.get("hands_free_paused_at") or "", "chapters": rows}
    if box:
        out["photos"] = hands_free.photo_rows(doc, box, looks_on=cfg.phone.quick_look)
    return out


def _progress(only: str | None, box: str | None = None) -> list[dict]:
    projects = [pj.get_project(only)] if only else pj.list_projects()
    out = []
    for project in projects:
        if not project or project.get("source_type") != "images" or project.get("archived"):
            continue
        try:
            row = _progress_for(project, box if only else None)
        except Exception as exc:  # noqa: BLE001 — one unreadable novel hides only itself
            errors.log_error(errors.explain(exc), where=f"hands-free/progress/{project.get('id')}")
            continue
        if row is not None:
            out.append(row)
    return out


@app.get("/api/phone/progress")
async def phone_progress(pid: str = "", box: str = "") -> dict:
    """Where the chapters sent from the phone stand, for every novel or one.

    Asked with ``box`` while the phone shows that chapter, which also holds back the
    push for a problem in it: the phone's badges are already showing it.
    """
    if pid and box:
        _watching.setdefault(pid, {})[box] = time.time()
    novels = await run_in_threadpool(_progress, pid or None, box or None)
    for novel in novels:
        job = _live_job(novel["pid"])
        novel["waiting"] = job.waiting if job is not None else None
        novel["gave_up"] = _gave_up.get(novel["pid"])
    return {"novels": novels}


# The phone's quick looks need the novel's config, and wake hands-free when one lands: a
# photo the look doubts is double-checked even after a confident read.
quick_look.configure(
    config=lambda pid: pj.project_config(load_global_config(), require_project(pid)),
    looked=lambda pid: _nudge_hands_free(pid))


class _TelegramHooks:
    """What the Telegram bot needs from the app (server/telegram_bot.py), which it can't
    import. Called on the bot's own thread."""

    hostname = socket.gethostname()

    @staticmethod
    def novels() -> list[dict]:
        return scans_overview()["novels"]

    @staticmethod
    def nudge(pid: str) -> None:
        _photo_arrived()
        _nudge_hands_free(pid)

    @staticmethod
    def progress(pid: str) -> dict | None:
        rows = _progress(pid)
        return rows[0] if rows else None


telegram_bot.configure(_TelegramHooks())


@app.get("/api/queue")
def queue_overview() -> dict:
    """Live view of every project's translation queue — powers the library dashboard."""
    jobs = []
    for pid, jid in list(_active_job_by_project.items()):
        job = _jobs.get(jid)
        if job is None or job.done:
            continue
        project = pj.get_project(pid) or {}
        jobs.append({"pid": pid, "name": project.get("name", "Novel"), **job.queue_state()})
    return {"jobs": jobs}


# ---- Activity: what is running, how far along, when it should be done ----------------
#
# One snapshot for the sidebar's status line, the Activity page and the icon by the clock,
# so the three can never disagree. The figures that are not about live jobs (settings,
# chapter times, today's tally, memory) live in server/activity.py.

def _novel_name(job: Job) -> str:
    return job.novel or (pj.get_project(job.pid) or {}).get("name") or "Your novel"


def _step_text(live: dict) -> str | None:
    """Where the chapter in progress is: "paragraph 34 of 80 · part 1 of 2", or
    "checking the translation" once the English is in and a second look is being taken."""
    if not live:
        return None
    if live.get("stage") == "checking":
        return "checking the translation"
    if live.get("stage") == "meaning":
        return "comparing it with the Korean"
    parts = []
    source = live.get("source") or []
    if source:
        done = min(_paragraph_count(live.get("english") or ""), len(source))
        parts.append(f"paragraph {done} of {len(source)}" if done else "starting")
    chunk = live.get("chunk") or [1, 1]
    if len(chunk) == 2 and chunk[1] > 1:
        parts.append(f"part {chunk[0]} of {chunk[1]}")
    if live.get("attempt", 1) > 1:
        parts.append(f"try {live['attempt']}")
    return " · ".join(parts) or None


def _job_activity(job: Job, now: float, typical: float | None) -> dict:
    pending = job.snapshot_pending()
    live = job.live or {}
    running = job.current is not None
    kind = job.kind if running else (pending[0][2] if pending else job.kind)
    page_work = kind in PAGE_TASK_KINDS
    elapsed = (now - job.item_started_at) if running and job.item_started_at else None
    chapters_waiting = sum(1 for _i, _f, k in pending if k not in PAGE_TASK_KINDS)
    return {
        "pid": job.pid,
        "name": _novel_name(job),
        "kind": kind,
        "current": job.current,
        "title": live.get("title") if running and not page_work else None,
        "step": _step_text(live) if running and not page_work else None,
        "elapsed": elapsed,
        "pending": [i for i, _f, _k in pending],
        "in_queue": (1 if running else 0) + len(pending),
        "waiting": job.waiting,
        "paused": job.user_paused,
        "hold": job.hold,
        "eta": activity.job_eta(
            now=now, typical=typical, chapters_waiting=chapters_waiting,
            elapsed=None if page_work else elapsed,
            waiting_until=(job.waiting or {}).get("resume_at"),
            held=job.user_paused or job.hold is not None),
    }


def activity_snapshot(*, brief: bool = False) -> dict:
    """Everything the status line, the Activity page and the tray icon show.

    ``brief`` leaves out the failed-chapter list, which only the Activity page lists.
    ``now`` is the server's clock, so a phone with a slow clock still counts minutes right.
    """
    now = time.time()
    typical = activity.typical_seconds()
    settings = activity.load_settings()
    jobs = []
    for jid in list(_active_job_by_project.values()):
        job = _jobs.get(jid)
        if job is not None and not job.done:
            jobs.append(_job_activity(job, now, typical))
    report = activity.library_report(now)
    known = [j["eta"] for j in jobs if j["eta"] is not None]
    out = {
        "now": now,
        "jobs": jobs,
        "queued": sum(j["in_queue"] for j in jobs),
        # Novels translate side by side, so the whole lot is done when the slowest is.
        "eta": max(known) if known else None,
        "typical_seconds": typical,
        "today": report["today"],
        "failed_count": len(report["failed"]),
        "last_failed_at": report["last_failed_at"],
        "memory": activity.memory_state(settings),
        "settings": settings,
    }
    if not brief:
        out["failed"] = report["failed"]
        out["left_over"] = _left_over()
    return out


_NOTICE_EVENTS = ("chapter", "waiting", "resumed", "paused", "done")


def _activity_heard(job: Job, ev: dict) -> None:
    """What a job's events mean for the Activity figures and the notices. On the loop,
    from publish."""
    kind = ev.get("type")
    if kind not in _NOTICE_EVENTS:
        return
    if kind == "chapter":
        activity.invalidate()
    notice = job.notices.heard(
        ev, novel=_novel_name(job), settings=activity.load_settings(),
        hands_free_job=job.hands_free,
        hands_free_chapter=ev.get("index") in job.hands_free_chapters,
        cancelled=job.cancelled)
    if notice:
        remote.notify(*notice)


@app.get("/api/activity")
def activity_route(brief: bool = False) -> dict:
    return activity_snapshot(brief=brief)


class ActivitySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notify_finished: bool | None = None
    notify_failed: bool | None = None
    notify_limit: bool | None = None
    toasts: bool | None = None
    popup_style: str | None = None
    hold_on_low_memory: bool | None = None
    low_memory_mb: int | None = None


@app.put("/api/activity/settings")
async def activity_settings_route(body: ActivitySettings) -> dict:
    change = {k: v for k, v in body.model_dump().items() if v is not None}
    try:
        settings = activity.update_settings(change)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # A job holding for memory looks again now, rather than in up to 15 seconds.
    for jid in list(_active_job_by_project.values()):
        job = _jobs.get(jid)
        if job is not None and not job.done and job.hold is not None:
            job.wake.set()
    return {"settings": settings, "memory": activity.memory_state(settings)}


@app.post("/api/activity/test-popup")
def test_popup_route() -> dict:
    """Show what a notice looks like on this PC, in the chosen style. Nothing goes to
    Telegram or the phone."""
    shown = activity.popup("Test pop-up", "This is how Night Reader will tell you something. "
                                          "Press OK to close it.")
    if not shown:
        raise HTTPException(409, "This copy of the app has no icon by the clock, so it can't pop "
                                 "anything up. The icon appears when Night Reader is started "
                                 "with start.bat or at sign-in on Windows.")
    return {"shown": True}


def _running_job(pid: str) -> Job | None:
    jid = _active_job_by_project.get(pid)
    job = _jobs.get(jid) if jid else None
    return job if job is not None and not job.done else None


# These three are async on purpose: they publish to the job's streams and set its wake
# event, which belong to the event loop and must not be touched from a request thread.
@app.post("/api/projects/{pid}/translate/pause")
async def pause_queue(pid: str) -> dict:
    """Finish the chapter in progress, then wait with the queue kept until Continue.

    Unlike Stop, nothing is dropped. The other novels carry on, so this is also how one
    novel gets Claude's full attention: pause the others.
    """
    require_project(pid)
    job = _running_job(pid)
    if job is None:
        raise HTTPException(409, "Nothing is running for this novel, so there's nothing to pause.")
    if not job.user_paused:
        job.user_paused = True
        job.publish({"type": "pausing"})
    return {"ok": True, **job.queue_state()}


@app.post("/api/projects/{pid}/translate/continue")
async def continue_queue(pid: str) -> dict:
    require_project(pid)
    job = _running_job(pid)
    if job is None:
        return {"ok": True, "continued": False}
    job.user_paused = False
    if job.hold is not None:
        job.wake.set()   # only a job holding in _wait_while_held, never a rate-limit wait
    return {"ok": True, "continued": True, **job.queue_state()}


class QueueNext(BaseModel):
    index: int


@app.post("/api/projects/{pid}/translate/next")
async def queue_next(pid: str, body: QueueNext) -> dict:
    """Make a waiting chapter the next one translated."""
    require_project(pid)
    job = _running_job(pid)
    if job is None or not job.move_to_front(body.index):
        raise HTTPException(404, f"Chapter {body.index} isn't waiting in this novel's queue.")
    job.publish({"type": "reordered", "index": body.index})
    return {"ok": True, **job.queue_state()}


@app.get("/api/projects/{pid}/active-job")
def active_job(pid: str) -> dict:
    """The in-flight translation job for this project, if any — lets the UI reattach
    its live progress stream (and current queue) after a reload or navigating away."""
    require_project(pid)
    jid = _active_job_by_project.get(pid)
    if jid and jid in _jobs and not _jobs[jid].done:
        return {"job_id": jid, **_jobs[jid].queue_state()}
    return {"job_id": None}


@app.get("/api/projects/{pid}/translate/{job_id}/stream")
async def stream_job(pid: str, job_id: str, request: Request) -> StreamingResponse:
    job = _jobs.get(job_id)
    if job is None or job.pid != pid:
        raise HTTPException(404, "job not found")

    async def gen():
        # Register our own queue first so no event slips through between replay and
        # live (subscribe-then-snapshot); every consumer gets its own copy of events.
        q: asyncio.Queue = asyncio.Queue()
        job.subscribers.append(q)
        try:
            # Replay history so a reconnecting consumer (reload / 2nd tab / post→connect
            # gap) catches up; if the job already finished, history ends with terminal.
            for ev in list(job.history):
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev.get("type") in ("done", "paused"):
                    return
            # Deltas are deliberately not in history (they'd evict the real events), so
            # catch a mid-chapter consumer up with one snapshot of the text so far —
            # otherwise a reload during a long chapter lands on an empty console.
            frame = job.live_frame()
            if frame is not None:
                yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
            while True:
                # Wake periodically even with no events so a client that navigated away
                # or closed the tab is detected and its subscriber queue is released —
                # otherwise this coroutine blocks forever and publish() grows it without
                # bound. The comment line doubles as a keep-alive through proxies.
                try:
                    event = await asyncio.wait_for(q.get(), timeout=20)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event.get("type") in ("done", "paused"):
                    break
        finally:
            if q in job.subscribers:
                job.subscribers.remove(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


# ----------------------------------------------------------------------------- static (production)
if DIST_DIR.exists():
    # Serve the built React app when present (the launcher builds it). The frontend
    # uses client-side routing (react-router / BrowserRouter), so an unknown path
    # like /novel/abc must return index.html rather than 404 — otherwise a refresh or
    # a deep link would break. Real built assets (JS/CSS/favicon) are served from disk;
    # everything else falls through to index.html. The API routes above are registered
    # first, so they always take precedence over this catch-all.
    _INDEX_HTML = DIST_DIR / "index.html"
    _DIST_RESOLVED = DIST_DIR.resolve()

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str):  # noqa: D401 - simple static handler
        # Never shadow the API: an unmatched /api/* path should 404, not return HTML.
        if full_path == "api" or full_path.startswith("api/"):
            return Response(status_code=404)
        candidate = DIST_DIR / full_path
        try:
            if full_path and candidate.is_file() and candidate.resolve().is_relative_to(_DIST_RESOLVED):
                return FileResponse(str(candidate))
        except (OSError, ValueError):
            pass
        return FileResponse(str(_INDEX_HTML))
