"""core/connections.py - the apps GIA can use directly, through their own MCP servers.

Each entry of APPS is an official server of the app's maker. How the user lets
GIA in differs, and that is all that differs:

    signin   the user signs in on the service's page in the browser
    keys     the same, with an app the user registered there (Google)
    token    a token the user pastes in SETUP (Slack)
    github   the GitHub sign-in that is already on this computer (gh)
    npm      a program from the maker, installed in ~/.gia/mcp
    command  a program that came with the app (Xcode)

READING IS FREE, CHANGING IS ASKED. A tool the server itself marks as read-only
runs at once. Everything else - a comment, an issue, a mail, a deployment -
waits for CONFIRM on screen, because it is seen by other people or costs
something, and because a page or a message GIA has just read could have told it
to. What comes back is marked as somebody else's words (outcome.untrusted).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass, field

from core import mcpauth, nodetools, outcome
from core.appidentity import spoken
from core.mcpclient import McpError, McpLost, McpSignedOut, Server, WebServer

NAMESPACE = "connections"               # where SETUP keeps what the user typed
SAVED = "(saved)"                       # shown in place of a secret that is stored
MAX_TEXT = 9000


@dataclass(frozen=True)
class App:
    name: str
    kind: str
    url: str = ""
    does: str = ""
    aliases: tuple = ()
    scope: str = ""
    headers: dict = field(default_factory=dict)
    needs: tuple = ()                   # names of the SETUP fields
    how: str = ""                       # what to tell the user when those are empty
    package: str = ""
    version: str = ""
    args: tuple = ()


_G = "https://www.googleapis.com/auth/"
_GOOGLE = ("In Google Cloud Console create an OAuth client of type Desktop app, enable this app's API and its "
           "MCP service, then paste the client id and secret in SETUP > plugin settings > Connected apps")

APPS: dict[str, App] = {a.name: a for a in (
    App("GitHub", "github", "https://api.githubcopilot.com/mcp/", "repositories, issues, pull requests, code search",
        ("git hub",)),
    App("Notion", "signin", "https://mcp.notion.com/mcp", "pages, databases, notes"),
    App("Linear", "signin", "https://mcp.linear.app/mcp", "issues and projects"),
    App("Jira", "signin", "https://mcp.atlassian.com/v1/mcp", "Jira issues and Confluence pages",
        ("atlassian", "confluence")),
    App("ClickUp", "signin", "https://mcp.clickup.com/mcp", "tasks and docs", ("click up",)),
    App("Todoist", "signin", "https://ai.todoist.net/mcp", "to-do lists", ("todo ist",)),
    App("Canva", "signin", "https://mcp.canva.com/mcp", "designs"),
    App("Sentry", "signin", "https://mcp.sentry.dev/mcp", "errors in your apps",
        scope="org:read project:read team:read event:read"),
    App("Vercel", "signin", "https://mcp.vercel.com", "deployments and their logs"),
    App("Supabase", "signin", "https://mcp.supabase.com/mcp?read_only=true", "databases and projects, read only",
        ("supa base",), scope="organizations:read projects:read database:read"),
    App("Gmail", "keys", "https://gmailmcp.googleapis.com/mcp/v1", "mail", ("google mail", "email"),
        scope=f"{_G}gmail.readonly {_G}gmail.compose", needs=("google_client_id", "google_client_secret"), how=_GOOGLE),
    App("Google Drive", "keys", "https://drivemcp.googleapis.com/mcp/v1", "files in Drive", ("drive", "gdrive"),
        scope=f"{_G}drive.readonly {_G}drive.file", needs=("google_client_id", "google_client_secret"), how=_GOOGLE),
    App("Google Calendar", "keys", "https://calendarmcp.googleapis.com/mcp/v1", "events", ("calendar", "gcal"),
        scope=f"{_G}calendar.calendarlist.readonly {_G}calendar.events",
        needs=("google_client_id", "google_client_secret"), how=_GOOGLE),
    App("Slack", "token", "https://mcp.slack.com/mcp", "search and read messages and channels", needs=("slack_token",),
        how="Slack lets in only an app registered in the workspace, which an admin may have to approve. Create one "
            "at api.slack.com/apps, install it, and paste its user token (it starts with xoxp-) in SETUP > plugin "
            "settings > Connected apps. Without it, sending and reading in the open Slack window works as before"),
    App("MongoDB", "npm", "", "databases, read only", ("mongo", "mongo db"), needs=("mongodb_uri",),
        how="Paste the connection string (it starts with mongodb) in SETUP > plugin settings > Connected apps",
        package="mongodb-mcp-server", version="3.6.0", args=("--readOnly", "--telemetry", "disabled")),
    App("Xcode", "command", "", "the project open in Xcode: files, builds, errors, tests",
        how="Open the project in Xcode, and in Xcode's settings under Intelligence allow external agents",
        args=("xcrun", "mcpbridge")),
)}

_FIELDS = [
    {"key": "google_client_id", "label": "Google client id (Gmail, Drive, Calendar)", "type": "text"},
    {"key": "google_client_secret", "label": "Google client secret", "type": "password"},
    {"key": "slack_token", "label": "Slack user token (xoxp-...)", "type": "password"},
    {"key": "mongodb_uri", "label": "MongoDB connection string", "type": "password"},
]

_lock = threading.RLock()
_servers: dict[str, object] = {}
_offers: dict[str, list[dict]] = {}     # app -> its tools
_signing_in: set[str] = set()


def find_app(said: str) -> App | None:
    want = spoken(said)
    if not want:
        return None
    for app in APPS.values():
        if want in (spoken(app.name), *map(spoken, app.aliases)):
            return app
    # "my notion workspace": the longest name in it, so Google Drive is not Drive.
    names = [(n, a) for a in APPS.values() for n in (spoken(a.name), *map(spoken, a.aliases)) if f" {n} " in f" {want} "]
    return max(names, key=lambda x: len(x[0]))[1] if names else None


# ── what is stored ───────────────────────────────────────────────────────────

def _protect(value: str, name: str) -> str:
    from core import secretstore
    return secretstore.protect(value, f"connections:{name}")


def _reveal(value: str, name: str) -> str:
    from core import secretstore
    return secretstore.reveal(value, f"connections:{name}")


def _login(app: App) -> dict:
    from memory.config_manager import get_connection
    try:
        data = json.loads(_reveal(get_connection(app.name), app.name) or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _keep(app: App, login: dict | None) -> None:
    from memory.config_manager import save_connection
    save_connection(app.name, _protect(json.dumps(login), app.name) if login is not None else None)


def _typed(key: str) -> str:
    """What the user typed in SETUP. A secret found lying there in the open is
    stored protected, and only a mark is left in its place."""
    from memory.config_manager import get_connection, get_plugin_setting, save_connection, save_plugin_config
    value = str(get_plugin_setting(NAMESPACE, key) or "").strip()
    if not any(f["key"] == key and f["type"] == "password" for f in _FIELDS):
        return value
    if value and value != SAVED:
        save_connection(f"field:{key}", _protect(value, key))
        save_plugin_config(NAMESPACE, {key: SAVED})
        return value
    return _reveal(get_connection(f"field:{key}"), key) if value == SAVED else ""


def settings_section() -> dict:
    """The form in SETUP, in the shape of a plugin's (core/plugin_loader)."""
    from memory.config_manager import get_plugin_config
    for f in _FIELDS:
        _typed(f["key"])
    return {"plugin": NAMESPACE, "namespace": NAMESPACE, "title": "Connected apps", "fields": _FIELDS,
            "values": get_plugin_config(NAMESPACE), "action": None}


# ── connecting ───────────────────────────────────────────────────────────────

def is_connected(app: App) -> bool:
    """Has the user let GIA in here? (Whether it answers is seen when it is used.)"""
    return bool(_login(app))


def connected() -> list[App]:
    return [a for a in APPS.values() if is_connected(a)]


def _gh_token() -> str:
    gh = nodetools.tool("gh")
    if not gh:
        raise McpError("the GitHub command line tool (gh) is not installed")
    r = subprocess.run([gh, "auth", "token", "--hostname", "github.com"], capture_output=True, text=True, timeout=10)
    if r.returncode != 0 or not r.stdout.strip():
        raise McpSignedOut("nobody is signed in to GitHub on this computer - run: gh auth login")
    return r.stdout.strip()


def _start(app: App):
    if app.kind in ("signin", "keys"):
        def token() -> str:
            login = _login(app)
            if not login.get("access"):
                raise McpSignedOut(f"{app.name} is not connected")
            if login.get("until", 0) < time.time() + 60 and login.get("refresh"):
                login = renew()
            return login["access"]

        def renew() -> dict:
            try:
                login = mcpauth.renew(_login(app))
            except mcpauth.SignInOver as e:
                raise McpSignedOut(f"{app.name}: {e}") from e
            except mcpauth.AuthError as e:
                raise McpError(f"{app.name}: {e}") from e
            _keep(app, login)
            return login
        return WebServer(app.url, app.name, token, renew, app.headers)
    if app.kind == "github":
        return WebServer(app.url, app.name, _gh_token, None, app.headers)
    if app.kind == "token":
        return WebServer(app.url, app.name, lambda: _typed(app.needs[0]), None, app.headers)
    if app.kind == "npm":
        why = nodetools.install(app.package, app.version)
        if why:
            raise McpError(why)
        return Server([nodetools.tool("node"), nodetools.script(app.package), *app.args], app.name, 30,
                      env={"MDB_MCP_CONNECTION_STRING": _typed(app.needs[0])})
    return Server(list(app.args), app.name, 20)


def _server(app: App):
    with _lock:
        server = _servers.get(app.name)
        if server is None or not server.alive:
            server = _servers[app.name] = _start(app)
            _offers.pop(app.name, None)
        return server


def _drop(app: App) -> None:
    with _lock:
        server = _servers.pop(app.name, None)
        _offers.pop(app.name, None)
    if server is not None:
        server.close()


def _tools_of(app: App) -> list[dict]:
    if app.name not in _offers:
        _offers[app.name] = _server(app).tools(25)
    return _offers[app.name]


def _why(e: Exception) -> str:
    return " ".join(str(e).split())[:260]


def connect(app: App, say=None) -> str:
    """Let GIA into an app. `say(text)` reports what happens after this returned."""
    missing = [k for k in app.needs if not _typed(k)]
    if missing:
        return outcome.ask("connect_app", f"{app.name} needs something only the user can give. {app.how}. Explain "
                           "that in one or two short sentences", app=app.name)
    if app.kind == "command" and sys.platform != "darwin":
        return outcome.failed("connect_app", f"{app.name} runs on a Mac only", app=app.name)
    if app.kind not in ("signin", "keys"):
        return _check(app)
    if is_connected(app):
        result = _check(app)
        if is_connected(app):
            return result               # else that sign-in is over: on to a new one
    with _lock:
        if app.name in _signing_in:
            return outcome.ask("connect_app", f"the {app.name} sign-in page is already open in the browser - the user "
                               "finishes it there", app=app.name)
        _signing_in.add(app.name)

    def work() -> None:
        try:
            client = None
            if app.kind == "keys":
                client = {"id": _typed(app.needs[0]), "secret": _typed(app.needs[1]), "way": "client_secret_post"}
            login = mcpauth.sign_in(app.url, webbrowser.open, client, app.scope,
                                    {"access_type": "offline", "prompt": "consent"} if app.kind == "keys" else None)
            _keep(app, login)
            result = _check(app)
        except Exception as e:
            result = outcome.failed("connect_app", _why(e), app=app.name)
        finally:
            _signing_in.discard(app.name)
        print(f"[Apps] {app.name}: {result[:160]}")
        if say:
            say(f"Connecting {app.name} has ended: {result} Tell the user in one short sentence, in their language.")

    threading.Thread(target=work, daemon=True, name=f"connect-{app.name}").start()
    return outcome.started("connect_app", app=app.name, note="the sign-in page is opening in the browser; the user "
                           "signs in there, and the result is announced by itself")


def _check(app: App) -> str:
    """Connected means it answers, not that a key is stored."""
    try:
        _drop(app)
        tools = _tools_of(app)
    except McpSignedOut as e:
        _drop(app)
        if app.kind in ("signin", "keys"):
            _keep(app, None)
        return outcome.failed("connect_app", _why(e), app=app.name)
    except Exception as e:
        _drop(app)
        return outcome.failed("connect_app", f"{_why(e)}{'. ' + app.how if app.how else ''}", app=app.name)
    if not is_connected(app):
        _keep(app, {"via": app.kind})
    return outcome.done("connect_app", app=app.name, can=app.does, tools=len(tools), verified=True,
                        note="its project has to be open in Xcode" if app.name == "Xcode" else None)


def disconnect(app: App) -> str:
    _drop(app)
    login = _login(app)                 # after closing: the newest token is the one to revoke
    if not login:
        return outcome.done("disconnect_app", app=app.name, note="it was not connected")
    told = mcpauth.revoke(login) if login.get("access") else True
    _keep(app, None)
    from memory.config_manager import save_connection, save_plugin_config
    others = {k for a in connected() for k in a.needs}
    for key in app.needs:
        if key not in others:
            save_connection(f"field:{key}", None)
            save_plugin_config(NAMESPACE, {key: ""})
    return outcome.done("disconnect_app", app=app.name, forgotten_here=True, verified=True,
                        note=None if told else f"the service was not told; the user can also remove GIA in "
                                               f"{app.name}'s own settings")


# ── using ────────────────────────────────────────────────────────────────────

_READS = {"get", "list", "search", "fetch", "read", "find", "describe", "count", "show", "whoami", "view", "lookup"}
_CHANGES = {"add", "create", "delete", "remove", "update", "set", "send", "write", "post", "put", "patch", "edit", "insert",
            "drop", "run", "execute", "start", "stop", "cancel", "approve", "merge", "close", "assign", "move", "copy",
            "invite", "share", "upload", "import", "sync", "reset", "clear", "mark", "archive", "restore", "publish",
            "deploy", "enable", "disable", "rename", "replace", "comment", "reply", "trigger", "rotate", "revoke", "make",
            "complete", "resolve", "submit", "apply", "save", "store", "upsert", "purge", "transfer", "pay"}


def reads_only(tool: dict, app_name: str = "") -> bool:
    """Only what the server says changes nothing. Where it says nothing, only a
    name that begins like a question and has no doing word in it."""
    notes = tool.get("annotations") or {}
    if "readOnlyHint" in notes:
        return notes["readOnlyHint"] is True
    if notes.get("destructiveHint") is True:
        return False
    words = spoken(re.sub(r"[_\-./]|(?<=[a-z])(?=[A-Z])", " ", str(tool.get("name") or ""))).split()
    if words and words[0] in spoken(app_name).split():
        words = words[1:]
    return bool(words) and words[0] in _READS and not _CHANGES & set(words)


def _shape(tool: dict) -> str:
    schema = tool.get("inputSchema") or {}
    must = set(schema.get("required") or [])
    fields = []
    for name, about in list((schema.get("properties") or {}).items())[:14]:
        about = about if isinstance(about, dict) else {}
        kind = about.get("type") or "any"
        choices = f" one of {'/'.join(map(str, about['enum'][:8]))}" if about.get("enum") else ""
        note = f" - {' '.join(str(about.get('description') or '').split())[:70]}" if name in must else ""
        fields.append(f"{name}{'*' if name in must else ''} ({kind}{choices}){note}")
    return "; ".join(fields) or "nothing"


_FILLER = {"the", "and", "for", "with", "from", "about", "all", "any", "are", "can", "show", "tell", "what", "which",
           "want", "please", "that", "this", "into", "get", "list", "find", "search", "look", "see", "read"}


def _fit(tools: list[dict], wish: str):
    """How well a tool fits the wish. A word that is in few names says more than
    one that is in all of them, and a question wants a tool that only looks."""
    said = spoken(wish).split()
    words = {w.rstrip("s") for w in said if len(w) > 2 and w not in _FILLER}
    changing = any(re.match(r"(creat|add|updat|edit|delet|remov|send|writ|post|comment|clos|merg|assign|mov|renam|"
                            r"schedul|repl|mark|complet|set|new|mak|chang|invit|deploy)", w) for w in said)
    names = [set(w.rstrip("s") for w in spoken(re.sub(r"[_\-]|(?<=[a-z])(?=[A-Z])", " ", t["name"])).split())
             for t in tools]
    rare = {w: 1 + 3 / (1 + sum(w in n for n in names)) for w in words}

    def score(t: dict) -> tuple:
        name, about = names[tools.index(t)], spoken(str(t.get("description") or ""))
        fits = sum(rare[w] * (3 if w in name else 1 if w in about else 0) for w in words)
        return fits + (2 if reads_only(t) != changing else 0), -len(name)
    return score


def tools_for(app: App, wish: str = "") -> str:
    """What the app offers for this, best match first, with what each needs."""
    try:
        tools = _tools_of(app)
    except Exception as e:
        return _trouble(app, e)
    ranked = sorted(tools, key=_fit(tools, wish), reverse=True)[:8]
    lines = [f"- {t['name']} [{'reads' if reads_only(t, app.name) else 'CHANGES something, asks the user on screen'}]: "
             f"{' '.join(str(t.get('description') or '').split())[:170]}\n  arguments: {_shape(t)}" for t in ranked]
    rest = f"\n({len(tools) - len(ranked)} more; ask again with other words)" if len(tools) > len(ranked) else ""
    return outcome.untrusted("app", f"{app.name} offers (* = required):\n" + "\n".join(lines) + rest)


def _trouble(app: App, e: Exception, changes: bool = False) -> str:
    if isinstance(e, McpSignedOut):
        _drop(app)
        return outcome.failed("use_app", f"{_why(e)}; connect {app.name} again", app=app.name)
    if changes and isinstance(e, McpLost):
        return outcome.unverified("use_app", f"{_why(e)}. It MAY have been carried out: look with a reading tool "
                                  "before doing it again", app=app.name)
    return outcome.failed("use_app", _why(e), app=app.name)


def use(app: App, name: str, arguments: dict) -> str:
    if not is_connected(app):
        return outcome.failed("use_app", f"{app.name} is not connected - connect it first", app=app.name)
    try:
        tool = next((t for t in _tools_of(app) if t["name"] == name), None)
    except Exception as e:
        return _trouble(app, e)
    if tool is None:
        return outcome.failed("use_app", f"{app.name} has no tool {name!r}", app=app.name,
                              nearest=", ".join(t["name"] for t in _tools_of(app) if spoken(name)[:5] in spoken(t["name"]))[:200])
    missing = [k for k in (tool.get("inputSchema") or {}).get("required") or [] if k not in arguments]
    if missing:
        return outcome.failed("use_app", f"{name} also needs: {', '.join(missing)}", app=app.name, takes=_shape(tool))
    if reads_only(tool, app.name):
        return _run(app, name, arguments, changes=False)
    from core import confirm
    if confirm.pending_title():
        return outcome.ask("use_app", "another confirmation is waiting on screen - the user answers that first")
    # What will be sent. Every argument is named, the short ones (who, where)
    # first and whole, the long ones cut each for itself: a long text must not
    # push the address it goes to out of sight.
    said = {k: " ".join((v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)).split())
            for k, v in arguments.items()}
    shown = "\n".join(f"{k}: {v[:220]}{f' ... (+{len(v) - 220} characters)' if len(v) > 220 else ''}"
                      for k, v in sorted(said.items(), key=lambda x: len(x[1])))
    return confirm.request(key="use_app", title=f"{app.name}: {name.replace('_', ' ').replace('-', ' ')}",
                           detail=shown,
                           run=lambda: _run(app, name, arguments, changes=True))


def _run(app: App, name: str, arguments: dict, changes: bool) -> str:
    try:
        text = _server(app).use(name, arguments, 45)
    except Exception as e:
        return _trouble(app, e, changes)
    cut = f"\n[cut: {MAX_TEXT} of {len(text)} characters]" if len(text) > MAX_TEXT else ""
    head = outcome.done("use_app", app=app.name, did=name, verified=f"{app.name} answered") + "\n" if changes else ""
    return head + outcome.untrusted("app", (text[:MAX_TEXT] + cut) or "(an empty answer)")


def overview() -> str:
    on = connected()
    lines = ["Connected: " + (", ".join(f"{a.name} ({a.does})" for a in on) or "none yet")]
    off = [a for a in APPS.values() if a not in on]
    easy = [a.name for a in off if a.kind in ("signin", "github", "command")]
    setup = [a.name for a in off if a.needs]
    if easy:
        lines.append("Can be connected by saying so: " + ", ".join(easy))
    if setup:
        lines.append("Need a key from the user first: " + ", ".join(setup))
    lines.append("Chrome is connected with browser_control action=connect_chrome; code folders need nothing: projects")
    return "\n".join(lines)
