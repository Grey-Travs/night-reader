"""Night Reader's icon by the clock (the notification area), so it is plain whether the
app is open, and it can be closed without hunting through Task Manager for pythonw.exe.

Left-click opens the app in the browser. Right-click: Open, Restart, Quit. Quitting or
restarting while a job is still working asks first, because no job survives a restart.

Hovering says what it is doing ("ch 87 of When That Day Comes · 12 left · done ~21:40"),
and a dot on the icon says how it is going: green working, amber waiting (Claude's
limit, paused, or short of memory), red a chapter failed in the last hour. The notices
the phone and Telegram get also pop up here: by default as a box in the middle of the
screen that stays until OK, or as a notification in the corner, or not at all, as chosen
on the Activity page.

Optional on purpose: on an install from before pystray and Pillow were listed, or on
anything but Windows, the app runs exactly as before, just without the icon.
"""

from __future__ import annotations

import queue
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

ICON = Path(__file__).resolve().parent.parent / "web" / "public" / "icon-192.png"
TITLE = "Night Reader"
REFRESH_S = 5.0
TIP_MAX = 120                   # Windows cuts a tray tooltip at 127 characters
FAILED_RECENT_S = 3600.0
DOTS = {"working": (46, 160, 67), "waiting": (219, 154, 4), "failed": (207, 34, 46)}


def snapshot() -> dict | None:
    """What the app is doing, read in-process like ``jobs_running``. None until uvicorn
    has imported the app."""
    app = sys.modules.get("server.app")
    try:
        return app.activity_snapshot(brief=True) if app else None
    except Exception:  # noqa: BLE001 - a tooltip must never crash the icon
        return None


def _clock(epoch: float) -> str:
    return time.strftime("%H:%M", time.localtime(epoch))


def _doing(job: dict) -> str:
    """What one novel's queue is doing, in a few words."""
    if job.get("waiting"):
        at = job["waiting"].get("resume_at")
        return f"waiting for Claude's limit{f' until {_clock(at)}' if at else ''}"
    if job.get("hold"):
        return {"paused": "paused", "turn": "waiting its turn"}.get(
            job["hold"].get("reason"), "holding: memory is low")
    if job.get("current") is not None:
        noun = "page" if job.get("kind") in ("ocr", "ocr-verify") else "ch"
        return f"{noun} {job['current']}" + (" (pausing after it)" if job.get("paused") else "")
    return "paused" if job.get("paused") else "starting"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _posting(snap: dict) -> tuple[dict | None, int, float | None]:
    """The novel being posted (or first in line), how many wait behind it, and when all of
    them should be up."""
    rows = [r for r in snap.get("posting") or [] if r["state"] in ("running", "queued")]
    if not rows:
        return None, 0, None
    return rows[0], len(rows) - 1, rows[-1].get("eta")


def _posting_line(snap: dict) -> str | None:
    row, behind, eta = _posting(snap)
    if row is None:
        return None
    if row["state"] == "queued":
        return f"Posting {row['name']}: waiting for a meiko tab"
    return (f"Posting {row['name']}: {row['posted']} of {row['total']}"
            + (f", {_plural(behind, 'more novel')}" if behind else "")
            + (f" · done ~{_clock(eta)}" if eta else ""))


MENU_NOVELS = 3                 # novels listed by name in the menu; the rest are counted


def menu_lines(snap: dict | None) -> list[str]:
    """The status at the top of the icon's right-click menu: each novel and its chapter,
    what is left and when it should be done, failed chapters, and today's tally."""
    if not snap:
        return ["Starting…"]
    jobs = snap.get("jobs") or []
    posting = _posting_line(snap)
    lines = [posting] if posting else []
    lines += [f"⚠ Posting {r['name']} {'stopped' if r['state'] == 'failed' else 'went quiet'}"
              f" at {r['posted']} of {r['total']}"
              for r in snap.get("posting") or [] if r["state"] in ("failed", "stalled")]
    for job in jobs[:MENU_NOVELS]:
        waiting = len(job.get("pending") or [])
        lines.append(f"{job.get('name') or 'Novel'}: {_doing(job)}"
                     + (f", {waiting} waiting" if waiting else ""))
    if len(jobs) > MENU_NOVELS:
        lines.append(f"…and {_plural(len(jobs) - MENU_NOVELS, 'more novel')}")
    if jobs:
        left = f"{_plural(snap.get('queued', 0), 'chapter')} left"
        lines.append(left + (f" · done ~{_clock(snap['eta'])}" if snap.get("eta")
                             else " · finish time after this chapter"))
    elif not lines:
        lines.append("Nothing running")
    failed = snap.get("failed_count") or 0
    lines.append(f"⚠ {_plural(failed, 'failed chapter')}: open to retry" if failed
                 else "No failed chapters")
    today = snap.get("today") or {}
    lines.append(f"Today: {today.get('done', 0)} done")
    # A menu item's "&" marks a shortcut key on Windows, which would swallow it from a name.
    return [line.replace("&", "&&") for line in lines]


def tooltip(snap: dict | None) -> str:
    """One line for hovering over the icon."""
    if not snap:
        return TITLE
    jobs = snap.get("jobs") or []
    today = snap.get("today") or {}
    tally = f"today {today.get('done', 0)} done" + (
        f", {today['failed']} failed" if today.get("failed") else "")
    posting = _posting_line(snap)
    if posting:
        # First, and the translating counted after it: Windows cuts the end off.
        text = f"{TITLE}: {posting}" + (
            f" · translating, {snap.get('queued', 0)} left" if jobs else "")
    elif not jobs:
        text = f"{TITLE}: nothing running · {tally}"
    else:
        job = next((j for j in jobs if j.get("current") is not None), jobs[0])
        parts = [f"{_doing(job)} · {job.get('name') or 'Novel'}"]
        others = len(jobs) - 1
        parts.append(f"{snap.get('queued', 0)} left" + (f" in {others + 1} novels" if others else ""))
        if snap.get("eta"):
            parts.append(f"done ~{_clock(snap['eta'])}")
        text = f"{TITLE}: " + " · ".join(parts)
    return text if len(text) <= TIP_MAX else text[: TIP_MAX - 1] + "…"


def dot(snap: dict | None, now: float | None = None) -> str | None:
    """Which dot the icon wears: "failed", "waiting", "working", or None when idle."""
    if not snap:
        return None
    now = time.time() if now is None else now
    last = snap.get("last_failed_at")
    if last:
        try:
            if now - datetime.fromisoformat(last).timestamp() < FAILED_RECENT_S:
                return "failed"
        except (TypeError, ValueError):
            pass
    jobs = snap.get("jobs") or []
    posting = {r["state"] for r in snap.get("posting") or []}
    if "failed" in posting:
        return "failed"
    if "stalled" in posting or ("queued" in posting and "running" not in posting):
        return "waiting"
    if any(j.get("waiting") or j.get("hold") or j.get("paused") for j in jobs):
        return "waiting"
    return "working" if jobs or posting else None


def supported() -> bool:
    return sys.platform == "win32"


def jobs_running() -> int:
    """Jobs still working in this process, and novels being posted, which the browser does
    with this app answering it.

    Read through ``sys.modules`` because uvicorn imports the app itself, by name, after
    the icon is already up; until it has, nothing can be running.
    """
    app = sys.modules.get("server.app")
    try:
        jobs = app.jobs_running() if app else 0
    except Exception:  # noqa: BLE001 - a question for a menu click must never crash it
        return 0
    posting = sys.modules.get("server.posting")
    try:
        return jobs + (sum(r["state"] == "running" for r in posting.activity_rows()) if posting else 0)
    except Exception:  # noqa: BLE001
        return jobs


def ask(question: str) -> bool:
    """A yes/no box. Windows only, like the icon itself."""
    import ctypes

    MB_YESNO, MB_ICONWARNING, MB_SETFOREGROUND, MB_TOPMOST, IDYES = 0x4, 0x30, 0x10000, 0x40000, 6
    flags = MB_YESNO | MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST
    return ctypes.windll.user32.MessageBoxW(None, question, TITLE, flags) == IDYES


POPUP_MAX = 8                   # notices listed in one box; the rest are counted
POPUP_GATHER_S = 1.0            # notices this close together share a box
_WARNING_WORDS = ("failed", "stopped", "waiting")


def _log(message: str) -> None:
    """A line in the launcher's log (logs/launch.log in the background): a pop-up that
    fails must leave a trace, or "it didn't show" can never be looked into."""
    try:
        print(f"  [{time.strftime('%H:%M:%S')}] icon: {message}", flush=True)
    except Exception:  # noqa: BLE001 - no console and no log: nothing more to do
        pass


def show_box(title: str, text: str, *, warning: bool = False, ask: bool = False) -> bool:
    """A box in the middle of the screen, above every other window, that stays until OK.

    Blocks its thread until then, so it is only ever called from ``Popups``' own thread.
    Windows may refuse to hand it the keyboard while you type elsewhere, but it is still
    drawn on top; a game in exclusive full screen can still cover it.

    With ``ask`` it has Yes and No instead of OK. Returns whether Yes was pressed.
    """
    import ctypes

    MB_OK, MB_YESNO, MB_ICONWARNING, MB_ICONINFORMATION = 0x0, 0x4, 0x30, 0x40
    IDYES = 6
    MB_SYSTEMMODAL, MB_SETFOREGROUND, MB_TOPMOST = 0x1000, 0x10000, 0x40000
    flags = ((MB_YESNO if ask else MB_OK) | (MB_ICONWARNING if warning else MB_ICONINFORMATION)
             | MB_SYSTEMMODAL | MB_SETFOREGROUND | MB_TOPMOST)
    return ctypes.windll.user32.MessageBoxW(None, text, title, flags) == IDYES


def combine(items: list[tuple[str, str]]) -> tuple[str, str, bool]:
    """Notices that arrived together, as one box: ``(title, text, warning)``. A warning
    (the icon and sound Windows uses for one) when any of them is bad news."""
    warning = any(word in (title or "").lower() for title, _ in items for word in _WARNING_WORDS)
    if len(items) == 1:
        title, body = items[0]
        return f"{TITLE}: {title}", body or title, warning
    lines = [f"{title}\n{body}" if body else title for title, body in items[:POPUP_MAX]]
    if len(items) > POPUP_MAX:
        lines.append(f"…and {len(items) - POPUP_MAX} more.")
    return f"{TITLE}: {len(items)} notices", "\n\n".join(lines), warning


class Popups:
    """Boxes that wait for OK, one at a time. Notices arriving while one is open wait and
    are shown together in the next, rather than stacking ten boxes deep."""

    def __init__(self, show: Callable[..., object] = show_box, gather: float = POPUP_GATHER_S,
                 open_page: Callable[[str], object] | None = None):
        self._show = show
        self._open = open_page
        self._gather = gather
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def add(self, title: str, body: str, link: str = "") -> None:
        self._queue.put((title, body, link))
        with self._lock:
            if self._thread is None:
                # One thread for good, asleep on the queue between notices. Daemon, so it
                # never keeps the app alive.
                self._thread = threading.Thread(target=self._run, name="tray-popup", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        while True:
            items = [self._queue.get()]
            time.sleep(self._gather)
            while True:
                try:
                    items.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            title, text, warning = combine([(t, b) for t, b, _ in items])
            links = {link for _, _, link in items if link} if self._open else set()
            try:
                if links:
                    # One page when they are all about it; several novels share Posting.
                    page = links.pop() if len(links) == 1 else "/posting"
                    where = "Posting" if page.startswith("/posting") else "it"
                    if self._show(title, f"{text}\n\nOpen {where} now?", warning=warning, ask=True):
                        self._open(page)
                else:
                    self._show(title, text, warning=warning)
            except Exception as exc:  # noqa: BLE001 - one failed box must not end the pop-ups
                _log(f"a pop-up could not be shown: {exc!r}")


def _question(jobs: int, restart: bool) -> str:
    what = "A job is" if jobs == 1 else f"{jobs} jobs are"
    if restart:
        return f"{what} still working. Restarting stops it partway.\n\nRestart anyway?"
    return f"{what} still working. Quitting stops it partway.\n\nQuit anyway?"


class Tray:
    """The icon. ``stop(restart)`` is how it asks the launcher to shut the server down."""

    def __init__(self, url: str, stop: Callable[[bool], None], *,
                 busy: Callable[[], int] = jobs_running,
                 confirm: Callable[[str], bool] = ask,
                 open_url: Callable[[str], object] = webbrowser.open) -> None:
        self.url = url
        self._stop = stop
        self._busy = busy
        self._confirm = confirm
        self._open_url = open_url
        self._icon = None
        self._images: dict[str | None, object] = {}
        self._shown: tuple[str, str | None] | None = None
        self._lines: list[str] = menu_lines(None)
        self._quit = threading.Event()
        self._popups = Popups(
            open_page=lambda page: self._open_url(self.url.rstrip("/") + page))

    def open(self, *_) -> None:
        self._open_url(self.url)

    def open_activity(self, *_) -> None:
        """A status line was clicked: open the page with the detail, and Retry."""
        self._open_url(self.url.rstrip("/") + "/activity")

    def menu_items(self):
        """The menu, from the latest status. pystray calls this whenever ``update_menu``
        says the status changed."""
        import pystray

        # The actions first and the status under them, the way the user laid it out.
        yield pystray.MenuItem("Open Night Reader", self.open, default=True)
        yield pystray.Menu.SEPARATOR
        yield pystray.MenuItem("Restart", self.restart)
        yield pystray.MenuItem("Quit Night Reader", self.quit)
        yield pystray.Menu.SEPARATOR
        for line in self._lines:
            yield pystray.MenuItem(line, self.open_activity)

    def quit(self, *_) -> None:
        self._leave(restart=False)

    def restart(self, *_) -> None:
        self._leave(restart=True)

    def _leave(self, *, restart: bool) -> None:
        jobs = self._busy()
        if jobs and not self._confirm(_question(jobs, restart)):
            return
        self._stop(restart)

    def start(self) -> bool:
        """Put the icon up on a thread of its own. False when it can't be shown here."""
        if not supported():
            return False
        try:
            import pystray
            from PIL import Image
        except ImportError:
            return False
        image = Image.open(ICON) if ICON.is_file() else Image.new("RGB", (64, 64), (60, 52, 140))
        self._images = {None: image}
        for name, colour in DOTS.items():
            self._images[name] = _with_dot(image, colour)
        # Built from a function, so the status lines at the top can change; on Windows the
        # menu is made ahead of time, so ``refresh`` calls update_menu when they do.
        menu = pystray.Menu(self.menu_items)
        self._icon = pystray.Icon("NightReader", image, TITLE, menu)
        # pystray makes its window on the thread that runs it, and that thread pumps the
        # window's messages, so the whole icon lives there. Daemon, so it can never be
        # what keeps the process alive.
        threading.Thread(target=self._icon.run, name="tray", daemon=True).start()
        threading.Thread(target=self._watch, name="tray-status", daemon=True).start()
        try:
            from server import activity, remote
            remote.add_sink(self.toast)
            activity.set_popup(self.pop_up)
        except Exception:  # noqa: BLE001 - pop-ups are a nicety; the icon still works
            pass
        return True

    def refresh(self, snap: dict | None) -> None:
        """Bring the tooltip and the dot up to date, touching the icon only on a change."""
        if self._icon is None:
            return
        lines = menu_lines(snap)
        if lines != self._lines:
            self._lines = lines
            try:
                self._icon.update_menu()
            except Exception:  # noqa: BLE001 - not up yet, or already gone
                self._lines = []
        shown = (tooltip(snap), dot(snap))
        if shown == self._shown:
            return
        self._shown = shown
        try:
            self._icon.title = shown[0]
            self._icon.icon = self._images.get(shown[1]) or self._images.get(None)
        except Exception:  # noqa: BLE001 - not up yet, or already gone
            self._shown = None

    def _watch(self) -> None:
        while not self._quit.wait(REFRESH_S):
            self.refresh(snapshot())

    def toast(self, title: str, body: str, link: str = "") -> None:
        """A notice from remote.notify, on any thread: popped up unless that is off."""
        try:
            from server import activity
            if not activity.load_settings().get("toasts", True):
                return
        except Exception:  # noqa: BLE001
            return
        self.pop_up(title, body, link)

    def pop_up(self, title: str, body: str, link: str = "") -> None:
        """Show a notice in the chosen style: a box that waits for OK, or a notification
        in the corner. Never blocks the caller."""
        try:
            from server import activity
            style = activity.load_settings().get("popup_style", "box")
        except Exception:  # noqa: BLE001
            style = "box"
        try:
            if style == "box":
                self._popups.add(title, body, link)
            elif self._icon is not None:
                # Windows takes this and says nothing when Focus Assist then hides it.
                # It refuses a title over 63 characters, and the text over 255.
                self._icon.notify(_clip(body or title, 255), _clip(title, 63))
        except Exception as exc:  # noqa: BLE001 - a missed pop-up is not worth an error dialog
            _log(f"a {style} pop-up could not be shown: {exc!r}")

    def stop(self) -> None:
        """Take the icon down, or Windows leaves a dead one by the clock until hovered."""
        self._quit.set()
        try:
            from server import activity, remote
            remote.remove_sink(self.toast)
            activity.set_popup(None)
        except Exception:  # noqa: BLE001
            pass
        if self._icon is None:
            return
        try:
            self._icon.stop()
        except Exception:  # noqa: BLE001 - stopped before it had finished starting
            pass


def _with_dot(image, colour: tuple[int, int, int]):
    """The icon with a coloured dot in its lower right corner, ringed in white so it
    reads on a dark taskbar and a light one."""
    from PIL import ImageDraw

    out = image.convert("RGBA").copy()
    size = min(out.size)
    radius = size * 0.22
    cx = cy = size - radius - size * 0.04
    draw = ImageDraw.Draw(out)
    ring = radius + size * 0.05
    draw.ellipse((cx - ring, cy - ring, cx + ring, cy + ring), fill=(255, 255, 255, 255))
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(*colour, 255))
    return out
