"""
GIA action — open an application, and know whether it actually opened.

WHAT WAS WRONG WITH THIS FILE
    It answered "Opened Spotify." whenever its launcher returned True, and on
    Windows the launcher returned True immediately after

        subprocess.Popen(app_name, shell=True)

    which succeeds because a SHELL started — not because an application did. A
    misspelling, an app that was never installed, an installer that moved:
    every one of them produced "Opened Spotify.", said out loud, while nothing
    appeared on screen.

    The same line was also a command injection. `shutil.which(name.split(".")[0])`
    passed "notepad.exe & whoami" because `which("notepad")` succeeds, and the
    whole string then went to a shell unquoted. Verified before it was changed.

WHAT IT DOES NOW
    * No shell, anywhere. Executables are resolved to a path and started as an
      argument vector; URI schemes go through the OS handler.
    * It watches the process table for a NEW process answering to the name, and
      only says `done` when one appears. When none does, it says `unverified`
      and the assistant tells the user it could not confirm — which is true,
      and is something they can act on.
    * It answers in milliseconds and verifies behind that, so asking to open
      something no longer costs the conversation one to four seconds.

WHY IT IS NOT A LIST OF APPLICATIONS
    Nothing here knows in advance what exists. Verification asks the running
    machine what appeared; matching compares against whatever is running. The
    alias map in core/appidentity.py covers the handful of names that differ
    BETWEEN OPERATING SYSTEMS and restricts nothing — every other name falls
    through untouched, which is what makes software nobody here has heard of
    work exactly as well as the software we have.
"""
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from typing import Optional

from core import appidentity, installed_apps, outcome
from core.lazyimport import LazyModule, installed
from memory.config_manager import get_assistant_name

_PYAUTOGUI = installed("pyautogui")
pyautogui = LazyModule("pyautogui")

_SYSTEM = platform.system()          # "Windows" | "Darwin" | "Linux"

# How long to keep watching for the application to appear. Chosen from the two
# ends of the range rather than the middle: a text editor is up in a fraction
# of a second, a game launcher can take ten, and a limit that suits the first
# reports the second as broken.
_LAUNCH_TIMEOUT = 12.0
_ANSWER_WAIT    = 7.0    # how long the tool's own answer waits for the check
_RETRY_TIMEOUT  = 15.0   # the second, longer wait after relaunching

# Nothing here is a keyword list. The Start-Menu / Spotlight fallback types the
# name and presses Enter, which is what a person does, and works in every
# language the desktop is running in.
_SEARCH_SETTLE = 0.8


# ─────────────────────────────────────────────────────────────────────────────
#  Per-OS launching — no shell on any path
# ─────────────────────────────────────────────────────────────────────────────
def _from_catalog(app_name: str) -> Optional[bool]:
    """Start the program the system's own list has under this name: True
    started, False listed but would not start, None not in the list (or no
    list could be read)."""
    app = installed_apps.find(app_name)
    if app is None:
        return None
    print(f"[open_app] {app_name!r} is {app.name!r} in the system's list")
    return installed_apps.launch(app)


def _last_resort(app_name: str) -> bool:
    """The desktop's search box - ONLY when the system's list of programs
    could not be read at all. With a list, a name it does not have is not a
    program here, and the search box would turn it into a web search
    (beta 2026-10-13: Enter opened the browser on "calculatorapp.exe")."""
    if installed_apps.catalog():
        return False
    return _desktop_search(app_name)


def _desktop_search(app_name: str) -> bool:
    """Type the name into the desktop's own search and press Enter.

    The last resort, and the only one that reaches Store apps, shortcuts and
    anything else with no executable on PATH. It is also the one that cannot be
    verified from its own return value — which is fine, because nothing here is
    trusted on its own any more; the process table decides.
    """
    if not _PYAUTOGUI:
        return False
    try:
        if _SYSTEM == "Darwin":
            pyautogui.hotkey("command", "space")
        else:
            pyautogui.press("win")
        time.sleep(_SEARCH_SETTLE)
        # Characters, not US-layout key presses: pyautogui.write sends the key
        # a US keyboard would use, so on another layout "-", ":" and others
        # arrive as different characters. core/screenact types Unicode on
        # every platform, whatever the layout.
        from core import screenact
        typed = screenact.type_text(app_name)
        if not typed.ok:
            pyautogui.write(app_name, interval=0.05)
        time.sleep(_SEARCH_SETTLE)
        pyautogui.press("enter")
        return True
    except Exception as exc:
        print(f"[open_app] desktop search failed: {exc}")
        return False


def _launch_windows(app_name: str) -> bool:
    """-> was a launch REQUESTED successfully. Never 'did it open'.

    Three routes, none of them a shell:

      1. an executable on PATH, started as a one-element argument vector. The
         old code passed the raw string with shell=True, which is what let
         "notepad.exe & whoami" run two things.
      2. a URI scheme such as `ms-settings:` — handed to the OS handler with
         os.startfile, which is what the shell would have called anyway,
         without a command line for anything to be appended to.
      3. the Start Menu, typed like a person would.
    """
    resolved = shutil.which(app_name)
    if resolved:
        try:
            subprocess.Popen(
                [resolved],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as exc:
            print(f"[open_app] Popen failed for {resolved!r}: {exc}")

    # A scheme, not a path: "ms-settings:", "spotify:", "steam://run/...".
    # Checked before ":" appears anywhere else — a Windows path has one too,
    # at index 1, and that is a file, not a scheme.
    # A scheme is a letter, then letters, digits, "+", "-" or "." (RFC 3986).
    # The old test (isalnum) refused "ms-settings:" for its hyphen, so "open
    # Settings" typed the address into the Start search instead - where it
    # arrived as "sm-settings" (beta 2026-10-12).
    scheme, _, rest = app_name.partition(":")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9+.\-]+", scheme or "") and (rest or app_name.endswith(":")):
        try:
            os.startfile(app_name)               # noqa: S606 — no shell involved
            return True
        except Exception as exc:
            print(f"[open_app] startfile failed for {app_name!r}: {exc}")

    listed = _from_catalog(app_name)
    if listed is not None:
        return listed
    return _last_resort(app_name)


# What the last macOS launch attempt said when it failed — the system's own
# words ("Unable to find application named 'X'"), kept for the diagnosis.
_last_mac_error = ""


def _launch_macos(app_name: str) -> bool:
    global _last_mac_error
    for candidate in (app_name, f"{app_name}.app"):
        try:
            result = subprocess.run(
                ["open", "-a", candidate], capture_output=True, timeout=8
            )
            if result.returncode == 0:
                return True
            err = (result.stderr or b"").decode("utf-8", "replace").strip()
            if err:
                _last_mac_error = err.splitlines()[0][:200]
        except Exception as exc:
            _last_mac_error = str(exc)[:200]

    binary = shutil.which(app_name) or shutil.which(app_name.lower())
    if binary:
        try:
            subprocess.Popen(
                [binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except Exception:
            pass

    listed = _from_catalog(app_name)
    if listed is not None:
        return listed
    return _last_resort(app_name)


_LINUX_TERMINALS = [
    "x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal",
    "xterm", "lxterminal", "mate-terminal", "tilix", "alacritty", "kitty",
]


def _launch_linux(app_name: str) -> bool:
    # "terminal" means whichever one this distribution actually ships.
    if app_name in ("x-terminal-emulator", "gnome-terminal", "terminal"):
        for term in _LINUX_TERMINALS:
            path = shutil.which(term)
            if not path:
                continue
            try:
                subprocess.Popen(
                    [path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                return True
            except Exception:
                continue

    binary = (
        shutil.which(app_name)
        or shutil.which(app_name.lower())
        or shutil.which(app_name.lower().replace(" ", "-"))
        or shutil.which(app_name.lower().replace(" ", "_"))
    )
    if binary:
        try:
            subprocess.Popen(
                [binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except Exception:
            pass

    for name in (
        app_name.lower(),
        app_name.lower().replace(" ", "-"),
        app_name.lower().replace(" ", ""),
    ):
        try:
            result = subprocess.run(
                ["gtk-launch", name], capture_output=True, timeout=5
            )
            if result.returncode == 0:
                return True
        except FileNotFoundError:
            break
        except Exception:
            pass

    try:
        result = subprocess.run(
            ["xdg-open", app_name], capture_output=True, timeout=5
        )
        if result.returncode == 0:
            return True
    except Exception:
        pass

    listed = _from_catalog(app_name)
    if listed is not None:
        return listed
    return _last_resort(app_name)


_LAUNCHERS = {
    "Windows": _launch_windows,
    "Darwin": _launch_macos,
    "Linux": _launch_linux,
}


# ─────────────────────────────────────────────────────────────────────────────
#  HUD helpers — no-ops without a player, exactly as the whatsapp plugins do
# ─────────────────────────────────────────────────────────────────────────────
def _log(player, message: str) -> None:
    if player:
        try:
            player.write_log(message)
        except Exception:
            pass


def _say(player, instruction: str) -> None:
    if player and hasattr(player, "request_say"):
        try:
            player.request_say(instruction)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
#  Launch + verify, off the conversation's thread
# ─────────────────────────────────────────────────────────────────────────────
def _in_front(spoken: str) -> Optional[str]:
    """macOS: the app's name if an application answering to `spoken` is the
    one in front. A running app that `open -a` brought forward starts no new
    process, so "a new process appeared" alone missed every app that was
    already open — VS Code was on screen while this reported it was not."""
    if _SYSTEM != "Darwin":
        return None
    name, pid = appidentity.mac_frontmost()
    if not pid:
        return None
    for m in appidentity.running(spoken, include_self=True):
        # A title-only match is a window ABOUT the app (a browser tab titled
        # "Download Visual Studio Code"), not the app.
        if m.pid == pid and m.score > appidentity._TITLE_ONLY + appidentity._HAS_WINDOW:
            return m.label
    return None


def _confirm(spoken: str, before: set[int], timeout: float):
    """Wait until the app is really there: a new process answering to the name,
    or (macOS) the app in front. Returns its label, or None."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        front = _in_front(spoken)
        if front:
            return front
        appeared = appidentity.wait_for_launch(spoken, before, timeout=0.5)
        if appeared is not None:
            return appeared.label
    return None


def _diagnose(spoken: str, requested: bool) -> str:
    """Why an app did not come up, from what can actually be checked."""
    running = appidentity.running(spoken, include_self=True)
    if running:
        return (f"{spoken} is running (as {running[0].label}) but its window "
                f"could not be brought to the front - it may be minimised, on "
                f"another desktop, or still loading")
    if not requested:
        near = installed_apps.closest(spoken)
        why = (f"nothing on this system answers to the name {spoken!r}, so it "
               f"is probably not installed under that name")
        if _SYSTEM == "Darwin" and _last_mac_error:
            why += f" (macOS said: {_last_mac_error})"
        if near:
            why += f"; the closest installed programs are: {', '.join(near)}"
        return f"{spoken} could not be started - {why}"
    return (f"{spoken} was started but no window appeared within "
            f"{int(_LAUNCH_TIMEOUT + _RETRY_TIMEOUT)} seconds, even after a "
            f"second try - it may have crashed on start or be stuck loading")


class _Handover:
    """One launch's result, given exactly once: to the tool's own answer when it
    comes in time, through speech when the tool has already answered."""

    def __init__(self):
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._result = None
        self._left = False

    def give(self, result: str) -> bool:
        """True when the tool is still waiting and takes it."""
        with self._lock:
            if self._left:
                return False
            self._result = result
            self._ready.set()
            return True

    def wait(self, seconds: float) -> Optional[str]:
        self._ready.wait(seconds)
        with self._lock:
            self._left = self._result is None
            return self._result


def _launch_and_verify(player, spoken: str, launcher_name: str,
                       before: set[int], hand: _Handover) -> None:
    """The part that takes seconds. Speaks ONLY when something needs saying.

    Silence means it worked: the window is on the user's screen and a second
    announcement over the top of it is noise — the same reasoning
    whatsapp_call.py applies to a phone that is already ringing.

    Checked, then retried once, then explained: a launch that cannot be
    confirmed is tried again under every name the system knows the app by
    and given longer, and only then reported, with the reason that can be
    seen (not installed, running but hidden, started but never showed).
    """
    try:
        launcher = _LAUNCHERS[_SYSTEM]
        names = [launcher_name]
        listed = installed_apps.find(spoken)
        for alt in (spoken, getattr(listed, "name", "")):
            if alt and alt.lower() not in (n.lower() for n in names):
                names.append(alt)

        requested = launcher(names[0])
        if not requested and len(names) > 1:
            requested = launcher(names[1])

        # Refused outright (macOS: "Unable to find application"): nothing is
        # coming, so a short look instead of the full wait, and no retry.
        shown = _confirm(spoken, before, _LAUNCH_TIMEOUT if requested else 2.0)
        if shown is None and requested:
            # Second try: every name again (a launcher that "succeeded" can
            # still have opened nothing), and more time for a slow app.
            print(f"[open_app] {spoken!r} not confirmed after "
                  f"{int(_LAUNCH_TIMEOUT)}s - trying again")
            _log(player, f"{get_assistant_name()}: {spoken} not up yet - trying again…")
            for name in names:
                if launcher(name):
                    requested = True
                    break
            shown = _confirm(spoken, before, _RETRY_TIMEOUT)

        if shown is not None:
            _log(player, f"{get_assistant_name()}: {shown} is open.")
            if hand.give(outcome.done("open_app", app=spoken, opened=shown, verified=True)):
                return
            # The user heard "opening"; now confirm it, so the task ends with
            # a "done" rather than silence.
            _say(player, "Tell the user, in one short sentence in their own "
                         f"language: done - {shown} is open.")
            return

        trouble = _diagnose(spoken, requested) + ". It is NOT open"
        _log(player, f"{get_assistant_name()}: {trouble}")
        if hand.give(outcome.failed("open_app", trouble, app=spoken)):
            return
        _say(player, "Tell the user, in one short sentence in their own "
                     f"language: {trouble}")
    except Exception as exc:
        print(f"[open_app] {type(exc).__name__}: {exc}")
        if hand.give(outcome.failed("open_app", f"{exc}", app=spoken)):
            return
        _say(player, "Tell the user, in one short sentence in their own "
                     f"language: opening {spoken} failed - {exc}")


# ─────────────────────────────────────────────────────────────────────────────
#  Entry point
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
#  Open a file or folder IN an application ("open U project in VS Code")
# ─────────────────────────────────────────────────────────────────────────────
# open_app used to have no way to hand a path to the program, so the model
# improvised with clicks and Open-Folder dialogs, failed, and finally offered
# to restart the computer. This opens the path directly and confirms it from
# the program's own window titles.
_PATH_CONFIRM_S = 6.0      # waited for before answering
_PATH_RETRY_S   = 12.0     # the background second try
_SEARCH_ROOTS = ("Desktop", "Documents", "Downloads", "")


def _fold_name(text: str) -> str:
    """Case, spaces and punctuation removed - letters of ANY script kept, so a
    Hindi folder name is not folded to nothing (and then matched by anything)."""
    import unicodedata
    t = unicodedata.normalize("NFKC", text or "").casefold()
    # Letters, digits and combining marks (Devanagari vowel signs are marks;
    # dropping them would make different words fold the same).
    return "".join(c for c in t if unicodedata.category(c)[0] in "LNM")


def _resolve_path(raw: str):
    """(Path, "") for an existing file or folder, else (None, why).

    Accepts a full path, ~, or just a name said aloud ("U Project", "my
    tracker folder"), looked up in Desktop, Documents, Downloads and home,
    ignoring case, spaces and punctuation."""
    from pathlib import Path
    raw = (raw or "").strip().strip('"\'')
    if not raw:
        return None, "no file or folder was given"
    p = Path(os.path.expanduser(raw))
    # Only a full path or ~ is taken as it stands. A bare or relative name is
    # looked up in the usual places: taken relative to the working directory
    # (this program's own folder) "reports" opened GIA's reports, not the
    # user's ~/Desktop/reports.
    if p.is_absolute() and p.exists():
        p = p.resolve()
        # The name as it is on disk: macOS matches "U Project" to "U project".
        try:
            for e in p.parent.iterdir():
                if e.name.lower() == p.name.lower():
                    return e, ""
        except Exception:
            pass
        return p, ""
    name = p.name or raw
    want = _fold_name(name)
    home = Path.home()
    roots = [home / r if r else home for r in _SEARCH_ROOTS]
    # "GIA-AI/README.md": a path below one of the usual places.
    if not p.is_absolute() and len(p.parts) > 1:
        for root in roots:
            cand = root / p
            if cand.exists():
                return _resolve_path(str(cand))
    if p.parent != Path(".") and p.parent.exists():
        roots.insert(0, p.parent)
    exact, partial, seen = [], [], []
    for root in roots:
        try:
            entries = list(root.iterdir())
        except Exception:
            continue
        for e in entries:
            if e.name.startswith("."):
                continue
            seen.append(e.name)
            f = _fold_name(e.name)
            f_stem = _fold_name(e.stem)
            if not f:
                continue
            if want and (f == want or f_stem == want):
                exact.append(e)
            elif want and len(want) >= 4 and (want in f or f in want):
                partial.append(e)
    for found in (exact, partial):
        uniq = list(dict.fromkeys(x.resolve() for x in found))
        if len(uniq) == 1:
            return uniq[0], ""
        if len(uniq) > 1:
            return None, ("several match: " + "; ".join(str(u) for u in uniq[:5])
                          + " - ask the user which one")
    import difflib
    near = difflib.get_close_matches(name, seen, n=4, cutoff=0.5)
    return None, (f"no file or folder called {name!r} was found on the Desktop, "
                  f"in Documents, Downloads or the home folder"
                  + (f"; closest names: {', '.join(near)}" if near else ""))


def _editor_cli(app_name: str) -> Optional[str]:
    """The command-line launcher of an editor that has one (VS Code's `code`,
    Cursor's `cursor`...). It opens a folder reliably and can list windows."""
    from pathlib import Path
    folded = _fold_name(app_name)
    names = {"visualstudiocode": "code", "vscode": "code", "code": "code",
             "cursor": "cursor", "windsurf": "windsurf",
             "visualstudiocodeinsiders": "code-insiders"}
    cli = names.get(folded)
    if not cli:
        return None
    found = shutil.which(cli)
    if found:
        return found
    if _SYSTEM == "Darwin":
        listed = (installed_apps.find(appidentity.launcher_name(app_name))
                  or installed_apps.find(app_name))
        bundle = getattr(listed, "launch", "") or ""
        if bundle.endswith(".app"):
            cand = Path(bundle) / "Contents" / "Resources" / "app" / "bin" / cli
            if cand.exists():
                return str(cand)
    if _SYSTEM == "Windows":
        local = os.environ.get("LOCALAPPDATA", "")
        cand = Path(local) / "Programs" / "Microsoft VS Code" / "bin" / "code.cmd"
        if cli == "code" and cand.exists():
            return str(cand)
    return None


def _app_window_titles(app_name: str, cli: Optional[str]) -> list[str]:
    """Titles of the application's windows, from the editor itself when it can
    say (no permission needed), else from the window list."""
    titles: list[str] = []
    if cli:
        try:
            r = subprocess.run([cli, "--status"], capture_output=True, text=True,
                               timeout=5)
            titles += re.findall(r"window \[\d+\] \((.*)\)", r.stdout or "")
        except Exception as exc:
            print(f"[open_app] {cli} --status: {exc}")
    try:
        from core import screenview
        pids = {m.pid for m in appidentity.running(app_name, include_self=True)}
        for pid, _proc, title in screenview.front_windows(40):
            if pid in pids and title:
                titles.append(title)
    except Exception:
        pass
    return list(dict.fromkeys(titles))


def _title_parts(title: str) -> list[str]:
    return [_fold_name(x) for x in re.split(r"\s+[—–\-|]\s+", title or "")]


def _shows(titles: list[str], target) -> bool:
    """A window title has the target as a whole part: "readme.md — NeuGo",
    "Welcome — U project". Whole parts, because a substring let a folder
    called "code" match every "… — Visual Studio Code" window. The name
    without its extension counts too (Pages and Word drop it)."""
    names = {_fold_name(target.name), _fold_name(target.stem)} - {""}
    return any(names & set(_title_parts(t)) for t in titles)


def _open_path_once(app_name: str, target, cli: Optional[str], first: bool,
                    new_window: bool = True) -> bool:
    """Hand the path to the program. First try its own CLI when it has one,
    the second try the other way round.

    A folder goes to a NEW window: handed over plainly, VS Code can put it in
    the window the user is working in and their project disappears from the
    screen. A folder already open is only brought forward."""
    ways = []
    if cli:
        ways.append([cli] + (["--new-window"] if new_window and target.is_dir()
                             else []) + [str(target)])
    if _SYSTEM == "Darwin":
        ways.append(["open", "-a", appidentity.launcher_name(app_name), str(target)])
    elif _SYSTEM == "Linux":
        ways.append([appidentity.launcher_name(app_name), str(target)])
    if not first:
        ways.reverse()
    for argv in ways:
        try:
            r = subprocess.run(argv, capture_output=True, timeout=10)
            if r.returncode == 0:
                return True
            print(f"[open_app] {argv[0]} -> {r.returncode}: "
                  f"{(r.stderr or b'')[:160]!r}")
        except Exception as exc:
            print(f"[open_app] {argv[0]} failed: {exc}")
    return False


def _wait_shows(app_name, target, cli, seconds) -> tuple[bool, list[str]]:
    deadline = time.monotonic() + seconds
    titles: list[str] = []
    while True:
        titles = _app_window_titles(app_name, cli)
        if _shows(titles, target):
            return True, titles
        if time.monotonic() >= deadline:
            return False, titles
        time.sleep(0.6)


def _open_path(player, spoken: str, raw_path: str) -> str:
    target, why = _resolve_path(raw_path)
    if target is None:
        return outcome.failed("open_app", why, app=spoken, path=raw_path)
    cli = _editor_cli(spoken)
    if not cli and _SYSTEM == "Windows":
        return outcome.failed(
            "open_app", f"opening a file or folder inside {spoken} is not "
            f"supported on Windows unless it has a command-line launcher",
            app=spoken, path=str(target))
    kind = "folder" if target.is_dir() else "file"
    _log(player, f"{get_assistant_name()}: Opening {target.name} in {spoken}…")
    already = _shows(_app_window_titles(spoken, cli), target)
    _open_path_once(spoken, target, cli, first=True, new_window=not already)
    ok, titles = _wait_shows(spoken, target, cli, _PATH_CONFIRM_S)
    if ok:
        _log(player, f"{get_assistant_name()}: {target.name} is open in {spoken}.")
        return outcome.done("open_app", app=spoken, opened=kind, path=str(target),
                            window=next(t for t in titles
                                        if _shows([t], target)),
                            verified=True)

    def _second_try():
        _open_path_once(spoken, target, cli, first=False, new_window=not already)
        ok2, titles2 = _wait_shows(spoken, target, cli, _PATH_RETRY_S)
        if ok2:
            _log(player, f"{get_assistant_name()}: {target.name} is open in {spoken}.")
            _say(player, "Tell the user, in one short sentence in their own "
                         f"language: done - the {kind} {target.name} is now open "
                         f"in {spoken}.")
            return
        shown = ", ".join(titles2[:4]) or "no window title could be read"
        trouble = (f"the {kind} {target.name} did NOT open in {spoken} after two "
                   f"tries; its windows show: {shown}")
        _log(player, f"{get_assistant_name()}: {trouble}")
        _say(player, "Tell the user, in one short sentence in their own "
                     f"language: {trouble}. Do not offer to restart the computer.")

    threading.Thread(target=_second_try, daemon=True,
                     name=f"open-app-path-{target.name[:20]}").start()
    return outcome.started("open_app", app=spoken, path=str(target))


def open_app(parameters=None, response=None, player=None,
             session_memory=None) -> str:
    spoken = ((parameters or {}).get("app_name") or "").strip()
    if not spoken:
        return outcome.failed("open_app", "no application name was given")
    raw_path = ((parameters or {}).get("path") or "").strip()
    if raw_path:
        try:
            return _open_path(player, spoken, raw_path)
        except Exception as exc:
            return outcome.failed("open_app", f"opening {raw_path} failed: {exc}",
                                  app=spoken)

    if _SYSTEM not in _LAUNCHERS:
        return outcome.failed(
            "open_app", f"this operating system ({_SYSTEM}) is not supported",
            app=spoken,
        )

    # Already open? Then there is nothing to launch and nothing to wait for,
    # and saying so is more useful than a second copy. This is also the one
    # branch that can answer `done` immediately, because the evidence is
    # already in hand rather than somewhere in the next ten seconds.
    #
    # include_self, unlike the close path, and for the opposite reason. There
    # the assistant's own processes must never be a TARGET; here the question
    # is only "is this already running", and it is already running whether the
    # process belongs to us or not. Without this, asking to open the very
    # application the assistant lives inside reports `started` and goes off to
    # launch a second copy of it — seen exactly that way, against a packaged
    # build whose siblings the close guard had just learnt to protect.
    if not _startable(appidentity.launcher_name(spoken)) and not _startable(spoken):
        # No spelling of it is installed: the name may be in another language
        # than the system's, or a description. The system's own list decides,
        # before anything is looked for or started under the wrong name.
        meant = installed_apps.find_by_meaning(spoken)
        if meant is not None:
            print(f"[open_app] {spoken!r} means {meant.name!r} on this system")
            spoken = meant.name
    listed = installed_apps.find(spoken)
    if listed is not None and _SYSTEM == "Windows":
        # Its window on the taskbar, minimised or behind others, by the name
        # the system shows for it: a store app's window belongs to the frame
        # host, not to its own process, so raising the process missed a
        # minimised Settings (2026-10-13). Checked: done only when in front.
        try:
            from core import screenact
            raised = screenact._from_taskbar(listed.name)
        except Exception:
            raised = None
        if raised is not None and raised.ok:
            _log(player, f"{get_assistant_name()}: {listed.name} brought to the front.")
            return _then_screen_agent(outcome.done(
                "open_app", app=spoken, matched=listed.name,
                already_running=True, focused=True, verified=True))
    existing = appidentity.running(spoken, include_self=True)
    if existing and listed is not None:
        # The system lists a program by this name, so "already running" means
        # THAT program's process - not any window whose title has the words in
        # it. Measured: "system settings" found a browser tab titled "system
        # settings - Search" and brought the browser forward.
        variants = appidentity.spelling_variants(spoken)
        existing = [m for m in existing
                    if any(appidentity._score(q, m.name, []) > 0 for q in variants)]
    if existing:
        best = existing[0]
        # ALREADY RUNNING IS NOT ALREADY DONE.
        #
        # This branch used to report "it was already open" and stop. That is
        # true and useless: an application running behind three other windows
        # is not on the user's screen, nothing changed when they asked, and
        # from where they are sitting the assistant did not open anything.
        # Reported as a bug in exactly those words — "it does not even open
        # applications" — with WhatsApp and Edge both running in the tray.
        #
        # Clicking a taskbar icon for a running app raises its window. So does
        # this. When there is no window to raise — a background service, or an
        # app that has gone to the tray — focus() says so and the launcher runs
        # below, which is what brings a tray app back.
        # Try every candidate, not just the best-scoring one.
        #
        # A modern application is many processes and only one of them owns the
        # window. Ranking puts the exact name match first, and on Windows that
        # is routinely a background service: measured here, `WhatsApp` and
        # `msedge` both scored 100 on processes with no window at all, so
        # focusing "the best match" focused nothing and the branch gave up.
        #
        # Store apps are the harder half of the same thing — their window
        # belongs to ApplicationFrameHost, not to the app's own process — which
        # is why failing all of these falls through to the launcher rather than
        # reporting failure. Typing the name into the Start Menu raises a
        # running Store app, and that is the path that ends up serving them.
        # macOS checks each raise (_front_or_not_mac), so try fewer there:
        # helper processes share the name and none of them has the window.
        for candidate in existing[:3 if _SYSTEM == "Darwin" else 8]:
            if appidentity.focus(candidate) and _front_or_not_mac(spoken):
                _log(player, f"{get_assistant_name()}: {candidate.label} brought to the front.")
                return _then_screen_agent(outcome.done(
                    "open_app", app=spoken, matched=candidate.label,
                    already_running=True, focused=True, verified=True,
                ))
        print(f"[open_app] {best.label} is running but no window could be "
              f"raised — launching it instead, which is what brings back an "
              f"app that is only in the tray.")

    launcher_name = appidentity.launcher_name(spoken)
    if not _startable(launcher_name) and not _startable(spoken):
        # Said now, not twelve seconds later: the caller (a person, or the
        # screen agent deciding its next step) can choose a listed program
        # or another way at once.
        near = installed_apps.closest(spoken)
        return outcome.failed(
            "open_app", f"no program called {spoken!r} is installed here"
            + (f"; the closest names the system lists: {', '.join(near)}" if near else "")
            # Measured: asked for "Not Defteri" (Notepad's Turkish name) on an
            # English Windows, the model opened OneNote from this list and
            # said it had opened Notepad (2026-10-14).
            + ". Never open a different program instead. If the user named it in "
              "their own language, try once more with the name the program has "
              "on this system (usually its English name); otherwise tell the user",
            app=spoken)
    before = appidentity.snapshot()
    _log(player, f"{get_assistant_name()}: Opening {spoken}…")

    hand = _Handover()
    threading.Thread(
        target=_launch_and_verify,
        args=(player, spoken, launcher_name, before, hand),
        daemon=True, name=f"open-app-{spoken[:20]}",
    ).start()
    # Most programs are up within a few seconds. Waiting for that means the next
    # step ("...and then type hello") starts with the program really there, and
    # the answer is a fact. A slow one is still reported when it is known.
    result = hand.wait(_ANSWER_WAIT)
    if result is not None:
        return _then_screen_agent(result) if result.startswith("status=done") else result

    # Facts, not a sentence. Handing the model a finished English sentence is
    # an invitation to repeat it verbatim — whatsapp_call.py has the receipt:
    # a request made in Turkish came back in English, padded with an offer
    # nobody had made. The model writes the sentence, in the user's language.
    return _then_screen_agent(outcome.started("open_app", app=spoken))


def _front_or_not_mac(spoken: str) -> bool:
    """After focus(): on macOS confirm the app really came to the front (the
    request can succeed and change nothing). Elsewhere focus() checks itself."""
    if _SYSTEM != "Darwin":
        return True
    for _ in range(6):
        if _in_front(spoken):
            return True
        time.sleep(0.25)
    return False


def _startable(name: str) -> bool:
    """Can this name be started at all: on the PATH, a URI scheme, in the
    system's list of programs - or no list could be read (then the desktop's
    search is tried, as before)."""
    if not name:
        return False
    if shutil.which(name):
        return True
    scheme, _, rest = name.partition(":")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9+.\-]+", scheme or "") and (rest or name.endswith(":")):
        return True
    if _SYSTEM == "Linux" and name in ("x-terminal-emulator", "gnome-terminal", "terminal"):
        return True
    if _SYSTEM == "Darwin":
        return True                    # `open -a` knows names the folders do not show
    return not installed_apps.catalog() or installed_apps.find(name) is not None


def _then_screen_agent(result: str) -> str:
    """In the product, what comes after an open. "Open Blender and add a
    cylinder" went here, Blender opened, and the turn ended with nothing added
    (beta 2026-10-12); the work inside a program is the screen agent's."""
    try:
        from core import edition
        if not edition.is_product():
            return result
    except Exception:
        return result
    return (f"{result} -- If the user asked only to open it, say it is opening. If they "
            f"asked for ANYTHING more in it (add, make, change, find, show how...), call "
            f"screen_agent NOW, in this same turn, with the whole task: it waits for the "
            f"program, looks at the screen and keeps going until the task is done.")


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "open_app",
    # The long description carries the launch-reporting protocol as well;
    # that rule now lives once in prompt.txt [EXECUTION], so this keeps only
    # what decides BETWEEN tools — which is the browser trap, measured to
    # produce a second Chrome profile and a "Who's using Chrome?" picker.
    "brief": ("Opens an application on this computer, optionally with a file or "
              "folder in it (path: 'open U project in VS Code'), and confirms "
              "it. Nothing else inside the app. A web page or anything in the browser is browser_control "
              "alone; opening the browser here first launches it twice. To CLOSE "
              "an app use computer_control with action='close_app'."),
    "description": (
        "Opens an application on this computer — and only that. Use it when "
        "the user wants a program opened and nothing more. When they also want "
        "something DONE in it after it opens (add a cube in Blender, make a "
        "playlist, change a setting, show them how to do something there), that "
        "is NOT this tool: call screen_agent once with the whole request — it "
        "opens the program itself and then does the rest by looking at the "
        "screen. Put the application's name in 'app_name' exactly as the user "
        "said it. To open a FILE or FOLDER in a program (a project in VS Code, a "
        "document in Word), give it in 'path' - never click through Open "
        "dialogs for that. "
        "It waits for the program and checks it: status=done means it is open. "
        "status=started means it is slow and still being checked - say only that "
        "it is opening; you will be told separately how it ended. Never say you opened "
        "something without calling this tool. "
        "To CLOSE an application use computer_control with action='close_app', "
        "not this tool. "
        "DO NOT use this tool to reach a WEB PAGE. 'open Chrome and go to "
        "YouTube', 'open YouTube', 'search the web' are all browser_control "
        "alone - it opens the browser itself. Calling open_app for the browser "
        "first and browser_control after it launches the browser TWICE, the "
        "second copy on a different profile, which is what puts a 'Who's using "
        "Chrome?' picker on the screen. Use this tool only when the user wants "
        "the application and nothing in it."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "app_name": {
                "type": "STRING",
                "description": (
                    "The application's REAL name, not the user's shorthand. "
                    "Expand abbreviations and nicknames before passing them: "
                    "'wp' or 'whats' is 'WhatsApp', 'ig' is 'Instagram', 'vs "
                    "code' is 'Visual Studio Code'. A two-letter fragment "
                    "matches the wrong program - 'wp' finds WPS Office. A name "
                    "said in the user's language is the program's own name on "
                    "this system - usually its English name - not a translation "
                    "of it. Any application on the machine works; there is no "
                    "fixed list."
                ),
            },
            "path": {
                "type": "STRING",
                "description": (
                    "Optional. A file or folder to open IN the application - "
                    "'open the U project folder in VS Code' is app_name='Visual "
                    "Studio Code', path='U project'. A full path, ~/..., or just "
                    "the name the user said; it is looked up on the Desktop, in "
                    "Documents, Downloads and the home folder. Use this instead "
                    "of clicking through Open dialogs. The result is checked "
                    "against the program's window titles."
                ),
            },
        },
        "required": ["app_name"],
    },
    "handler": open_app,
}
