"""
core/smartclick.py — click the thing the user NAMED, then check that it worked.

WHY THIS EXISTS
    "Click Rahul in direct messages" used to become: take a screenshot, ask a
    model for "x,y in pixels", click there, answer "Clicked". Three faults, each
    enough to miss on its own:

      * On a Retina Mac the screenshot is twice the size of the desktop the
        mouse moves on, and the answer was clicked as if it were not — every
        guess landed at double its distance from the top-left corner.
      * Gemini models give positions on a 0-1000 grid unless told otherwise, so
        even on a plain monitor the numbers were in the wrong unit.
      * Nothing looked afterwards. A click that hit empty space, or the wrong
        name, was reported as done, and the user had to check it themselves.

    The machinery to do better was already in the project and unused for this:
    core/screenview.py reads the accessibility tree (exact rectangles, real
    names) and core/screenact.py clicks an element rather than a guess.

WHAT A CLICK GOES THROUGH HERE
    1. FIND.  The front window's accessibility tree is searched for the name.
       Found, the element's own rectangle is clicked: no model, no guess.
       Not found (a canvas, a game, an app that exposes nothing), a vision model
       is asked for a BOX on Gemini's own 0-1000 grid, and the box is converted
       to mouse coordinates through the monitor's real size.
    2. CLICK. Through core/screenact.py, which refuses to click the assistant's
       own window, a disabled control or a point off the screen.
       Between the two, on a Mac: the window is read by the Mac itself
       (core/screentext.py), and the exact words are clicked where they stand.
       A page in Chrome does not go through any of this once the user has
       connected Chrome: see core/chromelink.py.
    3. CHECK. The screen is read again once it settles. A strong sign from the
       tree (the item is now selected, the window title now names it) settles
       it; otherwise a vision model compares before and after, with the click
       point marked, and says whether the right thing was hit and what happened.
    4. ONE CORRECTION. If the check says the click hit something else, the
       target is found again visually with the missed point marked, and
       clicked once more. A click that hit the right thing is never repeated —
       a second click on a toggle undoes the first.

    The answer is a core/outcome line: done only when it was CHECKED, unverified
    when it could not be, failed with what was seen instead. It never asks the
    user to look for it.

NEVER RAISES. Every step is guarded; a failure becomes a sentence.
"""
from __future__ import annotations

import io
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from core import outcome
from core.appidentity import fold, spoken

# How long to wait for the screen to settle after a click before checking it.
SETTLE_S = 2.5
# A tree read for a click may take longer than the default: a web app's sidebar
# sits deep, and a miss costs far more than a second of reading.
CLICK_SCAN_BUDGET_S = 3.0
CLICK_SCAN_MAX_ELEMENTS = 2500
# The longest side of a picture sent to a model. Enough to read a sidebar name,
# small enough to answer in a few seconds.
VISION_MAX_SIDE = 1600
VISION_TIMEOUT_MS = 12_000
# One click with all its checks: the conversation waits for it.
CLICK_LIMIT_S = 25.0

# Match strength, best first. See _match_rank.
EXACT, PREFIX, WORD, CONTAINS, TRUNCATED = 0, 1, 2, 3, 4


@dataclass
class _Attempt:
    via: str                      # "accessibility" | "vision"
    point: tuple[int, int]
    label: str
    act: Any = None
    hit: Optional[bool] = None
    worked: Optional[bool] = None
    seen: str = ""


@dataclass
class _Shot:
    image: Any                    # PIL image, full resolution
    monitor: dict                 # logical rectangle of that monitor
    px: float                     # image pixels per logical unit


@dataclass
class _Ctx:
    target: str
    within: str = ""
    role: str = ""
    button: str = "left"
    clicks: int = 1
    attempts: list = field(default_factory=list)
    until: float = field(default_factory=lambda: time.monotonic() + CLICK_LIMIT_S)


# ---------------------------------------------------------------------------
# Reading the screen
# ---------------------------------------------------------------------------
def _look():
    from core import screenview
    return screenview.look(budget_s=CLICK_SCAN_BUDGET_S, allow_ocr=True,
                           max_elements=CLICK_SCAN_MAX_ELEMENTS)


def _bring_work_forward(view, app: str):
    """Make sure the window the click is about is the one in front.

    With `app` named, that application is brought forward if it is not already.
    Without one, and with the assistant's own window in front (the user just
    spoke to it), the window they were using before comes forward instead."""
    from core import screenact, screenview
    try:
        if app and fold(app) not in fold(view.app or ""):
            act = screenact.focus_app(app)
            if act.ok:
                time.sleep(0.4)
                return _look(), ""
            return view, f"could not bring {app} to the front: {act.error}"
        if view.source == "self":
            if screenact.step_aside():
                time.sleep(0.4)
                return _look(), ""
            for pid, exe, title in screenview.front_windows(8):
                if pid and not screenview.is_own_pid(int(pid)):
                    if screenact.focus_window(int(pid), exe, title).ok:
                        time.sleep(0.4)
                        return _look(), ""
                    break
    except Exception as e:
        return view, f"could not bring the right window forward: {e}"
    return view, ""


def _shot(view) -> Optional[_Shot]:
    try:
        from core import screenview
        image, mon, px = screenview.capture(screenview.monitor_rect(view))
        return _Shot(image, mon, px)
    except Exception as e:
        print(f"[SmartClick] screenshot failed: {e}")
        return None


# ---------------------------------------------------------------------------
# Finding the target in the accessibility tree
# ---------------------------------------------------------------------------
def _match_rank(name: str, want: str) -> Optional[int]:
    hay, want = spoken(name), spoken(want)
    if not hay or not want:
        return None
    if hay == want:
        return EXACT
    if f"{hay} ".startswith(f"{want} "):
        return PREFIX
    if f" {want} " in f" {hay} " or f" {want}" in f" {hay}":
        return WORD
    if len(want) >= 3 and want in hay:
        return CONTAINS
    if len(hay) >= 4 and str(name).rstrip().endswith(("...", "…")) and want.startswith(hay):
        return TRUNCATED
    return None


def _inside(el, rect) -> bool:
    left, top, width, height = rect
    if width <= 0 or height <= 0:
        return True
    cx, cy = el.center
    return left <= cx <= left + width and top <= cy <= top + height


def _below_heading(el, heading) -> bool:
    """In the section under `heading`: lower on the screen, same column."""
    if el.top < heading.top - 2:
        return False
    h_left, h_right = heading.left - 40, heading.left + max(heading.width, 200) + 40
    return el.left < h_right and el.left + el.width > h_left


def tree_candidates(view, target: str, *, role: str = "", within: str = "") -> list:
    """Elements the user may mean, best first, each as (rank, element)."""
    want = spoken(target)
    if not want or not getattr(view, "elements", None):
        return []
    heading = None
    if within:
        heading = view.first(within)
        if heading is None:
            return []                   # not the same name somewhere else instead
    out = []
    for el in view.find(target, role=role, limit=40):
        if el.width < 2 or el.height < 2 or not el.enabled:
            continue
        rank = min((r for r in (_match_rank(el.name, want), _match_rank(el.value, want))
                    if r is not None), default=None)
        if rank is None:
            continue
        if heading is not None and (el is heading or not _below_heading(el, heading)):
            continue
        out.append((rank, el))
    # Inside the front window first, then by match strength; find() already
    # put the interactable and the smaller of equals first, and sort is stable.
    out.sort(key=lambda t: (not _inside(t[1], view.window_rect), t[0]))
    return out


# ---------------------------------------------------------------------------
# Reading the window on this computer (macOS)
# ---------------------------------------------------------------------------
@dataclass
class _Text:
    """Words found in the window by the Mac's own text reader. Shaped like a tree
    element where the choosing code looks at one."""
    line: str
    left: int
    top: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2


def _window_image(view, shot: _Shot):
    """(the front window's part of the picture, its left, its top)."""
    mon = shot.monitor
    left, top, width, height = view.window_rect
    x0, y0 = max(left, mon["left"]), max(top, mon["top"])
    x1 = min(left + width, mon["left"] + mon["width"])
    y1 = min(top + height, mon["top"] + mon["height"])
    if x1 - x0 < 40 or y1 - y0 < 40:
        return shot.image, mon["left"], mon["top"]
    box = [int(v * shot.px) for v in (x0 - mon["left"], y0 - mon["top"],
                                      x1 - mon["left"], y1 - mon["top"])]
    return shot.image.crop(box), x0, y0


def _texts(view, shot: _Shot, want: str) -> list[_Text]:
    from core import screentext, screenview
    image, x0, y0 = _window_image(view, shot)
    lines = screentext.find(image, want)
    if not lines:
        return []
    own = screenview.own_visible_regions()      # GIA's log repeats what was said
    out = []
    for l in lines:
        t = _Text(l.text, int(x0 + l.left * image.width / shot.px), int(y0 + l.top * image.height / shot.px),
                  max(1, int((l.right - l.left) * image.width / shot.px)),
                  max(1, int(l.height * image.height / shot.px)))
        cx, cy = t.center
        if not any(a <= cx <= a + w and b <= cy <= b + h for a, b, w, h in own):
            out.append(t)
    return out


def text_candidates(ctx: _Ctx, view, shot: _Shot) -> list:
    """Places in the front window that show the name, best first, as (rank, text)."""
    want = spoken(ctx.target)
    found = _texts(view, shot, ctx.target)
    if ctx.within and found:
        heads = sorted(_texts(view, shot, ctx.within), key=lambda t: (len(t.line), t.top))
        found = [t for t in found if t.top > heads[0].top and _below_heading(t, heads[0])] if heads else []
    out = []
    for t in found:
        rank = _match_rank(t.line, want)
        out.append((CONTAINS if rank is None else min(rank, CONTAINS), t))
    out.sort(key=lambda r: (r[0], r[1].top))
    return out


_PLACE = re.compile(r"^(?:the )?(top|centre|center|middle|bottom)[ -](left|middle|right)$")


def _place(t, view) -> str:
    """'top left' ... 'bottom right': a ninth of the window."""
    left, top, width, height = view.window_rect
    cx, cy = t.center
    across = "left" if cx < left + width / 3 else "right" if cx > left + width * 2 / 3 else "middle"
    down = "top" if cy < top + height / 3 else "bottom" if cy > top + height * 2 / 3 else "centre"
    return f"{down} {across}"


def _which(ctx: _Ctx, rivals: list, view) -> str:
    """The question when nothing tells equal matches apart."""
    said = [f"'{(getattr(t, 'line', '') or t.name)[:50]}' ({_place(t, view)})" for t in rivals[:5]]
    return outcome.ask("click", f"'{ctx.target}' is shown in {len(rivals)} places: {'; '.join(said)} - which "
                       f"one? (then call again with 'within' set to that place, for example "
                       f"'{_place(rivals[0], view)}')", app=view.app)


def _look_alike(a, b) -> float:
    """How much of two pictures of the same size differs, 0-1."""
    from PIL import ImageChops
    if a.size != b.size:
        return 1.0
    small = (320, max(1, int(320 * a.height / a.width)))
    diff = ImageChops.difference(a.convert("L").resize(small), b.convert("L").resize(small))
    hist = diff.histogram()
    return sum(hist[16:]) / float(small[0] * small[1])


def _text_confirms(ctx: _Ctx, view, before: _Shot, after: _Shot, again: Optional[_Shot]) -> str:
    """A sign, read on this computer, that the window reacted; or ''.

    New words are the sign. `again` is a second look from before the click: where
    the window changes by itself (a video, an advert), new words mean nothing."""
    from core import screentext
    a, _, _ = _window_image(view, before)
    b, _, _ = _window_image(view, after)
    if again is None or _look_alike(a, b) == 0.0:
        return ""
    idle, _, _ = _window_image(view, again)
    was, now = screentext.read(a), screentext.read(b)
    if was is None or now is None:
        return ""
    had = {spoken(l.text) for l in was}

    def moves(l) -> bool:
        box = (int(l.left * a.width), int(l.top * a.height), int(l.right * a.width) + 1,
               int(l.bottom * a.height) + 1)
        return _look_alike(a.crop(box), idle.crop(box)) > 0.02

    new = [l.text for l in now if len(spoken(l.text)) > 2 and spoken(l.text) not in had and not moves(l)]
    named = [t for t in new if spoken(ctx.target) in spoken(t)]
    if len(new) >= 2 or named:
        return f"the window now shows: {', '.join((named + new)[:3])[:120]}"
    return ""


# ---------------------------------------------------------------------------
# Vision: a box on Gemini's own grid, converted through the monitor's real size
# ---------------------------------------------------------------------------
def _png(image) -> tuple[bytes, float]:
    """PNG bytes of `image` scaled to VISION_MAX_SIDE, and the scale used."""
    scale = min(1.0, VISION_MAX_SIDE / float(max(image.width, image.height)))
    small = image if scale >= 1.0 else image.resize(
        (int(image.width * scale), int(image.height * scale)))
    buf = io.BytesIO()
    small.save(buf, format="PNG")
    return buf.getvalue(), scale


def _mark(image, shot: _Shot, point: tuple[int, int], *, cross: bool = False):
    """A copy of `image` with the click point drawn on it in red."""
    from PIL import ImageDraw
    marked = image.copy()
    draw = ImageDraw.Draw(marked)
    x = (point[0] - shot.monitor["left"]) * shot.px
    y = (point[1] - shot.monitor["top"]) * shot.px
    r = max(10, int(14 * shot.px))
    w = max(3, int(3 * shot.px))
    if cross:
        draw.line((x - r, y - r, x + r, y + r), fill=(255, 0, 0), width=w)
        draw.line((x - r, y + r, x + r, y - r), fill=(255, 0, 0), width=w)
    else:
        draw.ellipse((x - r, y - r, x + r, y + r), outline=(255, 0, 0), width=w)
    return marked


_vision_off_until = 0.0         # after no answer: every wait costs up to 25 seconds


def _ask_vision(images: list, prompt: str) -> Optional[dict]:
    global _vision_off_until
    if time.monotonic() < _vision_off_until:
        return None
    try:
        from google.genai import types as gtypes
        from core import gemini
        parts = []
        for img in images:
            data, _ = _png(img)
            parts.append(gtypes.Part.from_bytes(data=data, mime_type="image/png"))
        parts.append(prompt)
        resp = gemini.call(parts, tier=gemini.SMART, timeout_ms=VISION_TIMEOUT_MS,
                           vision=True)
        if resp is None:
            _vision_off_until = time.monotonic() + 120
            return None
        value = gemini.parse_json((getattr(resp, "text", None) or "").strip(),
                                  default=None)
        return value if isinstance(value, dict) else None
    except Exception as e:
        print(f"[SmartClick] vision request failed: {e}")
        return None


def box_to_point(box, shot: _Shot) -> Optional[tuple[int, int]]:
    """[ymin, xmin, ymax, xmax] on the 0-1000 grid to a mouse coordinate."""
    try:
        ymin, xmin, ymax, xmax = (float(v) for v in box)
    except Exception:
        return None
    if not all(0 <= v <= 1000 for v in (ymin, xmin, ymax, xmax)):
        return None
    if xmax < xmin:
        xmin, xmax = xmax, xmin
    if ymax < ymin:
        ymin, ymax = ymax, ymin
    mon = shot.monitor
    x = mon["left"] + (xmin + xmax) / 2000.0 * mon["width"]
    y = mon["top"] + (ymin + ymax) / 2000.0 * mon["height"]
    return int(round(x)), int(round(y))


def vision_locate(ctx: _Ctx, shot: _Shot, miss: Optional[_Attempt] = None
                  ) -> tuple[Optional[tuple[int, int]], str]:
    where = f' It is in the part of the screen titled "{ctx.within}".' if ctx.within else ""
    retry = ""
    image = shot.image
    if miss is not None:
        image = _mark(image, shot, miss.point, cross=True)
        retry = (" A click at the red X did NOT hit it"
                 + (f" ({miss.seen})" if miss.seen else "")
                 + "; find the correct element, not the one under the X.")
    prompt = (
        f'Find the on-screen element a person means by "{ctx.target}".{where}{retry}\n'
        "Choose what they would click to do that: for a person or chat name, its "
        "entry in the list of conversations rather than a mention inside a message; "
        "for a link, the link text itself. Ignore the assistant's own window "
        "(a dark HUD with a glowing animated face).\n"
        'Answer with JSON only: {"found": true or false, "box_2d": '
        '[ymin, xmin, ymax, xmax], "label": "the text shown on that element"} '
        "where box_2d is normalised to 0-1000 over the image."
    )
    data = _ask_vision([image], prompt)
    if not data:
        return None, "the vision model did not answer"
    if not data.get("found"):
        return None, "it is not visible on the screen"
    point = box_to_point(data.get("box_2d") or [], shot)
    if point is None:
        return None, "the vision model gave an unusable position"
    return point, str(data.get("label") or ctx.target)


def _ambiguous(candidates: list) -> list:
    """The top-ranked candidates when more than one place shows the name.

    Two copies of the same control (a label and the row that holds it) sit on
    top of each other and are not a real choice; candidates are only rivals when
    their centres are apart."""
    if len(candidates) < 2:
        return []
    best = candidates[0][0]
    rivals = []
    for rank, el in candidates:
        if rank != best:
            break
        cx, cy = el.center
        if all(abs(cx - o.center[0]) + abs(cy - o.center[1]) > 24 for o in rivals):
            rivals.append(el)
    return rivals if len(rivals) > 1 else []


def vision_choose(ctx: _Ctx, shot: _Shot, rivals: list):
    """Several places show the name: number them on the picture, let the model
    say which one a person would click."""
    from PIL import ImageDraw
    image = shot.image.copy()
    draw = ImageDraw.Draw(image)
    w = max(2, int(2 * shot.px))
    for i, el in enumerate(rivals[:9], 1):
        x0 = (el.left - shot.monitor["left"]) * shot.px
        y0 = (el.top - shot.monitor["top"]) * shot.px
        x1, y1 = x0 + el.width * shot.px, y0 + el.height * shot.px
        draw.rectangle((x0, y0, x1, y1), outline=(255, 0, 0), width=w)
        draw.rectangle((x0, y0 - 18 * shot.px, x0 + 16 * shot.px, y0), fill=(255, 0, 0))
        draw.text((x0 + 4 * shot.px, y0 - 17 * shot.px), str(i), fill=(255, 255, 255))
    where = f' in the section "{ctx.within}"' if ctx.within else ""
    data = _ask_vision([image], (
        f'The user asked to click "{ctx.target}"{where}. Each red numbered box is a '
        "place on the screen showing that text. Which box would a person click to do "
        "what they asked? For a person or chat name, the entry in the list of "
        "conversations, not a mention inside a message.\n"
        'Answer with JSON only: {"choice": <box number>}'))
    try:
        n = int((data or {}).get("choice"))
        if 1 <= n <= len(rivals[:9]):
            return rivals[n - 1]
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Checking
# ---------------------------------------------------------------------------
def _tree_confirms(ctx: _Ctx, before, after) -> str:
    """A sign from the tree alone that the click did what was asked, or ''."""
    want = spoken(ctx.target)
    try:
        if want and want in spoken(after.title or "") and want not in spoken(before.title or ""):
            return f"the window title now reads '{after.title}'"
        for _rank, el in tree_candidates(after, ctx.target, within=ctx.within)[:5]:
            if el.selected or el.focused:
                was = next((b for _r, b in tree_candidates(before, ctx.target,
                                                           within=ctx.within)[:5]
                            if b.rect == el.rect), None)
                if was is None or not (was.selected or was.focused):
                    return f"'{el.label}' is now selected"
    except Exception:
        pass
    return ""


def vision_verify(ctx: _Ctx, before: _Shot, after_img, attempt: _Attempt) -> None:
    what = {"left": "clicked", "right": "right-clicked"}.get(ctx.button, "clicked")
    if ctx.clicks == 2:
        what = "double-clicked"
    prompt = (
        f'Image 1 is the screen BEFORE the assistant {what}; the red circle marks '
        f'exactly where it {what}. Image 2 is the screen AFTER.\n'
        f'The user asked it to click: "{ctx.target}".\n'
        'Answer with JSON only: {"hit_target": true or false, "worked": true or false, '
        '"seen": "one short sentence on what changed between the two images"}.\n'
        "hit_target: was the red circle on that element (or on the row/entry that "
        "holds it)? worked: does image 2 show the result of clicking it - the item "
        "opened, selected or highlighted, the page or conversation changed, a menu "
        "or dialog appeared?"
    )
    data = _ask_vision([_mark(before.image, before, attempt.point), after_img], prompt)
    if not data:
        return
    attempt.hit = bool(data.get("hit_target")) if "hit_target" in data else None
    attempt.worked = bool(data.get("worked")) if "worked" in data else None
    attempt.seen = str(data.get("seen") or "")[:200]


# ---------------------------------------------------------------------------
# The click
# ---------------------------------------------------------------------------
def _press(ctx: _Ctx, target) -> Any:
    from core import screenact
    return screenact.click(target, button=ctx.button, clicks=ctx.clicks)


def _attempt(ctx: _Ctx, view, before_shot: Optional[_Shot], *, via: str,
             element=None, point=None, label: str = "") -> _Attempt:
    from core import screenact, screenview
    again = _shot(view) if via == "text" and before_shot is not None else None
    if element is not None:
        act = _press(ctx, element)
        att = _Attempt(via, element.center, element.label, act)
    else:
        act = _press(ctx, screenact.Point(point[0], point[1], origin="vision",
                                          label=label))
        att = _Attempt(via, point, label, act)
    ctx.attempts.append(att)
    if not act.ok:
        att.worked, att.seen = False, act.error
        return att

    after = screenview.wait_stable(timeout_s=SETTLE_S, budget_s=CLICK_SCAN_BUDGET_S)
    sign = _tree_confirms(ctx, view, after) if element is not None else ""
    if sign:
        att.hit, att.worked, att.seen = True, True, sign
        return att
    if before_shot is not None:
        after_shot = _shot(after)
        if after_shot is not None:
            sign = _text_confirms(ctx, view, before_shot, after_shot, again) if via == "text" else ""
            if sign:
                att.hit, att.worked, att.seen = True, True, sign
                return att
            vision_verify(ctx, before_shot, after_shot.image, att)
    if att.worked is None and screenview.changed(view, after):
        att.seen = att.seen or "the screen changed after the click"
    return att


def click_named(target: str, *, within: str = "", role: str = "", app: str = "",
                button: str = "left", clicks: int = 1, confirmed: bool = False) -> str:
    """Click what the user named, check it, and say what happened. Never raises."""
    action = "click"
    target = (target or "").strip()
    if not target:
        return outcome.failed(action, "nothing was named to click")
    try:
        # A page in Chrome, when the user connected it: by name, inside the page.
        # It needs no permission to move the mouse, so it comes before asking.
        from core import chromelink, screenact
        if button != "right" and not confirmed and chromelink.applies(app):
            said = chromelink.click(target, within=(within or "").strip(), clicks=clicks)
            if said is not None:
                return said
        ok, why = screenact.available()
        if not ok:
            return outcome.failed(action, why)
        if button != "right" and not confirmed and chromelink.ask_first(target):
            # "Send", "Pay now", "Delete": the same question in every app.
            from core import confirm
            if confirm.pending_title():
                return outcome.ask(action, "another confirmation is waiting on screen - the user answers that first")
            seen = _look()
            return confirm.request(
                key="screen_click", title=f"Click '{target[:60]}'", detail=f"In {app or seen.app}: {seen.title[:120]}",
                run=lambda: click_named(target, within=within, role=role, app=app or ("" if seen.source == "self" else
                                        seen.app), clicks=clicks, confirmed=True))

        ctx = _Ctx(target=target, within=(within or "").strip(), role=role,
                   button="right" if button == "right" else "left",
                   clicks=2 if clicks == 2 else 1)
        view = _look()
        view, problem = _bring_work_forward(view, app)
        if problem:
            return outcome.failed(action, problem, target=target)
        if view.source == "self":
            return outcome.failed(
                action, "the assistant's own window is in front and no other "
                "window could be brought forward; name the app to click in",
                target=target)

        before = _shot(view)
        # "top left" is the answer to our own question about equal matches.
        place = _PLACE.match(ctx.within.lower())
        if place:
            place = f"{place.group(1).replace('center', 'centre').replace('middle', 'centre')} {place.group(2)}"
            ctx.within = ""
        candidates = tree_candidates(view, target, role=role, within=ctx.within)
        if place:
            candidates = [c for c in candidates if _place(c[1], view) == place]
        first: Optional[_Attempt] = None
        in_tree = bool(candidates) and candidates[0][0] <= CONTAINS

        # Not named in the tree, or only as part of something else: read the
        # window on this computer before asking a model that may not answer.
        texts = []
        if before is not None and (not in_tree or candidates[0][0] > WORD):
            texts = text_candidates(ctx, view, before)
            if place:
                texts = [c for c in texts if _place(c[1], view) == place]
            if in_tree and texts and texts[0][0] >= candidates[0][0]:
                texts = []

        if texts:
            chosen = texts[0][1]
            rivals = _ambiguous(texts)
            if rivals:
                chosen = vision_choose(ctx, before, rivals)
                if chosen is None:
                    return _which(ctx, rivals, view)
            first = _attempt(ctx, view, before, via="text", point=chosen.center, label=chosen.line[:80])
        elif in_tree:
            chosen = candidates[0][1]
            rivals = _ambiguous(candidates)
            if rivals and before is not None:
                chosen = vision_choose(ctx, before, rivals)
                if chosen is None:          # nobody to tell them apart: not a coin toss
                    return _which(ctx, rivals, view)
            first = _attempt(ctx, view, before, via="accessibility", element=chosen)
        elif before is not None:
            point, label = vision_locate(ctx, before)
            if point is None:
                return outcome.failed(action, f"could not find '{target}': {label}",
                                      app=view.app, target=target)
            first = _attempt(ctx, view, before, via="vision", point=point, label=label)
        else:
            return outcome.failed(
                action, f"'{target}' is not in the window's accessibility tree and "
                "the screen could not be captured to look for it",
                app=view.app, target=target,
                hint="screen recording permission may be missing")

        final = first
        if first.hit is False and before is not None and time.monotonic() < ctx.until:
            # Missed: find it again visually, with the miss marked, once.
            fresh_view = _look()
            fresh = _shot(fresh_view) or before
            point, label = vision_locate(ctx, fresh, miss=first)
            if point is not None and abs(point[0] - first.point[0]) + \
                    abs(point[1] - first.point[1]) > 6:
                final = _attempt(ctx, fresh_view, fresh, via="vision",
                                 point=point, label=label)

        return _report(ctx, final, view)
    except Exception as e:
        print(f"[SmartClick] {target!r}: {e!r}")
        return outcome.failed(action, f"the click could not be completed: {e}",
                              target=target)


def _report(ctx: _Ctx, att: _Attempt, view) -> str:
    action = "click"
    facts = dict(target=att.label or ctx.target, app=view.app, via=att.via,
                 point=f"{att.point[0]},{att.point[1]}", attempts=len(ctx.attempts))
    if att.act is not None and not att.act.ok:
        return outcome.failed(action, att.act.error or "the click was refused", **facts)
    if att.worked and att.hit is not False:
        return outcome.done(action, verified=att.seen or "checked on screen", **facts)
    if att.hit is False:
        return outcome.failed(
            action, f"the click did not land on '{ctx.target}'"
            + (f": {att.seen}" if att.seen else ""), **facts)
    if att.hit and att.worked is False:
        return outcome.unverified(
            action, f"'{ctx.target}' was clicked but nothing visible happened yet"
            + (f" ({att.seen})" if att.seen else ""), **facts)
    return outcome.unverified(
        action, att.seen or "the result could not be checked on screen", **facts)


def locate_named(target: str, *, within: str = "", role: str = "") -> str:
    """Where `target` is, without clicking. 'x,y' or a failure line."""
    try:
        view = _look()
        view, _ = _bring_work_forward(view, "")
        cands = tree_candidates(view, target, role=role, within=within)
        if cands and cands[0][0] <= CONTAINS:
            x, y = cands[0][1].center
            return f"{x},{y}"
        shot = _shot(view)
        if shot is None:
            return "NOT_FOUND"
        point, _ = vision_locate(_Ctx(target=target, within=within), shot)
        return f"{point[0]},{point[1]}" if point else "NOT_FOUND"
    except Exception as e:
        print(f"[SmartClick] locate {target!r}: {e!r}")
        return "NOT_FOUND"
