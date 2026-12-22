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
from live_pipeline import (
    TranscriptCommitConflict,
)

