"""Admin, settings, maintenance, status, events and skills routes.

The ``api/admin/*``, ``api/settings*``, ``api/maintenance*``, ``api/status*``,
``api/events`` and ``api/skills`` endpoints live on ``router``, together with
the request models they validate, the ASR-token probe helpers and the
server-status snapshot helpers.

``_asr_url_with_language`` and the websockets client selection are here
because the ASR-token probe calls them; gui.py imports both back for the live
proxy, which has not moved yet.

This module must never import gui.py: the dependency direction is
gui -> routes_admin -> deps / auth / domain modules.
"""

import asyncio
import json
import logging
import os
import urllib.parse
from typing import Optional

import httpx

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

import memory as mem
import skill_catalogue
import status_monitor
import sessions as vault_sessions
from auth import HTPASSWD_PATH, _service_unavailable, registration_config
from deps import _require_admin, _require_user, _user_table
from migrate_client_context import start_reclassify_scope, get_reclassify_status
from sessions import (
    normalise_username,
    disable_credentials, enable_credentials,
    delete_credentials, delete_google_identities,
    delete_sessions_for_user, revoke_all_psks,
    list_htpasswd_users, get_credentials,
)

# The outbound half of the Live notes proxy. uvicorn serves the browser socket
# without this package, but the server-side connection to asr-mcp needs a
# client. The two imports cover websockets 14+ (`additional_headers`) and the
# older asyncio client (`extra_headers`); the app refuses recording with a
# clear message rather than failing at import when neither is available.
try:  # pragma: no cover - version selection is environment-dependent
    from websockets.asyncio.client import connect as _ws_connect
    _WS_HEADER_KWARG = "additional_headers"
except Exception:  # noqa: BLE001
    try:
        from websockets import connect as _ws_connect
        _WS_HEADER_KWARG = "extra_headers"
    except Exception:  # noqa: BLE001
        _ws_connect = None
        _WS_HEADER_KWARG = "additional_headers"


router = APIRouter()


# ---------------------------------------------------------------------------
# Admin surface — the Service tab
#
# Everything below is behind `_require_admin`, and the whole Service page is
# inside `{% if IS_ADMIN %}` in the template, so a non-admin is neither shown
# the tab nor able to reach a handler behind it. Both halves matter and neither
# substitutes for the other: the template gate is UX, the guard is the boundary.
# ---------------------------------------------------------------------------


@router.get("/api/admin/users", response_class=JSONResponse)
async def api_admin_list_users(request: Request):
    """Every account across all three credential stores, plus the signup state.

    Read-only. `registration` is what the landing page is currently offering,
    reported so an operator can answer "is signup even on?" from the same
    screen as the accounts that came out of it. It is deliberately *not*
    changeable here: `MEM_REGISTRATION_ENABLED` is read once at import, and a
    runtime toggle would be a second, disagreeing source for the same question.
    """
    admin = _require_admin(request)
    return {
        "admin": admin,
        "users": _user_table(),
        "registration": registration_config(),
        "htpasswd_path": HTPASSWD_PATH if os.path.exists(HTPASSWD_PATH) else "",
    }


@router.post("/api/admin/users/{user_id}/disable", response_class=JSONResponse)
async def api_admin_disable_user(user_id: str, request: Request):
    """Suspend an account. The vault is untouched; the key is not released.

    A disabled account keeps its `userId`, so its records stay reachable and a
    later Enable puts it back exactly as it was. That is the difference between
    this and the delete below, and it is the reason both are offered.
    """
    _require_admin(request)
    key = normalise_username(user_id)
    if not key or not disable_credentials(key):
        raise HTTPException(
            status_code=404,
            detail=f"No registrable account named '{key}'. htpasswd accounts "
                   "and Google-only vaults cannot be disabled from here.",
        )
    logging.getLogger("memory-vault").info(f"admin: disabled account {key!r}")
    return {"ok": True, "user_id": key, "disabled": True}


@router.post("/api/admin/users/{user_id}/enable", response_class=JSONResponse)
async def api_admin_enable_user(user_id: str, request: Request):
    """Undo a suspension. The account can sign in again."""
    _require_admin(request)
    key = normalise_username(user_id)
    if not key or not enable_credentials(key):
        raise HTTPException(
            status_code=404,
            detail=f"No suspended account named '{key}'.",
        )
    logging.getLogger("memory-vault").info(f"admin: re-enabled account {key!r}")
    return {"ok": True, "user_id": key, "disabled": False}


@router.delete("/api/admin/users/{user_id}", response_class=JSONResponse)
async def api_admin_delete_user(user_id: str, request: Request):
    """Remove an account and every credential attached to it. Irreversible.

    What this removes: the `credentials` row, every linked external identity,
    every browser session and every access key. What it does NOT remove is the
    vault -- the facts, diary entries, clients and projects stay in Neo4j and
    Qdrant, because they are keyed by `userId` and nothing here deletes by it.
    An operator who wants the data gone takes a savepoint first, or restores
    over it.

    Every credential is removed, not just the password, because the two halves
    are independent: `/mcp` accepts *only* an access key, so deleting the
    credentials row while leaving a key behind would produce an account that no
    longer exists and a client that can still read the vault. `resolve_google_identity`
    has the same shape -- a subject resolving to a vault nothing can disable.

    Two refusals, and neither is negotiable:
      * the configured admin cannot delete itself -- an app with
        `MEM_ADMIN_USER` set to an account that no longer exists has no admin at
        all, and the only way back is an env edit and a restart;
      * nobody can delete the account they are signed in as, which is the same
        lockout by a route one click away.
    """
    admin = _require_admin(request)
    key = normalise_username(user_id)
    if not key:
        raise HTTPException(status_code=404, detail="No such account.")
    if key == admin:
        raise HTTPException(
            status_code=400,
            detail="This is the account you are signed in as. Sign in as another "
                   "administrator first.",
        )
    if mem.is_admin_user(key):
        raise HTTPException(
            status_code=400,
            detail="That is the configured MEM_ADMIN_USER account. Delete "
                   "refused; disable it instead, or clear MEM_ADMIN_USER first.",
        )
    if key in set(list_htpasswd_users()) and not get_credentials(key):
        raise HTTPException(
            status_code=404,
            detail=f"No registrable account named '{key}'.",
        )

    removed = {
        "credentials": bool(delete_credentials(key)),
        "google_identities": delete_google_identities(key),
        "sessions": delete_sessions_for_user(key),
        "access_keys": revoke_all_psks(key),
    }
    if not any(removed.values()):
        raise HTTPException(status_code=404, detail=f"No such account '{key}'.")
    logging.getLogger("memory-vault").warning(
        f"admin: DELETED account {key!r} (vault records left in place) — {removed}"
    )
    return {"ok": True, "user_id": key, "removed": removed,
            "vault_records_kept": True}


@router.get("/api/admin/consistency", response_class=JSONResponse)
async def api_admin_consistency(request: Request):
    """Run both read-only consistency checks and return what they found.

    These are boot steps. Nothing about them was reachable from the UI, so a
    mismatch between the two stores was only ever discoverable by reading
    `memory-vault.log` on the host.

    Expect the count-mismatch rows to be non-empty after a normal period of
    use, and expect them to be *fixed* by a repair rather than by a check:
    the boot order runs these checks before `sync_orphans()`, so a mismatch
    here means "the repair below has that many to fix", not "data is lost".
    """
    _require_admin(request)
    try:
        facts, diary = await asyncio.gather(
            mem.run_consistency_checks(), mem.run_diary_consistency_checks()
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
    return {"ok": bool(facts.get("ok")) and bool(diary.get("ok")),
            "facts": facts, "diary": diary}


@router.post("/api/admin/repair", response_class=JSONResponse)
async def api_admin_repair(request: Request):
    """Repair what the checks found: fill in diary metadata, reconcile the stores.

    Takes the maintenance lock for the calling admin, because this writes in
    bulk and interleaves with a backup or a reclassify the same way they would
    with each other. It is the only place `sync_orphans()` is reachable by
    hand; on boot it runs unattended after the checks.

    Run the check first. The check is free and read-only; the repair re-embeds
    records, and "deleted 40,000 orphans" is a much worse thing to discover
    after the fact than to see before pressing the button.
    """
    admin = _require_admin(request)
    if not mem.claim_maintenance(admin, "repair"):
        raise HTTPException(
            status_code=409,
            detail="Another maintenance operation is running — wait for it to finish.",
        )
    try:
        diary_fix = await mem.fix_diary_entries()
        orphans = await mem.sync_orphans()
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
    finally:
        mem.release_maintenance(admin)
    logging.getLogger("memory-vault").info(
        f"admin: repair run by {admin!r} — diary={diary_fix} orphans={orphans}"
    )
    return {"ok": True, "diary": diary_fix, "orphans": orphans}


@router.post("/api/maintenance/reclassify", response_class=JSONResponse)
async def api_start_reclassify(request: Request):
    """Start a full Ollama scope reclassification as a background job (409 if running)."""
    try:
        result = start_reclassify_scope(_require_admin(request))
        if not result["started"]:
            detail = ("A backup or restore is running — wait for it to finish."
                      if result.get("conflict") == "maintenance"
                      else "Reclassification already running.")
            raise HTTPException(status_code=409, detail=detail)
        return result["job"]
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/maintenance/reclassify", response_class=JSONResponse)
async def api_reclassify_status(request: Request):
    """Return the current (or last) reclassification job status."""
    try:
        return get_reclassify_status(_require_admin(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class AsrTokenRequest(BaseModel):
    token: str = ""


@router.get("/api/settings/asr-token", response_class=JSONResponse)
async def api_get_asr_token(request: Request):
    user_id = _require_user(request)
    hint = await asyncio.to_thread(vault_sessions.asr_token_hint, user_id)
    return {"set": bool(hint), "hint": hint}


def _asr_handshake_status(exc: Exception) -> Optional[int]:
    """The HTTP status of a rejected WebSocket handshake, across versions."""
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


async def _probe_asr_websocket(token: str, user_id: str) -> dict:
    """The socket handshake, kept as the fallback for an older asr-mcp.

    Versions that predate the languages route expose no authenticated endpoint
    that is free to call, so the handshake is the only way to validate a key
    there -- at the cost of a model load, which is why it is no longer the first
    choice.
    """
    if _ws_connect is None:
        return {
            "status": "unreachable",
            "detail": (
                "The server is missing the websockets dependency. Rebuild "
                "the mem-mcp container from requirements.txt."
            ),
        }
    url = _asr_url_with_language(mem.ASR_WS_URL, "auto")
    try:
        connection = await asyncio.wait_for(
            _ws_connect(url, **{_WS_HEADER_KWARG: {"X-API-Key": token}}),
            timeout=10,
        )
    except asyncio.TimeoutError:
        return {"status": "unreachable",
                "detail": f"{mem.ASR_WS_URL} did not complete a handshake in 10s."}
    except Exception as exc:  # noqa: BLE001 - classified, then reported
        code = _asr_handshake_status(exc)
        if code in (401, 403):
            mem.logger.warning(
                f"live notes: ASR token handshake rejected (HTTP {code}) "
                f"for user={user_id}"
            )
            return {
                "status": "rejected",
                "detail": (
                    f"asr-mcp refused the token (HTTP {code}). Save the key "
                    "your asr-mcp server expects and try again."
                ),
            }
        mem.logger.warning(
            f"live notes: ASR token test could not reach {mem.ASR_WS_URL}: "
            f"{type(exc).__name__}: {exc}"
        )
        suffix = f" (HTTP {code})" if code else ""
        return {
            "status": "unreachable",
            "detail": f"Could not reach {mem.ASR_WS_URL}{suffix}: {exc}",
        }
    try:
        await connection.close()
    except Exception:
        pass
    mem.logger.info(f"live notes: ASR token handshake accepted for user={user_id}")
    return {"status": "accepted",
            "detail": "asr-mcp accepted the token."}


async def _probe_asr_token(token: str, user_id: str) -> dict:
    """Classify a key against asr-mcp's cheap authenticated endpoint.

    It used to open a throwaway socket, and asr-mcp loads the recogniser when a
    socket opens: saving a key paid a model load on the 4 GB card Ollama is also
    using, and testing it again paid another. `GET /api/asr/languages` sits
    behind the same auth middleware and answers from a static list, so the check
    costs one HTTP round trip.

    A rejected key and an unreachable server are different remedies, so they are
    different answers. Returning one `ok: false` for both would send an operator
    to restart a service that is running fine and simply does not know their
    token.
    """
    url = mem.asr_languages_url(mem.ASR_WS_URL)
    if not url:
        return {
            "status": "unreachable",
            "detail": (
                "MEM_ASR_WS_URL is not configured, so there is no server to "
                "check the token against."
            ),
        }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, headers={"X-API-Key": token})
    except Exception as exc:  # noqa: BLE001 - classified, then reported
        mem.logger.warning(
            f"live notes: ASR token test could not reach {url}: "
            f"{type(exc).__name__}: {exc}"
        )
        return {
            "status": "unreachable",
            "detail": f"Could not reach {url}: {exc}",
        }
    code = response.status_code
    if code == 404:
        # An asr-mcp older than the languages route. Fall back to the one check
        # it does offer rather than refusing to store a key that works.
        mem.logger.info(
            f"live notes: {url} is not served by this asr-mcp; falling back "
            "to a socket handshake"
        )
        return await _probe_asr_websocket(token, user_id)
    if code in (401, 403):
        mem.logger.warning(
            f"live notes: ASR token rejected (HTTP {code}) for user={user_id}")
        return {
            "status": "rejected",
            "detail": (
                f"asr-mcp refused the token (HTTP {code}). Save the key "
                "your asr-mcp server expects and try again."
            ),
        }
    if code >= 400:
        mem.logger.warning(
            f"live notes: ASR token test got HTTP {code} from {url}")
        return {
            "status": "unreachable",
            "detail": f"{url} answered HTTP {code}, so the token could not be checked.",
        }
    mem.logger.info(f"live notes: ASR token accepted for user={user_id}")
    return {"status": "accepted",
            "detail": "asr-mcp accepted the token."}


@router.put("/api/settings/asr-token", response_class=JSONResponse)
async def api_set_asr_token(request: Request, body: AsrTokenRequest):
    user_id = _require_user(request)
    token = (body.token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="an ASR token is required")
    # Validate before storing: a token saved unchecked makes the failure show
    # up as a recording that cannot start, with nothing connecting it to the
    # value that caused it.
    probe = await _probe_asr_token(token, user_id)
    if probe["status"] == "rejected":
        raise HTTPException(status_code=400, detail=probe["detail"])
    if probe["status"] != "accepted":
        raise HTTPException(status_code=503, detail=probe["detail"])
    try:
        saved = await asyncio.to_thread(
            vault_sessions.set_asr_token, user_id, token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # The hint, never the token. The next request that needs the value is the
    # WebSocket, and it reads the store directly.
    return {"set": True, "hint": saved.get("hint")}


@router.delete("/api/settings/asr-token", response_class=JSONResponse)
async def api_clear_asr_token(request: Request):
    user_id = _require_user(request)
    cleared = await asyncio.to_thread(
        vault_sessions.clear_asr_token, user_id)
    return {"cleared": bool(cleared)}


@router.post("/api/settings/asr-token/test", response_class=JSONResponse)
async def api_test_asr_token(request: Request):
    """Test the stored token without ever returning it to the page."""
    user_id = _require_user(request)
    token = await asyncio.to_thread(vault_sessions.get_asr_token, user_id)
    if not token:
        raise HTTPException(
            status_code=400,
            detail="No ASR token is stored. Save one before testing it.",
        )
    return await _probe_asr_token(token, user_id)


def _asr_url_with_language(base_url: str, language: str) -> str:
    parts = urllib.parse.urlsplit(base_url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
             if k != "language"]
    query.append(("language", (language or "auto").strip() or "auto"))
    return urllib.parse.urlunsplit((
        parts.scheme, parts.netloc, parts.path,
        urllib.parse.urlencode(query), parts.fragment,
    ))


@router.get("/api/skills", response_class=JSONResponse)
async def api_list_skills(request: Request):
    """List all available skill workflows discovered from the skills/ directory."""
    _require_user(request)
    return {"skills": skill_catalogue.list_skills()}


@router.get("/api/events")
async def sse_events(request: Request):
    user_id = _require_user(request) # Ensure user is authenticated for SSE stream
    # Create a private queue for this specific connection
    queue = asyncio.Queue()
    mem.db_subscribers.append(queue)

    async def event_generator():
        try:
            # Initial async state: a tab that reconnects after missing a
            # `live_gate_released` event learns the current gate state without
            # polling `/api/live/transcriptions/{id}/status`.
            yield {
                "event": "live_gate_state",
                "data": json.dumps({"recording": mem.LIVE_GATE.is_recording(user_id)}),
            }
            while True:
                if await request.is_disconnected():
                    break
                try:
                    # Wait for an event with a timeout to periodically check for disconnects
                    event = await asyncio.wait_for(queue.get(), timeout=5.0)
                    # Only send events belonging to this specific user
                    if event["user_id"] == user_id:
                        yield {
                            "event": event["event_type"],
                            "data": json.dumps(event["payload"])
                        }
                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    mem.logger.error(f"Error in SSE generator: {e}")
                    await asyncio.sleep(1)
        finally:
            if queue in mem.db_subscribers:
                mem.db_subscribers.remove(queue)
            mem.logger.info(f"SSE stream for user {user_id} closed.")

    return EventSourceResponse(event_generator())


# ---------------------------------------------------------------------------
# Server status (Ollama residency)
#
# The status widget in the corner of the Memories and Diary pages, and the
# model panel on the Setup page, read from one snapshot taken by one poller for
# the whole process. A browser tab does not poll Ollama; it subscribes to
# `/api/status/stream` and the process pushes a snapshot when the fingerprint
# in status_monitor.signature() changes. That is why there is no refresh
# interval in the browser: the countdown on a keep-alive is the client's own
# timer, and everything else arrives as an event.
# ---------------------------------------------------------------------------

class ModelUnload(BaseModel):
    model: str


async def _status_snapshot() -> dict:
    """The current snapshot, fetching once if the poller has not run yet.

    The poller normally has one before the first request arrives, so this is
    the startup-race path rather than the steady state — an MCP-only process
    with the GUI mounted still gets a real answer instead of None.

    Note the two steps: ``publish()`` answers *whether it changed*, not what
    the snapshot is, so assigning its return value here would hand every
    caller a bool. Read the stored snapshot back instead.
    """
    snapshot = status_monitor.last_snapshot()
    if snapshot is None:
        await status_monitor.publish(await mem.fetch_ollama_status())
        snapshot = status_monitor.last_snapshot()
    return snapshot


@router.get("/api/status", response_class=JSONResponse)
async def api_status(request: Request):
    _require_user(request)
    return await _status_snapshot()


@router.get("/api/status/stream")
async def api_status_stream(request: Request):
    _require_user(request)
    queue = status_monitor.subscribe()

    async def event_generator():
        try:
            # Send the current state immediately, so the widget is populated on
            # first paint rather than after the next poll. If the poller has
            # not run yet this also seeds the store.
            yield {"event": "server_status", "data": json.dumps(await _status_snapshot())}
            while True:
                if await request.is_disconnected():
                    break
                try:
                    snapshot = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield {"event": "server_status", "data": json.dumps(snapshot)}
                except asyncio.TimeoutError:
                    # Comment frame, not an event: a proxy in front of this
                    # closes an idle stream, and an idle stream is the normal
                    # case for a status widget that has nothing to report.
                    yield {"event": "ping", "data": "{}"}
                except Exception as e:
                    logging.getLogger("memory-vault").error(f"Error in status SSE generator: {e}")
                    await asyncio.sleep(1)
        finally:
            status_monitor.unsubscribe(queue)

    return EventSourceResponse(event_generator())


@router.post("/api/status/models/unload", response_class=JSONResponse)
async def api_unload_model(request: Request, body: ModelUnload):
    _require_admin(request)
    model = (body.model or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="A model name is required.")

    # Validate against the live snapshot instead of trusting the request. An
    # unload of a model Ollama has not loaded answers 200 and does nothing, so
    # a typo would otherwise be an operation that reports success and changes
    # nothing — the same class of silent no-op the client-list format bug was.
    snapshot = await _status_snapshot()
    known = [m["name"] for m in snapshot.get("models", [])]
    if model not in known:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown model '{model}'. Loaded models: {', '.join(known) or 'none'}",
        )

    try:
        await mem.unload_ollama_model(model)
    except RuntimeError as exc:
        raise _service_unavailable(exc)

    # Re-probe and broadcast rather than patching the snapshot in place: what
    # actually left VRAM is Ollama's answer, not our assumption about it.
    refreshed = await status_monitor.publish(await mem.fetch_ollama_status())
    return {"ok": True, "changed": refreshed, "status": status_monitor.last_snapshot()}
