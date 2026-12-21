"""Knowledge-graph routes: the graph view, neighbours, focus, connections and insights.

The ``api/graph*`` and ``api/insights`` endpoints live on ``router``.

This module must never import gui.py: the dependency direction is
gui -> routes_graph -> deps / auth / domain modules.
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

import memory as mem
from auth import _service_unavailable
from deps import _require_user

router = APIRouter()


@router.get("/api/insights", response_class=JSONResponse)
async def api_get_insights(request: Request):
    try:
        return mem.db_find_patterns(_require_user(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/graph", response_class=JSONResponse)
async def api_get_graph(request: Request, clientId: str = "", contextId: str = "", limit: int = 0,
                        unassigned: int = 0):
    """The whole knowledge graph, optionally scoped to one client or project.

    The scope travels as a query param because it is part of what the user is
    looking at, not a property of the response: the panel remembers the selected
    client and re-requests the same graph when the tab is reopened.
    """
    try:
        return mem.db_get_graph(
            _require_user(request),
            client_id=clientId,
            context_id=contextId,
            limit=limit,
            unassigned=bool(unassigned),
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/graph/neighbors/{fact_id}", response_class=JSONResponse)
async def api_get_neighbors(request: Request, fact_id: str, clientId: str = "", contextId: str = "",
                           unassigned: int = 0):
    """Neighbours of a fact, honouring the client's active scope.

    "Show all connected" runs under the same client/project selection as the
    graph itself; without the params it returned everything the fact touched,
    which is how unrelated nodes ended up in a scoped view.
    """
    try:
        return mem.db_get_neighborhood(
            fact_id, depth=1, rel_types=None, user_id=_require_user(request),
            client_id=clientId, context_id=contextId, unassigned=bool(unassigned),
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/graph/focus/{fact_id}", response_class=JSONResponse)
async def api_focus_graph(request: Request, fact_id: str, clientId: str = "", contextId: str = "",
                          unassigned: int = 0):
    try:
        user_id = _require_user(request)
        fact = mem.db_get_fact_by_id(fact_id, user_id)
        if not fact:
            raise HTTPException(status_code=404, detail="Fact not found")

        neighbors = mem.db_get_neighborhood(
            fact_id, depth=1, rel_types=None, user_id=user_id,
            client_id=clientId, context_id=contextId, unassigned=bool(unassigned),
        )

        # Group connections by relationship type
        connections_by_type = {}
        edges = []
        nodes = []

        # Add center node
        center = {
            "id": fact["id"],
            "name": fact.get("name", fact["text"][:50]),
            "text": fact["text"],
            "category": fact.get("category", "General")
        }

        # Track seen node IDs to avoid duplicates
        seen_nodes = {fact["id"]}

        for neighbor in neighbors:
            nid = neighbor["id"]
            if nid not in seen_nodes:
                seen_nodes.add(nid)
                nodes.append({
                    "id": neighbor["id"],
                    "name": neighbor.get("name", "")[:50] or neighbor.get("text", "")[:50],
                    "category": neighbor.get("category", "General")
                })

        return {
            "center": center,
            "nodes": nodes,
            "edges": edges,
            "neighbors": [{"id": n["id"], "name": n.get("name", "")[:50] or n.get("text", "")[:50], "category": n.get("category", "General")} for n in neighbors]
        }
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/graph/connections/{fact_id}", response_class=JSONResponse)
async def api_get_connections(request: Request, fact_id: str):
    try:
        return mem.db_get_connections_by_type(fact_id, _require_user(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
