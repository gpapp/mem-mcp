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
    get_llm_response, get_neo4j, logger, publish_db_event,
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

NOTE_CATEGORY = "Notes"

# One gate for the process: the WS route begins recording on it and the job
# layer registers its LLM-phase cancel hook on it. A per-request instance would
# let a second tab record while a job from the first was still committing.
LIVE_GATE = LivePriorityGate(background_summarize=LIVE_BACKGROUND_SUMMARIZE)
# Background transcript reconstruction must process an open/running segment at
# least this often, even when no new ASR slice has arrived since the last pass.
LIVE_LLM_MAX_INTERVAL_SEC = 10.0


class TranscriptCommitConflict(LiveNoteError):
    """A reconstruction window lost its revision CAS race.

    A new ASR slice can invalidate a reconstructed block while the model is
    answering, bumping the transcript revision. The LLM result is then stale
    for the new revision, so the job re-runs the dirty pass against fresh
    state instead of surfacing the collision as an error.
    """

TRANSCRIPTION_STATUSES = (
    "idle", "recording", "paused", "processing", "deferred", "error",
)

_CANDIDATE_SCAN_LIMIT = 2000

# Kept separate from the query budget on purpose: the UI shows the segment
# count, and an unconsumed count is the number that tells the user whether a
# pause still has work waiting for it.
_TRANSCRIPTION_RETURN = """
    t, segmentCount, lastEnd, unconsumed,
    n.id AS noteId,
    coalesce(n.name, n.text) AS noteTitle
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stamp(value):
    """A Neo4j temporal (or plain value) as an ISO string for JSON."""
    if value is None:
        return None
    if hasattr(value, "iso_format"):
        return value.iso_format()
    return str(value)


def _require_driver():
    driver = get_neo4j()
    if not driver:
        raise RuntimeError("Neo4j not connected.")
    return driver


def _transcription_dict(row) -> dict:
    node = row["t"]
    return {
        "id": node["id"],
        "userId": node.get("userId"),
        "name": node.get("name"),
        "status": node.get("status") or "idle",
        "language": node.get("language") or "auto",
        "noteTemplate": node.get("noteTemplate"),
        "createdAt": _stamp(node.get("createdAt")),
        "updatedAt": _stamp(node.get("updatedAt")),
        "clientId": node.get("clientId"),
        "clientName": node.get("clientName"),
        "contextId": node.get("contextId"),
        "contextName": node.get("contextName"),
        "noteId": row.get("noteId") or node.get("noteId"),
        "noteTitle": row.get("noteTitle"),
        "segmentCount": int(row.get("segmentCount") or 0),
        "unconsumedCount": int(row.get("unconsumed") or 0),
        "lastEndSec": float(row.get("lastEnd") or 0.0),
    }


def _segment_dict(node) -> dict:
    text = node.get("text") or ""
    reconstructed = bool(int(node.get("reconstructedRevision") or 0) > 0)
    snapshot = node.get("reconstructedSourceText")
    if reconstructed:
        pending_text = ""
    elif snapshot is None:
        pending_text = text
    else:
        snapshot = str(snapshot)
        if text.startswith(snapshot):
            pending_text = text[len(snapshot):].lstrip()
        else:
            pending_text = text
    return {
        "id": node["id"],
        "transcriptionId": node.get("transcriptionId"),
        "seq": int(node.get("seq") or 0),
        "startSec": float(node.get("startSec") or 0.0),
        "endSec": float(node.get("endSec") or 0.0),
        "speaker": node.get("speaker") or "",
        "text": text,
        "pendingText": pending_text,
        "createdAt": _stamp(node.get("createdAt")),
        "updatedAt": _stamp(node.get("updatedAt")),
        "editedAt": _stamp(node.get("editedAt")),
        "consumedBy": node.get("consumedBy"),
        "consumedAt": _stamp(node.get("consumedAt")),
        "boundary": bool(node.get("boundary")),
        "reconstructed": reconstructed,
    }


def _resolve_scope(client_id: Optional[str], context_id: Optional[str],
                   user_id: str) -> tuple:
    """Resolve and cross-check a client/project pair.

    Returns ``(client, context)`` as ``{"id","name"}`` dicts or ``None``.
    A project given without a client implies its parent, because an entry
    filed under a project no client filter can find is not scoped. A project
    belonging to a different client is refused rather than silently rebuilt:
    the caller picked two things that disagree.
    """
    client = _resolve_client_by_id(client_id, user_id) if client_id else None
    if client_id and not client:
        raise ValueError(f"Unknown client '{client_id}'.")

    ctx = _resolve_context_by_id(context_id, user_id) if context_id else None
    if context_id and not ctx:
        raise ValueError(f"Unknown project '{context_id}'.")

    driver = _require_driver()
    if ctx and not client:
        with driver.session() as s:
            row = s.run(
                "MATCH (ctx:Context {id: $id, userId: $userId}) "
                "RETURN ctx.clientId AS clientId",
                id=ctx["id"], userId=user_id,
            ).single()
        if row and row["clientId"]:
            parent = _resolve_client_by_id(row["clientId"], user_id)
            if parent:
                client = parent

    if client and ctx:
        with driver.session() as s:
            row = s.run(
                "MATCH (ctx:Context {id: $id, userId: $userId}) "
                "RETURN ctx.clientId AS clientId",
                id=ctx["id"], userId=user_id,
            ).single()
        if row and row["clientId"] and row["clientId"] != client["id"]:
            raise ValueError(
                f"Project '{ctx['name']}' does not belong to client "
                f"'{client['name']}'."
            )
    return client, ctx


# ---------------------------------------------------------------------------
# Transcriptions
# ---------------------------------------------------------------------------

def db_create_transcription(user_id: str, name: Optional[str] = None,
                            language: str = "auto",
                            client_id: Optional[str] = None,
                            context_id: Optional[str] = None,
                            note_template: Optional[str] = None) -> dict:
    """Create a transcription session. Returns the stored record."""
    if not (user_id or "").strip():
        raise ValueError("user_id is required.")
    driver = _require_driver()
    client, ctx = _resolve_scope(client_id, context_id, user_id)

    transcription_id = str(uuid.uuid4())
    title = (name or "").strip() or (
        "Live notes — " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    )
    template_id = str(note_template or "").strip() or None
    if template_id is not None:
        load_note_template(template_id)  # validates
    with driver.session() as s:
        row = s.run(
            """
            CREATE (t:Transcription {
                id: $id, userId: $userId, name: $name,
                status: 'idle', language: $language,
                noteTemplate: $noteTemplate,
                createdAt: datetime(), updatedAt: datetime()
            })
            SET t.clientId = $clientId, t.clientName = $clientName,
                t.contextId = $contextId, t.contextName = $contextName
            RETURN t
            """,
            id=transcription_id, userId=user_id, name=title,
            language=(language or "auto"), noteTemplate=template_id,
            clientId=client["id"] if client else None,
            clientName=client["name"] if client else None,
            contextId=ctx["id"] if ctx else None,
            contextName=ctx["name"] if ctx else None,
        ).single()
    return _transcription_dict({
        "t": row["t"], "segmentCount": 0, "lastEnd": 0.0,
        "unconsumed": 0, "noteId": None, "noteTitle": None,
    })


def db_list_transcriptions(user_id: str) -> list:
    """Every session for a user, newest first, with segment and note counts."""
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (t:Transcription {userId: $userId})
            OPTIONAL MATCH (t)-[:HAS_SEGMENT]->(seg:TranscriptionSegment)
            WITH t, count(seg) AS segmentCount,
                 max(coalesce(seg.endSec, 0.0)) AS lastEnd,
                 sum(CASE WHEN seg IS NOT NULL AND seg.consumedBy IS NULL
                          THEN 1 ELSE 0 END) AS unconsumed
            OPTIONAL MATCH (n:Fact {userId: $userId}) WHERE n.id = t.noteId
            RETURN """ + _TRANSCRIPTION_RETURN + """
            ORDER BY t.createdAt DESC
            """,
            userId=user_id,
        ).data()
    return [_transcription_dict(row) for row in rows]


def db_get_transcription(transcription_id: str, user_id: str) -> Optional[dict]:
    """One session, or ``None`` when it is not the caller's."""
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            OPTIONAL MATCH (t)-[:HAS_SEGMENT]->(seg:TranscriptionSegment)
            WITH t, count(seg) AS segmentCount,
                 max(coalesce(seg.endSec, 0.0)) AS lastEnd,
                 sum(CASE WHEN seg IS NOT NULL AND seg.consumedBy IS NULL
                          THEN 1 ELSE 0 END) AS unconsumed
            OPTIONAL MATCH (n:Fact {userId: $userId}) WHERE n.id = t.noteId
            RETURN """ + _TRANSCRIPTION_RETURN,
            id=transcription_id, userId=user_id,
        ).single()
    return _transcription_dict(row) if row else None


def db_set_transcription_note_template(transcription_id: str, user_id: str,
                                       template_id: Optional[str]) -> bool:
    """Persist the model-selected (or user-set) note template."""
    driver = _require_driver()
    tid = str(template_id or "").strip() or None
    if tid is not None:
        load_note_template(tid)  # validates / normalises
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            SET t.noteTemplate = $template, t.updatedAt = datetime()
            RETURN t.id AS id
            """,
            id=transcription_id, userId=user_id, template=tid,
        ).single()
    return bool(row)


def db_update_transcription(transcription_id: str, user_id: str,
                            name: Optional[str] = None,
                            language: Optional[str] = None,
                            status: Optional[str] = None) -> bool:
    """Rename, change language, or set the job status of a session.

    Scope is changed through ``db_set_transcription_scope`` because that also
    has to move the note's own ``FOR_CLIENT`` / ``IN_CONTEXT`` edges.
    """
    if status is not None and status not in TRANSCRIPTION_STATUSES:
        raise ValueError(f"Unknown transcription status '{status}'.")
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            SET t.name = coalesce($name, t.name),
                t.language = coalesce($language, t.language),
                t.status = coalesce($status, t.status),
                t.updatedAt = datetime()
            RETURN count(t) AS n
            """,
            id=transcription_id, userId=user_id, name=name,
            language=language, status=status,
        ).single()
    return bool(row and row["n"])


def db_set_transcription_scope(transcription_id: str, user_id: str,
                               client_id: Optional[str] = None,
                               context_id: Optional[str] = None) -> Optional[dict]:
    """Replace the session's client/project, or clear both with ``None``.

    This does not touch the note's scope: the job layer does that when a note
    already exists, because ``db_set_fact_scope`` is async and owns the Qdrant
    payload patch.
    """
    driver = _require_driver()
    client, ctx = _resolve_scope(client_id, context_id, user_id)
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            SET t.clientId = $clientId, t.clientName = $clientName,
                t.contextId = $contextId, t.contextName = $contextName,
                t.updatedAt = datetime()
            RETURN t
            """,
            id=transcription_id, userId=user_id,
            clientId=client["id"] if client else None,
            clientName=client["name"] if client else None,
            contextId=ctx["id"] if ctx else None,
            contextName=ctx["name"] if ctx else None,
        ).single()
    if not row:
        return None
    return {
        "clientId": client["id"] if client else None,
        "clientName": client["name"] if client else None,
        "contextId": ctx["id"] if ctx else None,
        "contextName": ctx["name"] if ctx else None,
    }


async def db_delete_transcription(transcription_id: str, user_id: str,
                                  delete_note: bool = False) -> Optional[dict]:
    """Delete a session, its segments, and optionally its note.

    With ``delete_note=False`` the note survives as an ordinary Fact. Its
    ``FROM_TRANSCRIPTION`` edge is removed first, so the surviving note does
    not point at a transcription that no longer exists.
    """
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            "MATCH (t:Transcription {id: $id, userId: $userId}) "
            "RETURN t.noteId AS noteId",
            id=transcription_id, userId=user_id,
        ).single()
    if not row:
        return None

    clear_note_history(transcription_id)
    clear_continuous_state(transcription_id)
    clear_transcript_job_state(transcription_id)
    clear_pause_pipeline_state(transcription_id)
    note_id = row["noteId"]
    note_deleted = False
    if note_id and delete_note:
        from fact_manager import db_delete_memory
        note_deleted = await db_delete_memory(note_id, user_id)

    with driver.session() as s:
        # Keeping the note means dropping the link first: DETACH DELETE on the
        # transcription would remove the edge anyway, but doing it here makes
        # the intent explicit and covers a note whose transcription is about to
        # disappear under it.
        s.run(
            "MATCH (t:Transcription {id: $id, userId: $userId})"
            "<-[r:FROM_TRANSCRIPTION]-(n:Fact {userId: $userId}) "
            "DELETE r",
            id=transcription_id, userId=user_id,
        )
        s.run(
            "MATCH (t:Transcription {id: $id, userId: $userId})"
            "-[:HAS_SEGMENT]->(seg:TranscriptionSegment) DETACH DELETE seg",
            id=transcription_id, userId=user_id,
        )
        s.run(
            "MATCH (t:Transcription {id: $id, userId: $userId}) DETACH DELETE t",
            id=transcription_id, userId=user_id,
        )
    return {"deleted": True, "noteId": note_id, "noteDeleted": note_deleted}


# ---------------------------------------------------------------------------
# ASR mishear corrections
# ---------------------------------------------------------------------------

def _correction_dict(node) -> dict:
    return {
        "id": node.get("id"),
        "userId": node.get("userId"),
        "clientId": node.get("clientId"),
        "clientName": node.get("clientName"),
        "wrong": node.get("wrong"),
        "right": node.get("right"),
        "createdAt": _stamp(node.get("createdAt")),
        "updatedAt": _stamp(node.get("updatedAt")),
    }


def db_list_corrections(user_id: str, client_id: str) -> list:
    """Every ``wrong -> right`` rule for one client, longest phrase first.

    The engine sorts longest-first when it applies rules, so the stored order
    is the order the UI should show: the reader sees the most specific rule
    above the shorter one it would otherwise win against.
    """
    if not (user_id or "").strip():
        raise ValueError("user_id is required.")
    if not (client_id or "").strip():
        raise ValueError("A correction belongs to a client.")
    client = _resolve_client_by_id(client_id, user_id)
    if not client:
        raise ValueError(f"Unknown client '{client_id}'.")
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (c:TermCorrection {userId: $userId, clientId: $clientId})
            RETURN c
            ORDER BY size(c.wrong) DESC, toLower(c.wrong) ASC
            """,
            userId=user_id, clientId=client["id"],
        ).data()
    return [_correction_dict(row["c"]) for row in rows]


def db_create_correction(user_id: str, client_id: str,
                         wrong: str, right: str) -> dict:
    """Store one rule. Returns the stored record.

    The pair is normalised by :mod:`asr_corrections` first, which refuses a
    rule whose replacement contains its own trigger as a word — applying that
    once would already be wrong and applying it twice is worse.
    """
    if not (user_id or "").strip():
        raise ValueError("user_id is required.")
    if not (client_id or "").strip():
        raise ValueError("A correction belongs to a client.")
    client = _resolve_client_by_id(client_id, user_id)
    if not client:
        raise ValueError(f"Unknown client '{client_id}'.")
    clean_wrong, clean_right = normalise_rule(wrong, right)

    driver = _require_driver()
    with driver.session() as s:
        existing = s.run(
            "MATCH (c:TermCorrection {userId: $userId, clientId: $clientId}) "
            "RETURN c.wrong AS wrong",
            userId=user_id, clientId=client["id"],
        ).data()
    if any((row["wrong"] or "").lower() == clean_wrong.lower() for row in existing):
        raise ValueError(
            f"A correction for '{clean_wrong}' already exists for this client."
        )

    correction_id = str(uuid.uuid4())
    with driver.session() as s:
        node = s.run(
            """
            CREATE (c:TermCorrection {
                id: $id, userId: $userId, clientId: $clientId,
                clientName: $clientName, wrong: $wrong, right: $right,
                createdAt: datetime(), updatedAt: datetime()
            })
            RETURN c
            """,
            id=correction_id, userId=user_id, clientId=client["id"],
            clientName=client["name"], wrong=clean_wrong, right=clean_right,
        ).single()["c"]
    return _correction_dict(node)


def db_update_correction(correction_id: str, user_id: str,
                         wrong: Optional[str] = None,
                         right: Optional[str] = None) -> Optional[dict]:
    """Replace either phrase of a rule owned by the caller.

    ``None`` leaves a side alone; naming neither is refused rather than
    reported as an update that changed nothing. Returns ``None`` when the id
    is not the caller's, the same answer as every other scoped delete/update
    here.
    """
    if wrong is None and right is None:
        raise ValueError("Nothing to update.")
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            "MATCH (c:TermCorrection {id: $id, userId: $userId}) RETURN c",
            id=correction_id, userId=user_id,
        ).single()
    if not row:
        return None

    current = _correction_dict(row["c"])
    clean_wrong, clean_right = normalise_rule(
        current["wrong"] if wrong is None else wrong,
        current["right"] if right is None else right,
    )
    with driver.session() as s:
        clash = s.run(
            "MATCH (c:TermCorrection {userId: $userId, clientId: $clientId}) "
            "WHERE c.id <> $id AND toLower(c.wrong) = toLower($wrong) "
            "RETURN count(c) AS n",
            userId=user_id, clientId=current["clientId"],
            id=correction_id, wrong=clean_wrong,
        ).single()
    if clash and clash["n"]:
        raise ValueError(
            f"A correction for '{clean_wrong}' already exists for this client."
        )

    with driver.session() as s:
        node = s.run(
            "MATCH (c:TermCorrection {id: $id, userId: $userId}) "
            "SET c.wrong = $wrong, c.right = $right, c.updatedAt = datetime() "
            "RETURN c",
            id=correction_id, userId=user_id,
            wrong=clean_wrong, right=clean_right,
        ).single()["c"]
    return _correction_dict(node)


def db_delete_correction(correction_id: str, user_id: str) -> bool:
    """Remove a rule. Scoped by ``user_id``, so another account's id is False."""
    if not (user_id or "").strip():
        raise ValueError("user_id is required.")
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            "MATCH (c:TermCorrection {id: $id, userId: $userId}) "
            "DELETE c RETURN count(c) AS n",
            id=correction_id, userId=user_id,
        ).single()
    return bool(row and row["n"])


def db_client_correction_rules(user_id: str, client_id: Optional[str]) -> list:
    """The mishear rules that apply to text stored under one client, longest first.

    This is the read the **save** paths use, and it is deliberately different
    from ``db_list_corrections`` in three ways, each of which is a property the
    write path needs:

    - It does not resolve the client. ``db_list_corrections`` refuses an unknown
      client id, which is right for a CRUD form and wrong here: a save may carry
      a client the caller can no longer read (a share that was revoked, a client
      deleted in another tab), and ``db_save_diary`` already tolerates that by
      dropping the scope key from the payload. Turning a tolerant save into a
      refused one is a worse trade than a mishear that survives one save.
    - It returns only the pair, because that is all ``apply_corrections`` reads.
    - It never raises. An unreachable graph answers an empty list with a
      WARNING, for the same reason: **a convenience must not fail a write.**

    Ordering comes from the query rather than from Python, so the ordering the
    engine relies on and the ordering the database returns cannot drift.
    """
    if not (user_id or "").strip() or not (client_id or "").strip():
        return []
    try:
        driver = _require_driver()
    except RuntimeError:
        return []
    try:
        with driver.session() as s:
            rows = s.run(
                """
                MATCH (c:TermCorrection {userId: $userId, clientId: $clientId})
                RETURN c.wrong AS wrong, c.right AS right
                ORDER BY size(c.wrong) DESC, toLower(c.wrong) ASC
                """,
                userId=user_id, clientId=client_id,
            ).data()
    except Exception as exc:
        logger.warning(f"corrections: could not read the rules for client "
                       f"{client_id}: {exc}")
        return []
    return [{"wrong": r["wrong"], "right": r["right"]}
            for r in (rows or []) if r.get("wrong") and r.get("right")]


CORRECTION_SAMPLE_LIMIT = 10


def _correction_candidates(user_id: str, client_id: str) -> tuple:
    """Every stored text this client's rules can reach, with what it says now.

    Three reads, because the stores and the records answer differently. A
    **segment** is reached through the transcription that carries the scope —
    that is the row the ASR wrote, so it is where the mishear was born. A
    **diary entry** and a **fact** are reached through their own ``FOR_CLIENT``
    edge, because each is the durable record the vault searches and shows.

    Consumed segments are included deliberately. The note is a snapshot written
    from what the segments said at the time, so correcting a consumed segment
    changes nothing until somebody presses **Rebuild note** — and that is
    exactly when they would want the corrected text rather than the mishear.
    """
    driver = _require_driver()
    with driver.session() as s:
        segments = s.run(
            """
            MATCH (t:Transcription {userId: $userId, clientId: $clientId})
                  -[:HAS_SEGMENT]->(s:TranscriptionSegment)
            RETURN s.id AS id, s.text AS text,
                   s.transcriptionId AS transcriptionId
            """,
            userId=user_id, clientId=client_id,
        ).data() or []
        entries = s.run(
            """
            MATCH (d:DiaryEntry {userId: $userId})-[:FOR_CLIENT]->(c:Client {id: $clientId})
            RETURN d.id AS id, d.content AS content
            """,
            userId=user_id, clientId=client_id,
        ).data() or []
        facts = s.run(
            """
            MATCH (f:Fact {userId: $userId})-[:FOR_CLIENT]->(c:Client {id: $clientId})
            RETURN f.id AS id, f.text AS text, f.name AS name
            """,
            userId=user_id, clientId=client_id,
        ).data() or []
    return list(segments), list(entries), list(facts)


def _summarise_changes(rows: list, rules: list, field: str) -> dict:
    """Count what applying the rules would change in one set of rows.

    ``scanned`` counts rows with text at all, ``changed`` counts rows the rules
    would touch, and ``changes`` counts individual substitutions — the three are
    different numbers and the dry run is useless if it reports only one of them.
    A row that already reads correctly is scanned and not changed, which is the
    difference between "there is nothing here" and "there is nothing left to do".
    """
    scanned = changed = total = 0
    samples = []
    for row in rows:
        text = row.get(field)
        if not text:
            continue
        scanned += 1
        _new_text, changes = apply_corrections(text, rules)
        if not changes:
            continue
        changed += 1
        total += len(changes)
        for change in changes:
            if len(samples) < CORRECTION_SAMPLE_LIMIT:
                samples.append({"id": row.get("id"),
                                "wrong": change["wrong"],
                                "right": change["right"]})
    return {"scanned": scanned, "changed": changed,
            "changes": total, "samples": samples}


def _summarise_fact_changes(rows: list, rules: list) -> dict:
    """Count what applying the rules would change in scoped facts.

    A fact carries text and a name; either may hold the mishear, so both are
    checked and their substitutions are summed per fact. ``changes`` is the
    total substitution count, not the fact count.
    """
    scanned = changed = total = 0
    samples = []
    for row in rows:
        text = row.get("text") or ""
        name = row.get("name") or ""
        if not text and not name:
            continue
        scanned += 1
        _new_text, t_changes = apply_corrections(text, rules) if text else (text, [])
        _new_name, n_changes = apply_corrections(name, rules) if name else (name, [])
        changes = t_changes + n_changes
        if not changes:
            continue
        changed += 1
        total += len(changes)
        for change in changes:
            if len(samples) < CORRECTION_SAMPLE_LIMIT:
                samples.append({"id": row.get("id"),
                                "wrong": change["wrong"],
                                "right": change["right"]})
    return {"scanned": scanned, "changed": changed,
            "changes": total, "samples": samples}


def _correction_target(user_id: str, client_id: str) -> dict:
    """Validate the caller and the client, and return the resolved client."""
    if not (user_id or "").strip():
        raise ValueError("user_id is required.")
    if not (client_id or "").strip():
        raise ValueError("A correction belongs to a client.")
    client = _resolve_client_by_id(client_id, user_id)
    if not client:
        raise ValueError(f"Unknown client '{client_id}'.")
    return client


def db_preview_corrections(user_id: str, client_id: str) -> dict:
    """What applying this client's rules would change. **Writes nothing.**

    The dry run is the whole reason the apply is safe to press: a rule is a
    regular-expression-free literal substitution scoped to one client, but it
    is still a bulk rewrite of stored text, and the user should be able to see
    the count before it happens — including the zero, which says the dictionary
    has already been applied rather than that it is broken.
    """
    client = _correction_target(user_id, client_id)
    rules = db_client_correction_rules(user_id, client["id"])
    report = {
        "clientId": client["id"],
        "clientName": client["name"],
        "ruleCount": len(rules),
        "segments": {"scanned": 0, "changed": 0, "changes": 0, "samples": []},
        "entries": {"scanned": 0, "changed": 0, "changes": 0, "samples": []},
        "facts": {"scanned": 0, "changed": 0, "changes": 0, "samples": []},
    }
    if not rules:
        return report
    segments, entries, facts = _correction_candidates(user_id, client["id"])
    report["segments"] = _summarise_changes(segments, rules, "text")
    report["entries"] = _summarise_changes(entries, rules, "content")
    report["facts"] = _summarise_fact_changes(facts, rules)
    return report


async def db_apply_corrections_to_client(user_id: str, client_id: str,
                                        update_diary=None,
                                        update_memory=None) -> dict:
    """Rewrite this client's stored segments, diary entries and facts.

    **Segments are patched in place**, because a segment's text is the only copy
    of it and the note is a separate snapshot the user regenerates on purpose.

    **Diary entries and facts go through their ordinary updates**, because each
    is more than a text field: a diary entry carries a chunk family of vectors
    and extracted registers, a fact carries its own vector, and writing the
    graph directly would leave a record that no longer matches what search and
    the UI read from it.

    One row's failure is counted and the run continues: this is a bulk repair,
    and aborting on the fourth of fifty rows leaves the remaining forty-six
    unfixed with nothing to say which ones were done.
    """
    client = _correction_target(user_id, client_id)
    rules = db_client_correction_rules(user_id, client["id"])
    result = {
        "clientId": client["id"],
        "clientName": client["name"],
        "ruleCount": len(rules),
        "segments": {"scanned": 0, "changed": 0, "errors": 0},
        "entries": {"scanned": 0, "changed": 0, "errors": 0},
        "facts": {"scanned": 0, "changed": 0, "errors": 0},
    }
    if not rules:
        return result

    # Function-local, and overridable, for two separate reasons. Local: the
    # `diary_manager` module imports this one for the save hook, so a
    # module-level import here would be a cycle. Overridable: this module cannot
    # be imported on a box with no Neo4j driver, so a suite that drives this
    # function needs the same kind of seam `resolve_people_candidates` takes for
    # its model call.
    if update_diary is None:
        from diary_manager import db_update_diary as update_diary

    segments, entries, facts = _correction_candidates(user_id, client["id"])
    driver = _require_driver()
    affected_transcripts = {}

    for row in segments:
        text = row.get("text")
        if not text:
            continue
        result["segments"]["scanned"] += 1
        new_text, changes = apply_corrections(text, rules)
        if not changes:
            continue
        try:
            with driver.session() as s:
                s.run(
                    """
                    MATCH (s:TranscriptionSegment {id: $id, userId: $userId})
                    SET s.text = $text, s.updatedAt = datetime()
                    """,
                    id=row["id"], userId=user_id, text=new_text,
                )
            result["segments"]["changed"] += 1
            transcription_id = row.get("transcriptionId")
            if transcription_id:
                affected_transcripts.setdefault(
                    transcription_id, []).append(row["id"])
        except Exception as exc:
            result["segments"]["errors"] += 1
            logger.warning(f"corrections: could not rewrite segment {row.get('id')}: {exc}")

    for row in entries:
        content = row.get("content")
        if not content:
            continue
        result["entries"]["scanned"] += 1
        new_text, changes = apply_corrections(content, rules)
        if not changes:
            continue
        try:
            updated = await update_diary(row["id"], user_id, content=new_text)
        except Exception as exc:
            result["entries"]["errors"] += 1
            logger.warning(f"corrections: could not rewrite diary entry {row.get('id')}: {exc}")
            continue
        if updated:
            result["entries"]["changed"] += 1
        else:
            result["entries"]["errors"] += 1
            logger.warning(f"corrections: diary entry {row.get('id')} was not rewritten")

    if facts and update_memory is None:
        from fact_manager import db_update_memory as update_memory
    for row in facts:
        text = row.get("text") or ""
        name = row.get("name") or ""
        if not text and not name:
            continue
        result["facts"]["scanned"] += 1
        new_text, t_changes = apply_corrections(text, rules) if text else (text, [])
        new_name, n_changes = apply_corrections(name, rules) if name else (name, [])
        if not t_changes and not n_changes:
            continue
        try:
            updated = await update_memory(
                row["id"],
                new_name if n_changes else None,
                new_text if t_changes else None,
                None,
                user_id,
            )
        except Exception as exc:
            result["facts"]["errors"] += 1
            logger.warning(f"corrections: could not rewrite fact {row.get('id')}: {exc}")
            continue
        if updated:
            result["facts"]["changed"] += 1
        else:
            result["facts"]["errors"] += 1
            logger.warning(f"corrections: fact {row.get('id')} was not rewritten")

    logger.info(
        f"corrections: applied {len(rules)} rule(s) for client {client['id']} — "
        f"segments {result['segments']['changed']}/{result['segments']['scanned']}, "
        f"entries {result['entries']['changed']}/{result['entries']['scanned']}, "
        f"facts {result['facts']['changed']}/{result['facts']['scanned']}"
    )
    if affected_transcripts:
        try:
            asyncio.get_running_loop()
            loop_running = True
        except (RuntimeError, NameError):
            loop_running = False
        result["transcripts"] = {
            "scanned": len(affected_transcripts),
            "invalidated": 0,
            "scheduled": 0,
            "errors": 0,
        }
        for transcription_id, segment_ids in affected_transcripts.items():
            try:
                invalidation = db_invalidate_transcript_segments(
                    transcription_id, user_id, segment_ids)
            except Exception as exc:  # noqa: BLE001 -- one failure must not stop the rest
                result["transcripts"]["errors"] += 1
                logger.warning(
                    "corrections: could not invalidate transcript %s: %s",
                    transcription_id, exc)
                continue
            result["transcripts"]["invalidated"] += 1
            changed = bool(invalidation and (
                invalidation.get("dirtySegmentIds")
                or invalidation.get("removedBlockIds")))
            if not loop_running or not changed:
                continue
            try:
                if LIVE_GATE.is_recording(user_id):
                    if LIVE_BACKGROUND_SUMMARIZE:
                        await notify_live_segments_stored(
                            transcription_id, user_id)
                else:
                    transcription = db_get_transcription(
                        transcription_id, user_id)
                    if transcription and transcription.get("status") == "paused":
                        schedule_note_pipeline(
                            transcription_id, user_id, "unconsumed")
                        result["transcripts"]["scheduled"] += 1
            except Exception as exc:  # noqa: BLE001 -- isolate per transcription
                result["transcripts"]["errors"] += 1
                logger.warning(
                    "corrections: could not schedule transcript %s: %s",
                    transcription_id, exc)
    return result


# ---------------------------------------------------------------------------
# Segments
# ---------------------------------------------------------------------------

def db_append_segment(transcription_id: str, user_id: str, text: str,
                      speaker: str = "", start_sec: float = 0.0,
                      end_sec: Optional[float] = None,
                      seq: Optional[int] = None) -> Optional[dict]:
    """Append one finalised ASR segment.

    Called by the streaming writer, never by the browser directly. ``seq`` is
    assigned from the stored maximum when omitted, so a reconnect resumes the
    numbering without the client having to remember it.
    """
    body = (text or "").strip()
    if not body:
        raise ValueError("A segment needs text.")
    start = max(0.0, float(start_sec or 0.0))
    end = max(start, float(end_sec if end_sec is not None else start))
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            OPTIONAL MATCH (t)-[:HAS_SEGMENT]->(existing:TranscriptionSegment)
            WITH t, coalesce(max(existing.seq), 0) + 1 AS nextSeq
            WITH t, CASE WHEN $seq > 0 THEN $seq ELSE nextSeq END AS useSeq
            CREATE (seg:TranscriptionSegment {
                id: $segmentId, userId: $userId, transcriptionId: $id,
                seq: useSeq, startSec: $startSec, endSec: $endSec,
                speaker: $speaker, text: $text,
                createdAt: datetime(), updatedAt: datetime()
            })
            CREATE (t)-[:HAS_SEGMENT]->(seg)
            SET t.updatedAt = datetime()
            RETURN seg
            """,
            id=transcription_id, userId=user_id,
            segmentId=str(uuid.uuid4()),
            seq=int(seq or 0), startSec=start, endSec=end,
            speaker=(speaker or ""), text=body,
        ).single()
    return _segment_dict(row["seg"]) if row else None


def db_update_open_segment(transcription_id: str, user_id: str,
                           segment_id: str, text: str, end_sec: float,
                           speaker: str = "") -> Optional[dict]:
    """Append ASR slices into an already-open raw segment.

    Unlike a manual edit, this is a system update: no ``editedAt`` marker, the
    segment is reopened for transcript reconstruction (``reconstructedRevision
    = 0``), and only the tail end moves. The caller publishes the updated row
    and invalidates old reconstructed blocks that referenced it.
    """
    body = (text or "").strip()
    if not body:
        raise ValueError("A segment needs text.")
    end = max(0.0, float(end_sec or 0.0))
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {
                      id: $segmentId, userId: $userId
                  })
            SET seg.text = $text,
                seg.endSec = CASE
                    WHEN $endSec > coalesce(seg.endSec, 0.0) THEN $endSec
                    ELSE coalesce(seg.endSec, 0.0) END,
                seg.speaker = CASE
                    WHEN trim(coalesce($speaker, '')) = '' THEN seg.speaker
                    ELSE $speaker END,
                seg.reconstructedRevision = 0,
                seg.updatedAt = datetime(),
                t.updatedAt = datetime()
            RETURN seg
            """,
            id=transcription_id, userId=user_id, segmentId=segment_id,
            text=body, endSec=end, speaker=(speaker or ""),
        ).single()
    return _segment_dict(row["seg"]) if row else None


def db_mark_segment_dirty(transcription_id: str, user_id: str,
                          segment_id: str) -> bool:
    """Reopen one raw segment for reconstruction without editing its text."""
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {
                      id: $segmentId, userId: $userId
                  })
            SET seg.reconstructedRevision = 0
            RETURN count(seg) AS n
            """,
            id=transcription_id, userId=user_id, segmentId=segment_id,
        ).single()
    return bool(row and int(row["n"] or 0))


def db_list_segments(transcription_id: str, user_id: str,
                     only_unconsumed: bool = False) -> list:
    """Segments in speaking order, optionally only those no note has used."""
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
            WHERE $onlyUnconsumed = false OR seg.consumedBy IS NULL
            RETURN seg
            ORDER BY seg.seq ASC
            """,
            id=transcription_id, userId=user_id,
            onlyUnconsumed=bool(only_unconsumed),
        ).data()
    return [_segment_dict(row["seg"]) for row in rows]


def db_set_segment_boundary(transcription_id: str, user_id: str,
                            segment_id: Optional[str] = None) -> int:
    """Mark the last segment -- or a named one -- as where the speaker paused.

    The pause is the only boundary the note is written on, and it cannot be
    derived after the fact: asr-mcp restarts its clock on every connection, so
    a gap in `startSec` is an artefact of reconnecting, not evidence of a
    thought ending. The WebSocket proxy writes this when the user pauses or
    stops, and `segment_windows` / `segment_paragraphs` read it.
    """
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
            WHERE $segmentId = '' OR seg.id = $segmentId
            WITH seg ORDER BY seg.seq DESC LIMIT 1
            SET seg.boundary = true, seg.updatedAt = datetime()
            RETURN count(seg) AS marked
            """,
            id=transcription_id, userId=user_id,
            segmentId=str(segment_id or ""),
        ).single()
    return int((row or {}).get("marked") or 0)


def db_get_fact_body(fact_id: str, user_id: str) -> Optional[dict]:
    """One fact's title and text, for the note's `lookup_fact` tool.

    The prompt carries titles only -- a body is the thing a tool exists to
    fetch -- so this is the one read that can put prose in front of the model
    mid-answer, and it is scoped to the caller's own vault.
    """
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (f:Fact {id: $id, userId: $userId})
            RETURN f.name AS name, f.text AS text
            """,
            id=fact_id, userId=user_id,
        ).single()
    if not row:
        return None
    return {"name": row["name"] or "", "text": row["text"] or ""}


def db_transcription_state(transcription_id: str, user_id: str) -> Optional[dict]:
    """Counts and the highest offset, for the proxy and the UI."""
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            OPTIONAL MATCH (t)-[:HAS_SEGMENT]->(seg:TranscriptionSegment)
            RETURN count(seg) AS segmentCount,
                   max(coalesce(seg.seq, 0)) AS maxSeq,
                   max(coalesce(seg.endSec, 0.0)) AS maxEnd,
                   sum(CASE WHEN seg IS NOT NULL AND seg.consumedBy IS NULL
                            THEN 1 ELSE 0 END) AS unconsumed
            """,
            id=transcription_id, userId=user_id,
        ).single()
    if not row:
        return None
    return {
        "segmentCount": int(row["segmentCount"] or 0),
        "maxSeq": int(row["maxSeq"] or 0),
        "maxEndSec": float(row["maxEnd"] or 0.0),
        "unconsumedCount": int(row["unconsumed"] or 0),
    }


def db_update_segment(transcription_id: str, segment_id: str, user_id: str,
                      text: Optional[str] = None,
                      speaker: Optional[str] = None) -> Optional[dict]:
    """Edit a segment's text or speaker.

    This never rewrites the note. The note is a snapshot of what the model was
    shown at summarise time; rewriting it here would silently change a record
    the user may already have edited by hand, and deleting a segment is
    explicitly allowed to leave the note as it was.
    """
    if text is None and speaker is None:
        raise ValueError("Nothing to update.")
    if text is not None and not text.strip():
        raise ValueError("Segment text cannot be empty.")
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {
                      id: $segmentId, userId: $userId
                  })
            SET seg.text = coalesce($text, seg.text),
                seg.speaker = coalesce($speaker, seg.speaker),
                seg.updatedAt = datetime(), seg.editedAt = datetime(),
                t.updatedAt = datetime()
            REMOVE seg.reconstructedSourceText
            RETURN seg
            """,
            id=transcription_id, userId=user_id, segmentId=segment_id,
            text=text, speaker=speaker,
        ).single()
    return _segment_dict(row["seg"]) if row else None


def db_delete_segment(transcription_id: str, segment_id: str,
                      user_id: str) -> bool:
    """Delete one segment. The note keeps the text it was given."""
    driver = _require_driver()
    with driver.session() as s:
        found = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {
                      id: $segmentId, userId: $userId
                  })
            RETURN count(seg) AS n
            """,
            id=transcription_id, userId=user_id, segmentId=segment_id,
        ).single()
        if not found or not found["n"]:
            return False
        s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {
                      id: $segmentId, userId: $userId
                  })
            DETACH DELETE seg
            """,
            id=transcription_id, userId=user_id, segmentId=segment_id,
        )
        s.run(
            "MATCH (t:Transcription {id: $id, userId: $userId}) "
            "SET t.updatedAt = datetime()",
            id=transcription_id, userId=user_id,
        )
    return True


def db_mark_segments_consumed(transcription_id: str, segment_ids: list,
                              note_id: str, user_id: str) -> int:
    """Record which note has already used these segments.

    The marker is the only thing that stops the next pause re-summarising
    everything from the beginning. It is cleared by
    ``release_note_segments`` when the note is deleted.
    """
    ids = [str(sid) for sid in (segment_ids or []) if sid]
    if not ids:
        return 0
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
            WHERE seg.id IN $segmentIds
            SET seg.consumedBy = $noteId, seg.consumedAt = datetime(),
                seg.updatedAt = datetime()
            WITH t, count(seg) AS marked
            SET t.updatedAt = datetime()
            RETURN marked
            """,
            id=transcription_id, userId=user_id, segmentIds=ids,
            noteId=note_id,
        ).single()
    return int(row["marked"] or 0) if row else 0


# ---------------------------------------------------------------------------
# Reconstructed transcript
# ---------------------------------------------------------------------------

def _parse_transcript_blocks(raw) -> list:
    """Parse stored reconstructed block JSON, degrading safely to []."""
    if isinstance(raw, list):
        value = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return []
    else:
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _transcript_dict(row) -> dict:
    return {
        "text": row.get("text") or "",
        "revision": int(row.get("revision") or 0),
        "throughSeq": int(row.get("throughSeq") or 0),
        "blocks": _parse_transcript_blocks(row.get("blocks")),
        "updatedAt": _stamp(row.get("updatedAt")),
    }


def _cas_rewrite_transcript_blocks(transcription_id: str, user_id: str,
                                   transform, attempts: int = 5):
    """Optimistically rewrite block JSON against revision and raw JSON.

    Every block-list writer that does not commit a new transcript revision
    goes through here.  The write is guarded on both the transcript revision
    and the exact block JSON that was read, so a concurrent commit or block
    rewrite makes the write a no-op and the transform re-runs on fresh state.
    Persistent contention raises instead of reporting a stale success.
    """
    driver = _require_driver()
    for _ in range(max(1, int(attempts))):
        transcript = db_get_transcript(transcription_id, user_id)
        if transcript is None:
            return {"changed": 0, "transcript": None}
        outcome = transform(transcript)
        if not outcome:
            return {"changed": 0, "transcript": transcript}
        new_blocks, changed = outcome
        if not changed:
            return {"changed": 0, "transcript": transcript}
        current_blocks = list(transcript.get("blocks") or [])
        expected = json.dumps(current_blocks, ensure_ascii=False)
        encoded = json.dumps(new_blocks, ensure_ascii=False)
        base_revision = int(transcript.get("revision") or 0)
        with driver.session() as s:
            row = s.run(
                """
                MATCH (t:Transcription {id: $id, userId: $userId})
                WHERE coalesce(t.reconstructedRevision, 0) = $baseRevision
                  AND coalesce(t.reconstructedBlocks, '[]') = $expectedBlocks
                SET t.reconstructedBlocks = $blocks,
                    t.updatedAt = datetime()
                RETURN count(t) AS written
                """,
                id=transcription_id, userId=user_id,
                baseRevision=base_revision,
                expectedBlocks=expected,
                blocks=encoded,
            ).single()
        if row and int(row.get("written") or 0):
            updated = dict(transcript)
            updated["blocks"] = new_blocks
            return {"changed": changed, "transcript": updated}
    raise RuntimeError(
        "the transcript changed while updating its reconstructed blocks; "
        "retry the action")


def db_get_transcript(transcription_id: str, user_id: str) -> Optional[dict]:
    """The reconstructed transcript snapshot for one session.

    Absent fields read as empty text, revision 0, throughSeq 0 and no blocks;
    malformed block JSON degrades to [] rather than failing the read.
    """
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            RETURN t.reconstructedText AS text,
                   t.reconstructedRevision AS revision,
                   t.reconstructedThroughSeq AS throughSeq,
                   t.reconstructedBlocks AS blocks,
                   t.updatedAt AS updatedAt
            """,
            id=transcription_id, userId=user_id,
        ).single()
    return _transcript_dict(row) if row else None


def db_list_transcript_blocks(transcription_id: str, user_id: str,
                              only_unnoted: bool = False) -> list:
    """Blocks in transcript order, optionally only those not yet noted.

    A block is pending note work when its ``notedRevision`` differs from its
    ``modifiedRevision``, the authoritative selector for incremental notes.
    """
    transcript = db_get_transcript(transcription_id, user_id)
    blocks = list((transcript or {}).get("blocks") or [])
    if not only_unnoted:
        return blocks
    return [
        block for block in blocks
        if int(block.get("notedRevision") or 0)
        != int(block.get("modifiedRevision") or 0)
    ]


def db_list_reconstructable_segments(
        transcription_id: str, user_id: str) -> list:
    """Raw segments still dirty for reconstruction, in speaking order.

    ``reconstructedRevision`` absent or 0 is the dirty marker; a positive
    marker stays valid even when the transcript revision has since advanced.
    """
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
            WHERE (seg.reconstructedRevision IS NULL
                   OR seg.reconstructedRevision = 0)
              AND trim(coalesce(seg.text, '')) <> ''
            RETURN seg
            ORDER BY seg.seq ASC
            """,
            id=transcription_id, userId=user_id,
        ).data()
    segments = []
    for row in rows:
        node = row["seg"]
        item = _segment_dict(node)
        if not str(item.get("text") or "").strip():
            continue
        item["reconstructedRevision"] = int(
            node.get("reconstructedRevision") or 0)
        segments.append(item)
    return segments


def db_mark_all_segments_dirty(transcription_id: str, user_id: str) -> int:
    """Reset every text-bearing raw segment to the dirty marker; return the count.

    This is the force step behind **Update now**: reconstruction skips clean
    segments, so a full redo means clearing their marker first.
    """
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
            WHERE trim(coalesce(seg.text, '')) <> ''
            SET seg.reconstructedRevision = 0
            RETURN count(seg) AS marked
            """,
            id=transcription_id, userId=user_id,
        ).data()
    return int(rows[0]["marked"]) if rows else 0


def db_commit_transcript_revision(
        transcription_id: str, user_id: str, blocks: list,
        included_segment_ids: list, through_seq: int,
        base_revision: int, source_texts: Optional[dict] = None) -> Optional[dict]:
    """Commit one reconstructed transcript window at a new revision.

    The revision guard is evaluated in the write query: a stale
    ``base_revision`` returns ``None`` and marks no segments. A successful
    commit renders the text from blocks, advances ``reconstructedThroughSeq``
    monotonically, and stamps included existing raw segments with the new
    revision. Raw segment text/speaker are never touched.
    """
    block_list = list(blocks or [])
    rendered = render_reconstructed_text(block_list)
    encoded = json.dumps(block_list, ensure_ascii=False)
    segment_ids = [str(sid) for sid in (included_segment_ids or []) if sid]
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            WHERE coalesce(t.reconstructedRevision, 0) = $baseRevision
            WITH t,
                 coalesce(t.reconstructedRevision, 0) + 1 AS newRevision,
                 coalesce(t.reconstructedThroughSeq, 0) AS existingThroughSeq
            SET t.reconstructedBlocks = $blocks,
                t.reconstructedText = $text,
                t.reconstructedRevision = newRevision,
                t.reconstructedThroughSeq = CASE
                    WHEN $throughSeq > existingThroughSeq THEN $throughSeq
                    ELSE existingThroughSeq END,
                t.updatedAt = datetime()
            RETURN t.reconstructedText AS text,
                   t.reconstructedRevision AS revision,
                   t.reconstructedThroughSeq AS throughSeq,
                   t.reconstructedBlocks AS blocks,
                   t.updatedAt AS updatedAt
            """,
            id=transcription_id, userId=user_id,
            blocks=encoded, text=rendered,
            throughSeq=int(through_seq or 0),
            baseRevision=int(base_revision or 0),
        ).single()
        if not row:
            return None
        updated = _transcript_dict(row)
        if segment_ids:
            texts = {
                str(k): str(v)
                for k, v in (source_texts or {}).items()
                if str(k).strip()
            }
            marked = [
                {"id": sid, "text": texts.get(sid)}
                for sid in segment_ids
            ]
            s.run(
                """
                UNWIND $marked AS mark
                MATCH (t:Transcription {id: $id, userId: $userId})
                      -[:HAS_SEGMENT]->(seg:TranscriptionSegment {
                          userId: $userId, id: mark.id
                      })
                SET seg.reconstructedSourceText =
                        coalesce(mark.text, seg.text),
                    seg.reconstructedRevision = CASE
                        WHEN seg.text = coalesce(mark.text, seg.text)
                        THEN $revision
                        ELSE 0 END
                """,
                id=transcription_id, userId=user_id,
                marked=marked,
                revision=updated["revision"],
            )
    return updated


def db_mark_transcript_blocks_noted(
        transcription_id: str, user_id: str,
        block_revisions: dict) -> int:
    """Settle the blocks a committed note window incorporated.

    Only a block whose ``modifiedRevision`` still equals the revision the note
    used is settled; a block modified since stays unnoted for the next pass.
    Returns the number of blocks changed.
    """
    requested = {}
    for block_id, revision in (block_revisions or {}).items():
        try:
            requested[str(block_id)] = int(revision or 0)
        except (TypeError, ValueError):
            continue
    if not requested:
        return 0

    def _settle(transcript):
        blocks = [dict(block) for block in (transcript.get("blocks") or [])]
        changed = 0
        for block in blocks:
            block_id = str(block.get("id") or "").strip()
            if block_id not in requested:
                continue
            revision = requested[block_id]
            try:
                modified = int(block.get("modifiedRevision") or 0)
                current = int(block.get("notedRevision") or 0)
            except (TypeError, ValueError):
                continue
            if modified != revision or current >= revision:
                continue
            block["notedRevision"] = revision
            changed += 1
        return (blocks, changed) if changed else None

    result = _cas_rewrite_transcript_blocks(
        transcription_id, user_id, _settle)
    return int(result.get("changed") or 0)


def db_clear_transcript_segment_consumption(
        transcription_id: str, user_id: str, segment_ids: list) -> int:
    """Clear note consumption markers on raw segments reopened for a new note.

    Reconstructing a settled block changes its ``modifiedRevision``; the old
    note no longer accounts for its raw speech, so the raw segment must stop
    naming that note as its consumer. Returns the number of segments touched.
    """
    ids = []
    seen = set()
    for sid in (segment_ids or []):
        sid = str(sid or "").strip()
        if sid and sid not in seen:
            seen.add(sid)
            ids.append(sid)
    if not ids:
        return 0
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
            WHERE seg.id IN $segmentIds
            REMOVE seg.consumedBy, seg.consumedAt
            RETURN count(seg) AS cleared
            """,
            id=transcription_id, userId=user_id,
            segmentIds=ids,
        ).single()
    return int(row["cleared"] or 0) if row else 0


def _normalise_note_changes(raw) -> list:
    """Decode the pending note-correction snapshot list from a graph value."""
    if isinstance(raw, list):
        value = raw
    else:
        try:
            value = json.loads(str(raw or "[]"))
        except (TypeError, ValueError):
            return []
    if not isinstance(value, list):
        return []
    changes = []
    for item in value:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        block_id = str(item.get("blockId") or "").strip()
        if not text and not block_id:
            continue
        action = str(item.get("action") or "").strip().lower()
        if action != "removed":
            action = "edited"
        changes.append({
            "blockId": block_id,
            "speaker": str(item.get("speaker") or ""),
            "startSec": item.get("startSec", 0),
            "endSec": item.get("endSec", 0),
            "text": str(item.get("text") or ""),
            "sourceSegmentIds": [
                str(sid) for sid in (item.get("sourceSegmentIds") or [])
                if str(sid).strip()
            ],
            "action": action,
        })
    return changes


def db_get_transcript_note_changes(transcription_id: str,
                                   user_id: str) -> list:
    """Old noted speech awaiting reconciliation with the next note update."""
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            RETURN t.reconstructedNoteChanges AS changes
            """,
            id=transcription_id, userId=user_id,
        ).single()
    if not row:
        return []
    return _normalise_note_changes(row.get("changes"))


def db_append_transcript_note_changes(
        transcription_id: str, user_id: str, changes: list) -> list:
    """Persist superseded noted blocks for the next incremental note job."""
    incoming = _normalise_note_changes(changes)
    if not incoming:
        return db_get_transcript_note_changes(transcription_id, user_id)
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            RETURN t.reconstructedNoteChanges AS changes
            """,
            id=transcription_id, userId=user_id,
        ).single()
        if not row:
            return []
        merged = _normalise_note_changes(row.get("changes"))
        seen = {
            (item["blockId"], item["text"].strip()) for item in merged
        }
        for item in incoming:
            key = (item["blockId"], item["text"].strip())
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
        s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            SET t.reconstructedNoteChanges = $changes
            """,
            id=transcription_id, userId=user_id,
            changes=json.dumps(merged, ensure_ascii=False),
        )
    return merged


def db_clear_transcript_note_changes(transcription_id: str,
                                     user_id: str) -> int:
    """Clear pending note corrections once a note update has committed."""
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
            SET t.reconstructedNoteChanges = '[]'
            RETURN count(t) AS cleared
            """,
            id=transcription_id, userId=user_id,
        ).single()
    return int(row["cleared"] or 0) if row else 0


def db_invalidate_transcript_segments(
        transcription_id: str, user_id: str, segment_ids: list,
        keep_blocks: bool = False) -> dict:
    """Reopen reconstructed blocks whose raw source segments changed.

    Every still-existing raw segment that fed an affected block is reset to
    ``reconstructedRevision = 0``. Input/deleted ids are stripped from affected
    source lists and emptied blocks are dropped. Dropped blocks commit a new
    revision immediately so deleted speech disappears from the rendered text;
    otherwise the old block text stays until reconstruction replaces it.

    ``keep_blocks`` is for live ASR slices that grow an open segment: the old
    block stays visible as processed text while only the new raw suffix is
    shown as pending, until reconstruction replaces the block.
    """
    input_ids = []
    seen = set()
    for sid in (segment_ids or []):
        sid = str(sid or "").strip()
        if sid and sid not in seen:
            seen.add(sid)
            input_ids.append(sid)
    if not input_ids:
        transcript = db_get_transcript(transcription_id, user_id)
        return {"dirtySegmentIds": [], "removedBlockIds": [],
                "transcript": transcript}
    input_set = set(input_ids)
    driver = _require_driver()
    if keep_blocks:
        transcript = db_get_transcript(transcription_id, user_id)
        if transcript is None:
            return {"dirtySegmentIds": [], "removedBlockIds": [],
                    "transcript": None}
        reset_ids = []
        reset_seen = set()
        for block in transcript.get("blocks") or []:
            source_ids = [str(sid) for sid in (block.get("sourceSegmentIds") or [])
                          if sid]
            if not input_set.intersection(source_ids):
                continue
            for sid in source_ids:
                if sid not in reset_seen:
                    reset_seen.add(sid)
                    reset_ids.append(sid)
        if not reset_ids:
            return {"dirtySegmentIds": [], "removedBlockIds": [],
                    "transcript": transcript}
        with driver.session() as s:
            rows = s.run(
                """
                MATCH (t:Transcription {id: $id, userId: $userId})
                      -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
                WHERE seg.id IN $segmentIds
                SET seg.reconstructedRevision = 0
                REMOVE seg.consumedBy, seg.consumedAt
                RETURN seg.id AS id
                ORDER BY seg.seq ASC
                """,
                id=transcription_id, userId=user_id,
                segmentIds=reset_ids,
            ).data()
        return {
            "dirtySegmentIds": [row["id"] for row in rows if row.get("id")],
            "removedBlockIds": [],
            "transcript": transcript,
        }
    attempts = 5
    for _ in range(attempts):
        transcript = db_get_transcript(transcription_id, user_id)
        if transcript is None:
            return {"dirtySegmentIds": [], "removedBlockIds": [],
                    "transcript": None}
        original_blocks = list(transcript.get("blocks") or [])
        new_blocks = []
        removed_block_ids = []
        reset_ids = []
        reset_seen = set()
        changed_noted_blocks = []
        for block in original_blocks:
            source_ids = [str(sid) for sid in (block.get("sourceSegmentIds") or [])
                          if sid]
            if not input_set.intersection(source_ids):
                new_blocks.append(block)
                continue
            if int(block.get("notedRevision") or 0) > 0:
                changed_noted_blocks.append(block)
            for sid in source_ids:
                if sid not in reset_seen:
                    reset_seen.add(sid)
                    reset_ids.append(sid)
            remaining = [sid for sid in source_ids if sid not in input_set]
            if not remaining:
                block_id = str(block.get("id") or "").strip()
                if block_id:
                    removed_block_ids.append(block_id)
                continue
            updated_block = dict(block)
            updated_block["sourceSegmentIds"] = remaining
            updated_block["modifiedRevision"] = int(
                transcript.get("revision") or 0) + 1
            updated_block["notedRevision"] = 0
            new_blocks.append(updated_block)
        if not reset_ids:
            return {"dirtySegmentIds": [], "removedBlockIds": [],
                    "transcript": transcript}
        with driver.session() as s:
            rows = s.run(
                """
                MATCH (t:Transcription {id: $id, userId: $userId})
                      -[:HAS_SEGMENT]->(seg:TranscriptionSegment {userId: $userId})
                WHERE seg.id IN $segmentIds
                SET seg.reconstructedRevision = 0
                REMOVE seg.consumedBy, seg.consumedAt
                RETURN seg.id AS id
                ORDER BY seg.seq ASC
                """,
                id=transcription_id, userId=user_id,
                segmentIds=reset_ids,
            ).data()
        dirty_ids = [row["id"] for row in rows if row.get("id")]
        committed = db_commit_transcript_revision(
            transcription_id, user_id,
            blocks=new_blocks,
            included_segment_ids=[],
            through_seq=int(transcript.get("throughSeq") or 0),
            base_revision=int(transcript.get("revision") or 0),
        )
        if committed is not None:
            if changed_noted_blocks:
                dirty_set = set(dirty_ids)
                note_changes = []
                for block in changed_noted_blocks:
                    source_ids = [
                        str(sid) for sid in (block.get("sourceSegmentIds") or [])
                        if sid
                    ]
                    remaining = [
                        sid for sid in source_ids if sid not in input_set
                    ]
                    affected_inputs = [
                        sid for sid in source_ids if sid in input_set
                    ]
                    action = (
                        "edited"
                        if remaining or any(sid in dirty_set
                                            for sid in affected_inputs)
                        else "removed"
                    )
                    text = str(block.get("text") or "").strip()
                    if not text:
                        continue
                    note_changes.append({
                        "blockId": str(block.get("id") or "").strip(),
                        "speaker": str(block.get("speaker") or ""),
                        "startSec": block.get("startSec", 0),
                        "endSec": block.get("endSec", 0),
                        "text": text,
                        "sourceSegmentIds": source_ids,
                        "action": action,
                    })
                append_changes = globals().get(
                    "db_append_transcript_note_changes")
                if note_changes and callable(append_changes):
                    try:
                        append_changes(
                            transcription_id, user_id, note_changes)
                    except Exception as exc:  # noqa: BLE001 -- commit succeeded
                        logger.warning(
                            "live transcript: could not record pending note "
                            "corrections for %s: %s",
                            transcription_id, exc)
            return {
                "dirtySegmentIds": dirty_ids,
                "removedBlockIds": removed_block_ids,
                "transcript": committed,
            }
    raise RuntimeError(
        "the transcript changed while invalidating reconstructed blocks; "
        "retry the edit")


# ---------------------------------------------------------------------------
# Note ↔ transcription links
# ---------------------------------------------------------------------------

def db_get_note_for_transcription(transcription_id: str,
                                  user_id: str) -> Optional[dict]:
    """The running note Fact for a session, or ``None`` before the first pause."""
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (t:Transcription {id: $id, userId: $userId})
                  <-[:FROM_TRANSCRIPTION]-(n:Fact {userId: $userId})
            RETURN n LIMIT 1
            """,
            id=transcription_id, userId=user_id,
        ).single()
        if not row:
            # The edge is authoritative, but noteId is what the list query
            # uses. A savepoint restored between the two writes can leave the
            # property without the edge, and the note is still the note.
            row = s.run(
                """
                MATCH (t:Transcription {id: $id, userId: $userId})
                MATCH (n:Fact {id: t.noteId, userId: $userId})
                RETURN n LIMIT 1
                """,
                id=transcription_id, userId=user_id,
            ).single()
    if not row:
        return None
    node = row["n"]
    return {
        "id": node["id"],
        "name": node.get("name"),
        "text": node.get("text") or "",
        "category": node.get("category"),
    }


def db_set_note_transcription(note_id: str, transcription_id: str,
                              user_id: str) -> bool:
    """Point a note at its transcription, moving it off any previous one."""
    driver = _require_driver()
    with driver.session() as s:
        found = s.run(
            "MATCH (n:Fact {id: $noteId, userId: $userId}) "
            "MATCH (t:Transcription {id: $transcriptionId, userId: $userId}) "
            "RETURN count(n) AS n",
            noteId=note_id, transcriptionId=transcription_id, userId=user_id,
        ).single()
        if not found or not found["n"]:
            return False
        s.run(
            "MATCH (n:Fact {id: $noteId, userId: $userId}) "
            "-[r:FROM_TRANSCRIPTION]->() DELETE r",
            noteId=note_id, userId=user_id,
        )
        # A note can only have one running transcription. Clear the property
        # on any earlier one, or its list row would keep advertising a note
        # that now belongs to a different session.
        s.run(
            "MATCH (t:Transcription {userId: $userId}) "
            "WHERE t.noteId = $noteId AND t.id <> $transcriptionId "
            "REMOVE t.noteId SET t.updatedAt = datetime()",
            noteId=note_id, transcriptionId=transcription_id, userId=user_id,
        )
        s.run(
            """
            MATCH (n:Fact {id: $noteId, userId: $userId})
            MATCH (t:Transcription {id: $transcriptionId, userId: $userId})
            MERGE (n)-[:FROM_TRANSCRIPTION]->(t)
            SET t.noteId = $noteId, t.updatedAt = datetime(),
                n.updatedAt = datetime()
            """,
            noteId=note_id, transcriptionId=transcription_id, userId=user_id,
        )
    return True


def db_get_note_references(note_id: str, user_id: str) -> list:
    """Facts a note references, as titles only."""
    driver = _require_driver()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (n:Fact {id: $noteId, userId: $userId})
                  -[:REFERENCES]->(f:Fact {userId: $userId})
            RETURN f.id AS id, coalesce(f.name, '') AS name
            ORDER BY name ASC
            """,
            noteId=note_id, userId=user_id,
        ).data()
    return [{"id": row["id"], "name": row["name"]} for row in rows
            if row.get("id")]


def db_set_note_references(note_id: str, fact_ids: list, user_id: str) -> int:
    """Replace a note's outgoing ``REFERENCES`` edges.

    One-way on purpose: the referenced fact must not grow a back-link, which
    would put the note on its card and make the reference look reciprocal.
    Unknown or foreign ids are ignored rather than raising, because the job
    validates them first and a reference that vanished between prompt and
    commit must not fail the whole note update.
    """
    ids = [str(fid) for fid in (fact_ids or []) if fid]
    driver = _require_driver()
    with driver.session() as s:
        exists = s.run(
            "MATCH (n:Fact {id: $noteId, userId: $userId}) RETURN count(n) AS n",
            noteId=note_id, userId=user_id,
        ).single()
        if not exists or not exists["n"]:
            return 0
        s.run(
            "MATCH (n:Fact {id: $noteId, userId: $userId})"
            "-[r:REFERENCES]->() DELETE r",
            noteId=note_id, userId=user_id,
        )
        if not ids:
            s.run(
                "MATCH (n:Fact {id: $noteId, userId: $userId}) "
                "SET n.updatedAt = datetime()",
                noteId=note_id, userId=user_id,
            )
            return 0
        row = s.run(
            """
            MATCH (n:Fact {id: $noteId, userId: $userId})
            UNWIND $ids AS fid
            MATCH (f:Fact {id: fid, userId: $userId})
            WHERE f.id <> n.id
            MERGE (n)-[:REFERENCES]->(f)
            SET f.updatedAt = datetime()
            WITH n, count(f) AS referenced
            SET n.updatedAt = datetime()
            RETURN referenced
            """,
            noteId=note_id, userId=user_id, ids=ids,
        ).single()
    return int(row["referenced"] or 0) if row else 0


def release_note_segments(note_id: str, user_id: str) -> int:
    """Make a deleted note's segments eligible for summarising again.

    Called from ``fact_manager.db_delete_memory``. With this missing, deleting
    a note from the Memories tab would leave every segment it used marked as
    consumed, and the next pause would summarise nothing — the vault would look
    as if the transcript had been lost. Linked transcriptions also clear every
    block's ``notedRevision`` and pending note-correction snapshots so the next
    note job can rebuild from the blocks without a stale deletion prompt.
    """
    driver = _require_driver()
    with driver.session() as s:
        row = s.run(
            """
            MATCH (seg:TranscriptionSegment {consumedBy: $noteId, userId: $userId})
            REMOVE seg.consumedBy, seg.consumedAt
            SET seg.updatedAt = datetime()
            RETURN count(seg) AS released
            """,
            noteId=note_id, userId=user_id,
        ).single()
        linked = s.run(
            """
            MATCH (t:Transcription {noteId: $noteId, userId: $userId})
            REMOVE t.noteId
            SET t.updatedAt = datetime(),
                t.reconstructedNoteChanges = '[]'
            RETURN t.id AS id
            """,
            noteId=note_id, userId=user_id,
        ).data()
    for linked_row in linked:
        transcription_id = linked_row.get("id")
        if not transcription_id:
            continue

        def _reopen(transcript):
            blocks = [dict(block) for block in (transcript.get("blocks") or [])]
            changed = False
            for block in blocks:
                if block.get("notedRevision") != 0:
                    block["notedRevision"] = 0
                    changed = True
            return (blocks, 1) if changed else None

        _cas_rewrite_transcript_blocks(
            transcription_id, user_id, _reopen)
    for linked_row in linked:
        if linked_row.get("id"):
            clear_note_history(linked_row["id"])
    return int(row["released"] or 0) if row else 0


# ---------------------------------------------------------------------------
# Reference candidates
# ---------------------------------------------------------------------------

def db_note_fact_candidates(transcription_id: str, user_id: str,
                            limit: Optional[int] = None,
                            segments: Optional[list] = None,
                            referenced_ids=()) -> list:
    """Titles of facts the note is allowed to reference.

    Only the identified client's own records are candidates: ``FOR_CLIENT`` to
    that client, plus facts filed under the selected project. A fact reached
    only through another client's ``RELEVANT_TO`` edge is deliberately not a
    candidate — that edge says the record *mentions* something, not that it
    belongs to this engagement, and a note is a statement about this client.

    No body is returned. The prompt only ever needs a title to decide whether
    the note talks about the same thing, and sending bodies would turn a small
    reference list into a second copy of the vault.
    """
    if not transcription_id or not user_id:
        return []
    driver = _require_driver()
    with driver.session() as s:
        session_row = s.run(
            "MATCH (t:Transcription {id: $id, userId: $userId}) "
            "RETURN t.clientId AS clientId, t.contextId AS contextId, "
            "t.noteId AS noteId",
            id=transcription_id, userId=user_id,
        ).single()
        if not session_row or not session_row.get("clientId"):
            return []
        client_id = session_row["clientId"]
        context_id = session_row.get("contextId")
        note_id = session_row.get("noteId")
        rows = s.run(
            """
            MATCH (f:Fact {userId: $userId})-[:FOR_CLIENT]->(:Client {
                id: $clientId, userId: $userId
            })
            WHERE coalesce(f.category, '') <> $noteCategory
              AND ($noteId = '' OR f.id <> $noteId)
            RETURN DISTINCT f.id AS id, coalesce(f.name, '') AS name
            LIMIT $scanLimit
            """,
            userId=user_id, clientId=client_id, noteCategory=NOTE_CATEGORY,
            noteId=note_id or "", scanLimit=_CANDIDATE_SCAN_LIMIT,
        ).data()
        if context_id:
            rows += s.run(
                """
                MATCH (f:Fact {userId: $userId})-[:IN_CONTEXT]->(:Context {
                    id: $contextId, userId: $userId
                })
                WHERE coalesce(f.category, '') <> $noteCategory
                  AND ($noteId = '' OR f.id <> $noteId)
                RETURN DISTINCT f.id AS id, coalesce(f.name, '') AS name
                LIMIT $scanLimit
                """,
                userId=user_id, contextId=context_id,
                noteCategory=NOTE_CATEGORY, noteId=note_id or "",
                scanLimit=_CANDIDATE_SCAN_LIMIT,
            ).data()
    seen = set()
    candidates = []
    for row in rows:
        if not row.get("id") or row["id"] in seen:
            continue
        title = (row.get("name") or "").strip()
        if not title:
            continue
        seen.add(row["id"])
        candidates.append({"id": row["id"], "name": title})

    # Ranking happens **before** the cap, not after it. The scan limit is a
    # safety net against a huge client; the live cap is how many titles fit in
    # the prompt, and taking those in graph order handed the model whichever
    # records Neo4j returned first rather than the ones this window mentions.
    if segments is not None:
        return rank_fact_candidates(
            candidates, segments, referenced_ids=referenced_ids, limit=limit,
        )
    cap = int(limit if limit is not None else LIVE_FACT_LIMIT)
    return candidates[:cap]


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
    }
    _prune_jobs()
    with _JOB_LOCK:
        _NOTE_JOBS[transcription_id] = job
    # Announced before the task starts so a tab that opened between the POST
    # and the first `_set_job` still learns the job exists.
    _announce(job)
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
    """Redo the transcript from every raw segment, then update the note.

    What **Update now** means: the reconstructed text is regenerated from raw
    evidence and the note is refreshed from the new blocks by the same
    reconstruct-then-note pipeline a pause runs. Returns a queued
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
    schedule_note_pipeline(transcription_id, user_id, "unconsumed")
    return {
        "transcriptionId": transcription_id,
        "mode": "unconsumed",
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
    job["task"] = asyncio.create_task(_run_transcript_job(job))
    return _transcript_job_public(job)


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
                         model: str = None, base_url: str = None):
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

    def _log_tool(name, args, result):
        """One line per tool round: the tool, its arguments, its response."""
        try:
            shown_args = json.dumps(args, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            shown_args = str(args)
        if len(shown_args) > 200:
            shown_args = shown_args[:200] + "..."
        shown = result
        # Tool responses can be whole fact bodies; the line keeps the head and
        # always states the true size, so a long response stays identifiable.
        if len(shown) > 500:
            shown = shown[:500] + "..."
        logger.info("live notes: tool %s args=%s response=%d chars: %s",
                    name, shown_args, len(result), shown)

    async def _run_tool_call(call) -> str:
        """Execute one tool call and render its result for the model.

        A failing tool is reported *to the model* rather than raised: it asked
        for something that did not work, and the note still has to be written.
        The only exception that stops this is the job being torn down.
        """
        function = (call or {}).get("function") or {}
        name = str(function.get("name") or "").strip()
        raw = function.get("arguments")
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw.strip() else {}
            except (ValueError, TypeError):
                result = f"{name}: the arguments were not valid JSON"
                _log_tool(name, raw, result)
                return result
        elif isinstance(raw, dict):
            args = raw
        else:
            args = {}
        if not isinstance(args, dict):
            args = {}
        try:
            result = await run_tool(name, args)
        except (NoteJobDeferred, LiveNoteError):
            raise
        except Exception as exc:  # noqa: BLE001 -- the model is told, not crashed
            logger.warning(f"live notes: tool {name} failed: {exc}")
            result = f"{name} failed: {exc}"
        _log_tool(name, args, result)
        return result

    async def _turns(history, sampling, budget_tokens):
        """Run the model until it answers instead of calling a tool.

        Bounded by `LIVE_TOOL_ROUNDS` because a small model can otherwise ask
        for a lookup forever, and each round is a full prompt evaluation. The
        prompt is rebuilt after every round: a `replace_note_block` changes the
        paragraph numbering, and answering against stale numbering would put an
        edit on the wrong thought.
        """
        rounds = max(0, LIVE_TOOL_ROUNDS)
        current_user_index = len(history) - 1
        for round_index in range(rounds + 1):
            resolved_model = model or SMALL_MODEL
            resolved_base = SMALL_LLM_URL if base_url is None else base_url
            message = await get_llm_response(
                prompt,
                model=resolved_model,
                base_url=resolved_base,
                num_predict=budget_tokens,
                options={**sampling, "num_ctx": LIVE_CONTEXT_TOKENS},
                tools=tools or None,
                history=history,
                return_message=True,
                **({"label": label} if label else {}),
                **({"format": response_format}
                   if response_format is not None else {}),
            )
            calls = message.get("tool_calls") or []
            if calls and run_tool is not None and round_index < rounds:
                history.append({
                    "role": "assistant",
                    "content": message.get("content") or "",
                    "tool_calls": calls,
                })
                for call in calls:
                    history.append({"role": "tool",
                                    "content": await _run_tool_call(call)})
                if refresh_prompt is not None:
                    history[current_user_index] = {
                        "role": "user", "content": refresh_prompt()}
                continue
            return message.get("content") or "", history
        return "", history

    last_error = None
    # What the messages below name: the model this call actually resolved to,
    # not the role the note pipeline is documented to use.
    label_model = model or SMALL_MODEL
    try:
        if not LIVE_BACKGROUND_SUMMARIZE:
            await _unload_asr()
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
                # call that is not the one being judged. Each message is
                # copied so the caller's cached history is never mutated.
                history = []
                if system:
                    history.append({"role": "system", "content": system})
                for seeded in (history_seed or ()):
                    history.append(dict(seeded))
                history.append({"role": "user", "content": prompt})
                answer, _history = await _turns(
                    history, sampling, max(1, int(num_predict)),
                )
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
            # would put the text on the wrong thought.
            return build_live_prompt(
                {"name": (working or {}).get("name") or "",
                 "text": note_state["text"]},
                _window, _refs, _cands,
                client=transcription.get("clientName") or "",
                context=transcription.get("contextName") or "",
                language=transcription.get("language") or "",
                template_instructions=template_state["text"],
                superseded=_superseded,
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
        # honored and logged, never silently dropped. Stripping tools on a
        # rebuild turned the mandated load_note_template call into an answer
        # with no note text. The tools list is identical across windows, so the
        # request prefix stays stable and the server can reuse its KV cache.
        tools = note_tools(
            include_fact_tools=not general_note, include_template_tool=True)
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
