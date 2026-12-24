"""actions/projects.py - work in the user's own code folders.

Files are read and changed through the official MCP filesystem server
(@modelcontextprotocol/server-filesystem), started for ONE folder at a time: it
refuses every path outside it, also through links. On top of that, here:

  * keys and .env files are never opened (core/private.py),
  * before a file is changed it is copied to .gia_backup, and "undo" puts it back,
  * a change is an exact replacement of text that has to be there, read back after,
  * a commit is asked for on screen, with the list of files in it. There is no push.

VS Code offers no MCP server that others could steer it through, so opening a
file at a line and comparing two files use its own `code` command.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from core import nodetools, outcome
from core.mcpclient import McpError, Server
from core.private import RUNS, WHY, is_private, runs_by_itself

PACKAGE, VERSION = "@modelcontextprotocol/server-filesystem", "2.5.0"
SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", "target", ".gia_backup",
        ".idea", ".gradle", "Pods", "DerivedData", ".dart_tool"}
MAX_READ = 14000
_OWN = Path(__file__).resolve().parent.parent

_lock = threading.RLock()
_server: tuple[Path, Server] | None = None
_last: Path | None = None               # "in it" means the folder of the request before


def _say(status, reason, **facts):
    return getattr(outcome, status)("projects", reason, **facts)


def _folder(said: str) -> tuple[Path | None, str]:
    global _last
    if not said:
        return (_last, "") if _last and _last.is_dir() else (None, _say("ask", "which project folder?"))
    from actions.open_app import _resolve_path
    path, why = _resolve_path(said)
    if path is None:
        return None, _say("ask" if "several match" in why else "failed", why)
    if not path.is_dir():
        return None, _say("failed", f"{path.name} is a file, not a folder")
    path = path.resolve()
    home = Path.home().resolve()
    inner = path.relative_to(home).parts if path.is_relative_to(home) else ()
    if not inner or inner[0] == "Library" or any(part.startswith(".") for part in inner) or is_private(path):
        return None, _say("failed", "pick a project folder inside your home folder", folder=path)
    _last = path
    return path, ""


def _files(root: Path) -> Server:
    """The file server for this folder, started when another one was open."""
    global _server
    with _lock:
        if _server and _server[0] == root and _server[1].alive:
            return _server[1]
        why = nodetools.install(PACKAGE, VERSION)
        if why:
            raise McpError(why)
        if _server:
            _server[1].close()
        _server = (root, Server([nodetools.tool("node"), nodetools.script(PACKAGE), root], "project files"))
        return _server[1]


def _inside(root: Path, said: str, must_exist: bool = True) -> tuple[Path | None, str]:
    """A file of the project by its path, or by its name when only one has it."""
    said = str(said or "").strip().strip("\"'")
    if not said:
        return None, _say("ask", "which file?")
    path = (root / os.path.expanduser(said)).resolve()
    if not path.is_relative_to(root):
        return None, _say("failed", "that file is outside the project folder", file=said)
    if not path.exists() and must_exist:
        same = [p for p in _walk(root) if p.name.lower() == Path(said).name.lower()
                or p.stem.lower() == Path(said).name.lower()]
        if len(same) != 1:
            if same:
                names = ", ".join(str(p.relative_to(root)) for p in same[:6])
                return None, _say("ask", f"which one: {names}?")
            return None, _say("failed", f"there is no file {said!r} in {root.name}")
        path = same[0].resolve()
        if not path.is_relative_to(root):
            return None, _say("failed", "that file is a link to somewhere outside the project", file=said)
    if ".git" in path.relative_to(root).parts:
        return None, _say("failed", "git's own files are not for editing", file=said)
    if is_private(path):
        return None, _say("failed", WHY, file=path.name)
    return path, ""


def _walk(root: Path, limit: int = 20000):
    seen = 0
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not (d.startswith(".") and d != ".github"))
        for name in sorted(names):
            seen += 1
            if seen > limit:
                return
            if name in (".DS_Store", "Thumbs.db"):
                continue
            path = Path(folder) / name
            if path.is_symlink() and not path.resolve().is_relative_to(root):
                continue                    # a link that leads out of the project
            yield path


# ── reading ──────────────────────────────────────────────────────────────────

def _overview(root: Path) -> str:
    files = list(_walk(root))
    lines, by_kind = [], {}
    for p in files:
        by_kind[p.suffix or p.name] = by_kind.get(p.suffix or p.name, 0) + 1
    for p in files[:150]:
        lines.append(str(p.relative_to(root)))
    kinds = ", ".join(f"{n} {k}" for k, n in sorted(by_kind.items(), key=lambda x: -x[1])[:8])
    more = f"\n... and {len(files) - 150} more files" if len(files) > 150 else ""
    git = _git(root, "branch", "--show-current")
    return outcome.untrusted("project", f"{root.name}: {len(files)} files ({kinds})"
                             f"{f', git branch {git[1].strip()}' if git[0] else ''}\n" + "\n".join(lines) + more)


def _read(root: Path, path: Path, start: int, end: int) -> str:
    with open(path, "rb") as f:
        if b"\x00" in f.read(8192):
            return _say("failed", f"{path.name} is not a text file")
    text = _files(root).call("read_text_file", path=str(path))
    lines = text.splitlines()
    first = max(1, start or 1)
    part = lines[first - 1:end or None]
    out, size = [], 0
    for n, line in enumerate(part, first):
        size += len(line) + 7
        if size > MAX_READ:
            out.append(f"[cut here: {path.name} has {len(lines)} lines; ask for start and end]")
            break
        out.append(f"{n:5}  {line}")
    return outcome.untrusted("project", f"{path.relative_to(root)} ({len(lines)} lines)\n" + "\n".join(out))


def _search(root: Path, words: str) -> str:
    if not words:
        return _say("ask", "what to look for?")
    hits, deadline, whole = [], time.monotonic() + 8, True
    want = words.lower()
    for p in _walk(root):
        if time.monotonic() > deadline or len(hits) >= 60:
            whole = False
            break
        if is_private(p):
            continue
        try:
            if p.stat().st_size > 2_000_000:
                continue
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        for n, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
            if want in line.lower():
                hits.append(f"{p.relative_to(root)}:{n}: {line.strip()[:160]}")
                if len(hits) >= 60:
                    break
    if not hits:
        return (f"'{words}' is not in any file of {root.name}." if whole else
                _say("unverified", f"'{words}' was not found in the part that could be searched in time"))
    return outcome.untrusted("project", "\n".join(hits) + ("" if whole else "\n[stopped here; there may be more]"))


# ── changing ─────────────────────────────────────────────────────────────────

def _change(root: Path, path: Path, act, label: str, holds) -> str:
    """Back up, change, read back. `holds(text)` says whether it is now as wanted."""
    from core.undo import CannotUndo, push_undo
    if runs_by_itself(path):
        return _say("failed", RUNS + (" (GIA's own code is changed with dev_agent)" if _OWN in path.parents else ""),
                    file=path.relative_to(root))
    before = path.read_bytes() if path.exists() else None
    saved = None
    if before is not None:
        saved = path.parent / ".gia_backup" / time.strftime("%Y%m%d-%H%M%S") / path.name
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, saved)
    act()
    after = path.read_bytes()
    if not holds(after.decode("utf-8", "replace")):
        return _say("failed", "the file does not hold the change", file=path.relative_to(root), backup=saved)

    def undo():
        if not path.exists() or path.read_bytes() != after:
            raise CannotUndo(f"'{path.name}' was changed since, and that work would be lost.")
        if before is None:
            from actions.file_controller import _discard
            _discard(path)
            return f"Removed '{path.name}'."
        path.write_bytes(before)
        return f"'{path.name}' is as it was."
    push_undo(f"{label} {path.name}", undo)
    return outcome.done("projects", file=path.relative_to(root), did=label, verified="read back",
                        undo="say undo to take it back")


def _edit(root: Path, path: Path, old: str, new: str) -> str:
    if not old:
        return _say("failed", "'old' is missing: the exact text to replace, as it stands in the file (read it first)")
    text = path.read_text(encoding="utf-8")         # not UTF-8 raises: such a file is left alone
    count = text.replace("\r\n", "\n").count(old.replace("\r\n", "\n"))
    if count != 1:
        return _say("failed", "that text is not in the file - read it again" if not count else
                    f"that text is there {count} times - give more of the lines around it", file=path.relative_to(root))
    want = text.replace("\r\n", "\n").replace(old.replace("\r\n", "\n"), new.replace("\r\n", "\n"))
    crlf = "\r\n" in text

    def act():
        _files(root).call("edit_file", path=str(path), edits=[{"oldText": old, "newText": new}])
        now = path.read_bytes().decode("utf-8")
        if crlf and "\r\n" not in now:              # the server writes \n; the file keeps its own
            path.write_bytes(now.replace("\n", "\r\n").encode("utf-8"))
    return _change(root, path, act, "edited", lambda now: now.replace("\r\n", "\n") == want)


def _create(root: Path, path: Path, content: str) -> str:
    if path.exists():
        return _say("ask", f"{path.name} is already there - change it, or use another name?")
    path.parent.mkdir(parents=True, exist_ok=True)
    return _change(root, path, lambda: _files(root).call("write_file", path=str(path), content=content), "created",
                   lambda now: now == content)


# ── git ──────────────────────────────────────────────────────────────────────

def _filters(root: Path) -> list[str]:
    """Names of the filter programs THIS repository sets for itself. Asking git
    for its settings starts none of them."""
    git = nodetools.tool("git")
    r = subprocess.run([git, "-C", str(root), "config", "--show-scope", "--name-only", "--get-regexp", r"^filter\."],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
    names = {line.split(None, 1)[1].split(".", 1)[1].rsplit(".", 1)[0] for line in r.stdout.splitlines()
             if line.startswith(("local", "worktree")) and line.count(".") >= 2}
    return sorted(names)


def _git(root: Path, *args, timeout: int = 20, looking: bool = True) -> tuple[bool, str]:
    git = nodetools.tool("git")
    if not git:
        return False, "git is not installed"
    # A repository can name programs to run (a pager, a monitor, a diff tool):
    # looking at somebody's code must not start them.
    safe = ["-c", "core.fsmonitor=false", "-c", "core.pager=cat", "-c", "color.ui=false"]
    try:
        if looking:
            safe += ["-c", f"core.hooksPath={os.devnull}"]
            for name in _filters(root):
                for part in ("clean", "smudge", "process"):
                    safe += ["-c", f"filter.{name}.{part}="]
                safe += ["-c", f"filter.{name}.required=false"]
        r = subprocess.run([git, "-C", str(root), *safe, *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    except subprocess.TimeoutExpired:
        return False, "git did not finish in time"
    return r.returncode == 0, r.stdout if r.returncode == 0 else (r.stderr or r.stdout).strip()


def _git_look(root: Path, action: str, file: str) -> str:
    args = {"status": ("status", "--short", "--branch"), "log": ("log", "--oneline", "--decorate", "-15"),
            "branches": ("branch", "--all", "--verbose"),
            "diff": ("diff", "--no-ext-diff", "--no-textconv", "--stat", "--patch", "HEAD")}[action]
    if file:
        path, why = _inside(root, file)
        if path is None:
            return why
        args += ("--", str(path))
    elif action == "diff":
        ok, changed = _git(root, "diff", "--no-ext-diff", "--name-only", "-z", "--relative", "HEAD")
        hidden = [f for f in changed.split("\0") if f and is_private(root / f)] if ok else []
        args += ("--", ".", *(f":(exclude,literal){f}" for f in hidden))
    ok, text = _git(root, *args)
    if not ok:
        return _say("failed", text[:300], folder=root.name)
    if not text.strip():
        return f"{root.name}: nothing has changed." if action == "diff" else f"{root.name}: nothing to show."
    return outcome.untrusted("project", text[:MAX_READ] + ("\n[cut here]" if len(text) > MAX_READ else ""))


def _commit(root: Path, message: str) -> str:
    if not message:
        return _say("ask", "what should the commit message be?")
    ok, top = _git(root, "rev-parse", "--show-toplevel")
    if not ok:
        return _say("failed", top[:300], folder=root.name)
    if _filters(root):
        return _say("failed", "this repository runs its own programs on every commit (git filters); the user commits "
                    "here themselves", folder=root.name)
    top = Path(top.strip())
    # Only this folder, when it is a part of a bigger repository; git names the
    # files from the top.
    ok, text = _git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--", ".")
    if not ok:
        return _say("failed", text[:300], folder=root.name)
    parts, files, i = text.split("\0"), [], 0
    while i < len(parts) and parts[i]:
        files.append(parts[i][3:])
        if parts[i][0] in "RC" or parts[i][1] in "RC":
            i += 1                                  # the old name follows; it belongs to the change
            if "R" in parts[i - 1][:2]:
                files.append(parts[i])
        i += 1
    files = [f for f in files if ".gia_backup/" not in f"/{f}"]
    secret = [f for f in files if is_private(top / f)]
    files = [f for f in files if f not in secret]
    if not files:
        return _say("failed", "there is nothing to commit" + (f" except {', '.join(secret[:4])}, which holds secrets"
                                                              if secret else ""), folder=root.name)
    from core import confirm
    if confirm.pending_title():
        return _say("ask", "another confirmation is waiting on screen - the user answers that first")
    branch = _git(root, "branch", "--show-current")[1].strip()

    def run() -> str:
        names = [f":(top,literal){f}" for f in files]
        # What is already staged as gone (a rename's old name) cannot be added again.
        known = set(_git(top, "ls-files", "-z")[1].split("\0"))
        fresh = [n for f, n in zip(files, names) if f in known or os.path.lexists(top / f)]
        good, said = _git(root, "add", "--all", "--", *fresh) if fresh else (True, "")
        if good:
            good, said = _git(root, "commit", "-m", message, "--", *names, timeout=90, looking=False)
        if not good:
            return _say("failed", f"git: {said[-300:]}", folder=root.name)
        if _git(root, "status", "--porcelain", "--", *names)[1].strip():
            return _say("unverified", "a commit was made, but some of those files still show changes", folder=root.name)
        return outcome.done("projects", committed=_git(root, "log", "-1", "--oneline")[1].strip(), files=len(files),
                            branch=branch, pushed=False, verified=True)
    listed = ", ".join(files[:12]) + (f" and {len(files) - 12} more" if len(files) > 12 else "")
    left = f"  (left out, it holds secrets: {', '.join(secret[:4])})" if secret else ""
    return confirm.request(key="git_commit", title=f"Commit {len(files)} files in {root.name} ({branch})",
                           detail=f"\"{message[:120]}\": {listed}{left}", run=run)


# ── VS Code ──────────────────────────────────────────────────────────────────

def _code(root: Path, *args) -> tuple[bool, str]:
    from actions.open_app import _editor_cli
    cli = _editor_cli("Visual Studio Code")
    if not cli:
        return False, "VS Code is not installed"
    r = subprocess.run([cli, *map(str, args)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=30)
    return r.returncode == 0, (r.stderr or r.stdout).strip()[-200:]


def _open(root: Path, file: str, line: int, other: str) -> str:
    if not file:
        from actions.open_app import open_app
        return open_app({"app_name": "Visual Studio Code", "path": str(root)})
    path, why = _inside(root, file)
    if path is None:
        return why
    if other:
        second, why = _inside(root, other)
        if second is None:
            return why
        ok, said = _code(root, "--reuse-window", "--diff", path, second)
        name = second.name
    else:
        # The project first, so the file opens in its window and not in another's.
        ok, said = _code(root, root, "--goto", f"{path}:{line or 1}")
        name = path.name
    if not ok:
        return _say("failed", said or "VS Code did not take it")
    from actions.open_app import _app_window_titles, _editor_cli
    for _ in range(12):
        titles = _app_window_titles("Visual Studio Code", _editor_cli("Visual Studio Code"))
        if any(name.lower() in t.lower() for t in titles):
            return outcome.done("projects", opened=path.relative_to(root), line=line or None, editor="VS Code",
                                verified="its window shows it")
        time.sleep(0.5)
    return _say("unverified", "VS Code took it, but no window shows that file yet", file=path.relative_to(root))


# ── the tool ─────────────────────────────────────────────────────────────────

def _number(value) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def projects(parameters: dict, player=None, **_ignored) -> str:
    p = parameters or {}
    action = str(p.get("action") or "overview").strip().lower()
    file = str(p.get("file") or "").strip()
    try:
        root, why = _folder(str(p.get("project") or "").strip())
        if root is None:
            return why
        if action == "overview":
            return _overview(root)
        if action == "search":
            return _search(root, str(p.get("text") or "").strip())
        if action in ("status", "diff", "log", "branches"):
            return _git_look(root, action, file)
        if action == "commit":
            return _commit(root, str(p.get("text") or "").strip())
        if action == "open":
            return _open(root, file, _number(p.get("start")), str(p.get("compare_with") or "").strip())
        if action == "create":
            path, why = _inside(root, file, must_exist=False)
            return why if path is None else _create(root, path, str(p.get("new") or ""))
        if action in ("read", "edit"):
            path, why = _inside(root, file)
            if path is None:
                return why
            if not path.is_file():
                return _say("failed", f"{path.name} is a folder")
            if action == "read":
                return _read(root, path, _number(p.get("start")), _number(p.get("end")))
            return _edit(root, path, str(p.get("old") or ""), str(p.get("new") or ""))
    except UnicodeDecodeError:
        return _say("failed", "that file is not plain UTF-8 text, so it was left alone", file=file)
    except Exception as e:                                          # noqa: BLE001
        return _say("failed", f"{type(e).__name__}: {' '.join(str(e).split())[:240]}")
    return _say("failed", f"there is no action {action!r}",
                valid_actions="overview, search, read, edit, create, open, status, diff, log, branches, commit")


TOOL = {
    "name": "projects",
    "description": (
        "Works inside the user's code projects and folders on this computer. 'project' is the folder's name as they say "
        "it ('U project', 'NeuGo'); leave it out to go on in the same one. overview: its files. search: 'text' in all "
        "files. read: a 'file' (start / end = lines). edit: replace 'old' (exact text, read the file first) by 'new' - it "
        "is backed up and undo takes it back. create: a new 'file' with 'new' as its content. open: in VS Code - the whole "
        "project, a 'file' at line 'start', or two files side by side with 'compare_with'. status, diff, log, branches: "
        "git, only looking. commit: 'text' is the message; the user confirms on screen. Use it for one small known "
        "change; a feature or a bug hunt over several files is dev_agent. Files that are not in a project are "
        "file_controller."
    ),
    "brief": "Reads, searches, edits and opens files of a code project; looks at git.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "overview | search | read | edit | create | open | status | "
                                                        "diff | log | branches | commit"},
            "project": {"type": "STRING", "description": "The folder's name or path"},
            "file": {"type": "STRING", "description": "A file in it, by path or just its name"},
            "text": {"type": "STRING", "description": "search: what to find. commit: the message"},
            "old": {"type": "STRING", "description": "edit: the exact text to replace"},
            "new": {"type": "STRING", "description": "edit: what comes instead. create: the content"},
            "start": {"type": "INTEGER", "description": "read / open: the first line"},
            "end": {"type": "INTEGER", "description": "read: the last line"},
            "compare_with": {"type": "STRING", "description": "open: a second file to compare with"},
        },
        "required": ["action"],
    },
    "handler": projects,
}
