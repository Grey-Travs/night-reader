# Night Reader

A local app that translates Korean web novels into natural, native-English
web-novel prose using Claude — with consistent character names, automatic quality
checks, and a clean reading view. You keep a **library** of novels: add one from a
Google Doc, from pasted text, or from photos of its pages, and the app translates it
chapter by chapter and saves clean output.

> **Runs on your own Claude subscription** (Max/Pro) via the Claude Agent SDK — no
> API key, no per-word charges. Everything runs locally on your computer; your
> documents never leave your machine except to Claude for translation.

---

## What it does

- **Three ways in.** Paste a Google Docs link (one chapter per tab), paste text or a
  `.txt` file, or add photos, screenshots and scans of the pages. Each novel is
  tracked separately.
- **Reads novels from pictures.** Claude transcribes the Korean out of each page; you
  check each one against its photo, and the app works out where a sentence runs
  across a page break so it doesn't become a false paragraph break. It even flags a
  page that looks like it was never photographed.
- **Photograph a chapter on your phone.** Tap *Capture a chapter* and turn the pages;
  the photos go straight to your computer, which reads, builds and translates the
  chapter by itself. A blurry or cut-off photo is flagged while you can still retake
  it, and the phone is told when the chapter is done. Photos shared from the gallery,
  scanner-app PDFs and a Telegram bot of your own go the same way.
- **Fix one paragraph.** Rewrite or re-translate a single paragraph without touching
  the rest of the chapter. Every version is kept, so you compare and pick.
- **Faithful translation.** Whole-chapter calls preserve voice and honorifics;
  fidelity is the top priority (no omissions, no padding).
- **Name/term consistency.** A per-novel glossary locks character names and terms so
  spellings never drift across chapters. New names are queued for your approval.
- **Remembers the story.** Each chapter is translated knowing the ones before it: what has
  happened, who is who and how they talk. Stiff lines are then smoothed with the Korean
  alongside. Both can be turned off in Settings.
- **Looks for new chapters.** Google Docs are checked every few hours; chapters added to a
  novel you have started are numbered and translated by themselves, or only pointed out.
- **Automatic quality checks.** Every chapter is validated (length, structure,
  dialogue, formatting). Suspect output is flagged "needs review," never silently
  accepted.
- **Mixed documents handled.** If some tabs are already in English, the app detects
  and skips them — it only translates the Korean ones.
- **Resumable.** When your plan's usage limit is reached, translation pauses and
  resumes later; finished chapters are never redone.

---

## How it works

```
React app (browser)  ──►  FastAPI backend  ──►  translation engine
  library / reader          (local server)         │
                                                    ├─ Google Docs API (reads your doc)
                                                    └─ Claude Agent SDK (your subscription)
```

Each novel lives in `projects/<id>/` with its own glossary, progress, and output
files. Shared settings and logins live in `config.toml` / your Claude + Google logins.

---

## Requirements

- **Python 3.11+** and **Node.js 20.19+** (Vite 8 requires it)
- A **Claude Max or Pro subscription**, logged in via Claude Code (this app uses that
  login — it does **not** use a paid API key)
- *Optional:* a **Google account** that owns the novel documents. Only needed to read
  a Google Doc — novels from pasted text or from page photos never touch it, and the
  app no longer asks you to connect Google before you can use it.

---

## Setup

### Windows (easy path)

1. **Install dependencies** — double-click **`setup.bat`** (creates the Python
   environment and installs everything).
2. **Google access** — create a free Google OAuth "Desktop app" credential and save
   it as `client_secret.json` in this folder. See
   [Google setup](#google-setup) below.
3. **Claude** — make sure you're logged into Claude Code (you already are if Claude
   Code works for you).
4. **Run** — double-click **`start.bat`**. Your browser opens to the app.

### macOS / Linux (or manual)

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cd web && npm install && cd ..
# add client_secret.json (see Google setup), then:
.venv/bin/python launch.py
```

### Google setup

1. In the [Google Cloud Console](https://console.cloud.google.com/): create a project
   and **enable the Google Docs API**. (Drive is not needed.)
2. Configure the **OAuth consent screen** (External) and add yourself as a **test user**.
3. **Credentials → Create credentials → OAuth client ID → Desktop app**, then
   **Download JSON** and save it here as `client_secret.json`.
4. The first time you translate, a browser window asks you to grant **read-only**
   access to your Google Docs. (You may see an "unverified app" screen — that's normal
   for a personal app; choose Advanced → continue.)

---

## Using the app

1. **Add a novel** — paste its Google Docs link. The app reads it and lists the chapters.
   *Add a new novel* also takes the synopsis, and sets up the series, numbering, glossary
   and characters from it. The **Today** page lists everything there is to do.
2. **Translate** — click *Translate all remaining*, or translate single chapters.
   Watch progress live as each chapter completes.
3. **Review the glossary** — approve, edit, or reject newly found names so they stay
   consistent everywhere.
4. **Read** — click any chapter to read the English (toggle the Korean source
   side-by-side). Files are saved as Markdown in `projects/<id>/chapters/`.

> **Usage limits:** translation draws on your Claude plan's allowance (no paid
> overflow). When the limit is hit, it pauses; come back later and continue — nothing
> is re-done or re-charged.

### From your phone

1. Install [Tailscale](https://tailscale.com/) on the computer and on the phone, signed
   in to the same account.
2. In the app, **Settings → Use from your phone**: switch it on, then **Show QR code**
   and scan it with the phone. The camera needs the `https` link; the same card shows
   the one command that sets it up.
3. In Chrome on the phone: ⋮ → **Add to Home screen**, then open Night Reader from the
   new icon and tap **Capture a chapter**.

Also in Settings:

- **Use from your phone → notifications:** an [ntfy](https://ntfy.sh/) address with a
  topic only you know, so the phone hears when a chapter is translated or a page needs
  you.
- **This computer:** start with Windows, and stay awake while there is work to do.
  While it runs, Night Reader has an icon by the clock: click it to open the app, or
  right-click for Restart and Quit.
- **Telegram:** a bot of your own, to send pages from a Telegram chat.

---

## Command-line (optional)

The engine also works headlessly without the app:

```bash
.venv/bin/python -m translation_bot run        # translate (single-project mode)
.venv/bin/python -m translation_bot status
```

See [translation_bot/](translation_bot/) for the engine and `config.example.toml` for
all tunables (model, effort, validation thresholds, chunking, honorific rules).

---

## Tech

- **Engine:** Python — Google Docs API extraction, Claude Agent SDK translation,
  glossary, validation, resumable state.
- **Backend:** FastAPI (serves the API and the built interface; streams live progress
  over Server-Sent Events).
- **Frontend:** React + Vite + Tailwind CSS.

## Privacy & cost

Everything runs locally. Your documents are sent only to Claude (for translation) and
read from Google Docs (your own account). There is no server you don't control, unless
you switch one on: notifications go through the ntfy service you choose, and pages sent
to a Telegram bot pass through Telegram's servers and stay there. Cost is
your existing Claude subscription — the app shows a *plan-usage equivalent* figure for
visibility, but you are not billed per translation.

## License

[MIT](LICENSE). Contributions welcome.
