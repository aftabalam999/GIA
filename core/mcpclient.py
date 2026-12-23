"""core/mcpclient.py - talk to one MCP server (Model Context Protocol) over stdio.

A server is a program that offers tools: started here as a child process, it
takes one JSON-RPC message per line and answers the same way. This is all GIA
needs of the protocol, so it needs no extra package.

    server = Server([node, script, ...], name="chrome")
    text = server.call("list_pages")           # raises McpError when it did not work
    server.close()
"""
from __future__ import annotations

import atexit
import json
import queue
import subprocess
import sys
import threading
import time

PROTOCOL = "2025-06-18"


class McpError(RuntimeError):
    """The server answered with an error, or is gone."""


class McpTimeout(McpError):
    """No answer in time. The server is still there and may yet answer."""


class Server:
    def __init__(self, command: list, name: str, start_timeout: float = 15.0):
        self.name = name
        self._id = 0
        self._send_lock = threading.Lock()
        self._waiting: dict[int, queue.Queue] = {}
        self._last_error = ""
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
        self._proc = subprocess.Popen([str(c) for c in command], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, encoding="utf-8", errors="replace", bufsize=1, **flags)
        atexit.register(self.close)
        threading.Thread(target=self._read, daemon=True, name=f"mcp-{name}").start()
        threading.Thread(target=self._read_errors, daemon=True, name=f"mcp-{name}-err").start()
        try:
            self._request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                         "clientInfo": {"name": "gia", "version": "1.0"}}, start_timeout)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except McpError:
            self.close()
            raise

    @property
    def alive(self) -> bool:
        return self._proc.poll() is None

    def call(self, tool: str, timeout: float = 15.0, **arguments) -> str:
        """Use one of the server's tools -> the text it answered."""
        result = self._request("tools/call", {"name": tool, "arguments": arguments}, timeout)
        text = "\n".join(str(part.get("text") or "") for part in result.get("content") or []
                         if part.get("type") == "text")
        if result.get("isError"):
            raise McpError(text.strip() or f"{tool} failed")
        return text

    def close(self) -> None:
        atexit.unregister(self.close)
        if not self.alive:
            return
        try:
            self._proc.stdin.close()            # the protocol's way to say goodbye
            self._proc.wait(timeout=2)
        except Exception:
            self._proc.kill()

    # ── the wire ─────────────────────────────────────────────────────────────
    def _send(self, message: dict) -> None:
        try:
            with self._send_lock:
                self._proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise McpError(f"the {self.name} server has stopped {self._last_error}".strip()) from e

    def _request(self, method: str, params: dict, timeout: float) -> dict:
        box: queue.Queue = queue.Queue(1)
        with self._send_lock:
            self._id += 1
            number = self._id
            self._waiting[number] = box
        try:
            self._send({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
            deadline = time.monotonic() + timeout
            while True:
                try:
                    answer = box.get(timeout=max(0.01, min(0.5, deadline - time.monotonic())))
                    break
                except queue.Empty:
                    if not self.alive:
                        raise McpError(f"the {self.name} server has stopped {self._last_error}".strip())
                    if time.monotonic() >= deadline:
                        raise McpTimeout(f"the {self.name} server did not answer in {timeout:.0f} seconds")
        finally:
            self._waiting.pop(number, None)
        if "error" in answer:
            raise McpError(str((answer["error"] or {}).get("message") or answer["error"]))
        return answer.get("result") or {}

    def _read(self) -> None:
        for line in self._proc.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue                        # something printed that is not a message
            if not isinstance(message, dict) or "id" not in message:
                continue                        # a notification
            if "method" in message:             # it asks us something; we offer nothing
                reply = ({"result": {}} if message["method"] == "ping" else
                         {"error": {"code": -32601, "message": "not supported"}})
                try:
                    self._send({"jsonrpc": "2.0", "id": message["id"], **reply})
                except McpError:
                    return
                continue
            box = self._waiting.get(message["id"])
            if box is not None:
                box.put(message)

    def _read_errors(self) -> None:
        for line in self._proc.stderr:
            if line.strip():
                self._last_error = f"({line.strip()[:200]})"
