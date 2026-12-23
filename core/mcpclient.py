"""core/mcpclient.py - talk to one MCP server (Model Context Protocol).

A server offers tools. It is either a program started here (Server: one JSON-RPC
message per line, in and out) or a service on the internet (WebServer: the same
messages over HTTPS). This is all GIA needs of the protocol, so it needs no
extra package.

    server = Server([node, script, ...], name="chrome")
    text = server.call("list_pages")           # raises McpError when it did not work
    server.close()
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import sys
import threading
import time

PROTOCOL = "2025-06-18"


class McpError(RuntimeError):
    """The server answered with an error, or is gone."""


class McpLost(McpError):
    """The request went out and no answer came back: it may have been carried out."""


class McpTimeout(McpLost):
    """No answer in time. The server is still there and may yet answer."""


class McpSignedOut(McpError):
    """The service wants the user to sign in (again)."""


class _Tools:
    """What both kinds of server can do, over their own _request()."""
    name = ""

    def call(self, tool: str, timeout: float = 15.0, **arguments) -> str:
        """Use one of the server's tools -> the text it answered."""
        return self.use(tool, arguments, timeout)

    def use(self, tool: str, arguments: dict, timeout: float = 15.0) -> str:
        result = self._request("tools/call", {"name": tool, "arguments": arguments}, timeout)
        text = "\n".join(_text(part) for part in result.get("content") or [])
        if not text.strip() and result.get("structuredContent") is not None:
            text = json.dumps(result["structuredContent"], ensure_ascii=False)
        if result.get("isError"):
            raise McpError(text.strip() or f"{tool} failed")
        return text

    def tools(self, timeout: float = 15.0) -> list[dict]:
        """Every tool it offers, all pages of the list."""
        out, cursor = [], None
        for _ in range(20):
            page = self._request("tools/list", {"cursor": cursor} if cursor else {}, timeout)
            out += [t for t in page.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return out


def _text(part: dict) -> str:
    if part.get("type") == "text":
        return str(part.get("text") or "")
    if part.get("type") == "resource":
        return str((part.get("resource") or {}).get("text") or "")
    if part.get("type") == "resource_link":
        return f"{part.get('name') or ''} {part.get('uri') or ''}".strip()
    return ""


_HELLO = {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "gia", "version": "1.0"}}


class WebServer(_Tools):
    """An MCP server on the internet. `token()` gives the current access token;
    `renew()` is called once when the service no longer takes it."""

    def __init__(self, url: str, name: str, token=None, renew=None, headers: dict | None = None):
        import httpx
        self.url, self.name, self._token, self._renew = url, name, token, renew
        self._headers, self._session, self._id = dict(headers or {}), "", 0
        self._version, self._used, self._lock = "", "", threading.RLock()
        self._web = httpx.Client(follow_redirects=False)
        self._hello()

    alive = True

    def _hello(self) -> None:
        self._session = self._version = ""
        answer = self._request("initialize", _HELLO, 20.0)
        self._version = str(answer.get("protocolVersion") or PROTOCOL)
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, 15.0)

    def close(self) -> None:
        try:
            if self._session:
                # With the last token as it is: saying goodbye must not renew it.
                self._web.delete(self.url, headers=self._head(self._used), timeout=3)
        except Exception:
            pass
        self._web.close()

    def _head(self, access: str = "") -> dict:
        head = {"Accept": "application/json, text/event-stream", "User-Agent": "GIA-desktop-assistant",
                **self._headers}
        if self._token:
            self._used = access or self._token()
            head["Authorization"] = f"Bearer {self._used}"
        if self._session:
            head["Mcp-Session-Id"] = self._session
        if self._version:
            head["MCP-Protocol-Version"] = self._version
        return head

    def _post(self, message: dict, timeout: float) -> dict:
        """Send one message -> the answer to it ({} for a notification)."""
        import httpx
        deadline = time.monotonic() + timeout
        try:
            with self._web.stream("POST", self.url, json=message, headers=self._head(),
                                  timeout=httpx.Timeout(timeout, connect=10)) as r:
                self._session = r.headers.get("mcp-session-id") or self._session
                if r.status_code == 401:
                    raise McpSignedOut(f"{self.name} wants the user to sign in again")
                if r.status_code == 404 and self._session:
                    raise _SessionGone()
                if r.status_code >= 400:
                    r.read()
                    kind = McpLost if r.status_code >= 500 else McpError
                    raise kind(f"{self.name} answered {r.status_code}: {r.text.strip()[:200]}")
                if "id" not in message or r.status_code == 202:
                    return {}
                if "text/event-stream" not in r.headers.get("content-type", ""):
                    r.read()
                    return self._mine(r.json(), message["id"]) or {}
                data: list[str] = []
                for line in r.iter_lines():
                    if time.monotonic() > deadline:
                        raise McpTimeout(f"{self.name} did not answer in {timeout:.0f} seconds")
                    if line.startswith("data:"):
                        data.append(line[5:].strip())
                    elif not line and data:
                        try:
                            answer = self._mine(json.loads("\n".join(data)), message["id"])
                        except ValueError:
                            answer = None
                        data = []
                        if answer is not None:
                            return answer
                raise McpLost(f"{self.name} ended the connection without an answer")
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise McpError(f"{self.name} could not be reached ({type(e).__name__})") from e
        except httpx.TimeoutException as e:
            raise McpTimeout(f"{self.name} did not answer in {timeout:.0f} seconds") from e
        except (httpx.HTTPError, ValueError) as e:
            raise McpLost(f"the connection to {self.name} broke off ({type(e).__name__})") from e

    @staticmethod
    def _mine(data, number):
        for message in data if isinstance(data, list) else [data]:
            if isinstance(message, dict) and message.get("id") == number and "method" not in message:
                return message
        return None

    def _request(self, method: str, params: dict, timeout: float) -> dict:
        with self._lock:
            renewed = restarted = False
            while True:
                self._id += 1
                try:
                    answer = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params},
                                        timeout)
                    break
                except McpSignedOut:
                    if renewed or self._renew is None:
                        raise
                    renewed = True
                    self._renew()           # raises when the user has to sign in
                except _SessionGone:
                    # The service forgot us; it did not carry the request out.
                    if restarted or method == "initialize":
                        raise McpError(f"{self.name} ended the session") from None
                    restarted = True
                    self._hello()
        if "error" in answer:
            raise McpError(str((answer["error"] or {}).get("message") or answer["error"]))
        return answer.get("result") or {}


class _SessionGone(McpError):
    pass


class Server(_Tools):
    def __init__(self, command: list, name: str, start_timeout: float = 15.0, env: dict | None = None):
        self.name = name
        self._id = 0
        self._send_lock = threading.Lock()
        self._waiting: dict[int, queue.Queue] = {}
        self._last_error = ""
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
        self._proc = subprocess.Popen([str(c) for c in command], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, encoding="utf-8", errors="replace", bufsize=1,
                                      env={**os.environ, **env} if env else None, **flags)
        atexit.register(self.close)
        threading.Thread(target=self._read, daemon=True, name=f"mcp-{name}").start()
        threading.Thread(target=self._read_errors, daemon=True, name=f"mcp-{name}-err").start()
        try:
            self._request("initialize", _HELLO, start_timeout)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except McpError:
            self.close()
            raise

    @property
    def alive(self) -> bool:
        return self._proc.poll() is None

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
                        raise McpLost(f"the {self.name} server has stopped {self._last_error}".strip())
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
