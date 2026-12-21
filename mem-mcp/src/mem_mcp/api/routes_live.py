"""Live notes surface.

The ``api/live/*`` REST endpoints -- transcriptions, segments, corrections
and ASR languages -- live on ``router``, together with their request models
and the helpers they share, and so does the ``/api/live/stream/{id}``
WebSocket proxy that streams microphone audio to asr-mcp.

This module must never import gui.py: the dependency direction is
gui -> routes_live -> deps / auth / domain modules.
"""

import asyncio
import json
import os
from datetime import datetime
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import memory as mem
import sessions as vault_sessions
from asr_corrections import apply_corrections
from auth import _service_unavailable
from deps import _require_user
from live_notes import (
    LIVE_LANGUAGE_FALLBACK,
    LIVE_SEGMENT_SEPARATION_SEC,
    HighPassFilter,
    WavSampleWriter,
    asr_segment,
    merge_segment_slice,
    segment_slice_continuation,
)
from routes_admin import _asr_url_with_language, _ws_connect, _WS_HEADER_KWARG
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


# ---------------------------------------------------------------------------
# Live notes — WebSocket proxy to asr-mcp
#
# The browser never holds the ASR credential. It opens this socket with its
# session cookie, this process resolves the caller's own token from
# `sessions.db`, and the upstream connection carries it in `X-API-Key`.
#
# `auth_guard` is an HTTP middleware and does not run for a websocket scope, so
# this route authenticates itself. The order is deliberate: identity, origin,
# ownership, token, and only then `begin_recording`. Nothing upstream is opened
# for a request that has failed any of those checks.
#
# Audio is forwarded before anything is written. Transcript messages go to the
# browser first and are queued for a single writer task, so the receive loop
# never waits on Neo4j; a slow write can delay a segment, never the microphone.
#
# A pause ends the upstream stream on purpose rather than closing it. asr-mcp
# endpoints on 320 ms of silence AUDIO and holds the resulting turn for a second
# before decoding, so a client that just stops sending loses the last utterance
# to the close -- see `pause_flush_frames()` in live_notes.py for the frame
# sequence and why its order cannot be reversed.
# ---------------------------------------------------------------------------

# How long a pause waits for the last utterance to come back before it stops
# waiting and reports. asr-mcp's own clients allow 30s; this is the same idea
# with a little less patience, because a pause is something a person is watching.
# Hitting it is a degraded pause, not a lost recording: the segments already
# written stay written.
_LIVE_TAIL_DRAIN_SECONDS = 20

# How long a recording may run before the absence of any microphone audio is
# worth a WARNING. The browser side has the same check for the user's benefit;
# this one is what an operator reads in the log after "no transcript appeared".
_LIVE_AUDIO_WARN_SECONDS = 20


def _websocket_user(websocket: WebSocket) -> Optional[str]:
    session = websocket.scope.get("session")
    if session is None:
        return None
    try:
        user = (session.get("user") or "").strip()
    except Exception:
        return None
    return user or None


def _websocket_request_origin(websocket: WebSocket) -> str:
    """The origin this request was addressed to, for the no-BASE_URL case."""
    scheme = "https" if websocket.scope.get("scheme") in ("wss", "https") else "http"
    host = websocket.headers.get("host") or ""
    return f"{scheme}://{host}" if host else ""


async def _ws_fail(websocket: WebSocket, code: int, message: str) -> None:
    """Send an actionable reason, then close with the given code.

    The socket has already been accepted so the browser can read the message;
    refusing before `accept()` collapses every cause into an opaque 403 and
    leaves the user with nothing to act on.
    """
    try:
        await websocket.send_json({"type": "error", "code": code, "message": message})
    except Exception:
        pass
    try:
        await websocket.close(code=code)
    except Exception:
        pass


async def _announce_gate_release(user_id: str, transcription_id: str) -> None:
    """Tell open tabs the audio gate is open, so the buttons stop waiting.

    The gate is per (user, socket), not a row, so nothing else publishes it.
    Without this the browser could only discover the release by polling
    `/status` for `recording === false`, which is the one place in the app
    that polled a running job.
    """
    try:
        await mem.publish_db_event(user_id, "live_gate_released",
                                   {"transcriptionId": transcription_id})
    except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001 -- an announcement cannot fail a socket
        mem.logger.warning(f"live notes: could not announce the gate release: {exc}")


async def _unload_live_model() -> None:
    """Best-effort eviction of the note model when recording starts."""
    if not mem.LIVE_UNLOAD_ON_RECORD or getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False):
        return
    try:
        snapshot = await mem.fetch_ollama_status()
        names = [m.get("name") for m in (snapshot.get("models") or [])
                 if m.get("resident") and m.get("name")]
        wanted = mem.LARGE_MODEL
        base = wanted.split(":", 1)[0]
        matches = [name for name in names
                   if name == wanted or name == f"{wanted}:latest"
                   or name.split(":", 1)[0] == base]
        if not matches:
            mem.logger.info(
                f"live notes: {wanted} is not resident; nothing to unload"
            )
            return
        await mem.unload_ollama_model(wanted, base_url=mem.LARGE_LLM_URL)
        mem.logger.info(f"live notes: unloaded {wanted} for recording")
    except Exception as exc:  # noqa: BLE001 - never delay the microphone
        mem.logger.warning(f"live notes: could not unload {mem.LARGE_MODEL}: {exc}")


@router.websocket("/api/live/stream/{transcription_id}")
async def live_stream(websocket: WebSocket, transcription_id: str):
    """Bridge browser audio to asr-mcp and persist final segments.

    Protocol to the browser: raw PCM frames (the legacy asr-mcp 8-byte header
    plus int16 LE mono 16 kHz) for audio, and JSON control messages
    ``{"type":"pause"|"resume"|"stop"}``. The server forwards every ASR JSON
    message unchanged, then adds ``{"type":"paused"}`` when the queue is
    drained and the upstream has flushed its tail.
    """
    await websocket.accept()

    user_id = _websocket_user(websocket)
    if not user_id:
        await _ws_fail(websocket, 4401,
                       "Not signed in. Reload the dashboard and sign in again.")
        return

    origin = websocket.headers.get("origin")
    if not mem.live_notes_origin_allowed(
            origin, mem.BASE_URL, _websocket_request_origin(websocket)):
        await _ws_fail(
            websocket, 1008,
            "This page is not allowed to open the transcription socket. "
            "Check BASE_URL matches the address you use to open the dashboard.",
        )
        return

    record = await asyncio.to_thread(
        mem.db_get_transcription, transcription_id, user_id
    )
    if not record:
        await _ws_fail(
            websocket, 4403,
            "That transcription does not exist, or it belongs to another account.",
        )
        return

    token = await asyncio.to_thread(vault_sessions.get_asr_token, user_id)
    if not token:
        await _ws_fail(
            websocket, 4409,
            "No ASR access token is set. Open Setup → Live notes and paste the "
            "token your asr-mcp server accepts, then try again.",
        )
        return

    if _ws_connect is None:
        await _ws_fail(
            websocket, 4502,
            "The server is missing the websockets dependency. Rebuild the "
            "mem-mcp container from requirements.txt.",
        )
        return

    if mem.LIVE_GATE.is_recording(user_id):
        await _ws_fail(
            websocket, 4502,
            "A transcription is already recording for this account. Stop it "
            "before starting another.",
        )
        return

    owner = _live_owner_token(websocket)
    claimed_stream = False
    claim = getattr(mem.LIVE_GATE, "claim_live_stream", None)
    if callable(claim):
        if not claim(user_id, transcription_id, owner):
            info = _live_stream_info(user_id)
            if info and info.get("owner") != owner:
                if info.get("transcriptionId") == transcription_id:
                    message = (
                        "This recording is already active in another browser. "
                        "Control it there or stop it there first.")
                else:
                    message = (
                        "Another recording is already active in another "
                        "browser. Stop it there before starting another.")
            else:
                message = (
                    "A transcription is already active for this account. "
                    "Stop it before starting another.")
            await _ws_fail(websocket, 4502, message)
            return
        claimed_stream = True

    generation = mem.LIVE_GATE.begin_recording(user_id)
    gate_started = True
    mem.logger.info(
        f"live notes: recording started user={user_id} "
        f"transcription={transcription_id} generation={generation}"
    )
    # Recording has priority over processing, so the model is evicted as soon
    # as the socket is open. The task is not awaited: a microphone must not
    # wait for an HTTP round trip to Ollama.
    asyncio.create_task(_unload_live_model())

    # Everything the finally touches is bound BEFORE the try. If an early
    # setup await fails (DB down), the finally still runs, and its
    # writer_task/audio_task checks sit outside any try -- unbound names
    # there raised UnboundLocalError above the gate release, re-leaking
    # the gate this restructure exists to prevent. The real bindings and
    # close_upstream are (re)made inside the try once setup reaches them.
    queue = None
    writer_task = None
    audio_task = None
    llm_ticker_task = None
    open_segment = {"value": None}
    audio_blocks = {"value": 0}
    # Debug aid (MEM_LIVE_SAVE_AUDIO=1): the PCM forwarded upstream, kept as a
    # playable WAV under LOG_DIR so a rejected turn can be listened to.
    sample_writer = None

    async def close_upstream(wait_tail: bool = True):
        pass

    try:
        async def announce_transcription_changed():
            try:
                await mem.publish_db_event(
                    user_id, "live_transcriptions_changed", {
                        "action": "update",
                        "transcriptionId": transcription_id,
                    })
            except Exception as exc:  # noqa: BLE001 -- status already stored
                mem.logger.warning(
                    f"live notes: could not announce transcription change for "
                    f"{transcription_id}: {type(exc).__name__}: {exc}")

        await asyncio.to_thread(
            mem.db_update_transcription, transcription_id, user_id,
            None, None, "recording",
        )
        await announce_transcription_changed()

        # The client's mishear dictionary is read ONCE per connection. A lookup per
        # segment would put a Neo4j round trip in front of the microphone, and the
        # rules cannot change while a meeting is being recorded. A session with no
        # client has no dictionary -- an empty list, which leaves the reader below
        # exactly as it was.
        correction_rules = await asyncio.to_thread(
            mem.db_client_correction_rules, user_id, record.get("clientId"),
        )

        queue: asyncio.Queue = asyncio.Queue()
        writer_task = None
        upstream = None
        asr_task = None
        asr_quiet = None
        # Set by the reader when asr-mcp's `stats` frame arrives (or when the stream
        # ends), so a pause can wait for the last utterance instead of guessing at a
        # delay. Replaced on every connection: a stale event would make the next
        # pause return before its own tail had been transcribed.
        asr_drained = {"event": asyncio.Event()}
        audio_task = None
        stopping = False
        # Counted so a recorder that is open but silent can say so. A browser whose
        # AudioContext began suspended sends nothing at all, and every other symptom
        # of that is "no transcript yet" -- indistinguishable from a quiet room.
        audio_blocks = {"value": 0}

        async def audio_watchdog():
            await asyncio.sleep(_LIVE_AUDIO_WARN_SECONDS)
            if stopping or audio_blocks["value"]:
                return
            mem.logger.warning(
                f"live notes: no microphone audio reached the proxy for "
                f"{transcription_id} within {_LIVE_AUDIO_WARN_SECONDS}s -- the "
                f"browser opened the recorder but is sending nothing. A suspended "
                f"AudioContext is the usual cause; the browser tab's console will "
                f"show it if audio capture failed outright."
            )


        async def writer_loop():
            while True:
                item = await queue.get()
                try:
                    active = open_segment["value"]
                    if segment_slice_continuation(
                            active, item, LIVE_SEGMENT_SEPARATION_SEC):
                        merged = merge_segment_slice(active, item)
                        stored = await asyncio.to_thread(
                            mem.db_update_open_segment,
                            transcription_id, user_id, active["id"],
                            merged["text"], merged["endSec"],
                            merged.get("speaker") or "",
                        )
                        event_type = "live_segment_updated"
                        if stored:
                            invalidation = await asyncio.to_thread(
                                mem.db_invalidate_transcript_segments,
                                transcription_id, user_id, [stored["id"]],
                                keep_blocks=True,
                            )
                            if invalidation and (
                                    invalidation.get("dirtySegmentIds")
                                    or invalidation.get("removedBlockIds")):
                                tr = invalidation.get("transcript") or {}
                                try:
                                    await mem.publish_db_event(
                                        user_id, "live_transcript_updated", {
                                            "transcriptionId": transcription_id,
                                            "transcript": {
                                                "text": tr.get("text") or "",
                                                "revision": int(
                                                    tr.get("revision") or 0),
                                                "updatedAt": tr.get("updatedAt"),
                                                "throughSeq": int(
                                                    tr.get("throughSeq") or 0),
                                            },
                                            "reconstructedSegmentIds": [],
                                        })
                                except Exception as exc:  # noqa: BLE001
                                    mem.logger.warning(
                                        f"live notes: could not publish "
                                        f"transcript invalidation for "
                                        f"{transcription_id}: {exc}")
                    else:
                        stored = await asyncio.to_thread(
                            mem.db_append_segment,
                            transcription_id, user_id, item["text"],
                            item.get("speaker") or "",
                            item["startSec"], item["endSec"],
                        )
                        event_type = "live_segment_added"
                except Exception as exc:  # noqa: BLE001 - keep the socket alive
                    mem.logger.error(
                        f"live notes: could not store segment for "
                        f"{transcription_id}: {exc}"
                    )
                else:
                    if stored:
                        open_segment["value"] = stored
                        try:
                            await mem.publish_db_event(
                                user_id, event_type, {
                                    "transcriptionId": transcription_id,
                                    "segment": stored,
                                })
                        except Exception as exc:  # noqa: BLE001 - store stands
                            mem.logger.warning(
                                f"live notes: could not publish raw segment "
                                f"({event_type}) for {transcription_id}: "
                                f"{exc}"
                            )
                    elif open_segment["value"] is not None:
                        open_segment["value"] = None
                    await mem.notify_live_segments_stored(
                        transcription_id, user_id,
                    )
                finally:
                    queue.task_done()

        async def segment_llm_ticker():
            """Reprocess the open raw segment at least every 10 seconds."""
            while not stopping:
                await asyncio.sleep(float(getattr(
                    mem, "LIVE_LLM_MAX_INTERVAL_SEC", 10.0)))
                if stopping or not getattr(
                        mem, "LIVE_BACKGROUND_SUMMARIZE", False):
                    continue
                active = open_segment["value"]
                if not active or not str(active.get("text") or "").strip():
                    continue
                try:
                    marked = await asyncio.to_thread(
                        mem.db_mark_segment_dirty,
                        transcription_id, user_id, active["id"],
                    )
                    if marked:
                        await mem.notify_live_segments_stored(
                            transcription_id, user_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep recording alive
                    mem.logger.warning(
                        f"live notes: could not re-arm open segment for LLM "
                        f"processing on {transcription_id}: {exc}")

        async def asr_reader(connection, offset: float, quiet: dict, drained):
            browser_closed = False
            try:
                async for raw in connection:
                    if isinstance(raw, bytes):
                        # ASR speaks JSON to us; binary is unexpected but harmless
                        # to pass through for a client that understands it.
                        if not browser_closed:
                            try:
                                await websocket.send_bytes(raw)
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:  # noqa: BLE001 - best-effort forward
                                browser_closed = True
                                mem.logger.warning(
                                    f"live notes: browser forward failed for "
                                    f"{transcription_id}: {type(exc).__name__}: {exc}"
                                )
                        continue
                    # Forward first: the user watching the transcript must not wait
                    # for a Neo4j write. Persisting is the queue's job. A closed
                    # browser socket only stops forwarding; the reader still has
                    # to parse and queue the ASR tail and its `stats` ack so stop
                    # can persist the last utterance and finish cleanup.
                    if not browser_closed:
                        try:
                            await websocket.send_text(raw)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - best-effort forward
                            browser_closed = True
                            mem.logger.warning(
                                f"live notes: browser forward failed for "
                                f"{transcription_id}: {type(exc).__name__}: {exc}"
                            )
                    try:
                        payload = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    if payload.get("type") == "stats":
                        # asr-mcp sends `stats` only after its decode queue has
                        # drained, so receiving it is proof that every transcript
                        # this stream produced has already been forwarded -- the
                        # one end-of-stream ack the protocol has.
                        drained.set()
                        continue
                    item = asr_segment(payload, offset)
                    if item:
                        # Corrected before the queue, not in the writer. The browser
                        # has already been sent the raw text (it is a transcript of
                        # what was heard), but what is STORED is what every later
                        # note, search and retroactive pass is built from -- and a
                        # segment already stored with the mishear would have to be
                        # found again by the sweep.
                        if correction_rules:
                            item["text"], _applied = apply_corrections(
                                item["text"], correction_rules)
                        queue.put_nowait(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a dropped ASR link is reported
                # A close we initiated is not a fault: pausing and stopping both
                # close the upstream on purpose, and reporting that as "service
                # disconnected" would put an error on a perfectly normal pause.
                if quiet.get("value"):
                    return
                mem.logger.warning(
                    f"live notes: ASR stream ended for {transcription_id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                if not stopping:
                    try:
                        await websocket.send_json({
                            "type": "error",
                            "message": "The transcription service disconnected.",
                        })
                    except Exception:
                        pass
            finally:
                # A stream that ends without `stats` must still release a waiting
                # pause; otherwise the alternative is the full timeout below.
                drained.set()

        async def open_upstream():
            state = await asyncio.to_thread(
                mem.db_transcription_state, transcription_id, user_id
            )
            offset = float((state or {}).get("maxEndSec") or 0.0)
            url = _asr_url_with_language(mem.ASR_WS_URL, record.get("language"))
            connection = await asyncio.wait_for(
                _ws_connect(
                    url, **{_WS_HEADER_KWARG: {"X-API-Key": token}},
                ),
                timeout=15,
            )
            return connection, offset

        async def close_upstream(wait_tail: bool = True):
            nonlocal upstream, asr_task, asr_quiet
            connection = upstream
            reader = asr_task
            quiet = asr_quiet
            drained = asr_drained["event"]
            upstream = None
            asr_task = None
            asr_quiet = None
            flushed = False
            if wait_tail and connection is not None:
                # The last utterance is still open in asr-mcp's detector when the
                # microphone stops. Its turns end on 320 ms of sub-threshold AUDIO,
                # never on a wall clock, so merely stopping the audio strands the
                # tail until disconnect -- and the transcripts that flush produces
                # are then written to a socket this side has already closed, which
                # is a pause that loses the end of a sentence.
                #
                # So the tail is sent as real frames: silence closes the detector's
                # turn, and the end-of-stream frame then releases it without waiting
                # out the coalescer's one-second merge window. The order matters --
                # asr-mcp skips its own detector flush once it has seen an explicit
                # one, so flushing first would discard the open utterance instead.
                try:
                    for frame in mem.pause_flush_frames():
                        await connection.send(frame)
                    flushed = True
                except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001 - close anyway
                    mem.logger.warning(
                        f"live notes: could not flush the tail of "
                        f"{transcription_id}: {type(exc).__name__}: {exc}"
                    )
            if flushed:
                # Deliberately no close yet: the flush exists to read the answer.
                # asr-mcp decodes its queue and then sends `stats` on this socket,
                # and closing first would throw those frames away -- the exact
                # failure this replaced.
                try:
                    await asyncio.wait_for(
                        drained.wait(), timeout=_LIVE_TAIL_DRAIN_SECONDS
                    )
                except asyncio.TimeoutError:
                    mem.logger.warning(
                        f"live notes: the tail of {transcription_id} did not arrive "
                        f"within {_LIVE_TAIL_DRAIN_SECONDS}s -- closing anyway"
                    )
                except asyncio.CancelledError:
                    pass
            if quiet is not None:
                quiet["value"] = True
            if connection is not None:
                try:
                    await connection.close()
                except (asyncio.CancelledError, Exception):
                    pass
            if reader is not None:
                try:
                    # The server sends its flushed tail and `stats` as part of the
                    # close handshake, so the reader gets a bounded chance to drain
                    # before it is cancelled.
                    await asyncio.wait_for(reader, timeout=6)
                except (asyncio.CancelledError, Exception):
                    reader.cancel()
                    try:
                        await reader
                    except (asyncio.CancelledError, Exception):
                        pass

        writer_task = asyncio.create_task(writer_loop())
        if getattr(mem, "LIVE_BACKGROUND_SUMMARIZE", False):
            llm_ticker_task = asyncio.create_task(segment_llm_ticker())
        upstream, offset = await open_upstream()
        asr_quiet = {"value": False}
        asr_drained["event"] = asyncio.Event()
        asr_task = asyncio.create_task(
            asr_reader(upstream, offset, asr_quiet, asr_drained["event"])
        )
        audio_task = asyncio.create_task(audio_watchdog())
        # Condition the microphone audio for the recogniser before anything
        # reads it: Silero's speech gate runs on what we forward, and a
        # bass-heavy capture chain scores below it while sounding fine to a
        # human. 0 disables the filter (see MEM_LIVE_HIGHPASS_HZ).
        highpass = (HighPassFilter(mem.LIVE_HIGHPASS_HZ)
                    if mem.LIVE_HIGHPASS_HZ > 0 else None)
        if mem.LIVE_SAVE_AUDIO:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            sample_path = os.path.join(
                mem.LOG_DIR, f"live-audio-{transcription_id}-{stamp}.wav")
            try:
                sample_writer = WavSampleWriter(sample_path)
                mem.logger.info(
                    f"live notes: saving microphone audio to {sample_path}")
            except OSError as exc:
                mem.logger.warning(
                    f"live notes: could not open the audio sample "
                    f"{sample_path}: {exc}")

        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                if upstream is not None:
                    payload = message["bytes"]
                    if highpass is not None:
                        try:
                            payload = highpass.process_frame(payload)
                        except Exception as exc:  # noqa: BLE001 - audio keeps flowing
                            mem.logger.warning(
                                f"live notes: could not condition the microphone "
                                f"audio for {transcription_id}: {exc}")
                            highpass = None
                    try:
                        await upstream.send(payload)
                        audio_blocks["value"] += 1
                    except Exception as exc:  # noqa: BLE001
                        mem.logger.warning(
                            f"live notes: audio forward failed for "
                            f"{transcription_id}: {type(exc).__name__}: {exc}"
                        )
                    if sample_writer is not None:
                        try:
                            sample_writer.write(payload)
                        except Exception as exc:  # noqa: BLE001 - debug aid only
                            mem.logger.warning(
                                f"live notes: could not write the audio sample "
                                f"for {transcription_id}: {exc}")
                            try:
                                sample_writer.close()
                            except Exception:  # noqa: BLE001
                                pass
                            sample_writer = None
                continue
            text = message.get("text")
            if not text:
                continue
            try:
                command = json.loads(text)
            except (ValueError, TypeError):
                continue
            if not isinstance(command, dict):
                continue
            kind = command.get("type")
            if kind == "pause":
                if upstream is None:
                    mem.LIVE_GATE.end_recording(user_id)
                    await _announce_gate_release(user_id, transcription_id)
                    try:
                        mem.schedule_pause_pipeline(transcription_id, user_id)
                    except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001
                        mem.logger.warning(
                            f"live notes: could not schedule pause pipeline "
                            f"for {transcription_id}: "
                            f"{type(exc).__name__}: {exc}"
                        )
                    await websocket.send_json({"type": "paused"})
                    continue
                await close_upstream(wait_tail=True)
                # close_upstream returns only after asr-mcp's `stats` ack (or the
                # drain timeout), and every tail segment it produced was queued
                # on the way past. So this join is what lets the UI summarise
                # with the end of the sentence already stored.
                await queue.join()
                open_segment["value"] = None
                # The pause is the note's thought boundary: `segment_windows`
                # cuts a window here and `segment_paragraphs` starts a new
                # paragraph here, even if the same person keeps talking after
                # the resume. It has to be stored, because asr-mcp restarts its
                # clock on every connection, so a timestamp gap is an artefact
                # of reconnecting rather than evidence of a pause.
                await asyncio.to_thread(
                    mem.db_set_segment_boundary, transcription_id, user_id,
                )
                await asyncio.to_thread(
                    mem.db_update_transcription, transcription_id, user_id,
                    None, None, "paused",
                )
                # Pausing releases the priority gate: the whole point of a
                # pause is that summarising may now run. Leaving the gate set
                # would make every pause-triggered job answer 409 while the
                # microphone still looks closed. The live-stream claim stays
                # with this browser until its socket closes, so another
                # browser still cannot start, stop or delete this recording.
                mem.LIVE_GATE.end_recording(user_id)
                await announce_transcription_changed()
                await _announce_gate_release(user_id, transcription_id)
                try:
                    mem.schedule_pause_pipeline(transcription_id, user_id)
                except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001
                    mem.logger.warning(
                        f"live notes: could not schedule pause pipeline for "
                        f"{transcription_id}: {type(exc).__name__}: {exc}"
                    )
                state = await asyncio.to_thread(
                    mem.db_transcription_state, transcription_id, user_id
                )
                await websocket.send_json({
                    "type": "paused",
                    "segmentCount": (state or {}).get("segmentCount", 0),
                    "unconsumedCount": (state or {}).get("unconsumedCount", 0),
                })
            elif kind == "resume":
                if upstream is not None:
                    continue
                # Resuming is a recording start, not merely a reconnect: it
                # bumps the generation so a note job queued by the pause is
                # deferred instead of writing while audio flows again.
                mem.LIVE_GATE.begin_recording(user_id)
                upstream, offset = await open_upstream()
                asr_quiet = {"value": False}
                asr_drained["event"] = asyncio.Event()
                asr_task = asyncio.create_task(
                    asr_reader(upstream, offset, asr_quiet, asr_drained["event"])
                )
                await asyncio.to_thread(
                    mem.db_update_transcription, transcription_id, user_id,
                    None, None, "recording",
                )
                await announce_transcription_changed()
                await websocket.send_json({"type": "resumed"})
            elif kind == "stop":
                break
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 - report, then clean up
        mem.logger.error(
            f"live notes: stream failed for {transcription_id}: "
            f"{type(exc).__name__}: {exc}"
        )
        try:
            await websocket.send_json({
                "type": "error",
                "message": f"Transcription stopped: {exc}",
            })
        except Exception:
            pass
    finally:
        stopping = True
        try:
            # Stop is a tail boundary too: flush the open utterance and wait
            # for its stats ack before closing upstream, exactly as a pause
            # does. wait_tail=False used to strand the final utterance.
            await close_upstream(wait_tail=True)
        except (asyncio.CancelledError, Exception):
            pass
        if sample_writer is not None:
            # Finalises the WAV header; without it the file has sizes of zero
            # and no player will open it.
            try:
                await asyncio.to_thread(sample_writer.close)
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await asyncio.wait_for(queue.join(), timeout=5)
        except (asyncio.CancelledError, Exception):
            pass
        open_segment["value"] = None
        # Stopping ends the last thought too: the segments written by the tail
        # flush are already stored, and without this the final sentence joins
        # whatever came before it into one paragraph.
        try:
            await asyncio.to_thread(
                mem.db_set_segment_boundary, transcription_id, user_id,
            )
        except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001 -- stopping must still finish
            mem.logger.warning(
                f"live notes: could not mark the final segment boundary for "
                f"{transcription_id}: {type(exc).__name__}: {exc}"
            )
        if writer_task is not None:
            writer_task.cancel()
            try:
                await writer_task
            except (asyncio.CancelledError, Exception):
                pass
        if audio_task is not None:
            audio_task.cancel()
            try:
                await audio_task
            except (asyncio.CancelledError, Exception):
                pass
        if llm_ticker_task is not None:
            llm_ticker_task.cancel()
            try:
                await llm_ticker_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await asyncio.to_thread(
                mem.db_update_transcription, transcription_id, user_id,
                None, None, "paused",
            )
        except (asyncio.CancelledError, Exception):
            pass
        if gate_started:
            mem.LIVE_GATE.end_recording(user_id)
            release = getattr(mem.LIVE_GATE, "release_live_stream", None)
            if claimed_stream and callable(release):
                release(user_id, transcription_id, owner)
            await announce_transcription_changed()
            await _announce_gate_release(user_id, transcription_id)
            try:
                mem.schedule_pause_pipeline(transcription_id, user_id)
            except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001
                mem.logger.warning(
                    f"live notes: could not schedule pause pipeline for "
                    f"{transcription_id}: {type(exc).__name__}: {exc}"
                )
        mem.logger.info(
            f"live notes: recording stopped user={user_id} "
            f"transcription={transcription_id} audioBlocks={audio_blocks['value']}"
        )
        try:
            await websocket.close()
        except (asyncio.CancelledError, Exception):
            pass
