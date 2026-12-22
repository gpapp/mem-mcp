"""
diary_manager.py – Diary entry management, search, and automatic link generation.
"""

import json
import os
import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from qdrant_client.models import PointStruct, Filter, FieldCondition, MatchValue, MatchAny

import re
from common import (
    get_qdrant, get_neo4j, logger, get_embedding, get_llm_response, publish_db_event,
    log_search_stats, DIARY_COLLECTION, QDRANT_URL, clean_extracted_people_names, TINY_MODEL, TINY_LLM_URL,
    get_extraction_response, SMALL_MODEL, SMALL_LLM_URL, SCOPE_BACKFILL_ENABLED,
)
from matching_utils import (
    mention_in_text,
    parse_people_name_array,
    resolve_people_candidates,
    resolve_person_name,
    scope_axis_tier,
    scope_context_tier,
    scope_strength,
    text_windows,
    timestamp_in_window,
)
from chunking import (
    CHUNK_FETCH_MULTIPLIER,
    build_chunk_payloads,
    chunk_text_of,
    normalize_text,
    parent_of,
    strip_chunk_meta,
)
from prompts import load_prompt
from client_manager import (
    link_diary_to_client, link_diary_to_context,
    _resolve_client_by_id, _resolve_context_by_id, _stamp_manual_scope,
    infer_scope_from_text, db_get_client_status_map, db_plan_search_scope,
    db_list_clients, db_owner_of_target,
    INFERRED_SCOPE_BOOST, INACTIVE_PENALTY
)

from action_manager import sync_actions_from_text
from decision_manager import sync_decisions_from_text
from deliverable_manager import sync_deliverables_from_text
import sharing  # Phase 3: shared-vault read access policy layer
# The visibility rule and the RELEVANT_TO id pass live in fact_manager, which
# imports this module only lazily (function-local, to avoid a cycle) — so a
# module-level import here is safe and is deliberately NOT another function-local
# one. A `from fact_manager import ...` inside a read path runs a REAL import on
# every call, which is both a per-request cost and invisible to the lift-based
# test suites until it raises ModuleNotFoundError on a box with no qdrant_client.
from fact_manager import (_shared_record_visible, _record_related_ids_sync,
                          _shared_records_visible)
# The scope classifier lives in migrate_client_context (shared by the boot
# backfill and single-item reclassify). It imports client_manager/common but
# not this module, so a module-level import here is acyclic -- and it puts
# the names in this module's namespace, which the lift-based suites stub.
from migrate_client_context import (
    _backfill_qdrant, _capture_scope_snapshot, _classify_and_link_diary,
    _scope_signature,
)
from asr_corrections import apply_corrections
from live_manager import db_client_correction_rules

# ---------------------------------------------------------------------------
# Diary helpers
# ---------------------------------------------------------------------------

def _diary_id(user_id: str, timestamp: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"diary_{user_id}_{timestamp}"))


def _correct_inbound_text(content, name, user_id, client_id):
    """Apply one client's mishear rules to text that is about to be stored.

    This is the hook the feature exists for: a transcription processed by the
    ``process-transcription`` skill arrives already misheard (``Deutche Bank``,
    ``1dp``, ``NJX``), and correcting it *here* means everything derived from
    the body agrees with it — the keywords, the participants, the commitments,
    the decisions, the deliverables and the embedded vector all read the
    corrected text, so a later search for the right spelling finds the entry
    instead of the one the ASR heard.

    Both halves are corrected, because the mishear is in the title as often as
    in the body: "Meeting with Deutche Bank" is the entry's *name*, not its
    first line. Returns ``(content, name, changes)``.

    Deliberately total — no client, no rules, an unknown client or an
    unreachable graph all return the text unchanged. A correction dictionary is
    a convenience, and a save that fails because one could not be read is a
    worse trade than a mishear that survives a single save.
    """
    if not client_id:
        return content, name, []
    rules = db_client_correction_rules(user_id, client_id)
    if not rules:
        return content, name, []
    changes = []
    new_content, found = (apply_corrections(content, rules) if content
                          else (content, []))
    changes.extend(found)
    new_name, found = (apply_corrections(name, rules) if name else (name, []))
    changes.extend(found)
    if changes:
        logger.info(f"corrections: {len(changes)} applied on save for client {client_id}")
    return new_content, new_name, changes


# ---------------------------------------------------------------------------
# Chunked vector writes
#
# Same rationale as facts: one vector over a long diary entry is a lossy
# average, so a long entry gets one point per chunk. Chunk 0 keeps the entry
# id, so short entries are stored exactly as before.
# ---------------------------------------------------------------------------
async def _upsert_diary_points(qdrant, entry_id: str, content: str, base_payload: dict,
                                prefix: Optional[str] = None, replace: bool = False) -> int:
    """Write one point, or N when the entry needs chunking. Returns the count."""
    parts = build_chunk_payloads(entry_id, content, strip_chunk_meta(base_payload))
    if len(parts) == 1:
        vector = await get_embedding(f"{prefix}: {content}" if prefix else content)
        if replace:
            await _delete_diary_chunks(entry_id)
        await qdrant.upsert(
            collection_name=DIARY_COLLECTION,
            points=[PointStruct(id=entry_id, vector=vector, payload=parts[0]["payload"])],
        )
        return 1

    points = []
    for part in parts:
        body = chunk_text_of(part["payload"])
        vector = await get_embedding(f"{prefix}: {body}" if prefix else body)
        points.append(PointStruct(id=part["id"], vector=vector, payload=part["payload"]))

    if replace:
        await _delete_diary_chunks(entry_id)
    await qdrant.upsert(collection_name=DIARY_COLLECTION, points=points)
    logger.info(f"[chunking] diary {entry_id}: {len(points)} chunk points written")
    return len(points)


async def find_diary_chunk_family(qdrant, entry_id: str) -> list:
    """Every Qdrant point id for a diary entry, chunked or not."""
    ids = [str(entry_id)]
    offset = None
    while True:
        points, offset = await qdrant.scroll(
            collection_name=DIARY_COLLECTION,
            scroll_filter=Filter(must=[FieldCondition(key="parentId", match=MatchValue(value=str(entry_id)))]),
            limit=256,
            offset=offset,
            with_payload=False,
            with_vectors=False,
        )
        for point in points:
            pid = str(point.id)
            if pid not in ids:
                ids.append(pid)
        if offset is None:
            break
    return ids


async def _delete_diary_chunks(entry_id: str) -> None:
    """Delete every point for a diary entry via raw HTTP (avoids shard_key: null)."""
    qdrant = await get_qdrant()
    family = await find_diary_chunk_family(qdrant, entry_id)
    async with httpx.AsyncClient() as client:
        await client.post(
            f"{QDRANT_URL}/collections/{DIARY_COLLECTION}/points/delete",
            json={"points": family},
            params={"wait": "true"},
        )


# Both extraction passes read the SAME window text through the SAME model
# (TINY_MODEL), and Ollama reuses the KV cache for the longest common token
# prefix of consecutive requests to a loaded model. The task instruction used
# to be the system message, so the two calls of one window diverged at token 1
# and every window was prompt-evaluated twice. The preamble below is now the
# identical system message of both calls and each task's instruction moved to
# the END of the user message, after the window text: the window text is then
# the shared prefix, the keyword call pays the prompt evaluation, and the
# people call that follows it is served from the cache up to its instruction
# tail. Task-specific rules stay whole in their own instruction — the two
# fields are never asked for in one call, because a model asked for two fields
# fills both.
_EXTRACT_PREAMBLE = load_prompt("extract/asr-preamble")

_KEYWORD_EXTRACT_TASK = load_prompt("extract/diary-keywords-task")

# Ollama native JSON-schema mode for the three structured diary answers.
# Shapes match what the prompts ask for and the parsers below accept (the
# keyword parser wants the {"keywords": [...]} object, not the bare array
# the bench harness uses — the schema must not change the contract the
# parser was written against). get_llm_response retries once without the
# schema if a model's sampler cannot initialise it.
KEYWORD_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "keywords": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["keywords"],
    "additionalProperties": False,
}

PEOPLE_JSON_SCHEMA = {
    "type": "array",
    "items": {"type": "string"},
}

PEOPLE_BIND_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "matches": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact_id": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["fact_id", "confidence"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["matches"],
    "additionalProperties": False,
}

# The old implementation sent text[:1500], so a 40k transcription got keywords
# from its opening only and a query about anything in the last thirty pages
# scored as though the entry had never mentioned it. The window is a budget, not
# a slice that could cut the only mention of a project in half.
KEYWORD_EXTRACT_WINDOW = max(1000, int(os.getenv("MEM_KEYWORD_WINDOW", "8000")))
KEYWORD_EXTRACT_OVERLAP = max(0, min(1000, int(os.getenv("MEM_KEYWORD_OVERLAP", "500"))))
# A warning about cost, deliberately not a limit: a cap would reintroduce the
# exact silent tail-drop the windowing replaced.
KEYWORD_EXTRACT_WARN_WINDOWS = 6
# Cap on the union. Keywords are a *boost* (any match adds a fixed amount and
# then breaks), so a longer list widens recall and slightly widens the set of
# things that can spuriously match. Bounded so the payload stays small -- it is
# duplicated onto every chunk of the entry.
KEYWORD_LIMIT = max(5, int(os.getenv("MEM_KEYWORD_LIMIT", "20")))

# The save path runs both extraction passes over the SAME windows, so the
# people call of each window can reuse the keyword call's prompt evaluation
# (see extract_diary_signals). The keyword geometry is the one that pays the
# full prompt evaluation, so it sets the shape; MEM_PEOPLE_WINDOW /
# MEM_PEOPLE_OVERLAP now tune only the standalone names-only path
# (_extract_people_names, reached from find_people_candidates).
_EXTRACT_WINDOW = KEYWORD_EXTRACT_WINDOW
_EXTRACT_OVERLAP = KEYWORD_EXTRACT_OVERLAP
_EXTRACT_WARN_WINDOWS = KEYWORD_EXTRACT_WARN_WINDOWS


def _clean_keywords(values, limit: int = 0) -> list:
    """Lowercase, strip, dedupe case-insensitively, keep first-seen order.

    Order matters: the per-window prompt is asked for the *most important*
    keywords first, so truncating to the limit keeps the best ones rather than
    an arbitrary slice of a set.
    """
    seen = set()
    out = []
    for value in values or []:
        if not isinstance(value, str):
            continue
        keyword = value.strip().lower()
        if not keyword or keyword in seen:
            continue
        seen.add(keyword)
        out.append(keyword)
    return out[:limit] if limit else out


async def _extract_keywords_for_window(text: str, label: str) -> list:
    """One keyword pass over one already-built window text.

    The instruction travels at the END of the user message and the system
    message is the shared preamble, so the people call that follows this one
    (extract_diary_signals) reuses this request's prompt evaluation up to the
    instruction tail. Errors propagate: the caller's per-window handler decides
    what a failed window costs the union.
    """
    raw = await get_llm_response(
        f"{text}\n\n{_KEYWORD_EXTRACT_TASK}",
        system=_EXTRACT_PREAMBLE,
        model=TINY_MODEL, base_url=TINY_LLM_URL, label=label, format=KEYWORD_JSON_SCHEMA)
    raw = re.sub(r"```[a-z]*\n?", "", raw).strip()
    json_match = re.search(r'\{[^{}]*"keywords"[^{}]*\}', raw, re.DOTALL)
    if not json_match:
        logger.debug(f"[{label}] had no JSON object")
        return []
    data = json.loads(json_match.group())
    return _clean_keywords(data.get("keywords", []))


async def extract_diary_keywords(name: str, content: str) -> list:
    """Use the query LLM to extract searchable keywords from a diary entry.

    Runs once per window (see text_windows) and unions the results, so keywords
    come from the whole entry rather than its first paragraph. This is the
    keywords-only pass; the save path uses extract_diary_signals instead, which
    pairs each keyword call with the people call of the same window so the
    second one is a prompt-cache hit.

    Returns a list of lowercase keyword strings, capped at KEYWORD_LIMIT.
    Falls back to an empty list on any error so saves are never blocked.
    """
    windows = text_windows(content, KEYWORD_EXTRACT_WINDOW, KEYWORD_EXTRACT_OVERLAP)
    logger.debug(
        f"[extract_diary_keywords] started (content_len={len(content)}, windows={len(windows)})"
    )
    if len(windows) > KEYWORD_EXTRACT_WARN_WINDOWS:
        logger.warning(
            f"[extract_diary_keywords] entry is {len(content)} chars, so keyword extraction "
            f"runs {len(windows)} times — raise MEM_KEYWORD_WINDOW to trade recall for cost"
        )
    found = []
    for index, window in enumerate(windows):
        # The entry name goes on every window, not just the first: a window from
        # the middle of a long entry has no other way to know which entry it is
        # a fragment of, and the name is one of the better keywords anyway.
        text = f"{name}\n{window}" if name else window
        try:
            found.extend(await _extract_keywords_for_window(
                text, f"extract_diary_keywords window {index + 1}/{len(windows)}"))
        except Exception as exc:
            # One bad window must not discard the keywords the others found.
            logger.debug(
                f"[extract_diary_keywords] window {index + 1}/{len(windows)} failed: {exc}"
            )
    keywords = _clean_keywords(found, KEYWORD_LIMIT)
    logger.debug(f"[extract_diary_keywords] extracted: {keywords}")
    return keywords


# ---------------------------------------------------------------------------
# People auto-linking: extract person names from diary content and create
# MENTIONS edges to matching People facts.
# ---------------------------------------------------------------------------
_PEOPLE_EXTRACT_TASK = load_prompt("extract/diary-people-task")

# Name extraction runs per window, so these control both the coverage of a long
# entry and the cost of scanning it. The window must fit the extractor's context
# or Ollama rejects the length; the overlap catches a name split across a
# boundary, which both halves would otherwise drop.
PEOPLE_EXTRACT_WINDOW = max(1000, int(os.getenv("MEM_PEOPLE_WINDOW", "6000")))
PEOPLE_EXTRACT_OVERLAP = max(0, min(1000, int(os.getenv("MEM_PEOPLE_OVERLAP", "600"))))
# Above this many windows an entry is worth telling the operator about: each
# window is its own LLM call. This warns, it does not truncate.
PEOPLE_EXTRACT_WARN_WINDOWS = 6

# Output budget for ONE window's JSON array. It is a budget, not a formality:
# a dense 6000-char window can easily hold thirty-odd names, and at 200 tokens
# the model hit the cap mid-array on a real 30k-char entry. The parse then
# found no JSON object, the window was skipped, and the names it had already
# emitted were lost with no error anywhere -- the silent-recall-loss shape this
# windowing exists to prevent. Raising it costs generation time only when a
# window really is that dense; a sparse window stops well short of it.
# Sizing rule of thumb: a name is ~4 tokens in JSON, so 800 covers ~200 names.
PEOPLE_EXTRACT_MAX_TOKENS = max(
    200, int(os.getenv("MEM_PEOPLE_EXTRACT_TOKENS") or 800)
)


async def _extract_names_for_window(text: str, label: str) -> list:
    """One people pass over one already-built window text, through the decode guard.

    Same prefix discipline as `_extract_keywords_for_window`: the instruction
    sits at the END of the user message and the system message is the shared
    preamble, so a keyword call over the same window text makes this one a
    prompt-cache hit. A genuine `[]` means "no people in this window" and must
    not be retried; a sentence of `A A A` does not parse to an array and must
    be. That is why the predicate is the parse, not emptiness. An unparseable
    answer is reported and yields no names; an exception propagates to the
    caller's per-window handler.
    """
    raw = await get_extraction_response(
        f"{text}\n\n{_PEOPLE_EXTRACT_TASK}",
        system=_EXTRACT_PREAMBLE,
        model=TINY_MODEL,
        base_url=TINY_LLM_URL,
        num_predict=PEOPLE_EXTRACT_MAX_TOKENS,
        label=label,
        is_good=lambda answer: parse_people_name_array(answer) is not None,
        format=PEOPLE_JSON_SCHEMA,
    )
    names = parse_people_name_array(raw)
    if names is None:
        logger.warning(
            f"[{label}] no JSON array in the answer — this window "
            f"contributes no names"
        )
        return []
    return clean_extracted_people_names(names)


def people_extract_windows(content: str, window: int = 0, overlap: int = 0) -> list:
    """Split diary content into overlapping windows for name extraction.

    The old code sent ``content[:2000]`` — one call, and only the opening of the
    entry. On a 40k-char transcription every person named after character 2000
    was silently missed, so their MENTIONS edge was never created. Splitting
    into overlapping windows is the fix; the overlap is what stops a name that
    straddles a boundary from being cut in half and lost by both halves.

    Windows are returned in order and a doc that fits the window is a single
    element, so short entries cost exactly what they always did.
    """
    size = window or PEOPLE_EXTRACT_WINDOW
    step = size - min(overlap or PEOPLE_EXTRACT_OVERLAP, size - 1)
    body = normalize_text(content or "")
    if not body.strip():
        return []
    if len(body) <= size:
        return [body]
    return [body[i:i + size] for i in range(0, len(body), step)]


async def _extract_people_names(content: str) -> list:
    """Return a list of person name strings extracted from diary content via LLM.

    Runs once per window (see people_extract_windows) and unions the results.
    Every name in the entry has to be seen by the extractor, not just the ones
    that happen to fall in the first paragraph.

    This is the names-only pass, reached from find_people_candidates and as
    `_auto_link_people`'s fallback; the save path uses extract_diary_signals
    instead, which pairs each people call with the keyword call of the same
    window so the second one is a prompt-cache hit.
    """
    windows = people_extract_windows(content)
    logger.debug(
        f"[extract_people_names] started (content_len={len(content)}, windows={len(windows)})"
    )
    if len(windows) > PEOPLE_EXTRACT_WARN_WINDOWS:
        # Every window is a separate LLM round trip, so a very long entry is
        # genuinely expensive. Warn rather than cap: capping would silently drop
        # the tail, which is the exact defect the windowing replaced.
        logger.warning(
            f"[extract_people_names] entry is {len(content)} chars, so name extraction "
            f"runs {len(windows)} times — raise MEM_PEOPLE_WINDOW to trade recall for cost"
        )
    found = []
    for index, window in enumerate(windows):
        label = f"extract_people_names window {index + 1}/{len(windows)}"
        try:
            found.extend(await _extract_names_for_window(window, label))
        except Exception as exc:
            # One bad window must not discard the names the other windows found.
            # Logged at WARNING, not DEBUG: production runs at WARNING, and a
            # silent empty window is indistinguishable from "no people here" —
            # which is how "granite is unresponsive on name extraction" was
            # reported while the log held the 500 that caused it.
            logger.warning(f"[{label}] failed: {type(exc).__name__}: {exc}")

    # clean_extracted_people_names already dedupes within a call, but each
    # window is a separate call and a name can span the overlap, so dedupe
    # across the union too.
    extracted = clean_extracted_people_names(found)
    logger.debug(f"[extract_people_names] completed (count={len(extracted)})")
    return extracted


async def extract_diary_signals(name: str, content: str) -> tuple:
    """Extract keywords AND person names in one interleaved pass per window.

    The save path used to run two separate window loops over the same entry:
    every window was prompt-evaluated once for keywords and then again, from
    scratch, for people names. Both passes read the same text through the same
    model (TINY_MODEL), so the loops are interleaved here —
    `for window: keywords(window); people(window)` — and both calls share one
    prompt shape: `_EXTRACT_PREAMBLE` as the system message, then the window
    text, then the task's instruction at the end. The common token prefix is
    therefore the whole window, Ollama serves the second call of each window
    from its KV cache, and only the instruction tail plus the answer are
    evaluated again.

    The two tasks stay two calls on purpose: a model asked for two fields fills
    both, and a hallucinated name becomes a wrong MENTIONS edge while a bad
    keyword is only a mild boost. Each call keeps its own guard and its own
    per-window try/except, so one bad window still cannot discard the other
    windows' results.

    Returns `(keywords, names)`, cleaned and capped exactly as each extractor's
    own callers expect.
    """
    windows = text_windows(content, _EXTRACT_WINDOW, _EXTRACT_OVERLAP)
    logger.debug(
        f"[extract_diary_signals] started (content_len={len(content)}, windows={len(windows)})"
    )
    if len(windows) > _EXTRACT_WARN_WINDOWS:
        logger.warning(
            f"[extract_diary_signals] entry is {len(content)} chars, so each of the two "
            f"extraction passes runs {len(windows)} times — raise MEM_KEYWORD_WINDOW "
            f"to trade recall for cost"
        )
    keywords, found_names = [], []
    for index, window in enumerate(windows):
        # The entry name leads every window — a middle window has no other way
        # to know which entry it is a fragment of, and it keeps the two calls'
        # user messages byte-identical up to the instruction tail.
        text = f"{name}\n{window}" if name else window
        try:
            keywords.extend(await _extract_keywords_for_window(
                text, f"extract_diary_keywords window {index + 1}/{len(windows)}"))
        except Exception as exc:
            logger.debug(
                f"[extract_diary_keywords] window {index + 1}/{len(windows)} failed: {exc}"
            )
        try:
            found_names.extend(await _extract_names_for_window(
                text, f"extract_people_names window {index + 1}/{len(windows)}"))
        except Exception as exc:
            logger.warning(
                f"[extract_people_names window {index + 1}/{len(windows)}] "
                f"failed: {type(exc).__name__}: {exc}"
            )
    return (
        _clean_keywords(keywords, KEYWORD_LIMIT),
        clean_extracted_people_names(found_names),
    )


async def _bind_people_llm(prompt: str, system: str = "", num_predict: int = 0) -> str:
    """The resolver's own LLM hop, with the same decode guard as extraction.

    `resolve_people_candidates` takes the callable, which is the seam that lets
    this be one function instead of a second copy of the retry inside a pure,
    dependency-light module. The model stays the judgement model — it is
    disambiguating names, not extracting them — but the fault being guarded is
    the same one: a greedy decode that loops and returns nothing to parse.
    """
    return await get_extraction_response(
        prompt,
        system=system,
        model=SMALL_MODEL, base_url=SMALL_LLM_URL,
        num_predict=num_predict,
        label="resolve_people_candidates",
        is_good=lambda text: "{" in str(text or ""),
        format=PEOPLE_BIND_JSON_SCHEMA,
    )


async def find_people_candidates(entry_id: str, content: str, user_id: str) -> list:
    """Extract person names from content and return matching People facts as candidates.

    Returns a list of dicts: {id, name, text, score, already_linked}.
    Does NOT create any edges.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver or not content:
        return []
    names = await _extract_people_names(content)
    if not names:
        return []
    from fact_manager import db_find_people_matches

    candidates = []
    people_matches = await db_find_people_matches(names, user_id)
    with neo4j_driver.session() as s:
        for person in people_matches:
            linked = s.run(
                    """
                    MATCH (f:Fact {id: $fid, userId: $userId})
                    MATCH (d:DiaryEntry {id: $did, userId: $userId})
                    RETURN EXISTS((d)-[:MENTIONS]->(f)) AS already_linked
                    """,
                    userId=user_id, did=entry_id, fid=person["id"],
            ).single()
            candidates.append({
                "id": person["id"],
                "name": person["name"],
                "text": (person.get("text") or "")[:120],
                "score": person.get("score", 0),
                "already_linked": bool(linked and linked["already_linked"]),
            })
    # Deduplicate by fact id
    seen = set()
    unique = []
    for c in candidates:
        if c["id"] not in seen:
            seen.add(c["id"])
            unique.append(c)
    return sorted(unique, key=lambda c: (-c.get("score", 0), (c.get("name") or "").casefold()))


async def _auto_link_people(entry_id: str, content: str, user_id: str,
                             fact_ids: Optional[list] = None,
                             names: Optional[list] = None) -> int:
    """Reconcile automatically detected People links for a diary entry.

    If fact_ids is provided, link exactly those facts (skipping LLM extraction).
    Otherwise resolve `names` — when the caller already extracted them (the
    save/update paths do, so the entry is not read a second time) — or extract
    them from content, and link the resolved People facts. `names=[]` means
    "extracted, and there were none" and is used as-is; only `None` means
    nobody extracted yet. Returns count of new edges created.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        return 0
    if fact_ids is None:
        # Auto mode: resolve candidates from the names and remove stale auto links.
        if names is None:
            names = await _extract_people_names(content) if content else []
        created = 0
        from fact_manager import db_find_people_matches

        people_matches = await db_find_people_matches(names, user_id)
        people_matches = await resolve_people_candidates(
            names, content, people_matches, _bind_people_llm
        )
        person_ids = [person["id"] for person in people_matches]
        with neo4j_driver.session() as s:
            s.run(
                """
                MATCH (d:DiaryEntry {id: $did, userId: $userId})-[r:MENTIONS]->(f:Fact)
                WHERE coalesce(r.source, 'manual') = 'auto'
                  AND NOT f.id IN $personIds
                SET d.updatedAt = datetime(), f.updatedAt = datetime()
                DELETE r
                """,
                did=entry_id, userId=user_id, personIds=person_ids,
            )
            for person in people_matches:
                result = s.run(
                        """
                        MATCH (d:DiaryEntry {id: $did, userId: $userId})
                        MATCH (f:Fact {id: $fid, userId: $userId})
                        WHERE NOT (d)-[:MENTIONS]->(f)
                        MERGE (d)-[r:MENTIONS]->(f)
                        SET r.source = 'auto'
                        SET d.updatedAt = datetime(), f.updatedAt = datetime()
                        RETURN count(f) AS n
                        """,
                        did=entry_id, userId=user_id, fid=person["id"],
                ).single()
                if result:
                    created += result["n"]
    else:
        # Explicit mode: link only the given fact IDs
        created = 0
        with neo4j_driver.session() as s:
            for fid in fact_ids:
                result = s.run(
                    """
                    MATCH (d:DiaryEntry {id: $did, userId: $userId})
                    MATCH (f:Fact {id: $fid, userId: $userId})
                    WHERE NOT (d)-[:MENTIONS]->(f)
                    MERGE (d)-[r:MENTIONS]->(f)
                    SET r.source = 'manual'
                    SET d.updatedAt = datetime(), f.updatedAt = datetime()
                    RETURN count(f) AS n
                    """,
                    did=entry_id, userId=user_id, fid=fid
                )
                row = result.single()
                if row:
                    created += row["n"]
    if created:
        logger.debug(f"[auto_link_people] diary {entry_id}: linked {created} new People fact(s)")
    return created


async def sync_diary_mentions(entry_id: str, user_id: str,
                             linked_facts: list) -> None:
    """Make an entry's MENTIONS edges exactly `linked_facts`.

    Extracted from `db_save_diary` because the metadata-only path needs it and
    a second copy would be a second definition of "what does `linked_facts`
    mean" to drift. The whole reason it is a function rather than an inline
    block is the failure this fixes: a client holding a 40k transcription it
    cannot resend had no valid call for "attach these facts to that entry" --
    `db_save_diary` would need the body again, and the metadata-only path
    accepted only `metadata`. So the client sent an empty body with the fact ids
    attached and was refused, three times over three days.

    Two edges removed and one added, all inside one transaction. `[]` is a real
    value here (clear them all) rather than an absent one, which is why the
    caller distinguishes `None` from `[]` before it gets here.

    `NOT f.id IN $factIds` is correct because `IN` is the operator that takes a
    list on the right; see AGENTS.md on a list on the right of a property test
    comparing for equality and matching nothing, silently.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        return
    with neo4j_driver.session() as s:
        if linked_facts:
            # Drop the links the incoming list took away. Without this,
            # attaching a fact after a wrong id was sent would accumulate
            # rather than correct, and nothing downstream could tell.
            s.run(
                """
                MATCH (d:DiaryEntry {id: $id, userId: $userId})-[r:MENTIONS]->(f:Fact)
                WHERE NOT f.id IN $factIds
                SET d.updatedAt = datetime(), f.updatedAt = datetime()
                DELETE r
                """,
                id=entry_id, userId=user_id, factIds=linked_facts,
            )
            s.run(
                """
                MATCH (d:DiaryEntry {id: $id, userId: $userId})
                MATCH (f:Fact) WHERE f.id IN $factIds
                MERGE (d)-[r:MENTIONS]->(f)
                SET r.source = 'manual'
                SET d.updatedAt = datetime(), f.updatedAt = datetime()
                """,
                id=entry_id, userId=user_id, factIds=linked_facts,
            )
        else:
            # An explicit empty list clears them.
            s.run(
                """
                MATCH (d:DiaryEntry {id: $id, userId: $userId})
                SET d.updatedAt = datetime()
                WITH d
                MATCH (d)-[r:MENTIONS]->()
                DELETE r
                """,
                id=entry_id, userId=user_id,
            )


async def _timed_fanout(label: str, coro):
    t = time.perf_counter()
    try:
        result = await coro
        return result, int((time.perf_counter() - t) * 1000), None
    except Exception as e:
        logger.warning("diary_save_stats %s sync failed: %s", label, e)
        return None, int((time.perf_counter() - t) * 1000), str(e)


async def _classify_new_diary_scope(doc_id, user_id, neo4j_driver, qdrant) -> bool:
    """Classify a just-committed diary entry that arrived without scope.

    The save path linked only caller-supplied client/context, so a GUI-created
    entry -- whose form sends no scope at all -- stayed unclassified until the
    next restart's ``llm_backfill_scope`` pass. This runs the same
    ``_classify_and_link_diary`` that pass uses, on the committed row (so the
    corrected text and the fan-out's MENTIONS edges are the evidence), then
    syncs just this entry's Qdrant payload. Returns whether it linked.
    Never stamps a transient classifier failure: that stays the backfill's
    to retry, exactly as ``_classify_and_link_diary`` itself guarantees.
    """
    if not SCOPE_BACKFILL_ENABLED:
        return False
    clients = db_list_clients(user_id)
    if not clients:
        return False
    with neo4j_driver.session() as s:
        rows = list(s.run(
            "MATCH (d:DiaryEntry {id: $id, userId: $userId}) "
            "RETURN d.id AS id, d.name AS name, d.content AS content, d.keywords AS keywords, "
            "size([(d)-[:FOR_CLIENT]->(:Client) | 1]) as scope_count, "
            "coalesce(d.scopeManual, false) as scope_manual",
            id=doc_id, userId=user_id,
        ))
    if not rows:
        return False
    row = dict(rows[0])
    # `db_save_diary` is also the reprocess/rewrite path, not only create.
    # An entry that already has scope keeps it: a re-save that omits
    # client/context must not have a guess pile links onto (or a checked
    # verdict re-derived onto) a human-set or previously classified entry.
    if row.get("scope_count") or row.get("scope_manual"):
        return False
    item = row
    sig = _scope_signature(clients)
    scope_snapshot = await asyncio.to_thread(_capture_scope_snapshot, user_id, neo4j_driver)
    linked = await _classify_and_link_diary(
        item, clients, user_id, asyncio.Semaphore(1), neo4j_driver, sig, scope_snapshot)
    await _backfill_qdrant(user_id, neo4j_driver, qdrant, only_ids={doc_id})
    await publish_db_event(user_id, "diary_changed", {
        "action": "update",
        "id": doc_id,
    })
    logger.info("diary scope classified on create: id=%s linked=%s", doc_id, linked)
    return linked


async def db_save_diary(content: str, user_id: str, timestamp: str, name: str, metadata: Optional[dict] = None, linked_facts: Optional[list] = None, client_id: Optional[str] = None, context_id: Optional[str] = None) -> str:
    """Upsert a diary entry keyed by user + timestamp. Returns the ISO timestamp string.
    Optional linked_facts is a list of fact IDs to create MENTIONS relationships.
    Optional client_id and context_id link the entry to a Client and/or Context.
    """
    started = time.perf_counter()
    qdrant = await get_qdrant()
    neo4j_driver = get_neo4j()
    if not qdrant or not neo4j_driver:
        raise RuntimeError("Database connections not established.")

    # Apply this client's mishear rules before ANYTHING derives from the text.
    # The keyword/participant extraction below, the commitments and decisions
    # parsed out of the body, and the vector embedded a few lines down all read
    # what this returns. Correcting after the write would fix the stored text and
    # leave everything already derived from the mishear in place.
    content, name, _corrections = _correct_inbound_text(content, name, user_id, client_id)

    # Derive a stable ID from user + timestamp so the same timestamp always maps to the same node
    doc_id   = _diary_id(user_id, timestamp)
    # Keep a plain date string for display / grouping purposes
    entry_date = timestamp[:10]

    # Both extraction passes in one interleaved window loop: keywords feed the
    # payload below and the names ride to _auto_link_people at the end, which
    # would otherwise re-read the whole entry a second time. See
    # extract_diary_signals for why the two calls share one prompt shape.
    keywords, people_names = await extract_diary_signals(name or "", content)

    payload = {"content": content, "name": name, "date": entry_date, "timestamp": timestamp, "userId": user_id}
    if keywords:
        payload["keywords"] = keywords
        if not metadata:
            metadata = {}
        metadata["keywords"] = ", ".join(keywords)
    if metadata:
        payload["metadata"] = metadata

    # Add client/context info to payload if provided
    if client_id:
        client_info = _resolve_client_by_id(client_id, user_id)
        if client_info:
            payload["clientId"] = client_id
            payload["clientName"] = client_info["name"]
    if context_id:
        ctx_info = _resolve_context_by_id(context_id, user_id)
        if ctx_info:
            payload["contextId"] = context_id
            payload["contextName"] = ctx_info["name"]

    # Qdrant — upsert by the stable doc_id so re-saving replaces the vector.
    # Long entries are split into chunk points; embedding happens inside here and
    # before the Neo4j MERGE below, so a failed embed leaves no entry behind.
    await _upsert_diary_points(qdrant, doc_id, content, payload, prefix=name)

    neo4j_props = "d.date = $date, d.timestamp = $timestamp, d.content = $content, d.name = $name, d.updatedAt = datetime()"
    if keywords:
        neo4j_props += ", d.keywords = $keywords"
    if metadata:
        neo4j_props += ", d.metadata = $metadata"

    with neo4j_driver.session() as s:
        params = dict(userId=user_id, id=doc_id, date=entry_date, timestamp=timestamp, content=content, name=name)
        if keywords:
            params["keywords"] = keywords
        if metadata:
            params["metadata"] = json.dumps(metadata)
        s.run(
            f"""
            MERGE (u:User {{id: $userId}})
            MERGE (d:DiaryEntry {{id: $id, userId: $userId}})
            SET {neo4j_props}
            MERGE (u)-[:WROTE_DIARY]->(d)
            """,
            **params
        )

        # Link to Client if provided
        if client_id:
            await link_diary_to_client(doc_id, client_id, user_id)

        # Link to Context if provided
        if context_id:
            await link_diary_to_context(doc_id, context_id, user_id)

        # A client/project handed to the save form is the user's answer, not a
        # hint. Without this stamp nothing downstream can tell it apart from a
        # guess, and a full reclassify would clear the links and re-derive them.
        if client_id or context_id:
            _stamp_manual_scope(doc_id, "DiaryEntry", user_id)

        # Sync linked facts: only modify MENTIONS if explicitly provided
        if linked_facts is not None:
            await sync_diary_mentions(doc_id, user_id, linked_facts)

    await publish_db_event(user_id, "diary_changed", {
        "action": "add",
        "id": doc_id,
        "date": entry_date,
        "timestamp": timestamp
    })
    # Post-commit fan-out: independent syncs run concurrently. Each is timed
    # and failure-isolated so one sync does not block others or fail the save.
    fanout_started = time.perf_counter()
    (people_res, people_ms, people_err), (actions_res, actions_ms, actions_err), \
        (decisions_res, decisions_ms, decisions_err), (deliverables_res, deliverables_ms, deliverables_err) = await asyncio.gather(
        _timed_fanout("people", _auto_link_people(doc_id, content, user_id, names=people_names)),
        _timed_fanout("actions", sync_actions_from_text(
            doc_id, "DiaryEntry", user_id, content,
            today=(entry_date or "")[:10] or None,
            client_id=client_id, context_id=context_id)),
        _timed_fanout("decisions", sync_decisions_from_text(
            doc_id, "DiaryEntry", user_id, content,
            today=(entry_date or "")[:10] or None,
            decided_at=(entry_date or "")[:10] or None,
            client_id=client_id, context_id=context_id)),
        _timed_fanout("deliverables", sync_deliverables_from_text(
            doc_id, "DiaryEntry", user_id, content,
            delivered_at=(entry_date or "")[:10] or None,
            client_id=client_id, context_id=context_id)),
    )
    # Scope classification on create, when the caller gave none. Explicit
    # client/context is the user's answer (stamped manual above) and must
    # never be re-derived by a guess. Runs after the fan-out so the people
    # pass's MENTIONS edges exist for the classifier's fast path. Failure
    # isolated like the fan-out: the entry is already committed, and an
    # unclassified entry is the backfill's to retry, not a failed save.
    scope_linked = None
    scope_ms = 0
    if not client_id and not context_id:
        scope_started = time.perf_counter()
        try:
            scope_linked = await _classify_new_diary_scope(doc_id, user_id, neo4j_driver, qdrant)
        except Exception as exc:
            logger.warning(f"diary scope classification on create failed for {doc_id}: {exc}")
        scope_ms = int((time.perf_counter() - scope_started) * 1000)

    people_linked = int(people_res) if isinstance(people_res, (int, float)) and not isinstance(people_res, bool) else 0
    actions_sync = actions_res if isinstance(actions_res, dict) else {"ok": False, "error": actions_err}
    decisions_sync = decisions_res if isinstance(decisions_res, dict) else {"ok": False, "error": decisions_err}
    deliverables_sync = deliverables_res if isinstance(deliverables_res, dict) else {"ok": False, "error": deliverables_err}

    def _sync_stat(d, ms, err):
        out = {k: d.get(k) for k in ("ok", "created", "updated", "closed") if isinstance(d, dict)}
        out["elapsed_ms"] = ms
        if err:
            out["error"] = err
            out.setdefault("ok", False)
        return out

    logger.info(
        "diary_save_stats %s",
        json.dumps({
            "action": "save",
            "entry_id": doc_id,
            "user_id": user_id,
            "content_chars": len(content or ""),
            "keywords": len(keywords or []),
            "people_extracted": len(people_names or []),
            "people_linked": people_linked,
            "people_elapsed_ms": people_ms,
            "people_error": people_err,
            "actions": _sync_stat(actions_sync, actions_ms, actions_err),
            "decisions": _sync_stat(decisions_sync, decisions_ms, decisions_err),
            "deliverables": _sync_stat(deliverables_sync, deliverables_ms, deliverables_err),
            "client_id": bool(client_id),
            "context_id": bool(context_id),
            "scope_linked": scope_linked,
            "scope_ms": scope_ms,
            "fanout_elapsed_ms": int((time.perf_counter() - fanout_started) * 1000),
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }, default=str),
    )
    return timestamp


# A search hit is a lead, not a read: the body is capped so a search never puts
# whole diary entries into the caller's context. Every consumer already rendered
# a snippet of it (the GUI 60 characters, the meeting brief 200) and the full
# entry is one by-id read away.
SEARCH_PREVIEW_CHARS = 500


def _content_preview(text):
    """The head of a body for a search result - never the whole thing."""
    if not isinstance(text, str) or len(text) <= SEARCH_PREVIEW_CHARS:
        return text
    return text[:SEARCH_PREVIEW_CHARS].rstrip() + "…"


async def db_search_diary(query: str, user_id: str, limit: int = 3, top_p: float = 0.4, client: Optional[str] = None, context: Optional[str] = None, after: Optional[str] = None, before: Optional[str] = None, person: Optional[str] = None) -> list:
    """Vector-similarity search across the diary collection with mention enrichment.

    Uses LLM query rewriting for multi-variant search and boosts results whose
    stored keywords match the query terms.

    ``client``/``context`` **prioritise and never exclude**, exactly as in
    ``db_search_memories``: they are resolved to canonical stored names and turned
    into a ``scopeStrength`` ranking, while every entry stays a candidate. A
    ``FieldCondition`` on ``clientName`` did both wrong things at once -- it
    compared a raw user string against the stored name (so ``"DB"`` matched
    nothing at all and the search came back empty), and it deleted the very
    entries ``scopeStrength`` needs in order to rank the rest.
    """
    from fact_manager import (DATE_WINDOW_FETCH_MULTIPLIER, rewrite_search_query,
                             _db_relevant_scope, _record_scope_ids)

    started = time.perf_counter()
    qdrant = await get_qdrant()
    neo4j_driver = get_neo4j()
    if not qdrant or not neo4j_driver:
        raise RuntimeError("Database connections not established.")

    # 0. Resolve the requested scope up front, so the query rewriter and the
    #    ranking both work off the stored spellings rather than whatever the
    #    caller typed. An unresolvable name resolves to None, which means "no
    #    scope signal" -- never "no results".
    scope = db_plan_search_scope(client, context, user_id)
    want_client = scope["client"]
    want_context = scope["context"]

    # 1. Rewrite query into keyword variants for better semantic coverage
    rewrite_started = time.perf_counter()
    query_variants = await rewrite_search_query(query, client=want_client, context=want_context)
    rewrite_ms = int((time.perf_counter() - rewrite_started) * 1000)
    # A chunked entry contributes one point per chunk, so each entry can appear
    # several times in a single result set. Over-fetch or a long entry crowds
    # every other entry out of the window before the merge below can collapse it.
    fetch_limit = max(limit * 4 * CHUNK_FETCH_MULTIPLIER, 20)
    # A window or a person is applied after the fetch, so the fetch has to reach
    # further: post-filtering one page sized for an unfiltered query is how a
    # one-month window over a three-year diary returns nothing.
    if after or before or person:
        fetch_limit *= DATE_WINDOW_FETCH_MULTIPLIER

    # Phase 3: when the caller has access to shared vaults the owner filter widens.
    # The ids only widen the raw match — an owner's record below must then clear
    # record_visible() against the caller's grants before it can appear, so the
    # count is a candidate set, not a permission.
    scope_map = sharing.accessible_owner_scope(user_id)
    owners = scope_map["owners"] if scope_map else None
    owner_ids = sharing.readable_owner_ids(user_id)
    if owner_ids and owner_ids != [user_id]:
        conditions = [FieldCondition(key="userId", match=MatchAny(any_=owner_ids))]
    else:
        conditions = [FieldCondition(key="userId", match=MatchValue(value=user_id))]
    filt = Filter(must=conditions)

    # 2. Multi-variant vector search — merge by best score per entry
    all_results: dict = {}  # id -> {payload, score}
    # Points whose owner is not the caller and whose primary scope is not
    # granted. NOT dropped here: an entry whose only scope evidence is a
    # RELEVANT_TO link is reachable through that link's target, and those ids
    # are not in the payload. Held aside, resolved by one batched pass after the
    # loop, and only then kept or dropped.
    pending: dict = {}  # id -> {point, score}
    for variant_query, weight in query_variants:
        vec = await get_embedding(variant_query)
        result = await qdrant.query_points(
            collection_name=DIARY_COLLECTION,
            query=vec,
            query_filter=filt,
            limit=fetch_limit,
            with_payload=True,
            score_threshold=0.0,  # apply threshold after merging and boosting
        )
        variant_lower = variant_query.lower()
        for r in result.points:
            # Phase 3: an owner's record only counts once it is visible through
            # this caller's grants. Own records always are.
            owner = (r.payload or {}).get("userId") or user_id
            if owner != user_id and not sharing.record_visible(
                owner,
                (r.payload or {}).get("clientId"),
                (r.payload or {}).get("contextId"),
                owners,
            ):
                entry_id = parent_of(r.id, r.payload)
                if entry_id not in pending or r.score * weight > pending[entry_id]["score"]:
                    pending[entry_id] = {"point": r, "score": r.score * weight}
                continue
            score = r.score * weight

            # Boost if variant matches the entry name
            name = r.payload.get("name") or ""
            if name:
                name_lower = name.lower()
                if variant_lower == name_lower:
                    score += 0.5
                elif variant_lower in name_lower or name_lower in variant_lower:
                    score += 0.2

            # Boost if variant matches any stored keyword
            stored_kws = r.payload.get("keywords") or []
            if not stored_kws and "metadata" in r.payload and r.payload["metadata"] and "keywords" in r.payload["metadata"]:
                meta_kws = r.payload["metadata"]["keywords"]
                if isinstance(meta_kws, str):
                    stored_kws = [kw.strip() for kw in meta_kws.split(",") if kw.strip()]
                elif isinstance(meta_kws, list):
                    stored_kws = meta_kws

            for kw in stored_kws:
                kw_lower = kw.lower()
                if variant_lower == kw_lower:
                    score += 0.4
                    break
                elif variant_lower in kw_lower or kw_lower in variant_lower:
                    score += 0.15
                    break

            # Key by the entry, not the point: a chunked entry owns one point per
            # chunk and all of them carry the same payload keys, so the filters
            # above and the boosts here behave identically on every chunk.
            entry_id = parent_of(r.id, r.payload)
            if entry_id not in all_results or score > all_results[entry_id]["score"]:
                all_results[entry_id] = {"point": r, "score": score}

    # Resolve the held-aside entries: one batched RELEVANT_TO pass, then keep the
    # ones a grant actually covers and drop the rest.
    if owners and pending:
        rel_ids = _record_related_ids_sync(neo4j_driver, list(pending))
        for rid, v in pending.items():
            p = v["point"].payload or {}
            owner = p.get("userId") or user_id
            if not sharing.record_visible_related(owner, rel_ids.get(rid, ()), owners):
                continue
            v["relatedIds"] = rel_ids.get(rid, set())
            all_results[rid] = v

    merged_count = len(all_results)

    # 2b. Narrowing filters. Unlike scope, these remove -- the caller who names a
    #     date or a person has said which entries are in question, not which are
    #     merely preferred. The diary payload carries `timestamp`, so no second
    #     read is needed here the way fact search needs one.
    date_filtered_out = 0
    if after or before:
        before_window = len(all_results)
        all_results = {
            rid: v for rid, v in all_results.items()
            if timestamp_in_window(
                (v["point"].payload or {}).get("timestamp")
                or (v["point"].payload or {}).get("date"),
                after, before)
        }
        date_filtered_out = before_window - len(all_results)

    person_filtered_out = 0
    person_resolved = None
    if person:
        # Resolve against the names this page already carries, then fall back to
        # the literal string. Nothing resolved means there is no stored record to
        # compare against -- and matching the nearest stranger is the exact defect
        # `people_match_allowed` exists to prevent.
        seen = set()
        for v in all_results.values():
            for name in ((v["point"].payload or {}).get("mentions") or ()):
                if isinstance(name, str) and name:
                    seen.add(name)
        canonical = resolve_person_name(person, sorted(seen)) or person
        person_resolved = canonical

        def _mentions_person(v):
            payload = v["point"].payload or {}
            for name in (payload.get("mentions") or ()):
                if isinstance(name, str) and mention_in_text(name, canonical):
                    return True
            return (mention_in_text(payload.get("content"), canonical)
                    or mention_in_text(payload.get("name"), canonical))

        before_person = len(all_results)
        all_results = {rid: v for rid, v in all_results.items() if _mentions_person(v)}
        person_filtered_out = before_person - len(all_results)

    # 3. Scope ranking, before the top_p cut. Ordering has to happen first so the
    #    limit is spent on the entries the caller asked for; the threshold still
    #    runs on the blended `score` alone, which is this path's existing
    #    (inconsistent with fact search) behaviour and is deliberately unchanged.
    relevant_by_id = _db_relevant_scope(neo4j_driver, user_id, list(all_results.keys()), owner_ids=owner_ids)
    status_map = db_get_client_status_map(user_id)
    for rid, v in all_results.items():
        p = v["point"].payload or {}
        meta = p.get("metadata") or {}
        cname = p.get("clientName") or meta.get("clientName", "")
        xname = p.get("contextName") or meta.get("contextName", "")
        rel = relevant_by_id.get(rid, {})
        text = p.get("content") or p.get("chunkText") or p.get("name") or ""
        v["scopeStrength"] = scope_strength(
            want_client,
            want_context,
            result_client=cname,
            result_context=xname,
            relevant_client_names=rel.get("clients", ()),
            relevant_context_names=rel.get("contexts", ()),
            record_text=text,
        )
        v["scopeClientTier"] = scope_axis_tier(want_client, cname, rel.get("clients", ()), text)
        v["scopeContextTier"] = scope_context_tier(want_context, xname, rel.get("contexts", ()), text)

    # Inactive clients are demoted -- unless the requested scope IS that client,
    # in which case the caller has said what they want and a hand-pinned inactive
    # status must not empty the answer.
    if status_map:
        for v in all_results.values():
            p = v["point"].payload or {}
            cname = (p.get("clientName") or (p.get("metadata") or {}).get("clientName", "") or "").lower()
            xname = (p.get("contextName") or (p.get("metadata") or {}).get("contextName", "") or "").lower()
            penalize = False
            if cname and cname != (want_client or "").lower():
                if status_map.get(cname) is False:
                    penalize = True
            if xname and xname != (want_context or "").lower():
                if status_map.get(f"{cname}/{xname}") is False or status_map.get(xname) is False:
                    penalize = True
            if penalize:
                v["score"] -= INACTIVE_PENALTY

    # Query-inferred scope is a score boost, not a ranking signal: it fires only
    # when the query text names a client and the caller asked for no scope.
    if not want_client:
        inferred_client, _ = infer_scope_from_text(query, user_id)
        if inferred_client:
            for v in all_results.values():
                p = v["point"].payload or {}
                cname = (p.get("clientName") or (p.get("metadata") or {}).get("clientName", "") or "").lower()
                if cname == inferred_client.lower() and status_map.get(cname) is not False:
                    v["score"] += INFERRED_SCOPE_BOOST

    passing = {rid: v for rid, v in all_results.items() if v["score"] >= top_p}

    # The best-scoring chunk of a long entry is usually not chunk 0, and only
    # chunk 0 carries the full content — the others deliberately store just
    # their slice. One batched retrieve fills them in, so the caller gets whole
    # entries rather than whichever fragment happened to match best.
    missing_content = {
        rid for rid, v in passing.items()
        if not (v["point"].payload or {}).get("content")
    }
    if missing_content:
        try:
            fetched = await qdrant.retrieve(
                collection_name=DIARY_COLLECTION,
                ids=list(missing_content),
                with_payload=True,
                with_vectors=False,
            )
            for point in fetched:
                item = passing.get(str(point.id))
                if not item:
                    continue
                full = (point.payload or {}).get("content")
                if full:
                    item["point"].payload = dict(item["point"].payload or {}, content=full)
                item["matchedChunk"] = (item["point"].payload or {}).get("chunkText")
        except Exception as exc:
            # Degrade to the fragment we already have rather than losing the hit.
            logger.warning(f"diary search: could not hydrate chunked entries: {exc}")

    # 4. Enrich with Neo4j MENTIONS and format output
    entries = []
    for rid, v in passing.items():
        r = v["point"]
        score = v["score"]
        date = r.payload.get("date")
        entry_ts = r.payload.get("timestamp", date)
        content = r.payload.get("content")
        name = r.payload.get("name")

        mentions = []
        with neo4j_driver.session() as s:
            # Phase 3: a shared owner's entry mentions facts in the owner's vault,
            # not the caller's — constrain the fact side to the entry's own vault
            # rather than to the caller's id.
            m_res = s.run(
                "MATCH (d:DiaryEntry)-[:MENTIONS]->(f:Fact) WHERE d.id = $id AND d.userId IN $ownerIds AND f.userId = d.userId RETURN f.id as id, f.text as text",
                id=str(rid), ownerIds=owner_ids or [user_id]
            )
            mentions = [{"id": mr["id"], "text": mr["text"]} for mr in m_res]

        entry = {
            "id": rid,
            "date": date,
            "timestamp": entry_ts,
            "content": _content_preview(content),
            "name": name,
            "score": score,
            "keywords": r.payload.get("keywords") or [],
            "clientName": r.payload.get("clientName"),
            "contextName": r.payload.get("contextName"),
            "metadata": r.payload.get("metadata") or {},
            "mentions": mentions,
            "ownerUserId": r.payload.get("userId") if r.payload.get("userId") and r.payload.get("userId") != user_id else None,
            "scopeStrength": v.get("scopeStrength", 0.0),
            "scope": {
                "requestedClient": want_client,
                "requestedContext": want_context,
                "strength": v.get("scopeStrength", 0.0),
                "clientTier": v.get("scopeClientTier"),
                "contextTier": v.get("scopeContextTier"),
                "unresolvedClient": scope["unresolvedClient"],
                "unresolvedContext": scope["unresolvedContext"],
            },
        }
        if v.get("matchedChunk"):
            entry["matchedChunk"] = v["matchedChunk"]
        # Only ever set on a read-only grant — the key is what hides the edit
        # controls. A related-only entry earns its permission from the grant on
        # the project it mentions, not from a primary scope it does not have.
        if sharing.record_read_only(user_id, r.payload.get("userId"),
                                    r.payload.get("clientId"),
                                    r.payload.get("contextId"), owners,
                                    v.get("relatedIds")):
            entry["readOnly"] = True
        # Visible only through a related project: the owner's own client and
        # project names are not this caller's to see.
        if sharing.primary_scope_hidden(r.payload.get("userId"),
                                        r.payload.get("clientId"),
                                        r.payload.get("contextId"),
                                        v.get("relatedIds"), owners):
            entry["clientName"] = None
            entry["contextName"] = None
            entry["primaryScopeHidden"] = True
        entries.append(entry)

    # Scope is the primary key and score the tiebreak within a scope tier, so the
    # limit is spent on the entries the caller asked for rather than on whichever
    # vector similarity happened to lead. Everything still returns: an entry
    # assigned elsewhere only ranks lower.
    entries.sort(key=lambda x: (x["scopeStrength"], x["score"]), reverse=True)
    results = entries[:limit]
    score_vals = [e.get("score", 0.0) for e in entries]
    log_search_stats(
        kind="diary",
        query=query,
        top_p=top_p,
        rewrite_variants=[q for q, _w in query_variants],
        rewrite_ms=rewrite_ms,
        scope_requested_client=want_client,
        scope_requested_context=want_context,
        scope_unresolved_client=scope["unresolvedClient"],
        scope_unresolved_context=scope["unresolvedContext"],
        merged_candidates=merged_count,
        date_filtered_out=date_filtered_out,
        person_filtered_out=person_filtered_out,
        person_resolved=person_resolved,
        candidates=len(entries),
        returned=len(results),
        elapsed_ms=int((time.perf_counter() - started) * 1000),
        score_min=round(min(score_vals), 3) if score_vals else None,
        score_max=round(max(score_vals), 3) if score_vals else None,
        top=[
            {
                "name": e.get("name"),
                "score": e.get("score"),
                "scopeStrength": e.get("scopeStrength"),
            }
            for e in results[:5]
        ],
    )
    return results


def db_get_diary_entry(entry_id: str, user_id: str) -> Optional[dict]:
    """One diary entry's identity fields, or None when it is not the caller's.

    Exists for `diary_save_entry`. An `entryId` already names the entry, so the
    name and timestamp that encode its identity can be **read** instead of
    demanded back from a caller that never had them — and demanding them left a
    caller holding a new body and no stored name with no valid call at all: the
    metadata-only path refuses real content, and the create path wanted fields
    the server already had.

    Scoped to the caller's own vault because `db_save_diary` writes under the
    caller too. A grantee's write goes through `db_update_diary`, which resolves
    the owner and enforces the grant itself.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    with neo4j_driver.session() as s:
        row = s.run(
            """
            MATCH (d:DiaryEntry {id: $id, userId: $userId})
            RETURN d.name as name, d.timestamp as timestamp
            """,
            id=entry_id, userId=user_id,
        ).single()
    if not row:
        return None
    return {
        "id": entry_id,
        "name": row["name"] or "",
        "timestamp": row["timestamp"] or "",
    }


def db_read_diary_entry(entry_id: str, user_id: str) -> Optional[dict]:
    """One diary entry in full - content, metadata, timestamp and scope names.

    The reader's counterpart of `db_get_diary_entry`, which returns identity
    fields only and exists for `diary_save_entry`. Sharing-aware like
    `db_list_diary_entries`: widen to readable owners, then filter through the
    grant's scope ids. A plain sync read - never await it.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    scope_map = sharing.accessible_owner_scope(user_id)
    owners = scope_map["owners"] if scope_map else None
    owner_ids = sharing.readable_owner_ids(user_id)
    with neo4j_driver.session() as s:
        row = s.run(
            """
            MATCH (d:DiaryEntry {id: $id})
            WHERE d.userId IN $ownerIds
            OPTIONAL MATCH (d)-[:FOR_CLIENT]->(c:Client)
            WITH d, head(collect(c.id)) AS clientId, head(collect(c.name)) AS clientName
            OPTIONAL MATCH (d)-[:IN_CONTEXT]->(cx:Context)
            WITH d, clientId, clientName, head(collect(cx.id)) AS contextId, head(collect(cx.name)) AS contextName
            RETURN d.id AS id, d.userId AS userId, d.name AS name, d.timestamp AS timestamp,
                   d.content AS content, d.metadata AS metadata,
                   clientId, clientName, contextId, contextName
            """,
            id=entry_id, ownerIds=owner_ids or [user_id],
        ).single()
    if not row:
        return None
    owner = row.get("userId") or user_id
    rel = _record_related_ids_sync(neo4j_driver, [entry_id]).get(entry_id, set())
    if owner != user_id and not _shared_record_visible(
        owner,
        (row.get("clientId"),) if row.get("clientId") else (),
        (row.get("contextId"),) if row.get("contextId") else (),
        rel, owners,
    ):
        return None
    client = row.get("clientName") or None
    context = row.get("contextName") or None
    if owner != user_id and sharing.primary_scope_hidden(
            owner, row.get("clientId"), row.get("contextId"), rel, owners):
        client = context = None
    # Stored as a JSON string, but a hand-written node may hold a map.
    raw_meta = row.get("metadata")
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
    return {
        "id": row["id"],
        "name": row.get("name") or "Unnamed",
        "timestamp": str(row["timestamp"]) if row.get("timestamp") else "",
        "content": row.get("content") or "",
        "metadata": meta,
        "client": client,
        "context": context,
        "ownerUserId": owner if owner != user_id else None,
    }


async def db_update_diary(entry_id: str, user_id: str, content: Optional[str] = None, name: Optional[str] = None, timestamp: Optional[str] = None, metadata: Optional[dict] = None, linked_facts: Optional[list] = None, client_id: Optional[str] = None, context_id: Optional[str] = None) -> bool:
    """Update a diary entry's content, name, timestamp, metadata, and optionally replace linked facts.
    If linked_facts is provided, existing MENTIONS relationships are cleared and new ones are created.

    client_id / context_id set the scope when given; passing neither leaves the
    entry's existing FOR_CLIENT / IN_CONTEXT links alone. They cannot be cleared
    through this path -- db_set_diary_scope is the one that drops a side.
    """
    started = time.perf_counter()
    qdrant = await get_qdrant()
    neo4j_driver = get_neo4j()
    if not qdrant or not neo4j_driver:
        raise RuntimeError("Database connections not established.")

    # Phase 4: write gate.
    actor = user_id
    owner = db_owner_of_target(entry_id)
    if owner is None:
        return False
    if owner != user_id:
        with neo4j_driver.session() as s:
            clients, contexts = _record_scope_ids(s, [entry_id])
            fc = clients.get(entry_id, ())
            fx = contexts.get(entry_id, ())
            owners = (sharing.accessible_owner_scope(user_id) or {}).get("owners")
            if not (any(sharing.has_access(user_id, owner, "client", cid,
                                          level="write") for cid in fc)
                    or any(sharing.has_access(user_id, owner, "context", xid,
                                             level="write") for xid in fx)):
                raise PermissionError("write access required")
        user_id = owner

    with neo4j_driver.session() as s:
        res = s.run(
            """
            MATCH (d:DiaryEntry {id: $id, userId: $userId})
            OPTIONAL MATCH (d)-[:FOR_CLIENT]->(c:Client)
            WITH d, head(collect({id: c.id, name: c.name})) AS cl
            OPTIONAL MATCH (d)-[:IN_CONTEXT]->(cx:Context)
            RETURN d.content as content, d.name as name, d.timestamp as timestamp, d.metadata as metadata,
                   cl.id as clientId, cl.name as clientName, cx.id as contextId, cx.name as contextName
            """,
            id=entry_id, userId=user_id
        )
        existing = res.single()
        if not existing:
            return False

        new_content = content if content is not None else existing["content"]
        new_name = name if name is not None else existing["name"]
        new_ts = timestamp if timestamp is not None else existing["timestamp"]
        raw_meta = existing.get("metadata")
        existing_meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
        new_metadata = metadata if metadata is not None else existing_meta
        entry_date = new_ts[:10]

        # Scope is a property of the record, and the links are the source of
        # truth. The payload below is rebuilt from scratch and the write uses
        # replace=True, so the four scope keys have to be carried over here or
        # every edit would erase the entry's client/project from the vector
        # store: the graph filter would still show it while a client-filtered
        # search silently stopped returning it.
        scope = {
            "clientId": client_id or existing.get("clientId"),
            "clientName": None,
            "contextId": context_id or existing.get("contextId"),
            "contextName": None,
        }
        if client_id:
            info = _resolve_client_by_id(client_id, user_id)
            scope["clientName"] = info["name"] if info else None
            if not info:
                scope["clientId"] = None
        elif existing.get("clientName"):
            scope["clientName"] = existing["clientName"]
        if context_id:
            info = _resolve_context_by_id(context_id, user_id)
            scope["contextName"] = info["name"] if info else None
            if not info:
                scope["contextId"] = None
        elif existing.get("contextName"):
            scope["contextName"] = existing["contextName"]

        # The same hook as the save path, against the client the entry is
        # actually filed under rather than only the one the caller resent. An
        # edit that does not repeat `client_id` still belongs to its client, and
        # the extraction below must see the corrected body or the keywords and
        # participants are regenerated from the mishear.
        new_content, new_name, _corrections = _correct_inbound_text(
            new_content, new_name, user_id, scope.get("clientId"))

        # Both extraction passes in one interleaved window loop — same shape as
        # db_save_diary, and for the same reason: the names ride to
        # _auto_link_people below instead of a second full read of the entry.
        keywords, people_names = await extract_diary_signals(new_name or "", new_content)
        if keywords:
            if new_metadata is None:
                new_metadata = {}
            new_metadata["keywords"] = ", ".join(keywords)

        # Embed and write to Qdrant BEFORE the Neo4j SET below, matching
        # db_save_diary/db_add_memory/db_update_memory. A failed embed then
        # leaves both stores still describing the old text. The other order
        # leaves the canonical text in Neo4j ahead of the vector store, and the
        # entry is only findable by the text it no longer has.
        payload = {"content": new_content, "name": new_name, "date": entry_date, "timestamp": new_ts, "userId": user_id}
        if keywords:
            payload["keywords"] = keywords
        if new_metadata is not None:
            payload["metadata"] = new_metadata
        payload.update({k: v for k, v in scope.items() if v})
        # replace=True because shortening the text can leave fewer chunks than
        # before, and the stale high-index points would otherwise keep answering
        # searches for text that no longer exists.
        await _upsert_diary_points(qdrant, entry_id, new_content, payload,
                                   prefix=new_name, replace=True)

        neo4j_props = "d.content = $content, d.name = $name, d.timestamp = $ts, d.date = $date, d.updatedAt = datetime()"
        params = dict(id=entry_id, userId=user_id, content=new_content, name=new_name, ts=new_ts, date=entry_date)
        if keywords:
            neo4j_props += ", d.keywords = $keywords"
            params["keywords"] = keywords
        if new_metadata is not None:
            neo4j_props += ", d.metadata = $metadata"
            params["metadata"] = json.dumps(new_metadata)

        s.run(
            f"""
            MATCH (d:DiaryEntry {{id: $id, userId: $userId}})
            SET {neo4j_props}
            """,
            **params
        )

        # Sync linked facts: remove stale, add new. Through the shared helper
        # rather than a second copy of the same two queries -- this block was the
        # one the extraction missed, and "what `linked_facts` means" was already
        # the thing a copy of this shape had been allowed to mean twice.
        if linked_facts is not None:
            await sync_diary_mentions(entry_id, user_id, linked_facts)

        # A scope named on the edit form is a decision like any other, so it is
        # linked and stamped the same way db_save_diary does it. MERGE, so
        # re-saving an entry with the scope it already has changes nothing.
        if client_id:
            await link_diary_to_client(entry_id, client_id, user_id)
        if context_id:
            await link_diary_to_context(entry_id, context_id, user_id)
        if client_id or context_id:
            _stamp_manual_scope(entry_id, "DiaryEntry", user_id)

    await publish_db_event(user_id, "diary_changed", {"action": "update", "id": entry_id, "date": entry_date})
    # Post-commit fan-out: independent syncs run concurrently. Each is timed
    # and failure-isolated so one sync does not block others or fail the save.
    fanout_started = time.perf_counter()
    (people_res, people_ms, people_err), (actions_res, actions_ms, actions_err), \
        (decisions_res, decisions_ms, decisions_err), (deliverables_res, deliverables_ms, deliverables_err) = await asyncio.gather(
        _timed_fanout("people", _auto_link_people(entry_id, new_content, user_id, names=people_names)),
        _timed_fanout("actions", sync_actions_from_text(entry_id, "DiaryEntry", user_id, new_content,
            today=(entry_date or "")[:10] or None,
            client_id=client_id, context_id=context_id)),
        _timed_fanout("decisions", sync_decisions_from_text(
            entry_id, "DiaryEntry", user_id, new_content,
            today=(entry_date or "")[:10] or None,
            decided_at=(entry_date or "")[:10] or None,
            client_id=client_id, context_id=context_id)),
        _timed_fanout("deliverables", sync_deliverables_from_text(
            entry_id, "DiaryEntry", user_id, new_content,
            delivered_at=(entry_date or "")[:10] or None,
            client_id=client_id, context_id=context_id)),
    )
    people_linked = int(people_res) if isinstance(people_res, (int, float)) and not isinstance(people_res, bool) else 0
    actions_sync = actions_res if isinstance(actions_res, dict) else {"ok": False, "error": actions_err}
    decisions_sync = decisions_res if isinstance(decisions_res, dict) else {"ok": False, "error": decisions_err}
    deliverables_sync = deliverables_res if isinstance(deliverables_res, dict) else {"ok": False, "error": deliverables_err}

    def _sync_stat(d, ms, err):
        out = {k: d.get(k) for k in ("ok", "created", "updated", "closed") if isinstance(d, dict)}
        out["elapsed_ms"] = ms
        if err:
            out["error"] = err
            out.setdefault("ok", False)
        return out

    logger.info(
        "diary_save_stats %s",
        json.dumps({
            "action": "update",
            "entry_id": entry_id,
            "user_id": user_id,
            "content_chars": len(new_content or ""),
            "keywords": len(keywords or []),
            "people_extracted": len(people_names or []),
            "people_linked": people_linked,
            "people_elapsed_ms": people_ms,
            "people_error": people_err,
            "actions": _sync_stat(actions_sync, actions_ms, actions_err),
            "decisions": _sync_stat(decisions_sync, decisions_ms, decisions_err),
            "deliverables": _sync_stat(deliverables_sync, deliverables_ms, deliverables_err),
            "client_id": bool(client_id),
            "context_id": bool(context_id),
            "fanout_elapsed_ms": int((time.perf_counter() - fanout_started) * 1000),
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }, default=str),
    )
    return True


async def db_update_diary_metadata(entry_id: str, user_id: str,
                                   metadata: dict, *, merge: bool = True) -> Optional[dict]:
    """Change a diary entry's metadata without touching its body.

    Returns the entry's metadata after the change, or None if no such entry.

    **This exists because the alternative destroys data.** ``db_save_diary``
    writes ``SET d.content = $content`` unconditionally, so a caller who wants
    to attach a filename to an entry it cannot resend — a 40k transcription it
    would have to read back, embed and pay for again — has no way to do it
    without either sending the whole body or wiping it. Sending an empty body
    is not a no-op here; it is the loss.

    So the metadata write is its own path: no embed, no chunk rebuild, no
    keyword regeneration. Keywords are derived from the name and the body, and
    neither is changing, so re-running the extractor would spend an LLM call to
    arrive at the same string.

    **Keys are merged, not replaced** (unless ``merge=False``). ``original_file``
    arriving on an entry that also carries ``keywords`` should add a field, not
    silently drop the other one — and a replace is exactly what a caller who
    cannot see the current metadata would have to assume.

    The Qdrant payload is patched in place across the whole chunk family rather
    than re-upserted, for the same reason ``db_set_diary_scope`` patches: a long
    entry is several points, and addressing one by its record id updates chunk 0
    and leaves the rest describing the previous state. A patch failure is logged
    and swallowed rather than failing the write — Neo4j holds the canonical
    value, and a stale payload is recoverable by any later reconcile pass.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a dict of field names to values")

    with neo4j_driver.session() as s:
        row = s.run(
            """
            MATCH (d:DiaryEntry {id: $id, userId: $userId})
            RETURN d.metadata AS metadata, d.timestamp AS timestamp
            """,
            id=entry_id, userId=user_id,
        ).single()
        if not row:
            return None
        raw_meta = row.get("metadata")
        existing = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
        merged = {**existing, **metadata} if merge else dict(metadata)
        s.run(
            "MATCH (d:DiaryEntry {id: $id, userId: $userId}) "
            "SET d.metadata = $metadata, d.updatedAt = datetime()",
            id=entry_id, userId=user_id, metadata=json.dumps(merged),
        )

    try:
        qdrant = await get_qdrant()
        if qdrant:
            from client_manager import _scope_targets
            family = await _scope_targets(qdrant, entry_id, DIARY_COLLECTION)
            if family:
                await qdrant.set_payload(
                    collection_name=DIARY_COLLECTION,
                    payload={"metadata": merged},
                    points=family,
                )
    except Exception as exc:  # noqa: BLE001 - a payload patch must not fail the write
        logger.warning(f"db_update_diary_metadata: Qdrant payload patch failed for {entry_id}: {exc}")

    await publish_db_event(
        user_id, "diary_changed",
        {"action": "update", "id": entry_id,
         "date": str(row["timestamp"])[:10] if row.get("timestamp") else None},
    )
    return merged


async def db_link_diary_mention(entry_id: str, fact_id: str, user_id: str):
    """Create a MENTIONS relationship from a diary entry to a fact."""
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    with neo4j_driver.session() as s:
        s.run(
            """
            MATCH (d:DiaryEntry {id: $entryId, userId: $userId})
            MATCH (f:Fact {id: $factId, userId: $userId})
            MERGE (d)-[r:MENTIONS]->(f)
            SET r.source = 'manual', d.updatedAt = datetime(), f.updatedAt = datetime()
            """,
            entryId=entry_id, factId=fact_id, userId=user_id
        )
    await publish_db_event(user_id, "diary_changed", {"action": "link", "id": entry_id})


async def db_unlink_diary_mention(entry_id: str, fact_id: str, user_id: str):
    """Remove a MENTIONS relationship from a diary entry to a fact."""
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    with neo4j_driver.session() as s:
        s.run(
            """
            MATCH (d:DiaryEntry {id: $entryId, userId: $userId})-[r:MENTIONS]->(f:Fact {id: $factId, userId: $userId})
            SET d.updatedAt = datetime(), f.updatedAt = datetime()
            DELETE r
            """,
            entryId=entry_id, factId=fact_id, userId=user_id
        )
    await publish_db_event(user_id, "diary_changed", {"action": "unlink", "id": entry_id})
    await publish_db_event(user_id, "memory_changed", {"action": "update", "id": fact_id})


async def db_add_diary_relevant(entry_id: str, client_id: str, user_id: str):
    """Create a RELEVANT_TO relationship from a diary entry to a client or project.

    Same RELEVANT_TO type for both target kinds, so existing links keep working.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    with neo4j_driver.session() as s:
        s.run(
            """
            MATCH (d:DiaryEntry {id: $entryId, userId: $userId})
            MATCH (c {id: $clientId, userId: $userId})
            WHERE c:Client OR c:Context
            MERGE (d)-[:RELEVANT_TO]->(c)
            SET d.updatedAt = datetime(), c.updatedAt = datetime()
            """,
            entryId=entry_id, clientId=client_id, userId=user_id
        )
    await publish_db_event(user_id, "diary_changed", {"action": "relevant_add", "id": entry_id})


async def db_remove_diary_relevant(entry_id: str, client_id: str, user_id: str):
    """Remove a RELEVANT_TO relationship from a diary entry to a client or project."""
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    with neo4j_driver.session() as s:
        s.run(
            """
            MATCH (d:DiaryEntry {id: $entryId, userId: $userId})-[r:RELEVANT_TO]->(c {id: $clientId, userId: $userId})
            WHERE c:Client OR c:Context
            SET d.updatedAt = datetime(), c.updatedAt = datetime()
            DELETE r
            """,
            entryId=entry_id, clientId=client_id, userId=user_id
        )
    await publish_db_event(user_id, "diary_changed", {"action": "relevant_remove", "id": entry_id})


async def db_delete_diary(entry_id: str, user_id: str) -> bool:
    """Delete a single diary entry by id. Returns True if the entry existed and was deleted."""
    qdrant = await get_qdrant()
    neo4j_driver = get_neo4j()
    if not qdrant or not neo4j_driver:
        raise RuntimeError("Database connections not established.")

    # Phase 4: write gate.
    actor = user_id
    owner = db_owner_of_target(entry_id)
    if owner is None:
        return False
    if owner != user_id:
        with neo4j_driver.session() as s:
            clients, contexts = _record_scope_ids(s, [entry_id])
            fc = clients.get(entry_id, ())
            fx = contexts.get(entry_id, ())
            owners = (sharing.accessible_owner_scope(user_id) or {}).get("owners")
            if not (any(sharing.has_access(user_id, owner, "client", cid,
                                          level="write") for cid in fc)
                    or any(sharing.has_access(user_id, owner, "context", xid,
                                             level="write") for xid in fx)):
                raise PermissionError("write access required")
        user_id = owner

    # Verify ownership before deleting
    with neo4j_driver.session() as s:
        result = s.run(
            "MATCH (d:DiaryEntry {id: $id, userId: $userId}) RETURN d.id as id",
            id=entry_id, userId=user_id
        )
        if not result.single():
            return False

        # Delete from Neo4j (detach removes all relationships)
        s.run(
            "MATCH (d:DiaryEntry {id: $id, userId: $userId}) DETACH DELETE d",
            id=entry_id, userId=user_id
        )

    # Delete from Qdrant (direct HTTP call to avoid serializing shard_key: null).
    # A long entry owns one point per chunk, so the whole family must go or the
    # leftover chunks stay searchable for an entry the user just deleted.
    await _delete_diary_chunks(entry_id)

    await publish_db_event(user_id, "diary_changed", {"action": "delete", "id": entry_id})
    return True


def db_list_diary_entries(user_id: str, from_ts: Optional[str] = None, to_ts: Optional[str] = None) -> list:
    """Return diary entries within an optional time range, newest first.

    One dict per entry — ``id``, ``timestamp``, ``name``, ``original_file``,
    ``client`` and ``context``. Defaults to the last 30 days when no range is
    given.

    **Scope is read from the ``FOR_CLIENT`` / ``IN_CONTEXT`` edges, never from
    properties.** No ``DiaryEntry`` node carries a ``clientId`` property at all;
    that key exists only in the Qdrant payload, so a property read here would
    answer None for every entry and scope would look unassigned across the
    whole vault.

    **Each ``OPTIONAL MATCH`` is closed by an aggregating ``WITH``, the trailing
    one included.** A pattern on a relationship multiplies the rows it
    produces, so two of them return their product, and ``collect`` inside
    ``RETURN`` deduplicates values within a row without ever merging rows. An
    entry with one client and one project still comes back twice; five
    auto-linked participants made it five times.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")

    # Phase 3: widen the raw match to accessible owners, then filter rows by
    # what the caller's grants actually make visible. An owner's entry's scope
    # edges (FOR_CLIENT/IN_CONTEXT) name the owner's clients, which is exactly
    # what record_visible checks against.
    scope_map = sharing.accessible_owner_scope(user_id)
    owners = scope_map["owners"] if scope_map else None
    owner_ids = sharing.readable_owner_ids(user_id)

    now = datetime.now(timezone.utc)
    default_from = (now - timedelta(days=30)).isoformat()
    default_to = now.isoformat()
    from_clause = from_ts or default_from
    to_clause = to_ts or default_to

    with neo4j_driver.session() as s:
        result = s.run(
            """
            MATCH (d:DiaryEntry)
            WHERE d.userId IN $ownerIds
              AND d.timestamp >= $fromTs AND d.timestamp <= $toTs
            OPTIONAL MATCH (d)-[:FOR_CLIENT]->(c:Client)
            WITH d, head(collect(c.id)) AS clientId, head(collect(c.name)) AS clientName
            OPTIONAL MATCH (d)-[:IN_CONTEXT]->(cx:Context)
            WITH d, clientId, clientName, head(collect(cx.id)) AS contextId, head(collect(cx.name)) AS contextName
            RETURN d.id as id, d.userId as userId, d.timestamp as timestamp, d.name as name,
                   d.metadata as metadata, clientName, contextName, clientId, contextId
            ORDER BY d.timestamp DESC
            """,
            ownerIds=owner_ids or [user_id],
            fromTs=from_clause,
            toTs=to_clause,
        )
        entries = []
        # RELEVANT_TO target ids, one batched pass over the candidate set. An
        # entry whose only scope evidence is a related link is reachable through
        # that link's target, and the ids are not on this query's RETURN.
        #
        # The result is materialised FIRST. A Neo4j ``Result`` is a lazy
        # iterator, so building the id list from it and then looping over it
        # again yields nothing the second time — the whole list comes back
        # empty, which reads as "sharing hid my diary" rather than as a bug in
        # the pass. `list()` is the fix and costs one list.
        rows = list(result)
        rel_ids = _record_related_ids_sync(neo4j_driver, [r["id"] for r in rows])
        for r in rows:
            # Phase 3: visibility — own rows always pass; an owner's rows only
            # through a grant on one of the scope ids the entry is filed under,
            # or on a target the entry is RELEVANT_TO.
            owner = r.get("userId") or user_id
            rel = rel_ids.get(r["id"], set())
            if owner != user_id and not _shared_record_visible(
                owner,
                (r.get("clientId"),) if r.get("clientId") else (),
                (r.get("contextId"),) if r.get("contextId") else (),
                rel, owners,
            ):
                continue
            raw_meta = r.get("metadata")
            # Stored as a JSON string, but a node written by hand or by another
            # tool may hold a map; both are accepted rather than raising on the
            # second.
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
            entries.append({
                "id": r["id"],
                "timestamp": str(r["timestamp"]) if r["timestamp"] else None,
                "name": r.get("name") or "Unnamed",
                # Both spellings are read: `original_file` is what
                # diary_save_entry documents, and a caller that wrote the longer
                # form should still see its own value back.
                "original_file": meta.get("original_file") or meta.get("original_filename") or "",
                "client": r.get("clientName") or None,
                "context": r.get("contextName") or None,
                "ownerUserId": owner if owner != user_id else None,
            })
            if sharing.record_read_only(user_id, owner, r.get("clientId"),
                                        r.get("contextId"), owners, rel):
                entries[-1]["readOnly"] = True
            if sharing.primary_scope_hidden(owner, r.get("clientId"),
                                            r.get("contextId"), rel, owners):
                entries[-1]["client"] = None
                entries[-1]["context"] = None
                entries[-1]["primaryScopeHidden"] = True
        return entries


def db_list_diary(user_id: str) -> list:
    """Return all diary entries for a user from Neo4j with mention links, grouped by date.

    **One row per entry, and that has to be earned.** Four relationship
    patterns hang off a DiaryEntry (FOR_CLIENT, IN_CONTEXT, MENTIONS,
    RELEVANT_TO) and two of them are genuinely many-valued, so chaining the
    `OPTIONAL MATCH`es returns their *cross product*: an entry with five
    mentions and one relevant client came back five times, all carrying the
    same `d.id`. `collect(DISTINCT ...)` in the RETURN does not undo that — it
    collapses the duplicates *within* each row, it does not merge the rows.
    The client assigns this list straight into `diaryEntries`, so the UI
    rendered the same entry once per combination, and only for entries that had
    been auto-linked since they were written, which is why it looked like "the
    new ones are duplicated" rather than like a data problem.

    So each expanding pattern is followed by its own aggregating `WITH`,
    including the **last** one before the RETURN — an entry with two
    RELEVANT_TO links is two rows just as surely as one with two MENTIONS, so
    collapsing all but the trailing pattern only turns a mentions×relevant
    product into a single relevant multiplier. `head(collect(...))` for the
    single-valued scope edges: an OPTIONAL MATCH that finds nothing still
    produces one row with a null, so `head` yields null rather than dropping
    the entry. `test_cypher_safety.OneRowPerRecordTests` derives the property
    from the clause structure, so a query added later is covered too.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")

    def format_ts_for_picker(ts):
        """Format timestamp to YYYY-MM-DDTHH:MM for browser date picker compatibility."""
        if not ts: return None
        # Handle Neo4j datetime or strings
        s_ts = ts.iso_format() if hasattr(ts, "iso_format") else str(ts)
        # Return YYYY-MM-DDTHH:MM (first 16 characters)
        return s_ts[:16]

    with neo4j_driver.session() as s:
        # Phase 3: widen to accessible owners, then filter rows below by the
        # caller's grants. The OPTIONAL MATCH chain (and the one-row-per-entry
        # property it earns) must stay intact — only the opening MATCH changes.
        scope_map = sharing.accessible_owner_scope(user_id)
        owners = scope_map["owners"] if scope_map else None
        owner_ids = sharing.readable_owner_ids(user_id)
        result = s.run(
            """
            MATCH (d:DiaryEntry)
            WHERE d.userId IN $ownerIds
            OPTIONAL MATCH (d)-[:FOR_CLIENT]->(cl:Client)
            WITH d, head(collect(cl.id)) as clientId, head(collect(cl.name)) as clientName
            OPTIONAL MATCH (d)-[:IN_CONTEXT]->(ctx:Context)
            WITH d, clientId, clientName,
                 head(collect(ctx.id)) as contextId, head(collect(ctx.name)) as contextName
            OPTIONAL MATCH (d)-[:MENTIONS]->(f:Fact)
            WITH d, clientId, clientName, contextId, contextName,
                 collect(DISTINCT {id: f.id, text: f.text, name: f.name}) as mentions
            OPTIONAL MATCH (d)-[:RELEVANT_TO]->(rc)
            WHERE rc IS NULL OR rc:Client OR rc:Context
            WITH d, clientId, clientName, contextId, contextName, mentions,
                 collect(DISTINCT {id: rc.id, name: rc.name,
                                   kind: CASE WHEN rc:Context THEN 'context' ELSE 'client' END}) as relevantClients
            RETURN d.id as id, d.userId as userId, d.date as date, d.content as content, d.timestamp as timestamp, d.name as name,
                   d.metadata as metadata, d.keywords as keywords,
                   clientName, clientId, contextName, contextId,
                   mentions, relevantClients,
                   [x IN [(d)-[:RELATED_TO]-(e:DiaryEntry) | {id: e.id, name: e.name, date: e.date,
                                                                timestamp: e.timestamp}] WHERE x.id <> d.id] as entryLinks
            ORDER BY d.date DESC, d.timestamp DESC
            """,
            ownerIds=owner_ids or [user_id],
        )
        entries = []
        # One batched visibility pass over every link target on the page. A
        # grantee reading an owner's entry is shown MENTIONS and RELATED_TO
        # badges for the owner's OTHER records, and those are exactly the ones
        # a grant may not cover — clicking one fetched a fact the server then
        # refused, and the pane came back empty with nothing to say why. The
        # badge is dropped instead, which is the same rule as hiding a control
        # the caller cannot honour. Own rows are untouched: every target of an
        # own entry is in the caller's own vault.
        #
        # `list(result)` first, for the reason db_list_diary_entries documents:
        # a Neo4j Result is a lazy iterator, and running the visibility queries
        # below while it is still open would consume it.
        rows = list(result)
        link_pairs = []
        for r in rows:
            row_owner = r.get("userId") or user_id
            if row_owner == user_id:
                continue
            for m in (r.get("mentions") or []):
                if m.get("id"):
                    link_pairs.append((m["id"], row_owner))
            for el in (r.get("entryLinks") or []):
                if el.get("id"):
                    link_pairs.append((el["id"], row_owner))
        visible_links = (_shared_records_visible(s, link_pairs, owners)
                         if (link_pairs and owners) else set())
        for r in rows:
            # Phase 3: visibility — own rows always pass; an owner's rows only
            # through a grant on one of the scope ids the entry is filed under.
            # `relevantClients` is already on this query's RETURN, so no second
            # pass is needed here.
            owner = r.get("userId") or user_id
            rel = {rc["id"] for rc in (r.get("relevantClients") or []) if rc.get("id")}
            if owner != user_id and not _shared_record_visible(
                owner,
                (r.get("clientId"),) if r.get("clientId") else (),
                (r.get("contextId"),) if r.get("contextId") else (),
                rel, owners,
            ):
                continue
            entries.append({
                "id": r["id"],
                "ownerUserId": owner if owner != user_id else None,
                "date": r["date"],
                "content": r["content"],
                "name": r.get("name") or "Unnamed Entry",
                "timestamp": format_ts_for_picker(r.get("timestamp")),
                "metadata": (json.loads(r["metadata"]) if isinstance(r.get("metadata"), str) else (r.get("metadata") or {})),
                "mentions": [
                    m for m in r["mentions"]
                    if m.get("id") and (owner == user_id or m["id"] in visible_links)
                ],
                "keywords": r.get("keywords") or [],
                "clientName": r.get("clientName"),
                "clientId": r.get("clientId"),
                "contextName": r.get("contextName"),
                "contextId": r.get("contextId"),
                "relevantClients": [rc for rc in r["relevantClients"] if rc.get("id")],
                "entryLinks": [
                    {"id": el["id"], "name": el.get("name"), "date": el.get("date"),
                     "timestamp": format_ts_for_picker(el.get("timestamp"))}
                    for el in (r.get("entryLinks") or [])
                    if el.get("id") and (owner == user_id or el["id"] in visible_links)
                ],
            })
            # Same contract as fact_manager: the key exists only on a read-only
            # grant, so an unshared vault and a write grant both keep their
            # original row shape and the edit controls stay.
            if sharing.record_read_only(user_id, owner, r.get("clientId"),
                                        r.get("contextId"), owners, rel):
                entries[-1]["readOnly"] = True
            if sharing.primary_scope_hidden(owner, r.get("clientId"),
                                            r.get("contextId"), rel, owners):
                entries[-1]["clientName"] = None
                entries[-1]["contextName"] = None
                entries[-1]["primaryScopeHidden"] = True
        return entries


async def _scroll_diary_ids(qdrant, user_id: str) -> set:
    """Scroll the entry IDs a user has in the diary collection.

    Counts records, not points: a chunked entry owns one point per chunk and the
    extra ids exist in no Neo4j node, so collecting raw point ids here would
    report every long entry as an orphan and inflate the count.
    """
    ids = set()
    try:
        offset = None
        while True:
            result = await qdrant.scroll(
                collection_name=DIARY_COLLECTION,
                limit=1000,
                offset=offset,
                with_payload=["parentId"],
                with_vectors=False,
                scroll_filter=Filter(must=[FieldCondition(key="userId", match=MatchValue(value=user_id))]),
            )
            points, next_offset = result
            for p in points:
                ids.add(parent_of(p.id, p.payload))
            if next_offset is None:
                break
            offset = next_offset
    except Exception as e:
        logger.error(f"consistency: Qdrant diary scroll failed for {user_id}: {e}")
    return ids


async def run_diary_consistency_checks():
    """Read-only diary-specific consistency checks across Neo4j and Qdrant.

    Returns the same discrepancies it logs, as data, for the same reason the
    fact-side check does: the admin Data panel has to be able to *run* a check
    and show the result, and "go and read the log" is not a UI. Every log line
    is unchanged and the report is collected alongside it.
    """
    issues = []
    qdrant = await get_qdrant()
    neo4j_driver = get_neo4j()
    if not qdrant or not neo4j_driver:
        logger.warning("consistency: DB not available, skipping diary checks")
        return {"ok": False, "skipped": "database unavailable", "issues": []}

    with neo4j_driver.session() as s:
        user_rows = list(s.run("MATCH (d:DiaryEntry) RETURN DISTINCT d.userId AS userId"))
    user_ids = [r["userId"] for r in user_rows if r["userId"]]
    if not user_ids:
        logger.info("consistency: no diary users found")
        return {"ok": True, "skipped": "no diary users in the graph", "issues": []}

    issues_found = False
    dangling_links = 0

    for user_id in sorted(user_ids):
        # --- Diary counts: Neo4j vs Qdrant ---
        with neo4j_driver.session() as s:
            diary_rows = list(s.run(
                "MATCH (d:DiaryEntry {userId: $userId}) RETURN d.id AS id",
                userId=user_id
            ))
        neo4j_ids = {r["id"] for r in diary_rows}
        neo4j_count = len(neo4j_ids)

        qdrant_ids = await _scroll_diary_ids(qdrant, user_id)
        qdrant_count = len(qdrant_ids)

        if neo4j_count != qdrant_count:
            issues_found = True
            logger.warning(
                f"consistency [{user_id}]: Diary count mismatch — "
                f"Neo4j: {neo4j_count}, Qdrant: {qdrant_count}"
            )
            only_neo4j = neo4j_ids - qdrant_ids
            only_qdrant = qdrant_ids - neo4j_ids
            issues.append({
                "user": user_id,
                "kind": "diary_count_mismatch",
                "detail": (
                    f"Neo4j has {neo4j_count}, Qdrant has {qdrant_count}"
                    f" ({len(only_neo4j)} only in the graph, "
                    f"{len(only_qdrant)} only in the vector store)"
                ),
            })
            if only_neo4j:
                logger.warning(
                    f"consistency [{user_id}]: {len(only_neo4j)} diary(s) in Neo4j only: "
                    f"{','.join(sorted(only_neo4j)[:20])}"
                )
            if only_qdrant:
                logger.warning(
                    f"consistency [{user_id}]: {len(only_qdrant)} diary(s) in Qdrant only: "
                    f"{','.join(sorted(only_qdrant)[:20])}"
                )
        else:
            logger.info(f"consistency [{user_id}]: Diary OK ({neo4j_count})")

        # --- Dangling MENTIONS ---
        with neo4j_driver.session() as s:
            bad = list(s.run(
                "MATCH (d:DiaryEntry {userId: $userId})-[r:MENTIONS]->(target) "
                "WHERE NOT target:Fact RETURN count(*) AS count",
                userId=user_id
            ))
        count = bad[0]["count"] if bad else 0
        if count:
            issues_found = True
            dangling_links += count
            logger.warning(f"consistency [{user_id}]: {count} MENTIONS link(s) to non-Fact nodes")
            issues.append({
                "user": user_id,
                "kind": "dangling_diary_mentions",
                "detail": f"{count} MENTIONS link(s) from a diary entry to a non-Fact node",
            })

    # --- Cross-user diary checks ---
    with neo4j_driver.session() as s:
        no_user = list(s.run("MATCH (d:DiaryEntry) WHERE d.userId IS NULL RETURN count(*) AS count"))
    count = no_user[0]["count"] if no_user else 0
    if count:
        issues_found = True
        logger.warning(f"consistency: {count} diary entries have no userId")
        issues.append({
            "user": None,
            "kind": "diary_without_user",
            "detail": f"{count} diary entries have no userId",
        })

    with neo4j_driver.session() as s:
        untitled = list(s.run(
            "MATCH (d:DiaryEntry) WHERE d.name IS NULL OR d.name = '' "
            "RETURN d.id AS id LIMIT 20"
        ))
    if untitled:
        issues_found = True
        logger.warning(
            f"consistency: {len(untitled)}+ diary entries without a title "
            f"(IDs: {', '.join(r['id'] for r in untitled)})"
        )
        issues.append({
            "user": None,
            "kind": "untitled_diary_entries",
            "detail": f"{len(untitled)}+ diary entries without a title",
        })

    with neo4j_driver.session() as s:
        bad_ts = list(s.run(
            "MATCH (d:DiaryEntry) WHERE d.timestamp IS NULL OR d.timestamp = '' "
            "RETURN d.id AS id LIMIT 20"
        ))
    if bad_ts:
        issues_found = True
        logger.warning(
            f"consistency: {len(bad_ts)}+ diary entries without a valid timestamp "
            f"(IDs: {', '.join(r['id'] for r in bad_ts)})"
        )
        issues.append({
            "user": None,
            "kind": "undated_diary_entries",
            "detail": f"{len(bad_ts)}+ diary entries without a valid timestamp",
        })

    if not issues_found:
        logger.info("consistency diary: All checks passed")
    else:
        logger.info(f"consistency diary: Summary — {len(user_ids)} users checked, {dangling_links} dangling links")
    return {
        "ok": not issues_found,
        "users_checked": len(user_ids),
        "dangling_links": dangling_links,
        "issues": issues,
    }


async def fix_diary_entries():
    """Auto-fix diary entries with missing title or timestamp.

    Returns what it changed, so a repair run can be reported rather than only
    logged. `titled` and `dated` are always present even when nothing was
    fixed -- "0 and 0" is the answer to "did that work", and making the caller
    infer it from a missing key is the kind of absence that reads as a crash.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        return {"changed": False, "skipped": "database unavailable",
                "titled": 0, "dated": 0}

    fixed_any = False
    titled = 0
    dated = 0

    with neo4j_driver.session() as s:
        # Fix missing titles
        result = s.run(
            "MATCH (d:DiaryEntry) WHERE d.name IS NULL OR d.name = '' "
            "SET d.name = 'Untitled Diary Entry' "
            "RETURN count(*) AS count"
        )
        count = result.single()["count"]
        if count:
            fixed_any = True
            titled = count
            logger.info(f"fix: Set title on {count} untitled diary entries")

    with neo4j_driver.session() as s:
        # Fix missing timestamps
        now = datetime.now(timezone.utc).isoformat()
        result = s.run(
            "MATCH (d:DiaryEntry) WHERE d.timestamp IS NULL OR d.timestamp = '' "
            "SET d.timestamp = $now "
            "RETURN count(*) AS count",
            now=now
        )
        count = result.single()["count"]
        if count:
            fixed_any = True
            dated = count
            logger.info(f"fix: Set timestamp on {count} diary entries to {now}")

    if not fixed_any:
        logger.info("fix diary: Nothing to fix")
    return {"changed": fixed_any, "titled": titled, "dated": dated}
