"""Correction rules for live notes: CRUD, client rules, preview/apply and change summaries; see the seams index in live_manager.py."""

import asyncio
import uuid
from typing import Optional

from asr_corrections import apply_corrections, normalise_rule
from client_manager import _resolve_client_by_id
from common import LIVE_BACKGROUND_SUMMARIZE, logger
from live_storage import (
    _require_driver,
    _stamp,
    db_get_transcription,
    db_invalidate_transcript_segments,
)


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
                from live_manager import LIVE_GATE
                if LIVE_GATE.is_recording(user_id):
                    if LIVE_BACKGROUND_SUMMARIZE:
                        from live_manager import notify_live_segments_stored
                        await notify_live_segments_stored(
                            transcription_id, user_id)
                else:
                    transcription = db_get_transcription(
                        transcription_id, user_id)
                    if transcription and transcription.get("status") == "paused":
                        from live_manager import schedule_note_pipeline
                        schedule_note_pipeline(
                            transcription_id, user_id, "unconsumed")
                        result["transcripts"]["scheduled"] += 1
            except Exception as exc:  # noqa: BLE001 -- isolate per transcription
                result["transcripts"]["errors"] += 1
                logger.warning(
                    "corrections: could not schedule transcript %s: %s",
                    transcription_id, exc)
    return result
