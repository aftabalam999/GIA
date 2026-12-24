"""actions/connected_apps.py - one tool for every app in core/connections.py."""
import json
import threading

from core import connections, outcome
from core.handover import Handover


WAIT_S = 8.0


def connected_apps(parameters: dict, player=None, **_ignored) -> str:
    """Answer in time, or answer "started" and tell the result when it is there: a
    service can take a minute, and the conversation stands still meanwhile."""
    say = getattr(player, "request_say", None)
    if not callable(say):
        return _work(parameters, player)
    hand = Handover()
    what = f"{(parameters or {}).get('app') or ''} {(parameters or {}).get('tool') or (parameters or {}).get('action') or ''}"

    def run() -> None:
        result = _work(parameters, player)
        if not hand.give(result):
            say(f"{what.strip()} has answered: {outcome.brief(result, 6000)}\nGo on with what the user asked, or tell "
                f"them in one or two short sentences, in their language.")

    threading.Thread(target=run, daemon=True, name="connected-app").start()
    return hand.wait(WAIT_S) or outcome.started("connected_apps", wanted=what.strip(), note="it takes longer; the answer "
                                                "comes by itself")


def _work(parameters: dict, player) -> str:
    p = parameters or {}
    action = str(p.get("action") or "list").strip().lower()
    if action == "list":
        return connections.overview()
    said = str(p.get("app") or "").strip()
    app = connections.find_app(said)
    if app is None:
        return outcome.failed("connected_apps", f"there is no connection for {said or 'an app without a name'}",
                              possible=", ".join(connections.APPS))
    try:
        if action == "connect":
            return connections.connect(app, getattr(player, "request_say", None))
        if action == "disconnect":
            return connections.disconnect(app)
        if not connections.is_connected(app):
            return outcome.ask("connected_apps", f"{app.name} is not connected yet - should it be? On yes: "
                               f"action=connect", app=app.name)
        if action == "tools":
            return connections.tools_for(app, str(p.get("wish") or ""))
        if action == "use":
            given = p.get("arguments") or {}
            if isinstance(given, str):
                try:
                    given = json.loads(given)
                except ValueError as e:
                    return outcome.failed("connected_apps", f"arguments is not valid JSON ({e})")
            if not isinstance(given, dict):
                return outcome.failed("connected_apps", "arguments has to be a JSON object")
            return connections.use(app, str(p.get("tool") or "").strip(), given)
    except Exception as e:                                          # noqa: BLE001
        return outcome.failed("connected_apps", f"{type(e).__name__}: {str(e)[:200]}", app=app.name)
    return outcome.failed("connected_apps", f"there is no action {action!r}",
                          valid_actions="list, connect, disconnect, tools, use")


TOOL = {
    "name": "connected_apps",
    "description": (
        "The user's accounts in other services, used directly instead of through the screen: "
        + ", ".join(connections.APPS) + ". For anything about what is IN them - 'my open pull requests', "
        "'find the Notion page about pricing', 'add a task in Todoist', 'which errors are new in Sentry'. "
        "FIRST action='tools' with 'app' and 'wish' (a few English words: what is wanted) to see the exact tool names and "
        "arguments; THEN action='use' with 'tool' and 'arguments' (JSON). Never guess a tool name or an id: look the "
        "id up with a reading tool first. A tool that changes something waits for the user's CONFIRM on screen; that is "
        "normal, say so. action='connect' when the user asks to connect an app (they sign in in the browser "
        "themselves), 'disconnect' to end it, 'list' for what is connected. Opening an app's window is open_app; a "
        "message in the open Slack or WhatsApp window is send_message; a page in the browser is browser_control; code on "
        "this computer is projects."
    ),
    "brief": "Uses connected services (GitHub, Notion, Jira...): tools, then use.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "list | connect | disconnect | tools | use"},
            "app": {"type": "STRING", "description": "Which app, as in the list above"},
            "wish": {"type": "STRING", "description": "tools: what is wanted, in a few English words"},
            "tool": {"type": "STRING", "description": "use: the exact name from action='tools'"},
            "arguments": {"type": "STRING", "description": "use: the tool's arguments as a JSON object"},
        },
        "required": ["action"],
    },
    "handler": connected_apps,
}
