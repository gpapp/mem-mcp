"""Job machinery for live notes: registries, locks, lifecycle and scheduling; see the seams index in live_manager.py."""

import asyncio
import copy
import hashlib
import json
import threading
from typing import Optional

from common import (
    LARGE_MODEL, LIVE_BACKGROUND_SUMMARIZE,
    logger, publish_db_event,
)
from live_notes import (
    LIVE_CONTINUOUS_DEBOUNCE_MS,
    LiveNoteTooLong,
    LivePriorityGate,
    RecordingActiveError,
    TranscriptReconstructionPending,
    build_live_prompt,
    live_output_budget,
    segment_windows,
    template_instructions as note_template_instructions,
)
from live_transcript import blocks_to_note_segments
from live_storage import (
    LIVE_LLM_MAX_INTERVAL_SEC,
    _now,
    _require_driver,
    db_get_note_for_transcription,
    db_get_note_references,
    db_get_transcript,
    db_get_transcript_note_changes,
    db_get_transcription,
    db_list_reconstructable_segments,
    db_list_transcript_blocks,
    db_mark_all_segments_dirty,
    db_note_fact_candidates,
    db_update_transcription,
)

# One gate for the process: the WS route begins recording on it and the job
# layer registers its LLM-phase cancel hook on it. A per-request instance would
# let a second tab record while a job from the first was still committing.
LIVE_GATE = LivePriorityGate(background_summarize=LIVE_BACKGROUND_SUMMARIZE)

# ---------------------------------------------------------------------------
# Note jobs: summarise, rebuild, and the audio-first priority gate
# ---------------------------------------------------------------------------
#
# A pause hands the unconsumed segments to one background job. The job is a
# background task rather than work inside the WebSocket handler because the
# handler's reader loop must stay free to accept the next audio frame. By
# default it is *not* independent of the recording: `LIVE_GATE` cancels its
# LLM phase the moment the microphone opens, and the generation is re-checked
# immediately before every write. With MEM_LIVE_BACKGROUND_SUMMARIZE=1 the
# gate keeps jobs current while recording continues, so summarisation runs in
# the background and yields between windows without stopping the audio loop.
#
# Jobs live in memory. A restart loses the status line, not the data: segments
# are consumed in the graph, and the route treats "no job" as idle. Keeping the
# registry here rather than in SQLite is deliberate -- a queued LLM call cannot
# survive a restart either, and persisting a `processing` flag would leave a
# transcription permanently stuck after every deploy.

_JOB_LOCK = threading.Lock()
_NOTE_JOBS = {}
_TRANSCRIPT_JOBS = {}
_NOTE_USER_LOCKS = {}
_NOTE_LOCKS_GUARD = threading.Lock()
_TERMINAL_JOB_STATUSES = ("done", "error", "deferred")

# In-memory continuation conversation per transcription. The graph remains the
# authority: every entry carries the scope and digest of the committed note it
# ended on, and any mismatch drops it rather than risking a model that restores
# a paragraph the user removed between updates.
_NOTE_HISTORY = {}
_HISTORY_LOCK = threading.Lock()

# Per-transcription continuous scheduling state: {"userId", "dirty", "timer"}.
# Kept separate from _NOTE_LOCKS_GUARD so no existing lock is held while a
# debounce task is created or a job is kicked.
_CONTINUOUS = {}
_CONTINUOUS_LOCK = threading.Lock()

# Per-transcription server-side pause pipeline state:
# {"userId", "task", "mode", "pendingMode"}. Coalesces repeated pause/stop
# requests while one pipeline is active; one follow-up pass absorbs a request
# that arrived during the active pass.
_PAUSE_PIPELINES = {}
_PAUSE_PIPELINES_LOCK = threading.Lock()


def _note_fingerprint(note, referenced_ids) -> str:
    """Stable digest of the committed graph note: title, text, sorted refs."""
    data = note if isinstance(note, dict) else {}
    refs = []
    for value in referenced_ids or ():
        if isinstance(value, dict):
            value = value.get("id")
        if value:
            refs.append(str(value))
    payload = {
        "name": data.get("name") or "",
        "text": data.get("text") or "",
        "referencedIds": sorted(refs),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _history_messages_for_job(transcription_id: str, user_id: str,
                              transcription: dict, note, referenced_ids,
                              rebuilding: bool) -> list:
    """Return a copy of valid prior user/assistant turns, else [].

    Drops the cache when rebuilding, or when user, model, note id, scope
    (clientId/contextId and their resolved names), or note fingerprint differ.
    """
    data = transcription if isinstance(transcription, dict) else {}
    scope = [
        data.get("clientId"), data.get("contextId"),
        data.get("clientName"), data.get("contextName"),
    ]
    with _HISTORY_LOCK:
        entry = _NOTE_HISTORY.get(transcription_id)
        if not entry:
            return []
        valid = (
            not rebuilding
            and entry.get("userId") == user_id
            and entry.get("model") == LARGE_MODEL
            and entry.get("noteId") == (note or {}).get("id")
            and entry.get("scope") == scope
            and entry.get("fingerprint")
            == _note_fingerprint(note, referenced_ids)
        )
        if not valid:
            _NOTE_HISTORY.pop(transcription_id, None)
            return []
        return copy.deepcopy(entry.get("messages") or [])


def _remember_note_history(transcription_id: str, user_id: str,
                           transcription: dict, note, referenced_ids,
                           messages: list) -> None:
    """Store the continuation messages and the fingerprint they committed."""
    data = transcription if isinstance(transcription, dict) else {}
    entry = {
        "userId": user_id,
        "model": LARGE_MODEL,
        "noteId": (note or {}).get("id"),
        "scope": [
            data.get("clientId"), data.get("contextId"),
            data.get("clientName"), data.get("contextName"),
        ],
        "fingerprint": _note_fingerprint(note, referenced_ids),
        "messages": copy.deepcopy(list(messages or [])),
    }
    with _HISTORY_LOCK:
        _NOTE_HISTORY[transcription_id] = entry


def clear_note_history(transcription_id: str) -> None:
    """Drop continuation cache for one transcription (delete/rebuild)."""
    with _HISTORY_LOCK:
        _NOTE_HISTORY.pop(transcription_id, None)


class NoteJobDeferred(RuntimeError):
    """The job stopped before writing because audio was started.

    Deliberately not an error: nothing failed and every unconsumed segment is
    still eligible. The route maps it to a `deferred` status, and the next
    pause will pick the work up.
    """


class NoteJobBusy(RuntimeError):
    """A summarise/rebuild job is already running for this transcription."""


def _user_lock(user_id: str) -> asyncio.Lock:
    key = str(user_id or "")
    with _NOTE_LOCKS_GUARD:
        lock = _NOTE_USER_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _NOTE_USER_LOCKS[key] = lock
        return lock


def _job_public(job: dict) -> dict:
    return {
        "transcriptionId": job.get("transcriptionId"),
        "status": job.get("status"),
        "phase": job.get("phase"),
        "mode": job.get("mode"),
        "noteId": job.get("noteId"),
        "consumedSegments": int(job.get("consumedSegments") or 0),
        "changed": bool(job.get("changed")),
        "error": job.get("error"),
        "startedAt": job.get("startedAt"),
        "finishedAt": job.get("finishedAt"),
        "recording": bool(job.get("recording")),
        "window": int(job.get("window") or 0),
        "windows": int(job.get("windows") or 0),
        "tool": job.get("tool"),
        "toolCalls": int(job.get("toolCalls") or 0),
    }


async def _publish_job_event(user_id: str, payload: dict) -> None:
    """Put one job snapshot on the event bus, never at the job's expense."""
    try:
        await publish_db_event(user_id, "live_note_job", payload)
    except Exception as exc:  # noqa: BLE001 -- a bus failure is not a job failure
        logger.warning("live notes: could not announce a job event: %s", exc)


def _announce(job: dict) -> None:
    """Tell open tabs that this job changed state.

    Fire and forget, deliberately: `publish_db_event` awaits a put per
    subscriber, and a browser that has stopped reading must not hold the
    coroutine that owns the note commit. Without this the only way to see a
    job finish was the 1.5 s status poll the dashboard used to run, which is
    why a note written here was invisible to every other tab.
    """
    payload = _job_public(job)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # no loop: a sync caller or a unit test
        return
    loop.create_task(_publish_job_event(job.get("userId") or "", payload))


def _prune_jobs() -> None:
    """Keep terminal jobs bounded; a long-lived vault has one per pause."""
    with _JOB_LOCK:
        finished = [
            (job.get("finishedAt") or "", tid, job)
            for tid, job in _NOTE_JOBS.items()
            if job.get("status") in _TERMINAL_JOB_STATUSES
        ]
        if len(finished) <= 50:
            return
        finished.sort(key=lambda item: item[0])
        for _, tid, _job in finished[:-50]:
            _NOTE_JOBS.pop(tid, None)


def _still_current(job: dict) -> bool:
    """False once a recording has begun since this job captured its slot."""
    try:
        return (LIVE_GATE.current_generation(job["userId"])
                == job.get("generation")
                and not LIVE_GATE.blocks_work(job["userId"]))
    except Exception:  # noqa: BLE001 -- a gate failure must not commit blind
        return False


def _set_job(job: dict, status: str = None, phase: str = None,
             error=None, recording=None) -> None:
    with _JOB_LOCK:
        if status is not None:
            job["status"] = status
        if phase is not None:
            job["phase"] = phase
        if error is not None:
            job["error"] = error
        if recording is not None:
            job["recording"] = bool(recording)
        job["updatedAt"] = _now()
        if status in _TERMINAL_JOB_STATUSES:
            job["finishedAt"] = _now()
    # Outside the lock: the payload is a snapshot, and the lock is held by
    # callers that may be mid-commit.
    _announce(job)


TOOL_ARGS_CHARS = 80


def _note_tool_call(job: dict, name: str, args, result) -> None:
    """Record the latest tool call on the job and announce it.

    During a rebuild the banner is the only progress a tab sees, so a tool
    call is worth one event: the name, compact arguments, and a running
    count. `result` is not needed here -- the harness already logs it -- but
    the callback signature carries it for callers that want it.
    """
    rendered = ""
    if args:
        try:
            rendered = json.dumps(args, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError):
            rendered = ""
    if len(rendered) > TOOL_ARGS_CHARS:
        rendered = rendered[:TOOL_ARGS_CHARS] + "…"
    job["tool"] = f"{name} {rendered}".strip()
    job["toolCalls"] = int(job.get("toolCalls") or 0) + 1
    _announce(job)


def _clear_tool_progress(job: dict) -> None:
    """Drop the previous window's tool before the next one starts."""
    job["tool"] = None


def _safe_transcription_status(transcription_id: str, user_id: str,
                               status: str) -> None:
    """Write a status without letting a status write fail the job."""
    try:
        db_update_transcription(transcription_id, user_id, status=status)
    except Exception as exc:  # noqa: BLE001
        logger.warning("live notes: could not set transcription %s status %s: %s",
                       transcription_id, status, exc)


def _repair_stale_recording(transcription: dict, user_id: str) -> dict:
    """Overwrite a ``recording`` row whose socket is provably long gone.

    The WS route writes ``recording`` after the gate opens and writes
    ``paused`` in its own ``finally`` — so a browser reload, a container
    restart or a dropped socket can skip that ``finally`` and leave the row
    saying ``recording`` forever. Worse, the row is what the sidebar and the
    workspace state line read, which is how a dead session reported
    "Recording" while the Start button looked free and every press then hit
    the route's 409 ("a transcription is already recording for this
    account").

    ``LIVE_GATE.is_recording()`` is the truth about whether a socket is
    open — it is exactly what the WS route refuses a second connection on.
    A ``recording`` row seen while the gate is free is therefore stale, not
    evidence of a live capture, and is repaired to ``paused`` — the status a
    session that was recording but is not on the wire sits in.

    The repair is logged, because a silent rewrite of a status this visible
    is undiagnosable later: the log line is the only record that the row and
    the gate ever disagreed.
    """
    if not isinstance(transcription, dict):
        return transcription
    if transcription.get("status") != "recording":
        return transcription
    if LIVE_GATE.is_recording(user_id):
        return transcription
    transcription_id = transcription.get("id")
    _safe_transcription_status(transcription_id, user_id, "paused")
    logger.warning(
        "live notes: transcription %s said recording with no active socket "
        "-- status repaired to paused", transcription_id)
    transcription["status"] = "paused"
    return transcription


def repair_stale_recording_status(transcription, user_id: str):
    """Repair stale ``recording`` rows for one dict or a list of them.

    The read paths wrap the record — or the whole list — in this before the
    payload is built, so every response either carries the gate's verdict or
    no stale row at all. A ``recording`` row under an OPEN gate is left
    alone (the socket is real), which also makes the list call a no-op
    while a recording is live.
    """
    if isinstance(transcription, list):
        return [_repair_stale_recording(t, user_id) for t in transcription]
    return _repair_stale_recording(transcription, user_id)


def db_reset_dead_session_statuses() -> dict:
    """Boot-time cleanup of the statuses a dead process left behind.

    The WS route writes ``recording`` after the gate opens and writes
    ``paused`` in its own ``finally`` -- so a restart or a dropped socket
    removes exactly the code that would have corrected the row. The same
    restart deletes the in-memory job registry that backs a ``processing``
    status, leaving ``/status`` to answer idle for a row that still claims
    a note is being written.

    Every status this boot can prove dead is rewritten, vault-wide:

    - ``recording`` -> ``paused``. No socket exists to resume; Start on a
      paused session is the ordinary way back into it, and the first read
      after this will not have to repair it again.
    - ``processing`` -> ``error``. A note job that was mid-window cannot be
      continued, its segments are still unconsumed, and the next Update now
      reads them; the label says the honest thing instead of a stale
      Updating note.

    Boot-only by design: no gate can be open while the lifespan is still
    starting, so there is no per-user question to ask and no lock to hold.
    """
    report = {"recordingReset": 0, "processingReset": 0}
    try:
        driver = _require_driver()
    except Exception as exc:  # noqa: BLE001
        logger.warning("live notes: graph unavailable at boot -- dead session "
                       "statuses not reset: %s", exc)
        return {**report, "ok": False}
    with driver.session() as s:
        row = s.run(
            "MATCH (t:Transcription) WHERE t.status = 'recording' "
            "SET t.status = 'paused' RETURN count(t) AS n").single()
        report["recordingReset"] = int(row["n"] or 0) if row else 0
        row = s.run(
            "MATCH (t:Transcription) WHERE t.status = 'processing' "
            "SET t.status = 'error' RETURN count(t) AS n").single()
        report["processingReset"] = int(row["n"] or 0) if row else 0
    if report["recordingReset"] or report["processingReset"]:
        logger.warning(
            "live notes: boot reset %s dead session status(es) "
            "(recording->paused: %s, processing->error: %s) -- from before "
            "the restart",
            report["recordingReset"] + report["processingReset"],
            report["recordingReset"], report["processingReset"])
    return {**report, "ok": True}


def _preflight_prompt(transcription: dict, note, segments: list,
                      referenced: list, candidates: list,
                      rebuilding: bool = False,
                      superseded: Optional[list] = None) -> dict:
    """Compute the first window's prompt and budget before any job starts.

    The refusal has to happen on the request, not inside the task: a prompt too
    large for the context window is a `400` naming the segment count and the
    estimate, and a background job can only report it as an error after the
    user has already been told the pause was accepted.
    """
    working = note
    if rebuilding:
        working = {"name": (note or {}).get("name") or "",
                   "text": ""}
    template_id = str(transcription.get("noteTemplate") or "").strip() or None
    template_text = note_template_instructions(template_id) if template_id else ""
    prompt = build_live_prompt(
        working, segments, referenced, candidates,
        client=transcription.get("clientName") or "",
        context=transcription.get("contextName") or "",
        language=transcription.get("language") or "",
        template_instructions=template_text,
        superseded=superseded,
    )
    budget = live_output_budget(len(prompt))
    if not budget["ok"]:
        raise LiveNoteTooLong(
            f"{len(segments)} segment(s) do not fit the live note window: "
            f"{budget['reason']}"
        )
    return budget


def _dirty_reconstructable_segments(transcription_id: str,
                                     user_id: str) -> list:
    """Raw segments still awaiting reconstruction, ignoring blank rows."""
    dirty = db_list_reconstructable_segments(transcription_id, user_id)
    return [
        segment for segment in (dirty or [])
        if str(segment.get("text") or "").strip()
    ]


def start_note_job(transcription_id: str, user_id: str,
                   mode: str = "unconsumed",
                   force: bool = False) -> Optional[dict]:
    """Start a summarise/rebuild job and return its status immediately.

    ``mode="unconsumed"`` is what a pause asks for: add the reconstructed
    speech since the last note update. ``mode="all"`` rebuilds the running note
    in place from every reconstructed block; when every block is already noted
    the rebuild returns an ``up_to_date`` job instead, unless ``force`` asks
    for a deliberate regenerate. Both are background tasks; the caller polls
    `note_job_status`.
    """
    if mode not in ("unconsumed", "all"):
        raise ValueError("mode must be 'unconsumed' or 'all'")
    transcription = db_get_transcription(transcription_id, user_id)
    if not transcription:
        return None

    if LIVE_GATE.is_recording(user_id):
        raise RecordingActiveError(
            "Note updates run when the recording is paused.")

    with _JOB_LOCK:
        current = _NOTE_JOBS.get(transcription_id)
        if current and current.get("userId") == user_id \
                and current.get("status") in ("queued", "running"):
            return _job_public(current)

    dirty = _dirty_reconstructable_segments(transcription_id, user_id)
    if dirty:
        raise TranscriptReconstructionPending(
            "Transcript reconstruction is still pending; wait for it to "
            "finish before updating the note.")

    note = db_get_note_for_transcription(transcription_id, user_id)
    blocks = db_list_transcript_blocks(
        transcription_id, user_id,
        only_unnoted=(mode == "unconsumed"),
    )
    segments = blocks_to_note_segments(blocks)
    rebuilding = mode == "all"
    superseded = []
    if not rebuilding:
        get_changes = globals().get("db_get_transcript_note_changes")
        if callable(get_changes):
            try:
                superseded = get_changes(transcription_id, user_id) or []
            except Exception as exc:  # noqa: BLE001 -- best effort snapshot
                logger.warning(
                    "live notes: could not read pending note corrections "
                    "for %s: %s", transcription_id, exc)
    if not segments and not superseded:
        raise ValueError(
            "There is no transcript speech to summarise yet."
            if mode == "unconsumed" else
            "This transcription has no transcript blocks to rebuild from."
        )

    # After the dirty-block check above: a dirty block means reconstruction may
    # still change the transcript, so "every block noted" is not trustworthy
    # yet. A note-less (or textless) transcription never skips: there is
    # nothing to keep. A positive noted revision is required because a legacy
    # block with both revisions absent reads as 0 == 0 without ever being noted.
    if (mode == "all" and not force and note
            and (note.get("text") or "").strip() and blocks
            and all(int(b.get("notedRevision") or 0) > 0
                    and int(b.get("notedRevision") or 0)
                    == int(b.get("modifiedRevision") or 0)
                    for b in blocks)):
        return _job_public({
            "transcriptionId": transcription_id,
            "userId": user_id,
            "mode": mode,
            "status": "up_to_date",
            "phase": "done",
            "noteId": note["id"],
            "changed": False,
        })

    referenced = [] if rebuilding else db_get_note_references(
        note["id"], user_id) if note else []
    windows = segment_windows(segments)
    first_window = windows[0] if windows else []
    candidates = db_note_fact_candidates(
        transcription_id, user_id,
        segments=first_window,
        referenced_ids=[item["id"] for item in referenced],
    )
    _preflight_prompt(transcription, note, first_window, referenced,
                      candidates, rebuilding=rebuilding,
                      superseded=superseded)

    job = {
        "transcriptionId": transcription_id,
        "userId": user_id,
        "mode": mode,
        "status": "queued",
        "phase": "queued",
        "generation": LIVE_GATE.current_generation(user_id),
        "baseStatus": transcription.get("status") or "idle",
        "noteId": note["id"] if note else None,
        "blocks": {},
        "superseded": list(superseded),
        "consumedSegments": 0,
        "consumedIds": [],
        "changed": False,
        "error": None,
        "createdAt": _now(),
        "startedAt": None,
        "finishedAt": None,
        "updatedAt": _now(),
        "recording": False,
        "tool": None,
        "toolCalls": 0,
    }
    _prune_jobs()
    with _JOB_LOCK:
        _NOTE_JOBS[transcription_id] = job
    # Announced before the task starts so a tab that opened between the POST
    # and the first `_set_job` still learns the job exists.
    _announce(job)
    from live_manager import _run_note_job
    job["task"] = asyncio.create_task(_run_note_job(job))
    return _job_public(job)


async def notify_live_segments_stored(transcription_id: str,
                                       user_id: str) -> bool:
    """Mark a transcription dirty and arm one debounce task.

    Returns False immediately when MEM_LIVE_BACKGROUND_SUMMARIZE is off.
    Otherwise schedules exactly one timer task per transcription while one is
    already pending, and returns True.
    """
    if not LIVE_BACKGROUND_SUMMARIZE:
        return False
    with _CONTINUOUS_LOCK:
        entry = _CONTINUOUS.get(transcription_id)
        if entry is None:
            entry = {"userId": user_id, "dirty": False, "timer": None}
            _CONTINUOUS[transcription_id] = entry
        else:
            entry["userId"] = user_id
        entry["dirty"] = True
        timer = entry.get("timer")
        if timer is not None and not timer.done():
            return True
        entry["timer"] = asyncio.create_task(
            _continuous_after_debounce(transcription_id, user_id)
        )
    return True


async def _continuous_after_debounce(transcription_id: str,
                                     user_id: str) -> None:
    """Wait LIVE_CONTINUOUS_DEBOUNCE_MS, clear timer, kick one job if dirty."""
    try:
        await asyncio.sleep(max(0, LIVE_CONTINUOUS_DEBOUNCE_MS) / 1000.0)
    finally:
        with _CONTINUOUS_LOCK:
            entry = _CONTINUOUS.get(transcription_id)
            if entry is not None \
                    and entry.get("timer") is asyncio.current_task():
                entry["timer"] = None
    _kick_continuous_job(transcription_id, user_id)


def _kick_continuous_job(transcription_id: str, user_id: str) -> None:
    """Start one transcript job if dirty and no job is active.

    If a queued/running job already exists, leave dirty=True so the job's
    finally hook schedules the next pass. Otherwise clear dirty before calling
    start_transcript_job: a failed start is logged and stays cleared, so the next
    stored segment (which marks it dirty again) retries. Catch/log ValueError
    (no speech), LiveNoteTooLong, and unexpected errors so a bad segment cannot
    crash the writer loop.
    """
    with _CONTINUOUS_LOCK:
        entry = _CONTINUOUS.get(transcription_id)
        if not entry or not entry.get("dirty") \
                or entry.get("userId") != user_id:
            return
    with _JOB_LOCK:
        current = _TRANSCRIPT_JOBS.get(transcription_id)
        if current and current.get("userId") == user_id \
                and current.get("status") in ("queued", "running"):
            return
        note_job = _NOTE_JOBS.get(transcription_id)
        if note_job and note_job.get("userId") == user_id \
                and note_job.get("status") in ("queued", "running"):
            return
    with _CONTINUOUS_LOCK:
        entry = _CONTINUOUS.get(transcription_id)
        if not entry or not entry.get("dirty") \
                or entry.get("userId") != user_id:
            return
        entry["dirty"] = False
    try:
        start_transcript_job(transcription_id, user_id)
    except ValueError as exc:
        logger.warning(
            "live transcript: continuous transcript job skipped for %s: %s",
            transcription_id, exc,
        )
    except LiveNoteTooLong as exc:
        logger.warning(
            "live transcript: continuous transcript job refused for %s: %s",
            transcription_id, exc,
        )
    except Exception as exc:  # noqa: BLE001 -- must not crash the writer loop
        logger.warning(
            "live transcript: continuous transcript job could not start for %s: %s",
            transcription_id, exc,
        )


def _schedule_continuous_if_dirty(transcription_id: str,
                                  user_id: str) -> None:
    """Arm the debounce timer when dirty (called from job finally hooks)."""
    if not LIVE_BACKGROUND_SUMMARIZE:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    with _CONTINUOUS_LOCK:
        entry = _CONTINUOUS.get(transcription_id)
        if not entry or not entry.get("dirty") \
                or entry.get("userId") != user_id:
            return
        timer = entry.get("timer")
        if timer is not None and not timer.done():
            return
        entry["timer"] = loop.create_task(
            _continuous_after_debounce(transcription_id, user_id)
        )


def clear_continuous_state(transcription_id: str) -> None:
    """Drop continuous scheduling state and cancel any pending debounce timer."""
    with _CONTINUOUS_LOCK:
        entry = _CONTINUOUS.pop(transcription_id, None)
        timer = entry.get("timer") if entry else None
        if timer is not None and not timer.done():
            timer.cancel()


def clear_pause_pipeline_state(transcription_id: str) -> None:
    """Drop a scheduled/pending pause pipeline and cancel its task."""
    with _PAUSE_PIPELINES_LOCK:
        entry = _PAUSE_PIPELINES.pop(transcription_id, None)
    task = entry.get("task") if entry else None
    if task is not None and not task.done():
        task.cancel()


async def _run_pause_pipeline(transcription_id: str, user_id: str,
                              mode: str) -> None:
    """Reconstruct pending speech, then update the note from blocks.

    Never holds the per-user lock while awaiting a transcript or note job: the
    jobs acquire that lock themselves. Reconstruction failures or deferrals
    abort the note stage so missing speech is never summarised.
    """
    current_task = asyncio.current_task()
    try:
        while True:
            abort = False
            with _JOB_LOCK:
                active = _TRANSCRIPT_JOBS.get(transcription_id)
                active_status = (
                    active.get("status")
                    if active and active.get("userId") == user_id
                    else None
                )
                active_task = (
                    active.get("task")
                    if active_status in ("queued", "running")
                    else None
                )
            if active_task is not None:
                try:
                    await asyncio.shield(active_task)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 -- status carries the error
                    pass
                with _JOB_LOCK:
                    active = _TRANSCRIPT_JOBS.get(transcription_id)
                    status = (
                        active.get("status")
                        if active and active.get("userId") == user_id
                        else None
                    )
                    error = active.get("error") if active else None
                if status in ("error", "deferred", "queued", "running"):
                    logger.warning(
                        "live transcript: pause pipeline skipped note after "
                        "transcript job %s for %s%s",
                        status, transcription_id,
                        f": {error}" if error else "",
                    )
                    abort = True
            elif active_status in ("queued", "running"):
                logger.warning(
                    "live transcript: pause pipeline skipped note while "
                    "transcript job for %s is %s",
                    transcription_id, active_status)
                abort = True

            if not abort:
                dirty = _dirty_reconstructable_segments(
                    transcription_id, user_id)
                if dirty:
                    # The pause pipeline owns this pass now; clear the
                    # continuous dirty flag so its finally-hook debounce does
                    # not try to start a second empty transcript job.
                    with _CONTINUOUS_LOCK:
                        continuous = _CONTINUOUS.get(transcription_id)
                        if continuous and continuous.get("userId") == user_id:
                            continuous["dirty"] = False
                    try:
                        start_transcript_job(transcription_id, user_id)
                    except (RecordingActiveError, ValueError,
                            LiveNoteTooLong) as exc:
                        logger.warning(
                            "live transcript: pause pipeline could not "
                            "reconstruct %s: %s", transcription_id, exc)
                        abort = True
                    except Exception as exc:  # noqa: BLE001 -- log and abort
                        logger.warning(
                            "live transcript: pause pipeline reconstruction "
                            "start failed for %s: %s", transcription_id, exc)
                        abort = True
                    else:
                        with _JOB_LOCK:
                            job = _TRANSCRIPT_JOBS.get(transcription_id)
                            task = (
                                job.get("task")
                                if job and job.get("userId") == user_id
                                else None
                            )
                        if task is not None:
                            try:
                                await asyncio.shield(task)
                            except asyncio.CancelledError:
                                raise
                            except Exception:  # noqa: BLE001
                                pass
                        with _JOB_LOCK:
                            job = _TRANSCRIPT_JOBS.get(transcription_id)
                            status = (
                                job.get("status")
                                if job and job.get("userId") == user_id
                                else None
                            )
                            error = job.get("error") if job else None
                        if status in ("error", "deferred", "queued",
                                      "running"):
                            logger.warning(
                                "live transcript: pause pipeline skipped note "
                                "after transcript job %s for %s%s",
                                status, transcription_id,
                                f": {error}" if error else "",
                            )
                            abort = True

            if not abort:
                blocks = db_list_transcript_blocks(
                    transcription_id, user_id,
                    only_unnoted=(mode == "unconsumed"))
                pending_changes = []
                if mode != "all":
                    get_changes = globals().get(
                        "db_get_transcript_note_changes")
                    if callable(get_changes):
                        try:
                            pending_changes = get_changes(
                                transcription_id, user_id) or []
                        except Exception:  # noqa: BLE001 -- best effort
                            pending_changes = []
                if not blocks and not pending_changes:
                    logger.info(
                        "live transcript: pause pipeline found no unnoted "
                        "transcript blocks for %s", transcription_id)
                else:
                    try:
                        start_note_job(transcription_id, user_id, mode)
                    except ValueError as exc:
                        logger.info(
                            "live transcript: pause pipeline note skipped "
                            "for %s: %s", transcription_id, exc)
                    except (RecordingActiveError,
                            TranscriptReconstructionPending) as exc:
                        logger.warning(
                            "live transcript: pause pipeline note skipped "
                            "for %s: %s", transcription_id, exc)
                    except Exception as exc:  # noqa: BLE001 -- log and finish
                        logger.warning(
                            "live transcript: pause pipeline note could not "
                            "start for %s: %s", transcription_id, exc)
                    else:
                        with _JOB_LOCK:
                            note_job = _NOTE_JOBS.get(transcription_id)
                            note_task = (
                                note_job.get("task")
                                if note_job
                                and note_job.get("userId") == user_id
                                else None
                            )
                        if note_task is not None:
                            try:
                                await asyncio.shield(note_task)
                            except asyncio.CancelledError:
                                raise
                            except Exception:  # noqa: BLE001
                                pass

            with _PAUSE_PIPELINES_LOCK:
                entry = _PAUSE_PIPELINES.get(transcription_id)
                if entry is None or entry.get("task") is not current_task:
                    return
                pending = entry.get("pendingMode")
                if pending is None:
                    _PAUSE_PIPELINES.pop(transcription_id, None)
                    return
                entry["pendingMode"] = None
                mode = pending
    except asyncio.CancelledError:
        with _PAUSE_PIPELINES_LOCK:
            entry = _PAUSE_PIPELINES.get(transcription_id)
            if entry is not None and entry.get("task") is current_task:
                _PAUSE_PIPELINES.pop(transcription_id, None)
        logger.info("live transcript: pause pipeline cancelled for %s",
                    transcription_id)
    except Exception as exc:  # noqa: BLE001 -- background task must not leak
        with _PAUSE_PIPELINES_LOCK:
            entry = _PAUSE_PIPELINES.get(transcription_id)
            if entry is not None and entry.get("task") is current_task:
                _PAUSE_PIPELINES.pop(transcription_id, None)
        logger.warning("live transcript: pause pipeline failed for %s: %s",
                       transcription_id, exc)


def schedule_note_pipeline(transcription_id: str, user_id: str,
                           mode: str = "unconsumed") -> None:
    """Start the reconstruct-then-note pipeline in the background."""
    if mode not in ("unconsumed", "all"):
        raise ValueError("mode must be 'unconsumed' or 'all'")
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        with _PAUSE_PIPELINES_LOCK:
            entry = _PAUSE_PIPELINES.get(transcription_id)
            if entry is not None and entry.get("userId") == user_id:
                task = entry.get("task")
                if task is not None and not task.done():
                    pending = entry.get("pendingMode")
                    if pending == "all" or mode == "all":
                        entry["pendingMode"] = "all"
                    else:
                        entry["pendingMode"] = pending or mode
                    return
            task = loop.create_task(
                _run_pause_pipeline(transcription_id, user_id, mode))
            _PAUSE_PIPELINES[transcription_id] = {
                "userId": user_id,
                "task": task,
                "mode": mode,
                "pendingMode": None,
            }
    except Exception as exc:  # noqa: BLE001 -- socket teardown must survive
        logger.warning(
            "live transcript: could not schedule pause pipeline for %s: %s",
            transcription_id, exc)


def schedule_pause_pipeline(transcription_id: str, user_id: str) -> None:
    """Schedule reconstruction-then-incremental-note after a pause/stop."""
    schedule_note_pipeline(transcription_id, user_id, "unconsumed")


def regenerate_transcript(transcription_id: str, user_id: str) -> Optional[dict]:
    """Redo the transcript from every raw segment, then rebuild the note once.

    What **Update now** means: the reconstructed text is regenerated from raw
    evidence and the note is rebuilt from the new blocks once, by the same
    reconstruct-then-note pipeline a pause runs. The rebuild mode matters:
    every segment is dirty, so every block is reopened, and an incremental
    pass would rewrite the whole note once per block. Returns a
    note-job-shaped payload, or None when the transcription is unknown.
    """
    transcription = db_get_transcription(transcription_id, user_id)
    if not transcription:
        return None
    if LIVE_GATE.is_recording(user_id):
        raise RecordingActiveError(
            "Transcript regeneration runs when the recording is paused.")
    marked = db_mark_all_segments_dirty(transcription_id, user_id)
    logger.info("live transcript: regenerating %s from %s raw segment(s)",
                transcription_id, marked)
    schedule_note_pipeline(transcription_id, user_id, "all")
    return {
        "transcriptionId": transcription_id,
        "mode": "all",
        "status": "queued",
        "phase": "queued",
        "consumedSegments": 0,
        "changed": False,
        "error": None,
        "noteId": transcription.get("noteId"),
        "startedAt": None,
        "finishedAt": None,
        "recording": False,
        "markedSegments": marked,
    }


def note_job_status(transcription_id: str, user_id: str) -> Optional[dict]:
    """Current job status, or an idle status when none has run this boot."""
    transcription = db_get_transcription(transcription_id, user_id)
    if not transcription:
        return None
    with _JOB_LOCK:
        job = _NOTE_JOBS.get(transcription_id)
        if job and job.get("userId") == user_id:
            return _job_public(job)
    return {
        "transcriptionId": transcription_id,
        "status": "idle",
        "phase": None,
        "mode": None,
        "noteId": transcription.get("noteId"),
        "consumedSegments": 0,
        "changed": False,
        "error": None,
        "startedAt": None,
        "finishedAt": None,
        "recording": LIVE_GATE.is_recording(user_id),
    }


def transcript_job_active(transcription_id: str, user_id: str) -> bool:
    """True while a reconstruction job is queued or running for this user."""
    with _JOB_LOCK:
        job = _TRANSCRIPT_JOBS.get(transcription_id)
        return bool(
            job
            and job.get("userId") == user_id
            and job.get("status") in ("queued", "running")
        )


def transcription_mutation_busy(transcription_id: str,
                                user_id: str) -> Optional[str]:
    """Conflict message when a raw-segment mutation must wait for live work.

    Raw edits/deletes serialize against transcript commits, note jobs and a
    queued pause pipeline so invalidation cannot race a block writer.
    """
    if transcript_job_active(transcription_id, user_id):
        return ("A transcript reconstruction is running. "
                "Wait for it to finish before editing segments.")
    with _JOB_LOCK:
        note_job = _NOTE_JOBS.get(transcription_id)
        if note_job and note_job.get("userId") == user_id \
                and note_job.get("status") in ("queued", "running"):
            return ("A note update is running. "
                    "Wait for it to finish before editing segments.")
    with _PAUSE_PIPELINES_LOCK:
        entry = _PAUSE_PIPELINES.get(transcription_id)
        if entry and entry.get("userId") == user_id:
            task = entry.get("task")
            if task is None or not task.done():
                return ("A note update is running. "
                        "Wait for it to finish before editing segments.")
    return None


def transcript_jobs_active_for_client(user_id: str, client_id: str) -> bool:
    """True when any transcription for this client has an active transcript job."""
    if not (user_id or "").strip() or not (client_id or "").strip():
        return False
    with _JOB_LOCK:
        active_ids = {
            transcription_id
            for transcription_id, job in _TRANSCRIPT_JOBS.items()
            if job
            and job.get("userId") == user_id
            and job.get("status") in ("queued", "running")
        }
    if not active_ids:
        return False
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (t:Transcription {userId: $userId, clientId: $clientId})
            RETURN t.id AS id
            """,
            userId=user_id, clientId=client_id,
        ).data() or []
    return any(row.get("id") in active_ids for row in rows)


def live_work_busy_for_client(user_id: str,
                              client_id: str) -> Optional[str]:
    """Conflict message when a note job or pause pipeline is active for a client."""
    if not (user_id or "").strip() or not (client_id or "").strip():
        return None
    with _JOB_LOCK:
        note_ids = {
            tid for tid, job in _NOTE_JOBS.items()
            if job and job.get("userId") == user_id
            and job.get("status") in ("queued", "running")
        }
    with _PAUSE_PIPELINES_LOCK:
        for tid, entry in _PAUSE_PIPELINES.items():
            if entry and entry.get("userId") == user_id:
                task = entry.get("task")
                if task is None or not task.done():
                    note_ids.add(tid)
    if not note_ids:
        return None
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (t:Transcription {userId: $userId, clientId: $clientId})
            RETURN t.id AS id
            """,
            userId=user_id, clientId=client_id,
        ).data() or []
    if any(row.get("id") in note_ids for row in rows):
        return ("A note update is running for this client. Wait for it "
                "to finish before applying corrections.")
    return None


def _transcript_job_public(job: dict) -> dict:
    return {
        "transcriptionId": job.get("transcriptionId"),
        "status": job.get("status"),
        "phase": job.get("phase"),
        "revision": int(job.get("revision") or 0),
        "error": job.get("error"),
        "startedAt": job.get("startedAt"),
        "finishedAt": job.get("finishedAt"),
    }


async def _publish_transcript_job_event(user_id: str, payload: dict) -> None:
    """Put one transcript job snapshot on the event bus, never at the job's expense."""
    try:
        await publish_db_event(user_id, "live_transcript_job", payload)
    except Exception as exc:  # noqa: BLE001 -- a bus failure is not a job failure
        logger.warning(
            "live transcript: could not announce a job event: %s", exc)


def _announce_transcript(job: dict) -> None:
    """Tell open tabs that a transcript job changed state (fire and forget)."""
    payload = _transcript_job_public(job)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # no loop: a sync caller or a unit test
        return
    loop.create_task(_publish_transcript_job_event(
        job.get("userId") or "", payload))


def clear_transcript_job_state(transcription_id: str) -> None:
    """Cancel an active reconstruction task/timer and drop its state."""
    with _JOB_LOCK:
        job = _TRANSCRIPT_JOBS.pop(transcription_id, None)
        task = job.get("task") if job else None
        if job is not None:
            job["cleared"] = True
    if task is not None and not task.done():
        task.cancel()
    with _CONTINUOUS_LOCK:
        entry = _CONTINUOUS.pop(transcription_id, None)
        timer = entry.get("timer") if entry else None
    if timer is not None and not timer.done():
        timer.cancel()


def transcript_job_status(transcription_id: str,
                          user_id: str) -> Optional[dict]:
    """Current reconstruction job status, or idle when none ran this boot."""
    transcription = db_get_transcription(transcription_id, user_id)
    if not transcription:
        return None
    with _JOB_LOCK:
        job = _TRANSCRIPT_JOBS.get(transcription_id)
        if job and job.get("userId") == user_id:
            return _transcript_job_public(job)
    transcript = db_get_transcript(transcription_id, user_id) or {}
    return {
        "transcriptionId": transcription_id,
        "status": "idle",
        "phase": None,
        "revision": int(transcript.get("revision") or 0),
        "error": None,
        "startedAt": None,
        "finishedAt": None,
    }


def start_transcript_job(transcription_id: str,
                         user_id: str) -> Optional[dict]:
    """Start a background reconstruction job and return its status at once."""
    LIVE_GATE.assert_idle(user_id)
    with _JOB_LOCK:
        current = _TRANSCRIPT_JOBS.get(transcription_id)
        if current and current.get("userId") == user_id \
                and current.get("status") in ("queued", "running"):
            return _transcript_job_public(current)
    dirty = _dirty_reconstructable_segments(transcription_id, user_id)
    if not dirty:
        raise ValueError("There is no speech to reconstruct yet.")
    transcript = db_get_transcript(transcription_id, user_id) or {}
    job = {
        "transcriptionId": transcription_id,
        "userId": user_id,
        "status": "queued",
        "phase": "queued",
        "generation": LIVE_GATE.current_generation(user_id),
        "revision": int(transcript.get("revision") or 0),
        "error": None,
        "createdAt": _now(),
        "startedAt": None,
        "finishedAt": None,
        "updatedAt": _now(),
        "task": None,
    }
    with _JOB_LOCK:
        finished = [
            (current.get("finishedAt") or "", job_id, current)
            for job_id, current in _TRANSCRIPT_JOBS.items()
            if current.get("status") in ("done", "error", "deferred")
        ]
        if len(finished) > 50:
            finished.sort(key=lambda item: item[0])
            for _, job_id, _job in finished[:-50]:
                _TRANSCRIPT_JOBS.pop(job_id, None)
        _TRANSCRIPT_JOBS[transcription_id] = job
    _announce_transcript(job)
    from live_manager import _run_transcript_job
    job["task"] = asyncio.create_task(_run_transcript_job(job))
    return _transcript_job_public(job)
