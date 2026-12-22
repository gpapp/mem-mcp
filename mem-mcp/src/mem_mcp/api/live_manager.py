"""live_manager.py – facade for the Live notes storage, jobs and pipeline modules.

The raw transcript is a first-class record in Neo4j, not a Fact:

    (:Transcription)-[:HAS_SEGMENT]->(:TranscriptionSegment)

The note a transcription produces is an ordinary ``:Fact`` in category
``Notes``. It is written through ``db_add_memory`` / ``db_update_memory`` so it
is embedded, chunked, searchable, visible in Memories and backed up like every
other record. The links that make it a *live* note are one-way:

    (:Fact)-[:FROM_TRANSCRIPTION]->(:Transcription)
    (:Fact)-[:REFERENCES]->(:Fact)

``REFERENCES`` is written in ``live_storage.py`` rather than through
``db_link_facts`` because that helper creates a Fact↔Fact relationship in both
directions, and a note referencing a fact is not the same statement as that fact
referencing the note. It would put the note on every referenced fact's card.

Raw transcripts are deliberately **not** written to Qdrant. A transcript is
large, is not a search target in its own right, and its value is in the note it
produces; indexing every segment would multiply the collection for no recall.

Seams index - where each concern lives:

- ``live_storage.py``: Neo4j persistence for transcriptions, segments,
  transcript blocks, note links, note changes and fact candidates; the
  dict/Cypher/stamp helpers and ``_resolve_scope``.
- ``live_corrections.py``: correction rules CRUD, client rules, preview/apply
  and change summaries.
- ``live_jobs.py``: the five registries and their locks, ``LIVE_GATE``, job
  lifecycle, note history, continuous debounce, the pause pipeline state and
  scheduling, status queries and the status-repair cluster.
- ``live_pipeline.py``: LLM orchestration - ``_run_transcript_job``,
  ``_refresh_transcript``, ``_call_live_llm``, note compaction/reformat/commit,
  ``_refresh_note``, ``_run_note_job`` and ``TranscriptCommitConflict``.

This module is a pure facade: it defines nothing and re-exports the public
surface the runtime importers pull from ``live_manager``. Module-level imports
flow one way, ``live_storage`` <- ``live_jobs`` <- ``live_pipeline``, with
``live_corrections`` -> ``live_storage``; this facade imports the modules it
re-exports. Back-edges are function-local imports at call sites only (storage
and corrections into jobs, jobs into pipeline, and ``fact_manager`` into this
facade), so no module-level cycle exists.
"""

# Re-exported public surface (derived from the runtime importers).
from live_storage import (
    LIVE_LLM_MAX_INTERVAL_SEC,
    NOTE_CATEGORY,
    TRANSCRIPTION_STATUSES,
    db_append_segment,
    db_append_transcript_note_changes,
    db_clear_transcript_note_changes,
    db_create_transcription,
    db_delete_segment,
    db_delete_transcription,
    db_get_note_for_transcription,
    db_get_note_references,
    db_get_transcript,
    db_get_transcript_note_changes,
    db_get_transcription,
    db_invalidate_transcript_segments,
    db_list_segments,
    db_list_transcriptions,
    db_mark_segment_dirty,
    db_mark_segments_consumed,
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
    LIVE_GATE,
    NoteJobBusy,
    NoteJobDeferred,
    db_reset_dead_session_statuses,
    note_job_status,
    notify_live_segments_stored,
    regenerate_transcript,
    repair_stale_recording_status,
    schedule_note_pipeline,
    schedule_pause_pipeline,
    start_note_job,
    transcript_job_active,
    transcript_job_status,
    transcript_jobs_active_for_client,
)
