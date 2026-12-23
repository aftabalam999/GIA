"""core/private.py - files whose contents never go to a model.

A file tool hands what it reads to the model, and so to whoever runs the model.
"Read ~/.ssh/id_ed25519" - from a misheard word, or from a web page that tells
the assistant to - sent a private key there. The home folder is allowed as a
whole; these places inside it are not.
"""
from __future__ import annotations

from pathlib import Path

_BASE = Path(__file__).resolve().parent.parent
_FOLDERS = {".ssh", ".aws", ".gnupg", ".kube", ".azure", ".password-store", "keychains"}
_FILES = {".netrc", ".git-credentials", ".pgpass", ".npmrc", ".pypirc"}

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
    if name in _FILES or name == ".env" or (name.startswith(".env.") and "example" not in name):
        return True
    config = _BASE / "config"
    return p.is_relative_to(config / "certs") or (p.parent == config and name.startswith("api_keys.json"))
