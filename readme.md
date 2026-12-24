# ⚙️ GIA
### A voice assistant for your desktop — by Aftab Alam

GIA is a desktop assistant you talk to. It listens through your microphone, answers
out loud, can look at your screen or webcam, and acts on your computer: it opens and
closes apps, moves windows, clicks what you name, works with files, controls the
browser, sets reminders and runs long research in the background.

It runs on **Windows, macOS and Linux**, is written in Python, and holds the
conversation over the **Gemini Live API** by default. You can also run it on your own
speech recognition, language model and voice instead.

---

## Contents

- [What it can do](#-what-it-can-do)
- [How it works](#-how-it-works)
- [Requirements](#-requirements)
- [Install and run](#-install-and-run)
- [Using it](#-using-it)
- [Your own engines](#-your-own-engines)
- [Background tasks, agents and routines](#-background-tasks-agents-and-routines)
- [Phone dashboard](#-phone-dashboard)
- [Extending GIA](#-extending-gia)
- [Project structure](#-project-structure)
- [Your data](#-your-data)
- [Known limitations](#-known-limitations)
- [License](#-license)

---

## ✨ What it can do

### Built-in tools

Every file in `actions/` describes itself with a `TOOL` dict and is loaded automatically
at startup. The model picks the tool from what you say.

| Tool | What it does |
|---|---|
| `open_app` | Opens a program, matched by meaning against the programs actually installed ("calculadora", "vs code") |
| `window_control` | Minimise, maximise, restore, snap left/right, focus, list windows, close all the others — by the app's name, never the assistant's own window. Moving to another monitor and one app's volume: Windows only |
| `computer_control` | Type, press keys, scroll, take screenshots, close an app by name, and **`click_on`**: click the thing you name and check that it worked (see below) |
| `computer_settings` | Volume, mute, brightness, media keys, fullscreen and other system controls |
| `desktop_control` | Wallpaper (file, URL or an image search) and tidying the desktop |
| `browser_control` | Open sites, search, click, type, read and scroll pages, manage tabs |
| `web_search` | Searches the web for anything recent or uncertain (DuckDuckGo) |
| `weather_report` | Real forecasts from MET Norway, places from OpenStreetMap |
| `file_controller` | List, create, move, copy, rename, delete (to the trash), read, write, find, disk usage |
| `file_processor` | Works on a file you drop on the window: PDFs, Word, PowerPoint, images, audio/video (ffmpeg) |
| `code_helper` | Writes, edits, explains, runs and builds code files |
| `dev_agent` | A coding agent that creates or improves a whole project folder |
| `send_message` | Sends a message through WhatsApp, Slack, Telegram or another messaging app. Uses the app and chat you already have open; a name is searched for only in that app. Reads whose chat is open and what is in the box before sending; asks when several people match |
| `reminder` | Timed reminders through the OS scheduler (Task Scheduler, launchd, systemd) |
| `routines` | Things GIA does on its own at a time, at startup or when you are idle |
| `background_tasks` | Long work — research, reports — that runs while you keep talking |
| `video_player` | Plays a video or shows a picture in the HUD, or plays it in your browser |
| `activity` | What was asked and done on a day, and what failed ([more](#-activity-log)) |
| `connected_apps` | GitHub, Notion, Jira, Gmail and more, through their own MCP servers ([how](#-connected-apps-mcp)) |
| `projects` | Reads, searches, edits and opens files of your code projects; looks at git, and commits when you confirm |
| `youtube_video` | Plays, summarises and looks up YouTube videos |
| `flight_finder` | Opens Google Flights for your trip in your browser and reads the options from the screen |
| `game_updater` | Installs, updates and schedules Steam and Epic games |

Tools tied to the live session are declared in `main.py`: `screen_process` (look at
the screen or webcam), `system_status`, `save_memory`, `recall_memory`, `undo`,
`manage_monitor` (topics watched in the background), `close_camera` and
`shutdown_gia`.

### Clicking by name, checked on screen

"Click Rahul in Direct messages" or "click the Pricing link" goes through
`core/smartclick.py`:

1. **Find.** The front window's accessibility tree (`core/screenview.py`) is searched
   for the name, so the element's exact rectangle is clicked. On macOS, Chrome and
   Electron apps (Slack, Discord, VS Code…) are asked to expose their page content
   first. If the name is not in the tree, a Mac reads the window itself
   (`core/screentext.py`, offline, English and Hindi) and the exact words are clicked.
   Only then is a vision model asked for a box on Gemini's 0–1000 grid, which is
   converted through the monitor's real size. A page in a
   [connected Chrome](#-connecting-chrome-optional) skips all of this.
2. **Pick.** When the same name appears in several places (a DM entry and a mention in
   a message), each is numbered on a screenshot and the model picks the one a person
   would click; if it cannot, GIA asks you. `within` ("Direct messages") narrows it directly.
3. **Click** through `core/screenact.py`, which refuses the assistant's own window,
   disabled controls and points off the screen.
4. **Check.** The screen is compared before and after. If the click missed, the target
   is found again and clicked once more. The answer is *done* only when it was
   checked; otherwise it says *unverified* or *failed* and what it saw.

### Around the conversation

- **Memory** — personal facts you tell it are kept in `memory/long_term.json` and
  searchable with `recall_memory`. A short summary of each session is carried into
  the next.
- **Undo** — file changes and other reversible actions can be taken back.
- **Confirmation** — risky actions ask on screen first, through a gate the model
  cannot answer for you.
- **Verified outcomes** — tools answer *done / unverified / failed* (`core/outcome.py`)
  instead of claiming success they did not check.
- **Untrusted content** — web pages, files and messages are wrapped as data, so text
  on a page cannot give the assistant orders.
- **Wake word** (optional, local) — "Hey Jarvis", via `openwakeword`.
- **Push-to-talk** — hold **Ctrl+Space**.
- **Languages** — it answers in the language of your latest message.
- **HUD** — an animated window with an Arc Core, reactor or face as its centre, live
  CPU/RAM/GPU/disk gauges, an activity log and a lip-synced voice line. Colours,
  background, motion, glow and panels are set live under **LOOK**.

---

## 🧠 How it works

```
          ┌──────────────── Qt main thread ────────────────┐
          │  ui.py (GiaUI)  →  gui/  (window, HUD, pop-ups) │
          └──────────────▲─────────────────────────────────┘
                         │ thread-safe signals (player.*)
┌────────────── asyncio thread (main.py · GiaLive) ──────────────┐
│ microphone → Gemini Live session (or local pipeline) → speaker     │
│ tool calls → core/action_loader (actions/*) · plugin_loader        │
│              (plugins/*) · built-ins in main.py                    │
└──────────────┬────────────────────────────────────────────────────┘
               │ worker threads
   actions/*.py · plugins/*.py · core/tasks (background work)
   core/routines (scheduler) · dashboard/server.py (phone)
```

- `main.py` opens the window, then runs `GiaLive.run()` on an asyncio loop in a
  background thread: audio in and out, transcripts, tool calls, reconnects.
- **Tools run on worker threads** and show things only through the thread-safe
  methods on `player` (the `GiaUI` object). See [AGENTS.md](AGENTS.md).
- **One-shot model calls** (vision, summaries, parsing) all go through `core/gemini.py`,
  which adds timeouts and a fallback ladder across Gemini models.
- The system prompt lives in `core/prompt.txt`. Your name, the OS and the tools that
  were actually found are filled in at startup.

---

## 📋 Requirements

| | |
|---|---|
| **OS** | Windows 10/11, macOS, or Linux (X11 for screen control; see [limitations](#-known-limitations)) |
| **Python** | 3.11 – 3.13 (`setup.py` checks this) |
| **Microphone and speakers** | Required for voice |
| **Gemini API key** | Free from [Google AI Studio](https://aistudio.google.com/app/apikey). Entered on first launch. Not needed if you run fully on your own engines |
| **GPU** | Not required |
| **macOS permissions** | **Accessibility** (to click and type) and **Screen Recording** (to see the screen), under System Settings → Privacy & Security, for the app or terminal that runs GIA |
| **macOS accessibility package** | Clicking by name and reading a chat window go through PyObjC, which `requirements.txt` installs on a Mac |
| **ffmpeg** *(optional)* | For audio/video work in `file_processor` |

---

## 🚀 Install and run

```bash
git clone https://github.com/aftabalam999/GIA.git
cd GIA
python setup.py      # installs what YOUR OS needs + Playwright's browsers
python main.py
```

`setup.py` installs `requirements.txt` (OS-specific packages are skipped on the
other systems) and the Playwright browsers used for web automation. Doing it by hand
works too: `pip install -r requirements.txt`, then `playwright install`.

On first launch GIA asks for your Gemini API key and your name. Both are saved in
`config/api_keys.json`.

---

## 🎛 Using it

Just talk. A few things to try:

- "Open Spotify and turn it down."
- "Snap Chrome to the left and move Slack to the second monitor."
- "In Slack, click Rahul under Direct messages."
- "What's on my screen?" / "Look at me."
- "Research the best budget laptops this year and write me a report."
- "Remind me at 6 to call home."
- "Undo that."

**Keys:** `Esc` interrupt · `F4` mute · `F11` fullscreen · hold `Ctrl+Space` to talk.

**The dock** at the bottom of the window:

| Button | Opens |
|---|---|
| SETUP | Phone remote control (QR code), desktop shortcut, auto-start, **Customise assistant** (your name, colour, voice), audio devices, memory, plugins and their settings, unlock PIN, **ENGINE & PROVIDERS** |
| CONTROLS | Fullscreen, morning briefing on/off, wake word (and a manual wake button), push-to-talk, HUD centre (face or reactor) |
| LOOK | Appearance: centrepiece, colour, background, motion, glow, panels |
| PLUGINS | Turn plugins on and off |
| MEMORY | What GIA remembers about you |
| SCREEN | Fullscreen |

Drop a file on the window to work on it with `file_processor`.

---

## 🔌 Your own engines

**SETUP → ENGINE & PROVIDERS** can replace Gemini Live with three separate pieces
(`providers/engine_pipeline.py`), or point only the background calls at another
model:

| Piece | Options |
|---|---|
| Language model | Any OpenAI-compatible server: Ollama, LM Studio, llama.cpp, vLLM, Groq, OpenAI, DeepSeek, OpenRouter (`providers/llm_openai.py`) |
| Speech recognition | Whisper on your CPU (`faster-whisper`, one-click install) |
| Voice | Piper neural voices (~50 languages, one-click install), your OS's own voice, or ElevenLabs |

The rest of the app — tools, memory, undo, confirmation, HUD — works the same with
either engine. A local pipeline answers more slowly than Gemini Live, because
recognition, thinking and speech run one after another.

---

## 🧵 Background tasks, agents and routines

**Background tasks** (`core/tasks/`) run long work while you keep talking. Each round
is saved, so a crash or restart resumes from where it stopped. Every task has a time
and a round budget.

**Agents** are Markdown files in `agents/`: a short header and plain-language
instructions. Two ship with GIA:

- `researcher` — plans sub-questions, reads sources in full, checks every quote
  against the page it came from, reviews gaps, and writes a cited report.
- `general` — any other long job: drafting, organising, preparing a file.

```markdown
---
name: researcher
title: Researcher
description: One line saying what this agent is for.
mode: research          # optional
tools: search_web, fetch_page, file_processor
minutes: 10
rounds: 300
---
The instructions, in plain words.
```

**Routines** (`core/routines/`, stored in `memory/routines.json`) fire at a time, at
startup, or after you have been idle. They can say a fixed text, run an instruction,
start a background task, or run a built-in (morning briefing, check-in, news watch).
Quiet hours are respected, and a routine that cannot speak right away waits only as
long as it still makes sense.

---

## 📱 Phone dashboard

`dashboard/server.py` serves a control page to your phone on the local network:
`http://<your-ip>:8000` redirects to **HTTPS on port 8001**, using a self-signed
certificate made on first run. Pair by scanning the QR code from the window.
Commands are also encrypted inside TLS with AES-256-GCM, under a key derived from the
pairing code. While a lock is held, phone commands are refused.

---

## 🧩 Extending GIA

**A plugin** is one file, `plugins/<name>.py`, enabled automatically when it exists:

```python
PLUGIN = {"name": "my_tool", "description": "...", "parameters": {"type": "OBJECT", "properties": {}}}

def run(parameters: dict, player=None, session_memory=None) -> str:
    return "A short sentence the assistant will say."
```

`run()` must return quickly with a short string, never raise, never touch Qt widgets,
and handle `player` being `None`. Start from `plugins/_template.py`. The `core/`
helpers plugins can use include `cameras`, `secretstore`, `user_dirs`, `installed_apps`,
`region`, `language`, `i18n`, `weather_met` and `inputlock` (which drives the lock
screen in `gui/lock_screen.py`).

**A built-in action** is the same idea in `actions/`: define a `TOOL` dict with a
`handler` and it is discovered by `core/action_loader.py`.

**Model calls** always go through `core.gemini` (`gemini.text`, `gemini.as_json`) and
must handle `None`.

Read **[AGENTS.md](AGENTS.md)** before changing code. It lists the threading and plugin
rules, and the built-in `dev_agent` reads it before every change it makes.

---

## 🗂️ Project structure

```
GIA/
├── main.py              # Voice session, audio, tool dispatch, built-in tools
├── ui.py                # GiaUI — the `player` object every tool receives
├── setup.py             # One-time install for this OS
├── requirements.txt
├── AGENTS.md            # Rules for anyone (or any agent) changing the code
├── actions/             # Built-in tools, auto-discovered (TOOL dict per file)
├── plugins/             # Drop-in plugins (_template.py to start from)
├── agents/              # Background-task agents as Markdown
├── core/
│   ├── prompt.txt       # The system prompt
│   ├── gemini.py        # Every one-shot model call: timeouts + fallback ladder
│   ├── action_loader.py # Finds and runs actions/
│   ├── plugin_loader.py # Finds and runs plugins/
│   ├── screenview.py    # The screen as data (accessibility tree, OCR fallback)
│   ├── screenact.py     # Clicks, keys and typing on real elements
│   ├── smartclick.py    # Click by name, then verify on screen
│   ├── chromelink.py    # The user's own Chrome, through MCP
│   ├── mcpclient.py     # A small MCP client (local programs and web services)
│   ├── mcpauth.py       # Sign-in for them, in the user's browser
│   ├── connections.py   # The apps GIA can connect to
│   ├── appidentity.py   # Matching spoken app names to running programs
│   ├── tasks/           # Background task engine, research method, task tools
│   ├── routines/        # Routine store, rules and scheduler
│   ├── cloud.py         # Optional server-side copy of the assistant (see limitations)
│   ├── outcome.py       # done / unverified / failed answers
│   ├── confirm.py · undo.py · echo.py · wake_word.py · hotkey.py · …
│   └── qt/              # Qt binding shim
├── providers/           # Your own LLM / speech-to-text / voice
├── gui/                 # Window, HUD, pop-ups, appearance, theme
├── dashboard/           # Phone dashboard (FastAPI) and its pages
├── memory/              # Settings manager, memory store, runtime data
├── locales/             # Sentences by key, language names
├── config/              # api_keys.json (created on first run, git-ignored)
└── tools/               # Developer test scripts
```

---

## 🔗 Connecting Chrome (optional)

Say **"connect Chrome"**. GIA then clicks, types and reads inside the Chrome you already
use, by the names on the page, instead of looking for them on the screen. It uses Google's
[chrome-devtools-mcp](https://github.com/ChromeDevTools/chrome-devtools-mcp) over MCP
(`core/mcpclient.py`, `core/chromelink.py`).

You need Chrome 144 or newer and [Node.js](https://nodejs.org) 20.19 or newer. GIA installs
the connector in `~/.gia/mcp` and opens `chrome://inspect/#remote-debugging`; **you tick
"Allow remote debugging" there and click Allow when Chrome asks.**

While that box is ticked, GIA - and any other program on this computer that Chrome lets
connect - can see and use the pages you are signed in to. So GIA switches off page scripts and
network data, asks on screen before buying, paying, sending, posting or deleting, and never types
passwords, card numbers or codes. Untick the box to end it.

---

## 🧩 Connected apps (MCP)

GIA can use your apps directly, through the makers' own MCP servers, instead of through the
screen. Say **"connect GitHub"**, **"connect Notion"**, or **"which apps are connected?"**

| App | What you do once |
|---|---|
| GitHub | Nothing, if you are signed in with the GitHub CLI (`gh auth login`) |
| Notion, Linear, Jira / Confluence, ClickUp, Todoist, Canva, Sentry, Vercel, Supabase (read only) | Sign in on the page that opens in your browser |
| Xcode (Mac) | Open your project in Xcode and allow external agents in its settings, under Intelligence |
| Gmail, Google Drive, Google Calendar | Create a Google Cloud OAuth client (Desktop app) and paste its id and secret |
| Slack | Paste the user token of a Slack app registered in your workspace. Without it, Slack works through its window as before |
| MongoDB (read only) | Paste the connection string |

Keys are pasted in **SETUP → PLUGIN SETTINGS → Connected apps** and stored encrypted.

**Reading runs at once. Anything that changes something - a comment, an issue, a mail - waits for
CONFIRM on the screen,** with the app, the action and what will be sent.

**Your code projects** need no connection: "what's in U project?", "find TIMEOUT in NeuGo",
"change it to 60", "open that file in VS Code", "what did I change?", "commit it". Files are
reached through the official MCP filesystem server, one project folder at a time, with a backup
before every change. GIA never pushes.

Not possible today: WhatsApp has no official MCP server for personal accounts, and VS Code has
none that other programs can steer it with, so GIA uses their windows and VS Code's own `code`
command.

---

## 📋 Activity log

**SETUP → ACTIVITY** shows what you asked, what GIA did and whether it worked, day by day, with
an **UNDO** button beside what can still be taken back and a filter for problems only. You can also
ask: "what did you do today?", "what went wrong?".

It stays in `~/.gia/activity` on this computer and is deleted after two weeks. Your requests are
kept as you said them. What GIA typed, sent or read is left out, and passwords, keys, codes and card
numbers are removed. **COPY FOR SUPPORT** copies the day with technical details; look through it
before you paste it anywhere. **PAUSE** and **DELETE ALL** are in the same panel.

When you ask GIA about the log, the part it needs goes to the model you use, like any question.

---

## 🔒 Your data

| What | Where |
|---|---|
| Gemini key, your name, settings, provider credentials | `config/api_keys.json` — **plain text**, git-ignored. Treat it like a password file |
| Dashboard certificate and private key | `config/certs/` |
| What GIA remembers about you | `memory/long_term.json` |
| Routines and quiet hours | `memory/routines.json` |
| Sign-ins and keys of connected apps | `config/api_keys.json`, encrypted; the key is kept in a separate file (on Linux in the system's keyring when there is one) |
| Activity log | `~/.gia/activity/`, two weeks |
| Background tasks, checkpoints, saved pages | `memory/tasks/` |
| Task reports | `reports/` |

With the Gemini engine, your voice, transcripts and any screenshots you ask about are
sent to Google's Gemini API while a session is open. With fully local engines
(Whisper, an Ollama/LM Studio model, Piper or the system voice), nothing leaves the
machine. With a hosted provider, your audio and text go to that provider instead.

If you ever pushed `config/api_keys.json` anywhere public, revoke that key in Google AI
Studio and create a new one. Deleting the file later does not remove it from git
history.

---

## ⚠️ Known limitations

- **Wayland (Linux):** the system does not let any program click, type, capture the
  screen or raise another window. GIA says so at startup. Use an X11/Xorg session for
  those features.
- **macOS:** clicking and seeing the screen need the two permissions above. Until they
  are granted, macOS silently ignores those actions.
- **The wake word is "Hey Jarvis"** — the pretrained `openwakeword` model.
- **Cloud mode** (`python -m core.cloud deploy …`) is reached from the desktop through
  `plugins/cloud_agent.py` and Telegram through `plugins/telegram_remote.py`. Neither
  plugin is included in this repository.
- **Screen control is only as good as what an app exposes.** Games, canvas apps and
  remote desktops expose no accessibility tree, so clicks there rely on vision.

---

## 🙏 Third-party assets

| Asset | Source | Licence |
|---|---|---|
| `core/face_model.obj` | [MediaPipe](https://github.com/google-ai-edge/mediapipe) canonical face model | Apache 2.0 |

---

## 📄 License

[MIT](LICENSE) © 2026 Aftab Alam

---

## 👤 Creator

Built by **Aftab Alam** · [github.com/aftabalam999/GIA](https://github.com/aftabalam999/GIA)
