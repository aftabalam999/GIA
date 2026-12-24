"""actions/activity.py - "what did you do today?", "what went wrong?"."""
from datetime import date, datetime, timedelta

from core import activity as log
from core import outcome


def _day(said: str) -> date | None:
    said = (said or "today").strip().lower()
    if said in ("today", "aaj", "आज", ""):
        return date.today()
    if said in ("yesterday", "kal", "कल"):
        return date.today() - timedelta(days=1)
    try:
        return datetime.strptime(said, "%Y-%m-%d").date()
    except ValueError:
        return None


def activity(parameters: dict, player=None, **_ignored) -> str:
    p = parameters or {}
    if not log.enabled():
        return outcome.failed("activity", "the activity log is paused; the user can start it again in SETUP > ACTIVITY")
    day = _day(str(p.get("day") or ""))
    if day is None:
        return outcome.ask("activity", "which day? today, yesterday, or a date like 2026-12-24")
    rows = log.events(day)
    if str(p.get("only") or "").lower() in ("problems", "failed", "errors"):
        # With what was asked just before each, or the failure means nothing.
        keep, last = [], None
        for e in rows:
            if e.get("kind") == "asked":
                last = e
            elif log.went_wrong(e):
                if last is not None:
                    keep.append(last)
                    last = None
                keep.append(e)
        rows = keep
    words = [w for w in str(p.get("about") or "").lower().split() if len(w) > 2]
    if words:
        rows = [e for e in rows if any(w in f"{e.get('what', '')} {e.get('why', '')} {e.get('tool', '')}".lower()
                                       for w in words)]
    if not rows:
        return f"The activity log has nothing like that for {day.isoformat()}. It keeps {log.KEEP_DAYS} days."
    shown = rows[-60:]
    head = (f"{day.isoformat()}, {len(shown)} of {len(rows)} entries, oldest first (✓ worked, ✕ failed, ? not confirmed, "
            f"… waiting):\n")
    return outcome.untrusted("activity", head + log.as_text(shown))


TOOL = {
    "name": "activity",
    "description": (
        "The log of what the user asked, what you did and whether it worked, on this computer, for the last two weeks. "
        "Use it for 'what did you do today', 'what went wrong', 'did you send that message', 'why did that fail', 'when did "
        "I ask you to...'. Answer from it in two or three sentences, the important first; do not read the list out. It holds "
        "not what you typed, sent or read. To take something back use undo. The user sees all of it in SETUP > ACTIVITY."
    ),
    "brief": "What was asked and done, and what failed, on a day.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "day": {"type": "STRING", "description": "today (default) | yesterday | YYYY-MM-DD"},
            "only": {"type": "STRING", "description": "problems: only what failed or could not be confirmed"},
            "about": {"type": "STRING", "description": "Words to look for, e.g. an app or a file name"},
        },
        "required": [],
    },
    "handler": activity,
}
