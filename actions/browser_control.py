
from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import os
import platform
import shutil
import subprocess
import re
import threading
import time
import webbrowser
from urllib.parse import urlparse, quote_plus
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from core import appidentity, outcome

# Importing playwright cost 198 ms at every launch, paid by action discovery
# whether or not a browser was ever opened. It is the second-largest import in
# the project after pyautogui, and together the two were 78% of all module
# import time on the boot path.
#
# WHY THIS STILL RAISES WHEN PLAYWRIGHT IS MISSING
#     The eager import had a second job nobody wrote down: when playwright was
#     absent this module failed to load, action_loader dropped it, and the model
#     was never offered a browser tool it could not serve. Deferring the import
#     without keeping that would declare `browser_control` on a machine that
#     cannot run it — the model would call it, get an exception, and describe a
#     page it never opened. Exactly the failure mode this project spent a release
#     removing from local engines.
#
#     So the check stays at module scope and still stops the module loading; it
#     just asks find_spec instead of executing the package. 1 ms instead of 198,
#     same outcome, and a sentence that says what to install.
if importlib.util.find_spec("playwright") is None:      # pragma: no cover
    raise ImportError(
        "browser_control needs playwright, which is not installed. "
        "Run: pip install playwright  &&  playwright install chromium"
    )

# Annotations only — `from __future__ import annotations` above makes every one
# of them a string, so these names are never looked up at runtime and cost
# nothing outside a type checker.
if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Playwright

# WHY THIS FILE DOES NOT USE core/lazyimport.py's LazyModule LIKE THE OTHERS
#     Every other deferral in this project stands a proxy in for a whole module,
#     because the call sites say `pyautogui.press(...)` and a proxy answers that
#     the same way the module would. What this file needs are two SYMBOLS out of
#     a module: a factory function, and an exception class used in `except`.
#
#     `except` will not take a proxy. It requires a real class inheriting from
#     BaseException, checked by the interpreter at the moment the exception is
#     raised, and a LazyModule there raises TypeError instead of catching
#     anything — the original error then disappears underneath a complaint about
#     the except clause. So these two are bound as real globals instead.
#
# PlaywrightTimeout starts as a private class that is never raised, so an
# `except PlaywrightTimeout:` somehow reached before a session exists catches
# nothing rather than failing that same way.
class _PlaywrightNotLoaded(Exception):
    """Placeholder exception — declared so `except` clauses stay valid, and
    deliberately never raised anywhere."""


async_playwright = None
PlaywrightTimeout: type[BaseException] = _PlaywrightNotLoaded


def _load_playwright() -> None:
    """Import playwright and bind the two runtime symbols. Idempotent."""
    global async_playwright, PlaywrightTimeout
    if async_playwright is not None:
        return
    from playwright.async_api import (          # noqa: PLC0415 — deliberate
        async_playwright as _ap,
        TimeoutError as _timeout,
    )
    async_playwright = _ap
    PlaywrightTimeout = _timeout


_OS = platform.system()   # "Windows" | "Darwin" | "Linux"

def _normalize_url(url: str) -> str:
    """
    Bare words like "instagram" → "https://instagram.com"
    Domains like "instagram.com" → "https://instagram.com"
    Full URLs pass through unchanged.
    """
    url = url.strip()
    # Trailing sentence punctuation is never part of an address, and it arrives
    # more often than anyone would guess: a name lifted out of a sentence brings
    # the full stop with it, and youtube.com/@name./videos opens an error page
    # that looks like a page. Stripping it costs nothing and is true of every
    # site in every language.
    url = url.rstrip(".,;:!?'\"")
    if not url:
        return "about:blank"
    if "://" in url:
        return url
    # No dot at all → assume .com  (e.g. "instagram" → "instagram.com")
    if "." not in url:
        url = url + ".com"
    return "https://" + url


def _user_agent() -> str:
    if _OS == "Windows":
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    if _OS == "Darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )


def _real_profile_dir(browser: str) -> str:
    home  = Path.home()
    local = os.environ.get("LOCALAPPDATA", "")
    roam  = os.environ.get("APPDATA", "")

    candidates: list[Path] = []

    if _OS == "Windows":
        m = {
            "chrome":   [Path(local) / "Google"          / "Chrome"          / "User Data"],
            "edge":     [Path(local) / "Microsoft"        / "Edge"            / "User Data"],
            "brave":    [Path(local) / "BraveSoftware"    / "Brave-Browser"   / "User Data"],
            "vivaldi":  [Path(local) / "Vivaldi"          / "User Data"],
            "opera":    [Path(roam)  / "Opera Software"   / "Opera Stable",
                         Path(local) / "Opera Software"   / "Opera Stable"],
            "operagx":  [Path(roam)  / "Opera Software"   / "Opera GX Stable",
                         Path(local) / "Opera Software"   / "Opera GX Stable"],
        }
        candidates = m.get(browser, [])

    elif _OS == "Darwin":
        lib = home / "Library" / "Application Support"
        m = {
            "chrome":   [lib / "Google"             / "Chrome"],
            "edge":     [lib / "Microsoft Edge"],
            "brave":    [lib / "BraveSoftware"       / "Brave-Browser"],
            "vivaldi":  [lib / "Vivaldi"],
            "opera":    [lib / "com.operasoftware.Opera"],
            "operagx":  [lib / "com.operasoftware.OperaGX"],
        }
        candidates = m.get(browser, [])

    elif _OS == "Linux":
        cfg = home / ".config"
        m = {
            "chrome":   [cfg / "google-chrome", cfg / "chromium"],
            "edge":     [cfg / "microsoft-edge"],
            "brave":    [cfg / "BraveSoftware" / "Brave-Browser"],
            "vivaldi":  [cfg / "vivaldi"],
            "opera":    [cfg / "opera"],
            "operagx":  [cfg / "opera-gx"],
        }
        candidates = m.get(browser, [])

    for p in candidates:
        if p.exists():
            print(f"[Browser] ✅ Real profile found for {browser}: {p}")
            return str(p)

    fallback = home / ".gia_profiles" / browser
    fallback.mkdir(parents=True, exist_ok=True)
    print(f"[Browser] ⚠️  Real profile not found for {browser}, using: {fallback}")
    return str(fallback)

def _firefox_profile_dir() -> Optional[str]:
    home = Path.home()

    if _OS == "Windows":
        base = Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox"
    elif _OS == "Darwin":
        base = home / "Library" / "Application Support" / "Firefox"
    else:
        base = home / ".mozilla" / "firefox"

    ini = base / "profiles.ini"
    if not ini.exists():
        return None

    current: dict[str, str] = {}
    default_path: Optional[str] = None

    for line in ini.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("["):
            p = current.get("Path", "")
            if p and current.get("Default") == "1":
                is_rel = current.get("IsRelative", "1") == "1"
                default_path = str(base / p) if is_rel else p
            current = {}
        elif "=" in line:
            k, _, v = line.partition("=")
            current[k.strip()] = v.strip()

    p = current.get("Path", "")
    if p and current.get("Default") == "1":
        is_rel = current.get("IsRelative", "1") == "1"
        default_path = str(base / p) if is_rel else p

    if default_path and Path(default_path).exists():
        print(f"[Browser] Firefox real profile: {default_path}")
        return default_path
    return None

def _find_opera_windows() -> Optional[str]:
    local  = os.environ.get("LOCALAPPDATA", "")
    prog   = os.environ.get("PROGRAMFILES", "")
    prog86 = os.environ.get("PROGRAMFILES(X86)", "")

    candidates = [
        Path(local)  / "Programs" / "Opera"    / "opera.exe",
        Path(local)  / "Programs" / "Opera GX" / "opera.exe",
        Path(prog)   / "Opera"    / "opera.exe",
        Path(prog86) / "Opera"    / "opera.exe",
    ]
    for p in candidates:
        if p.exists():
            print(f"[Browser] Opera found at: {p}")
            return str(p)

    try:
        import winreg
        keys = [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\opera.exe",
            r"SOFTWARE\Clients\StartMenuInternet\OperaStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\OperaGXStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\opera\shell\open\command",
        ]
        for key_path in keys:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = winreg.QueryValue(k, None)
                    winreg.CloseKey(k)
                    exe = val.strip().strip('"').split('"')[0].split(" --")[0].strip()
                    if exe and Path(exe).exists():
                        print(f"[Browser] Opera found via registry: {exe}")
                        return exe
                except Exception:
                    continue
    except Exception:
        pass

    return shutil.which("opera") or None

def _find_exe_windows(prog_name: str) -> Optional[str]:
    try:
        import winreg
        paths_to_try = [
            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{prog_name}.exe",
            rf"SOFTWARE\Clients\StartMenuInternet\{prog_name}\shell\open\command",
        ]
        for key_path in paths_to_try:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = winreg.QueryValue(k, None)
                    winreg.CloseKey(k)
                    exe = val.strip().strip('"').split('"')[0].split(" --")[0].strip()
                    if exe and Path(exe).exists():
                        return exe
                except Exception:
                    continue
    except Exception:
        pass
    return None

_BROWSER_SPECS: dict[str, dict] = {
    "Windows": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": []},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox.exe"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera.exe"],  "special": "opera_windows"},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": [],             "special": "opera_windows"},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave.exe"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi.exe"]},
        "safari":   None,
    },
    "Darwin": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": ["microsoft-edge"]},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi"]},
        "safari":   {"engine": "webkit",   "channel": None,      "bins": []},
    },
    "Linux": {
        "chrome":   {"engine": "chromium", "channel": None,
                     "bins": ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium"]},
        "edge":     {"engine": "chromium", "channel": None,
                     "bins": ["microsoft-edge", "microsoft-edge-stable"]},
        "firefox":  {"engine": "firefox",  "channel": None, "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "operagx":  {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "brave":    {"engine": "chromium", "channel": None, "bins": ["brave-browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None, "bins": ["vivaldi-stable", "vivaldi"]},
        "safari":   None,
    },
}

_ALIASES: dict[str, str] = {
    "google chrome":   "chrome",
    "google-chrome":   "chrome",
    "microsoft edge":  "edge",
    "ms edge":         "edge",
    "msedge":          "edge",
    "mozilla firefox": "firefox",
    "opera gx":        "operagx",
    "opera_gx":        "operagx",
}


def _resolve_browser(name: str) -> dict | None:
    name   = _ALIASES.get(name.lower().strip(), name.lower().strip())
    os_map = _BROWSER_SPECS.get(_OS, {})
    spec   = os_map.get(name)
    if spec is None:
        return None

    engine  = spec["engine"]
    channel = spec.get("channel")
    bins    = spec.get("bins", [])
    exe     = None

    if spec.get("special") == "opera_windows":
        exe = _find_opera_windows()
        if not exe:
            print(f"[Browser] ⚠️  Opera executable not found on Windows.")
        return {"engine": engine, "exe": exe, "channel": channel}

    for b in bins:
        found = shutil.which(b)
        if found:
            exe = found
            break

    if not exe and _OS == "Darwin":
        app_names = {
            "chrome":  ["Google Chrome.app"],
            "edge":    ["Microsoft Edge.app"],
            "firefox": ["Firefox.app"],
            "opera":   ["Opera.app", "Opera GX.app"],
            "brave":   ["Brave Browser.app"],
            "vivaldi": ["Vivaldi.app"],
        }
        for app in app_names.get(name, []):
            app_dir = Path("/Applications") / app / "Contents" / "MacOS"
            if app_dir.exists():
                found_bins = list(app_dir.iterdir())
                if found_bins:
                    exe = str(found_bins[0])
                    break

    if not exe and _OS == "Windows" and not channel:
        exe = _find_exe_windows(name)

    return {"engine": engine, "exe": exe, "channel": channel}


def _detect_default_browser() -> str:
    try:
        if _OS == "Windows":
            import winreg
            k = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations"
                r"\UrlAssociations\http\UserChoice",
            )
            prog_id = winreg.QueryValueEx(k, "ProgId")[0].lower()
            winreg.CloseKey(k)
            for kw in ("edge", "firefox", "opera", "brave", "vivaldi", "chrome"):
                if kw in prog_id:
                    return kw
        elif _OS == "Darwin":
            out = subprocess.run(
                ["defaults", "read",
                 "com.apple.LaunchServices/com.apple.launchservices.secure",
                 "LSHandlers"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "safari", "chrome", "edge"):
                if kw in out:
                    return kw
        elif _OS == "Linux":
            out = subprocess.run(
                ["xdg-settings", "get", "default-web-browser"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "chrome", "edge"):
                if kw in out:
                    return kw
    except Exception:
        pass
    return "chrome"


_SEARCH_ENGINES: dict[str, str] = {
    "google":     "https://www.google.com/search?q=",
    "bing":       "https://www.bing.com/search?q=",
    "duckduckgo": "https://duckduckgo.com/?q=",
    "yandex":     "https://yandex.com/search/?text=",
}

_MAC_APP_NAMES: dict[str, str] = {
    "chrome":  "Google Chrome",
    "edge":    "Microsoft Edge",
    "firefox": "Firefox",
    "opera":   "Opera",
    "operagx": "Opera GX",
    "brave":   "Brave Browser",
    "vivaldi": "Vivaldi",
    "safari":  "Safari",
}

# Windows registry lookup names for browsers whose spec has no explicit binary
_WIN_EXE_HINTS: dict[str, str] = {"chrome": "chrome", "edge": "msedge"}


# Chromium builds the accessibility tree for a PAGE only when it believes
# something is listening. Nothing an outside program can do convinces it — both
# a UIA walk and a WM_GETOBJECT probe were tried against a running browser and
# returned the same empty panes.
#
# But the browser we START is ours to configure, and one flag changes the whole
# picture. Measured on Edge, same page, same profile:
#
#     plain                                21 elements, page text: 4
#     --force-renderer-accessibility       25 elements, page text: 7,
#                                          including a clickable link
#
# That is the difference between a page the assistant can read and click by
# name, in the user's OWN signed-in browser, and one it has to guess at from a
# screenshot or drive from a second window where nobody is logged in.
#
# It applies only when this launches the browser. A browser already running
# ignores the flag and simply takes the URL, which is correct: we are not
# restarting somebody's browser to gain a feature.
_CHROMIUM_FAMILY = frozenset({"chrome", "edge", "opera", "operagx", "brave",
                              "vivaldi"})


def _launch_flags(name: str) -> list[str]:
    return (["--force-renderer-accessibility"]
            if name in _CHROMIUM_FAMILY else [])


def _native_outcome(name: str, url: str) -> str:
    """What a native launch actually established, as opposed to what it asked for.

    THIS RETURNED A SENTENCE SAYING "Opened", AND IT WAS NOT TRUE ENOUGH
        Handing a URL to a browser executable proves one thing: the executable
        started. It proves nothing about the page. The address may 404, redirect
        to a sign-in wall, or - the case that exposed this - be an address the
        model invented because it did not know the real one.

        Asked to open a user's own YouTube channel, the model guessed a path
        that does not exist. The browser opened it, this function answered
        "Opened in operagx: <that address>", and the assistant reported the
        channel as open while the screen showed an error page. A bare success
        sentence is exactly the invitation to invent the rest that the rest of
        this project spent a release removing.

    The browser itself CAN be confirmed, cheaply, from the process table, so
    that part is reported as fact and the page is reported as unconfirmed. Two
    different things, said separately, which is the whole point of the outcome
    vocabulary.
    """
    running = bool(appidentity.running(name))
    if not url:
        if running:
            return outcome.done("browser_control", browser=name, opened=True,
                                verified=True)
        return outcome.unverified(
            "browser_control",
            "the browser was launched but has not appeared in the process list "
            "yet", browser=name)
    return outcome.unverified(
        "browser_control",
        "the address was handed to the browser, which does not report back - "
        "whether the page actually loaded, redirected or does not exist is NOT "
        "known, so it must not be described as open",
        browser=name, url=url, browser_running=running)


# ── macOS: read back what the browser is actually showing ──────────────────
# A browser does not report back to whoever handed it an address — but on a
# Mac it answers AppleScript, so the address, title and loading state of the
# tab in front can be read. That turns "handed it over, not confirmed" into
# "YouTube is open (youtube.com)" or "it shows a 'site can't be reached' page".
# Firefox has no such dictionary; it stays unverified.
_MAC_SCRIPTABLE = {"chrome", "edge", "brave", "vivaldi", "opera", "operagx", "safari"}
_PAGE_TIMEOUT = 9.0
# Titles browsers and servers give an ERROR page - matched at the START of the
# title only. A substring test flagged a search for "error 404 fix" as an
# error page, because the results page is titled with the query.
_ERROR_TITLE = re.compile(
    r"^\s*(404\b|403\b|500\b|502\b|503\b|page not found|not found\b|"
    r"this site can.t be reached|this page isn.t working|problem loading page|"
    r"server not found|failed to open page|err_|no internet|"
    r"hmm[,.]? can.t reach this page)", re.IGNORECASE)


def _mac_windows(name: str):
    """[(window id, tab count, url, title, loading), ...] front first, one per
    browser window with its active tab; or a string saying why not."""
    app = _MAC_APP_NAMES.get(name)
    if not app or name not in _MAC_SCRIPTABLE:
        return "this browser cannot be asked what it shows"
    if name == "safari":
        tab = "current tab"
        fields = '(URL of t) & tab & (name of t) & tab & "false"'
    else:
        tab = "active tab"
        fields = "(URL of t) & tab & (title of t) & tab & (loading of t)"
    # `tab` alone is the tab character, except inside a browser's own tell block
    # where it is the class: so it is fetched before.
    script = f'''set tb to ASCII character 9
tell application "{app}"
set out to ""
repeat with w in windows
try
set t to {tab} of w
set out to out & (id of w) & tb & (count of tabs of w) & tb & {fields.replace("& tab &", "& tb &")} & linefeed
end try
end repeat
return out
end tell'''
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True,
                           text=True, timeout=5)
    except Exception as exc:
        return f"asking the browser failed ({exc})"
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "-1743" in err or "not allowed" in err.lower():
            return ("macOS has not allowed GIA to read the browser's tabs - allow "
                    "it once under System Settings > Privacy & Security > Automation")
        return f"the browser did not answer ({err[:120]})"
    out = []
    for line in (r.stdout or "").splitlines():
        p = line.split("\t")
        if len(p) >= 5 and p[2]:
            out.append((p[0], int(p[1]) if p[1].isdigit() else 0, p[2], "\t".join(p[3:-1]), p[-1].strip().lower() == "true"))
    return out or "the browser has no window open"


def _mac_raise_window(name: str, wid: str) -> None:
    """Bring that browser window in front of the browser's others, and see that
    it stays: just after `open` the browser is still ordering its own windows,
    and a window raised once could be put behind again."""
    app = _MAC_APP_NAMES.get(name)
    held = 0
    try:
        for _ in range(3):          # no more: the user may be switching windows
            wins = _mac_windows(name)
            if isinstance(wins, list) and wins[0][0] == wid:
                held += 1
                if held == 2:
                    return
            else:
                held = 0
                subprocess.run(["osascript", "-e", f'tell application "{app}" to set index of '
                                f'(first window whose id is {int(wid)}) to 1'],
                               capture_output=True, timeout=5)
            time.sleep(0.25)
    except Exception:
        pass


def _host(u: str) -> str:
    h = (urlparse(u if "://" in u else "https://" + u).netloc or "").lower()
    return h[4:] if h.startswith("www.") else h


def _unreachable(url: str) -> str:
    """Why a site cannot be reached, or '' if it answers. Used only when the tab
    gives no other sign: Chrome titles its "This site can't be reached" page
    with the bare address, which otherwise reads exactly like a loaded page.

    A plain TCP connection, no TLS: an interpreter without certificates must
    not turn a working site into "not responding"."""
    import socket
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = parsed.hostname or ""
    if not host:
        return ""
    port = parsed.port or (80 if parsed.scheme == "http" else 443)
    try:
        socket.getaddrinfo(host, port)
    except Exception:
        return f"the address {host} does not exist (no such site)"
    try:
        socket.create_connection((host, port), timeout=4).close()
    except Exception as exc:
        return f"{host} is not responding ({type(exc).__name__})"
    return ""


def _mac_tab_before(name: Optional[str]):
    """What every browser window showed before we open anything: the page may
    open in any of them, and the one that changed is the one it opened in."""
    if _OS != "Darwin" or not name or name not in _MAC_SCRIPTABLE:
        return None
    wins = _mac_windows(name)
    return {w[0]: w[1:4] for w in wins} if isinstance(wins, list) else {}


def front_page_url() -> str:
    """The address of the tab in front of the browser the user used last, or
    "" when no browser here can be asked (macOS, scriptable browsers)."""
    if _OS != "Darwin":
        return ""
    by_app = {str(app).lower(): key for key, app in _MAC_APP_NAMES.items() if key in _MAC_SCRIPTABLE}
    for app, _pid in appidentity.mac_used_order():
        key = by_app.get(str(app).lower())
        if key:
            wins = _mac_windows(key)
            return wins[0][2] if isinstance(wins, list) and wins else ""
    return ""


def _mac_verify_page(name: str, url: str, before=None) -> Optional[str]:
    """Wait for the requested page in the browser in front and say what it
    really shows. None when it cannot be asked (not a Mac, not scriptable).

    A site that redirects (gmail.com -> mail.google.com) lands on another host:
    once the front tab has moved away from what it showed before and settled on
    a page that is not an error, that page is ours, reported with the address
    it ended up at."""
    if _OS != "Darwin" or not url or name not in _MAC_SCRIPTABLE:
        return None
    want = _host(url)
    before = before or {}
    follow = None            # the window our page opened in, once one changes
    saw_loading = False      # the tab navigated at least once since we asked
    deadline = time.monotonic() + _PAGE_TIMEOUT
    last = None
    settled = 0          # consecutive reads on the site and not loading
    while time.monotonic() < deadline:
        wins = _mac_windows(name)
        if isinstance(wins, str):
            if "not allowed" in wins:
                return outcome.unverified("browser_control", wins, browser=name, url=url)
            last = wins
        else:
            # Checked in the front window only, a page that Chrome put in another
            # of the user's windows was reported as not open.
            if follow is None:
                follow = next((w[0] for w in wins
                               if w[0] not in before or w[1:4] != before[w[0]] or w[4]), None)
            win = next((w for w in wins if w[0] == follow), wins[0])
            wid, count, cur, title, loading = win
            was = before.get(wid)
            before_url, before_title = (was[1], was[2]) if was else (None, None)
            new_tab = was is not None and count != was[0]
            last = (cur, title, loading)
            saw_loading = saw_loading or loading
            have = _host(cur)
            on_site = bool(want) and (have == want or have.endswith("." + want)
                                      or want.endswith("." + have))
            moved = bool(before_url) and cur != before_url and not cur.startswith(
                ("about:", "chrome://newtab", "edge://newtab"))
            # Still the page from before we opened anything, and that is not
            # the one asked for: the new page has not arrived yet. Without this
            # an old YouTube tab answered "done" for a new YouTube address.
            # A tab seen loading, or with a new title, did navigate - even if a
            # redirect brought it back to the same address.
            stale = (bool(before_url) and cur == before_url
                     and title == before_title and not saw_loading and not new_tab
                     and cur.rstrip("/") != _normalize_url(url).rstrip("/"))
            ours = (on_site or moved) and not stale
            if ours and not loading and _ERROR_TITLE.search(title):
                return outcome.failed(
                    "browser_control",
                    f"the browser shows an error page: {title!r}",
                    browser=name, url=cur, requested=url)
            settled = settled + 1 if (ours and not loading) else 0
            if settled >= (2 if on_site else 4):
                if title.strip().lower() in (have, "www." + have, cur.lower()):
                    why = _unreachable(cur)
                    if why:
                        return outcome.failed("browser_control", why,
                                              browser=name, url=cur)
                _mac_raise_window(name, wid)
                if on_site:
                    return outcome.done("browser_control", browser=name, url=cur,
                                        title=title, verified=True)
                return outcome.done("browser_control", browser=name, url=cur,
                                    title=title, verified=True,
                                    redirected_from=url)
        time.sleep(0.4)
    if isinstance(last, tuple):
        cur, title, loading = last
        if loading and _host(cur) == want:
            return outcome.unverified(
                "browser_control",
                f"the page is still loading after {int(_PAGE_TIMEOUT)} seconds",
                browser=name, url=cur, title=title)
        return outcome.unverified(
            "browser_control",
            f"the browser is showing {cur} ({title!r}), not the requested address",
            browser=name, url=cur, title=title, requested=url)
    return outcome.unverified("browser_control", last or "the page could not be read",
                              browser=name, url=url)


def _open_native(url: str, browser_name: Optional[str]) -> str:
    """
    Opens the user's REAL browser normally — with their own profile,
    logged-in accounts and extensions. No automation attaches, so an
    about:blank tab or a blank profile NEVER shows up.
    If url is empty the browser starts with no URL (its own start page /
    session restore) — exactly as if the user had opened it themselves.
    Works on all three of Windows / macOS / Linux.
    """
    url = _normalize_url(url) if url and url.strip() else ""
    if url == "about:blank":
        url = ""

    name = None
    if browser_name:
        name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
    elif not url:
        # No URL → only a window will open; needs the default browser's exe
        name = _detect_default_browser()

    # Specific browser → launch its own executable, exactly like the user would.
    if name:
        if _OS == "Darwin":
            app = _MAC_APP_NAMES.get(name)
            if app:
                cmd = ["open", "-a", app] + ([url] if url else [])
                try:
                    before = _mac_tab_before(name) if url else None
                    if not (url and before and _mac_open_in_front(name, url)):
                        subprocess.run(cmd, check=True, timeout=10)
                    return (_mac_verify_page(name, url, before)
                            or _native_outcome(name, url))
                except Exception as e:
                    print(f"[Browser] 'open -a {app}' failed ({e}), trying binary…")

        spec = _resolve_browser(name)
        exe  = spec.get("exe") if spec else None
        if not exe and _OS == "Windows":
            if name in ("opera", "operagx"):
                exe = _find_opera_windows()
            else:
                exe = _find_exe_windows(_WIN_EXE_HINTS.get(name, name))
        if exe:
            try:
                subprocess.Popen(
                    [exe] + _launch_flags(name) + ([url] if url else []),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                return _native_outcome(name, url)
            except Exception as e:
                print(f"[Browser] Native launch failed for {name}: {e}")
        print(f"[Browser] '{name}' not found — falling back to default browser.")

    if not url:
        return outcome.failed(
            "browser_control",
            "no browser was found and no address was given to open")

    # Default browser via the OS — exactly like the user clicking a link.
    try:
        if _OS == "Windows":
            os.startfile(url)                       # ShellExecute → default browser
        elif _OS == "Darwin":
            default = _detect_default_browser()
            before = _mac_tab_before(default)
            if not (before and _mac_open_in_front(default, url)):
                subprocess.run(["open", url], check=True, timeout=10)
            checked = _mac_verify_page(default, url, before)
            if checked:
                return checked
        else:
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        # HANDED TO THE OPERATING SYSTEM, NOT CONFIRMED.
        #
        # os.startfile / open / xdg-open all return as soon as the request is
        # accepted. None of them waits for a browser, and none reports whether
        # the page loaded — the same gap that made open_app say "Opened
        # Spotify." off the back of a shell starting. Unlike the playwright
        # path above there is no page object here to read a url from, so this
        # says what it actually knows.
        return outcome.unverified(
            "browser_control",
            "the address was handed to the system's default browser, which "
            "does not report back - the page is not confirmed open",
            url=url)
    except Exception:
        try:
            if webbrowser.open(url):
                return outcome.unverified(
                    "browser_control",
                    "the address was handed to the default browser, which does "
                    "not report back - the page is not confirmed open",
                    url=url)
        except Exception:
            pass
        return outcome.failed(
            "browser_control",
            "no browser on this system could be opened", url=url)


class _BrowserSession:
    """
    A full session for one browser instance.
    All browsers open on the real profile via launch_persistent_context.
    """

    def __init__(self, browser_name: str):
        self.browser_name = browser_name
        self._spec        = _resolve_browser(browser_name)

        self._loop:    asyncio.AbstractEventLoop | None = None
        self._thread:  threading.Thread | None          = None
        self._ready    = threading.Event()

        self._pw:      Playwright     | None = None
        self._context: BrowserContext | None = None
        self._page:    Page           | None = None
        # "real" when the user's own browser profile was opened, "separate"
        # when their browser was already running and a private automation
        # profile had to be used instead. The difference is every sign-in they
        # have, so it is reported rather than only printed.
        self.profile_kind: str = ""
        # The user closed that window. The session cannot be used again; it used
        # to be kept, and every page after that failed until GIA was restarted.
        self.dead: bool = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"BrowserThread-{self.browser_name}",
        )
        self._thread.start()
        self._ready.wait(timeout=20)

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._async_init())
        self._ready.set()
        self._loop.run_forever()

    async def _async_init(self):
        # The one door into a live session: nothing in this class reaches
        # async_playwright or PlaywrightTimeout without coming through here
        # first, so binding them at this point is enough for the whole file.
        _load_playwright()
        self._pw = await async_playwright().start()

    def run(self, coro, timeout: int = 60) -> str:
        if not self._loop:
            raise RuntimeError(f"Session for '{self.browser_name}' not started.")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    def close(self):
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._async_close(), self._loop).result(10)

    async def _async_close(self):
        if self._context:
            try:
                await self._context.close()
            except Exception:
                pass
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
        self._context = self._page = None

    async def _adopt_page(self) -> Page:
        """
        launch_persistent_context already opens a starting tab.
        Instead of opening a new blank tab (about:blank), it adopts that tab —
        so the user never sees an extra blank tab.
        """
        self._context.on("close", lambda *_: setattr(self, "dead", True))
        await asyncio.sleep(0.3)
        pages = self._context.pages
        return pages[0] if pages else await self._context.new_page()

    async def _launch(self):
        """
        Launches the browser with the real user profile.
        Does nothing if the context is already open.
        """
        if self._context is not None:
            return

        if self._spec is None:
            raise RuntimeError(
                f"'{self.browser_name}' bu platformda ({_OS}) desteklenmiyor."
            )

        engine_name = self._spec["engine"]
        exe         = self._spec["exe"]
        channel     = self._spec["channel"]
        engine_obj  = getattr(self._pw, engine_name)

        if engine_name == "firefox":
            profile = _firefox_profile_dir() or str(
                Path.home() / ".gia_profiles" / "firefox"
            )
            kwargs: dict = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            if exe:
                kwargs["executable_path"] = exe
            try:
                self._context = await engine_obj.launch_persistent_context(profile, **kwargs)
            except Exception as e:
                print(f"[Browser] Firefox real profile failed ({e}), using GIA profile")
                gia = str(Path.home() / ".gia_profiles" / "firefox_gia")
                Path(gia).mkdir(parents=True, exist_ok=True)
                self._context = await engine_obj.launch_persistent_context(gia, **kwargs)

            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Firefox launched")
            return

        if engine_name == "webkit":
            safari_profile = str(Path.home() / ".gia_profiles" / "safari")
            Path(safari_profile).mkdir(parents=True, exist_ok=True)
            kwargs = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            self._context = await engine_obj.launch_persistent_context(safari_profile, **kwargs)
            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Safari launched")
            return

        profile = _real_profile_dir(self.browser_name)

        kwargs = {
            "headless":    False,
            "slow_mo":     0,
            "viewport":    None,
            "no_viewport": True,
            "timeout":     25_000,
            "args": [
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--disable-default-apps",
                "--no-default-browser-check",
            ],
        }

        if exe:
            kwargs["executable_path"] = exe
        elif channel:
            kwargs["channel"] = channel

        label = (
            f"{self.browser_name}"
            + (f"/{channel}" if channel else "")
            + (f" @ {exe}" if exe else "")
        )

        # ASK FIRST, INSTEAD OF WAITING 25 SECONDS TO BE TOLD.
        #
        # A Chromium profile can only be open once. If the user already has the
        # browser running — which is the normal state of a browser — then
        # launch_persistent_context on their real profile cannot succeed, and
        # the way it fails is by sitting on the timeout above before raising.
        # Every "open this page" then cost twenty-five seconds of nothing
        # before the fallback even started, and the fallback is a profile with
        # none of their sign-ins in it.
        #
        # Whether the browser is running is a question the process table
        # answers in milliseconds, and core/appidentity was already built to
        # ask it. Knowing up front turns a long silence into an immediate,
        # explainable outcome.
        already = appidentity.running(self.browser_name)
        if already:
            print(f"[Browser] {self.browser_name} is already running "
                  f"({len(already)} processes) — its profile is locked, so the "
                  f"separate automation profile will be used.")
        else:
            try:
                self._context = await engine_obj.launch_persistent_context(profile, **kwargs)
                self._page = await self._adopt_page()
                self.profile_kind = "real"
                print(f"[Browser] ✅ Launched [{label}] profile={profile}")
                return
            except Exception as e:
                print(f"[Browser] ⚠️  Real profile failed for {label}: {e}")

        # The real profile could not be opened (browser already open / locked
        # profile / newer Chrome versions block the real profile under
        # automation). Fall back to a persistent GIA automation profile —
        # accounts logged in here once stay logged in on later sessions too.
        gia_profile = str(Path.home() / ".gia_profiles" / self.browser_name)
        Path(gia_profile).mkdir(parents=True, exist_ok=True)
        print(f"[Browser] Retrying with GIA profile: {gia_profile}")

        try:
            self._context = await engine_obj.launch_persistent_context(gia_profile, **kwargs)
            self._page = await self._adopt_page()
            self.profile_kind = "separate"
            print(f"[Browser] ✅ Launched [{label}] with GIA profile "
                  f"(sign-ins persist across sessions)")
        except Exception as e2:
            raise RuntimeError(f"Could not launch {self.browser_name}: {e2}") from e2


    async def _get_page(self) -> Page:
        await self._launch()
        # If somehow page got closed, open a fresh one
        if self._page is None or self._page.is_closed():
            self._page = await self._context.new_page()
            await asyncio.sleep(0.2)
        return self._page

    async def go_to(self, url: str) -> str:

        url      = _normalize_url(url)
        page     = await self._get_page()
        prev_url = page.url

        async def _do_goto(p: Page) -> str:
            """Attempt navigation and return the resulting URL (may still be blank)."""
            try:
                await p.goto(url, wait_until="domcontentloaded", timeout=30_000)
                await asyncio.sleep(0.3)
            except PlaywrightTimeout:
                pass   # page may have partially loaded — check URL below
            except Exception as e:
                print(f"[Browser] goto exception (non-fatal): {e}")
            return p.url

        result_url = await _do_goto(page)

        if result_url in ("about:blank", "", None, prev_url) and prev_url in ("about:blank", "", None):
            print(f"[Browser] Still blank after goto — retrying on new tab: {url}")
            try:
                new_page   = await self._context.new_page()
                self._page = new_page
                result_url = await _do_goto(new_page)
            except Exception as e:
                print(f"[Browser] New-tab retry failed: {e}")

        if result_url and result_url not in ("about:blank", "", None):
            # Verified, and cheaply: this is the page's OWN url read back after
            # navigation, not the one we asked for. A redirect, a login wall or
            # a captive portal all show up here as a different address, which
            # is exactly what the user needs to hear about.
            #
            # The profile is reported for the same reason. When the user's
            # browser was already running its profile is locked, so the page
            # opens in a separate one where they are signed in to nothing —
            # and a Gmail that asks them to log in looks like a broken
            # assistant unless somebody says why.
            if self.profile_kind == "separate":
                return outcome.unverified(
                    "browser_control",
                    f"the page opened at {result_url}, but "
                    f"{self.browser_name} was already running so its profile "
                    f"was locked - this window uses a separate profile where "
                    f"the user is NOT signed in to anything. Closing "
                    f"{self.browser_name} first would let their own profile be "
                    f"used",
                    opened=result_url, profile="separate")
            return outcome.done("browser_control", opened=result_url,
                                profile=self.profile_kind or "real",
                                verified=True)
        return outcome.failed(
            "browser_control",
            "the page stayed blank - the address may be wrong, or the site may "
            "not have answered", url=url)

    async def search(self, query: str, engine: str = "google") -> str:
        base = _SEARCH_ENGINES.get(engine.lower(), _SEARCH_ENGINES["google"])
        return await self.go_to(base + quote_plus(query))

    async def click(self, selector: str = None, text: str = None) -> str:
        page = await self._get_page()
        try:
            if text:
                return await self.smart_click(text)
            if selector:
                await page.click(selector, timeout=8_000)
                return f"Clicked selector: {selector}"
            return outcome.failed("browser_control",
                                  "no element was named to click")
        except PlaywrightTimeout:
            return outcome.failed(
                "browser_control",
                "no element matching that appeared on the page in time",
                selector=selector or text)
        except Exception as e:
            return f"Click error: {e}"

    async def type_text(self, selector: str = None, text: str = "",
                        clear_first: bool = True) -> str:
        page = await self._get_page()
        try:
            el = page.locator(selector).first if selector else page.locator(":focus")
            if clear_first:
                await el.clear()
            await el.type(text, delay=50)
            # playwright raises when the field is not there, so reaching this
            # line means the text went into a real input.
            return outcome.done("browser_control", typed=True, verified=True)
        except Exception as e:
            return f"Type error: {e}"

    async def scroll(self, direction: str = "down", amount: int = 500) -> str:
        page = await self._get_page()
        try:
            y = amount if direction == "down" else -amount
            await page.mouse.wheel(0, y)
            return f"Scrolled {direction}."
        except Exception as e:
            return f"Scroll error: {e}"

    async def press(self, key: str) -> str:
        page = await self._get_page()
        try:
            await page.keyboard.press(key)
            return f"Pressed: {key}"
        except Exception as e:
            return f"Key error: {e}"

    async def get_text(self) -> str:
        page = await self._get_page()
        try:
            text = await page.inner_text("body")
            return text[:4_000]
        except Exception as e:
            return f"Could not get page text: {e}"

    async def get_url(self) -> str:
        page = await self._get_page()
        return page.url

    async def fill_form(self, fields: dict) -> str:
        page    = await self._get_page()
        results = []
        for selector, value in fields.items():
            try:
                el = page.locator(selector).first
                await el.clear()
                await el.type(str(value), delay=40)
                results.append(f"✓ {selector}")
            except Exception as e:
                results.append(f"✗ {selector}: {e}")
        return "Form filled: " + ", ".join(results)

    @staticmethod
    async def _first_visible(loc, limit: int = 12):
        """The first match a person could actually see. `.first` alone was
        often a hidden copy - a mobile menu, an off-screen duplicate - and the
        click went to nothing."""
        try:
            n = await loc.count()
        except Exception:
            return None
        for i in range(min(n, limit)):
            el = loc.nth(i)
            try:
                if await el.is_visible():
                    return el
            except Exception:
                continue
        return None

    async def _page_state(self, page) -> tuple:
        try:
            text_len = await page.evaluate(
                "document.body ? document.body.innerText.length : 0")
        except Exception:
            text_len = -1
        # Not the focused element: clicking any button moves focus to it, so
        # "focus changed" was true of a click that did nothing at all.
        try:
            shape = await page.evaluate(
                "[document.getElementsByTagName('*').length, Math.round(window.scrollY),"
                " document.title]")
        except Exception:
            shape = None
        return page.url, text_len, len(page.context.pages), shape

    async def _click_checked(self, page, el, label: str) -> str:
        """Click `el`, then say what changed - never just "Clicked"."""
        before = await self._page_state(page)
        try:
            await el.scroll_into_view_if_needed(timeout=3_000)
        except Exception:
            pass
        await el.click(timeout=5_000)
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=4_000)
        except Exception:
            pass
        await asyncio.sleep(0.6)
        after = await self._page_state(page)
        if after[2] > before[2]:
            return outcome.done("browser_control", clicked=label, result="a new tab opened")
        if after[0] != before[0]:
            return outcome.done("browser_control", clicked=label, result=f"page is now {after[0]}")
        if after[1] != before[1] or after[3] != before[3]:
            return outcome.done("browser_control", clicked=label,
                                result="the page content changed")
        return outcome.unverified(
            "browser_control", "clicked, but the page did not visibly change",
            clicked=label)

    async def smart_click(self, description: str) -> str:
        page = await self._get_page()
        roles = ("link", "button", "menuitem", "tab", "option", "treeitem",
                 "checkbox", "radio", "searchbox", "textbox")
        # Exact names first, everywhere, then partial ones: "Home" must not
        # land on "Home Depot coupons" when a link called exactly "Home" exists.
        for exact in (True, False):
            for role in roles:
                el = await self._first_visible(
                    page.get_by_role(role, name=description, exact=exact))
                if el is not None:
                    try:
                        return await self._click_checked(page, el, f"{role} '{description}'")
                    except Exception:
                        continue
        safe = description.replace('"', '\\"')
        for loc in (
            page.get_by_text(description, exact=True),
            page.get_by_text(description, exact=False),
            page.get_by_placeholder(description, exact=False),
            page.locator(f'[aria-label*="{safe}" i],[title*="{safe}" i],[alt*="{safe}" i]'),
        ):
            el = await self._first_visible(loc)
            if el is not None:
                try:
                    return await self._click_checked(page, el, f"'{description}'")
                except Exception:
                    continue
        return outcome.failed("browser_control",
                              f"no visible element called '{description}' on the page",
                              url=page.url)

    async def smart_type(self, description: str, text: str) -> str:
        page = await self._get_page()
        candidates = [
            ("placeholder", page.get_by_placeholder(description, exact=False)),
            ("label",       page.get_by_label(description, exact=False)),
            ("role",        page.get_by_role("textbox", name=description)),
            ("searchbox",   page.get_by_role("searchbox")),
            ("combobox",    page.get_by_role("combobox", name=description)),
        ]
        for method, loc in candidates:
            try:
                el = loc.first
                if await el.count() == 0:
                    continue
                await el.clear()
                await el.type(text, delay=50)
                return f"Typed into ({method}): '{description}'"
            except Exception:
                continue
        return f"Could not find input: '{description}'"

    async def new_tab(self, url: str = "") -> str:
        page = await self._get_page()
        ctx  = page.context
        new  = await ctx.new_page()
        self._page = new
        if url:
            return await self.go_to(url)
        return "New tab opened."

    async def close_tab(self) -> str:
        page = self._page
        if page and not page.is_closed():
            ctx   = page.context
            await page.close()
            pages = ctx.pages
            self._page = pages[-1] if pages else None
            return "Tab closed."
        return "No active tab to close."

    async def screenshot(self, path: str = None) -> str:
        page = await self._get_page()
        try:
            save_path = path or str(Path.home() / "Desktop" / "gia_screenshot.png")
            await page.screenshot(path=save_path, full_page=False)
            return f"Screenshot saved: {save_path}"
        except Exception as e:
            return f"Screenshot error: {e}"

    async def back(self) -> str:
        page = await self._get_page()
        try:
            await page.go_back(timeout=10_000)
            return f"Navigated back: {page.url}"
        except Exception as e:
            return f"Back error: {e}"

    async def forward(self) -> str:
        page = await self._get_page()
        try:
            await page.go_forward(timeout=10_000)
            return f"Navigated forward: {page.url}"
        except Exception as e:
            return f"Forward error: {e}"

    async def reload(self) -> str:
        page = await self._get_page()
        try:
            await page.reload(timeout=15_000)
            return f"Page reloaded: {page.url}"
        except Exception as e:
            return f"Reload error: {e}"

    async def close_browser(self) -> str:
        await self._async_close()
        return f"{self.browser_name} closed."

class _SessionRegistry:
    """Manages all active browser sessions."""

    def __init__(self):
        self._sessions:        dict[str, _BrowserSession] = {}
        self._active_browser:  str                        = ""
        self._lock             = threading.Lock()
        self._last_native_url: str                        = ""

    def has(self, browser_name: str | None = None) -> bool:
        """Is there an active automation session for this browser (or any)?"""
        with self._lock:
            for name in [n for n, s in self._sessions.items() if s.dead]:
                self._sessions.pop(name)
                if self._active_browser == name:
                    self._active_browser = ""
            if not browser_name:
                return bool(self._sessions)
            name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
            return name in self._sessions

    def note_native_url(self, url: str) -> None:
        self._last_native_url = url

    def pop_native_url(self) -> str:
        """Returns the last natively-opened URL once (consumed to avoid repeats)."""
        url, self._last_native_url = self._last_native_url, ""
        return url

    def _get_or_create(self, browser_name: str) -> _BrowserSession:
        self.has()                      # lets go of one that was closed
        with self._lock:
            if browser_name not in self._sessions:
                sess = _BrowserSession(browser_name)
                sess.start()
                self._sessions[browser_name] = sess
                print(f"[Registry] New session: {browser_name}")
            return self._sessions[browser_name]

    def get(self, browser_name: str | None = None) -> _BrowserSession:
        if not browser_name:
            browser_name = self._active_browser or _detect_default_browser()
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        sess = self._get_or_create(browser_name)
        self._active_browser = browser_name
        return sess

    def switch(self, browser_name: str) -> str:
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        self._get_or_create(browser_name)
        self._active_browser = browser_name
        return f"Active browser → {browser_name}"

    def close_one(self, browser_name: str) -> str:
        with self._lock:
            sess = self._sessions.pop(browser_name, None)
        if sess:
            sess.close()
            if self._active_browser == browser_name:
                self._active_browser = ""
            return f"{browser_name} closed."
        return f"No active session for: {browser_name}"

    def close_all(self) -> str:
        with self._lock:
            names    = list(self._sessions.keys())
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._active_browser = ""
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass
        return "All browsers closed: " + (", ".join(names) if names else "none")

    def list_sessions(self) -> str:
        with self._lock:
            if not self._sessions:
                return "No active browser sessions."
            lines = []
            for name in self._sessions:
                marker = " ◀ active" if name == self._active_browser else ""
                lines.append(f"  • {name}{marker}")
            return "Open browsers:\n" + "\n".join(lines)


_registry = _SessionRegistry()

# Every action this tool answers to. One list, used by the failure message and
# by nothing else — it exists so that being told "that is not an action" also
# tells you what the actions ARE.
_ACTIONS = (
    "go_to", "search", "new_tab", "close_tab",
    "click", "smart_click", "type", "smart_type", "fill_form", "press",
    "scroll", "get_text", "get_url", "screenshot",
    "back", "forward", "reload",
    "switch", "list_browsers", "close", "close_all", "connect_chrome",
)


def _unknown_action(action: str) -> str:
    """Refuse an action this tool does not have, and say what it does have.

    THE OLD ANSWER WAS A SENTENCE, AND A SENTENCE IS NOT A FAILURE
        `f"Unknown browser action: '{action}'"` is a plain string. Nothing above
        this file could tell it apart from a success: it does not start with a
        status, so `outcome.is_problem` reads it as fine, the screen agent's
        loop counted the step as performed, and the assistant said the browser
        control function "couldn't understand the action" only because the model
        happened to read the English.

        Worse, it taught nothing. A caller told "unknown action 'open'" and
        nothing else has exactly one move available, which is to guess again.
        Observed doing precisely that: open, then "", then open.

    So this is a real failure with the valid list attached. A planner that
    reads it can correct itself on the next attempt instead of re-rolling.
    """
    return outcome.failed(
        "browser_control",
        f"there is no browser action called {action or '(empty)'!r}",
        valid_actions=", ".join(_ACTIONS))


_PRIVATE = {"chrome": "--incognito", "brave": "--incognito", "vivaldi": "--incognito", "edge": "--inprivate",
            "opera": "--private", "operagx": "--private"}


def _open_private(url: str, browser: Optional[str]) -> str:
    """A private window. Never a normal one instead: the page would be in the
    history the user wanted it kept out of."""
    name = _ALIASES.get((browser or "").lower(), (browser or "").lower()) or _detect_default_browser()
    flag = _PRIVATE.get(name)
    url = _normalize_url(url) if url else ""
    if not flag:
        return outcome.failed("browser_control", f"a private window cannot be opened in {name} from here; nothing was "
                              f"opened. Chrome, Brave, Edge and Opera can", browser=name)
    try:
        if _OS == "Darwin":
            before = _mac_tab_before(name)
            subprocess.run(["open", "-na", _MAC_APP_NAMES[name], "--args", flag, *([url] if url else [])],
                           check=True, capture_output=True, timeout=10)
            if url:
                return _mac_verify_page(name, url, before) or _native_outcome(name, url)
        else:
            spec = _resolve_browser(name)
            exe = (spec or {}).get("exe") or (_find_exe_windows(_WIN_EXE_HINTS.get(name, name)) if _OS == "Windows" else None)
            if not exe:
                return outcome.failed("browser_control", f"{name} was not found", browser=name)
            subprocess.Popen([exe, flag, *([url] if url else [])])
    except Exception as e:
        return outcome.failed("browser_control", f"the private window did not open: {e}", browser=name)
    return outcome.unverified("browser_control", "a private window was asked for and not seen yet", browser=name)


def _mac_open_in_front(name: str, url: str) -> bool:
    """The address in a new tab of the browser window the user has in front. Handed
    to `open`, Chrome picks one of its windows, and "read this page" right after
    then read another one."""
    if name not in _MAC_SCRIPTABLE:
        return False
    safe = url.replace("\\", "%5C").replace('"', "%22")
    line = (f'tell front window to set current tab to (make new tab with properties {{URL:"{safe}"}})' if name == "safari"
            else f'tell front window to make new tab with properties {{URL:"{safe}"}}')
    ok, said = _mac_tell(name, line)
    if ok:
        _mac_tell(name, "activate")
    else:
        print(f"[Browser] new tab in front: {said[:120]}")
    return ok


def _new_tab(browser: Optional[str]) -> str:
    name = _ALIASES.get((browser or "").lower(), (browser or "").lower()) or _detect_default_browser()
    before = _mac_windows(name) if name in _MAC_SCRIPTABLE else ""
    if not isinstance(before, list):
        return outcome.failed("browser_control", f"a new tab cannot be opened in {name} from here", browser=name)
    line = ("tell front window to make new tab" if before and name != "safari" else
            "tell front window to set current tab to (make new tab)" if before else
            "make new document" if name == "safari" else "make new window")
    ok, said = _mac_tell(name, line)
    _mac_tell(name, "activate")
    time.sleep(0.6)
    after = _mac_windows(name)
    if ok and isinstance(after, list) and sum(w[1] for w in after) > sum(w[1] for w in before):
        return outcome.done("browser_control", browser=name, opened="a new tab", verified=True)
    return outcome.failed("browser_control", said[:200] or "no new tab appeared", browser=name)


_TAB_WORD = {"safari": "current tab"}          # the others say "active tab"


def _mac_tell(name: str, line: str) -> tuple[bool, str]:
    app = _MAC_APP_NAMES[name]
    try:
        r = subprocess.run(["osascript", "-e", f'tell application "{app}"', "-e", line, "-e", "end tell"],
                           capture_output=True, text=True, timeout=8)
        return r.returncode == 0, (r.stdout if r.returncode == 0 else r.stderr).strip()
    except Exception as e:
        return False, str(e)


def _on_front_page(action: str, params: dict, browser: Optional[str]) -> Optional[str]:
    """macOS: do it in the browser window the user has, or say that it cannot be
    done there. None only for actions that are not about a page."""
    known = {str(app).lower(): key for key, app in _MAC_APP_NAMES.items()}
    name = _ALIASES.get((browser or "").lower(), (browser or "").lower()) or next(
        (known[a.lower()] for a, _ in appidentity.mac_used_order() if a.lower() in known), "")
    if action not in ("scroll", "press", "type", "smart_type", "fill_form", "get_text", "get_url", "close_tab",
                      "back", "forward", "reload", "screenshot"):
        return None
    if not name or not appidentity.closable(appidentity.running(_MAC_APP_NAMES.get(name, name))):
        return outcome.failed("browser_control", "no browser is open - open the page first", wanted=action)
    app, tab = _MAC_APP_NAMES[name], _TAB_WORD.get(name, "active tab")
    if action == "screenshot":
        return outcome.failed("browser_control", "look at the page with screen_process instead", wanted=action)

    windows = _mac_windows(name) if name in _MAC_SCRIPTABLE else "this browser cannot be asked"
    front = windows[0] if isinstance(windows, list) and windows else None
    if action == "get_url":
        return outcome.done("browser_control", url=front[2], title=front[3], verified=True) if front else \
            outcome.failed("browser_control", str(windows) or "it has no window", browser=name)
    if front and (action == "close_tab" or name != "safari" and action in ("back", "forward", "reload")):
        line = {"close_tab": f"close {tab} of front window", "back": f"go back {tab} of front window",
                "forward": f"go forward {tab} of front window", "reload": f"reload {tab} of front window"}[action]
        ok, said = _mac_tell(name, line)
        if not ok:
            return outcome.failed("browser_control", said[:200], wanted=action, browser=name)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            time.sleep(0.4)
            now = _mac_windows(name)
            if not isinstance(now, list):
                break
            same = next((w for w in now if w[0] == front[0]), None)
            if action == "close_tab" and (same is None or same[1] < front[1]):
                return outcome.done("browser_control", closed=front[3][:80], tabs_left=same[1] if same else 0,
                                    verified=True)
            if action in ("back", "forward") and same and same[2] != front[2] and not same[4]:
                return outcome.done("browser_control", wanted=action, url=same[2], title=same[3], verified=True)
            if action == "reload" and same and not same[4]:
                return outcome.done("browser_control", wanted=action, url=same[2], title=same[3], verified=True)
        return outcome.failed("browser_control", f"there is no page to go {action} to" if action in ("back", "forward")
                              else "the tab did not change", wanted=action, browser=name)

    if action == "get_text":
        return _read_front(app)
    from actions.computer_control import computer_control
    if action in ("type", "smart_type", "fill_form"):
        fields = params.get("fields") if action == "fill_form" else {params.get("description") or "": params.get("text")}
        said = outcome.failed("browser_control", "nothing was given to type")
        for label, text in (fields or {}).items():
            if label:
                from core import smartclick
                said = smartclick.click_named(str(label), app=app)
                if "status=failed" in said or "status=ask" in said or "CONFIRMATION" in said:
                    return said
            said = computer_control({"action": "type", "text": str(text or ""), "app_name": app})
            if "status=failed" in said:
                return said
        if str(params.get("press_enter", "")).lower() == "true":
            said = computer_control({"action": "press", "key": "enter", "app_name": app})
        return said
    if action == "scroll":
        down = str(params.get("direction") or "down").lower()
        if down not in ("down", "up"):
            return outcome.failed("browser_control", "scrolling sideways is not possible here")
        key = "pagedown" if down == "down" else "pageup"
        try:
            times = max(1, min(10, round(int(params.get("amount") or 500) / 700)))
        except (TypeError, ValueError):
            times = 1
        said = ""
        for _ in range(times):
            said = computer_control({"action": "press", "key": key, "app_name": app})
        return said
    keys = {"back": "command+[", "forward": "command+]", "reload": "command+r", "close_tab": "command+w"}
    return computer_control({"action": "press", "key": keys.get(action) or str(params.get("key") or "enter"),
                             "app_name": app})


def _read_front(app: str) -> str:
    """The text that can be seen in the browser's window, read on this Mac."""
    from core import screentext, screenview, smartclick
    matches = appidentity.closable(appidentity.running(app))
    why = appidentity.mac_show(matches[0]) if matches else "it is not open"
    if why:
        return outcome.failed("browser_control", why, browser=app)
    time.sleep(0.4)
    view = screenview.look(budget_s=0.3, allow_ocr=False, max_elements=1)
    shot = smartclick._shot(view)
    lines = screentext.read(smartclick._window_image(view, shot)[0]) if shot else None
    if not lines:
        return outcome.failed("browser_control", "the page could not be read - look at it with screen_process")
    return outcome.untrusted("web", "[only what is visible now; scroll for more]\n" + "\n".join(l.text for l in lines))


def browser_control(
    parameters:    dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params  = parameters or {}
    action  = params.get("action", "").lower().strip()
    browser = params.get("browser", "").lower().strip() or None
    result  = _unknown_action(action)

    if action == "connect_chrome":
        from core import chromelink
        result = chromelink.connect()
        _log(player, result)
        return result

    if action == "switch":
        target = browser or params.get("target", "").lower().strip()
        result = _registry.switch(target) if target else "Please specify a browser."
        _log(player, result)
        return result

    if action == "list_browsers":
        result = _registry.list_sessions()
        _log(player, result)
        return result

    if action in ("close", "close_all") and not _registry.has(browser if action == "close" else None):
        # "Close my browser windows" reached this tool, which only ever closes
        # windows it opened itself - and there are none. Answering "All
        # browsers closed: none" left the user's browser open and the model
        # believing it was done (bench 2026-11-03, half the runs). Said
        # plainly, with the call that does it: the model makes it next.
        name = browser or _registry._active_browser or _detect_default_browser()
        result = outcome.failed(
            "browser_control",
            "this tool closes only windows it opened itself, and it has none open. "
            f"To close the user's own browser, call computer_control with "
            f"action='close_app' and app_name='{name}' now",
            browser=name)
        _log(player, result)
        return result

    if action == "close_all":
        result = _registry.close_all()
        _log(player, result)
        return result

    if action == "close":
        target = browser or _registry._active_browser
        result = _registry.close_one(target) if target else "No browser specified."
        _log(player, result)
        return result

    # ── Navigation is ALWAYS native ──────────────────────────────────────────
    # go_to / search / new_tab open the site in the user's own browser —
    # their own profile, logged-in accounts and start page; exactly as if the
    # user had opened it themselves. A controlled window with about:blank never
    # opens here. The only exception: if an automation flow is already running,
    # navigation continues in that window (so multi-step tasks aren't split).
    if action in ("go_to", "search", "new_tab"):
        if _registry.has(browser):
            sess = _registry.get(browser)
            try:
                if action == "search":
                    result = sess.run(sess.search(params.get("query", ""),
                                                  params.get("engine", "google")))
                elif action == "new_tab":
                    result = sess.run(sess.new_tab(params.get("url", "")))
                else:
                    result = sess.run(sess.go_to(params.get("url", "")))
            except concurrent.futures.TimeoutError:
                result = outcome.failed("browser_control", f"{action} took more than 60 seconds")
            except Exception as e:
                result = outcome.failed("browser_control", f"{action}: {str(e)[:200]}")
            _log(player, result)
            return result

        if action == "search":
            base    = _SEARCH_ENGINES.get(params.get("engine", "google").lower(),
                                          _SEARCH_ENGINES["google"])
            nav_url = base + quote_plus(str(params.get("query") or ""))
        else:
            nav_url = params.get("url", "").strip()

        if str(params.get("incognito", "")).lower() == "true":
            result = _open_private(nav_url, browser)
        elif action == "new_tab" and not nav_url and _OS == "Darwin":
            result = _new_tab(browser)
        else:
            result = _open_native(nav_url, browser)
        # Remembered unless it outright FAILED. `unverified` is now the normal
        # answer for a native open - the browser does not report back - and
        # treating that as a problem would stop the automation session ever
        # resuming the page the user is actually looking at.
        if nav_url and not result.startswith(f"status={outcome.FAILED} "):
            _registry.note_native_url(_normalize_url(nav_url))
        _log(player, result)
        return result

    # ── A click on the page the USER is looking at ───────────────────────────
    # Navigation opens in the user's own browser (above). Starting the
    # automation window for a click then opened a SECOND browser on the same
    # address and clicked in that one, not in the page on the screen. With no
    # automation session running, a named click goes to the visible window
    # through core/smartclick.py, which finds the link, clicks it and checks.
    if action in ("click", "smart_click") and not _registry.has(browser) \
            and not params.get("selector"):
        named = (params.get("description") or params.get("text") or "").strip()
        if named:
            from core import smartclick
            result = smartclick.click_named(named, within=params.get("within") or "",
                                            app=params.get("browser") or "")
            _log(player, result)
            return result

    # ── The page the user is looking at ──────────────────────────────────────
    # Inside the connected Chrome when there is one, else in the browser window in
    # front. "Scroll down" used to open a SECOND browser, signed in to nothing,
    # scroll there, and keep every later page in it.
    if not params.get("selector") and not _registry.has(browser):
        from core import chromelink
        result = None
        if chromelink.applies(browser or ""):
            if action in ("smart_type", "type"):
                result = chromelink.type_into((params.get("description") or "").strip(),
                                              str(params.get("text") or ""),
                                              enter=str(params.get("press_enter", "")).lower() == "true")
            elif action == "get_text":
                result = chromelink.read_page()
            elif action == "press":
                result = chromelink.press(str(params.get("key") or "Enter"))
            elif action in ("back", "forward", "reload"):
                result = chromelink.history(action)
        if result is None and _OS == "Darwin":
            result = _on_front_page(action, params, browser)
        if result is not None:
            _log(player, result)
            return result

    # ── Interactive actions (click/type/read…) ───────────────────────────────
    # These require a physically controllable browser; the automation window
    # only opens here, and as soon as it opens it goes to the user's last
    # navigated page — it doesn't sit on a blank page.
    try:
        sess = _registry.get(browser)
    except Exception as e:
        result = f"Could not start browser session: {e}"
        _log(player, result)
        return result

    try:
        last = _registry.pop_native_url()
        if last:
            try:
                sess.run(sess.go_to(last))
            except Exception as e:
                print(f"[Browser] Could not resume last page ({last}): {e}")

        if action == "click":
            result = sess.run(sess.click(params.get("selector"), params.get("text")))
        elif action == "type":
            result = sess.run(sess.type_text(
                params.get("selector"), params.get("text", ""), params.get("clear_first", True)))
        elif action == "scroll":
            result = sess.run(sess.scroll(params.get("direction", "down"), int(params.get("amount", 500))))
        elif action == "fill_form":
            result = sess.run(sess.fill_form(params.get("fields", {})))
        elif action == "smart_click":
            result = sess.run(sess.smart_click(params.get("description", "")))
        elif action == "smart_type":
            result = sess.run(sess.smart_type(params.get("description", ""), params.get("text", "")))
        elif action == "get_text":
            result = sess.run(sess.get_text())
        elif action == "get_url":
            result = sess.run(sess.get_url())
        elif action == "press":
            result = sess.run(sess.press(params.get("key", "Enter")))
        elif action == "close_tab":
            result = sess.run(sess.close_tab())
        elif action == "screenshot":
            result = sess.run(sess.screenshot(params.get("path")))
        elif action == "back":
            result = sess.run(sess.back())
        elif action == "forward":
            result = sess.run(sess.forward())
        elif action == "reload":
            result = sess.run(sess.reload())
        else:
            result = _unknown_action(action)

    except concurrent.futures.TimeoutError:
        result = outcome.failed("browser_control", f"{action} took more than 60 seconds")
    except Exception as e:
        result = outcome.failed("browser_control", f"{action}: {str(e)[:200]}")

    _log(player, result)
    return result


def _log(player, text: str):
    # ONE line, once. This printed the same string twice whenever a player was
    # attached - which is always, in the real app - and the second copy read in
    # the terminal like a second navigation. "Opened in operagx: <url>" twice in
    # a row looks exactly like the browser being opened twice, and time was
    # spent looking for a double-open that had never happened.
    print(f"[Browser] {str(text)[:80]}")


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "browser_control",
    "description": (
        "Controls the web browser and everything INSIDE a web page: open an "
        "address, search, click, type, scroll, read the page, manage tabs, go "
        "back and forward. Anything happening on a website is this tool - it "
        "reads the page itself, which nothing else in the assistant can do. "
        "NOT FOR PLAYING A VIDEO OR SONG - on YouTube too, and in Chrome or any "
        "browser: that is video_player (where='browser' for the user's own "
        "browser); it finds the video itself instead of leaving a page of "
        "results. 'close' and 'close_all' close only windows THIS tool opened; "
        "to close the user's own browser or its windows, use computer_control "
        "action='close_app'. "
        "THIS TOOL OPENS THE BROWSER ITSELF. Never call open_app for the "
        "browser first - doing both launches it twice, the second copy on a "
        "different profile with none of the user's sign-ins. 'Open Chrome and "
        "go to YouTube' is ONE call to this tool. "
        "NEVER INVENT AN ADDRESS. Only pass a url you actually know. Anything "
        "belonging to the user personally - their own channel, profile, "
        "account page, inbox or playlist - has an address you do NOT know, and "
        "guessing a path produces an error page that looks like a working one. "
        "When the exact address is not known: open the site's own address "
        "(youtube.com, instagram.com) and get to the rest with smart_click on "
        "what the page shows, or use action='search', or ask the user. A "
        "guessed path is never acceptable. "
        "CONNECTING CHROME: action='connect_chrome' lets you click, type and read inside "
        "the user's own Chrome by name, exactly. Use it when they ask to connect Chrome, "
        "or offer it once when a click on a web page failed. The user has to tick a box in "
        "Chrome; the result says what to tell them. "
        "TO CLICK OR TYPE ON A PAGE, PREFER action='smart_click' or "
        "action='smart_type' with a 'description' of what the thing SAYS on "
        "screen - the visible label, in the page's own language. They search "
        "the page by role, label, placeholder and text and find it, also on "
        "the page already open in the user's own browser, and the result says "
        "what the click changed - report that; never ask the user to check. Plain "
        "'click' with a 'selector' needs a CSS selector that is exactly right "
        "for that site's markup, which is not something to guess at; use it "
        "only when the selector is known. "
        "For a job on a page that takes several steps, do them one at a time with this "
        "tool and check each result before the next. "
        "Read the status it returns. 'done' means it was confirmed - for an "
        "open, the url reported back is the page's OWN address, so if it "
        "differs from what was asked for the site redirected and the user "
        "should be told. 'unverified' means the address was handed to a browser "
        "that does not report back: whether the page loaded, redirected or does "
        "not exist is unknown, so look with screen_process yourself before "
        "saying anything about it - never ask the user to check, and never "
        "say the page is up until you have seen it. 'failed' means it did not "
        "happen; the reason says why."
    ),
    "brief": (
        "Controls the web browser: open a URL, navigate, click, read the page."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "go_to | search | click | type | scroll | fill_form | smart_click | smart_type | get_text | get_url | press | new_tab | close_tab | screenshot | back | forward | reload | switch | list_browsers | close | close_all | connect_chrome"
            },
            "browser": {
                "type": "STRING",
                "description": "Target browser: chrome | edge | firefox | opera | operagx | brave | vivaldi | safari. Omit to use the currently active browser."
            },
            "url": {
                "type": "STRING",
                "description": "URL for go_to / new_tab action"
            },
            "query": {
                "type": "STRING",
                "description": "Search query for search action"
            },
            "engine": {
                "type": "STRING",
                "description": "Search engine: google | bing | duckduckgo | yandex (default: google)"
            },
            "selector": {
                "type": "STRING",
                "description": "CSS selector for click/type"
            },
            "text": {
                "type": "STRING",
                "description": "Text to click or type"
            },
            "description": {
                "type": "STRING",
                "description": "Element description for smart_click/smart_type"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down for scroll"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount in pixels (default: 500)"
            },
            "key": {
                "type": "STRING",
                "description": "Key name for press action (e.g. Enter, Escape, F5)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            },
            "press_enter": {
                "type": "BOOLEAN",
                "description": "smart_type: press Enter afterwards (to search or submit)"
            },
            "within": {
                "type": "STRING",
                "description": "smart_click: the heading or part of the page it is under, when several match"
            },
            "incognito": {
                "type": "BOOLEAN",
                "description": "Open in private/incognito mode"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": browser_control,
}
