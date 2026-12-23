"""
BackgroundMonitor — user-configured topic watching.
Checks DDG news once per day per topic; alerts GIA when a new headline appears.
No crypto, no finance, no uninvited tracking.
"""
import hashlib
import json
import re
import unicodedata
from datetime import datetime


# ── Blocked categories (never monitor regardless of what user says) ────────────

_BLOCKED = {
    # Brand / asset names — spelled the same in every language
    "bitcoin", "ethereum", "dogecoin", "solana", "binance",
    "nft", "blockchain", "defi", "altcoin", "memecoin", "coin", "token",
    # spellings of the "crypto" root across different languages
    "crypto", "kripto", "cripto", "krypto", "крипто", "仮想通貨", "暗号資産",
    "cryptocurrency",
}

def _is_blocked(topic: str) -> bool:
    # Whole words ("deficit" is not "defi"), and any word with "crypto" in it.
    words = re.findall(r"\w+", topic.lower())
    roots = ("crypto", "kripto", "cripto", "krypto", "крипто", "仮想通貨", "暗号資産")
    return any(w in _BLOCKED or any(r in w for r in roots) for w in words)


# ── Slug / hash helpers ────────────────────────────────────────────────────────

def _slug(topic: str) -> str:
    # Combining marks belong to their letters: \w drops the vowel signs of Hindi,
    # and a-z alone turned every topic in another script into the same "".
    text = "".join(c if c.isalnum() or unicodedata.category(c).startswith("M") else " "
                   for c in topic.lower())
    return "_".join(text.split())[:60]

def _title_hash(title: str) -> str:
    return hashlib.md5(title.encode("utf-8", errors="ignore")).hexdigest()[:12]


# ── Memory I/O ─────────────────────────────────────────────────────────────────

def _load() -> dict:
    from memory.memory_manager import load_memory
    data = load_memory().get("monitors", {})
    return data if isinstance(data, dict) else {}

def _change(fn):
    """Read, change and write the topics as one step -> what `fn` returned."""
    from memory import memory_manager as mm
    with mm._lock:
        memory = mm.load_memory()
        monitors = memory.get("monitors")
        if not isinstance(monitors, dict):
            monitors = memory["monitors"] = {}
        before = json.dumps(monitors, sort_keys=True)
        said = fn(monitors)
        if json.dumps(monitors, sort_keys=True) != before:
            mm._write(memory)
        return said


# ── Public API ─────────────────────────────────────────────────────────────────

def add_monitor(topic: str) -> str:
    topic = topic.strip()
    if not topic:
        return "Please specify a topic to monitor."
    if _is_blocked(topic):
        return "I don't monitor crypto or financial topics."

    def add(monitors):
        slug = _slug(topic)
        if not slug:
            return "Please specify a topic to monitor."
        if slug in monitors:
            return f"Already monitoring: {monitors[slug]['topic']}"
        monitors[slug] = {
            "topic":      topic,
            "added":      datetime.now().strftime("%Y-%m-%d"),
            "last_check": "",
            "last_hash":  "",
        }
        return f"Now monitoring: {topic}"

    return _change(add)


def remove_monitor(topic: str) -> str:
    topic = topic.strip().lower()

    def remove(monitors):
        if not topic:
            return "Which topic should I stop monitoring?"
        # The exact topic first, then one that contains the words.
        key = _slug(topic)
        if key not in monitors:
            key = next((k for k, v in monitors.items() if topic in v.get("topic", "").lower()), None)
        if key is None:
            return f"Not found in monitored topics: {topic}"
        return f"Stopped monitoring: {monitors.pop(key)['topic']}"

    return _change(remove)


def list_monitors() -> list[str]:
    return [v.get("topic", k) for k, v in _load().items()]


def check_all() -> list[str]:
    """
    Run all pending topic checks (once per day per topic).
    Returns a list of [MONITOR_ALERT] strings — empty if nothing new.
    """
    from actions.web_search import _ddg_news

    monitors = _load()
    if not monitors:
        return []

    today   = datetime.now().strftime("%Y-%m-%d")
    alerts  = []
    changed = False

    for slug, data in monitors.items():
        if data.get("last_check") == today:
            continue                     # already checked today

        topic = data.get("topic", slug)
        try:
            results = _ddg_news(topic, max_results=5)
            if not results:
                monitors[slug]["last_check"] = today
                changed = True
                continue

            top   = results[0]
            title = top.get("title", "").strip()
            if not title:
                continue

            h = _title_hash(title)
            monitors[slug]["last_check"] = today
            changed = True

            if h == data.get("last_hash"):
                continue                 # same headline as last check — no alert

            monitors[slug]["last_hash"] = h

            snippet = top.get("snippet", "")[:150]
            source  = top.get("source", "")
            parts   = [f"[MONITOR_ALERT] {topic}", f"Headline: {title}"]
            if snippet:
                parts.append(snippet)
            if source:
                parts.append(f"Source: {source}")
            alerts.append("\n".join(parts))
            print(f"[Monitor] 🔔 New headline for '{topic}': {title[:60]}")

        except Exception as e:
            print(f"[Monitor] ⚠️ Check failed for '{topic}': {e}")

    if changed:
        # The news took a while: only these results are written, so a topic
        # added or removed meanwhile stays that way.
        def note(now):
            for slug, data in monitors.items():
                if slug in now:
                    now[slug].update(last_check=data.get("last_check", ""),
                                     last_hash=data.get("last_hash", ""))
        _change(note)

    return alerts
