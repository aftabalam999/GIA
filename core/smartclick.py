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
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from core import outcome
from core.appidentity import fold

# How long to wait for the screen to settle after a click before checking it.
SETTLE_S = 2.5
# A tree read for a click may take longer than the default: a web app's sidebar
# sits deep, and a miss costs far more than a second of reading.
CLICK_SCAN_BUDGET_S = 3.0
CLICK_SCAN_MAX_ELEMENTS = 2500
# The longest side of a picture sent to a model. Enough to read a sidebar name,
# small enough to answer in a few seconds.
VISION_MAX_SIDE = 1600
VISION_TIMEOUT_MS = 25_000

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
    hay = fold(name)
    if not hay or not want:
        return None
    if hay == want:
        return EXACT
    if hay.startswith(want):
        return PREFIX
    if want in hay.split() or f" {want}" in f" {hay}":
        return WORD
    if len(want) >= 3 and want in hay:
        return CONTAINS
    if len(hay) >= 4 and hay.rstrip(".…") and want.startswith(hay.rstrip(".…")):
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
    want = fold(target)
    if not want or not getattr(view, "elements", None):
        return []
    heading = None
    if within:
        heading = view.first(within)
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


def _ask_vision(images: list, prompt: str) -> Optional[dict]:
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
    want = fold(ctx.target)
    try:
        if want and want in fold(after.title or "") and want not in fold(before.title or ""):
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
            vision_verify(ctx, before_shot, after_shot.image, att)
    if att.worked is None and screenview.changed(view, after):
        att.seen = att.seen or "the screen changed after the click"
    return att


def click_named(target: str, *, within: str = "", role: str = "", app: str = "",
                button: str = "left", clicks: int = 1) -> str:
    """Click what the user named, check it, and say what happened. Never raises."""
    action = "click"
    target = (target or "").strip()
    if not target:
        return outcome.failed(action, "nothing was named to click")
    try:
        from core import screenact
        ok, why = screenact.available()
        if not ok:
            return outcome.failed(action, why)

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
        candidates = tree_candidates(view, target, role=role, within=ctx.within)
        first: Optional[_Attempt] = None

        if candidates and candidates[0][0] <= CONTAINS:
            chosen = candidates[0][1]
            rivals = _ambiguous(candidates)
            if rivals and before is not None:
                chosen = vision_choose(ctx, before, rivals) or chosen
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
        if first.hit is False and before is not None:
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
