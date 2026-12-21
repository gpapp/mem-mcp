"""Commitment, deliverable and decision routes.

The ``api/action-items*``, ``api/deliverables*`` and ``api/decisions*``
endpoints live on ``router``, together with the request models they validate
(``_ActionItemBody``, ``_DeliverableBody``, ``_DecisionBody``,
``_SupersedeBody``).

This module must never import gui.py: the dependency direction is
gui -> routes_registers -> deps / auth / domain modules.
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import memory as mem
from auth import _service_unavailable
from deps import _require_user

router = APIRouter()


@router.get("/api/action-items", response_class=JSONResponse)
async def api_list_action_items(request: Request, clientId: str = "", contextId: str = "",
                                status: str = "", dueBefore: str = "", sourceId: str = ""):
    """Commitments, filtered by engagement.

    ``clientId`` / ``contextId`` **filter** here, unlike search scope: the panel
    asks a closed question, so an item from another engagement is a wrong answer
    rather than a lower-ranked one. `dueBefore` and `status` narrow further;
    `sourceId` narrows to the items one record raised — the read half of the
    `RAISED_IN` edge, which is what lets the source show what it extracted.
    """
    user_id = _require_user(request)
    try:
        rows = mem.db_list_action_items(user_id, client_id=clientId or None,
                                        context_id=contextId or None,
                                        status=status or None,
                                        due_before=dueBefore or None,
                                        source_id=sourceId or None)
        return {"items": [mem.describe_action_item(r) for r in rows]}
    except RuntimeError as e:
        raise _service_unavailable(e)


class _ActionItemBody(BaseModel):
    text: str = ""
    owner: Optional[str] = None
    dueAt: Optional[str] = None
    clientId: Optional[str] = None
    contextId: Optional[str] = None
    status: Optional[str] = None


@router.post("/api/action-items", response_class=JSONResponse)
async def api_create_action_item(body: _ActionItemBody, request: Request):
    user_id = _require_user(request)
    if not (body.text or "").strip():
        raise HTTPException(status_code=400, detail="An action item needs text.")
    result = mem.db_create_action_item(user_id, body.text, owner=body.owner,
                                       due_at=body.dueAt, client_id=body.clientId,
                                       context_id=body.contextId,
                                       status=body.status or "open")
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or "Could not save.")
    await mem.publish_db_event(user_id, "actions_changed", {"action": "add"})
    return result["item"]


@router.post("/api/action-items/{item_id}", response_class=JSONResponse)
async def api_update_action_item(item_id: str, body: _ActionItemBody, request: Request):
    user_id = _require_user(request)
    result = mem.db_update_action_item(item_id, user_id, status=body.status,
                                       due_at=body.dueAt, owner=body.owner,
                                       text=(body.text or None))
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("reason") or "No such action item.")
    await mem.publish_db_event(user_id, "actions_changed", {"action": "update", "id": item_id})
    return result["item"]


@router.get("/api/deliverables", response_class=JSONResponse)
async def api_list_deliverables(request: Request, clientId: str = "", contextId: str = "",
                                status: str = "", kind: str = "", sourceId: str = ""):
    """Artifacts shipped for one engagement.

    ``clientId`` / ``contextId`` **filter**, like commitments and decisions and
    unlike search scope. Newest first, undated last.
    """
    user_id = _require_user(request)
    try:
        rows = mem.db_list_deliverables(user_id, client_id=clientId or None,
                                        context_id=contextId or None,
                                        status=status or None, kind=kind or None,
                                        source_id=sourceId or None)
        return {"items": [mem.describe_deliverable(r) for r in rows]}
    except RuntimeError as e:
        raise _service_unavailable(e)


class _DeliverableBody(BaseModel):
    name: str = ""
    kind: Optional[str] = None
    status: Optional[str] = None
    deliveredAt: Optional[str] = None
    clientId: Optional[str] = None
    contextId: Optional[str] = None


@router.post("/api/deliverables", response_class=JSONResponse)
async def api_create_deliverable(body: _DeliverableBody, request: Request):
    user_id = _require_user(request)
    if not (body.name or "").strip():
        raise HTTPException(status_code=400, detail="A deliverable needs a name.")
    try:
        result = mem.db_create_deliverable(user_id, body.name, kind=body.kind,
                                           status=body.status,
                                           delivered_at=body.deliveredAt,
                                           client_id=body.clientId,
                                           context_id=body.contextId)
    except RuntimeError as e:
        raise _service_unavailable(e)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or "Could not save.")
    await mem.publish_db_event(user_id, "deliverables_changed", {"action": "add"})
    return result["item"]


@router.post("/api/deliverables/{item_id}", response_class=JSONResponse)
async def api_update_deliverable(item_id: str, body: _DeliverableBody, request: Request):
    user_id = _require_user(request)
    try:
        result = mem.db_update_deliverable(item_id, user_id,
                                           name=(body.name or None),
                                           kind=body.kind, status=body.status,
                                           delivered_at=body.deliveredAt)
    except RuntimeError as e:
        raise _service_unavailable(e)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("reason") or "No such deliverable.")
    await mem.publish_db_event(user_id, "deliverables_changed",
                               {"action": "update", "id": item_id})
    return result["item"]


@router.get("/api/decisions", response_class=JSONResponse)
async def api_list_decisions(request: Request, clientId: str = "", contextId: str = "",
                             status: str = "", includeInactive: bool = True):
    """The decision log, filtered by engagement.

    ``clientId`` / ``contextId`` **filter**, like commitments and unlike search
    scope. Superseded decisions are returned by default: a log that hides them
    shows the current answer with no history, which is the state this exists to
    escape.
    """
    user_id = _require_user(request)
    try:
        rows = mem.db_list_decisions(user_id, client_id=clientId or None,
                                     context_id=contextId or None,
                                     status=status or None,
                                     include_inactive=includeInactive)
        return {"items": [mem.describe_decision(r) for r in rows]}
    except RuntimeError as e:
        raise _service_unavailable(e)


class _DecisionBody(BaseModel):
    text: str = ""
    decider: Optional[str] = None
    decidedAt: Optional[str] = None
    clientId: Optional[str] = None
    contextId: Optional[str] = None
    status: Optional[str] = None


@router.post("/api/decisions", response_class=JSONResponse)
async def api_create_decision(body: _DecisionBody, request: Request):
    user_id = _require_user(request)
    if not (body.text or "").strip():
        raise HTTPException(status_code=400, detail="A decision needs text.")
    result = mem.db_create_decision(user_id, body.text, decider=body.decider,
                                    decided_at=body.decidedAt,
                                    client_id=body.clientId,
                                    context_id=body.contextId,
                                    status=body.status or "active")
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or "Could not save.")
    await mem.publish_db_event(user_id, "decisions_changed", {"action": "add"})
    return result["item"]


@router.post("/api/decisions/{item_id}", response_class=JSONResponse)
async def api_update_decision(item_id: str, body: _DecisionBody, request: Request):
    user_id = _require_user(request)
    result = mem.db_update_decision(item_id, user_id, status=body.status,
                                    text=(body.text or None),
                                    decider=body.decider)
    if not result.get("ok"):
        raise HTTPException(status_code=404,
                            detail=result.get("reason") or "No such decision.")
    await mem.publish_db_event(user_id, "decisions_changed",
                               {"action": "update", "id": item_id})
    return result["item"]


class _SupersedeBody(BaseModel):
    supersededBy: str = ""


@router.post("/api/decisions/{item_id}/supersede", response_class=JSONResponse)
async def api_supersede_decision(item_id: str, body: _SupersedeBody, request: Request):
    """Say that one decision replaced another, explicitly.

    This is the only path that creates the link without a human writing the
    sentence, and it is still a human's click — nothing is inferred.
    """
    user_id = _require_user(request)
    result = mem.db_supersede_decision(item_id, body.supersededBy, user_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400,
                            detail=result.get("reason") or "Could not supersede.")
    await mem.publish_db_event(user_id, "decisions_changed",
                               {"action": "supersede", "id": item_id,
                                "supersededBy": body.supersededBy})
    return result
