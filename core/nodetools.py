"""core/nodetools.py - MCP servers that are Node programs: found, installed, started.

They live in ~/.gia/mcp, each at one pinned version, installed without running any
of the package's own install scripts.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

HOME = Path.home() / ".gia" / "mcp"
NEEDED = "Node.js is needed for this (version 20.19 or newer) - the user can install it from nodejs.org"


def tool(name: str) -> str:
    """node, npm, gh... also where an app not started from a terminal does not look."""
    places = os.pathsep.join([os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"])
    return shutil.which(name, path=places) or ""


def _about(package: str) -> dict:
    try:
        return json.loads((HOME / "node_modules" / package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def script(package: str, name: str = "") -> Path | None:
    """The file to run, as the package itself names it."""
    entry = _about(package).get("bin")
    if isinstance(entry, dict):
        entry = entry.get(name) or next(iter(entry.values()), None)
    return (HOME / "node_modules" / package / entry).resolve() if entry else None


def installed(package: str, version: str) -> bool:
    path = script(package)
    return _about(package).get("version") == version and path is not None and path.exists()


def install(package: str, version: str) -> str:
    """"" when it is there now, else why not."""
    if installed(package, version):
        return ""
    node, npm = tool("node"), tool("npm")
    if not node or not npm:
        return NEEDED
    HOME.mkdir(parents=True, exist_ok=True)
    try:
        env = {**os.environ, "PATH": os.pathsep.join([str(Path(node).parent), os.environ.get("PATH", "")])}
        r = subprocess.run([npm, "install", "--prefix", str(HOME), "--ignore-scripts", "--no-audit", "--no-fund",
                            f"{package}@{version}"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, env=env)
        why = (r.stderr or r.stdout).strip()[-200:]
    except Exception as e:
        why = str(e)
    return "" if installed(package, version) else f"it could not be installed: {why}"
