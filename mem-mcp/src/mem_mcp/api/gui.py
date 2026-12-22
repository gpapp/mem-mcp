"""
gui.py – FastAPI web application for the Memory Vault dashboard.

Provides:
  - GET  /gui              → interactive dashboard SPA
  - GET  /api/memories     → list all memories for the current user
  - POST /api/memories     → create a new memory
  - PUT  /api/memories/{id} → update an existing memory
  - DELETE /api/memories/{id} → delete a memory
  - GET  /api/diary        → list all diary entries
  - POST /api/diary        → create / update a diary entry
  - GET  /api/categories   → list distinct category names

All REST responses are JSON.  The GUI uses fetch() with relative URLs so
it works behind any reverse proxy regardless of base path.

User identity is extracted from the incoming request's Basic-Auth header
or common proxy headers – identical logic to the MCP server.
"""

# ---------------------------------------------------------------------------
# Re-export facade -- temporary scaffolding for the gui.py split.
#
# No api module imports gui.py (the direction is routes_* -> deps / auth /
# middleware -> domain modules), but a few names still have outside readers, so
# gui.py re-exports them from their real homes:
#
#   web_app                  defined here
#   McpAuthGuard             auth.py        (server.py)
#   assert_middleware_order  middleware.py  (server.py)
#
# The grouped imports below also keep their names visible from gui.py for the
# routes that remain here. Remove an entry once nothing reads it from gui.py
# any more; do not add new ones.
# ---------------------------------------------------------------------------

import os
import base64
import logging
import re

import memory as mem
import brief_jobs
from chat_manager import register_chat_routes
# The split's facade: request identity helpers now live in deps.py. Imported
# here for the routes below and re-exported for anything that still reads them
# from gui.py. Scaffolding -- remove an entry once nothing imports it from here.
from deps import _user, _require_user, _require_admin, _user_table
# The same facade for the auth layer: the credential checks, the bearer ladder,
# the auth/PSK routes and the MCP guard live in auth.py now. Imported here for
# the middleware below and the routes around it, and re-exported for server.py
# and anything else that still reads them from gui.py. Scaffolding -- remove an
# entry once nothing imports it from here.
from auth import router as auth_router
from auth import (
    McpAuthGuard,
    _base_url,
    _check_session_auth,
    _request_path,
    registration_config,
    resolve_bearer_token,
)
# The HTTP middleware chain lives in middleware.py now. install_middleware is
# the one registration; assert_middleware_order is re-exported for server.py and
# toggle_strict_slashes for the startup event below. Scaffolding -- remove an
# entry once nothing imports it from here.
from middleware import (
    assert_middleware_order,
    install_middleware,
    toggle_strict_slashes,
)
# The fact and duplicate routes live in routes_memories.py, the diary
# routes in routes_diary.py, the client/context routes in routes_clients.py,
# the commitment/deliverable/decision routes in routes_registers.py, the
# graph routes in routes_graph.py, the sharing/audit routes in
# routes_sharing.py, the admin/settings/maintenance/status/events/skills
# routes in routes_admin.py, the backup/restore routes in routes_backup.py
# and the live notes routes in routes_live.py now. Imported here for the
# includes below; MERGE_MAX_CLUSTER is re-exported for the template context
# and _roster_with_actions for the facade.
# Scaffolding -- remove an entry once nothing imports it from here.
from routes_memories import router as memories_router
from routes_memories import MERGE_MAX_CLUSTER
from routes_diary import router as diary_router
from routes_clients import router as clients_router
from routes_clients import _roster_with_actions
from routes_registers import router as registers_router
from routes_graph import router as graph_router
from routes_sharing import router as sharing_router
from routes_admin import router as admin_router
from routes_backup import router as backup_router
from routes_live import router as live_router
from migrate_client_context import (
    reclassify_single_fact,
)
from fastapi import Request, FastAPI, HTTPException
from fastapi.responses import Response, HTMLResponse, RedirectResponse
from memory import SESSION_MAX_AGE # Import from memory.py
import sessions as vault_sessions
from sessions import (VaultSession, create_session,
                      delete_session, load_session,
                      create_psk, list_psks,
                      revoke_psk, resolve_psk, normalise_label,
                      MAX_EXPIRY_DAYS,
                      list_credentials,
                      list_all_google_identities,
                      link_google_identity, resolve_google_identity,
                      GOOGLE_PROVIDER, verify_account_password, user_id_taken,
                      create_credentials, validate_email,
                      issue_verification_token,
                      verify_email_token, verification_email, send_mail,
                      registration_enabled, allow_registration_attempt)
import google_auth
import audit
import sharing
from jinja2 import Environment, FileSystemLoader, select_autoescape

web_app = FastAPI(
    title="Memory Vault GUI",
    # FastAPI registers /docs, /redoc and /openapi.json inside __init__, i.e.
    # before every route here and before the "/" MCP mount — so they are reached
    # by an unauthenticated GET. auth_guard only matches /gui* and /api*, so it
    # never sees them. They hand out the full route list, every parameter name
    # and the whole schema. There is no consumer of the OpenAPI document in this
    # app, so it is switched off rather than authenticated.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
# Persistent sessions, not cookie sessions. See sessions.py for why, and for the
# one thing that changed as a result: `request.session["pass"]` no longer exists
# and cannot be written, so the Setup page shows a PSK instead of the password.
# The chain -- including where VaultSessionMiddleware must sit relative to the
# two http gates -- is installed by middleware.install_middleware below.

templates = Environment(
    loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), "..", "..", "..", "templates")),
    autoescape=select_autoescape(["html", "xml"])
)

# The whole HTTP middleware chain -- CORS, the persistent session, the request
# log and the auth guard -- is installed by middleware.install_middleware in the
# one order it is allowed to run in: CORS -> session -> log_gui_requests ->
# auth_guard -> routes. assert_middleware_order() (called by server.py once the
# stack is complete) refuses to start if that order is ever reversed.
install_middleware(web_app)

@web_app.on_event("startup")
async def startup_event():
    toggle_strict_slashes(web_app)


# The chat tab lives in its own module; it registers its routes here so
# gui.py stays the one place the app is assembled.
register_chat_routes(web_app, _require_user, _user)


web_app.include_router(admin_router)


web_app.include_router(memories_router)
web_app.include_router(diary_router)
web_app.include_router(clients_router)
web_app.include_router(registers_router)


web_app.include_router(backup_router)


web_app.include_router(graph_router)



web_app.include_router(auth_router)


web_app.include_router(sharing_router)


@web_app.get("/api/live/worklet.js", response_class=Response)
async def get_live_worklet(request: Request):
    """Serve the vendored microphone worklet from an authenticated route.

    It is a static file, but there is no `StaticFiles` mount in this app and
    adding one would expose a second unauthenticated surface just for a
    processor. `auth_guard` covers `/api*`, and `_require_user` keeps the
    handler honest when it is called directly.
    """
    _require_user(request)
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "templates", "live-worklet.js")
    with open(path, "rb") as handle:
        body = handle.read()
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


web_app.include_router(live_router)


# ---------------------------------------------------------------------------
# HTML Routes
# ---------------------------------------------------------------------------

def _get_auth_context(request: Request):
    """What the landing page, the Setup page and the bridge script need to render.

    There is no password in here any more. It used to be reconstructed from the
    session purely so the pages could print it and rebuild a Basic header from
    it — which put a live credential into the HTML of every page load, into
    localStorage-friendly copy-paste, and (before this change) into a cookie
    and then onto disk. A PSK is created once in Access Keys and is shown once;
    nothing here can retrieve it afterwards, by design.
    """
    auth_user = request.session.get("user")
    auth_header = request.headers.get("Authorization")
    if not auth_user and auth_header and auth_header.startswith("Basic "):
        # Keep working for a browser that arrived with a Basic header instead of
        # the login form; the header itself is passed through, not decoded.
        try:
            decoded = base64.b64decode(auth_header.split(" ")[1]).decode("utf-8")
            if ":" in decoded:
                auth_user = decoded.split(":", 1)[0]
        except Exception:
            pass
    if not auth_user:
        auth_user = "unknown"

    # Intelligently calculate MCP_URL
    # If BASE_URL is https://hass.securemail.hu/mcp, we want the mcp_url to be https://hass.securemail.hu/mcp/mcp
    mcp_url = f"{mem.BASE_URL}/mcp"

    return {
        "AUTH_USER": auth_user,
        "PSK_PREFIX": vault_sessions.PSK_PREFIX,
        "MCP_URL": mcp_url,
    }


def dashboard_context(user_id: str) -> dict:
    """The one context dashboard.html, its partials, CSS and JS render with.

    The page and every asset it loads must be rendered from this, not from
    their own copies: the JS embeds Jinja constants (BASE_URL, PSK_PREFIX,
    MCP_URL, MERGE_MAX_CLUSTER, SESSION_MAX_AGE_DAYS), so an asset rendered
    with a different context would ship literal braces to the browser.
    """
    ctx = {
        "AUTH_USER": user_id,
        "PSK_PREFIX": vault_sessions.PSK_PREFIX,
        "MCP_URL": f"{mem.BASE_URL}/mcp",
        "BASE_URL": mem.BASE_URL or "/",
        # One source of truth for the cluster cap: the input's max attribute, the
        # client-side validation and the server-side 400 must not disagree.
        "MERGE_MAX_CLUSTER": MERGE_MAX_CLUSTER,
        # Shown next to the session count so the number the UI promises and the one
        # the store enforces come from the same place.
        "SESSION_MAX_AGE_DAYS": SESSION_MAX_AGE // 86400,
        # Whether the Service tab is rendered at all. The tab and its page are
        # omitted for a non-admin rather than shown and refused, so the option is
        # not advertised to someone who cannot use it.
        "IS_ADMIN": mem.is_admin_user(user_id),
    }
    # Same reasoning as IS_ADMIN, for the same reason: with sharing off, every
    # share route answers 404 and "Shared with me" renders "⚠️ Could not load."
    # on every page load — a card advertising a feature that is not deployed.
    ctx["SHARING_ENABLED"] = sharing.sharing_enabled()
    return ctx


@web_app.get("/favicon.svg", response_class=Response)
async def get_favicon():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "templates", "favicon.svg")
    with open(path, "rb") as f:
        return Response(content=f.read(), media_type="image/svg+xml")


def _render(name: str, **ctx):
    return templates.get_template(f"{name}.html").render(**ctx)


@web_app.get("/", response_class=HTMLResponse)
async def get_landing(request: Request):
    creds = _check_session_auth(request)
    ctx = _get_auth_context(request)
    base_url = mem.BASE_URL or "/"
    ctx["BASE_URL"] = base_url
    ctx["authenticated"] = bool(creds)
    # Per-method, not one "registration is on". The two halves fail
    # independently: an email account cannot be created without somewhere to
    # send the verification link, and a Google button needs a client id *and*
    # secret or the redirect starts and cannot finish. One flag would render a
    # form the server refuses. See registration_config().
    signup = registration_config()
    ctx["SIGNUP_EMAIL"] = signup["email"]
    ctx["SIGNUP_GOOGLE"] = signup["google"]
    ctx["SIGNUP_PASSWORD_MIN"] = signup["password_hint"]
    # Both flows redirect back here with a query value rather than rendering
    # their own outcome page, so the answer lives in one place. Fixed strings
    # only -- see _landing().
    ctx["VERIFIED"] = request.query_params.get("verified", "")
    ctx["GOOGLE_RESULT"] = request.query_params.get("google", "")
    html = _render("landing", **ctx)
    return HTMLResponse(content=html)


@web_app.get("/gui", response_class=HTMLResponse)
async def get_gui(request: Request):
    creds = _check_session_auth(request)
    if not creds:
        return RedirectResponse(url=mem.BASE_URL or "/", status_code=302)
    ctx = dashboard_context(creds)
    # The page keeps its pre-split AUTH_USER source: the raw header-derived
    # name from _get_auth_context (session user, unverified Basic name, else
    # "unknown"). Switching it to the verified identity is a separate change
    # with its own tests for the bearer and Basic-alias paths.
    ctx["AUTH_USER"] = _get_auth_context(request)["AUTH_USER"]
    html = _render("dashboard", **ctx)
    return HTMLResponse(content=html)


# ---------------------------------------------------------------------------
# Dashboard assets
# ---------------------------------------------------------------------------

# The dashboard's CSS and JS are whitelisted by name -> template, and rendered
# rather than served as static files: the JS embeds Jinja constants
# ({{BASE_URL}}, {{PSK_PREFIX}}, {{MCP_URL}}, {{MERGE_MAX_CLUSTER}},
# {{SESSION_MAX_AGE_DAYS}}), so a raw file would ship the braces literally and
# break apiBase, logout and the PSK display.
#
# A literal dict, never a path built from the request. Each entry is added in
# the same commit as the file it names: an entry without a file is a 500, a
# file without an entry is a 404.
DASHBOARD_ASSETS = {"dashboard.css": "dashboard.css", "core.js": "js/core.js",
                    "status_ui.js": "js/status_ui.js",
                    "service_admin.js": "js/service_admin.js",
                    "clients.js": "js/clients.js",
                    "briefing_actions.js": "js/briefing_actions.js",
                    "live.js": "js/live.js",
                    "fact_pane.js": "js/fact_pane.js",
                    "diary.js": "js/diary.js",
                    "corrections.js": "js/corrections.js",
                    "dedup.js": "js/dedup.js",
                    "graph.js": "js/graph.js",
                    "sharing.js": "js/sharing.js"}


def _dashboard_asset(name: str, media_type: str, user_id: str) -> Response:
    template_name = DASHBOARD_ASSETS.get(name)
    if template_name is None:
        raise HTTPException(status_code=404, detail=f"Unknown dashboard asset: {name}")
    body = templates.get_template(template_name).render(**dashboard_context(user_id))
    return Response(content=body, media_type=media_type,
                    headers={"Cache-Control": "no-cache"})


@web_app.get("/gui/dashboard.css", response_class=Response)
async def get_dashboard_css(request: Request):
    return _dashboard_asset("dashboard.css", "text/css", _require_user(request))


@web_app.get("/gui/js/{name}", response_class=Response)
async def get_dashboard_js(name: str, request: Request):
    return _dashboard_asset(name, "application/javascript", _require_user(request))
