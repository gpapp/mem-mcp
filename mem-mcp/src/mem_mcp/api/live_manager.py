"""live_manager.py – storage for Live notes transcriptions and their note links.

The raw transcript is a first-class record in Neo4j, not a Fact:

    (:Transcription)-[:HAS_SEGMENT]->(:TranscriptionSegment)

The note a transcription produces is an ordinary ``:Fact`` in category
``Notes``. It is written through ``db_add_memory`` / ``db_update_memory`` so it
is embedded, chunked, searchable, visible in Memories and backed up like every
other record. The links that make it a *live* note are one-way:

    (:Fact)-[:FROM_TRANSCRIPTION]->(:Transcription)
    (:Fact)-[:REFERENCES]->(:Fact)

``REFERENCES`` is written here rather than through ``db_link_facts`` because
that helper creates a Fact↔Fact relationship in both directions, and a note
referencing a fact is not the same statement as that fact referencing the note.
It would put the note on every referenced fact's card.

Raw transcripts are deliberately **not** written to Qdrant. A transcript is
large, is not a search target in its own right, and its value is in the note it
produces; indexing every segment would multiply the collection for no recall.

Nothing in this module imports ``fact_manager`` at module level: the note
deletion hook needs to call back into this file, and the two modules would form
a cycle. The one import is function-local, where it is needed.
"""

import asyncio
import copy
import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Optional

import httpx
import sessions as vault_sessions
from common import (
    ASR_WS_URL,
    LARGE_MODEL, LARGE_LLM_URL, LIVE_BACKGROUND_SUMMARIZE,
    SMALL_MODEL, SMALL_LLM_URL,
    get_neo4j, logger, publish_db_event,
)
from asr_corrections import apply_corrections, normalise_rule
from client_manager import _resolve_client_by_id, _resolve_context_by_id
from live_notes import (
    COMPACT_SYSTEM_PROMPT,
    STRUCTURE_SYSTEM_PROMPT,
    DEFAULT_NOTE_TEMPLATE,
    LIVE_FACT_LIMIT,
    LIVE_NOTE_MAX_CHARS,
    LIVE_CONTEXT_TOKENS,
    LIVE_SAMPLING,
    LIVE_SAMPLING_RETRY,
    LIVE_CONTINUOUS_DEBOUNCE_MS,
    LIVE_SYSTEM_PROMPT,
    GENERAL_NOTE_SYSTEM_PROMPT,
    note_system_prompt,
    note_tools,
    LIVE_TOOL_ROUNDS,
    LIVE_TOOLS,
    LIVE_WINDOW,
    LiveNoteError,
    LiveNoteTooLong,
    LivePriorityGate,
    RecordingActiveError,
    TranscriptReconstructionPending,
    append_note_block,
    asr_unload_url,
    assistant_note_turn,
    build_compaction_prompt,
    build_live_prompt,
    build_note_response_format,
    build_structure_prompt,
    is_repeat_abort,
    live_history_chars,
    live_output_budget,
    load_note_template,
    note_blocks,
    note_predict_cap,
    note_reference_fallback,
    note_structure_problem,
    parse_note_json,
    rank_fact_candidates,
    rebuild_window_chars,
    replace_note_block,
    strip_block_markers,
    segment_windows,
    template_instructions as note_template_instructions,
)
from live_transcript import (
    RECONSTRUCT_RESPONSE_FORMAT,
    RECONSTRUCT_SYSTEM_PROMPT,
    blocks_to_note_segments,
    build_reconstruct_response_format,
    build_reconstruct_prompt,
    parse_reconstruction_json,
    parse_reconstruction_result,
    render_reconstructed_text,
)
from llm_harness import LLMCall
from live_storage import (
    LIVE_LLM_MAX_INTERVAL_SEC,
    NOTE_CATEGORY,
    TRANSCRIPTION_STATUSES,
    _now,
    _require_driver,
    _stamp,
    db_append_segment,
    db_append_transcript_note_changes,
    db_clear_transcript_note_changes,
    db_clear_transcript_segment_consumption,
    db_commit_transcript_revision,
    db_create_transcription,
    db_delete_segment,
    db_delete_transcription,
    db_get_fact_body,
    db_get_note_for_transcription,
    db_get_note_references,
    db_get_transcript,
    db_get_transcript_note_changes,
    db_get_transcription,
    db_invalidate_transcript_segments,
    db_list_reconstructable_segments,
    db_list_segments,
    db_list_transcript_blocks,
    db_list_transcriptions,
    db_mark_all_segments_dirty,
    db_mark_segment_dirty,
    db_mark_segments_consumed,
    db_mark_transcript_blocks_noted,
    db_note_fact_candidates,
    db_set_note_references,
    db_set_note_transcription,
    db_set_segment_boundary,
    db_set_transcription_note_template,
    db_set_transcription_scope,
    db_transcription_state,
    db_update_open_segment,
    db_update_segment,
    db_update_transcription,
    release_note_segments,
)
from live_corrections import (
    db_apply_corrections_to_client,
    db_client_correction_rules,
    db_create_correction,
    db_delete_correction,
    db_list_corrections,
    db_preview_corrections,
    db_update_correction,
)
from live_jobs import (
    LIVE_GATE, _JOB_LOCK, _NOTE_JOBS, _TRANSCRIPT_JOBS, _NOTE_USER_LOCKS,
    _NOTE_LOCKS_GUARD, _TERMINAL_JOB_STATUSES, _NOTE_HISTORY, _HISTORY_LOCK,
    _CONTINUOUS, _CONTINUOUS_LOCK, _PAUSE_PIPELINES, _PAUSE_PIPELINES_LOCK,
    _note_fingerprint, _history_messages_for_job, _remember_note_history,
    clear_note_history, NoteJobDeferred, NoteJobBusy, _user_lock, _job_public,
    _publish_job_event, _announce, _prune_jobs, _still_current, _set_job,
    TOOL_ARGS_CHARS, _note_tool_call, _clear_tool_progress,
    _safe_transcription_status, _repair_stale_recording,
    repair_stale_recording_status, db_reset_dead_session_statuses,
    _preflight_prompt, _dirty_reconstructable_segments, start_note_job,
    notify_live_segments_stored, _continuous_after_debounce,
    _kick_continuous_job, _schedule_continuous_if_dirty,
    clear_continuous_state, clear_pause_pipeline_state, _run_pause_pipeline,
    schedule_note_pipeline, schedule_pause_pipeline, regenerate_transcript,
    note_job_status, transcript_job_active, transcription_mutation_busy,
    transcript_jobs_active_for_client, live_work_busy_for_client,
    _transcript_job_public, _publish_transcript_job_event,
    _announce_transcript, clear_transcript_job_state, transcript_job_status,
    start_transcript_job,
)


class TranscriptCommitConflict(LiveNoteError):
    """A reconstruction window lost its revision CAS race.

    A new ASR slice can invalidate a reconstructed block while the model is
    answering, bumping the transcript revision. The LLM result is then stale
    for the new revision, so the job re-runs the dirty pass against fresh
    state instead of surfacing the collision as an error.
    """


async def _run_transcript_job(job: dict) -> None:
    transcription_id = job["transcriptionId"]
    user_id = job["userId"]

    def _set_status(status=None, phase=None, error=None):
        with _JOB_LOCK:
            if job.get("cleared"):
                return
            if status is not None:
                job["status"] = status
            if phase is not None:
                job["phase"] = phase
            if error is not None:
                job["error"] = error
            job["updatedAt"] = _now()
            if status in ("done", "error", "deferred"):
                job["finishedAt"] = _now()
        _announce_transcript(job)

    try:
        async with _user_lock(user_id):
            if not _still_current(job):
                raise NoteJobDeferred(
                    "recording started while the transcript job was queued")
            job["generation"] = LIVE_GATE.current_generation(user_id)
            job["startedAt"] = job.get("startedAt") or _now()
            _set_status(status="running", phase="reconstructing")
            attempts = 3
            for attempt in range(attempts):
                try:
                    await _refresh_transcript(job)
                    break
                except TranscriptCommitConflict:
                    if attempt + 1 >= attempts:
                        raise
                    logger.info(
                        "live transcript: reconstruction commit conflicted "
                        "for %s; retrying against fresh transcript "
                        "(%d/%d)", transcription_id, attempt + 1, attempts)
                    with _JOB_LOCK:
                        job["phase"] = "reconstructing"
                        job["updatedAt"] = _now()
                    await asyncio.sleep(0)
            _set_status(status="done", phase="done")
    except asyncio.CancelledError:
        if not job.get("cleared"):
            _set_status(status="deferred", phase="deferred")
            logger.info(
                "live transcript: transcript job deferred by recording for %s",
                transcription_id)
    except (NoteJobDeferred, RecordingActiveError) as exc:
        _set_status(status="deferred", phase="deferred", error=str(exc))
    except (LiveNoteTooLong, LiveNoteError) as exc:
        logger.error("live transcript: transcript job failed for %s: %s",
                     transcription_id, exc)
        _set_status(status="error", phase="error", error=str(exc))
    except Exception as exc:  # noqa: BLE001 -- the job reports, never crashes the loop
        logger.error("live transcript: transcript job failed for %s: %s",
                     transcription_id, exc)
        _set_status(status="error", phase="error", error=str(exc))
    finally:
        job["task"] = None
        with _JOB_LOCK:
            if _TRANSCRIPT_JOBS.get(transcription_id) is job:
                job["updatedAt"] = _now()
        _schedule_continuous_if_dirty(transcription_id, user_id)


async def _refresh_transcript(job: dict) -> None:
    user_id = job["userId"]
    transcription_id = job["transcriptionId"]
    transcription = db_get_transcription(transcription_id, user_id) or {}
    language = transcription.get("language") or ""
    dirty = _dirty_reconstructable_segments(transcription_id, user_id)
    if not dirty:
        raise ValueError("There is no speech to reconstruct yet.")

    # Close windows on pause boundaries and character budget, and never merge
    # segments across a consumed/unconsumed state change: the first
    # reconstruction must be able to set notedRevision correctly per block.
    windows = []
    run = []
    run_state = None
    for segment in dirty:
        state = bool(segment.get("consumedBy"))
        if run and state != run_state:
            windows.extend(segment_windows(run))
            run = []
        run.append(segment)
        run_state = state
    if run:
        windows.extend(segment_windows(run))
    if not windows:
        raise ValueError("There is no speech to reconstruct yet.")

    window_index = 0
    total_windows = len(windows)
    for window in windows:
        window_index += 1
        if not _still_current(job):
            raise NoteJobDeferred("recording started between transcript windows")
        with _JOB_LOCK:
            job["phase"] = "reconstructing"
            job["updatedAt"] = _now()
        await asyncio.sleep(0)

        transcript = db_get_transcript(transcription_id, user_id)
        if transcript is None:
            raise ValueError("the transcription was deleted before the job ran")
        blocks = list(transcript.get("blocks") or [])
        current_revision = int(transcript.get("revision") or 0)
        window_fingerprint = {}
        for segment in window:
            sid = str(segment.get("id") or "").strip()
            if not sid:
                continue
            window_fingerprint[sid] = (
                str(segment.get("text") or "").strip(),
                float(segment.get("endSec") or 0.0),
                str(segment.get("speaker") or "").strip(),
            )
        window_ids = {
            str(segment.get("id") or "").strip()
            for segment in window if str(segment.get("id") or "").strip()
        }
        # Prior blocks that may be revised/merged: only the recent tail (two
        # blocks).  The small live model confuses prior-block numbers with raw
        # segment indexes when many priors are listed, so older blocks stay
        # read-only context instead.  Blocks intersecting this raw window are
        # already being replaced, so they are not prior context.
        eligible = []
        for existing in blocks:
            if not isinstance(existing, dict):
                continue
            source_ids = {
                str(sid).strip()
                for sid in (existing.get("sourceSegmentIds") or [])
                if str(sid).strip()
            }
            if source_ids & window_ids:
                continue
            if not str(existing.get("id") or "").strip():
                continue
            eligible.append(existing)
        editable_prior = eligible[-2:]
        # Do not send a long read-only previous transcript: the small live
        # model copied earlier sentences into new blocks as hallucinations.
        # The recent prior tail above is the only context it gets.
        prompt = build_reconstruct_prompt(
            "", window, prior_blocks=editable_prior, language=language)
        budget = live_output_budget(
            len(prompt) + len(RECONSTRUCT_SYSTEM_PROMPT), history_chars=0)
        if not budget["ok"]:
            raise LiveNoteTooLong(
                f"{len(window)} segment(s) do not fit the transcript window: "
                f"{budget['reason']}")
        job_label = (f"live_transcript {transcription_id} "
                     f"w{window_index}/{total_windows}")
        response_format = build_reconstruct_response_format(
            len(window), len(editable_prior))
        try:
            parsed_result = await _call_live_llm(
                job, prompt, RECONSTRUCT_SYSTEM_PROMPT, budget["budget"],
                parse=lambda raw, _window=window,
                _prior=editable_prior: parse_reconstruction_result(
                    raw, _window, prior_blocks=_prior),
                label=job_label,
                subject="transcript",
                response_format=response_format,
                model=SMALL_MODEL, base_url=SMALL_LLM_URL,
            )
        except LiveNoteError as exc:
            if not editable_prior:
                raise
            # The small live model can still get lost in the prior-block
            # fields after two attempts.  Retrying with only the dirty raw
            # window preserves reconstruction progress (and lets the pause
            # pipeline reach the note stage); prior blocks stay untouched.
            logger.warning(
                "live transcript: prior-aware reconstruction failed for %s "
                "(%s); retrying raw-only", transcription_id, exc)
            fallback_prompt = build_reconstruct_prompt(
                "", window, language=language)
            fallback_budget = live_output_budget(
                len(fallback_prompt) + len(RECONSTRUCT_SYSTEM_PROMPT),
                history_chars=0)
            if not fallback_budget["ok"]:
                raise LiveNoteTooLong(
                    f"{len(window)} segment(s) do not fit the transcript "
                    f"window: {fallback_budget['reason']}")
            parsed_result = await _call_live_llm(
                job, fallback_prompt, RECONSTRUCT_SYSTEM_PROMPT,
                fallback_budget["budget"],
                parse=lambda raw, _window=window: parse_reconstruction_result(
                    raw, _window, prior_blocks=[]),
                label=f"{job_label} raw-only",
                subject="transcript",
                response_format=build_reconstruct_response_format(
                    len(window), 0),
                model=SMALL_MODEL, base_url=SMALL_LLM_URL,
            )
        parsed = parsed_result.get("blocks") or []
        dropped_prior_ids = set(parsed_result.get("droppedBlockIds") or [])
        edited_prior_ids = set(parsed_result.get("editedBlockIds") or [])
        prior_by_id = {
            str(item.get("id") or "").strip(): item
            for item in editable_prior
            if str(item.get("id") or "").strip()
        }
        # Raw segments can receive a new ASR slice while the model answers.
        # Only unchanged segments may be stamped reconstructed; changed ones
        # stay dirty so the UI keeps appending them as pending raw text.
        current_segments = {
            str(segment.get("id") or "").strip(): (
                str(segment.get("text") or "").strip(),
                float(segment.get("endSec") or 0.0),
                str(segment.get("speaker") or "").strip(),
            )
            for segment in db_list_segments(transcription_id, user_id)
            if str(segment.get("id") or "").strip()
        }
        changed_ids = {
            sid for sid, fingerprint in window_fingerprint.items()
            if current_segments.get(sid) != fingerprint
        }
        window_segments = {}
        seq_by_id = {}
        for position, segment in enumerate(window):
            sid = str(segment.get("id") or "").strip()
            if not sid:
                continue
            window_segments[sid] = segment
            try:
                seq_by_id[sid] = int(segment.get("seq"))
            except (TypeError, ValueError):
                seq_by_id[sid] = position + 1
        window_ids = set(window_segments)
        output_source_ids = {
            str(sid).strip()
            for content in parsed
            for sid in (content.get("sourceSegmentIds") or [])
            if str(sid).strip()
        }
        unchanged_prior_contents = set()
        for content_index, content in enumerate(parsed):
            content_sources = {
                str(sid).strip()
                for sid in (content.get("sourceSegmentIds") or [])
                if str(sid).strip()
            }
            for block_id, existing in prior_by_id.items():
                if block_id in dropped_prior_ids or block_id in edited_prior_ids:
                    continue
                existing_sources = {
                    str(sid).strip()
                    for sid in (existing.get("sourceSegmentIds") or [])
                    if str(sid).strip()
                }
                if content_sources == existing_sources \
                        and str(content.get("text") or "").strip() \
                        == str(existing.get("text") or "").strip() \
                        and str(content.get("speaker") or "").strip() \
                        == str(existing.get("speaker") or "").strip():
                    unchanged_prior_contents.add(content_index)
        by_source = {}
        retained = []
        dropped = []
        for existing in blocks:
            if not isinstance(existing, dict):
                continue
            source_ids = [
                str(sid).strip()
                for sid in (existing.get("sourceSegmentIds") or [])
                if str(sid).strip()
            ]
            block_id = str(existing.get("id") or "").strip()
            intersects_window = bool(set(source_ids) & window_ids)
            explicit_drop = block_id in dropped_prior_ids
            edited_prior = block_id in edited_prior_ids
            if intersects_window or explicit_drop or edited_prior:
                if intersects_window or edited_prior:
                    for sid in source_ids:
                        by_source.setdefault(sid, existing)
                dropped.append(existing)
            else:
                retained.append(dict(existing))

        new_revision = current_revision + 1
        created = []
        for content_index, content in enumerate(parsed):
            if content_index in unchanged_prior_contents:
                continue
            source_ids = [
                str(sid) for sid in (content.get("sourceSegmentIds") or [])]
            source_segments = [
                window_segments[sid] for sid in source_ids
                if sid in window_segments
            ]
            reopens_existing = any(sid in by_source for sid in source_ids)
            if reopens_existing:
                noted_revision = 0
            elif source_segments and all(
                    bool(segment.get("consumedBy"))
                    for segment in source_segments):
                noted_revision = new_revision
            else:
                noted_revision = 0
            created.append({
                "id": str(uuid.uuid4()),
                "order": 0,
                "speaker": content.get("speaker") or "",
                "startSec": content.get("startSec", 0),
                "endSec": content.get("endSec", 0),
                "text": content.get("text") or "",
                "sourceSegmentIds": source_ids,
                "modifiedRevision": new_revision,
                "notedRevision": noted_revision,
            })

        def _block_seq(item):
            values = [
                seq_by_id.get(str(sid), 0)
                for sid in (item.get("sourceSegmentIds") or [])
            ]
            return min(values) if values else 0

        def _block_start(item):
            try:
                return float(item.get("startSec") or 0)
            except (TypeError, ValueError):
                return 0.0

        def _order_int(item):
            value = item.get("order")
            if value is None or isinstance(value, bool):
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        def _sort_key(item):
            return (
                _block_start(item), _block_seq(item),
                _order_int(item) if _order_int(item) is not None else 0,
            )

        created.sort(key=lambda item: (
            _block_start(item), _block_seq(item)))
        dropped_orders = sorted(
            order for order in (_order_int(item) for item in dropped)
            if order is not None
        )
        if dropped and len(dropped_orders) == len(dropped) \
                and len(created) == len(dropped):
            for item, order_value in zip(created, dropped_orders):
                item["order"] = order_value
            combined = retained + created
            combined.sort(key=_sort_key)
        elif dropped:
            combined = retained + created
            combined.sort(key=_sort_key)
            for position, item in enumerate(combined):
                item["order"] = position
        else:
            retained_orders = [
                order for order in (_order_int(item) for item in retained)
                if order is not None
            ]
            start_order = (max(retained_orders) + 1) if retained_orders else 0
            for offset, item in enumerate(created):
                item["order"] = start_order + offset
            combined = retained + created
            combined.sort(key=_sort_key)

        processed_source_ids = {
            str(sid).strip()
            for content in parsed
            for sid in (content.get("sourceSegmentIds") or [])
            if str(sid).strip()
        }
        mark_ids = []
        included_ids = []
        through_values = []
        for segment in window:
            sid = str(segment.get("id") or "").strip()
            if not sid or sid not in processed_source_ids:
                continue
            mark_ids.append(sid)
            if sid in changed_ids:
                continue
            included_ids.append(sid)
            try:
                through_values.append(int(segment.get("seq") or 0))
            except (TypeError, ValueError):
                through_values.append(0)
        through_seq = max(through_values) if through_values else 0
        source_texts = {
            sid: fingerprint[0]
            for sid, fingerprint in window_fingerprint.items()
        }
        committed = db_commit_transcript_revision(
            transcription_id, user_id, combined, mark_ids,
            through_seq=through_seq, base_revision=current_revision,
            source_texts=source_texts)
        if committed is None:
            raise TranscriptCommitConflict(
                "the transcript changed while committing a reconstruction window")
        if dropped:
            note_changes = []
            for existing in dropped:
                if not isinstance(existing, dict):
                    continue
                if int(existing.get("notedRevision") or 0) <= 0:
                    continue
                text = str(existing.get("text") or "").strip()
                if not text:
                    continue
                block_id = str(existing.get("id") or "").strip()
                source_ids = [
                    str(sid) for sid in (existing.get("sourceSegmentIds") or [])
                    if sid
                ]
                explicit_drop = (
                    block_id in dropped_prior_ids
                    and not (set(source_ids) & window_ids)
                )
                note_changes.append({
                    "blockId": block_id,
                    "speaker": str(existing.get("speaker") or ""),
                    "startSec": existing.get("startSec", 0),
                    "endSec": existing.get("endSec", 0),
                    "text": text,
                    "sourceSegmentIds": source_ids,
                    "action": "removed" if explicit_drop else "edited",
                })
            append_changes = globals().get("db_append_transcript_note_changes")
            if note_changes and callable(append_changes):
                try:
                    append_changes(transcription_id, user_id, note_changes)
                except Exception as exc:  # noqa: BLE001 -- commit succeeded
                    logger.warning(
                        "live transcript: could not record pending note "
                        "corrections for %s after commit: %s",
                        transcription_id, exc)
        if dropped:
            reopen_ids = []
            seen_reopen = set()
            for existing in dropped:
                for sid in (existing.get("sourceSegmentIds") or []):
                    sid = str(sid).strip()
                    if sid and sid not in seen_reopen:
                        seen_reopen.add(sid)
                        reopen_ids.append(sid)
            if reopen_ids:
                try:
                    db_clear_transcript_segment_consumption(
                        transcription_id, user_id, reopen_ids)
                except Exception as exc:  # noqa: BLE001 -- commit already succeeded
                    logger.warning(
                        "live transcript: could not clear note consumption "
                        "markers for %s after commit: %s",
                        transcription_id, exc)
        committed_revision = int(committed.get("revision") or 0)
        with _JOB_LOCK:
            job["revision"] = committed_revision
            job["updatedAt"] = _now()
        payload = {
            "transcriptionId": transcription_id,
            "transcript": {
                "text": committed.get("text") or "",
                "revision": committed_revision,
                "updatedAt": committed.get("updatedAt"),
                "throughSeq": int(committed.get("throughSeq") or 0),
            },
            "reconstructedSegmentIds": list(included_ids),
        }
        try:
            await publish_db_event(
                user_id, "live_transcript_updated", payload)
        except Exception as exc:  # noqa: BLE001 -- never fail a committed window
            logger.warning(
                "live transcript: could not publish transcript update for %s: %s",
                transcription_id, exc)


async def _call_live_llm(job: dict, prompt: str, system: str,
                         num_predict: int, parse=None, tools=None,
                         run_tool=None, refresh_prompt=None,
                         history_seed=None, label: str = "",
                         subject: str = "note", response_format=None,
                         model: str = None, base_url: str = None,
                         on_tool=None):
    """One model call whose LLM phase the priority gate can cancel.

    The cancellation hook is registered **only around this call** and cleared
    in `finally`. Registering it for the whole job would let audio tear down a
    commit halfway through, which is the one moment the graph and the vector
    store must not be interrupted.

    `parse` is applied to the answer **inside the retry loop**, and that
    placement is the point. A 2b model can answer with an unusable *non-empty*
    string -- production got 62 tokens of word salad ("Pro Ad, Access, At S An
    Ac...") for a JSON rewrite -- and parsing outside the loop turned that into a
    failure with no second attempt, while an empty answer got one. The retry is
    worth the same here: different sampling is the only thing that can change a
    degenerate decode.

    `LiveNoteTooLong` is deliberately **not** retried and is re-raised first: it
    is a *good* answer that is merely too long, and the caller handles it with
    the compaction pass. Retrying it would ask the same model to ignore its own
    instruction and produce the same length again.
    """
    async def _unload_asr():
        try:
            token = await asyncio.to_thread(vault_sessions.get_asr_token, job["userId"])
            if not token or not ASR_WS_URL:
                return
            url = asr_unload_url(ASR_WS_URL)
            if not url:
                return
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(url, headers={"X-API-Key": token})
            await asyncio.sleep(0.5)
        except Exception as exc:  # noqa: BLE001 -- best effort unload
            logger.warning("live notes: could not unload asr-mcp model: %s", exc)

    loop_task = asyncio.current_task()

    def _cancel():
        if loop_task is not None:
            loop_task.cancel()

    if not LIVE_GATE.register_llm_cancel(job["userId"], _cancel):
        raise NoteJobDeferred("recording started before the model call")

    last_error = None
    # What the messages below name: the model this call actually resolved to,
    # not the role the note pipeline is documented to use.
    label_model = model or SMALL_MODEL
    try:
        if not LIVE_BACKGROUND_SUMMARIZE:
            await _unload_asr()
        # Built inside the try: the cancel hook is already registered, so a
        # constructor failure must still reach the finally that clears it.
        call = LLMCall(
            prompt, system=system, model=model or SMALL_MODEL,
            base_url=SMALL_LLM_URL if base_url is None else base_url,
            options={"num_ctx": LIVE_CONTEXT_TOKENS},
            num_predict=max(1, int(num_predict)),
            tools=tools or None, run_tool=run_tool,
            refresh_prompt=refresh_prompt,
            response_format=response_format,
            history_seed=history_seed, label=label,
            on_tool=on_tool,
            max_rounds=max(0, LIVE_TOOL_ROUNDS),
            raise_tool_errors=(NoteJobDeferred, LiveNoteError),
        )
        # One retry, and only for the failures that are the DECODER rather than
        # the prompt:
        #
        # - Ollama's repetition abort ("token repeat limit reached"), where a
        #   greedy decode of a long Markdown rewrite re-emits the same run until
        #   the guard fires;
        # - an empty answer (`content:"" done_reason:"stop" eval_count:1`): the
        #   model loaded, read the prompt and emitted a single token. At
        #   temperature 0 that is a fixed point;
        # - an answer `parse` rejects (no JSON object, no note text).
        #
        # Anything else (timeout, missing model, HTTP error) propagates on the
        # first attempt, because being asked twice does not improve it.
        for attempt, sampling in enumerate((LIVE_SAMPLING, LIVE_SAMPLING_RETRY)):
            try:
                # A fresh conversation per attempt, rebuilt from the same
                # continuation seed: a retry that inherited the failed
                # attempt's tool turns would answer against a transcript of a
                # call that is not the one being judged. The harness keeps the
                # seed separate and copies it, so the caller's cached history
                # is never mutated - and the conversation id survives reset(),
                # which is what ties the retry to the call it replaces.
                call.reset()
                answer = await call.run(sampling)
            except RuntimeError as exc:
                if attempt or not is_repeat_abort(exc):
                    raise
                logger.warning(
                    f"live notes: {label_model} repeated itself and Ollama "
                    f"aborted the {subject} answer (attempt 1); retrying with a "
                    f"stronger repeat penalty -- {exc}"
                )
                continue
            if not answer or not answer.strip():
                last_error = LiveNoteError("the model returned an empty answer")
                logger.warning(
                    f"live notes: {label_model} answered with nothing (attempt "
                    f"{attempt + 1}, prompt_chars={len(prompt)})"
                )
                if attempt:
                    break
                continue
            if parse is None:
                return answer
            try:
                return parse(answer)
            except LiveNoteTooLong:
                raise
            except LiveNoteError as exc:
                last_error = exc
                if attempt:
                    break
                logger.warning(
                    f"live notes: {label_model} answered but the answer was not "
                    f"usable ({exc}) on attempt 1; retrying with temperature "
                    f"{LIVE_SAMPLING_RETRY['temperature']}"
                )
        raise LiveNoteError(
            f"{label_model} did not produce a usable answer twice. The last "
            f"reason: {last_error or 'no answer'}. The {subject} was not changed. "
            "Retry the update; the timing lines above say whether the model was "
            "slow (a prompt rate in the tens of tok/s is CPU inference: "
            "`docker exec ollama ollama ps` must say 100% GPU) or answering "
            "rubbish, which is what a model too small for this prompt looks "
            "like -- MEM_LARGE_MODEL selects a different one."
        )
    finally:
        LIVE_GATE.clear_llm_cancel(job["userId"], _cancel)


async def _compact_note(job: dict, note: dict, allowed_ids) -> dict:
    """One compaction pass for a note that would exceed the hard limit."""
    _set_job(job, phase="compacting")
    prompt = build_compaction_prompt(note)
    budget = live_output_budget(len(prompt))
    if not budget["ok"]:
        raise LiveNoteTooLong(
            "the note is over its limit and even its compaction prompt does "
            f"not fit: {budget['reason']}"
        )
    # Parsed inside the call so an unusable answer is retried with different
    # sampling. `max_chars` stays at the hard limit: a compaction that comes
    # back too long is a real answer this pass cannot use, and it is raised
    # rather than retried into the same length again.
    return await _call_live_llm(
        job, prompt, COMPACT_SYSTEM_PROMPT, budget["budget"],
        model=LARGE_MODEL, base_url=LARGE_LLM_URL,
        parse=lambda text: parse_note_json(
            text,
            allowed_ids,
            existing_ids=note.get("referencedFactIds") or [],
            max_chars=LIVE_NOTE_MAX_CHARS,
        ),
    )


async def _reformat_note(job: dict, note: dict, allowed_ids) -> dict:
    """One re-formatting pass for a note that came back as a single block.

    The prompt asks for Markdown paragraphs and the model answers one block of
    prose anyway -- a production note was 1023 characters with no newline in
    it, which renders as a wall no matter that the dashboard uses
    `marked.parse`. The pass is given the note **alone**, not the transcript,
    and is told to change no facts: a formatting failure must not become a
    content rewrite.

    The original comes back when the repair does not take. A note that is a
    wall is still worth reading; a note that lost a decision is not, and this
    pass has no way to prove it kept one.
    """
    _set_job(job, phase="formatting")
    prompt = build_structure_prompt(note)
    budget = live_output_budget(len(prompt))
    if not budget["ok"]:
        return note
    try:
        repaired = await _call_live_llm(
            job, prompt, STRUCTURE_SYSTEM_PROMPT, budget["budget"],
            model=LARGE_MODEL, base_url=LARGE_LLM_URL,
            parse=lambda text: parse_note_json(
                text,
                allowed_ids,
                existing_ids=note.get("referencedFactIds") or [],
            ),
        )
    except LiveNoteTooLong:
        # A re-format that grew past the limit is a rewrite, not a re-format.
        return note
    except LiveNoteError as exc:
        logger.warning("live notes: re-formatting the note failed: %s", exc)
        return note
    def _content_tokens(value):
        tokens = set()
        for raw_token in str(value or "").lower().split():
            token = raw_token.strip(".,;:!?()[]{}<>\"'…-—")
            if len(token) >= 3:
                tokens.add(token)
        return tokens

    source_tokens = _content_tokens(note.get("text"))
    if source_tokens:
        kept = source_tokens & _content_tokens(repaired.get("text"))
        kept_ratio = len(kept) / len(source_tokens)
        if kept_ratio < 0.85:
            logger.warning(
                f"live notes: re-formatted note lost content "
                f"({len(kept)}/{len(source_tokens)} words kept); "
                "keeping the original"
            )
            return note
    if note_structure_problem(repaired["text"]):
        logger.warning(
            "live notes: the re-formatted note is still a single block; "
            "keeping the original"
        )
        return note
    return repaired


def _note_update_payload(transcription_id: str, note_id: str, note: dict,
                         references: list, segment_ids: list) -> dict:
    return {
        "transcriptionId": transcription_id,
        "note": {
            "id": note_id,
            "name": note.get("title") or note.get("name") or "Live notes",
            "text": note.get("text") or "",
            "references": list(references or []),
        },
        "segmentIds": [str(sid) for sid in (segment_ids or [])],
    }


async def _commit_note_window(job: dict, note: dict, note_id,
                              segment_ids: list, block_revisions=None) -> dict:
    """Write one window's note, references and consumption marker.

    The generation check is the first statement, not an earlier guard: between
    the last LLM answer and this call the user may have pressed Start, and a
    commit begun after that would write a note while the microphone is open.
    Once the check passes the caller shields this function; audio starting
    mid-write is allowed to wait rather than tear a cross-store write apart.
    """
    if not _still_current(job):
        raise NoteJobDeferred("recording started before the note commit")
    if LIVE_GATE.blocks_work(job["userId"]):
        raise NoteJobDeferred("recording is active")

    # Function-local because fact_manager imports this module's deletion hook.
    from fact_manager import db_add_memory, db_update_memory

    user_id = job["userId"]
    transcription_id = job["transcriptionId"]
    transcription = db_get_transcription(transcription_id, user_id) or {}
    consumed_ids = list(dict.fromkeys(
        list(job.get("consumedIds") or []) + [str(sid) for sid in segment_ids]
    ))
    metadata = {
        "source": "live_notes",
        "transcriptionId": transcription_id,
        "segmentIds": consumed_ids,
        "live": True,
    }

    writable_id = note_id
    created = False
    if writable_id:
        ok = await db_update_memory(
            writable_id, note["title"], note["text"], None, user_id,
            metadata=metadata,
        )
        if not ok:
            # The note was deleted between windows. The next write recreates
            # it rather than failing the rest of the transcript.
            logger.info("live notes: note %s vanished during job; recreating",
                        writable_id)
            writable_id = None
    if not writable_id:
        writable_id = await db_add_memory(
            note["text"], NOTE_CATEGORY, user_id,
            metadata=metadata,
            name=note["title"],
            client_id=transcription.get("clientId"),
            context_id=transcription.get("contextId"),
        )
        created = True
    db_set_note_transcription(writable_id, transcription_id, user_id)
    db_set_note_references(
        writable_id, note.get("referencedFactIds") or [], user_id,
    )
    marked = db_mark_segments_consumed(
        transcription_id, segment_ids, writable_id, user_id,
    )
    if block_revisions:
        db_mark_transcript_blocks_noted(
            transcription_id, user_id, block_revisions,
        )
    # The note is an ordinary fact, and every other write of one is announced
    # so an open Memories or Diary tab can refetch it. This commit happens in a
    # background job rather than in a GUI handler, so nothing else would.
    try:
        await publish_db_event(user_id, "memory_changed", {
            "action": "add" if created else "update",
            "id": writable_id,
            "source": "live_notes",
        })
    except Exception as exc:  # noqa: BLE001 -- the note is already written
        logger.warning("live notes: could not announce note %s: %s",
                       writable_id, exc)
    # The note snapshot itself, so the open Live panel can replace the text in
    # place while continuous updates keep arriving. References are read back
    # after replacement so the payload matches what the graph now holds; the
    # entire snapshot path is guarded because the commit above is final and a
    # read or publish failure must not report the job as failed.
    try:
        try:
            references = db_get_note_references(writable_id, user_id)
        except Exception as exc:  # noqa: BLE001 -- the note is already written
            logger.warning(
                "live notes: could not read references for note %s: %s",
                writable_id, exc,
            )
            references = []
        await publish_db_event(
            user_id, "live_note_updated",
            _note_update_payload(
                transcription_id, writable_id, note, references, segment_ids,
            ),
        )
    except Exception as exc:  # noqa: BLE001 -- the note is already written
        logger.warning("live notes: could not push note update for %s: %s",
                       writable_id, exc)
    return {"noteId": writable_id, "marked": int(marked or 0)}


async def _refresh_note(job: dict) -> None:
    """Run the sequential windows, committing each as it completes."""
    user_id = job["userId"]
    transcription_id = job["transcriptionId"]
    transcription = db_get_transcription(transcription_id, user_id)
    if not transcription:
        raise ValueError("the transcription was deleted before the job ran")

    client_name = transcription.get("clientName") or ""
    context_name = transcription.get("contextName") or ""
    general_note = not (str(client_name).strip() or str(context_name).strip())
    template_id = str(transcription.get("noteTemplate") or "").strip() or None
    template_text = note_template_instructions(template_id) if template_id else ""
    if template_id and not template_text:
        template_id = None  # unknown stored value -> fall back to model selection
    template_state = {"id": template_id, "text": template_text}
    system_prompt = note_system_prompt(client_name, context_name, template_state["text"])
    existing = db_get_note_for_transcription(transcription_id, user_id)
    rebuilding = job["mode"] == "all"
    if rebuilding:
        # A rebuild starts from the whole transcript, never from an earlier
        # conversation. Drop the continuation cache so a stale seed cannot
        # resurface in a later incremental job either.
        clear_note_history(transcription_id)
    note_id = existing["id"] if existing else None
    if rebuilding:
        superseded = []
    elif "superseded" in job:
        superseded = list(job.get("superseded") or [])
    else:
        superseded = []
        get_changes = globals().get("db_get_transcript_note_changes")
        if callable(get_changes):
            try:
                superseded = get_changes(transcription_id, user_id) or []
            except Exception:  # noqa: BLE001 -- best effort snapshot
                superseded = []

    if rebuilding and note_id:
        # Rebuild-in-place releases the old consumption markers before the
        # first window. If the job fails halfway, the unprocessed segments are
        # eligible again instead of pointing at note text that no longer
        # contains them.
        release_note_segments(note_id, user_id)
        referenced = []
        working = {"name": (existing or {}).get("name") or "", "text": ""}
    else:
        referenced = db_get_note_references(note_id, user_id) if note_id else []
        working = ({"name": existing.get("name") or "",
                    "text": existing.get("text") or ""} if existing else None)

    history = _history_messages_for_job(
        transcription_id, user_id, transcription, existing, referenced,
        rebuilding,
    )

    blocks = db_list_transcript_blocks(
        transcription_id, user_id, only_unnoted=not rebuilding,
    )
    block_map = {}
    for item in blocks or []:
        if not isinstance(item, dict):
            continue
        block_id = str(item.get("id") or "").strip()
        if not block_id:
            continue
        block_map[block_id] = {
            "sourceSegmentIds": [
                str(sid) for sid in (item.get("sourceSegmentIds") or [])
                if sid
            ],
            "modifiedRevision": int(item.get("modifiedRevision") or 0),
        }
    job["blocks"] = block_map
    segments = blocks_to_note_segments(blocks)

    def _note_windows(items):
        # A rebuild packs by size and ignores block boundaries: every block
        # ends on one, so honouring them means one call per block. An
        # incremental note keeps the pause-based windows it has always had.
        if rebuilding:
            return segment_windows(items, window=rebuild_window_chars(),
                                   close_on_boundary=False)
        return segment_windows(items)

    if general_note and segments:
        total_chars = sum(
            len(str(seg.get("text") or "")) for seg in segments)
        if total_chars <= max(int(LIVE_WINDOW) * 2, 12000):
            windows = [segments]
        else:
            windows = _note_windows(segments)
    else:
        windows = _note_windows(segments)
    if not windows and superseded:
        # A deletion can reopen the note without leaving any unnoted speech;
        # the correction pass still needs one model turn to remove the section.
        windows = [[]]
    if not windows:
        raise ValueError("there is no speech to summarise")

    if not template_state["id"]:
        async def _select_template_tool(name, args, _allowed=None):
            if name != "load_note_template":
                return f"unknown tool: {name}"
            try:
                spec = load_note_template(args.get("templateId"))
            except Exception as exc:
                return str(exc)
            tid = spec["templateId"]
            template_state["id"] = tid
            template_state["text"] = spec.get("instructions") or ""
            try:
                await asyncio.to_thread(
                    db_set_transcription_note_template,
                    transcription_id, user_id, tid,
                )
            except Exception as exc:
                logger.warning("live notes: could not persist template %s for %s: %s", tid, transcription_id, exc)
            return f"Template loaded: {spec.get('label') or tid}."
        try:
            await _call_live_llm(
                job,
                "Select the best note template for this recording. "
                "Call load_note_template now.",
                "Select a note template. You MUST call load_note_template. "
                "Do not write the note.",
                256,
                model=LARGE_MODEL, base_url=LARGE_LLM_URL,
                tools=note_tools(include_fact_tools=False, include_template_tool=True),
                run_tool=_select_template_tool,
                on_tool=lambda name, args, result: _note_tool_call(job, name, args, result),
                label=f"live_note_template {transcription_id}",
                subject="template selection",
            )
        except Exception as exc:
            logger.warning("live notes: template selection pass failed for %s: %s", transcription_id, exc)
        if not template_state["id"]:
            template_state["id"] = DEFAULT_NOTE_TEMPLATE
            template_state["text"] = note_template_instructions(DEFAULT_NOTE_TEMPLATE)
            try:
                await asyncio.to_thread(
                    db_set_transcription_note_template,
                    transcription_id, user_id, DEFAULT_NOTE_TEMPLATE,
                )
            except Exception:
                pass
            logger.warning("live notes: model did not select a template for %s; defaulted to %s", transcription_id, DEFAULT_NOTE_TEMPLATE)
        system_prompt = note_system_prompt(client_name, context_name, template_state["text"])

    window_index = 0
    for window in windows:
        window_index += 1
        # Announce the window that is starting: a rebuild can take minutes per
        # window and the job payload is the only progress the dashboard sees.
        job["window"] = window_index
        job["windows"] = len(windows)
        _clear_tool_progress(job)
        _announce(job)
        window_superseded = (
            superseded if window_index == 1 and superseded else None
        )
        if not _still_current(job):
            raise NoteJobDeferred("recording started between note windows")
        _set_job(job, phase="summarising", recording=False)
        # Let the WebSocket audio loop run even when this job is summarising
        # in the background during a recording.
        await asyncio.sleep(0)

        # After the first commit the graph is the authority for references;
        # the in-memory list only carries ids and has no titles. Before that,
        # a rebuild starts deliberately with no references while an incremental
        # job starts with the ones the note already has.
        if note_id and job.get("consumedIds"):
            referenced = db_get_note_references(note_id, user_id)
        candidates = db_note_fact_candidates(
            transcription_id, user_id,
            segments=window,
            referenced_ids=[item["id"] for item in referenced],
        )
        if not candidates:
            # Not an error, but the one thing that makes "the note has no
            # links" undiagnosable: a session with no client scope, or a client
            # with no facts, has nothing to reference and the model is given an
            # empty list.
            logger.warning(
                "live notes: no candidate facts for %s -- the session has no "
                "client, or that client has no facts to reference",
                transcription_id,
            )
        prompt = build_live_prompt(
            working, window, referenced, candidates,
            client=transcription.get("clientName") or "",
            context=transcription.get("contextName") or "",
            language=transcription.get("language") or "",
            template_instructions=template_state["text"],
            superseded=window_superseded,
        )
        budget = live_output_budget(
            len(prompt) + len(system_prompt),
            history_chars=live_history_chars(history),
        )
        if not budget["ok"] and history:
            logger.info(
                "live notes: resetting continuation history for %s "
                "(%d history chars do not fit the context window)",
                transcription_id, live_history_chars(history),
            )
            history = []
            clear_note_history(transcription_id)
            budget = live_output_budget(
                len(prompt) + len(system_prompt),
                history_chars=0,
            )
        if not budget["ok"]:
            raise LiveNoteTooLong(
                f"{len(window)} segment(s) do not fit the live note window: "
                f"{budget['reason']}"
            )
        allowed_ids = {item["id"] for item in candidates}
        allowed_ids.update(item["id"] for item in referenced)

        # The tools the model may call during this window. `lookup_fact` reads a
        # body the prompt deliberately does not carry; the three block tools
        # edit a scratchpad copy of the note, and `refresh_prompt` shows the
        # model the result on its next turn so "change paragraph 2" is something
        # it can actually do rather than something it has to simulate in one
        # answer.
        note_state = {"text": (working or {}).get("text") or "",
                      "title": (working or {}).get("name") or "",
                      "edited": False}
        note_before_tools = note_state["text"]

        async def run_tool(name, args, _allowed=allowed_ids):
            if name == "load_note_template":
                try:
                    spec = load_note_template(args.get("templateId"))
                except Exception as exc:
                    return str(exc)
                tid = spec["templateId"]
                template_state["id"] = tid
                template_state["text"] = spec.get("instructions") or ""
                try:
                    await asyncio.to_thread(
                        db_set_transcription_note_template,
                        transcription_id, user_id, tid,
                    )
                except Exception as exc:
                    logger.warning(
                        "live notes: could not persist template %s for %s: %s",
                        tid, transcription_id, exc,
                    )
                return (
                    f"Template loaded: {spec.get('label') or tid}. "
                    "Follow these structure instructions (and keep all note "
                    "safety rules: do not invent facts):\n\n"
                    + template_state["text"]
                )
            if name == "lookup_fact":
                fact_id = str(args.get("factId") or "").strip()
                if fact_id not in _allowed:
                    return ("that id is not in the candidate or reference "
                            "list; use an id exactly as it is listed")
                record = await asyncio.to_thread(
                    db_get_fact_body, fact_id, user_id,
                )
                if not record:
                    return f"fact {fact_id} is not available"
                return (f"{record['name'] or '(untitled)'}\n\n"
                        f"{record['text'] or '(no text)'}")
            if name == "get_note_block":
                blocks = note_blocks(note_state["text"])
                try:
                    index = int(args.get("block"))
                except (TypeError, ValueError):
                    return "block must be an integer paragraph number"
                if index < 1 or index > len(blocks):
                    return (f"the note has {len(blocks)} paragraph(s); "
                            f"paragraph {index} does not exist")
                return blocks[index - 1]
            if name == "replace_note_block":
                note_state["text"] = replace_note_block(
                    note_state["text"], args.get("block"),
                    args.get("markdown") or "",
                )
                note_state["edited"] = True
                return ("replaced; the note now has "
                        f"{len(note_blocks(note_state['text']))} paragraph(s)")
            if name == "append_note_block":
                note_state["text"] = append_note_block(
                    note_state["text"], args.get("markdown") or "",
                )
                note_state["edited"] = True
                return ("appended; the note now has "
                        f"{len(note_blocks(note_state['text']))} paragraph(s)")
            if name == "replace_note":
                markdown = str(args.get("markdown") or "").strip()
                if not markdown:
                    return "replace_note requires markdown text"
                note_state["text"] = strip_block_markers(markdown).strip()
                title = str(args.get("title") or "").strip()
                if title:
                    note_state["title"] = title
                note_state["edited"] = True
                return ("replaced the full note; the note now has "
                        f"{len(note_blocks(note_state['text']))} paragraph(s)")
            return f"there is no tool called {name}"

        def refresh_prompt(_window=window, _cands=candidates, _refs=referenced,
                           _superseded=window_superseded):
            # Rebuilt rather than patched: a block edit renumbers the note, and
            # answering `replace_note_block(3, ...)` against the old numbering
            # would put the text on the wrong thought. It is appended as a new
            # user message (the harness never rewrites the prefix), so it says
            # it supersedes the prompt it follows.
            return (
                "The note changed while you worked. This is its current state "
                "and it supersedes the earlier prompt.\n\n"
                + build_live_prompt(
                    {"name": (working or {}).get("name") or "",
                     "text": note_state["text"]},
                    _window, _refs, _cands,
                    client=transcription.get("clientName") or "",
                    context=transcription.get("contextName") or "",
                    language=transcription.get("language") or "",
                    template_instructions=template_state["text"],
                    superseded=_superseded,
                )
            )

        def parse_answer(text, _allowed=allowed_ids, _refs=referenced):
            # Parse without the limit first so an over-long answer can be
            # compacted. Parsing with the limit would raise and throw away the
            # text the compaction pass is supposed to receive.
            return parse_note_json(
                text, _allowed,
                existing_ids=[item["id"] for item in _refs],
                max_chars=max(LIVE_NOTE_MAX_CHARS, len(text) + 1),
            )

        # Every window gets the same tools: a tool call the model makes must be
        # honored and logged, never silently dropped. The template tool is only
        # offered while no template is known: a pre-set template (or one the
        # selection pass just picked) is already in the system prompt, and
        # offering the tool again would only invite a pointless round. The
        # tools list is identical across windows, so the request prefix stays
        # stable and the server can reuse its KV cache.
        tools = note_tools(
            include_fact_tools=not general_note,
            include_template_tool=not template_state["id"])
        window_budget = budget["budget"]
        if rebuilding:
            window_budget = min(window_budget, note_predict_cap())
        try:
            result = await _call_live_llm(
                job, prompt, system_prompt, window_budget,
                model=LARGE_MODEL, base_url=LARGE_LLM_URL,
                parse=parse_answer,
                response_format=build_note_response_format(),
                tools=tools or None,
                run_tool=run_tool if tools else None,
                refresh_prompt=refresh_prompt if tools else None,
                on_tool=lambda name, args, result: _note_tool_call(job, name, args, result),
                history_seed=history,
                label=f"live_note {transcription_id} w{window_index}/{len(windows)}",
            )
        except LiveNoteError:
            if note_state.get("edited") and (note_state.get("text") or "").strip():
                result = {
                    "title": (note_state.get("title") or (working or {}).get("name") or "").strip(),
                    "text": note_state["text"],
                    "referencedFactIds": [item["id"] for item in referenced],
                }
            else:
                raise
        if not template_state["id"]:
            template_state["id"] = DEFAULT_NOTE_TEMPLATE
            template_state["text"] = note_template_instructions(DEFAULT_NOTE_TEMPLATE)
            try:
                await asyncio.to_thread(
                    db_set_transcription_note_template,
                    transcription_id, user_id, DEFAULT_NOTE_TEMPLATE,
                )
            except Exception as exc:
                logger.warning(
                    "live notes: could not persist default template for %s: %s",
                    transcription_id, exc,
                )
            logger.warning(
                "live notes: model did not select a template for %s; defaulted to %s",
                transcription_id, DEFAULT_NOTE_TEMPLATE,
            )
        if (note_state["edited"]
                and result["text"].strip() == note_before_tools.strip()):
            # The model changed a paragraph with a tool and then answered with
            # the note it was given, unchanged. The edit is the answer; dropping
            # it would make the tool a no-op that reported success.
            result["text"] = note_state["text"]
        if note_state.get("edited") and note_state.get("title") and not (result.get("title") or "").strip():
            result["title"] = note_state["title"]
        # The model answers a single dense paragraph often enough that the note
        # reached the reader as a wall. The prompt is not a guard: check the
        # answer, and re-format it once when it has no structure to render. A
        # rebuild repairs the structure once, at the end: every window commits
        # as it completes, so the repair has to ride the last window's commit
        # or the repaired text would never be written. An incremental job
        # keeps the per-window repair.
        problem = note_structure_problem(result["text"])
        if problem and (not rebuilding or window_index == len(windows)):
            logger.warning(
                "live notes: %s; re-formatting the note for %s",
                problem, transcription_id,
            )
            result = await _reformat_note(job, result, allowed_ids)
        # The model chooses references, and a 4b model often answers [] for a
        # note that plainly names a listed record -- the note then carries
        # metadata but no links at all, which is the reported symptom. A record
        # the note names verbatim is one the note is about, so that is the
        # deterministic floor, not an inference.
        if not result["referencedFactIds"]:
            linked = note_reference_fallback(result["text"], candidates)
            if linked:
                result["referencedFactIds"] = linked
                logger.info(
                    "live notes: linked %d fact(s) the note names for %s",
                    len(linked), transcription_id,
                )
        if len(result["text"]) > LIVE_NOTE_MAX_CHARS:
            result = await _compact_note(job, result, allowed_ids)
            if len(result["text"]) > LIVE_NOTE_MAX_CHARS:
                raise LiveNoteTooLong(
                    "the compacted note is still over the "
                    f"{LIVE_NOTE_MAX_CHARS}-char limit"
                )

        _set_job(job, phase="committing")
        segment_ids = []
        block_revisions = {}
        for seg in window:
            block_id = str(seg.get("blockId") or seg.get("id") or "").strip()
            if not block_id:
                continue
            meta = block_map.get(block_id) or {}
            block_revisions[block_id] = int(
                meta.get("modifiedRevision") or 0)
            source_ids = list(
                seg.get("sourceSegmentIds")
                or meta.get("sourceSegmentIds") or [])
            for raw_id in source_ids:
                sid = str(raw_id or "").strip()
                if sid and sid not in segment_ids:
                    segment_ids.append(sid)
        committed = await asyncio.shield(
            _commit_note_window(
                job, result, note_id, segment_ids,
                block_revisions=block_revisions,
            )
        )
        note_id = committed["noteId"]
        job["noteId"] = note_id
        job["consumedIds"] = list(dict.fromkeys(
            list(job.get("consumedIds") or []) + segment_ids
        ))
        job["consumedSegments"] = int(job.get("consumedSegments") or 0) \
            + len(segment_ids)
        if (result["title"], result["text"]) != (
                (working or {}).get("name") or "",
                (working or {}).get("text") or ""):
            job["changed"] = True
        working = {"id": note_id, "name": result["title"],
                   "text": result["text"]}
        referenced = [
            {"id": cid, "name": ""} for cid in result["referencedFactIds"]
        ]
        if not rebuilding:
            history = list(history) + [
                {"role": "user", "content": prompt},
                assistant_note_turn(result),
            ]
            _remember_note_history(
                transcription_id, user_id, transcription,
                working, result["referencedFactIds"], history,
            )
    clear_changes = globals().get("db_clear_transcript_note_changes")
    if callable(clear_changes) and (rebuilding or superseded):
        try:
            clear_changes(transcription_id, user_id)
        except Exception as exc:  # noqa: BLE001 -- note already committed
            logger.warning(
                "live notes: could not clear pending note corrections for "
                "%s after commit: %s", transcription_id, exc)
    _set_job(job, phase="done")


async def _run_note_job(job: dict) -> None:
    transcription_id = job["transcriptionId"]
    user_id = job["userId"]
    try:
        async with _user_lock(user_id):
            if not _still_current(job):
                raise NoteJobDeferred("recording started while the job was queued")
            # Refresh the generation after waiting for the user lock: another
            # job may have run, and audio may have started while this one waited.
            job["generation"] = LIVE_GATE.current_generation(user_id)
            _set_job(job, status="running", phase="summarising",
                     recording=LIVE_GATE.is_recording(user_id))
            job["startedAt"] = job.get("startedAt") or _now()
            if not LIVE_GATE.is_recording(user_id):
                _safe_transcription_status(
                    transcription_id, user_id, "processing",
                )
            await _refresh_note(job)
            # The last commit may have finished just as the microphone was
            # opened. The note is safely written, but the transcription status
            # belongs to the recorder now: overwriting `recording` with
            # `paused` here would make the toolbar look stopped while audio
            # was still arriving.
            if not LIVE_GATE.is_recording(user_id):
                final = "paused" if job.get("baseStatus") in (
                    "paused", "deferred", "error", "processing",
                ) else "idle"
                _safe_transcription_status(transcription_id, user_id, final)
            _set_job(job, status="done", phase="done",
                     recording=LIVE_GATE.is_recording(user_id))
    except asyncio.CancelledError:
        # The LLM phase was cancelled by `begin_recording`. Nothing in this
        # window has been consumed, and every earlier window's commit stands.
        job["recording"] = LIVE_GATE.is_recording(user_id)
        _set_job(job, status="deferred", phase="deferred", recording=job["recording"])
        if not job["recording"]:
            _safe_transcription_status(transcription_id, user_id, "deferred")
        logger.info("live notes: job deferred by recording for %s",
                    transcription_id)
    except NoteJobDeferred as exc:
        job["recording"] = LIVE_GATE.is_recording(user_id)
        _set_job(job, status="deferred", phase="deferred", error=str(exc),
                 recording=job["recording"])
        if not job["recording"]:
            _safe_transcription_status(transcription_id, user_id, "deferred")
    except RecordingActiveError as exc:
        _set_job(job, status="deferred", phase="deferred", error=str(exc),
                 recording=True)
    except Exception as exc:  # noqa: BLE001 -- the job reports, never crashes the loop
        logger.error("live notes: note job failed for %s: %s",
                     transcription_id, exc)
        _set_job(job, status="error", phase="error", error=str(exc))
        if not LIVE_GATE.is_recording(user_id):
            _safe_transcription_status(transcription_id, user_id, "error")
    finally:
        job["task"] = None
        with _JOB_LOCK:
            if _NOTE_JOBS.get(transcription_id) is job:
                job["updatedAt"] = _now()
        _schedule_continuous_if_dirty(transcription_id, user_id)
