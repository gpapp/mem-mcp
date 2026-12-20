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

import asyncio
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

# Tool rounds the model may run on top of its first answer. One round is an
# assistant turn full of tool calls plus their results, so this is what bounds
# a model that keeps asking for lookups inside the brief's one timeout.
BRIEF_TOOL_ROUNDS = int(os.getenv("MEM_BRIEF_TOOL_ROUNDS") or "4")

# One tool result is a few records, never the archive: a search that lands on a
# long fact body is cut here so a single round cannot crowd the conversation
# with the whole vault. The cut is marked, because a silently shortened body
# would have the model quote a sentence that continues past what it saw.
BRIEF_TOOL_RESULT_CHARS = 4000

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


def _attached_facts(user_id: str, entry_ids: list, fact_ids, limit: int) -> list:
    """The facts the shown diary entries mention, newest first, capped.

    Both sides are constrained, and for different reasons. The diary ids come
    from the caller's own scope read, which has already resolved sharing, so
    this lookup adds no owner test on the entry: narrowing on the caller's id
    there would drop a shared client's attached facts while the panel above
    still lists the meetings they came from. The fact ids do not inherit that
    trust: a shared entry's MENTIONS edges point at facts in the owner's vault,
    and a grant never widens to the owner's other records, so the fact side is
    confined to the caller-visible fact ids from that same scope read.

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
                WHERE d.id IN $ids AND f.id IN $fact_ids
                OPTIONAL MATCH (f)-[:IN_CATEGORY]->(cat:Category)
                RETURN DISTINCT f.id AS id, f.name AS name, f.text AS text,
                       cat.name AS category, f.timestamp AS timestamp
                ORDER BY f.timestamp DESC
                LIMIT $limit
                """,
                ids=list(entry_ids), fact_ids=list(fact_ids), limit=int(limit),
            )
            return [dict(row) for row in rows]
    except Exception as exc:  # noqa: BLE001 - the brief is a read
        logger.warning("brief: attached facts lookup failed for %s (%s)", user_id, exc)
        return []


def _truncate_tool_result(text: str) -> str:
    """Cut one tool result to ``BRIEF_TOOL_RESULT_CHARS``, saying that it was cut.

    The model has to know the tail is missing: silently shortening a fact body
    would make it quote a sentence that continues past what it saw.
    """
    text = str(text or "")
    if len(text) <= BRIEF_TOOL_RESULT_CHARS:
        return text
    return text[:BRIEF_TOOL_RESULT_CHARS] + "\n…[truncated]"


def _brief_tool_runner(user_id, client_id, context_id, client_name, context_name,
                       allowed_fact_ids, allowed_diary_ids, on_phase, guard):
    """The model's read-only lookups, bound to one engagement and one gate.

    Every tool reads through the same scope the brief was built for: the two
    searches pass the client/project names for ranking (which prioritises,
    never excludes) and their rows are dropped unless the id came from the
    caller's own scope read; the two by-id tools reject an id outside those
    sets before touching the graph. ``allowed_*_ids`` are the full scope read's
    ids -- shared records included -- not the windowed material, because
    reaching past the window is what the tools exist for.

    ``guard(fn)`` runs ``fn()`` under the audio-priority gate; ``fn`` is a
    zero-arg callable returning an awaitable, so the sync domain functions are
    handed over through ``asyncio.to_thread``. Nothing here raises: an error is
    the tool result, so the model can recover inside the same round.
    """
    from action_manager import db_list_action_items
    from diary_manager import db_search_diary
    from fact_manager import db_get_fact_by_id, db_search_memories
    from roster_manager import db_stakeholder_roster

    def announce(phase, detail=""):
        if on_phase:
            on_phase(phase, detail)

    def _fact_line(row):
        return (f"- **{row.get('name') or 'Untitled'}** "
                f"({row.get('category') or 'fact'}): {row.get('text') or ''}")

    def _entry_line(row):
        day = row.get("date") or str(row.get("timestamp") or "")[:10] or "undated"
        line = f"- **{day}** — {row.get('name') or 'Untitled'}"
        snippet = " ".join(str(row.get("content") or row.get("text") or "").split())
        if snippet:
            line += ": " + snippet[:200]
        return line

    def _read_diary_entry(entry_id):
        driver = get_neo4j()
        if not driver:
            raise RuntimeError("the graph is not reachable")
        with driver.session() as session:
            record = session.run(
                "MATCH (d:DiaryEntry {id: $id}) "
                "RETURN d.name AS name, d.date AS date, "
                "d.timestamp AS timestamp, d.content AS content",
                id=entry_id,
            ).single()
            return dict(record) if record else None

    async def dispatch(name, args):
        if name == "search_facts":
            query = str(args.get("query") or "").strip()
            if not query:
                return "search_facts needs a query"
            announce("looking_up", f"search_facts({query})")
            rows = await guard(lambda: db_search_memories(
                query, user_id, limit=5, client=client_name,
                context=context_name, after=args.get("after"),
                before=args.get("before")))
            rows = [row for row in (rows or [])
                    if (row or {}).get("id") in allowed_fact_ids]
            announce("continuing")
            return _truncate_tool_result(
                "\n".join(_fact_line(row) for row in rows)
                or "No matching facts in this engagement.")
        if name == "get_fact":
            fid = str(args.get("id") or "").strip()
            if not fid:
                return "get_fact needs an id"
            if fid not in allowed_fact_ids:
                return f"fact {fid} is not in this brief's scope"
            announce("looking_up", "get_fact")
            fact = await guard(lambda: asyncio.to_thread(
                db_get_fact_by_id, fid, user_id))
            if not fact:
                return f"fact {fid} was not found"
            lines = [f"- **{fact.get('name') or 'Untitled'}** "
                     f"({fact.get('category') or 'fact'})"]
            if fact.get("text"):
                lines.append(str(fact["text"]))
            announce("continuing")
            return _truncate_tool_result("\n".join(lines))
        if name == "search_diary":
            query = str(args.get("query") or "").strip()
            if not query:
                return "search_diary needs a query"
            announce("looking_up", f"search_diary({query})")
            rows = await guard(lambda: db_search_diary(
                query, user_id, limit=5, client=client_name,
                context=context_name, after=args.get("after"),
                before=args.get("before")))
            rows = [row for row in (rows or [])
                    if (row or {}).get("id") in allowed_diary_ids]
            announce("continuing")
            return _truncate_tool_result(
                "\n".join(_entry_line(row) for row in rows)
                or "No matching diary entries in this engagement.")
        if name == "get_diary_entry":
            did = str(args.get("id") or "").strip()
            if not did:
                return "get_diary_entry needs an id"
            if did not in allowed_diary_ids:
                return f"diary entry {did} is not in this brief's scope"
            announce("looking_up", "get_diary_entry")
            row = await guard(lambda: asyncio.to_thread(_read_diary_entry, did))
            if not row:
                return f"diary entry {did} was not found"
            day = row.get("date") or str(row.get("timestamp") or "")[:10] or "undated"
            lines = [f"- **{day}** — {row.get('name') or 'Untitled'}"]
            if row.get("content"):
                lines.append(str(row["content"]))
            announce("continuing")
            return _truncate_tool_result("\n".join(lines))
        if name == "list_action_items":
            status = str(args.get("status") or "open").strip().lower()
            if status not in {"open", "closed", "all"}:
                return (f"list_action_items: unknown status {status!r} "
                        "(use open, closed or all)")
            announce("looking_up", f"list_action_items({status})")
            today = datetime.now(timezone.utc).date().isoformat()

            def _described():
                if status == "closed":
                    # The register stores done/dropped, and db_list_action_items
                    # would coerce an unknown "closed" to "open" -- the exact
                    # opposite set. Read every status and drop the open ones.
                    rows = db_list_action_items(user_id, client_id=client_id,
                                                context_id=context_id)
                    rows = [row for row in rows
                            if str(row.get("status") or "open") != "open"]
                else:
                    rows = db_list_action_items(
                        user_id, client_id=client_id, context_id=context_id,
                        status=None if status == "all" else status)
                return _describe_actions(rows, today=today)

            rows = await guard(lambda: asyncio.to_thread(_described))
            announce("continuing")
            return _truncate_tool_result(
                "\n".join(briefing._action_line(row) for row in rows)
                or "No matching action items.")
        if name == "stakeholder_roster":
            announce("looking_up", "stakeholder_roster")
            roster = await guard(lambda: asyncio.to_thread(
                db_stakeholder_roster, user_id, client_id=client_id,
                context_id=context_id or None))
            announce("continuing")
            return _truncate_tool_result(
                (roster or {}).get("markdown") or "No roster available.")
        return f"unknown tool: {name}"

    async def run_tool(name, args):
        args = args if isinstance(args, dict) else {}
        try:
            return await dispatch(name, args)
        except Exception as exc:  # noqa: BLE001 - the model is told, not crashed
            logger.warning("brief: tool %s failed (%s)", name, exc)
            return f"{name} failed: {exc}"

    return run_tool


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

    if on_phase:
        on_phase("gathering")

    fingerprint = await _fingerprint()
    key = _cache_key(user_id, kind, scope_id)
    if not force:
        cached = _CACHE.get(key)
        if cached and fingerprint and cached[0] == fingerprint:
            if on_phase:
                on_phase("done")
            return {"markdown": cached[1], "degraded": cached[2], "cached": True,
                    "scope": cached[3], "name": cached[3].get("name")}

    if context_id:
        items = client_manager.db_context_items(context_id, user_id) or {}
    else:
        items = client_manager.db_client_items(client_id, user_id) or {}

    # The tools may reach anything in this scope, not only the window: these
    # sets come from the full scope read (shared records already resolved)
    # before the material is trimmed to recent entries.
    scope_diary = items.get("diary") or ()
    allowed_fact_ids = {fact["id"] for fact in (items.get("facts") or ())
                        if (fact or {}).get("id")}
    allowed_diary_ids = {entry["id"] for entry in scope_diary
                         if (entry or {}).get("id")}

    from action_manager import db_list_action_items

    today = datetime.now(timezone.utc).date().isoformat()
    actions = _describe_actions(
        db_list_action_items(user_id, client_id=client_id,
                             context_id=context_id, status="open"),
        today=today,
    )

    entries, window_start = _window_entries(scope_diary, today)
    facts = _attached_facts(user_id, [entry["id"] for entry in entries],
                            fact_ids=allowed_fact_ids, limit=BRIEF_FACTS)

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
        # With no hook the guard is the identity: the sync path stays a plain
        # read. The job supplies a guard that waits on the audio gate and redoes
        # a call a recording cancelled.
        guard = gate_hook or (lambda fn: fn())
        run_tool = _brief_tool_runner(
            user_id, client_id, context_id, client.get("name"),
            (context or {}).get("name"),
            allowed_fact_ids, allowed_diary_ids, on_phase, guard)
        if on_phase:
            on_phase("writing")
        try:
            reply = await guard(lambda: LLMCall(
                briefing.build_prompt(summary, gaps_list, window_start),
                system=briefing.SYSTEM_PROMPT,
                model=BRIEF_MODEL,
                base_url=LARGE_LLM_URL,
                timeout=BRIEF_TIMEOUT,
                num_predict=BRIEF_MAX_TOKENS,
                label="brief",
                tools=briefing.brief_tools(),
                run_tool=run_tool,
                max_rounds=BRIEF_TOOL_ROUNDS,
            ).run())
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

    if on_phase:
        on_phase("done")
    return {"markdown": markdown, "degraded": degraded, "cached": False,
            "scope": scope, "name": summary.get("name")}


async def cached_brief(client_id: str, user_id: str,
                       context_id: str = None) -> dict | None:
    """The cached brief for one scope, if the vault has not moved since.

    The read half of ``db_build_brief``'s cache: the same scope resolution,
    the same fingerprint test, no model call and no writes. ``GET .../brief``
    answers from here so it can resync a browser without ever starting work,
    and ``POST`` asks it first so a fresh brief comes back as a 200 rather
    than a job that would rebuild an identical page.

    Returns ``None`` when the scope has no cached brief or the vault moved
    (an unreadable fingerprint never matches). Raises ``ValueError`` for a
    scope this user cannot read, exactly like ``db_build_brief``.
    """
    import client_manager

    clients = client_manager.db_list_clients(user_id)
    client = _find_client(clients, client_id)
    if client is None:
        raise ValueError(f"no client with id {client_id!r}")
    if context_id and _find_context(client, context_id) is None:
        raise ValueError(f"no project with id {context_id!r} under this client")

    kind = "context" if context_id else "client"
    scope_id = context_id or client_id
    fingerprint = await _fingerprint()
    cached = _CACHE.get(_cache_key(user_id, kind, scope_id))
    if cached and fingerprint and cached[0] == fingerprint:
        return {"markdown": cached[1], "degraded": cached[2], "cached": True,
                "scope": cached[3], "name": cached[3].get("name")}
    return None
