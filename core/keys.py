"""
core/keys.py — key presses that say so when the key does not exist.

pyautogui ignores a key name it does not know: no error, no key press. On a Mac
that silently covered "playpause", "nexttrack", "prevtrack", "equal", "minus",
"bracketleft", "bracketright" and "cmd", so play/pause, next track, next tab and
zoom did nothing and were reported as done, and "cmd+c" typed the letter c.

Names are translated to this system's own; one that still does not exist raises,
and the tool that asked reports a failure instead of a success.
"""
from __future__ import annotations

import platform

from core.lazyimport import LazyModule

_OS = platform.system()


def _configure(module) -> None:
    module.FAILSAFE = True
    module.PAUSE = 0.05


pyautogui = LazyModule("pyautogui", _configure)

_ALIASES = {
    "equal": "=", "equals": "=", "minus": "-", "plus": "+",
    "bracketleft": "[", "bracketright": "]", "comma": ",", "period": ".",
    "slash": "/", "print_screen": "printscreen", "escape": "esc",
    "control": "ctrl", "spacebar": "space", "return": "enter",
    "page_up": "pageup", "page_down": "pagedown",
    "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
}
if _OS == "Darwin":
    _ALIASES.update({"cmd": "command", "win": "command", "super": "command",
                     "meta": "command", "opt": "option"})
else:
    _ALIASES.update({"cmd": "ctrl", "command": "ctrl", "super": "win", "meta": "win",
                     "option": "alt", "opt": "alt"})

# macOS media keys are not keyboard keys at all: they are system events.
_MAC_MEDIA = {"playpause": 16, "nexttrack": 17, "prevtrack": 18}


def name(key: str) -> str:
    """This system's name for a key. Raises ValueError when it has none."""
    raw = str(key)
    k = raw if len(raw) == 1 else raw.strip().lower()
    k = _ALIASES.get(k, k)
    if not k or not pyautogui.isValidKey(k):
        raise ValueError(f"this system has no key called {raw!r}")
    return k


def _mac_media(key: str) -> None:
    import Quartz
    from AppKit import NSEvent
    code = _MAC_MEDIA[key]
    for state in (0xA, 0xB):            # down, up
        event = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            14, (0, 0), state << 8, 0, 0, None, 8, (code << 16) | (state << 8), -1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event.CGEvent())


def press(key: str, **kw) -> None:
    if _OS == "Darwin" and str(key).lower() in _MAC_MEDIA:
        _mac_media(str(key).lower())
        return
    pyautogui.press(name(key), **kw)


def hotkey(*keys, **kw) -> None:
    pyautogui.hotkey(*[name(k) for k in keys], **kw)


def typeable(text: str) -> bool:
    """Every character has a key. Hindi, accents and emoji do not: typing them
    key by key drops them without a word, so they have to be pasted."""
    return all(c == "\n" or c == "\t" or (ord(c) < 128 and pyautogui.isValidKey(c))
               for c in text)
