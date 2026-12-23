"""core/mcpauth.py - sign in to an online MCP server, in the user's own browser.

The user signs in on the service's own page; GIA never sees the password. What
comes back is a token for that one service, which the user can take back in its
settings or with "disconnect". The steps are the MCP standard's (OAuth 2.1): ask
the server who signs people in, introduce GIA there, open the page with a
one-time code challenge (PKCE), and wait on this computer for the answer.
"""
from __future__ import annotations

import base64
import hashlib
import html
import http.server
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

WAIT_S = 300            # how long the user has to sign in
AGENT = {"User-Agent": "GIA-desktop-assistant", "Accept": "application/json"}


class AuthError(RuntimeError):
    pass


class SignInOver(AuthError):
    """The service no longer takes this sign-in: the user has to do it again. Any
    other error may be gone in a minute, and is no reason to forget it."""


def _safe(url: str) -> str:
    """Only encrypted addresses, except this computer itself."""
    p = urlparse(url or "")
    if p.scheme == "https" or (p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost")):
        return url
    raise AuthError("the service gave an address that is not secure")


def _json(url: str) -> dict:
    try:
        r = httpx.get(_safe(url), headers=AGENT, timeout=10, follow_redirects=True)
        data = r.json() if r.status_code == 200 else {}
        return data if isinstance(data, dict) else {}
    except (httpx.HTTPError, ValueError):
        return {}


def discover(server: str) -> dict:
    """Who signs people in for this server, and what GIA has to ask for."""
    p = urlparse(_safe(server))
    base = f"{p.scheme}://{p.netloc}"
    about, asked = {}, ""
    try:
        r = httpx.post(server, headers={**AGENT, "Accept": "application/json, text/event-stream"}, timeout=10,
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        said = r.headers.get("www-authenticate", "")
        where = re.search(r'resource_metadata="?([^",\s]+)', said)
        scope = re.search(r'\bscope="([^"]+)"', said)
        asked = scope.group(1) if scope else ""
        if where:
            about = _json(where.group(1))
    except httpx.HTTPError as e:
        raise AuthError(f"the service could not be reached ({type(e).__name__})") from e
    for path in (p.path.rstrip("/"), ""):
        about = about or _json(f"{base}/.well-known/oauth-protected-resource{path}")
    resource = str(about.get("resource") or server)
    if urlparse(resource).netloc != p.netloc:
        raise AuthError("the service describes a different address than the one that was asked")
    issuer = str((about.get("authorization_servers") or [base])[0]).rstrip("/")
    q = urlparse(_safe(issuer))
    root, tail = f"{q.scheme}://{q.netloc}", q.path.rstrip("/")
    meta: dict = {}
    for url in (f"{root}/.well-known/oauth-authorization-server{tail}", f"{root}/.well-known/openid-configuration{tail}",
                f"{issuer}/.well-known/openid-configuration"):
        meta = _json(url)
        if meta.get("authorization_endpoint") and meta.get("token_endpoint"):
            break
    else:
        raise AuthError("the service does not say how to sign in")
    if str(meta.get("issuer") or issuer).rstrip("/") != issuer:
        raise AuthError("the sign-in page belongs to somebody else than the service said")
    if "S256" not in (meta.get("code_challenge_methods_supported") or ["S256"]):
        raise AuthError("the service does not support a safe sign-in")
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"):
        if meta.get(key):
            _safe(meta[key])
    return {"meta": meta, "issuer": issuer, "resource": resource,
            "scope": asked or " ".join(about.get("scopes_supported") or [])}


def _introduce(meta: dict, redirect: str) -> dict:
    """Register GIA with the service -> its client id (and secret, if it gives one)."""
    if not meta.get("registration_endpoint"):
        raise AuthError("this service only lets in apps the user registered there first")
    ways = meta.get("token_endpoint_auth_methods_supported") or ["none"]
    way = next((w for w in ("none", "client_secret_post", "client_secret_basic") if w in ways), "none")
    r = httpx.post(meta["registration_endpoint"], headers=AGENT, timeout=15, json={
        "client_name": "GIA", "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": way, "application_type": "native"})
    if r.status_code not in (200, 201):
        raise AuthError(f"the service did not accept GIA as an app (answer {r.status_code})")
    data = r.json()
    return {"id": data["client_id"], "secret": data.get("client_secret") or "",
            "way": data.get("token_endpoint_auth_method") or way}


def _token(login: dict, fields: dict) -> dict:
    client = login["client"]
    fields = {**fields, "client_id": client["id"], "resource": login["resource"]}
    headers = dict(AGENT)
    if client.get("secret"):
        if client.get("way") == "client_secret_basic":
            pair = f"{client['id']}:{client['secret']}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        else:
            fields["client_secret"] = client["secret"]
    try:
        r = httpx.post(login["token_endpoint"], data=fields, headers=headers, timeout=20)
    except httpx.HTTPError as e:
        raise AuthError(f"the service could not be reached ({type(e).__name__})") from e
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200 or not data.get("access_token"):
        over = data.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client")
        raise (SignInOver if over else AuthError)(f"the service refused the sign-in "
                                                  f"({data.get('error') or r.status_code})")
    login["access"] = data["access_token"]
    login["refresh"] = data.get("refresh_token") or login.get("refresh") or ""
    login["until"] = time.time() + float(data.get("expires_in") or 3600 * 24 * 365)
    return login


class _Answer(http.server.BaseHTTPRequestHandler):
    """The page the browser comes back to."""

    def do_GET(self):                                   # noqa: N802 - the library's name
        got = urlparse(self.path)
        if got.path != "/callback":
            self.send_error(404)
            return
        fields = {k: v[0] for k, v in parse_qs(got.query).items()}
        mine = secrets.compare_digest(fields.get("state", ""), self.server.state)
        if mine:
            self.server.answer = fields
        good = mine and "code" in fields
        text = ("GIA is connected. You can close this tab." if good else
                "GIA was not connected. " + html.escape(fields.get("error_description") or fields.get("error") or ""))
        page = (f"<!doctype html><meta charset=utf-8><title>GIA</title><body style='font:18px system-ui;"
                f"background:#07090f;color:#dde3ed;display:grid;place-items:center;height:90vh'>{text}").encode()
        self.send_response(200 if mine else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)
        if mine:
            self.server.done.set()

    def log_message(self, *_args):                      # the address holds the code: not for a log
        pass


def sign_in(server: str, open_page, client: dict | None = None, scope: str = "",
            extra: dict | None = None, wait: float = WAIT_S) -> dict:
    """Have the user sign in -> what is needed to use the service from now on.
    `open_page(url)` shows the sign-in page. Blocks until the user is done."""
    found = discover(server)
    meta = found["meta"]
    desk = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Answer)
    desk.state, desk.answer, desk.done = secrets.token_urlsafe(24), {}, threading.Event()
    threading.Thread(target=desk.serve_forever, daemon=True, name="mcp-sign-in").start()
    try:
        redirect = f"http://localhost:{desk.server_port}/callback"
        client = client or _introduce(meta, redirect)
        verifier = secrets.token_urlsafe(48)
        ask = {"response_type": "code", "client_id": client["id"], "redirect_uri": redirect, "state": desk.state,
               "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
               .rstrip(b"=").decode(), "code_challenge_method": "S256", "resource": found["resource"], **(extra or {})}
        wanted = scope or found["scope"]
        if wanted:
            ask["scope"] = wanted
        page = meta["authorization_endpoint"]
        open_page(f"{page}{'&' if '?' in page else '?'}{urlencode(ask)}")
        if not desk.done.wait(wait):
            raise AuthError("nobody signed in within five minutes")
        got = desk.answer
        if got.get("iss") and got["iss"].rstrip("/") != found["issuer"]:
            raise AuthError("the answer came from somebody else than the service")
        if "code" not in got:
            raise AuthError("the user did not allow it" if got.get("error") == "access_denied"
                            else f"the service said {got.get('error') or 'nothing'}")
        login = {"client": client, "token_endpoint": meta["token_endpoint"], "resource": found["resource"],
                 "revoke": meta.get("revocation_endpoint") or ""}
        return _token(login, {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect,
                              "code_verifier": verifier})
    finally:
        desk.shutdown()
        desk.server_close()


def renew(login: dict) -> dict:
    """A fresh token without asking the user. AuthError when they must sign in again."""
    if not login.get("refresh"):
        raise SignInOver("the sign-in has run out")
    return _token(dict(login), {"grant_type": "refresh_token", "refresh_token": login["refresh"]})


def revoke(login: dict) -> bool:
    """Tell the service the token is not to be used any more. -> did it take it?"""
    if not login.get("revoke"):
        return False
    try:
        client = login.get("client") or {}
        fields = {"token": login.get("refresh") or login.get("access"), "client_id": client.get("id", "")}
        if client.get("secret"):
            fields["client_secret"] = client["secret"]
        return httpx.post(login["revoke"], data=fields, headers=AGENT, timeout=10).status_code == 200
    except httpx.HTTPError:
        return False
