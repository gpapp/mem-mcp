"""Client, context, roster, brief and timeline routes.

The ``api/clients*`` and ``api/contexts*`` endpoints live on ``router``,
together with the request models they validate, ``_roster_with_actions`` and
the owner gate ``_require_owner``. ``_conflict``, the logging 409 helper, is
here because these routes raise through it; gui.py imports it back for the
routes that have not moved yet.

This module must never import gui.py: the dependency direction is
gui -> routes_clients -> deps / auth / domain modules.
"""

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import brief_jobs
import memory as mem
from auth import _service_unavailable
from deps import _require_user

router = APIRouter()


def _conflict(exc: Exception) -> HTTPException:
    """Log a 409 that is about to be raised, and build the response.

    The same argument as _service_unavailable, one status code over. A 409 is
    a refusal rather than a failure, so this is not an error — but the reason
    is data-dependent and unrecoverable from the access log, which records
    only the status.

    INFO, not ERROR: these are the guard working as designed, and putting
    them in the error stream would bury the failures it is read alongside.
    """
    logging.getLogger("memory-vault").info(
        f"api 409: {type(exc).__name__}: {exc}"
    )
    return HTTPException(status_code=409, detail=str(exc))


@router.get("/api/clients", response_class=JSONResponse)
async def api_list_clients(request: Request):
    """List all clients with their contexts for the current user."""
    try:
        return mem.db_list_clients(_require_user(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class ClientUpdate(BaseModel):
    active: Optional[bool] = None
    name: Optional[str] = None
    crossClient: Optional[bool] = None


@router.put("/api/clients/{client_id}", response_class=JSONResponse)
async def api_update_client(client_id: str, request: Request, body: ClientUpdate):
    """Pin a client as active/inactive, rename it, and/or toggle crossClient flag."""
    try:
        user_id = _require_user(request)
        _require_owner(user_id, client_id)
        result = {"id": client_id}
        if body.active is not None:
            found = await mem.db_set_client_active(client_id, body.active, user_id)
            if not found:
                raise HTTPException(status_code=404, detail="Client not found or access denied.")
            result.update({"active": body.active, "pinned": True})
        if body.name is not None:
            try:
                renamed = await mem.db_rename_client(client_id, body.name, user_id)
            except ValueError as e:
                raise _conflict(e)
            if not renamed:
                raise HTTPException(status_code=404, detail="Client not found or access denied.")
            result["name"] = body.name.strip()
        if body.crossClient is not None:
            found = await mem.db_set_client_cross(client_id, body.crossClient, user_id)
            if not found:
                raise HTTPException(status_code=404, detail="Client not found or access denied.")
            result["crossClient"] = body.crossClient
        return result
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class ContextUpdate(BaseModel):
    name: Optional[str] = None
    active: Optional[bool] = None


@router.put("/api/contexts/{context_id}", response_class=JSONResponse)
async def api_update_context(context_id: str, request: Request, body: ContextUpdate):
    """Pin a project as active/inactive and/or rename it."""
    try:
        user_id = _require_user(request)
        _require_owner(user_id, context_id)
        result = {"id": context_id}
        if body.active is not None:
            found = await mem.db_set_context_active(context_id, body.active, user_id)
            if not found:
                raise HTTPException(status_code=404, detail="Project not found or access denied.")
            result.update({"active": body.active, "pinned": True})
        if body.name is not None:
            try:
                renamed = await mem.db_rename_context(context_id, body.name, user_id)
            except ValueError as e:
                raise _conflict(e)
            if not renamed:
                raise HTTPException(status_code=404, detail="Project not found or access denied.")
            result["name"] = body.name.strip()
        return result
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class ClientCreate(BaseModel):
    name: str


@router.post("/api/clients", response_class=JSONResponse, status_code=201)
async def api_create_client(request: Request, body: ClientCreate):
    """Manually create a client (normally they arise from transcriptions)."""
    try:
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Client name must not be empty.")
        client_id = await mem.db_create_client(name, _require_user(request))
        return {"id": client_id, "name": name}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class ContextCreate(BaseModel):
    name: str
    clientId: str


@router.post("/api/contexts", response_class=JSONResponse, status_code=201)
async def api_create_context(request: Request, body: ContextCreate):
    """Manually create a project under a client."""
    try:
        user_id = _require_user(request)
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Project name must not be empty.")
        if not any(c["id"] == body.clientId for c in mem.db_list_clients(user_id)):
            raise HTTPException(status_code=404, detail="Client not found or access denied.")
        context_id = await mem.db_create_context(name, body.clientId, user_id)
        return {"id": context_id, "name": name, "clientId": body.clientId}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/clients/{client_id}/items", response_class=JSONResponse)
async def api_client_items(client_id: str, request: Request):
    """Facts + diary entries linked to a client."""
    try:
        items = mem.db_client_items(client_id, _require_user(request))
        if items is None:
            raise HTTPException(status_code=404, detail="Client not found or access denied.")
        return {"id": client_id, **items}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/clients/{client_id}/brief", response_class=JSONResponse)
async def api_client_brief(request: Request, client_id: str,
                           contextId: str = ""):
    """The brief's state for one engagement: this route never starts work.

    200 is a fresh cached result, 202 is the job already running for this
    scope (live phases arrive over SSE, not by polling this), and 404 means
    there is nothing yet -- POST is what builds one. `contextId` narrows to
    one project.
    """
    try:
        kind, payload = await brief_jobs.brief_resync(
            client_id, _require_user(request), context_id=contextId or None)
        if kind == "job":
            return JSONResponse(payload, status_code=202)
        if kind == "none":
            raise HTTPException(status_code=404,
                                detail="No brief yet for this scope.")
        return payload
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/clients/{client_id}/brief", response_class=JSONResponse)
async def api_client_brief_start(request: Request, client_id: str,
                                 contextId: str = "", refresh: int = 0):
    """Start the brief for one engagement, or join the running one.

    200 carries a fresh cached result (no job was started); 202 carries the
    job payload, whose phases arrive over SSE. `refresh=1` skips the cache
    read but still joins a running job.
    """
    try:
        kind, payload = await brief_jobs.start_brief_job(
            client_id, _require_user(request),
            context_id=contextId or None, refresh=bool(refresh))
        if kind == "job":
            return JSONResponse(payload, status_code=202)
        return payload
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/contexts/{context_id}/brief", response_class=JSONResponse)
async def api_context_brief(request: Request, context_id: str,
                            clientId: str = ""):
    """The same state read for one project.

    A project id is not enough to build a brief -- "Where this stands" names
    the client, and a project can be reached from the graph where only its own
    id is known -- so the client id travels with the request when the caller
    has it.
    """
    try:
        user = _require_user(request)
        client_id = clientId
        if not client_id:
            for client in mem.db_list_clients(user) or ():
                if any(c.get("id") == context_id for c in client.get("contexts") or ()):
                    client_id = client.get("id")
                    break
        if not client_id:
            raise HTTPException(status_code=404, detail="Project not found.")
        kind, payload = await brief_jobs.brief_resync(
            client_id, user, context_id=context_id)
        if kind == "job":
            return JSONResponse(payload, status_code=202)
        if kind == "none":
            raise HTTPException(status_code=404,
                                detail="No brief yet for this scope.")
        return payload
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/contexts/{context_id}/brief", response_class=JSONResponse)
async def api_context_brief_start(request: Request, context_id: str,
                                  clientId: str = "", refresh: int = 0):
    """Start the brief for one project, or join the running one.

    The parent client is resolved the same way as on the GET twin: the brief
    needs the client's name even when only the project id is known.
    """
    try:
        user = _require_user(request)
        client_id = clientId
        if not client_id:
            for client in mem.db_list_clients(user) or ():
                if any(c.get("id") == context_id for c in client.get("contexts") or ()):
                    client_id = client.get("id")
                    break
        if not client_id:
            raise HTTPException(status_code=404, detail="Project not found.")
        kind, payload = await brief_jobs.start_brief_job(
            client_id, user, context_id=context_id, refresh=bool(refresh))
        if kind == "job":
            return JSONResponse(payload, status_code=202)
        return payload
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


def _roster_with_actions(user, client_id, context_id=""):
    """Read the roster, then fold the open-commitment counts into it.

    Two reads with two independent failure modes, done in that order on
    purpose: the graph gives names and last-seen dates, the action register
    gives who owes what, and a roster that renders without the counts is still
    worth reading. Folding them the other way round would lose the roster when
    only the register is unavailable.
    """
    roster = mem.db_stakeholder_roster(user, client_id=client_id,
                                       context_id=context_id or None)
    try:
        actions = mem.db_list_action_items(user, client_id=client_id,
                                           context_id=context_id or None,
                                           status="open")
    except Exception as exc:                              # noqa: BLE001
        logger.warning("roster: open commitments unavailable: %s", exc)
        actions = []
    return mem.attach_open_actions(roster, actions)


@router.get("/api/clients/{client_id}/roster", response_class=JSONResponse)
async def api_client_roster(request: Request, client_id: str, contextId: str = ""):
    """Who is on this engagement, and when each of them was last in the room.

    "Last seen" is read off the newest `MENTIONS` edge from a diary entry, which
    the people extractor already writes on every save — there is no roster table
    and no migration, and a person nobody has written about simply has no date.
    """
    try:
        return _roster_with_actions(_require_user(request), client_id, contextId)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/contexts/{context_id}/roster", response_class=JSONResponse)
async def api_context_roster(request: Request, context_id: str, clientId: str = ""):
    """The same roster for one project.

    The parent client is resolved when the caller does not send it, for the same
    reason the brief route does: a project can be reached from the graph where
    only its own id is known, and the action register is keyed by engagement.
    """
    try:
        user = _require_user(request)
        client_id = clientId
        if not client_id:
            for client in mem.db_list_clients(user) or ():
                if any(c.get("id") == context_id for c in client.get("contexts") or ()):
                    client_id = client.get("id")
                    break
        if not client_id:
            raise HTTPException(status_code=404, detail="Project not found.")
        return _roster_with_actions(user, client_id, context_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/clients/{client_id}/timeline", response_class=JSONResponse)
async def api_client_timeline(request: Request, client_id: str, limit: int = 200):
    """Where this engagement got to: one date-ordered narrative.

    Four streams merged rather than four lists side by side. A reader asking
    "where did this get to?" wants one story — the meetings, the decisions taken
    in them, what closed, and what was learned — and four panels make them
    reconstruct the chronology themselves.

    Scope is resolved through the `FOR_CLIENT` edges inside the manager, never
    from a `clientId` property: that key is a Qdrant payload key and no record
    node carries it, so a property read answers `None` for everything.
    """
    try:
        return mem.db_engagement_timeline(_require_user(request), client_id=client_id,
                                          limit=limit)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/contexts/{context_id}/timeline", response_class=JSONResponse)
async def api_context_timeline(request: Request, context_id: str, limit: int = 200):
    """The same narrative for one project.

    A project is a narrower question than its client and answers a different
    one — "where did the migration work get to" rather than "where does the
    account stand" — so it is its own read rather than a filter on the parent.
    """
    try:
        return mem.db_engagement_timeline(_require_user(request), context_id=context_id,
                                          limit=limit)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/clients/{client_id}/decisions", response_class=JSONResponse)
async def api_client_decisions(client_id: str, request: Request,
                               includeInactive: bool = True):
    """One engagement's decision log, newest first."""
    user_id = _require_user(request)
    try:
        rows = mem.db_list_decisions(user_id, client_id=client_id,
                                     include_inactive=includeInactive)
        return {"clientId": client_id,
                "items": [mem.describe_decision(r) for r in rows]}
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/contexts/{context_id}/items", response_class=JSONResponse)
async def api_context_items(context_id: str, request: Request):
    """Facts + diary entries linked to a project."""
    try:
        items = mem.db_context_items(context_id, _require_user(request))
        if items is None:
            raise HTTPException(status_code=404, detail="Project not found or access denied.")
        return {"id": context_id, **items}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.delete("/api/clients/{client_id}", response_class=JSONResponse)
async def api_delete_client(client_id: str, request: Request):
    """Delete a client with all its projects. Facts/diary entries keep existing (unlinked)."""
    try:
        user_id = _require_user(request)
        _require_owner(user_id, client_id)
        deleted = await mem.db_delete_client(client_id, user_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Client not found or access denied.")
        return {"id": client_id, "deleted": True}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.delete("/api/contexts/{context_id}", response_class=JSONResponse)
async def api_delete_context(context_id: str, request: Request):
    """Delete a project. Linked facts/diary entries keep existing (unlinked)."""
    try:
        user_id = _require_user(request)
        _require_owner(user_id, context_id)
        deleted = await mem.db_delete_context(context_id, user_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Project not found or access denied.")
        return {"id": context_id, "deleted": True}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


def _require_owner(user_id: str, target_id: str) -> str:
    """Owner-only gate: target must be owned by user_id, else 404.

    A non-owner gets the same answer as an unknown target, so the endpoint
    cannot be walked to learn which ids exist (or who owns them).
    """
    owner = mem.db_owner_of_target(target_id)
    if owner != user_id:
        raise HTTPException(status_code=404, detail="No such target")
    return owner
