"""
Client for alcove_mcp_server: the bot's only way to read intrasite data.

The MCP server trusts people, not services. It issues tokens through its own
OAuth flow, where the person proves their mailbox with an emailed code, and
policy.yaml decides their role. So the bot connects exactly the way Claude
Desktop and the Executive Workspace do (dynamic client registration,
authorization code with PKCE, refresh token), signed in as ONE owner
mailbox, MCP_EXPECTED_EMAIL. The token is kept only after the server's
whoami confirms that exact address. Every query is then audited on the MCP
server under that person's name.

That role (executive) can read far more than any WhatsApp asker may see, so
the bot narrows every answer itself: see tasks.py, which only ever queries
the asker's own employee code and the codes reporting to them.

Tokens are encrypted at rest (Fernet, key derived from SECRET_KEY). The MCP
server holds its OAuth tokens in memory, so after it restarts the stored
token is dead: calls raise NotConnected and the dashboard asks for Connect.

SERVICE TOKEN (preferred, no sign-in): set MCP_TOKEN to a static token minted
on the MCP host for the owner's principal (`tathagata`, analytics3@, role
executive): manage_tokens.py issue tathagata. The server keeps those on disk,
so they survive its restarts; the OAuth flow above is then unused. The token
is used only after whoami confirms it is MCP_EXPECTED_EMAIL, as with OAuth.
"""

import random
import re
import logging
import base64
import hashlib
import json
import secrets
import threading
import time
from urllib.parse import urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken

import config
import store

log = logging.getLogger("mcp_client")

PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 60
_K_CLIENT = "mcp.client"
_K_TOKEN = "mcp.token"


class NotConnected(Exception):
    """No usable MCP token: someone must press Connect on the dashboard."""


class MCPError(Exception):
    pass


# ── token encryption ────────────────────────────────────────────────────────
def _fernet():
    if not config.SECRET_KEY:
        raise MCPError("SECRET_KEY is not set, so the MCP token cannot be stored safely.")
    key = hashlib.sha256(("mcp-token:" + config.SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _enc(s):
    return _fernet().encrypt(s.encode()).decode() if s else None


def _dec(s):
    try:
        return _fernet().decrypt(s.encode()).decode() if s else None
    except (InvalidToken, MCPError):
        return None


# ── discovery and registration ──────────────────────────────────────────────
_meta = {}


def server_metadata():
    if "meta" not in _meta:
        r = requests.get(config.MCP_BASE_URL + "/.well-known/oauth-authorization-server", timeout=15)
        r.raise_for_status()
        _meta["meta"] = r.json()
    return _meta["meta"]


def _register(redirect_uri):
    """A client_id/secret for this app. The MCP server keeps registrations in
    memory, so every Connect registers afresh (cheap, survives restarts)."""
    r = requests.post(server_metadata()["registration_endpoint"], json={
        "client_name": "Executive Assistant (WhatsApp bot)",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
        "scope": "alcove:read",
    }, timeout=15)
    r.raise_for_status()
    reg = r.json()
    client = {"client_id": reg["client_id"], "client_secret": reg.get("client_secret") or "",
              "redirect_uri": redirect_uri}
    store.put(_K_CLIENT, client)
    return client


# ── OAuth flow ──────────────────────────────────────────────────────────────
def begin_connect(redirect_uri):
    """Returns (authorize_url, flow); the caller keeps `flow` in the session.
    redirect_uri is this app's /mcp/callback as the browser reaches it
    (including any /p/<slug> prefix), built from the request in app.py."""
    reg = _register(redirect_uri)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    url = server_metadata()["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code",
        "client_id": reg["client_id"],
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": "alcove:read",
        "resource": config.MCP_BASE_URL + config.MCP_PATH,
    })
    return url, {"state": state, "verifier": verifier, "client_id": reg["client_id"],
                 "redirect_uri": redirect_uri}


def finish_connect(flow, code):
    """Exchanges the code, checks whoami, stores the token. Returns the
    confirmed email; raises MCPError with a readable reason otherwise."""
    reg = store.get(_K_CLIENT)
    if not reg or reg.get("client_id") != flow.get("client_id"):
        raise MCPError("The sign-in expired. Please press Connect again.")
    r = requests.post(server_metadata()["token_endpoint"], data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": flow["redirect_uri"],
        "client_id": reg["client_id"],
        "client_secret": reg["client_secret"],
        "code_verifier": flow["verifier"],
        "resource": config.MCP_BASE_URL + config.MCP_PATH,
    }, timeout=20)
    if r.status_code != 200:
        raise MCPError(f"The Alcove data server refused the sign-in ({r.status_code}).")
    tok = r.json()

    who = _tool_call_raw(tok["access_token"], "whoami", {})
    email = (who.get("email") or "").strip().lower() if isinstance(who, dict) else ""
    if email != config.MCP_EXPECTED_EMAIL:
        _revoke(tok["access_token"], reg)
        raise MCPError(f"You signed in as {email or 'an unknown address'}, but the bot may only "
                       f"connect as {config.MCP_EXPECTED_EMAIL}.")
    role = who.get("role") if isinstance(who, dict) else None
    _save(email, tok, role)
    return email


def _save(email, tok, role=None):
    old = store.get(_K_TOKEN) or {}
    store.put(_K_TOKEN, {
        "email": email,
        "role": role or old.get("role"),
        "access": _enc(tok["access_token"]),
        "refresh": _enc(tok.get("refresh_token")) or old.get("refresh"),
        "expires_at": time.time() + float(tok.get("expires_in") or 3600) - 60,
        "connected_at": old.get("connected_at") if old.get("email") == email else time.time(),
    })


def _revoke(token, reg):
    try:
        requests.post(server_metadata()["revocation_endpoint"], data={
            "token": token, "client_id": reg["client_id"],
            "client_secret": reg["client_secret"]}, timeout=10)
    except Exception:  # noqa: BLE001 - best effort
        pass


def disconnect():
    row = store.get(_K_TOKEN)
    reg = store.get(_K_CLIENT)
    if row and reg and _dec(row.get("access")):
        _revoke(_dec(row["access"]), reg)
    store.delete(_K_TOKEN)


_static_who = {}


def static_mode():
    return bool(config.MCP_TOKEN)


def connection():
    """{'email', 'role', 'connected_at', 'static'} or None."""
    if static_mode():
        ttl = 30 if _static_who.get("error") else 600     # a failure is re-checked soon
        if not _static_who or time.time() - _static_who.get("_at", 0) > ttl:
            try:
                who = _tool_call_raw(config.MCP_TOKEN, "whoami", {})
                _static_who.clear()
                _static_who.update(who if isinstance(who, dict) else {}, _at=time.time(), error=None)
            except Exception as exc:  # noqa: BLE001 - shown on the dashboard
                _static_who.clear()
                refused = isinstance(exc, NotConnected)
                _static_who.update(_at=time.time(), refused=refused, error=(
                    "The MCP server refused MCP_TOKEN (401): wrong, expired or revoked token, "
                    "or static tokens are off on the server." if refused
                    else f"MCP server not reachable just now ({type(exc).__name__}: {str(exc)[:160]}); "
                         "retrying every 30 s."))
                log.warning("MCP whoami failed: %s", exc)
        if _static_who.get("error"):
            return {"static": True, "error": _static_who["error"], "refused": _static_who.get("refused"),
                    "email": None, "role": None}
        if (_static_who.get("email") or "").lower() != config.MCP_EXPECTED_EMAIL:
            return {"static": True, "email": None, "role": None,
                    "error": f"MCP_TOKEN belongs to {_static_who.get('email') or 'another principal'}, "
                             f"but the bot may only use {config.MCP_EXPECTED_EMAIL}."}
        return {"static": True, "email": _static_who.get("email"),
                "role": _static_who.get("role"), "connected_at": None}
    row = store.get(_K_TOKEN)
    if not row:
        return None
    return {"email": row.get("email"), "role": row.get("role"), "connected_at": row.get("connected_at")}


_refresh_lock = threading.Lock()


def _access_token():
    if static_mode():
        c = connection()                      # whoami, cached 10 minutes
        if c.get("error"):
            raise NotConnected(c["error"])
        return config.MCP_TOKEN
    with _refresh_lock:
        row = store.get(_K_TOKEN)
        if not row:
            raise NotConnected()
        if row.get("expires_at", 0) > time.time():
            tok = _dec(row.get("access"))
            if tok:
                return tok
        refresh = _dec(row.get("refresh"))
        reg = store.get(_K_CLIENT)
        if not refresh or not reg:
            raise NotConnected()
        r = requests.post(server_metadata()["token_endpoint"], data={
            "grant_type": "refresh_token", "refresh_token": refresh,
            "client_id": reg["client_id"], "client_secret": reg["client_secret"],
        }, timeout=20)
        if r.status_code != 200:
            # Refresh expired (14 days), policy withdrawn, or the MCP server
            # restarted and forgot it. A new sign-in is needed either way.
            store.delete(_K_TOKEN)
            raise NotConnected()
        tok = r.json()
        tok.setdefault("refresh_token", refresh)
        _save(row["email"], tok)
        return tok["access_token"]


# ── MCP over streamable HTTP ────────────────────────────────────────────────
def _parse(resp):
    """A JSON-RPC reply, whether sent as JSON or as an SSE stream."""
    if "text/event-stream" in resp.headers.get("Content-Type", ""):
        last = None
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    msg = json.loads(data)
                    if "result" in msg or "error" in msg:
                        last = msg
        if last is None:
            raise MCPError("Empty reply from the Alcove data server.")
        return last
    return resp.json()


class _Session:
    def __init__(self, token):
        self.token = token
        self.sid = None
        self.n = 0
        self.url = config.MCP_BASE_URL + config.MCP_PATH

    def _post(self, payload, notify=False):
        headers = {"Authorization": "Bearer " + self.token,
                   "Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json",
                   "MCP-Protocol-Version": PROTOCOL_VERSION}
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        r = requests.post(self.url, json=payload, headers=headers, timeout=TIMEOUT)
        if r.status_code == 401:
            raise NotConnected()
        if r.status_code >= 400 and not notify:
            raise MCPError(f"Alcove data server error {r.status_code}: {r.text[:300]}")
        if r.headers.get("Mcp-Session-Id"):
            self.sid = r.headers["Mcp-Session-Id"]
        return None if notify else _parse(r)

    def request(self, method, params=None):
        self.n += 1
        msg = self._post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        if "error" in msg:
            raise MCPError(msg["error"].get("message", "MCP error"))
        return msg["result"]

    def open(self):
        self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "executive-assistant-bot", "version": "1.0"},
        })
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, notify=True)
        return self

    def close(self):
        if self.sid:
            try:
                requests.delete(self.url, headers={"Authorization": "Bearer " + self.token,
                                                   "Mcp-Session-Id": self.sid}, timeout=5)
            except Exception:  # noqa: BLE001
                pass


def _result_payload(result):
    if result.get("structuredContent") is not None:
        out = result["structuredContent"]
    else:
        joined = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        try:
            out = json.loads(joined)
        except ValueError:
            out = joined
    if isinstance(out, dict) and set(out) == {"result"}:
        out = out["result"]
    if result.get("isError"):
        raise MCPError(out if isinstance(out, str) else json.dumps(out)[:500])
    return out


def _tool_call_raw(token, name, args):
    s = _Session(token).open()
    try:
        return _result_payload(s.request("tools/call", {"name": name, "arguments": args}))
    finally:
        s.close()


_RATE_RE = re.compile(r"rate limit.*?(\d+)\s*s", re.I | re.S)


def call_tool(name, args):
    """One tool call. The data server allows 60 requests a minute: a "Rate limit
    reached ... try again in Ns" reply is retried (twice, waits up to 20 s), so
    a burst does not silently drop sources. Longer waits (the hourly cap) fail."""
    for attempt in range(3):
        try:
            return _tool_call_raw(_access_token(), name, args)
        except MCPError as exc:
            m_ = _RATE_RE.search(str(exc))
            if not m_ or attempt == 2 or int(m_.group(1)) > 20:
                raise
            time.sleep(int(m_.group(1)) + 1 + random.random())


def run_query(sql, database="alcovedb_2024", limit=500):
    """One read-only SELECT through the MCP server. Returns a list of dicts."""
    out = call_tool("run_query", {"sql": sql, "database": database, "limit": limit, "format": "json"})
    if not isinstance(out, dict):
        raise MCPError(f"Unexpected reply from run_query: {str(out)[:200]}")
    rows = out.get("rows") or []
    cols = out.get("columns") or []
    if rows and isinstance(rows[0], list):
        rows = [dict(zip(cols, r)) for r in rows]
    return rows
