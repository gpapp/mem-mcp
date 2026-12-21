"""Live notes REST surface.

The ``api/live/*`` REST endpoints -- transcriptions, segments, corrections
and ASR languages -- live on ``router``, together with their request models
and the helpers they share.

This module must never import gui.py: the dependency direction is
gui -> routes_live -> deps / auth / domain modules.
"""

import asyncio
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import memory as mem
import sessions as vault_sessions
from auth import _service_unavailable
from deps import _require_user
from live_notes import LIVE_LANGUAGE_FALLBACK
from routes_clients import _conflict

router = APIRouter()


# ---------------------------------------------------------------------------
# Live notes — REST surface
#
# Everything here is scoped to the caller's own userId and a foreign id answers
# 404, not 403: a transcription that belongs to somebody else must not be
# distinguishable from one that does not exist. The WebSocket below is the only
# path that handles audio; these routes only create sessions, edit what the
# proxy already stored, and start the note jobs.
# ---------------------------------------------------------------------------

class LiveTranscriptionCreate(BaseModel):
    name: Optional[str] = None
    clientId: Optional[str] = None
    contextId: Optional[str] = None
    language: Optional[str] = "auto"
    noteTemplate: Optional[str] = None


class LiveTranscriptionUpdate(BaseModel):
    name: Optional[str] = None
    clientId: Optional[str] = None
    contextId: Optional[str] = None
    language: Optional[str] = None
    noteTemplate: Optional[str] = None


class LiveReprocessRequest(BaseModel):
    mode: str = "unconsumed"
    force: bool = False


class LiveSegmentUpdate(BaseModel):
    text: Optional[str] = None
    speaker: Optional[str] = None


def _live_owner_token(target) -> str:
    """Opaque per-browser-session token used for live recording ownership.

    Uses the server-side session id (the browser's HttpOnly cookie), so two
    different browsers signed in to the same account get different tokens.
    Scripted Basic/Bearer clients have no session id and share the empty token.
    """
    scope = getattr(target, "scope", None)
    session = scope.get("session") if isinstance(scope, dict) else None
    if session is None:
        session = getattr(target, "session", None)
    sid = getattr(session, "session_id", None) or ""
    return str(sid)


def _live_stream_info(user_id: str) -> Optional[dict]:
    gate = getattr(mem, "LIVE_GATE", None)
    getter = getattr(gate, "live_stream_info", None)
    if not callable(getter):
        return None
    try:
        return getter(user_id)
    except Exception:
        return None


def _decorate_live_control(record: Optional[dict], user_id: str,
                           owner: str) -> Optional[dict]:
    if not record:
        return record
    out = dict(record)
    info = _live_stream_info(user_id)
    active = bool(info and info.get("transcriptionId") == out.get("id"))
    out["liveActive"] = active
    out["controlledElsewhere"] = bool(
        active and info.get("owner") != owner)
    return out


def _live_control_conflict(user_id: str, transcription_id: str,
                           owner: str) -> Optional[dict]:
    info = _live_stream_info(user_id)
    if (info and info.get("transcriptionId") == transcription_id
            and info.get("owner") != owner):
        return info
    return None


def _live_detail(transcription_id: str, user_id: str) -> Optional[dict]:
    """One transcription with its transcript, note and job state."""
    record = mem.repair_stale_recording_status(
        mem.db_get_transcription(transcription_id, user_id), user_id)
    if not record:
        return None
    note = mem.db_get_note_for_transcription(transcription_id, user_id)
    if note:
        note["references"] = mem.db_get_note_references(note["id"], user_id)
    transcript_row = mem.db_get_transcript(transcription_id, user_id) or {}
    transcript = {
        "text": transcript_row.get("text") or "",
        "revision": int(transcript_row.get("revision") or 0),
        "updatedAt": transcript_row.get("updatedAt"),
        "throughSeq": int(transcript_row.get("throughSeq") or 0),
    }
    return {
        "transcription": record,
        "segments": mem.db_list_segments(transcription_id, user_id),
        "note": note,
        "job": mem.note_job_status(transcription_id, user_id),
        "transcript": transcript,
        "transcriptJob": mem.transcript_job_status(transcription_id, user_id),
        "backgroundSummarize": bool(getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False)),
    }


@router.get("/api/live/transcriptions", response_class=JSONResponse)
async def api_list_live_transcriptions(request: Request):
    user_id = _require_user(request)
    owner = _live_owner_token(request)
    rows = mem.repair_stale_recording_status(
        mem.db_list_transcriptions(user_id), user_id)
    return {
        "transcriptions": [
            _decorate_live_control(row, user_id, owner) for row in rows],
        "recording": mem.LIVE_GATE.is_recording(user_id),
        "backgroundSummarize": bool(getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False)),
    }


class CorrectionCreate(BaseModel):
    clientId: str
    wrong: str
    right: str


class CorrectionUpdate(BaseModel):
    wrong: Optional[str] = None
    right: Optional[str] = None


class CorrectionClient(BaseModel):
    clientId: str


# -- ASR mishear corrections -------------------------------------------------
# Scoped per client, because "1dp" means OneDP on one engagement and nothing at
# all on the next, so a global dictionary would rewrite somebody else's text.
# The CRUD routes are the dictionary; `preview` and `apply` are the retroactive
# sweep over text that is already stored, which is a bulk rewrite across two
# stores and therefore takes the per-user maintenance lock.

@router.get("/api/live/corrections", response_class=JSONResponse)
async def api_list_corrections(request: Request, clientId: str = ""):
    user_id = _require_user(request)
    try:
        rules = await asyncio.to_thread(mem.db_list_corrections, user_id, clientId)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"corrections": rules}


@router.post("/api/live/corrections", response_class=JSONResponse)
async def api_create_correction(request: Request, body: CorrectionCreate):
    user_id = _require_user(request)
    try:
        rule = await asyncio.to_thread(
            mem.db_create_correction, user_id, body.clientId, body.wrong, body.right)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return JSONResponse(status_code=201, content={"correction": rule})


@router.post("/api/live/corrections/preview", response_class=JSONResponse)
async def api_preview_corrections(request: Request, body: CorrectionClient):
    """The dry run. Writes nothing, so it needs no lock."""
    user_id = _require_user(request)
    try:
        report = await asyncio.to_thread(
            mem.db_preview_corrections, user_id, body.clientId)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise _service_unavailable(exc)
    return report


@router.post("/api/live/corrections/apply", response_class=JSONResponse)
async def api_apply_corrections(request: Request, body: CorrectionClient):
    user_id = _require_user(request)
    if not mem.claim_maintenance(user_id, "corrections"):
        raise HTTPException(
            status_code=409,
            detail="Another maintenance operation is running — wait for it to finish.",
        )
    try:
        busy = await asyncio.to_thread(
            mem.transcript_jobs_active_for_client, user_id, body.clientId)
        if busy:
            raise _conflict(RuntimeError(
                "A transcript reconstruction is running for this client. "
                "Wait for it to finish before applying corrections."))
        note_busy = getattr(mem, "live_work_busy_for_client", None)
        if callable(note_busy):
            note_message = await asyncio.to_thread(
                note_busy, user_id, body.clientId)
            if note_message:
                raise _conflict(RuntimeError(note_message))
        result = await mem.db_apply_corrections_to_client(user_id, body.clientId)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise _service_unavailable(exc)
    finally:
        mem.release_maintenance(user_id)
    return result


@router.patch("/api/live/corrections/{correction_id}", response_class=JSONResponse)
async def api_update_correction(request: Request, correction_id: str,
                                body: CorrectionUpdate):
    user_id = _require_user(request)
    try:
        rule = await asyncio.to_thread(
            mem.db_update_correction, correction_id, user_id, body.wrong, body.right)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if rule is None:
        raise HTTPException(status_code=404, detail="Correction not found.")
    return {"correction": rule}


@router.delete("/api/live/corrections/{correction_id}", response_class=JSONResponse)
async def api_delete_correction(request: Request, correction_id: str):
    user_id = _require_user(request)
    deleted = await asyncio.to_thread(
        mem.db_delete_correction, correction_id, user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Correction not found.")
    return {"deleted": True}


@router.post("/api/live/transcriptions", response_class=JSONResponse)
async def api_create_live_transcription(request: Request,
                                        body: LiveTranscriptionCreate):
    user_id = _require_user(request)
    try:
        record = await asyncio.to_thread(
            mem.db_create_transcription, user_id, body.name, body.language,
            body.clientId, body.contextId, getattr(body, "noteTemplate", None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    record = _decorate_live_control(
        record, user_id, _live_owner_token(request))
    await mem.publish_db_event(user_id, "live_transcriptions_changed", {
        "action": "create", "transcriptionId": record["id"],
    })
    return JSONResponse(status_code=201, content={"transcription": record})


@router.get("/api/live/transcriptions/{transcription_id}",
             response_class=JSONResponse)
async def api_get_live_transcription(request: Request, transcription_id: str):
    user_id = _require_user(request)
    detail = await asyncio.to_thread(_live_detail, transcription_id, user_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    detail["transcription"] = _decorate_live_control(
        detail["transcription"], user_id, _live_owner_token(request))
    return detail


@router.patch("/api/live/transcriptions/{transcription_id}",
               response_class=JSONResponse)
async def api_update_live_transcription(request: Request,
                                        transcription_id: str,
                                        body: LiveTranscriptionUpdate):
    user_id = _require_user(request)
    owner = _live_owner_token(request)
    if _live_control_conflict(user_id, transcription_id, owner):
        raise HTTPException(
            status_code=409,
            detail="This recording is active in another browser. Control it there.")
    fields = getattr(body, "model_dump", body.dict)(exclude_unset=True)
    record = await asyncio.to_thread(
        mem.db_get_transcription, transcription_id, user_id)
    if not record:
        raise HTTPException(status_code=404, detail="Transcription not found.")

    if "name" in fields:
        name = (fields.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400,
                                detail="A transcription name cannot be empty.")
        await asyncio.to_thread(
            mem.db_update_transcription, transcription_id, user_id, name,
            None, None,
        )
    if "language" in fields:
        language = (fields.get("language") or "").strip()
        if not language:
            raise HTTPException(status_code=400,
                                detail="A language is required.")
        await asyncio.to_thread(
            mem.db_update_transcription, transcription_id, user_id, None,
            language, None,
        )
    if "noteTemplate" in fields:
        raw = fields.get("noteTemplate")
        template_id = (raw or "").strip() or None
        try:
            updated = await asyncio.to_thread(
                mem.db_set_transcription_note_template,
                transcription_id, user_id, template_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not updated:
            raise HTTPException(status_code=404, detail="Transcription not found.")

    if "clientId" in fields or "contextId" in fields:
        # A running job is reading the current scope to choose candidates and
        # may be about to commit. Changing it underneath mid-flight would let
        # the note cite the previous client's facts.
        job = await asyncio.to_thread(
            mem.note_job_status, transcription_id, user_id)
        if job and job.get("status") in ("queued", "running"):
            raise HTTPException(
                status_code=409,
                detail="A note update is running. Wait for it to finish before changing the scope.",
            )
        client_id = (fields["clientId"] if "clientId" in fields
                     else record.get("clientId"))
        if "contextId" in fields:
            context_id = fields["contextId"]
        elif "clientId" in fields:
            # Changing the client invalidates the old project: it belongs to
            # the client being replaced. A caller that wants to keep one on
            # the same client sends both fields.
            context_id = None
        else:
            context_id = record.get("contextId")
        if not client_id:
            context_id = None
        try:
            # db_set_transcription_scope is sync and may resolve names against
            # the graph; keep it off the event loop so a slow Neo4j read does
            # not delay audio writes on this worker.
            scope = await asyncio.to_thread(
                mem.db_set_transcription_scope,
                transcription_id, user_id, client_id or None,
                context_id or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if scope is None:
            raise HTTPException(status_code=404,
                                detail="Transcription not found.")
        note = await asyncio.to_thread(
            mem.db_get_note_for_transcription, transcription_id, user_id)
        if note:
            # The running note is a normal Fact and carries the session's
            # scope. Re-scoping only the transcription would leave the note
            # searchable under the previous client.
            try:
                await mem.db_set_fact_scope(
                    note["id"], scope.get("clientId"), scope.get("contextId"),
                    user_id,
                )
            except (ValueError, PermissionError) as exc:
                raise HTTPException(status_code=409, detail=str(exc))

    detail = await asyncio.to_thread(_live_detail, transcription_id, user_id)
    if detail is not None:
        detail["transcription"] = _decorate_live_control(
            detail["transcription"], user_id, owner)
    await mem.publish_db_event(user_id, "live_transcriptions_changed", {
        "action": "update", "transcriptionId": transcription_id,
    })
    return detail


@router.delete("/api/live/transcriptions/{transcription_id}",
                response_class=JSONResponse)
async def api_delete_live_transcription(request: Request,
                                        transcription_id: str,
                                        delete_note: bool = False):
    user_id = _require_user(request)
    owner = _live_owner_token(request)
    if mem.LIVE_GATE.is_recording(user_id):
        raise HTTPException(
            status_code=409,
            detail="Stop the recording before deleting a transcription.",
        )
    stream = _live_stream_info(user_id)
    if stream and stream.get("transcriptionId") == transcription_id:
        if stream.get("owner") != owner:
            raise HTTPException(
                status_code=409,
                detail="This recording is active in another browser. Control it there.")
        raise HTTPException(
            status_code=409,
            detail="Stop the recording before deleting a transcription.",
        )
    if mem.transcript_job_active(transcription_id, user_id):
        raise HTTPException(
            status_code=409,
            detail="A transcript reconstruction is running. Wait for it to finish before deleting the recording.",
        )
    job = await asyncio.to_thread(
        mem.note_job_status, transcription_id, user_id)
    if job and job.get("status") in ("queued", "running"):
        raise HTTPException(
            status_code=409,
            detail="A note update is running. Wait for it to finish before deleting the recording.",
        )
    try:
        result = await mem.db_delete_transcription(
            transcription_id, user_id, delete_note=delete_note)
    except RuntimeError as exc:
        raise _service_unavailable(exc)
    if result is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    await mem.publish_db_event(user_id, "live_transcriptions_changed", {
        "action": "delete", "transcriptionId": transcription_id,
    })
    return result


@router.patch("/api/live/transcriptions/{transcription_id}/segments/{segment_id}",
               response_class=JSONResponse)
async def api_update_live_segment(request: Request, transcription_id: str,
                                  segment_id: str, body: LiveSegmentUpdate):
    user_id = _require_user(request)
    if _live_control_conflict(user_id, transcription_id,
                              _live_owner_token(request)):
        raise HTTPException(
            status_code=409,
            detail="This recording is active in another browser. Control it there.")

    def _mutate():
        busy = getattr(mem, "transcription_mutation_busy", None)
        if callable(busy):
            message = busy(transcription_id, user_id)
            if message:
                raise RuntimeError(message)
        elif mem.transcript_job_active(transcription_id, user_id):
            raise RuntimeError(
                "A transcript reconstruction is running. "
                "Wait for it to finish before editing segments.")
        segment = mem.db_update_segment(
            transcription_id, segment_id, user_id, body.text, body.speaker)
        if segment is None:
            return None, None
        invalidation = mem.db_invalidate_transcript_segments(
            transcription_id, user_id, [segment_id])
        return segment, invalidation

    try:
        segment, invalidation = await asyncio.to_thread(_mutate)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise _conflict(exc)
    if segment is None:
        raise HTTPException(status_code=404, detail="Segment not found.")
    dirty = bool(invalidation and (
        invalidation.get("dirtySegmentIds")
        or invalidation.get("removedBlockIds")))
    if dirty:
        record = await asyncio.to_thread(
            mem.db_get_transcription, transcription_id, user_id)
        # The gate, not the row's status, decides whether work may run: an
        # idle or stopped transcription has just as much dirty speech as a
        # paused one, and leaving it pending meant an edit did nothing until
        # the next pause.
        if record and not mem.LIVE_GATE.is_recording(user_id):
            mem.schedule_note_pipeline(transcription_id, user_id, "unconsumed")
        elif getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False):
            await mem.notify_live_segments_stored(transcription_id, user_id)
    return {"segment": segment}


@router.delete(
    "/api/live/transcriptions/{transcription_id}/segments/{segment_id}",
    response_class=JSONResponse,
)
async def api_delete_live_segment(request: Request, transcription_id: str,
                                  segment_id: str):
    user_id = _require_user(request)
    if _live_control_conflict(user_id, transcription_id,
                              _live_owner_token(request)):
        raise HTTPException(
            status_code=409,
            detail="This recording is active in another browser. Control it there.")

    def _mutate():
        busy = getattr(mem, "transcription_mutation_busy", None)
        if callable(busy):
            message = busy(transcription_id, user_id)
            if message:
                raise RuntimeError(message)
        elif mem.transcript_job_active(transcription_id, user_id):
            raise RuntimeError(
                "A transcript reconstruction is running. "
                "Wait for it to finish before editing segments.")
        deleted = mem.db_delete_segment(
            transcription_id, segment_id, user_id)
        if not deleted:
            return False, None
        # Deliberately allowed even when the segment is already in a note: the
        # invalidation records the superseded block and the next incremental
        # note update removes or rewrites its section.
        invalidation = mem.db_invalidate_transcript_segments(
            transcription_id, user_id, [segment_id])
        return True, invalidation

    try:
        deleted, invalidation = await asyncio.to_thread(_mutate)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise _conflict(exc)
    if not deleted:
        raise HTTPException(status_code=404, detail="Segment not found.")
    dirty = bool(invalidation and (
        invalidation.get("dirtySegmentIds")
        or invalidation.get("removedBlockIds")))
    if dirty:
        record = await asyncio.to_thread(
            mem.db_get_transcription, transcription_id, user_id)
        # The gate, not the row's status, decides whether work may run: an
        # idle or stopped transcription has just as much dirty speech as a
        # paused one, and leaving it pending meant an edit did nothing until
        # the next pause.
        if record and not mem.LIVE_GATE.is_recording(user_id):
            mem.schedule_note_pipeline(transcription_id, user_id, "unconsumed")
        elif getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False):
            await mem.notify_live_segments_stored(transcription_id, user_id)
    return {"deleted": True}


@router.post("/api/live/transcriptions/{transcription_id}/summarize",
              response_class=JSONResponse)
async def api_summarize_live_transcription(request: Request,
                                           transcription_id: str):
    user_id = _require_user(request)
    try:
        # start_note_job schedules the background task, so it must run on the
        # event-loop thread. Its graph reads happen before the task is created
        # and are small; the LLM work is what the task exists to move off this
        # request.
        job = mem.start_note_job(transcription_id, user_id, "unconsumed")
    except mem.RecordingActiveError as exc:
        # Through _conflict rather than a bare HTTPException: the reason is
        # data-dependent ("still finishing the tail" vs "the microphone is
        # open"), and the access log records only the status.
        raise _conflict(exc)
    except mem.LiveNoteTooLong as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except mem.TranscriptReconstructionPending:
        if mem.transcript_job_active(transcription_id, user_id):
            raise _conflict(mem.TranscriptReconstructionPending(
                "A transcript reconstruction is running. Wait for it to finish."))
        mem.schedule_note_pipeline(transcription_id, user_id, "unconsumed")
        return JSONResponse(status_code=202, content={"job": {
            "transcriptionId": transcription_id,
            "mode": "unconsumed",
            "status": "queued",
            "phase": "queued",
            "consumedSegments": 0,
            "changed": False,
            "error": None,
            "noteId": None,
            "startedAt": None,
            "finishedAt": None,
            "recording": False,
        }})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise _service_unavailable(exc)
    if job is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    return JSONResponse(status_code=202, content={"job": job})


@router.post("/api/live/transcriptions/{transcription_id}/regenerate",
              response_class=JSONResponse)
async def api_regenerate_live_transcription(request: Request,
                                            transcription_id: str):
    user_id = _require_user(request)
    try:
        # Marks and schedules on this thread: the pipeline task must be
        # created on the event loop, and the marks are a small graph write.
        job = mem.regenerate_transcript(transcription_id, user_id)
    except mem.RecordingActiveError as exc:
        raise _conflict(exc)
    except RuntimeError as exc:
        raise _service_unavailable(exc)
    if job is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    return JSONResponse(status_code=202, content={"job": job})


@router.post("/api/live/transcriptions/{transcription_id}/reprocess",
              response_class=JSONResponse)
async def api_reprocess_live_transcription(request: Request,
                                           transcription_id: str,
                                           body: LiveReprocessRequest):
    user_id = _require_user(request)
    mode = (body.mode or "").strip()
    if mode not in ("unconsumed", "all"):
        raise HTTPException(
            status_code=400,
            detail="mode must be 'unconsumed' or 'all'.",
        )
    try:
        job = mem.start_note_job(transcription_id, user_id, mode, force=body.force)
    except mem.RecordingActiveError as exc:
        raise _conflict(exc)
    except mem.LiveNoteTooLong as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except mem.TranscriptReconstructionPending:
        if mem.transcript_job_active(transcription_id, user_id):
            raise _conflict(mem.TranscriptReconstructionPending(
                "A transcript reconstruction is running. Wait for it to finish."))
        mem.schedule_note_pipeline(transcription_id, user_id, mode)
        return JSONResponse(status_code=202, content={"job": {
            "transcriptionId": transcription_id,
            "mode": mode,
            "status": "queued",
            "phase": "queued",
            "consumedSegments": 0,
            "changed": False,
            "error": None,
            "noteId": None,
            "startedAt": None,
            "finishedAt": None,
            "recording": False,
        }})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise _service_unavailable(exc)
    if job is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    if job.get("status") == "up_to_date":
        return JSONResponse(status_code=200, content={"job": job})
    return JSONResponse(status_code=202, content={"job": job})


@router.get("/api/live/transcriptions/{transcription_id}/status",
             response_class=JSONResponse)
async def api_live_transcription_status(request: Request,
                                        transcription_id: str):
    user_id = _require_user(request)
    job = await asyncio.to_thread(
        mem.note_job_status, transcription_id, user_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    record = await asyncio.to_thread(
        mem.db_get_transcription, transcription_id, user_id)
    return {
        "job": job,
        "transcription": record,
        "recording": mem.LIVE_GATE.is_recording(user_id),
        "backgroundSummarize": bool(getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False)),
    }


# --- ASR token -------------------------------------------------------------
#
# The value is written here and read only by the WebSocket proxy. No GET ever
# returns it: `hint` is the last four characters, which is enough to recognise
# which token is stored and not enough to authenticate with it.

def _live_language_fallback() -> dict:
    return {
        "backend": None,
        "supports_auto": True,
        "source": "fallback",
        "languages": [
            {"code": code, "name": name}
            for code, name in LIVE_LANGUAGE_FALLBACK
        ],
    }


async def _live_languages_payload(user_id: str) -> dict:
    """Language list from asr-mcp, falling back to a small offline list."""
    fallback = _live_language_fallback()
    token = await asyncio.to_thread(vault_sessions.get_asr_token, user_id)
    if not token:
        return fallback
    url = mem.asr_languages_url(mem.ASR_WS_URL)
    if not url:
        return fallback
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, headers={"X-API-Key": token})
        if response.status_code != 200:
            mem.logger.warning(
                f"live notes: ASR languages route returned HTTP "
                f"{response.status_code}")
            return fallback
        data = response.json()
        if not isinstance(data, dict):
            return fallback
        languages = []
        for item in data.get("languages") or []:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip().lower()
            if not code:
                continue
            name = str(item.get("name") or code).strip() or code
            languages.append({"code": code, "name": name})
        if not languages:
            return fallback
        return {
            "backend": str(data.get("backend") or ""),
            "supports_auto": bool(data.get("supports_auto", True)),
            "source": "asr",
            "languages": languages,
        }
    except Exception as exc:  # noqa: BLE001 -- UI list must still render
        mem.logger.warning(
            f"live notes: could not load ASR languages: "
            f"{type(exc).__name__}: {exc}")
        return fallback


@router.get("/api/live/languages", response_class=JSONResponse)
async def api_live_languages(request: Request):
    user_id = _require_user(request)
    return await _live_languages_payload(user_id)


@router.get("/api/live/stream/{transcription_id}", response_class=JSONResponse)
async def live_stream_needs_upgrade(transcription_id: str, request: Request):
    """Explain a handshake that reached the app as a plain HTTP GET.

    A WebSocket route cannot match an http scope, so without this handler the
    request falls through to the catch-all MCP mount and is answered with a 401
    naming an access key -- a remedy for a problem the caller does not have. The
    realistic cause is a reverse proxy that dropped `Upgrade`/`Connection`,
    because nginx treats both as hop-by-hop and strips them unless they are set
    explicitly on the location.
    """
    mem.logger.warning(
        f"live notes: {request.method} /api/live/stream/{transcription_id} "
        "arrived as plain HTTP -- the proxy is not forwarding the WebSocket "
        "Upgrade headers (see nginx_snippet.conf)"
    )
    return JSONResponse(
        {"detail": (
            "This endpoint expects a WebSocket connection, but the request "
            "arrived as a plain HTTP GET. A reverse proxy is dropping its "
            "Upgrade headers: forward `Upgrade: $http_upgrade` and "
            "`Connection: upgrade` with `proxy_http_version 1.1` on this route "
            "(see nginx_snippet.conf)."
        )},
        status_code=426,
        headers={"Upgrade": "websocket"},
    )
