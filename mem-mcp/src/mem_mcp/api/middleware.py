"""The HTTP middleware chain, installed in one visible sequence.

`install_middleware(app)` is the single place the chain is registered. The
order it builds is load-bearing:

    CORS -> VaultSessionMiddleware -> log_gui_requests -> auth_guard -> routes

`add_middleware()` inserts at position 0, so the LAST registration is the
OUTERMOST middleware and the installer's calls read inside-out. The session
middleware must wrap both http gates: `auth_guard` reads `request.session`,
and a session registered inside it raises
`AssertionError: SessionMiddleware must be installed` on every `/gui` and
`/api` request. `assert_middleware_order` turns that into a refusal to start
rather than a process that 500s every request.

This module must never import gui.py: the dependency direction is
gui -> middleware -> auth -> deps -> sessions / memory.
"""

import logging
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from starlette.middleware.base import BaseHTTPMiddleware

import memory as mem
import sessions as vault_sessions
from auth import _check_session_auth, _request_path
from memory import SESSION_MAX_AGE
from sessions import VaultSessionMiddleware


def assert_middleware_order(app) -> None:
    """Refuse to serve unless the session middleware wraps the two gates.

    `add_middleware()` inserts at position 0, so the middleware registered LAST
    is the OUTERMOST one and registration order is the reverse of execution
    order. `VaultSessionMiddleware` sat above these gates for a long time, which
    put it *inside* them: `auth_guard` called `request.session` before anything
    had put `"session"` in the scope, and every `/gui` and `/api` request raised

        AssertionError: SessionMiddleware must be installed to access request.session

    Nothing caught it, because the same gate's path test was also broken at the
    time (`_request_path` above) and it never reached that line — one defect was
    hiding the other. Fixing the path exposed this one on the next deploy.

    Raising at import is deliberate: a process that 500s every request looks
    like a dozen unrelated bugs, while one that refuses to start names the two
    lines that are in the wrong order.
    """
    entries = list(getattr(app, "user_middleware", None) or [])
    classes = [getattr(entry, "cls", None) for entry in entries]
    if VaultSessionMiddleware not in classes:
        return
    session_at = classes.index(VaultSessionMiddleware)
    gates = [i for i, cls in enumerate(classes)
             if isinstance(cls, type) and issubclass(cls, BaseHTTPMiddleware)]
    if not gates or session_at < min(gates):
        return
    raise RuntimeError(
        "middleware order: VaultSessionMiddleware is registered before the "
        'http gates, so it runs inside them and request.session raises on '
        "every request. Register the session middleware after the gates "
        "(middleware.py, install_middleware)."
    )


async def auth_guard(request: Request, call_next):
    path = _request_path(request)
    if path.startswith("/gui") or path.startswith("/api"):
        user = _check_session_auth(request)
        if user:
            request.state.user = user # Set user in request state
        elif path.startswith("/api/auth"):
            # Only the credential exchange itself is open. `/api/events` used to
            # be on this list, which is how an SSE stream was readable without a
            # session: the handler's own `_require_user` filtered events per
            # user correctly, but the *user id it filtered by* came from the
            # unverified header sources, so the filter selected an attacker-
            # chosen vault's change feed. Filtering by a value the caller chose
            # is not access control. `/api/ping` was here too and has no route.
            pass
        elif path.startswith("/api/"):
            # A refusal is a security event, and the MCP guard next door logs
            # its own. Without this the access log shows a 401 and nothing
            # says which path or why.
            mem.logger.warning(
                f"auth: refused unauthenticated {request.method} {path}")
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        else:
            # A first visit with no cookie is normal, so this is INFO: it is
            # visible when an operator turns the level down, not noise at the
            # documented production WARNING.
            mem.logger.info(
                f"auth: no session for {request.method} {path}, redirecting to login")
            return RedirectResponse(url=mem.BASE_URL or "/", status_code=302)
    return await call_next(request)

# Suppress noisy uvicorn access logs for the root path (MCP heartbeats)
class EndpointFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return msg.find("GET / ") == -1 and msg.find("GET /api/ping") == -1

logging.getLogger("uvicorn.access").addFilter(EndpointFilter())


async def log_gui_requests(request: Request, call_next):
    # Log only interesting GUI/API requests
    path = _request_path(request)
    if path not in ["/", "/api/ping", "/favicon.ico"]:
        mem.logger.info(f"[GUI] {request.method} {path}")
    return await call_next(request)

# Allow both /path and /path/ for all routes
def toggle_strict_slashes(app: FastAPI):
    for route in app.routes:
        if isinstance(route, APIRoute):
            route.path_strict_slashes = False


def _cors_origins() -> list:
    """The browser origins allowed to call the GUI/API, derived from BASE_URL.

    This was `allow_origins=["*"]` with `allow_credentials=True`, and that
    combination is the whole cross-origin attack: `allow_headers=["*"]` grants
    `Authorization` without an allowlist, and `allow_origins=["*"]` makes the
    response readable by any page. Since this middleware is registered last it
    is the *outermost* one — it answers a request before auth_guard or
    McpAuthGuard run — so any site could read and mutate a named user's vault
    from the victim's browser by sending `Authorization: Basic base64(alice:x)`.
    `SameSite=Lax` does not help, because no cookie is needed.

    There is no separate knob on purpose: BASE_URL is already the canonical
    statement of where this app lives, is already required, and is already the
    one value an operator gets right. An empty or relative BASE_URL yields an
    empty list, which means no `Access-Control-Allow-Origin` is ever emitted —
    same-origin browser use needs no CORS at all, so that is the honest answer
    rather than a fallback to "*".
    """
    base = (mem.BASE_URL or "").strip()
    if not base:
        return []
    parts = urlsplit(base)
    if not parts.scheme or not parts.netloc:
        return []
    # BASE_URL carries the nginx mount point (/mem-mcp); an origin does not.
    return [f"{parts.scheme}://{parts.netloc}"]


def install_middleware(app) -> None:
    """Register the whole HTTP middleware chain on `app`.

    The calls below are in the order the chain has always been registered,
    which is the reverse of the order it runs in: `add_middleware()` inserts at
    position 0, so each later call wraps the ones before it. Registering them
    all here keeps that order in one readable place instead of scattered over
    decorators and a caller in server.py.

    Do not "fix" this by listing CORS first and auth_guard last: that reverses
    the stack, puts the session inside the gates, and `assert_middleware_order`
    refuses to start.
    """
    app.middleware("http")(auth_guard)          # innermost of the four
    app.middleware("http")(log_gui_requests)
    app.add_middleware(VaultSessionMiddleware, max_age=SESSION_MAX_AGE,
                       cookie_name=vault_sessions.SESSION_COOKIE)
    # CORS answers a request before any of them, so it goes outermost -- which
    # add_middleware() makes the LAST call.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
