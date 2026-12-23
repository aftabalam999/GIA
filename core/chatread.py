"""
core/chatread.py — whose chat is open and what is in the box, read on this Mac.

core/chatsend.py asks two things of a picture: which results a search gave, and
what conversation is open with what in its message box. This answers them from
the lines of text macOS itself finds in the window (core/screentext.py), so that
sending a message does not depend on a cloud model being up. When the layout is
not understood it says so (None) and the vision model is asked instead.

WHAT IT GOES BY
    An empty message box says so in grey: "Message Rahul Sharma" in Slack, "Type
    a message" in WhatsApp. That line gives the place of the box, proves it is
    empty, and in Slack names the conversation. The title is the line at the top
    of the same column. What is typed later is what has appeared at the box since.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any, Optional

from core import screentext
from core.chatsend import CHAT, RESULTS, _squash, match, same_chat, words

_EMPTY_BOX = re.compile(
    r"^\W*(?:(?:type|write|send) a message\b|jot something down\b|message(?: to)?\b|"
    r"start a new message\b|संदेश)", re.IGNORECASE)
_NAMED_BOX = re.compile(r"^\W*message(?: to)?\s+(.+?)\s*$", re.IGNORECASE)
_NOT_A_NAME = re.compile(r"^\W*(search|find|jump|show|see|more|new|no results|ask|filter|recent)\b",
                         re.IGNORECASE)
_SECTIONS = {"chats", "contacts", "messages", "groups", "people", "channels", "files",
             "media", "links", "photos", "other contacts", "groups in common"}


def _seen(line, old: list, near: float = 0.0) -> bool:
    """Was this line there before? A letter may be read differently from one
    picture to the next. With `near`, only one at about the same place counts."""
    k = _squash(line.text)
    for o in old:
        if near and (abs(o.top - line.top) > near or abs(o.left - line.left) > near):
            continue
        other = _squash(o.text)
        if k == other or difflib.SequenceMatcher(None, k, other).ratio() > 0.8:
            return True
    return False


def _times(lines, message: str) -> int:
    """How often this message stands in these lines, however they wrap, with a
    time behind it or not, and allowing for a letter misread."""
    # Hindi vowel signs and dots are the first thing a small picture loses. They
    # are left out here only, where the message has already been sent.
    bare = lambda s: "".join(c for c in _squash(s) if unicodedata.category(c)[0] != "M")
    want = bare(message)[:80]
    if not want:
        return 0
    texts = [bare(l.text) for l in lines]
    count = i = 0
    while i < len(texts):
        run, used = "", 0
        for k in range(i, min(i + 6, len(texts))):
            run += texts[k]
            if len(run) >= len(want) - 2:
                if difflib.SequenceMatcher(None, want, run[:len(want)],
                                           autojunk=False).ratio() >= 0.85:
                    used = k - i + 1
                break
        count += bool(used)
        i += used or 1
    return count


class Reader:
    """Remembers one sending: where the box is, whose chat it was, what was there."""

    def __init__(self, app: str = "", height: float = 0.0):
        self.app, self.height = app, height     # the window's height in points
        self.box: Any = None            # the line that marks the message box
        self.title = ""
        self.base: list = []            # the lines there with the box empty
        self.first: list = []           # the lines there before the search
        self.kind = "unknown"
        self.want = ""                  # whose conversation should be open
        self.message = ""               # set when it is typed
        self.before = 0                 # how often it stood in the chat already

    def _bare_box(self, lines):
        """WhatsApp on a Mac leaves its empty message box blank, so nothing marks it.
        Its place is fixed instead: at the foot of the window, under the name at the
        top of the conversation. (box, name line, text in it) or None."""
        if self.app != "WhatsApp" or self.height < 300:
            return None
        lists = next((l for l in lines if l.top < 0.06 and _squash(l.text) == "chats"), None)
        name = next((l for l in lines if l.top < 0.05 and words(l.text)
                     and l.left > (lists.left + 0.08 if lists else 0.28)
                     and not _NOT_A_NAME.match(l.text)), None)
        if name is None:
            return None
        middle = 1 - 27 / self.height
        box = screentext.Line("", name.left, middle - 9 / self.height, 0.9, middle + 9 / self.height)
        # The whole bar at the foot, not just the middle of it: an unsent text missed
        # here would have the message typed onto its end.
        inside = [l for l in lines if (l.top + l.bottom) / 2 > 1 - 52 / self.height
                  and name.left - 0.04 <= l.left <= name.left + 0.25 and _squash(l.text)
                  # the + button, read as a letter
                  and not (len(_squash(l.text)) == 1 and l.left < name.left)]
        return box, name, " ".join(l.text for l in inside)

    # ── the open conversation ───────────────────────────────────────────────
    def _header(self, lines) -> list:
        """Lines at the top of the conversation's own column, top first."""
        x = self.box.left
        return sorted((l for l in lines if l.top < 0.13 and x - 0.10 <= l.left <= x + 0.07
                       and words(l.text) and not _NOT_A_NAME.match(l.text)),
                      key=lambda l: l.top)

    def _column(self, lines) -> list:
        return [l for l in lines if l.left >= self.box.left - 0.10 and l.top > 0.10]

    def _in_box(self, lines) -> str:
        """What is written in the box: the line where the grey text was, and those
        stacked on it - a box grows upwards. Not the buttons under or beside it."""
        b = self.box
        mine = [l for l in lines if l.left <= b.left + 0.25 and l.left >= b.left - 0.02
                and abs(l.top - b.top) < 0.018]
        if not mine:
            return ""
        x = min(l.left for l in mine)
        out, top, h = list(mine), min(l.top for l in mine), max(l.height for l in mine)
        for l in sorted((l for l in lines if l.top < top), key=lambda l: -l.top):
            if top - l.top > 2.4 * h:
                break
            if abs(l.left - x) < 0.012 and not _seen(l, self.base, near=0.012):
                out.append(l)
                top = l.top
        return " ".join(l.text for l in sorted(out, key=lambda l: (round(l.top, 2), l.left)))

    def _with_text_in_it(self, lines) -> Optional[dict]:
        """The conversation that was looked for is open, but its box is not empty:
        then no grey text shows where it is. Its title does."""
        head = next((l for l in lines if self.want and l.top < 0.13 and l.left > 0.25
                     and match(self.want, l.text)), None)
        low = [l for l in lines if head and l.top > 0.84 and l.left >= head.left - 0.06
               and l.left <= head.left + 0.05 and len(_squash(l.text)) > 2]
        if not low:
            return None
        return {"open_conversation": head.text, "kind": self._kind(head.text),
                "message_box_text": low[0].text, "message_box_2d": None}

    def chat(self, lines) -> Optional[dict]:
        empty = next((l for l in reversed(lines) if l.top > 0.6 and l.left > 0.12
                      and _EMPTY_BOX.match(l.text)), None)
        text = ""
        # Not once grey text has been seen: then its absence means there is text.
        marked = self.box is not None and self.box.text
        bare = self._bare_box(lines) if empty is None and not marked else None
        if bare and not bare[2]:
            empty = bare[0]
        elif bare and not self.message:
            return {"open_conversation": bare[1].text.strip(), "kind": "unknown",
                    "message_box_text": bare[2], "message_box_2d": None}
        if empty is not None:
            self.box = empty
            named = _NAMED_BOX.match(empty.text)
            head = self._header(lines)
            if named and words(named.group(1)):
                title = named.group(1).strip(" .…")
                if "…" in empty.text or "..." in empty.text:    # cut short by the box
                    title = next((l.text for l in head if same_chat(title + "…", l.text)), title)
            else:
                title = head[0].text if head else ""
            self.title = title.strip()
            self.kind = self._open_kind(self.title, lines, bool(named))
            if not self.message:
                self.base = lines
        elif self.box is None or not self.message:
            return self._with_text_in_it(lines)
        else:
            head = self._header(lines)
            title = next((l.text for l in head if same_chat(self.title, l.text)),
                         head[0].text if head else "")
            text = self._in_box(lines)
        above = [l for l in self._column(lines) if l.bottom < self.box.top + 0.005]
        arrived = bool(self.message) and empty is not None \
            and _times(above, self.message) > self.before
        if not self.message:
            self._above = above
        b = self.box
        return {"open_conversation": title.strip(), "kind": self.kind,
                "message_box_text": text,
                "message_box_2d": [b.top * 1000, b.left * 1000, b.bottom * 1000, b.right * 1000],
                "last_message": self.message if arrived else "",
                "last_message_is_mine": True if arrived else None}

    @staticmethod
    def _kind(title: str, under: str = "") -> str:
        """Told only from what is written. "unknown" when nothing says: a group can
        be called "Rahul birthday", and only somebody who knows can tell."""
        t = title.strip()
        if t.startswith("#"):
            return "channel"
        if "," in t or "&" in t or "," in under or "group" in _squash(under):
            return "group"
        return "unknown"

    def _open_kind(self, title: str, lines, named: bool) -> str:
        """The kind of the conversation that is open. Slack marks channels with #
        and lists a group's people, so any other named box is one person; WhatsApp
        writes a group's members, or a person's status, under the title."""
        head = self._header(lines)
        i = next((i for i, l in enumerate(head) if l.text.strip() == title), None)
        under = head[i + 1].text if i is not None and i + 1 < len(head) else ""
        kind = self._kind(title, "" if named else under)
        if kind == "unknown" and (named or re.search(
                r"online|last seen|contact info|typing|ऑनलाइन", under, re.IGNORECASE)):
            return "person"
        return kind

    def typed(self, message: str) -> None:
        self.message = message
        self.before = _times(getattr(self, "_above", []), message)

    # ── the results of a search ─────────────────────────────────────────────
    def results(self, lines, name: str) -> Optional[dict]:
        """The field is where the name has newly appeared; its results are the lines
        under it in the same column, down to a gap or the window's end."""
        self.want = name
        field = next((l for l in lines if l.top < 0.35 and match(name, l.text) == "exact"
                      and not _seen(l, self.first, near=0.012)), None)
        if field is None:
            # The name behind an older search ("PriyaRahul Sharma"): to be replaced.
            old = next((l for l in lines if l.top < 0.35 and len(words(name)) and
                        _squash(l.text).endswith(_squash(name))
                        and not _seen(l, self.first, near=0.012)), None)
            return {"search_text": old.text, "results": []} if old else None
        rows, section, n = [], "", words(name)
        for l in lines:
            if l.top <= field.bottom or not field.left - 0.03 <= l.left <= field.left + 0.12:
                continue
            key = " ".join(words(l.text))
            if key in _SECTIONS:
                section = key
                continue
            how, w = match(name, l.text), words(l.text)
            if not how:
                continue
            kind, text = self._kind(l.text), l.text.strip()
            if _NOT_A_NAME.match(text) or len(w) > len(n) + 5:
                kind = "other"
            elif section == "messages":
                kind = "message"
            elif kind == "unknown":
                # Slack writes a person's user name behind the name.
                handle = re.match(r"^(.*?\S)\s+[@(]?[a-z0-9]+[._][a-z0-9._]*\)?$", text)
                if handle:
                    text, kind = handle.group(1), "person"
            rows.append({"name": text, "kind": kind,
                         "box_2d": [l.top * 1000, l.left * 1000, l.bottom * 1000, l.right * 1000]})
        if not any(r["kind"] not in ("message", "other") for r in rows):
            return None                 # nobody, or not understood: let the model look
        return {"search_text": field.text, "results": rows}


class Eyes:
    """How a chat window is looked at: on this Mac first, then by the vision model.
    The window supplies `_picture()` (a PIL image or None) and `_ask(prompt)`."""

    name = ""
    _reader: Optional[Reader] = None

    _hindi = False
    _looks = 0

    def expect(self, *texts: str) -> None:
        """Texts that will be looked for, so that their script is read."""
        self._hindi = self._hindi or any("\u0900" <= c <= "\u097f" for t in texts for c in t)

    def _lines(self):
        image = self._picture()
        self._looks += 1
        seen = image
        if image is not None and self._looks % 2 == 0:
            # Every other look is at an enlarged picture: a letter misread once is
            # misread again in the same pixels, and not in these.
            seen = image.resize((image.width * 3 // 2, image.height * 3 // 2))
        lines = screentext.read(seen, self._hindi) if image is not None else None
        # Cyrillic or Greek where nobody writes it is Hindi read as look-alikes.
        if lines and not self._hindi and any(
                "\u0370" <= c <= "\u04ff" for l in lines for c in l.text):
            self._hindi = True
            lines = screentext.read(seen, True)
        if self._reader is None:
            area = getattr(getattr(self, "_shot", None), "monitor", None) or {}
            self._reader = Reader(self.name, float(area.get("height") or 0))
        return image, lines

    def chat(self) -> Optional[dict]:
        image, lines = self._lines()
        if image is None:
            return None
        got = self._reader.chat(lines) if lines else None
        if lines and not self._reader.first:
            self._reader.first = lines
        got = got or self._ask(CHAT.format(app=self.name))
        if got is None and lines:
            # Read, but no empty message box and nobody recognised: either nothing
            # is open or there is unsent text. Not a reason to give up a search.
            got = {"open_conversation": "", "kind": "unknown", "message_box_text": "",
                   "message_box_2d": None}
        return got

    def results(self, name: str) -> Optional[dict]:
        image, lines = self._lines()
        if image is None:
            return None
        got = self._reader.results(lines, name) if lines else None
        got = got or self._ask(RESULTS.format(app=self.name, name=name))
        if got is None and lines and any(match(name, l.text) == "exact" and l.top < 0.35
                                         and not _seen(l, self._reader.first, near=0.012)
                                         for l in lines):
            got = {"search_text": name, "results": []}      # searched, and nobody shown
        return got
