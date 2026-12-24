"""core/activity.py - what the user asked, what GIA did, and whether it worked.

One line of JSON per event, one file per day, in ~/.gia/activity on this computer
only. Nothing sends it anywhere: the panel shows it, and the `activity` tool gives
a part of it to the assistant when the user asks what happened.

WHAT IS LEFT OUT, ON PURPOSE
    The words of a message, the text that was typed, what was read from a file, a
    page or an app. A log that is good for finding a fault needs to say that a
    message went to Rahul in Slack and that the click missed; it does not need the
    message. What the USER said is kept as they said it - and "tell Rahul I am late"
    has the message in it; the panel says so. Passwords, keys, codes and card numbers are removed wherever they
    turn up, also from what the user said.

Never raises: a full disk must not stop the assistant.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

FOLDER = Path.home() / ".gia" / "activity"
KEEP_DAYS = 14
MAX_BYTES = 4_000_000           # one day; a loop gone wrong must not fill the disk

_lock = threading.Lock()
_tidied: str = ""

# ── what may not be in it ────────────────────────────────────────────────────
_SECRETS = [
    re.compile(r"\b(?:sk|pk|rk)-[\w-]{12,}|\bgh[pousr]_\w{16,}|\bgithub_pat_\w{16,}|\bAIza[\w-]{20,}|\bxox[a-z]-[\w-]{8,}|"
               r"\bAKIA[0-9A-Z]{12,}|\beyJ[\w-]{10,}\.[\w-]{6,}\.?[\w-]*|\b[0-9a-fA-F]{32,}\b"),
    re.compile(r"(?<=://)[^/\s:@]+:[^@\s]+(?=@)"),                                       # user:password@
    re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)"),                                    # cards, account numbers
]
# What follows the ? of an address: search words, sign-in codes.
_AFTER_ADDRESS = re.compile(r"(https?://[^\s?#\"]+)[?#][^\s\"]*")
_NAMED = re.compile(r"(?i)\b(pass(?:word|code|wort)?|pwd|pin|otp|cvv|cvc|secret|token|api[ _-]?key|code|"
                    r"पासवर्ड|पिन|ओटीपी|कोड)(\s*(?:is|hai|=|:|को|है|-)\s*|\s+)(?=\S*\d|\S*[^\w\s.,!?])(\S+)")


def clean(text: object, limit: int = 300) -> str:
    out = " ".join(str(text or "").split())
    out = _AFTER_ADDRESS.sub(r"\1", out)
    for pattern in _SECRETS:
        out = pattern.sub("[removed]", out)
    out = _NAMED.sub(lambda m: f"{m.group(1)}{m.group(2)}[removed]", out)
    return out if len(out) <= limit else out[:limit].rstrip() + "…"


# ── one action in words ──────────────────────────────────────────────────────
_CALLED = {
    "open_app": "Open", "browser_control": "Browser", "computer_control": "Control", "computer_settings": "Settings",
    "window_control": "Window", "send_message": "Message", "file_controller": "Files", "file_processor": "File",
    "projects": "Project", "connected_apps": "App", "web_search": "Search the web", "youtube_video": "YouTube",
    "video_player": "Video", "weather_report": "Weather", "flight_finder": "Flights", "reminder": "Reminder",
    "code_helper": "Code", "dev_agent": "Coding agent", "desktop_control": "Desktop", "game_updater": "Games",
    "background_tasks": "Background task", "routines": "Routine", "screen_process": "Look", "undo": "Undo",
    "save_memory": "Remember", "recall_memory": "Look up in memory", "system_status": "System status",
    "manage_monitor": "Watch a topic",
}
# Said as they are; every other argument that holds words is only counted.
_SHOWN = ("action", "app_name", "app", "platform", "receiver", "path", "project", "file", "file_path", "name", "destination",
          "new_name", "url", "target", "within", "tool", "city", "origin", "destination", "date", "time", "key", "keys",
          "direction", "browser", "mode", "topic", "angle", "category", "extension", "start", "monitor")
_COUNTED = ("message_text", "message", "text", "content", "new", "old", "description", "arguments", "query", "wish", "value",
            "task", "instruction", "fields", "code")
# (tool, action) in words a person uses; the rest is made from the names above.
_WORDS = {
    ("browser_control", "go_to"): "Open the page", ("browser_control", "search"): "Search the web",
    ("browser_control", "new_tab"): "New tab", ("browser_control", "close_tab"): "Close the tab",
    ("browser_control", "get_text"): "Read the page", ("browser_control", "get_url"): "See which page is open",
    ("browser_control", "smart_click"): "Click on the page", ("browser_control", "click"): "Click on the page",
    ("browser_control", "smart_type"): "Type on the page", ("browser_control", "type"): "Type on the page",
    ("browser_control", "connect_chrome"): "Connect Chrome",
    ("computer_control", "click_on"): "Click", ("computer_control", "click"): "Click",
    ("computer_control", "type"): "Type", ("computer_control", "smart_type"): "Type",
    ("computer_control", "press"): "Press", ("computer_control", "hotkey"): "Press",
    ("computer_control", "close_app"): "Close", ("computer_control", "screenshot"): "Take a screenshot",
    ("window_control", "list"): "See which apps are open", ("window_control", "close_others"): "Close the other apps",
    ("file_controller", "create_file"): "Create a file", ("file_controller", "create_folder"): "Create a folder",
    ("file_controller", "delete"): "Delete", ("file_controller", "move"): "Move", ("file_controller", "copy"): "Copy",
    ("file_controller", "rename"): "Rename", ("file_controller", "read"): "Read a file",
    ("file_controller", "write"): "Write to a file", ("file_controller", "find"): "Look for a file",
    ("file_controller", "list"): "List a folder",
    ("projects", "read"): "Read in a project", ("projects", "edit"): "Edit in a project",
    ("projects", "search"): "Search a project", ("projects", "open"): "Open in VS Code",
    ("projects", "commit"): "Commit", ("connected_apps", "connect"): "Connect", ("connected_apps", "use"): "Use",
    ("connected_apps", "tools"): "See what is possible in",
}
_QUIET_KEYS = re.compile(r'\b(text|typed|sent|message|content|title|question|closed|verified|window|note)=("(?:[^"\\]|\\.)*"|\S+)')


def describe(tool: str, args: dict | None) -> str:
    args = args or {}
    if tool == "open_app":
        name = clean(args.get("app_name"), 60)
        return f"Open {name}" + (f" with {clean(args.get('path'), 80)}" if args.get("path") else "")
    if tool == "save_memory":
        return f"Remember: {clean(args.get('key'), 60)}"
    head = _WORDS.get((tool, str(args.get("action") or "").lower()))
    parts = [clean(args[k], 90) for k in dict.fromkeys(_SHOWN)
             if args.get(k) not in (None, "", False) and not (head and k == "action")]
    for k in _COUNTED:
        value = args.get(k)
        if value and k in ("query", "description", "wish") and tool in ("web_search", "browser_control", "youtube_video",
                                                                       "connected_apps", "computer_settings"):
            parts.append(f"“{clean(value, 80)}”")
        elif value:
            parts.append(f"({k.replace('_', ' ')}, {len(str(value))} characters)")
    head = head or _CALLED.get(tool, tool.replace("_", " ").capitalize())
    return f"{head}: {' · '.join(parts)}" if parts else head


def _facts(result: str) -> str:
    """The machine part of an answer ("app=Slack via=text point=…"), for finding a
    fault, without the parts that hold somebody's words."""
    line = (result or "").split("<<<UNTRUSTED", 1)[0].split(" -- ", 1)[0]
    if not line.startswith("status="):
        return ""
    line = re.sub(r"^status=\w+\s*(action=\S+)?\s*", "", line)
    line = re.sub(r'\breason=("(?:[^"\\]|\\.)*"|\S+)', "", _QUIET_KEYS.sub("", line))
    return clean(line, 260)


# ── writing ──────────────────────────────────────────────────────────────────
def enabled() -> bool:
    try:
        from memory.config_manager import get_activity_enabled
        return get_activity_enabled()
    except Exception:
        return True


def _file(day: date) -> Path:
    return FOLDER / f"{day.isoformat()}.jsonl"


def _tidy() -> None:
    """Once a day: what is older than two weeks goes."""
    global _tidied
    today = date.today().isoformat()
    if _tidied == today:
        return
    _tidied = today
    oldest = (date.today() - timedelta(days=KEEP_DAYS - 1)).isoformat()
    for f in FOLDER.glob("????-??-??.jsonl"):
        if f.stem < oldest:
            f.unlink(missing_ok=True)


def _write(event: dict) -> None:
    if not enabled():
        return
    try:
        with _lock:
            FOLDER.mkdir(parents=True, exist_ok=True)
            os.chmod(FOLDER, 0o700)
            _tidy()
            path = _file(datetime.fromtimestamp(event["t"]).date())
            if path.exists() and path.stat().st_size > MAX_BYTES:
                return
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(handle, "a", encoding="utf-8") as f:
                f.write(json.dumps({k: v for k, v in event.items() if v not in (None, "", [])},
                                   ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[Activity] not written: {type(e).__name__}: {e}")


def asked(text: str, at: float | None = None, how: str = "voice") -> None:
    """What the user said. `at` is when they began: with speech the words are
    complete only after the assistant has acted on them."""
    text = str(text or "").strip()
    if text and not text.startswith("["):           # [FILE_UPLOADED] and the like are the app's own
        _write({"t": at or time.time(), "kind": "asked", "what": clean(text), "how": how})


def did(tool: str, args: dict | None, result: str, seconds: float, undo_ids: list[int] | None = None) -> None:
    from core import taskplan
    if tool in ("task_plan", "activity"):
        return
    status = taskplan.status_of(result)
    why = clean(taskplan.reason_of(result), 260) if status in ("failed", "unverified", "ask") else ""
    _write({"t": time.time() - seconds, "kind": "did", "tool": tool, "what": describe(tool, args), "status": status,
            "why": why, "facts": _facts(result), "ms": int(seconds * 1000), "undo": undo_ids or None})


def looked() -> None:
    """GIA was given a picture of the screen to judge what a tool could not say."""
    _write({"t": time.time(), "kind": "look"})


def answered(title: str, result: str) -> None:
    """How a CONFIRM question ended."""
    from core import taskplan
    m = re.match(r"\s*status=(\w+)", result or "")
    status = m.group(1) if m else ("failed" if re.search(r"\bNOT\b|failed", (result or "")[:200]) else "done")
    _write({"t": time.time(), "kind": "answered", "what": f"Confirm: {clean(title, 120)}", "status": status,
            "why": clean(taskplan.reason_of(result), 200) if status not in ("done",) else ""})


def later(instruction: str) -> None:
    """What came of something that had only been "started", from the sentence the
    assistant is given to say. Never the content of an answer."""
    m = re.search(r"language: (.+)", instruction or "", re.DOTALL)
    if not m or "<<<UNTRUSTED" in instruction:
        return
    said = m.group(1)
    bad = re.search(r"\bnot\b|\bfailed\b|no window|could not", said, re.IGNORECASE)
    _write({"t": time.time(), "kind": "did", "what": "Then: " + clean(said, 200), "status": "failed" if bad else "done"})


def problem(text: str) -> None:
    _write({"t": time.time(), "kind": "problem", "what": clean(text), "status": "failed"})


# ── reading ──────────────────────────────────────────────────────────────────
def days() -> list[date]:
    """The days there is something for, newest first."""
    out = []
    try:
        for f in FOLDER.glob("????-??-??.jsonl"):
            try:
                out.append(date.fromisoformat(f.stem))
            except ValueError:
                continue
    except OSError:
        pass
    return sorted(out, reverse=True)


def events(day: date | None = None) -> list[dict]:
    """One day, in the order it happened."""
    out = []
    try:
        for line in _file(day or date.today()).read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue                            # a line cut off by a crash
            if isinstance(e, dict) and isinstance(e.get("t"), (int, float)):
                out.append(e)
    except OSError:
        pass
    out.sort(key=lambda e: e["t"])
    rows, since = [], []
    for e in out:
        if e.get("kind") == "look":
            # The tool could not tell, so GIA saw for itself: said beside the step.
            for step in since:
                if step.get("status") == "unverified":
                    step["looked"] = True
            since = []
            continue
        since = [] if e.get("kind") == "asked" else [*since, e]
        rows.append(e)
    return rows


def went_wrong(e: dict) -> bool:
    """Failed - or nobody ever saw whether it worked."""
    return e.get("status") == "failed" or (e.get("status") == "unverified" and not e.get("looked"))


def reason(e: dict) -> str:
    if e.get("looked"):
        return "GIA looked at the screen to check this"
    return e.get("why") or ""


def clear() -> int:
    """Delete all of it -> how many days."""
    gone = 0
    with _lock:
        for f in list(FOLDER.glob("????-??-??.jsonl")):
            try:
                f.unlink()
                gone += 1
            except OSError:
                pass
    return gone


SIGNS = {"done": "✓", "failed": "✕", "unverified": "?", "waiting": "…", "started": "…", "ask": "?", "said": "✓",
         "cancelled": "—"}


def as_text(rows: list[dict], technical: bool = False) -> str:
    out = []
    for e in rows:
        at = datetime.fromtimestamp(e["t"]).strftime("%H:%M:%S" if technical else "%H:%M")
        if e.get("kind") == "asked":
            out.append(f"{at}  YOU  {e.get('what', '')}")
            continue
        line = f"{at}   {SIGNS.get(e.get('status', ''), '·')}   {e.get('what', '')}"
        if reason(e):
            line += f" — {reason(e)}"
        if technical:
            line += f"  [{e.get('status', '')}, {e.get('ms', 0)} ms{', ' + e['facts'] if e.get('facts') else ''}]"
        out.append(line)
    return "\n".join(out)
