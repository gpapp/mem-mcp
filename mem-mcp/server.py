"""
server.py  - Entry point for the Memory Vault.

Starts a unified FastAPI server that handles:
  • MCP server  → /mcp
  • Web GUI     → /gui
  • REST API    → /api

All services run on port 8080 by default.
"""

import os
import asyncio
from contextlib import suppress
from urllib.parse import urlsplit
import uvicorn
import sys as _sys
from pathlib import Path as _Path
_src = _Path(__file__).resolve().parent / "src" / "mem_mcp"
for _sub in ("core", "domain", "api"):
    _p = str(_src / _sub)
    if _p not in _sys.path:
        _sys.path.insert(0, _p)
import memory as mem
import status_monitor

from mcp_tools import mcp
from gui import web_app, McpAuthGuard, assert_middleware_order
from fastapi.middleware.cors import CORSMiddleware
import sessions as vault_sessions
import audit
from memory import SESSION_MAX_AGE
from starlette.middleware import Middleware as StarletteMiddleware
mcp_cors = StarletteMiddleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True
)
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


# Enable CORS for the unified server
web_app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# The stack is complete only now, so this is the first point where the order can
# be checked. A process that serves 500s on every request because the session
# middleware ended up inside the gates is much worse than one that refuses to
# start and says so — see gui.assert_middleware_order.
assert_middleware_order(web_app)

# The MCP CORS above (`mcp_cors`) keeps its wildcard, and that is not an
# oversight: it is handed to mcp.http_app() and therefore sits *inside*
# McpAuthGuard, so it only ever runs on a request that has already presented a
# verified session, Basic credential or access key. Narrowing it would only
# restrict clients that are already authenticated, and MCP clients are not
# browsers — the bridge talks to this over plain HTTP from node.

# ---------------------------------------------------------------------------
# Merge MCP into the Web GUI app
# ---------------------------------------------------------------------------

async def _audit_purge_loop():
    """Drop audit rows past MEM_AUDIT_KEEP_DAYS, hourly.

    A retention purifier that only ran inside the backup scheduler would die
    the day an operator set MEM_BACKUP_ENABLED=0 — the backup task is谁的
    process it started as. So it is the process's own hourly task, next to
    the session GC, and cheap when there is nothing to delete.
    """
    while True:
        await asyncio.sleep(3600)
        try:
            removed = await asyncio.to_thread(audit.purge_audit_log)
            if removed:
                print(f"Audit: dropped {removed} row(s) past "
                      f"{audit.audit_keep_days()} day retention", flush=True)
        except Exception as exc:
            print(f"Audit: hourly purge failed: {exc}", flush=True)


async def _session_gc_loop():
    """Drop expired sessions hourly, off the request path.

    A blocking sqlite DELETE inside an event-loop task would stall the server,
    which is the same mistake the reclassify path avoids by draining from a
    worker pool. One row per login makes this trivial work, so it runs in a
    thread rather than growing a pool.
    """
    while True:
        await asyncio.sleep(3600)
        try:
            await asyncio.to_thread(vault_sessions.purge_expired_sessions)
        except Exception as exc:
            print(f"Sessions: hourly purge failed: {exc}", flush=True)

# Auth for the MCP app itself.
#
# This used to be a SessionMiddleware and nothing else: nginx authenticated
# /mcp with auth_basic, so the app never checked a credential. Removing
# auth_basic from nginx_snippet.conf is what lets a PSK reach the app, and this
# guard is the app taking that job over. It sits *inside* the parent app's
# VaultSessionMiddleware (which is on web_app), so `scope["session"]` is already
# populated by the time it runs and a dashboard session is one of the three
# credentials it accepts.
mcp_app = mcp.http_app(transport="http", path="/mcp", middleware=[mcp_cors])
web_app.mount("/", McpAuthGuard(mcp_app))

# Ensure MCP lifespan is handled by the parent app
from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app):
    async with mcp_app.lifespan(mcp_app):
        from migrate_client_context import migrate_client_context, strip_scope_properties, restore_scope_links, llm_backfill_scope, sync_qdrant_scope
        from backup import BACKUP_ENABLED, scheduled_backup_loop
        # Expired sessions are dropped here and hourly after this. Without it
        # the table only ever grows, and the only other thing that deletes a
        # row is a request that happens to present the dead cookie.
        try:
            removed = vault_sessions.purge_expired_sessions()
            if removed:
                print(f"Sessions: dropped {removed} expired", flush=True)
        except Exception as exc:
            print(f"Sessions: could not purge expired sessions: {exc}", flush=True)
        # Live notes: a restart or a dropped socket removes the WS route's
        # `finally` that writes `paused` on close, so the row it guarded
        # outlives the socket. `recording` rows with no live gate and
        # `processing` rows whose job registry died with the process are the
        # two statuses a boot can prove dead, and they are what made a dead
        # session report "Recording" with a Start button that answered 409.
        try:
            dead = mem.db_reset_dead_session_statuses()
            if dead.get("recordingReset") or dead.get("processingReset"):
                print(f"Live notes: reset {dead.get('recordingReset', 0)} stale "
                      f"recording and {dead.get('processingReset', 0)} stale "
                      f"processing session statuses", flush=True)
        except Exception as exc:
            print("Live notes: could not reset dead session statuses: "
                  f"{exc}", flush=True)
        await mem.ensure_ollama_models()
        await migrate_client_context()
        await sync_qdrant_scope()
        await strip_scope_properties()
        await restore_scope_links()
        await llm_backfill_scope()
        await mem.run_consistency_checks()
        await mem.run_diary_consistency_checks()
        await mem.fix_diary_entries()
        await mem.sync_orphans()
        # Daily savepoints run as their own task so a long export never blocks
        # the app from serving requests; the loop sleeps until the next slot.
        backup_task = None
        if BACKUP_ENABLED:
            backup_task = asyncio.create_task(scheduled_backup_loop())
        # Same reasoning: re-chunking the long records that predate chunking
        # costs one embedding call per chunk. Run after sync_orphans so the two
        # stores are already consistent, and off the lifespan so a large vault
        # does not delay serving. It is idempotent and bounded per boot, so a
        # restart picks up whatever is left.
        rechunk_task = asyncio.create_task(mem.rechunk_unindexed_records())
        # One poller for the whole process, feeding every connected browser via
        # SSE. It is here rather than in the GUI module so that the interval is
        # read from the same config the rest of the lifespan uses, and so the
        # task is cancelled with the others instead of outliving the app.
        status_task = asyncio.create_task(
            status_monitor.broadcast_loop(mem.fetch_ollama_status, mem.STATUS_POLL_SECONDS)
        )
        session_gc_task = asyncio.create_task(_session_gc_loop())
        audit_purge_task = asyncio.create_task(_audit_purge_loop())
        try:
            yield
        finally:
            for task in (backup_task, rechunk_task, status_task, session_gc_task,
                         audit_purge_task):
                if task:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

web_app.router.lifespan_context = lifespan


from fastapi.responses import RedirectResponse

if __name__ == "__main__":
    print(f"--- Memory Vault Unified Server starting ---")
    print(f"--- Base URL: {mem.BASE_URL or 'Relative'} ---")
    print(f"--- All services on port 8080: /gui, /api, /mcp ---")

    # Extract nginx proxy prefix from BASE_URL so the SSE endpoint event
    # includes the full path the client needs to POST back through the proxy.
    # e.g. BASE_URL=https://host/mcp → root_path=/mcp → endpoint event=/mcp/messages/
    from urllib.parse import urlparse
    root_path = urlparse(mem.BASE_URL).path.rstrip("/") if mem.BASE_URL else ""

    uvicorn.run(web_app, host="0.0.0.0", port=8080, root_path=root_path)