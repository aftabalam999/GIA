import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from core import chatsend, outcome
from core.handover import Handover
from core.lazyimport import LazyModule, installed

# Imported on first USE, not at launch — see core/lazyimport.py. PAUSE is 0.06
# here rather than computer_control's 0.05, as it always was: typing into
# somebody else's chat window wants a little more room than a hotkey does.
_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module) -> None:
    module.FAILSAFE = True
    module.PAUSE    = 0.06


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

def _get_os() -> str:
    try:
        cfg = json.loads(
            (_base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8")
        )
        return cfg.get("os_system", "windows").lower()
    except Exception:
        return "windows"


def _require_pyautogui():
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def _paste_text(text: str) -> None:
    _require_pyautogui()

    os_name = _get_os()
    paste_hotkey = ("command", "v") if os_name == "mac" else ("ctrl", "v")

    if _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.15)
        pyautogui.hotkey(*paste_hotkey)
        time.sleep(0.1)
    else:
        pyautogui.write(text, interval=0.03)


def _open_app(app_name: str) -> bool:
    _require_pyautogui()
    os_name = _get_os()

    try:
        if os_name == "windows":
            pyautogui.press("win")
            time.sleep(0.5)
            _paste_text(app_name)
            time.sleep(0.6)
            pyautogui.press("enter")
            time.sleep(2.5)
            return True

        elif os_name == "mac":
            result = subprocess.run(
                ["open", "-a", app_name],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            if result.returncode != 0:
                result = subprocess.run(
                    ["open", "-a", f"{app_name}.app"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
            time.sleep(2.5)
            return result.returncode == 0

        else: 
            launched = False
            for launcher in [
                ["gtk-launch", app_name.lower()],
                [app_name.lower()],
            ]:
                try:
                    subprocess.Popen(
                        launcher,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched = True
                    break
                except FileNotFoundError:
                    continue
            time.sleep(2.5)
            return launched

    except Exception as e:
        print(f"[SendMessage] ⚠️ Could not open {app_name}: {e}")
        return False


def _open_browser_url(url: str) -> bool:
    import webbrowser
    try:
        webbrowser.open(url)
        time.sleep(4.0) 
        return True
    except Exception as e:
        print(f"[SendMessage] ⚠️ Could not open browser: {e}")
        return False

class _AppUI:
    """One chat application, for core/chatsend.py: how to open it, search it,
    look at it and type into it. It decides nothing about who gets a message."""

    searches = True

    def __init__(self, name: str, find: str = "f"):
        self.name = name
        self._find = find           # Cmd/Ctrl + this opens the search for a person
        self._shot = None

    # -- the window -----------------------------------------------------------
    def open(self) -> tuple[bool, str]:
        from core import screenact
        ok, why = screenact.available()
        if not ok:
            return False, f"this computer does not let GIA type into other apps: {why}"
        if not _open_app(self.name):
            return False, f"{self.name} could not be opened - it may not be installed"
        for _ in range(20):
            if self.in_front():
                time.sleep(0.6)         # its window is up; let it draw
                return True, ""
            time.sleep(0.4)
        return False, f"{self.name} did not come to the front"

    def _owner(self) -> str:
        return self.name

    def in_front(self) -> bool:
        from core import appidentity, screenview
        try:
            pid = appidentity.mac_frontmost()[1] if sys.platform == "darwin" \
                else screenview._foreground()[2]
            # A match on a window TITLE alone is not the app: a browser tab
            # called "WhatsApp Web help" is a browser.
            return bool(pid) and any(
                m.pid == pid and m.score > appidentity._TITLE_ONLY + appidentity._HAS_WINDOW
                for m in appidentity.running(self._owner(), include_self=True))
        except Exception as e:
            print(f"[SendMessage] front window unknown: {e}")
            return False

    def wait(self, seconds: float) -> None:
        time.sleep(seconds)

    # -- looking --------------------------------------------------------------
    def read(self, prompt: str) -> dict | None:
        """The app's own window, not the whole screen: larger text to read, and
        nothing else the user has open is sent along."""
        from core import screenview, smartclick
        try:
            _app, _title, pid, handle = screenview._foreground()
            l, t, w, h = screenview._foreground_rect(
                handle, pid, screenview._physical_to_logical())
            if not self.in_front() or w < 200 or h < 200:
                return None
            image, area, px = screenview.capture(
                {"left": int(l), "top": int(t), "width": int(w), "height": int(h)})
        except Exception as e:
            print(f"[SendMessage] could not look at {self.name}: {e}")
            return None
        self._shot = smartclick._Shot(image, area, px)
        return smartclick._ask_vision([image], prompt)

    # -- acting ---------------------------------------------------------------
    def search(self, name: str, replace: bool = False) -> None:
        from core import keys
        cmd = "command" if _get_os() == "mac" else "ctrl"
        if replace:
            keys.hotkey(cmd, "a")
        else:
            keys.hotkey(cmd, self._find)
            time.sleep(0.5)
        _paste_text(name)

    def click(self, box) -> bool:
        from core import smartclick
        point = smartclick.box_to_point(box, self._shot) if self._shot and box else None
        if not point or not self.in_front():
            return False
        pyautogui.click(*point)
        return True

    def paste(self, text: str) -> None:
        _paste_text(text)

    def enter(self) -> None:
        pyautogui.press("enter")


class _WebUI(_AppUI):
    """A chat site in the user's browser. Its own steps lead to the
    conversation; what is then open is read like any other before sending."""

    searches = False

    def __init__(self, name: str, url: str, steps, receiver: str):
        super().__init__(name)
        self._url, self._steps, self._receiver = url, steps, receiver

    def _owner(self) -> str:
        from actions import browser_control
        key = browser_control._detect_default_browser()
        return browser_control._MAC_APP_NAMES.get(key, key)

    def open(self) -> tuple[bool, str]:
        from core import screenact
        ok, why = screenact.available()
        if not ok:
            return False, f"this computer does not let GIA type into other apps: {why}"
        if not _open_browser_url(self._url) or not self.in_front():
            return False, f"{self.name} could not be opened in the browser"
        self._steps(self._receiver)
        return True, ""


def _desktop_send(app_name: str, receiver: str, message: str) -> str:
    """Every desktop chat app. It used to be keystrokes with sleeps between
    them, Enter included, without looking once; see core/chatsend.py."""
    find = {"slack": "k", "discord": "k"}.get(app_name.lower(), "f")
    return chatsend.deliver(_AppUI(app_name, find), receiver, message)

def _send_whatsapp(receiver: str, message: str) -> str:
    """WhatsApp goes through the verified driver when there is one.

    plugins/_whatsapp_core.py already drives WhatsApp properly for the calling
    plugins: it finds the real window, opens the conversation, checks the
    conversation is the right person's, types, and confirms the box emptied
    before it says "sent". Using it here costs nothing and removes the one
    failure that matters — a message reported as delivered that never left.

    The screen path (core/chatsend.py: it reads the open conversation before it
    sends) is the fallback for a machine where the driver cannot run at all (the plugin file removed, a missing dependency, no WhatsApp).
    But once the driver HAS run, its answer stands: falling back after it
    refused to send is how a message ends up typed into the wrong
    conversation, which is worse than not sending it.
    """
    try:
        from plugins import _whatsapp_core as wa
    except Exception as e:
        print(f"[SendMessage] WhatsApp driver unavailable ({e}) — using the screen instead.")
        return _desktop_send("WhatsApp", receiver, message)

    try:
        transport, why = wa.get()
    except Exception as e:
        print(f"[SendMessage] WhatsApp driver failed to start ({e}) — using the screen instead.")
        return _desktop_send("WhatsApp", receiver, message)

    if transport is None:
        print(f"[SendMessage] {why} — using the screen instead.")
        return _desktop_send("WhatsApp", receiver, message)

    sent, failure = transport.send_message_to(receiver, message)
    if sent:
        # The one platform that can say `done`: the driver opened the
        # conversation, proved it was the right person's, typed, and confirmed
        # the box emptied.
        return outcome.done("send_message", platform="WhatsApp",
                            to=receiver, verified=True)
    return outcome.failed("send_message", failure,
                          platform="WhatsApp", to=receiver)

def _send_telegram(receiver: str, message: str) -> str:
    return _desktop_send("Telegram", receiver, message)

def _send_signal(receiver: str, message: str) -> str:
    return _desktop_send("Signal", receiver, message)


def _send_discord(receiver: str, message: str) -> str:
    return _desktop_send("Discord", receiver, message)


def _send_slack(receiver: str, message: str) -> str:
    return _desktop_send("Slack", receiver, message)


def _send_instagram(receiver: str, message: str) -> str:
    def steps(name: str) -> None:
        _paste_text(name)
        time.sleep(1.5)
        pyautogui.press("down")
        time.sleep(0.3)
        pyautogui.press("enter")
        time.sleep(0.4)
        for _ in range(4):
            pyautogui.press("tab")
            time.sleep(0.15)
        pyautogui.press("enter")
        time.sleep(2.0)
    return chatsend.deliver(_WebUI("Instagram", "https://www.instagram.com/direct/new/",
                                   steps, receiver), receiver, message)


def _send_messenger(receiver: str, message: str) -> str:
    def steps(name: str) -> None:
        from core import keys
        keys.hotkey("command" if _get_os() == "mac" else "ctrl", "k")
        time.sleep(0.5)
        _paste_text(name)
        time.sleep(1.5)
        pyautogui.press("down")
        time.sleep(0.3)
        pyautogui.press("enter")
        time.sleep(1.0)
    return chatsend.deliver(_WebUI("Messenger", "https://www.messenger.com/",
                                   steps, receiver), receiver, message)


_PLATFORM_MAP = [
    ({"whatsapp", "wp", "wapp"},              _send_whatsapp),
    ({"telegram", "tg"},                      _send_telegram),
    ({"instagram", "ig", "insta"},            _send_instagram),
    ({"signal"},                               _send_signal),
    ({"slack"},                                _send_slack),
    ({"discord"},                              _send_discord),
    ({"messenger", "facebook", "fb"},         _send_messenger),
]


def _resolve_platform(platform_str: str):
    key = platform_str.lower().strip()
    for keywords, handler in _PLATFORM_MAP:
        if any(k in key for k in keywords):
            return handler
    return lambda r, m: _desktop_send(platform_str.strip().title(), r, m)


def send_message(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params       = parameters or {}
    receiver     = params.get("receiver", "").strip()
    message_text = params.get("message_text", "").strip()
    platform     = str(params.get("platform") or "").strip()

    if not receiver:
        return outcome.failed("send_message", "no recipient was given")
    if not message_text:
        return outcome.failed("send_message", "no message text was given",
                              to=receiver)
    if not platform:
        # It used to be WhatsApp whenever nobody said.
        return outcome.ask("send_message", "which app should it go through?", to=receiver)
    if not _PYAUTOGUI:
        return outcome.failed(
            "send_message",
            "PyAutoGUI is not installed, so the desktop cannot be driven - "
            "run: pip install pyautogui",
            to=receiver, platform=platform,
        )

    # The same words to the same person again within moments is nearly always a
    # retry after an unclear answer, and it would arrive twice.
    key = (platform.lower(), receiver.casefold(), message_text)
    again = str(params.get("send_again", "")).lower() in ("true", "1", "yes")
    with _recent_lock:
        last = _recent.get(key)
        if last and time.monotonic() - last < _REPEAT_WINDOW_S and not again:
            return outcome.ask(
                "send_message", f"this exact message was just sent to {receiver}, or may "
                f"have been - send it a second time?", platform=platform, to=receiver)

    print(f"[SendMessage] 📨 {platform} → {receiver} ({len(message_text)} characters)")
    if player:
        player.write_log(f"[msg] {platform} → {receiver}")

    hand = Handover()
    threading.Thread(
        target=_send_and_report,
        args=(player, platform, receiver, message_text, key, hand),
        daemon=True, name="send-message",
    ).start()
    # Waited for: opening the chat, reading whose it is and seeing the message
    # arrive takes several seconds, and until then there is nothing true to say.
    # It also keeps the next step from taking the window away half way.
    result = hand.wait(_ANSWER_WAIT_S)
    return result or outcome.started("send_message", platform=platform, to=receiver)


_ANSWER_WAIT_S = 45.0
_REPEAT_WINDOW_S = 180.0
_recent: dict[tuple, float] = {}
_recent_lock = threading.Lock()
_one_at_a_time = threading.Lock()       # two would type into each other's window


def _send_and_report(player, platform: str, receiver: str, message_text: str,
                     key: tuple, hand: Handover) -> None:
    """Do the sending, then say what actually happened — including when it did
    not happen, and including when nobody can tell."""
    try:
        with _one_at_a_time:
            result = _resolve_platform(platform)(receiver, message_text)
    except Exception as exc:
        print(f"[SendMessage] {type(exc).__name__}: {exc}")
        # Where it stopped is not known, so neither is whether Enter was pressed.
        result = outcome.unverified(
            "send_message", f"it stopped with an error ({type(exc).__name__}: {exc}), so it is "
            f"not known whether the message went. Do not send it again",
            to=receiver, platform=platform)

    # A prefix test on a fixed vocabulary, not a search for the word "sent".
    verified = result.startswith(f"status={outcome.DONE} ")
    if verified or result.startswith(f"status={outcome.UNVERIFIED} "):
        with _recent_lock:
            _recent[key] = time.monotonic()

    # The status line goes to the TERMINAL; the activity log is for the
    # conversation and for things that went wrong.
    print(f"[SendMessage] {'✅' if verified else '⚠️'} {result[:200]}")
    if player and outcome.is_problem(result):
        player.write_log(f"[msg] the message to {receiver} was not confirmed — "
                         f"see the terminal")
    if hand.give(result):
        return                      # the tool's own answer carries it

    if player and hasattr(player, "request_say"):
        try:
            player.request_say(
                "Tell the user, in one or two short sentences in their own "
                "language, exactly what this says happened, or put its question "
                "to them. If it says the message was not sent or not confirmed, "
                "say that plainly rather than claiming it was sent: " + result
            )
        except Exception:
            pass


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "send_message",
    "description": (
        "Sends a text message to a person in WhatsApp, Slack, Telegram or another "
        "messaging app on this computer. Give 'receiver' exactly as the user named "
        "them; never complete a name or choose between people yourself. Write "
        "'message_text' in the language the message should be in, exactly what they "
        "asked to be said. "
        "It opens the conversation, reads whose it is and what is in the box BEFORE "
        "sending, and looks again afterwards; this takes some seconds. status=done: it "
        "was seen in that conversation - say who it went to, using 'to'. status=ask: "
        "nothing was sent; put the question to the user, then call again with the name "
        "they choose. status=failed: nothing was sent; say why. status=unverified: it "
        "may have gone - never send it again by yourself."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "receiver": {
                "type": "STRING",
                "description": "Recipient contact name"
            },
            "message_text": {
                "type": "STRING",
                "description": "The message to send"
            },
            "platform": {
                "type": "STRING",
                "description": "The app the user named, in this request or earlier: WhatsApp, Slack, Telegram, Signal, Discord, Instagram, Messenger. LEAVE IT OUT when they named none - do not pick one for them; the tool then asks."
            },
            "send_again": {
                "type": "BOOLEAN",
                "description": "true only after the user said to send the same message a second time"
            }
        },
        "required": [
            "receiver",
            "message_text"
        ]
    },
    "handler": send_message,
}
