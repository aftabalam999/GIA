"""
core/handover.py — one result, given exactly once.

A tool that takes a few seconds waits for its own check, so its answer is a
fact. If the check takes too long the tool answers "started" and the result is
spoken when it is known. This decides which of the two happens, once.
"""
from __future__ import annotations

import threading
from typing import Optional


class Handover:
    """One result, given exactly once: to the tool's own answer when it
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
