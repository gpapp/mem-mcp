"""Backup and restore routes.

The ``api/backup/*`` endpoints -- savepoint listing, an on-demand backup,
a restore and the current job status -- live on ``router``.

This module must never import gui.py: the dependency direction is
gui -> routes_backup -> deps / auth / domain modules.
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from auth import _service_unavailable
from backup import list_savepoints, start_backup, start_restore, get_backup_status
from deps import _require_admin

router = APIRouter()


# ---------------------------------------------------------------------------
# Backup & restore
#
# Savepoints hold the whole vault, not one user: the Qdrant snapshot API only
# works per collection and the graph export is a full-store dump. The GUI
# session still gates who may trigger them, but a restore is vault-wide.
# ---------------------------------------------------------------------------
@router.get("/api/backup/savepoints", response_class=JSONResponse)
async def api_list_savepoints(request: Request):
    """List available savepoints, newest first, plus the schedule in effect."""
    _require_admin(request)
    from backup import backup_config, get_backup_status
    return {
        "savepoints": list_savepoints(),
        "config": backup_config(),
        "status": get_backup_status(_require_admin(request)),
    }


@router.post("/api/backup/run", response_class=JSONResponse)
async def api_run_backup(request: Request):
    """Create a savepoint now (409 if a maintenance job is already running)."""
    try:
        result = start_backup(_require_admin(request))
        if not result["started"]:
            detail = ("A reclassification, backup or restore is already running."
                      if result.get("conflict") == "maintenance"
                      else "A backup is already running.")
            raise HTTPException(status_code=409, detail=detail)
        return result["job"]
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/backup/restore/{savepoint_id}", response_class=JSONResponse)
async def api_run_restore(savepoint_id: str, request: Request):
    """Overwrite the vault with a savepoint. Destructive — confirm in the UI."""
    try:
        result = start_restore(_require_admin(request), savepoint_id)
        if not result["started"]:
            detail = ("A reclassification or backup is running — wait for it to finish."
                      if result.get("conflict") == "maintenance"
                      else "A restore is already running.")
            raise HTTPException(status_code=409, detail=detail)
        return result["job"]
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/backup/status", response_class=JSONResponse)
async def api_backup_status(request: Request):
    """Current (or last) backup/restore job status."""
    try:
        return get_backup_status(_require_admin(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
