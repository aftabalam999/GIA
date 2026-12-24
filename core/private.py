"""core/private.py - files whose contents never go to a model.

A file tool hands what it reads to the model, and so to whoever runs the model.
"Read ~/.ssh/id_ed25519" - from a misheard word, or from a web page that tells
the assistant to - sent a private key there. The home folder is allowed as a
whole; these places inside it are not.
"""
from __future__ import annotations

import re
from pathlib import Path

_BASE = Path(__file__).resolve().parent.parent
_FOLDERS = {".docker", ".ssh", ".aws", ".gnupg", ".kube", ".azure", ".password-store", "keychains"}
_FILES = {".netrc", ".git-credentials", ".pgpass", ".npmrc", ".pypirc", ".envrc", "credentials.json", "secrets.json",
          "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "secrets.yml", "secrets.yaml", ".htpasswd"}
_ENDINGS = (".pem", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".env")
_LIKE = re.compile(r"^(service[-_]?account|client_secret|gcp[-_]key|firebase-adminsdk).*\.json$|.*-adminsdk-.*\.json$")

WHY = "it holds passwords or keys, which are never opened by the assistant"


def is_private(path) -> bool:
    """Is this a key, a password store, or this program's own settings file?"""
    try:
        p = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    if any(part.lower() in _FOLDERS for part in p.parts):
        return True
    name = p.name.lower()
    if name in _FILES or name == ".env" or (name.startswith(".env.") and not re.search("example|sample|template", name)):
        return True
    if name.endswith(_ENDINGS) or _LIKE.match(name) or p.parts[-2:] == ("gh", "hosts.yml"):
        return True
    if name.endswith(".key"):           # a key - or a Keynote presentation, which is a zip
        try:
            with open(p, "rb") as f:
                return f.read(2) != b"PK"
        except OSError:
            return not p.is_dir()
    config = _BASE / "config"
    return p.is_relative_to(config / "certs") or (p.parent == config and name.startswith("api_keys.json"))


_STARTS = {"launchagents", "launchdaemons", "autostart", ".git", ".claude", ".gia", ".vscode-server", "startup"}
_SHELL = {".zshrc", ".zprofile", ".zshenv", ".zlogin", ".bashrc", ".bash_profile", ".bash_login", ".profile",
          ".gitconfig", "crontab"}
RUNS = ("programs are started from there by themselves, so the assistant does not write to it; "
        "the user can do that themselves")


def runs_by_itself(path) -> bool:
    """Is a file here started later without anybody asking: a login item, a
    shell's start file, a git hook, one of GIA's own tools? Text the assistant
    has read must not be able to put a program there."""
    try:
        p = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    if any(part.lower() in _STARTS for part in p.parts[:-1]) or p.name.lower() in _SHELL:
        return True
    return any(p.is_relative_to(_BASE / own) for own in ("plugins", "actions", "core", "agents", "providers"))
