"""Neo4j persistence for live notes transcriptions, segments, blocks and note links; see the seams index in live_manager.py."""

import json
import uuid
from datetime import datetime, timezone
from typing import Optional

from common import get_neo4j, logger
from client_manager import _resolve_client_by_id, _resolve_context_by_id
from live_notes import LIVE_FACT_LIMIT, load_note_template, rank_fact_candidates
from live_transcript import render_reconstructed_text

NOTE_CATEGORY = "Notes"

# Background transcript reconstruction must process an open/running segment at
# least this often, even when no new ASR slice has arrived since the last pass.
LIVE_LLM_MAX_INTERVAL_SEC = 10.0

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

    from live_manager import (
        clear_continuous_state,
        clear_note_history,
        clear_pause_pipeline_state,
        clear_transcript_job_state,
    )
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
    from live_manager import clear_note_history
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
