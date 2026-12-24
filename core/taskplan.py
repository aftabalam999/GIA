"""
core/taskplan.py — the plan behind one request, and proof that it was done.

WHY THIS EXISTS
    A live voice model answers fast, and fast means it rounds up: it called a
    tool, so the thing must have happened. Rules in the prompt helped and did
    not stop it, because nothing noticed when they were ignored.

    So the plan lives here, in code. The model states the steps before it acts,
    every tool result is recorded as it comes back, and "finished" is REFUSED
    while a step has not been reported, or is called done although the last
    thing its tool said was "not confirmed" and nobody looked since. The final
    answer is given on evidence or it is not given.

    It holds no opinion about which tool to use, and one-action requests do not
    need it: their tool's own result is the evidence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_STATUS_RE = re.compile(r"^\s*status=(\w+)")
_REASON_RE = re.compile(r'\b(?:reason|question)=(?:"([^"]*)"|(\S+))')
_FAIL_RE = re.compile(r"^\s*(tool '[^']*' failed|unknown tool|error\b|failed\b|could not\b|"
                      r"cannot\b|browser error\b|access denied|not found\b|file not found)", re.IGNORECASE)

MAX_STEPS = 12
MAX_REFUSALS = 2     # then the answer goes out, with what is unproven named


def status_of(result: str) -> str:
    """'done', 'unverified', 'failed', 'started', 'ask', 'waiting' (for the user's
    CONFIRM on the screen) — or 'said' for a tool
    that answers in plain words, which is information but not proof."""
    if (result or "").lstrip().startswith("[CONFIRMATION_PENDING]"):
        return "waiting"
    m = _STATUS_RE.match(result or "")
    if m:
        return m.group(1).lower()
    if not (result or "").strip():
        return "unverified"
    return "failed" if _FAIL_RE.match(result) else "said"


def reason_of(result: str) -> str:
    m = _REASON_RE.search(result or "")
    return (m.group(1) or m.group(2)) if m else (result or "").strip()[:160]


@dataclass
class _Event:
    tool: str
    status: str
    reason: str = ""


@dataclass
class TaskLedger:
    goal: str = ""
    steps: list[str] = field(default_factory=list)
    marks: list[str] = field(default_factory=list)     # "", "done" or "failed"
    ran: int = 0
    refusals: int = 0
    steps_shown: str = ""       # the finished plan, for the panel
    _open: list[_Event] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return bool(self.steps)

    # ── what the application tells it ───────────────────────────────────────
    def record(self, tool: str, result: str) -> str:
        """Note a tool's answer. Returns its status."""
        status = status_of(result)
        self.ran += 1
        if status in ("unverified", "failed", "started", "ask", "waiting"):
            self._open = [e for e in self._open if e.tool != tool]
            self._open.append(_Event(tool, status, reason_of(result)))
        elif status == "done":
            # A checked success settles this tool's earlier doubt, and any
            # failure it was called to work around.
            self._open = [e for e in self._open
                          if e.tool != tool and e.status != "failed"]
        return status

    def looked(self) -> None:
        """The model was shown the screen: it can now judge what was open. Not
        what waits for the user: no picture settles that."""
        self._open = [e for e in self._open if e.status in ("ask", "waiting")]

    def answered(self) -> None:
        """The user pressed CONFIRM or CANCEL, or the question ran out."""
        self._open = [e for e in self._open if e.status != "waiting"]

    # ── what the model tells it ─────────────────────────────────────────────
    def start(self, goal: str, steps) -> str:
        clean = [str(s).strip() for s in (steps or []) if str(s).strip()][:MAX_STEPS]
        if not clean:
            return ("status=failed action=task_plan reason=\"no steps were given\" -- "
                    "List the steps, one short line each, then act.")
        self.goal, self.steps = str(goal or "").strip(), clean
        self.marks = [""] * len(clean)
        self.ran = self.refusals = 0
        self._open.clear()
        return (f"status=started action=task_plan steps={len(clean)} -- Plan noted. "
                f"Do step 1 now, in this same turn: do not read the plan out and do "
                f"not wait for the user. Check each result before the next step. "
                f"When every step is done or has failed for a known reason, call "
                f"task_plan with action='finish'.")

    def finish(self, results) -> str:
        if not self.active:
            return ("status=failed action=task_plan reason=\"there is no plan open\" -- "
                    "Just answer from the results you have.")
        problems: list[str] = []
        marks, said = list(self.marks), {}
        for r in results or []:
            if not isinstance(r, dict):
                continue
            try:
                i = int(r.get("step", 0)) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= i < len(self.steps):
                ok = str(r.get("status", "")).lower().strip() == "done"
                said[i] = str(r.get("evidence", "")).strip()
                marks[i] = "done" if ok else "failed"
        for i, step in enumerate(self.steps):
            if i not in said:
                problems.append(f"step {i + 1} ({step}) was not reported")
            elif not said[i]:
                problems.append(f"step {i + 1} ({step}) has no evidence")
        if "done" in marks:
            if not self.ran:
                problems.append("no tool has been run since the plan was made")
            for e in self._open:
                if e.status in ("ask", "waiting"):
                    continue
                problems.append(f"{e.tool} last answered {e.status} ({e.reason}) and "
                                f"nothing has checked it since")
        self.marks = marks

        if problems and self.refusals < MAX_REFUSALS:
            self.refusals += 1
            return ("status=failed action=task_plan reason=\"not finished\" -- "
                    + "; ".join(problems)
                    + ". Do that now: run the missing step, or look with screen_process "
                      "and judge from what you see, then call finish again. Do not "
                      "answer the user yet.")

        failed = [f"{i + 1}. {s}" for i, s in enumerate(self.steps) if marks[i] != "done"]
        tail = ""
        if failed:
            tail += f" These did NOT happen, say so with the reason: {'; '.join(failed)}."
        if problems:
            tail += (" These could not be confirmed, say so plainly: "
                     + "; ".join(problems) + ".")
        for e in self._open:
            if e.status == "waiting":
                tail += (f" {e.tool} is NOT done: it waits for the user to press CONFIRM on the screen. Say that; its "
                         f"result is announced by itself.")
            elif e.status == "ask":
                tail += f" {e.tool} did nothing yet: put its question to the user ({e.reason})."
        held = any(e.status in ("ask", "waiting") for e in self._open)
        done = marks.count("done")
        total = len(self.steps)
        text = (f"status={'done' if done == total and not problems and not held else 'finished'} "
                f"action=task_plan steps={total} completed={done} -- Now give the final "
                f"answer in one or two short sentences in the user's language: what was "
                f"done and how things stand.{tail}")
        self.steps_shown = self.render()
        self.steps = []
        return text

    def render(self) -> str:
        """The plan as the panel shows it."""
        sign = {"done": "✓", "failed": "✕", "": "·"}
        lines = [f"{sign[m]}  {i + 1}. {s}"
                 for i, (s, m) in enumerate(zip(self.steps, self.marks))]
        return "\n".join(([self.goal, ""] if self.goal else []) + lines)


DECLARATION = {
    "name": "task_plan",
    "brief": ("Your checklist for a request that takes two or more actions: start it "
              "before the first action, finish it before the final answer."),
    "description": (
        "Your own checklist for any request that takes TWO OR MORE actions, or one whose "
        "way is not obvious. Call action='start' with the goal and the steps BEFORE the "
        "first action, in the same turn as that action - silently, never read it out. "
        "Then do the steps, checking each result. Before the final answer call "
        "action='finish' with every step's status and the EVIDENCE you have (what a tool "
        "confirmed or what you saw on the screen). It refuses to finish while a step is "
        "missing or was never checked. Not for a single action, a question, or chat."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "start | finish"},
            "goal": {"type": "STRING", "description": "start: what the user wants, in one line"},
            "steps": {
                "type": "ARRAY", "items": {"type": "STRING"},
                "description": "start: the steps in order, one short line each",
            },
            "results": {
                "type": "ARRAY",
                "description": "finish: one entry per step",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "step": {"type": "INTEGER", "description": "step number, from 1"},
                        "status": {"type": "STRING", "description": "done | failed"},
                        "evidence": {"type": "STRING", "description":
                                     "what proves it, or why it failed"},
                    },
                    "required": ["step", "status", "evidence"],
                },
            },
        },
        "required": ["action"],
    },
}
