"""Interactive login for PromptReady MCP users.

Flows:
  1) browser (default): open Google OAuth, local callback captures tokens
  2) email: POST /api/v1/auth/signin

Tokens are stored via token_store (chmod 600) and applied to the environment.

0.4.1: the MCP `login` tool drives a non-blocking session — start_browser_login
returns a LoginSession at once (auth URL included) and the tool reports it as
`pending`; the CLI keeps the blocking login_with_browser contract.
"""
from __future__ import annotations

import asyncio
import errno
import json
import math
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.request import Request, urlopen

from .config import DEFAULT_BASE_URL, load_settings
from .token_store import Credentials, apply_credentials_to_environ, save_credentials

# Default callback port; loopback redirects need no provider-side
# registration (RFC 8252 §7.3), so any loopback port works. When the caller
# does not pin a port (MCP `login` tool, CLI without --port), the listener
# walks the ports below before giving up instead of failing on EADDRINUSE.
DEFAULT_CALLBACK_PORT = 18765
_CALLBACK_PORT_FALLBACKS = 10  # 18765..18774
CALLBACK_PATH = "/callback"

# CLI login guidance in user-facing messages: uvx/plugin installs never put
# the console script on PATH, so both forms are named in every hint.
_CLI_LOGIN_COMMANDS = (
    "uvx --from promptready-mcp promptready-mcp-login (uvx/plugin installs) "
    "or promptready-mcp-login (pip installs)"
)

# Cloudflare/WAF often blocks the default Python-urllib User-Agent (HTTP 403).
_HTTP_HEADERS = {
    "User-Agent": "PromptReady-MCP/0.3 (login; compatible)",
    "Accept": "application/json, text/html, */*",
}


def _api(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}{path}"


def _http_json(url: str, *, data: Optional[bytes] = None, method: str = "GET") -> Dict[str, Any]:
    headers = dict(_HTTP_HEADERS)
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def login_with_email(
    email: str,
    password: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
) -> Credentials:
    """Email/password sign-in (same as web test path)."""
    body = json.dumps({"email": email, "password": password}).encode("utf-8")
    data = _http_json(
        _api(base_url, "/api/v1/auth/signin"),
        data=body,
        method="POST",
    )
    if not data.get("success") or not data.get("access_token"):
        raise RuntimeError(data.get("message") or "signin failed")
    user = data.get("user") or {}
    creds = Credentials(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
        email=user.get("email") or email,
        user_id=user.get("id"),
        base_url=base_url,
    )
    save_credentials(creds)
    apply_credentials_to_environ(creds)
    return creds


def _fetch_google_auth_url(base_url: str, redirect_to: str) -> str:
    q = urllib.parse.urlencode({"redirect_to": redirect_to})
    url = _api(base_url, f"/api/v1/auth/google/url?{q}")
    data = _http_json(url)
    if not data.get("success") or not data.get("url"):
        raise RuntimeError(data.get("message") or "failed to get Google auth URL")
    return data["url"]


def _exchange_code(base_url: str, code: str) -> Credentials:
    q = urllib.parse.urlencode({"code": code})
    url = _api(base_url, f"/api/v1/auth/callback?{q}")
    data = _http_json(url)
    if not data.get("success") or not data.get("access_token"):
        raise RuntimeError(data.get("message") or "code exchange failed")
    user = data.get("user") or {}
    return Credentials(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
        email=user.get("email"),
        user_id=user.get("id"),
        base_url=base_url,
    )


def _enrich_email_from_credits(creds: Credentials, *, timeout: float = 8.0) -> bool:
    """Best-effort: fill creds.email via GET /api/v1/users/credits.

    Reuses the async fetch_credits from .client (httpx is already a hard
    dependency); the callback handler thread has no running event loop, so
    asyncio.run is safe here. Never raises and never logs: a failed or slow
    lookup must not fail the login, and swallowed errors keep tokens out of
    logs and exception text. Returns True when an email was found.
    """
    if creds.email:
        return True
    try:
        from .client import fetch_credits

        data = asyncio.run(
            fetch_credits(
                creds.base_url or DEFAULT_BASE_URL,
                creds.access_token,
                timeout=timeout,
            )
        )
        email = str(data.get("email") or "").strip()
        if email:
            creds.email = email
            return True
    except Exception:
        pass
    return False


_CAPTURE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>PromptReady MCP Login</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 36rem; margin: 3rem auto; padding: 0 1rem; }
    .ok { color: #0a0; } .err { color: #a00; } code { background: #f4f4f4; padding: 0.1em 0.3em; }
  </style>
</head>
<body>
  <h1>PromptReady MCP</h1>
  <p id="msg">Completing login…</p>
  <script>
  (async function () {
    const msg = document.getElementById('msg');
    let reported = false;
    // Report a failed login to the local listener exactly once, so the
    // waiting tool call ends immediately instead of blocking to the timeout.
    // After a capture attempt was already made (post-!data.ok), never post
    // again — the guard below enforces it.
    const report = async function (message) {
      msg.className = 'err';
      msg.textContent = 'Login failed: ' + message;
      if (reported) return;
      reported = true;
      try {
        await fetch('/capture', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({error: message}),
        });
      } catch (e) {
        // listener already gone; the page message above is all we can do
      }
    };
    try {
      const hash = new URLSearchParams(location.hash.replace(/^#/, ''));
      const query = new URLSearchParams(location.search);
      const payload = {};
      if (hash.get('access_token')) {
        payload.access_token = hash.get('access_token');
        payload.refresh_token = hash.get('refresh_token') || '';
      } else if (hash.get('error')) {
        // Implicit-flow failures come in the fragment (RFC 6749 §4.2.2.1):
        // report the real reason, same single POST as query errors.
        await report(hash.get('error_description') || hash.get('error'));
        return;
      } else if (query.get('code')) {
        payload.code = query.get('code');
      } else if (query.get('error')) {
        await report(query.get('error_description') || query.get('error'));
        return;
      } else {
        await report('No access_token or code in callback URL. Please retry the login.');
        return;
      }
      const r = await fetch('/capture', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
      });
      const data = await r.json();
      if (!data.ok) {
        // The listener already answered the capture: show it, do not repost.
        msg.className = 'err';
        msg.textContent = 'Login failed: ' + (data.error || 'capture failed');
        return;
      }
      msg.className = 'ok';
      msg.innerHTML = 'Login successful' + (data.email ? ' as <code>' + data.email + '</code>' : '') +
        '. You can close this tab and return to your terminal or MCP client.';
      // Clear tokens from the address bar
      history.replaceState(null, '', '/done');
    } catch (e) {
      await report(e && e.message ? e.message : String(e));
    }
  })();
  </script>
</body>
</html>
"""

_DONE_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"/><title>Done</title></head>
<body style="font-family:system-ui;max-width:36rem;margin:3rem auto">
<h1>Logged in</h1><p>You can close this window.</p></body></html>
"""


class LoginSession:
    """One in-flight browser login (process-wide singleton, lock-protected).

    Created by start_browser_login; consumed by the MCP `login` tool through
    consume_login_outcome(). The local callback HTTP server runs on a daemon
    thread; its handler records the outcome (credentials or error) in the
    shared result dict and closes the listener once the browser response has
    flushed. An expiry watchdog closes + forgets a session nobody completed.
    """

    def __init__(
        self,
        *,
        auth_url: str,
        redirect_to: str,
        port: int,
        browser_opened: bool,
        timeout_sec: float,
        server: HTTPServer,
        thread: threading.Thread,
        finished: threading.Event,
        result: Dict[str, Any],
    ) -> None:
        self.auth_url = auth_url
        self.redirect_to = redirect_to
        self.port = port
        self.browser_opened = browser_opened
        self._deadline = time.monotonic() + timeout_sec
        self._server = server
        self._thread = thread
        self._finished = finished
        self._result = result
        self._close_lock = threading.Lock()
        self._closed = False

    def wait(self, seconds: float) -> bool:
        """True when the login finished within `seconds` (capped at the deadline)."""
        if not self.is_finished and self.remaining() <= 0:
            return self._finished.is_set()
        return self._finished.wait(timeout=min(max(0.0, seconds), self.remaining()))

    def remaining(self) -> int:
        """Whole seconds left before the session deadline (>= 0)."""
        return max(0, int(math.ceil(self._deadline - time.monotonic())))

    @property
    def is_finished(self) -> bool:
        return self._finished.is_set()

    @property
    def outcome(self) -> Optional[Tuple[str, Any]]:
        """("ok", Credentials) or ("error", message) once finished, else None."""
        if not self._finished.is_set():
            return None
        if self._result.get("error"):
            return ("error", str(self._result["error"]))
        creds = self._result.get("creds")
        if creds is None:
            return ("error", "login finished without credentials")
        return ("ok", creds)

    def close(self) -> None:
        """Stop the callback listener. Idempotent and thread-safe."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._thread.join(timeout=2)
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass


_session_lock = threading.Lock()
# Serializes the whole start section of start_browser_login (check → bind →
# register) so two concurrent `login` calls cannot each bind a listener and
# overwrite each other's session. Deliberately separate from _session_lock:
# consumers (wait/consume/clear) hold the short lock only and never wait on
# startup work (bind, auth URL fetch, browser open).
_start_lock = threading.Lock()
_active_session: Optional[LoginSession] = None


def get_active_login_session() -> Optional[LoginSession]:
    """The current session: unfinished, or finished but not yet consumed.

    Expired sessions are closed and forgotten here; finished ones stay
    reachable so the next `login` call can report their outcome instead of
    silently starting over.
    """
    global _active_session
    with _session_lock:
        session = _active_session
        if session is None:
            return None
        if session.is_finished or session.remaining() > 0:
            return session
        _active_session = None
    session.close()
    return None


def clear_login_session(session: Optional[LoginSession] = None) -> None:
    """Close and forget `session` (default: the active one). Idempotent.

    Used by the MCP/CLI flows after reporting a terminal outcome, and by
    tests so session state and listeners never leak between cases.
    """
    global _active_session
    target = session
    with _session_lock:
        if target is None or target is _active_session:
            target = target or _active_session
            _active_session = None
    if target is not None:
        target.close()


def consume_login_outcome() -> Dict[str, Any]:
    """Report — then clear — the current session state for the MCP login tool.

    Returns one of:
      {"state": "ok", "creds": Credentials}
      {"state": "error", "message": str}
      {"state": "timeout"}                          (deadline passed, reaped)
      {"state": "pending", "session": LoginSession} (still in flight)
    """
    global _active_session
    with _session_lock:
        session = _active_session
        if session is None:
            return {"state": "pending", "session": None}
        if session.is_finished:
            outcome = session.outcome
            _active_session = None
        elif session.remaining() <= 0:
            outcome: Tuple[str, Any] = ("timeout", None)
            _active_session = None
        else:
            return {"state": "pending", "session": session}
    session.close()
    if outcome[0] == "timeout":
        return {"state": "timeout"}
    if outcome[0] == "ok":
        return {"state": "ok", "creds": outcome[1]}
    return {"state": "error", "message": str(outcome[1])}


def login_step(
    base_url: str,
    *,
    timeout_sec: float = 300.0,
    wait_sec: int = 45,
    open_browser: bool = True,
) -> Dict[str, Any]:
    """One blocking MCP login step — run it from a worker thread.

    Reuses the live session when one exists (never re-binds the callback
    port), otherwise starts one. A reused session and a freshly started one
    with the browser opened wait up to wait_sec; a session whose browser
    could not open returns pending immediately so the caller gets auth_url.
    """
    session = get_active_login_session()
    reused = session is not None
    if session is None:
        session = start_browser_login(
            base_url, port=None, timeout_sec=timeout_sec, open_browser=open_browser
        )
    if (reused or session.browser_opened) and not session.is_finished:
        session.wait(wait_sec)
    return consume_login_outcome()


def _bind_callback_server(
    handler: type, port: Optional[int]
) -> Tuple[HTTPServer, int]:
    """Bind the loopback callback listener and return (server, bound_port).

    port=None walks 18765..18774 (EADDRINUSE fallback — loopback redirects
    skip the port check per RFC 8252 §7.3); an explicit port is used exactly
    as requested and never replaced.
    """
    if port is not None:
        candidates: list = [port]
    else:
        candidates = list(
            range(
                DEFAULT_CALLBACK_PORT,
                DEFAULT_CALLBACK_PORT + _CALLBACK_PORT_FALLBACKS,
            )
        )
    last_exc: Optional[OSError] = None
    for candidate in candidates:
        try:
            return HTTPServer(("127.0.0.1", candidate), handler), candidate
        except OSError as e:
            # CPython maps WSAEADDRINUSE on Windows to errno.EADDRINUSE too.
            if e.errno != errno.EADDRINUSE:
                raise
            last_exc = e
    if port is not None:
        raise RuntimeError(
            f"Login callback port {port} is already in use — another login "
            "may still be running. Close it and try again, or pick a "
            f"different port (--port {port + 1}). From a terminal: "
            f"{_CLI_LOGIN_COMMANDS}."
        ) from None
    raise RuntimeError(
        f"Login callback ports {DEFAULT_CALLBACK_PORT}-"
        f"{DEFAULT_CALLBACK_PORT + _CALLBACK_PORT_FALLBACKS - 1} are all "
        "already in use — another login is likely still running. Close it "
        f"and retry. From a terminal: {_CLI_LOGIN_COMMANDS}."
    ) from last_exc


def _expiry_watchdog(session: LoginSession, timeout_sec: float) -> None:
    """Free the listener when a session's whole lifetime passes unfinished.

    The module pointer is deliberately left alone: a concurrent login call
    may be consuming the session right at the deadline, and it must still
    see the expired session to report the timeout. That next call (or the
    start of a new one) reaps the expired session; until then only the
    closed socket lingers, which is the resource that matters.
    """
    session.wait(timeout_sec)
    if session.is_finished:
        return  # terminal outcome stays consumable for the next login call
    session.close()


def start_browser_login(
    base_url: str = DEFAULT_BASE_URL,
    *,
    port: Optional[int] = None,
    timeout_sec: float = 300.0,
    open_browser: bool = True,
) -> LoginSession:
    """Start one browser login session and return it without blocking.

    Order matters: the port is bound first, so the auth URL lookup carries
    the actually-bound redirect port. port=None enables the fallback range;
    an explicit port is used as-is. The browser open is best-effort — its
    result is recorded as `browser_opened` (webbrowser.open's return value
    is not ignored, unlike pre-0.4.1).

    Concurrency: the active-session check and the registration are atomic —
    the whole start section runs under _start_lock. A caller that lost the
    race returns the existing live session untouched (it is never closed)
    and binds no second listener. The lock is held across bind + auth-URL
    fetch + browser open, but it gates only concurrent session starts, not
    the short-lock consumers; duplicate concurrent `login` calls are rare
    and correctness matters more than their startup latency.
    """
    with _start_lock:
        existing = get_active_login_session()
        if existing is not None:
            # Lost the race: another call already registered a live (or
            # finished-but-unconsumed) session. Share it — do not close it.
            return existing
        return _start_new_browser_login(
            base_url,
            port=port,
            timeout_sec=timeout_sec,
            open_browser=open_browser,
        )


def _start_new_browser_login(
    base_url: str,
    *,
    port: Optional[int],
    timeout_sec: float,
    open_browser: bool,
) -> LoginSession:
    """Bind, fetch the auth URL and register a fresh session.

    Caller must hold _start_lock: between the None check in
    start_browser_login and this registration no other thread can start a
    session, so _active_session is still None below.
    """
    result: Dict[str, Any] = {"creds": None, "error": None}
    done = threading.Event()
    # The handler is defined before the session exists; a holder lets the
    # finalizer reach it once start_browser_login has built and registered it.
    holder: Dict[str, Any] = {"session": None}

    def _finalize_after_response() -> None:
        def _run() -> None:
            time.sleep(0.3)  # let the HTTP response flush before shutdown
            done.set()
            session = holder.get("session")
            if session is not None:
                session.close()

        threading.Thread(target=_run, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return  # quiet

        def _send(self, code: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in (CALLBACK_PATH, "/"):
                # If provider put code in query (no hash), still serve capture page
                self._send(200, _CAPTURE_HTML.encode("utf-8"))
                return
            if parsed.path == "/done":
                self._send(200, _DONE_HTML.encode("utf-8"))
                return
            self._send(404, b"not found")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/capture":
                self._send(404, b'{"ok":false}', "application/json")
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = {}

            # OAuth denial/failure reported by the callback page: finish the
            # session now instead of blocking the tool until the timeout.
            error_text = str(payload.get("error") or "").strip()
            if (
                error_text
                and not payload.get("access_token")
                and not payload.get("code")
            ):
                message = f"Sign-in was cancelled or failed: {error_text}"
                result["error"] = message
                body = json.dumps({"ok": False, "error": message}).encode("utf-8")
                self._send(400, body, "application/json")
                _finalize_after_response()
                return

            try:
                if payload.get("access_token"):
                    creds = Credentials(
                        access_token=payload["access_token"],
                        refresh_token=payload.get("refresh_token") or None,
                        base_url=base_url,
                    )
                elif payload.get("code"):
                    creds = _exchange_code(base_url, payload["code"])
                else:
                    raise RuntimeError("missing access_token or code")
                # Best-effort email enrichment (see _enrich_email_from_credits):
                # creds are already saved, and a lookup failure must not fail
                # the login. Re-save only when an email was found.
                path = save_credentials(creds)
                if _enrich_email_from_credits(creds):
                    save_credentials(creds)
                apply_credentials_to_environ(creds)
                result["creds"] = creds
                result["path"] = str(path)
                body = json.dumps(
                    {"ok": True, "email": creds.email or ""},
                ).encode("utf-8")
                self._send(200, body, "application/json")
                _finalize_after_response()
            except Exception as e:
                result["error"] = str(e)
                body = json.dumps({"ok": False, "error": str(e)}).encode("utf-8")
                self._send(400, body, "application/json")
                _finalize_after_response()

    server, bound_port = _bind_callback_server(Handler, port)
    redirect_to = f"http://127.0.0.1:{bound_port}{CALLBACK_PATH}"
    try:
        # Auth URL lookup only after the port is known: redirect_to must
        # carry the port that is actually listening.
        auth_url = _fetch_google_auth_url(base_url, redirect_to)
    except Exception:
        server.server_close()
        raise
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # Diagnostics must go to stderr: under the MCP stdio transport, stdout is
    # reserved for JSON-RPC frames and any plain-text line corrupts the
    # protocol stream. stderr still reaches the terminal in CLI use; the MCP
    # path additionally returns auth_url in the tool result.
    print(f"Listening for OAuth callback on {redirect_to}", file=sys.stderr, flush=True)
    print(f"Open this URL if the browser does not open:\n{auth_url}\n", file=sys.stderr, flush=True)

    browser_opened = False
    if open_browser:
        try:
            browser_opened = bool(webbrowser.open(auth_url))
        except Exception:
            browser_opened = False

    session = LoginSession(
        auth_url=auth_url,
        redirect_to=redirect_to,
        port=bound_port,
        browser_opened=browser_opened,
        timeout_sec=max(0.0, float(timeout_sec)),
        server=server,
        thread=thread,
        finished=done,
        result=result,
    )
    holder["session"] = session
    global _active_session
    with _session_lock:
        # Atomic with the check under _start_lock: no other starter can be
        # here, and every other writer only clears the slot — still None.
        _active_session = session
    threading.Thread(
        target=_expiry_watchdog,
        args=(session, max(0.0, float(timeout_sec))),
        daemon=True,
    ).start()
    return session


def login_with_browser(
    *,
    base_url: str = DEFAULT_BASE_URL,
    port: Optional[int] = DEFAULT_CALLBACK_PORT,
    open_browser: bool = True,
    timeout_sec: float = 300.0,
) -> Credentials:
    """Start local callback server, open Google login, wait for tokens.

    Blocking CLI contract (promptready-mcp-login), unchanged: prints the
    auth URL to stderr, returns the Credentials, or raises TimeoutError /
    RuntimeError. port=None walks the fallback range; an explicit port is
    used exactly as given (EADDRINUSE raises).
    """
    session = start_browser_login(
        base_url,
        port=port,
        timeout_sec=timeout_sec,
        open_browser=open_browser,
    )
    try:
        session.wait(timeout_sec)
        outcome = session.outcome
    finally:
        clear_login_session(session)
    if outcome is None:
        raise TimeoutError(
            f"Login timed out after {timeout_sec:.0f}s. Check the browser "
            "for the Google sign-in page (its URL was printed above). If "
            "browser login keeps failing, use email instead: "
            "uvx --from promptready-mcp promptready-mcp-login --email you@x.com "
            "(uvx/plugin installs) or promptready-mcp-login --email you@x.com "
            "(pip installs). Note: if you complete the login in the browser "
            "afterwards, access and refresh tokens can be exposed in the "
            "browser address bar — invalidate that session (see SECURITY.md)."
        )
    kind, value = outcome
    if kind == "error":
        raise RuntimeError(value)
    return value


def run_login_cli(argv: Optional[list] = None) -> int:
    """CLI entry: promptready-mcp-login [--email E --password P] [--port N]"""
    import argparse
    import getpass

    parser = argparse.ArgumentParser(description="Log in to PromptReady for MCP")
    parser.add_argument(
        "--base-url",
        default=None,
        help="API base URL (default: PROMPTREADY_BASE_URL env, then saved "
        "credentials, then built-in — same priority as the MCP server)",
    )
    parser.add_argument("--email", help="Email/password login instead of browser")
    parser.add_argument("--password", help="Password (or prompt)")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Callback port (default: 18765, then 18766-18774 when busy; "
        "an explicit --port is used exactly as given)",
    )
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--timeout", type=float, default=300.0)
    args = parser.parse_args(argv)
    base_url = args.base_url or load_settings().base_url

    try:
        if args.email:
            password = args.password or getpass.getpass("Password: ")
            creds = login_with_email(args.email, password, base_url=base_url)
        else:
            creds = login_with_browser(
                base_url=base_url,
                port=args.port,
                open_browser=not args.no_browser,
                timeout_sec=args.timeout,
            )
        print("Login OK.", flush=True)
        if creds.email:
            print(f"  email: {creds.email}", flush=True)
        print("  credentials saved (chmod 600).", flush=True)
        print("  MCP/server will load them automatically.", flush=True)
        return 0
    except Exception as e:
        print(f"Login failed: {e}", flush=True)
        return 1
