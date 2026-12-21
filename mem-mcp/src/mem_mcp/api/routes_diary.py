"""Diary routes: entries, mentions, people candidates, scope and search.

The ``api/diary*`` endpoints and the request models they validate live on
``router``. ``ScopeUpdate`` is shared with the memory scope route, so it is
imported from routes_memories rather than duplicated.

This module must never import gui.py: the dependency direction is
gui -> routes_diary -> deps / auth / domain modules.
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import memory as mem
from auth import _service_unavailable
from deps import _require_user
from migrate_client_context import reclassify_single_diary
from routes_memories import ScopeUpdate

router = APIRouter()


@router.get("/api/diary/search", response_class=JSONResponse)
async def api_search_diary(request: Request, q: str = "", limit: int = 10, top_p: float = 0.4):
    """Search diary entries using vector similarity. Falls back to listing all if q is empty."""
    user_id = _require_user(request)
    try:
        if not q.strip():
            return await mem.db_list_diary(user_id)
        return await mem.db_search_diary(q.strip(), user_id, limit=limit, top_p=top_p)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/diary/{entry_id}", response_class=JSONResponse)
async def api_get_diary_entry(entry_id: str, request: Request):
    """Fetch a single diary entry by ID."""
    user_id = _require_user(request)
    # Reuse db_list_diary to ensure the structure (mentions, dates) is consistent.
    all_e = mem.db_list_diary(user_id)
    e = next((x for x in all_e if x["id"] == entry_id), None)
    if not e:
        raise HTTPException(status_code=404, detail="Diary entry not found or access denied.")
    return e


@router.post("/api/diary/{entry_id}/reclassify", response_class=JSONResponse)
async def api_reclassify_diary_entry(entry_id: str, request: Request):
    """Re-run the Ollama scope classifier on a single diary entry and return the updated entry."""
    user_id = _require_user(request)
    try:
        await reclassify_single_diary(entry_id, user_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
    # Re-fetch and emit SSE so other tabs update.
    all_e = mem.db_list_diary(user_id)
    e = next((x for x in all_e if x["id"] == entry_id), None)
    if not e:
        raise HTTPException(status_code=404, detail="Diary entry not found after reclassification.")
    await mem.publish_db_event(user_id, "diary_changed", {"action": "update", "id": entry_id,
                                                          "date": e.get("date")})
    return e


@router.get("/api/diary/{entry_id}/extract-people", response_class=JSONResponse)
async def api_extract_people_candidates(entry_id: str, request: Request):
    """Extract person names from a diary entry and return matching People facts as candidates.

    Returns [{id, name, text, score, already_linked}] — does NOT create any links.
    """
    user_id = _require_user(request)
    all_e = mem.db_list_diary(user_id)
    e = next((x for x in all_e if x["id"] == entry_id), None)
    if not e:
        raise HTTPException(status_code=404, detail="Diary entry not found.")
    candidates = await mem.find_people_candidates(entry_id, e.get("content", ""), user_id)
    return {"candidates": candidates}


class PeopleLinkRequest(BaseModel):
    fact_ids: list


@router.post("/api/diary/{entry_id}/extract-people", response_class=JSONResponse)
async def api_extract_people_diary(entry_id: str, body: PeopleLinkRequest, request: Request):
    """Link the given fact IDs to a diary entry via MENTIONS (add-only). Returns the updated entry."""
    user_id = _require_user(request)
    if not body.fact_ids:
        raise HTTPException(status_code=400, detail="fact_ids must not be empty.")
    all_e = mem.db_list_diary(user_id)
    e = next((x for x in all_e if x["id"] == entry_id), None)
    if not e:
        raise HTTPException(status_code=404, detail="Diary entry not found.")
    created = await mem._auto_link_people(entry_id, e.get("content", ""), user_id,
                                          fact_ids=body.fact_ids)
    # Re-fetch so the response includes updated mentions
    all_e = mem.db_list_diary(user_id)
    e = next((x for x in all_e if x["id"] == entry_id), None)
    if not e:
        raise HTTPException(status_code=404, detail="Diary entry not found after linking.")
    await mem.publish_db_event(user_id, "diary_changed", {"action": "update", "id": entry_id,
                                                          "date": e.get("date")})
    return {**e, "_linked": created}


@router.delete("/api/diary/{entry_id}", response_class=JSONResponse)
async def api_delete_diary_entry(entry_id: str, request: Request):
    """Delete a single diary entry by ID."""
    try:
        deleted = await mem.db_delete_diary(entry_id, _require_user(request))
        if not deleted:
            raise HTTPException(status_code=404, detail="Diary entry not found or access denied.")
        return {"deleted": entry_id}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class DiaryCreate(BaseModel):
    content: str
    name: str
    id: Optional[str] = None
    timestamp: str
    linked_facts: Optional[list[str]] = None
    metadata: Optional[dict] = None
    client: Optional[str] = None
    context: Optional[str] = None

class DiaryLink(BaseModel):
    factId: str


@router.put("/api/diary/{entry_id}", response_class=JSONResponse)
async def api_update_diary_entry(entry_id: str, request: Request, body: DiaryCreate):
    """Update a diary entry's content, name, timestamp and (if given) its scope."""
    try:
        user_id = _require_user(request)
        # Same resolution as POST /api/diary. A scope that arrives on the edit
        # form used to be dropped on the floor: the field existed on the body
        # and nothing read it, so editing an entry silently unlinked it from
        # the client it was filed under.
        client_id = None
        context_id = None
        if body.client:
            c = mem.db_resolve_client(body.client, user_id)
            client_id = c["id"] if c else await mem.db_create_client(body.client, user_id)
        if body.context and client_id:
            cx = mem.db_resolve_context(body.context, client_id, user_id)
            context_id = cx["id"] if cx else await mem.db_create_context(body.context, client_id, user_id)
        ok = await mem.db_update_diary(entry_id, user_id, content=body.content, name=body.name, timestamp=body.timestamp, linked_facts=body.linked_facts, metadata=body.metadata, client_id=client_id, context_id=context_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Diary entry not found or access denied.")
        return {"id": entry_id, "content": body.content, "name": body.name, "timestamp": body.timestamp, "metadata": body.metadata}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/diary/{entry_id}/link", response_class=JSONResponse, status_code=201)
async def api_link_diary_mention(entry_id: str, request: Request, body: DiaryLink):
    """Link a diary entry to a fact via MENTIONS."""
    try:
        await mem.db_link_diary_mention(entry_id, body.factId, _require_user(request))
        return {"status": "linked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.delete("/api/diary/{entry_id}/link/{fact_id}", response_class=JSONResponse)
async def api_unlink_diary_mention(entry_id: str, fact_id: str, request: Request):
    """Remove a MENTIONS link from a diary entry to a fact."""
    try:
        await mem.db_unlink_diary_mention(entry_id, fact_id, _require_user(request))
        return {"status": "unlinked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class DiaryRelevant(BaseModel):
    clientId: str


@router.post("/api/diary/{entry_id}/relevant", response_class=JSONResponse, status_code=201)
async def api_add_diary_relevant(entry_id: str, request: Request, body: DiaryRelevant):
    """Add a RELEVANT_TO link from a diary entry to a client."""
    try:
        await mem.db_add_diary_relevant(entry_id, body.clientId, _require_user(request))
        return {"status": "linked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.delete("/api/diary/{entry_id}/relevant/{client_id}", response_class=JSONResponse)
async def api_remove_diary_relevant(entry_id: str, client_id: str, request: Request):
    """Remove a RELEVANT_TO link from a diary entry to a client."""
    try:
        await mem.db_remove_diary_relevant(entry_id, client_id, _require_user(request))
        return {"status": "unlinked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.put("/api/diary/{entry_id}/scope", response_class=JSONResponse)
async def api_set_diary_scope(entry_id: str, request: Request, body: ScopeUpdate):
    """Replace a diary entry's client/project assignment (null clears that side)."""
    try:
        try:
            scope = await mem.db_set_diary_scope(entry_id, body.clientId, body.contextId, _require_user(request))
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        if scope is None:
            raise HTTPException(status_code=404, detail="Diary entry not found or access denied.")
        return {"id": entry_id, **scope}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/diary", response_class=JSONResponse)
async def api_list_diary(request: Request):
    try:
        return mem.db_list_diary(_require_user(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/diary", response_class=JSONResponse, status_code=201)
async def api_save_diary(request: Request, body: DiaryCreate):
    try:
        user_id = _require_user(request)

        # If the entry exists (id provided) but the timestamp was changed,
        # we must delete the old entry because the ID is derived from the timestamp.
        if body.id:
            new_id = mem._diary_id(user_id, body.timestamp)
            if body.id != new_id:
                await mem.db_delete_diary(body.id, user_id)

        client_id = None
        context_id = None
        if body.client:
            c = mem.db_resolve_client(body.client, user_id)
            client_id = c["id"] if c else await mem.db_create_client(body.client, user_id)
        if body.context and client_id:
            cx = mem.db_resolve_context(body.context, client_id, user_id)
            context_id = cx["id"] if cx else await mem.db_create_context(body.context, client_id, user_id)

        entry_ts = await mem.db_save_diary(body.content, user_id, body.timestamp, body.name, linked_facts=body.linked_facts, metadata=body.metadata, client_id=client_id, context_id=context_id)
        return {"timestamp": entry_ts, "content": body.content, "name": body.name, "metadata": body.metadata}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
