"""Assemble a per-engagement briefing out of what the vault already holds.

A brief is a **read**. Nothing here writes, extracts or classifies: it gathers
the records that already belong to one client or project, arranges them with
``briefing.summarise``, and then asks the model to write the page a consultant
would want to read in the lift on the way up.

Two properties are worth more than the wording, and both are the reason this is
a separate module from ``briefing``:

- **The model gets the rendered material, not the raw rows.** The fallback and
  the polished version then describe the same engagement, and a model failure
  costs a nicer layout rather than the answer.
- **A model failure degrades, it never raises.** Every other LLM surface in
  this app already answers with its unpolished form when Ollama is down; a
  briefing that 503s on the way into a meeting is worse than a plain list.
"""

import json
import os
from datetime import date, datetime, timedelta, timezone

import briefing
from common import LARGE_MODEL, LARGE_LLM_URL, get_neo4j, logger
from llm_harness import LLMCall

# Brief uses the large (reasoning) tier: a meeting-prep brief reads the whole
# scoped history, and the small tier timed out on it.
BRIEF_MODEL = LARGE_MODEL

# The brief runs on the large model now: one answer has taken 60-120 s there,
# and a tool-capable brief adds rounds on top, so it uses the background budget
# by default. It stays its own knob because someone waiting in a corridor may
# want to trim it back down.
BRIEF_TIMEOUT = float(os.getenv("MEM_BRIEF_TIMEOUT") or "300.0")

# A brief is a page, not the archive: cap the answer so a runaway decode cannot
# spend the whole timeout before the fallback would have been rendered.
BRIEF_MAX_TOKENS = 2500

# How many recent meetings a brief shows. The section exists to orient the
# reader, not to be the archive; the diary tab is the archive.
BRIEF_MEETING_LIMIT = int(os.getenv("MEM_BRIEF_MEETINGS") or "8")

# How far back the brief's own material reaches: the last two months of diary
# entries, and the facts those entries mention. Older material is what the
# model's lookup tools are for, so this stays a window and not the archive.
BRIEF_WINDOW_DAYS = int(os.getenv("MEM_BRIEF_WINDOW_DAYS") or "60")
# Cap on the facts attached to the windowed meetings, so a chatty month cannot
# turn the brief's material back into the whole engagement.
BRIEF_FACTS = int(os.getenv("MEM_BRIEF_FACTS") or "40")

# A brief is rebuilt whenever the vault fingerprint moves, so the cache is
# bounded by how many engagements a person opens rather than by time. Small on
# purpose: this holds whole Markdown documents.
_CACHE_MAX = 64
_CACHE: dict = {}


def _cache_key(user_id: str, kind: str, scope_id: str) -> tuple:
    return (user_id, kind, scope_id)


async def _fingerprint() -> str:
    """A comparable string for the current vault, or "" when unreadable.

    Reuses ``backup.vault_fingerprint`` rather than inventing a second notion of
    "has anything changed". It already answers exactly this question -- newest
    ``updatedAt`` per label plus that label's count plus the relationship total
    -- and it was built for the scheduled backup for the same reason: content
    hashing a whole graph per call is too expensive to do often.

    An unreadable fingerprint is the empty string and never matches, so a store
    that cannot be reached rebuilds the brief instead of serving a stale one.
    """
    try:
        from backup import vault_fingerprint

        return json.dumps(await vault_fingerprint(), sort_keys=True, default=str)
    except Exception as exc:  # noqa: BLE001 - any failure means "no fingerprint"
        logger.warning("brief: could not fingerprint the vault (%s) -- rebuilding", exc)
        return ""


def clear_cache() -> None:
    """Drop every cached brief.

    Called when a record changes, so a brief never outlives the meeting it was
    written from. The fingerprint would catch it on the next request anyway,
    but an explicit clear costs nothing and does not depend on every write
    stamping ``updatedAt``.
    """
    _CACHE.clear()


def _find_client(clients: list, client_id: str):
    for client in clients or ():
        if client.get("id") == client_id:
            return client
    return None


def _find_context(client: dict, context_id: str):
    for context in (client or {}).get("contexts") or ():
        if context.get("id") == context_id:
            return context
    return None


def _describe_actions(items: list, today: str = None) -> list:
    from action_manager import describe_action_item

    described = []
    for item in items or ():
        try:
            described.append(describe_action_item(item, today=today))
        except Exception as exc:  # noqa: BLE001 - one bad row must not lose the rest
            logger.warning("brief: could not describe action item %s (%s)",
                           (item or {}).get("id"), exc)
    return described


def _trim_entries(entries: list, limit: int) -> list:
    """Newest first, de-duplicated by id, capped.

    The panel rows already arrive date-descending, but a ``RELEVANT_TO`` merge
    can put the same entry in twice under different edges, and a briefing that
    lists one meeting twice reads as a data problem to the person holding it.
    """
    seen = set()
    out = []
    for entry in entries or ():
        record_id = (entry or {}).get("id")
        if not record_id or record_id in seen:
            continue
        seen.add(record_id)
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def _entry_date(entry: dict) -> str:
    """The day a diary entry belongs to, as ISO text.

    ``date`` is the field the diary writes. ``timestamp`` is the fallback for a
    row that carries no day, and the empty string when neither exists -- which
    the window drops rather than guessing a day for it.
    """
    entry = entry or {}
    stamp = entry.get("date")
    if stamp:
        return str(stamp)
    return str(entry.get("timestamp") or "")[:10]


def _window_entries(entries: list, today: str) -> tuple:
    """The entries inside the material window, in the order given, capped.

    Nothing is sorted here: the rows arrive newest first from the scope read
    and ``_trim_entries`` keeps that order. ``today`` is passed in so the whole
    brief works against one day, and the start it returns is the date the
    prompt names as the material boundary. The window is inclusive: an entry
    recorded on the first day is inside it.
    """
    start = (date.fromisoformat(today) - timedelta(days=BRIEF_WINDOW_DAYS)).isoformat()
    kept = [entry for entry in (entries or ()) if _entry_date(entry) >= start]
    return _trim_entries(kept, BRIEF_MEETING_LIMIT), start


def _attached_facts(user_id: str, entry_ids: list, limit: int) -> list:
    """The facts the shown diary entries mention, newest first, capped.

    The ids arrive from the caller's own scope read, which has already resolved
    sharing, so this lookup adds no owner test of its own: narrowing on the
    caller's id here would drop a shared client's attached facts while the
    panel above still lists the meetings they came from.

    A lookup failure costs the attached material, not the brief: the meetings
    and commitments still render and the fallback is still a page.
    """
    if not entry_ids:
        return []
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        return []
    try:
        with neo4j_driver.session() as s:
            rows = s.run(
                """
                MATCH (d:DiaryEntry)-[:MENTIONS]->(f:Fact)
                WHERE d.id IN $ids
                OPTIONAL MATCH (f)-[:IN_CATEGORY]->(cat:Category)
                RETURN DISTINCT f.id AS id, f.name AS name, f.text AS text,
                       cat.name AS category, f.timestamp AS timestamp
                ORDER BY f.timestamp DESC
                LIMIT $limit
                """,
                ids=list(entry_ids), limit=int(limit),
            )
            return [dict(row) for row in rows]
    except Exception as exc:  # noqa: BLE001 - the brief is a read
        logger.warning("brief: attached facts lookup failed for %s (%s)", user_id, exc)
        return []


async def db_build_brief(client_id: str, user_id: str, context_id: str = None,
                         use_llm: bool = True, force: bool = False,
                         on_phase=None, gate_hook=None) -> dict:
    """Build the brief for one client, or one project within it.

    Returns ``{"markdown", "degraded", "cached", "scope", "name"}``. Raises
    ``ValueError`` when the scope is not one this vault can read -- the route
    turns that into a 404, because "no such client" and "you may not read it"
    are the same answer to someone who does not own it.

    ``force`` skips the cached answer. ``on_phase`` and ``gate_hook`` are the
    background job's phase reporter and audio-priority callables; both default
    to ``None`` so the synchronous path is the plain read it always was.
    """
    import client_manager

    kind = "context" if context_id else "client"
    scope_id = context_id or client_id

    clients = client_manager.db_list_clients(user_id)
    client = _find_client(clients, client_id)
    if client is None:
        raise ValueError(f"no client with id {client_id!r}")

    context = None
    if context_id:
        context = _find_context(client, context_id)
        if context is None:
            raise ValueError(f"no project with id {context_id!r} under this client")

    fingerprint = await _fingerprint()
    key = _cache_key(user_id, kind, scope_id)
    if not force:
        cached = _CACHE.get(key)
        if cached and fingerprint and cached[0] == fingerprint:
            return {"markdown": cached[1], "degraded": cached[2], "cached": True,
                    "scope": cached[3], "name": cached[3].get("name")}

    if context_id:
        items = client_manager.db_context_items(context_id, user_id) or {}
    else:
        items = client_manager.db_client_items(client_id, user_id) or {}

    from action_manager import db_list_action_items

    today = datetime.now(timezone.utc).date().isoformat()
    actions = _describe_actions(
        db_list_action_items(user_id, client_id=client_id,
                             context_id=context_id, status="open"),
        today=today,
    )

    entries, window_start = _window_entries(items.get("diary") or [], today)
    facts = _attached_facts(user_id, [entry["id"] for entry in entries], BRIEF_FACTS)

    if context_id:
        # The project is the scope, so it belongs in "Where this stands" --
        # passing the client's other projects would describe an engagement the
        # reader did not ask about.
        scope = {"name": client.get("name"), "contexts": [context],
                 "effectiveActive": context.get("effectiveActive",
                                                context.get("active", True))}
    else:
        scope = client

    summary = briefing.summarise(scope, actions, facts, entries)
    gaps_list = briefing.gaps(summary)
    fallback = briefing.render(summary, gaps_list)

    degraded = False
    markdown = fallback
    if use_llm:
        try:
            reply = await LLMCall(
                briefing.build_prompt(summary, gaps_list),
                system=briefing.SYSTEM_PROMPT,
                model=BRIEF_MODEL,
                base_url=LARGE_LLM_URL,
                timeout=BRIEF_TIMEOUT,
                num_predict=BRIEF_MAX_TOKENS,
                label="brief",
            ).run()
            markdown = briefing.polish(reply, fallback)
            # `polish` hands back the fallback when the answer was empty or too
            # short to be a brief, and that is worth reporting as degraded: the
            # reader is looking at a list, not a briefing, and should know why.
            degraded = markdown.strip() == fallback.strip()
        except Exception as exc:  # noqa: BLE001 - the brief is a read, never a 503
            logger.warning("brief: model pass failed (%s) -- serving the plain brief", exc)
            degraded = True

    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = (fingerprint, markdown, degraded, scope)

    return {"markdown": markdown, "degraded": degraded, "cached": False,
            "scope": scope, "name": summary.get("name")}
