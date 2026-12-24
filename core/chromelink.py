"""core/chromelink.py - work inside the Chrome the user already has open.

Clicking a link by looking at the screen has to find it in a picture. Chrome
itself knows every link, button and field of the page by name. Google's own MCP
server (chrome-devtools-mcp) hands that over: a click here goes to the element,
not to a place on the screen, so nothing has to be visible, in front or guessed,
and no picture goes to a model.

THE USER SWITCHES IT ON, IN CHROME. "Allow remote debugging" at
chrome://inspect/#remote-debugging is off until they tick it, and Chrome asks
them once more when GIA connects. connect() installs the server and opens that
page; it cannot tick the box, and must not. While it is on, whoever is connected
can read and use every page the user is signed in to, so:

  * page scripts, network data and debugging tools are switched off,
  * buying, paying, sending, posting and deleting wait for a CONFIRM on screen,
  * passwords, card numbers and one-time codes are never typed.

Every function answers None for "not mine, use the screen instead".
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from core import nodetools, outcome
from core.appidentity import fold, spoken
from core.mcpclient import McpError, McpLost, McpTimeout, Server

PACKAGE = "chrome-devtools-mcp"
VERSION = "1.17.0"                      # pinned: an update is a decision, not a surprise
SETTINGS_PAGE = "chrome://inspect/#remote-debugging"
_FLAGS = ["--no-usage-statistics", "--no-performance-crux", "--no-javascript-evaluation",
          "--no-file-navigations", "--no-category-performance", "--no-category-network",
          "--no-category-emulation", "--no-category-memory", "--no-source-maps"]
CHECK_S = 3.0                           # how long a click may take to show its result

_CLICKABLE = {"link", "button", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option",
              "checkbox", "radio", "switch", "combobox", "textbox", "searchbox", "treeitem",
              "slider", "spinbutton", "listitem", "row", "gridcell", "disclosuretriangle"}
_FIELDS = {"textbox", "searchbox", "combobox", "spinbutton"}
_NEVER_TYPED = re.compile(r"passwor|passcode|\bpin\b|\botp\b|one.?time|verification code|card number|"
                          r"\bcvv\b|\bcvc\b|security code|पासवर्ड|ओटीपी", re.IGNORECASE)
_ASK_FIRST = re.compile(r"\b(buy|pay|purchase|place (your |the )?order|order now|submit|checkout|check out|donate|transfer|"
                        r"send|post|publish|tweet|delete|remove|discard|erase|subscribe|unsubscribe|deactivate|confirm|"
                        r"book now|reserve|invite|share|sign out|log ?out)\b|"
                        r"खरीदें|भुगतान|भेजें|भेजो|हटाएं|हटाएँ|मिटाएं|मिटाएँ|साझा", re.IGNORECASE)
_LOOKS_UP = re.compile(r"search|find|filter|look ?up|address|url|query|city|खोज|ढूंढ", re.IGNORECASE)


def ask_first(name: str, role: str = "button") -> bool:
    """Does pressing this reach other people, cost money or destroy something?
    A long line is a headline or a sentence that happens to hold such a word."""
    return bool(_ASK_FIRST.search(name or "")) and (role in ("button", "menuitem") or len(name.split()) <= 5)


_lock = threading.RLock()
_server: Server | None = None
_quiet_until = 0.0                      # after a refusal, not asked again for a while


# ── is it there ──────────────────────────────────────────────────────────────

def _profile_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Google/Chrome"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/User Data"
    return Path.home() / ".config/google-chrome"


def allowed_in_chrome() -> bool:
    """Has the user ticked the box? Chrome then listens on a port it writes down."""
    try:
        port = int((_profile_dir() / "DevToolsActivePort").read_text().split()[0])
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except (OSError, ValueError, IndexError):
        return False


def _script() -> Path | None:
    return nodetools.script(PACKAGE, PACKAGE)


def _installed() -> bool:
    return nodetools.installed(PACKAGE, VERSION)


def available() -> bool:
    return _installed() and bool(nodetools.tool("node")) and allowed_in_chrome()


def applies(app: str = "") -> bool:
    """Is this about a page in Chrome, and may GIA work in it?"""
    if app and "chrome" not in fold(app):
        return False
    if time.monotonic() < _quiet_until or not available():
        return False
    if app or sys.platform != "darwin":
        return bool(app) or _server is not None
    from core import appidentity
    own = appidentity.own_pids()
    front = next((name for name, pid in appidentity.mac_used_order() if pid not in own), "")
    return fold(front) == "googlechrome"


# ── switching it on ──────────────────────────────────────────────────────────

def connect() -> str:
    """Set it up as far as a program may, and say what is left for the user."""
    global _quiet_until
    _quiet_until = 0.0
    why = nodetools.install(PACKAGE, VERSION)
    if why:
        return outcome.failed("connect_chrome", why)
    if not allowed_in_chrome():
        _open_settings_page()
        return outcome.ask("connect_chrome", "a Chrome page is open with the box 'Allow remote debugging "
                           "for this browser instance' - the user has to tick it themselves, then say so. "
                           "Tell them it lets GIA see and use the pages they are signed in to while it is "
                           "on. When they say it is done, call this action again")
    try:
        pages = _pages(timeout=25)
    except McpTimeout:
        return outcome.ask("connect_chrome", "Chrome is asking on screen whether to allow the connection - "
                           "the user should click Allow, then say so; then call this action again")
    except McpError as e:
        return outcome.failed("connect_chrome", _plain(e))
    return outcome.done("connect_chrome", connected=True, open_tabs=len(pages), verified=True)


def _open_settings_page() -> None:
    try:
        if sys.platform == "darwin":
            # `open` hands chrome:// to nobody; Chrome opens it when asked itself.
            subprocess.run(["osascript", "-e", 'tell application "Google Chrome"', "-e", "activate",
                            "-e", "if (count of windows) is 0 then make new window",
                            "-e", f'tell front window to make new tab with properties {{URL:"{SETTINGS_PAGE}"}}',
                            "-e", "end tell"], capture_output=True, timeout=10)
        else:
            exe = shutil.which("chrome") or shutil.which("google-chrome")
            if exe:
                subprocess.Popen([exe, SETTINGS_PAGE])
    except Exception as e:
        print(f"[Chrome] settings page: {e}")


def _plain(e: Exception) -> str:
    return " ".join(str(e).split())[:240]


def _command() -> list:
    return [nodetools.tool("node"), str(_script()), "--auto-connect", *_FLAGS]


def _call(tool: str, timeout: float = 12.0, **arguments) -> str:
    """One tool call, starting the server when there is none."""
    global _server
    with _lock:
        if _server is None or not _server.alive:
            _server = Server(_command(), "Chrome")
        return _server.call(tool, timeout=timeout, **arguments)


def close() -> None:
    global _server
    with _lock:
        if _server is not None:
            _server.close()
            _server = None


# ── pages ────────────────────────────────────────────────────────────────────

@dataclass
class Page:
    id: int
    title: str
    url: str
    selected: bool = False


def _pages(timeout: float = 12.0) -> list[Page]:
    out = []
    for line in _call("list_pages", timeout).splitlines():
        m = re.match(r"^(\d+): (.*?)(?: ?\((\S+)\))?( \[selected\])?$", line.strip())
        if m:
            out.append(Page(int(m.group(1)), m.group(2), m.group(3) or m.group(2), bool(m.group(4))))
    return out


def _seen_tab() -> tuple[str, str]:
    """(address, title) of the tab the user is looking at, as Chrome tells macOS."""
    if sys.platform == "darwin":
        from actions.browser_control import _mac_windows
        windows = _mac_windows("chrome")
        if isinstance(windows, list) and windows:
            return windows[0][2], windows[0][3]
    return "", ""


def _current() -> Page | None:
    pages = _pages()
    url, title = _seen_tab()
    if url:
        same = [p for p in pages if p.url == url]
        # Not in the list: a page this connection may not touch (Chrome's own).
        return next((p for p in same if p.title == title), same[0] if same else None)
    return next((p for p in pages if p.selected), pages[0] if len(pages) == 1 else None)


@dataclass
class Node:
    uid: str
    role: str
    name: str
    depth: int
    line: str
    attrs: str = ""
    parents: list = field(default_factory=list)

    @property
    def disabled(self) -> bool:
        return bool(re.search(r"\bdisabled\b", self.attrs))


_NODE = re.compile(r'^( *)uid=(\S+)(?: ([A-Za-z]\w*))?(?: "((?:[^"\\]|\\.)*)")?(.*)$')


def _snapshot(page: Page) -> list[Node]:
    nodes, above = [], []
    for raw in _call("take_snapshot", pageId=page.id).splitlines():
        m = _NODE.match(raw)
        if not m:
            continue
        depth = len(m.group(1)) // 2
        node = Node(m.group(2), (m.group(3) or "text").lower(), (m.group(4) or "").strip(), depth,
                    re.sub(r"uid=\S+ ?| focusable| focused", "", raw).strip(), m.group(5) or "")
        above = above[:depth]
        node.parents = list(above)
        above.append(node)
        nodes.append(node)
    return nodes


def _section(nodes: list[Node], within: str) -> list[Node]:
    """The nodes under a heading, or inside a named part of the page."""
    from core.smartclick import WORD, _match_rank
    want = spoken(within)
    named = [(r, i) for i, n in enumerate(nodes)
             if n.name and n.role not in _CLICKABLE and (r := _match_rank(n.name, want)) is not None and r <= WORD]
    if not named:
        return []
    i = min(named)[1]
    start = nodes[i]
    if start.role == "heading":
        level = re.search(r'level="(\d)"', start.attrs)
        level = int(level.group(1)) if level else 9
        out = []
        for n in nodes[i + 1:]:
            if n.role == "heading":
                other = re.search(r'level="(\d)"', n.attrs)
                if other and int(other.group(1)) <= level:
                    break
            out.append(n)
        return out
    return [n for n in nodes if start in n.parents] or nodes[i + 1:]


def _find(nodes: list[Node], target: str, within: str = "", roles: set | None = None) -> list[Node]:
    """What the user may mean: all the equally good matches, best kind first."""
    from core.smartclick import CONTAINS, _match_rank
    want = spoken(target)
    if within:
        nodes = _section(nodes, within)
    ranked = []
    for order, n in enumerate(nodes):
        if n.role in ("rootwebarea", "heading") and roles is None and n.role == "rootwebarea":
            continue
        if roles is not None and n.role not in roles:
            continue
        rank = _match_rank(n.name, want) if n.name else None
        if rank is None or rank > CONTAINS:
            continue
        # Words inside a link are listed again under it: the link is the thing.
        if any(p.role in _CLICKABLE and p.name and _match_rank(p.name, want) is not None for p in n.parents):
            continue
        ranked.append(((n.role not in _CLICKABLE, rank), order, n))
    if not ranked:
        return []
    ranked.sort(key=lambda r: (r[0], r[1]))
    return [n for key, _, n in ranked if key == ranked[0][0]]


def _still(node: Node) -> str:
    return re.sub(r"\d+", "#", node.line)


def _where(node: Node, nodes: list[Node]) -> str:
    """Something to tell equal ones apart by: the heading above it."""
    i = nodes.index(node)
    head = next((n.name for n in reversed(nodes[:i]) if n.role == "heading" and n.name), "")
    return f"under '{head[:40]}'" if head else "at the top"


def _choose(found: list[Node], nodes: list[Node], target: str) -> tuple[Node | None, str]:
    """(the one, "") or (None, a question for the user)."""
    links = {re.search(r'url="([^"]*)"', n.attrs).group(1) for n in found if 'url="' in n.attrs}
    if len(found) == 1 or (len(links) == 1 and all('url="' in n.attrs for n in found)):
        return found[0], ""             # the same link twice is no question
    places = list(dict.fromkeys(f"'{n.name[:50]}' {_where(n, nodes)}" for n in found))
    if len(places) == 1:
        return None, outcome.ask("click", f"there are {len(found)} '{target}' on this page, all "
                                 f"{_where(found[0], nodes)} - which one, by what is next to it?")
    return None, outcome.ask("click", f"which one: {'; '.join(places[:5])}? (then call again with "
                             f"'within' set to that heading)", target=target)


# ── what the assistant does with it ──────────────────────────────────────────

def _guard(fn):
    """None (use the screen) when the connection fails, except where the user
    has to do something: then that is the answer."""
    def held(*args, **kwargs):
        global _quiet_until
        try:
            return fn(*args, **kwargs)
        except McpTimeout:
            _quiet_until = time.monotonic() + 60
            return outcome.ask("chrome", "Chrome has not let GIA in yet. If it shows a question about "
                               "remote debugging, the user should click Allow, then ask again")
        except Exception as e:
            _quiet_until = time.monotonic() + 30
            close()
            print(f"[Chrome] connection: {type(e).__name__}: {_plain(e)}")
            return None
    held.__doc__ = fn.__doc__
    return held


def _after(what: str, e: Exception, **facts) -> str:
    """For anything that goes wrong once the page has been touched. Never "not
    mine" and never "not done": either would have it done a second time."""
    text = _plain(e)
    if "dialog" in text.lower():
        return outcome.unverified(what, "it was done, and the page now shows a question of its own that the user has "
                                  f"to answer in Chrome ({text[:140]})", **facts)
    return outcome.unverified(what, f"it was done, but Chrome did not say what came of it ({text[:140]}). Do not repeat it "
                              "before looking at the page", **facts)


def _pressed(node: Node) -> Node:
    """The button or link these words are in: the thing that will react."""
    if node.role in _CLICKABLE:
        return node
    return next((p for p in reversed(node.parents) if p.role in _CLICKABLE), node)


@_guard
def click(target: str, within: str = "", clicks: int = 1) -> str | None:
    """Click what is called `target` on the page in front, and check it."""
    page = _current()
    if page is None:
        return None
    nodes = _snapshot(page)
    if within and not _section(nodes, within):
        if not _find(nodes, target):
            return None
        return outcome.failed("click", f"there is no part called '{within}' on this page", target=target)
    found = _find(nodes, target, within)
    if not found:
        return None                     # the browser's own buttons, a picture, a canvas
    node, question = _choose(found, nodes, target)
    if node is None:
        return question
    if node.disabled:
        return outcome.failed("click", f"'{node.name}' is there but switched off on the page", page=page.title)
    thing = _pressed(node)
    if ask_first(node.name, thing.role) or ask_first(thing.name, thing.role):
        return _confirmed("Click", node.name or thing.name, page, node, lambda: _click(page, nodes, node, clicks))
    return _click(page, nodes, node, clicks)


def _confirmed(verb: str, name: str, page: Page, node: Node | None, act) -> str:
    """Ask on screen, and on yes act on THIS page and THIS element or not at all:
    the page can have become another one while the question was open."""
    from core import confirm
    if confirm.pending_title():
        return outcome.ask("chrome", "another confirmation is waiting on screen - the user answers that first")

    def run() -> str:
        try:
            now = next((p for p in _pages() if p.id == page.id), None)
            same = now is not None and now.url == page.url
            if same and node is not None:
                same = any(n.uid == node.uid and n.name == node.name and n.role == node.role for n in _snapshot(now))
        except Exception as e:
            return f"It was NOT done: the page could not be reached ({_plain(e)})."
        if not same:
            return "It was NOT done: the page has changed since the question was asked."
        try:
            return act()
        except Exception as e:          # act() answers for itself once it has touched the page
            return f"It was NOT done: {_plain(e)}."

    return confirm.request(key="chrome", title=f"{verb} '{name[:60]}'", detail=f"{page.title[:120]}\n{page.url[:200]}",
                           run=run)


def _click(page: Page, nodes: list[Node], node: Node, clicks: int) -> str:
    # A page can change by itself (a clock, an advert): that is not the click.
    # What moves while nothing is clicked is left out, and so are plain numbers.
    facts = dict(target=node.name[:80], role=node.role, via="Chrome")
    was = {_still(n) for n in nodes}
    time.sleep(0.25)
    moving = {_still(n) for n in _snapshot(page)} ^ was
    before_pages = {p.id: p for p in _pages()}
    if page.id not in before_pages:
        return outcome.failed("click", "that tab is gone", **facts)
    extra = {"dblClick": True} if clicks == 2 else {}
    try:
        _call("click", pageId=page.id, uid=node.uid, **extra)
    except McpLost as e:
        return _after("click", e, **facts)
    except McpError as e:
        return outcome.failed("click", f"the page did not take the click: {_plain(e)}", **facts)
    try:
        return _result(page, before_pages, nodes, node, was, moving, facts)
    except Exception as e:
        return _after("click", e, **facts)


def _result(page: Page, before_pages: dict, nodes: list[Node], node: Node, was: set, moving: set, facts: dict) -> str:
    deadline = time.monotonic() + CHECK_S
    while True:
        time.sleep(0.25)
        now = {p.id: p for p in _pages()}
        new = [p for i, p in now.items() if i not in before_pages]
        if new:
            return outcome.done("click", verified=f"a new tab opened: {new[-1].title[:80]}", url=new[-1].url, **facts)
        if page.id not in now:
            return outcome.done("click", verified="that tab closed", **facts)
        if (now[page.id].url, now[page.id].title) != (before_pages[page.id].url, before_pages[page.id].title):
            return outcome.done("click", verified=f"the page is now '{now[page.id].title[:80]}'",
                                url=now[page.id].url, **facts)
        after = _snapshot(now[page.id])
        me = next((n for n in after if n.uid == node.uid), None)
        if me is not None and me.line != node.line:
            return outcome.done("click", verified=f"it now reads: {me.line[:100]}", **facts)
        changed = [n for n in after if _still(n) not in was and _still(n) not in moving]
        gone = len(was - {_still(n) for n in after} - moving)
        if len(changed) + gone > len(moving):
            shown = next((n.name for n in changed if n.name), "")
            return outcome.done("click", verified=f"the page changed{f': {shown[:80]}' if shown else ''}", **facts)
        if time.monotonic() > deadline:
            return outcome.unverified("click", "it was clicked, and the page did not change", **facts)


@_guard
def type_into(name: str, text: str, enter: bool = False) -> str | None:
    """Fill in the field called `name` (or the only one, or the focused one)."""
    page = _current()
    if page is None:
        return None
    nodes = _snapshot(page)
    fields = [n for n in nodes if n.role in _FIELDS and not n.disabled]
    if name:
        found = _find(nodes, name, roles=_FIELDS)
    else:
        found = [n for n in fields if "focused" in n.attrs] or fields
    if not found:
        return None
    if len(found) > 1:
        names = ", ".join(f"'{n.name}'" for n in found[:5] if n.name) or f"{len(found)} fields without a name"
        return outcome.ask("type", f"which field: {names}?")
    box = found[0]
    if _NEVER_TYPED.search(box.name):
        return outcome.failed("type", f"'{box.name}' is for a password or payment detail, which the user "
                              f"types themselves")
    try:
        _call("fill", pageId=page.id, uid=box.uid, value=text)
        now = next((n for n in _snapshot(page) if n.uid == box.uid), None)
    except McpLost as e:
        return _after("type", e, field=box.name)
    except McpError as e:
        return outcome.failed("type", f"the field did not take it: {_plain(e)}", field=box.name)
    holds = now is not None and spoken(text)[:60] in spoken(now.attrs + " " + now.name)
    if enter:
        return _enter(page, box, f"Enter in '{box.name[:40] or 'the field'}': {text[:120]}", field=box.name, text=text[:60])
    if holds:
        return outcome.done("type", field=box.name, text=text[:60], verified="the field holds it")
    return outcome.unverified("type", "it was typed, but the field does not show it", field=box.name)


def _enter(page: Page, box: Node | None, what: str, **facts) -> str:
    """Press Enter. In a search field that looks something up; in any other field
    it may send what is in it, so that is asked first."""
    def act() -> str:
        return _key(page, "Enter", **facts)
    if box is None or box.role == "searchbox" or _LOOKS_UP.search(box.name):
        return act()
    return _confirmed("Press", what, page, box, act)


def _key(page: Page, key: str, **facts) -> str:
    was = [_still(n) for n in _snapshot(page)]
    try:
        _call("press_key", pageId=page.id, key=key)
        time.sleep(0.8)
        now = next((p for p in _pages() if p.id == page.id), None)
        if now is None:
            return outcome.done("press", key=key, verified="that tab closed", **facts)
        if (now.url, now.title) != (page.url, page.title):
            return outcome.done("press", key=key, verified=f"the page is now '{now.title[:80]}'", url=now.url, **facts)
        if [_still(n) for n in _snapshot(now)] != was:
            return outcome.done("press", key=key, verified="the page reacted", **facts)
    except Exception as e:
        return _after("press", e, key=key, **facts)
    return outcome.unverified("press", "the key was pressed; the page did not change", key=key, **facts)


@_guard
def read_page(limit: int = 12000) -> str | None:
    """The text of the page in front, marked as somebody else's words."""
    page = _current()
    if page is None:
        return None
    lines: list[str] = []
    for n in _snapshot(page):
        if n.name and n.role != "rootwebarea" and not any(n.name in (p.name or "") for p in n.parents[1:]):
            lines.append(f"[{n.role}] {n.name}" if n.role in _CLICKABLE else n.name)
    text = "\n".join(lines)
    cut = f"\n[only the first part of the page: {limit} of {len(text)} characters]" if len(text) > limit else ""
    return outcome.untrusted("web", f"{page.title}\n{page.url}\n\n{text[:limit]}{cut}")


@_guard
def press(key: str) -> str | None:
    """Press a key on the page in front."""
    page = _current()
    if page is None:
        return None
    if spoken(key).split()[-1:] in (["enter"], ["return"], ["space"]):
        # What it does depends on where the cursor is.
        at = next((n for n in reversed(_snapshot(page)) if re.search(r"\bfocused\b", n.attrs)
                   and n.role != "rootwebarea"), None)
        if at is not None and at.role in _FIELDS and "space" not in key.lower():
            return _enter(page, at, f"{key} in '{at.name[:60] or 'the field'}'", field=at.name)
        if at is not None and ask_first(at.name, at.role):
            return _confirmed("Press", at.name, page, at, lambda: _key(page, key))
    return _key(page, key)


@_guard
def history(step: str) -> str | None:
    """back | forward | reload on the page in front."""
    page = _current()
    if page is None:
        return None
    try:
        said = _call("navigate_page", timeout=20, pageId=page.id, type=step)
        now = next((p for p in _pages() if p.id == page.id), None)
    except Exception as e:
        return _after("browser_control", e, wanted=step)
    if "unable to" in said.lower()[:300] or now is None or (step != "reload" and now.url == page.url):
        return outcome.failed("browser_control", f"there is no page to go {step} to" if step != "reload" else
                              "the page did not load again", wanted=step)
    return outcome.done("browser_control", wanted=step, title=now.title, url=now.url, verified=True)
