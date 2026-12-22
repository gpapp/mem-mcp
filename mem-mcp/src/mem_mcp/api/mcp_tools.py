import logging
import re
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from typing import Optional, List
import memory as mem
import sharing
import audit
import skill_catalogue
from mcp_logging import monitor_mcp_tool
from matching_utils import execute_merge
from prompts import load_prompt
from call_context import MCP_CALL_USER

logger = logging.getLogger("memory-vault")

# Initialize FastMCP with the built-in sampling fallback behavior
mcp = FastMCP(
    "MemoryVault",
)

def _current_user() -> str:
    """
    Internal helper to resolve the user vault for this call.

    An in-process caller (the chat job) sets MCP_CALL_USER, since there are
    no HTTP headers inside the process; otherwise the user comes from the
    current request headers.
    """
    user = MCP_CALL_USER.get()
    if user:
        return user
    headers = get_http_headers()
    return mem.extract_user_from_headers(headers)

def _format_fact_md(fact: dict) -> str:
    """
    Render a fact dict as a Markdown block suitable for LLM display.

    Expected keys: id, name, text, category, score (optional), metadata (optional).
    """
    name    = fact.get("name") or ""
    text     = fact.get("text") or ""
    category = fact.get("category") or ""
    fact_id  = fact.get("id") or ""
    score    = fact.get("score")
    metadata = dict(fact.get("metadata") or {})
    # Search results carry scope top-level; merge into metadata for display
    for _k in ("clientName", "clientId", "contextName", "contextId"):
        if fact.get(_k) and _k not in metadata:
            metadata[_k] = fact.get(_k)

    lines = []

    # Heading
    if name:
        lines.append(f"### {name}")
    else:
        lines.append(f"### (unnamed)")

    # Body
    if text:
        lines.append("")
        lines.append(text)

    # Meta row
    meta_parts = []
    if category:
        meta_parts.append(f"📂 **{category}**")
    if score is not None:
        meta_parts.append(f"🎯 score: `{score:.3f}`")
    confidence = fact.get("confidence")
    if confidence is not None:
        evidence = fact.get("evidence") or "-"
        meta_parts.append(f"✅ confidence: `{float(confidence):.2f}` ({evidence})")
    # Scope is a separate axis from confidence and is shown as such. Folding it
    # into the confidence number is what this line exists to avoid: confidence
    # answers "is this the same record?", scope answers "did it match the client
    # I asked for?", and a record can be the right one filed under the wrong scope.
    scope = fact.get("scope") or {}
    if scope.get("strength"):
        parts = []
        if scope.get("requestedClient"):
            parts.append(scope["requestedClient"])
        if scope.get("requestedContext"):
            parts.append(scope["requestedContext"])
        meta_parts.append(
            f"🗂️ scope: {scope.get('clientTier') or 'unrelated'}"
            + (f" ({' · '.join(parts)})" if parts else "")
        )
    if fact_id:
        meta_parts.append(f"🔑 `{fact_id}`")
    if meta_parts:
        lines.append("")
        lines.append(" · ".join(meta_parts))

    # Optional metadata fields (skip noisy internal keys)
    _skip = {"userId", "updatedAt", "timestamp"}
    extra = {k: v for k, v in metadata.items() if k not in _skip and v not in (None, "", {}, [])}
    if extra:
        lines.append("")
        for k, v in extra.items():
            lines.append(f"- **{k}**: {v}")

    return "\n".join(lines)


def _format_facts_md(facts: list) -> str:
    """Render fact dicts as a combined Markdown document, separating weak matches."""
    if not facts:
        return "_No facts found._"
    confident = [f for f in facts if not f.get("weak")]
    weak = [f for f in facts if f.get("weak")]
    blocks = [_format_fact_md(f) for f in confident]
    body = "\n\n---\n\n".join(blocks)
    # An unresolved scope name used to return an empty result set with no
    # explanation, which reads as "the client has no records". It is silent
    # because a filter cannot tell the caller it matched nothing -- so say so
    # here, naming what was asked and what does exist.
    notes = []
    scope = (facts[0] or {}).get("scope") or {}
    for key, label in (("unresolvedClient", "client"), ("unresolvedContext", "context")):
        raw = scope.get(key)
        if raw:
            known = ", ".join(scope.get("knownClients") or []) or "none"
            notes.append(
                f"_Requested {label} `{raw}` did not match any stored scope, so no scope "
                f"prioritisation was applied and the ranking is by match quality alone. "
                f"Known clients: {known}._"
            )
    if notes:
        body = "\n\n".join(notes) + ("\n\n" + body if body else "")
    if not weak:
        return body
    warning = (
        "_Unconfirmed matches below the confidence threshold. They are close but "
        "NOT the same record — do not link, merge, or update them. If you need one "
        "of these, confirm the exact name first; otherwise treat the person/thing as "
        "not yet recorded and add a new fact._"
    )
    weak_body = "\n\n---\n\n".join(_format_fact_md(f) for f in weak)
    if body:
        return f"{body}\n\n---\n\n### Unconfirmed matches\n\n{warning}\n\n{weak_body}"
    return f"### Unconfirmed matches\n\n{warning}\n\n{weak_body}"

@mcp.tool()
@monitor_mcp_tool("add_fact", context_provider=_current_user)
async def add_fact(name: str, text: str, category: str, client: Optional[str] = None, context: Optional[str] = None):
    """Save a fact to the knowledge graph.

    Args:
        name: concise fact header.
        text: detailed Markdown content (bold field labels, bullets).
        category: People, Technology, Client, Project, or Tool.
        client: organisation scope (e.g. "Deutsche Bank"). Reuses stored spelling or creates client; prefer canonical name from `list_clients`.
        context: project within `client` (e.g. "DB AI Adoption"); created if missing only when `client` is given.

    Behavior:
        - Always pass known client/context; omitting leaves fact unscoped and hurts scope-priority search/reclassify/merge/graph filters.
        - People facts: **Role:**, **Company/Team:**, **Domain:**, **Notes:**; include **Client:**/**Project:** lines matching passed scope.

    Returns: success message with memory ID."""
    user_id = _current_user()
    client_id = None
    context_id = None
    
    if client:
        client_obj = mem.db_resolve_client(client, user_id)
        if client_obj:
            client_id = client_obj["id"]
        else:
            client_id = await mem.db_create_client(client, user_id)
    
    if context and client_id:
        ctx_obj = mem.db_resolve_context(context, client_id, user_id)
        if ctx_obj:
            context_id = ctx_obj["id"]
        else:
            context_id = await mem.db_create_context(context, client_id, user_id)
    
    memory_id = await mem.db_add_memory(text, category, user_id, name=name, client_id=client_id, context_id=context_id)
    return f"Successfully added memory with ID: {memory_id}"

@mcp.tool()
@monitor_mcp_tool("search_facts", context_provider=_current_user)
async def search_facts(query: str, category: Optional[str] = None, limit: int = 5, top_p: float = 0.5, names_only: bool = False, client: Optional[str] = None, context: Optional[str] = None, after: Optional[str] = None, before: Optional[str] = None, person: Optional[str] = None):
    """Search facts by keyword/vector blend. Returns Markdown with `confidence` (0-1) and `evidence`.

    Scope (`client`, `context`) PRIORITISES, never filters: other/unscoped records still return, ranked lower. Ask unscoped only for whole-vault search.
    Narrowing (`after`, `before`, `person`) REMOVES records. Explicit after/before win over date phrasing in query.

    Query: short keywords/names/dates, not long natural language. Short queries (<=2 words) skip LLM rewrite; longer queries are rewritten/cached per query+filters.
    Evidence: exact/alias/first+last/first_name = same record; partial_token/fuzzy_name/surname_strong/name_conflict = near miss. Unconfirmed matches are NOT the same record - never link/merge/update/report them as found.

    Args:
        query: keyword/short phrase.
        category: optional People/Technology/Client/Project/Tool.
        limit: max confirmed results (default 5).
        top_p: min confidence (default 0.5). 0.75 ~= exact/alias/first+last; 0.35 includes fuzzy.
        names_only: if True, return confirmed fact names only.
        client: optional client to prioritise; abbreviations like "DB" resolve. Never filters.
        context: optional project within client, resolved against that client's projects, weighted double.
        after/before: inclusive ISO date/datetime bounds; date-only covers whole day; records with no date are outside any window.
        person: mention filter; resolves to stored People record first, else literal string.

    Returns: Markdown results; scope tier shown as assigned/relevant/inferred. If nothing confirmed for a name, add the fact rather than editing an unconfirmed match. Call `list_clients` for exact spellings."""
    facts = await mem.db_search_memories(query, _current_user(), limit, category, top_p, client, context, after=after, before=before, person=person)
    if names_only:
        return "\n".join(f.get("name", "") or f.get("text", "")[:50] for f in facts if f.get("name") and not f.get("weak"))
    if not facts and (client or context):
        # An empty result is indistinguishable from "nothing is stored" unless we
        # say that the scope name itself did not resolve. Resolved again here
        # only on this path, so the normal search pays for one lookup.
        scope = mem.db_plan_search_scope(client, context, _current_user())
        known = ", ".join(scope.get("knownClients") or []) or "none"
        asked = [f"{k} `{v}`" for k, v in (("client", scope.get("unresolvedClient")),
                                           ("context", scope.get("unresolvedContext"))) if v]
        if asked:
            return (
                f"_No facts found._ Requested {' and '.join(asked)} did not match any stored scope, "
                f"so no scope prioritisation was applied. Known clients: {known}. "
                f"Call `list_clients` for exact spellings._"
            )
    return _format_facts_md(facts)

@mcp.tool()
@monitor_mcp_tool("list_categories", context_provider=_current_user)
async def list_categories():
    """List all distinct categories currently used in the memory vault."""
    return mem.db_list_categories(_current_user())

@mcp.tool()
@monitor_mcp_tool("link_facts", context_provider=_current_user)
async def link_facts(sourceFactId: str, targetFactId: str, relationshipType: str, metadata: Optional[dict] = None):
    """
    Create a relationship between two facts or a fact and a diary entry.
    Fact↔Fact links are bidirectional. DiaryEntry↔Fact links are always stored
    as a unidirectional MENTIONS edge regardless of the relationshipType provided.
    IMPORTANT: Use the exact 'id' field returned by search_facts or diary_search_entries. 
    Do not use raw timestamp strings as IDs.
    """
    try:
        await mem.db_link_facts(sourceFactId, targetFactId, relationshipType, metadata or {}, _current_user())
        return f"Linked: {sourceFactId} <-> {targetFactId}"
    except Exception as e:
        logger.warning(f"Failed to link facts: {e}")
        return f"Error: Could not link facts. Ensure both IDs exist in the vault. If you just created them, verify the IDs. If they are older, use 'search_facts' to retrieve the correct IDs before linking. Details: {str(e)}"

@mcp.tool()
@monitor_mcp_tool("unlink_facts", context_provider=_current_user)
async def unlink_facts(sourceFactId: str, targetFactId: str, relationshipType: Optional[str] = None):
    """
    Remove a relationship between two facts or a fact and a diary entry.
    Fact↔Fact removals are bidirectional. DiaryEntry↔Fact always removes the MENTIONS edge.
    Use the exact 'id' fields returned by the system.
    """
    try:
        await mem.db_unlink_facts(sourceFactId, targetFactId, relationshipType, _current_user())
        return f"Unlinked: {sourceFactId} <-> {targetFactId}"
    except Exception as e:
        logger.warning(f"Failed to unlink facts: {e}")
        return f"Error: Could not unlink facts. Details: {str(e)}"

@mcp.tool()
@monitor_mcp_tool("get_fact_neighborhood", context_provider=_current_user)
async def get_fact_neighborhood(factId: str, depth: int = 1, relationshipTypes: Optional[List[str]] = None):
    """
    Explore context around a fact.
    Returns neighboring facts formatted as Markdown.
    """
    neighbors = mem.db_get_neighborhood(factId, depth, relationshipTypes or [], _current_user())
    if not neighbors:
        return "_No connected facts found._"
    return _format_facts_md(neighbors)

@mcp.tool()
@monitor_mcp_tool("update_fact", context_provider=_current_user)
async def update_fact(memoryId: str, name: Optional[str] = None, text: Optional[str] = None, category: Optional[str] = None):
    """
    Update an existing memory by ID. Provide only the fields that need updating.
    For text updates, use Markdown formatting to maintain consistent, readable content.

    Note: this does NOT change scope (client/project) - that is set when the
    fact is added and adjusted via reclassification or the client Management UI.
    If the fact should move to a different client or project, prefer adding a
    new fact under that scope rather than repainting the old one.
    """
    try:
        success = await mem.db_update_memory(memoryId, name, text, category, _current_user())
    except PermissionError as e:
        return f"Error: {e} (write access required)."
    if success:
        return f"Successfully updated memory {memoryId}"
    return f"Error: Memory {memoryId} not found or unauthorized."

@mcp.tool()
@monitor_mcp_tool("delete_fact", context_provider=_current_user)
async def delete_fact(factId: str):
    """Delete a fact."""
    try:
        await mem.db_delete_memory(factId, _current_user())
    except PermissionError as e:
        return f"Error: {e} (write access required)."
    return f"Fact {factId} deleted"

@mcp.tool()
@monitor_mcp_tool("find_patterns", context_provider=_current_user)
async def find_patterns():
    """
    Discover recurring themes across the knowledge graph.
    Returns a Markdown-formatted list of patterns.
    """
    patterns = mem.db_find_patterns(_current_user())
    if not patterns:
        return "_No patterns found yet._"
    lines = ["## Recurring Themes\n"]
    for p in patterns:
        lines.append(f"- **{p['pattern']}** — strength: `{p['strength']}`")
    return "\n".join(lines)

@mcp.tool()
@monitor_mcp_tool("diary_save_entry", context_provider=_current_user)
async def diary_save_entry(content: str, name: Optional[str] = None, timestamp: Optional[str] = None, entryId: Optional[str] = None, metadata: Optional[dict] = None, linked_facts: Optional[list[str]] = None, client: Optional[str] = None, context: Optional[str] = None):
    """Save a new diary entry, or update an existing one.

    Args:
    - content: Entry body. For metadata/link-only updates on an existing entry,
      pass `content=""` with `entryId` and `metadata` and/or `linked_facts`.
    - name: Concise name. Required for a new entry.
    - timestamp: ISO-8601 datetime (e.g. '2026-05-15T14:30:00'), required for new
      entries. **Align to 15-minute boundaries** (:00,:15,:30,:45). Same timestamp
      replaces the existing entry for that timestamp.
    - entryId: Existing entry ID. Use when changing timestamp to move/delete old
      entry, or with empty `content` for metadata/link-only update.
    - metadata: Optional dict merged into existing metadata (does not drop other keys).
    - linked_facts: Optional fact IDs to MENTIONS-link. `[]` clears links; omit to
      preserve existing links. With empty `content`+`entryId`, replaces the link set.
    - client/context: Optional scope. Must match existing client/project; nothing is
      created. Abbreviations/near-misses resolve to stored names; no match is an
      error listing candidates. `context` must belong to `client`.

    Behavior:
    - New entry: requires name, timestamp, non-empty content.
    - Metadata/link-only update: `entryId` + `content=""` + (`metadata` and/or
      `linked_facts`); naming neither is refused. No re-embed/keyword/LLM call.
    - Body rewrite: `entryId` + non-empty content; missing name/timestamp are read
      from stored row. Unknown `entryId` is an error (omit entryId to create).

    Returns: dict with `id`, `timestamp`, resolved `client`/`context` (stored
    spellings or null), and `metadataOnly: true` for metadata/link-only writes.
    """
    user = _current_user()
    metadata_only = entryId is not None and not (content or "").strip()
    if metadata_only:
        # `linked_facts` is the other thing you can change without resending the
        # body. The guard used to be `if not metadata`, so a caller with a
        # transcription it could not afford to resend had no valid call for
        # "attach these facts to that entry" -- it sent the empty body with the
        # ids attached and was refused. Three of those refusals are in
        # `mcp_tools.log`, across three days, for the same entry. Metadata is now
        # only required when it is the *only* thing being changed, and `[]` still
        # clears every link because the caller distinguishes it from `None`.
        if not metadata and linked_facts is None:
            raise ValueError(
                "An empty content with an entryId changes only what it is "
                "given: pass `metadata` for the metadata fields, "
                "`linked_facts` for the MENTIONS links, or the full content to "
                "rewrite the entry."
            )
        merged = await mem.db_update_diary_metadata(entryId, user, metadata or {})
        if merged is None:
            raise ValueError(f"No diary entry with id {entryId!r}.")
        links = None
        if linked_facts is not None:
            await mem.sync_diary_mentions(entryId, user, linked_facts)
            links = len(linked_facts)
        return {"id": entryId, "timestamp": None, "metadataOnly": True,
                "metadata": merged, "mentions": links}

    if entryId and (not name or not timestamp):
        # An `entryId` already names the entry, so its identity fields can be
        # read instead of demanded back. Without this a caller holding a new
        # body and no stored name had **no valid call at all**: the
        # metadata-only path above refuses real content, and this guard wanted
        # fields the server already had. The id is derived from the timestamp,
        # so filling them from the row keeps it and turns the call into an
        # ordinary update rather than the delete-and-recreate below.
        # `db_get_diary_entry` is a plain sync read (the only diary helper that
        # is not a coroutine), so this call must not be awaited -- shipping it
        # as `await …` blew up in production with
        # "TypeError: object dict can't be used in 'await' expression".
        stored = mem.db_get_diary_entry(entryId, user)
        if not stored:
            raise ValueError(
                f"No diary entry with id {entryId!r}. Omit entryId to create a "
                "new entry."
            )
        name = name or stored["name"] or "Untitled Diary Entry"
        timestamp = timestamp or stored["timestamp"]

    if not name or not timestamp:
        raise ValueError(
            "name and timestamp are required for a new entry; to change "
            "metadata on an existing one pass its id as entryId with an empty "
            "content instead."
        )
    if not (content or "").strip():
        # The blank-body case only means "metadata only" when there is an entry
        # to apply it to. Without one it is a mistake, and storing it would
        # create an empty entry that looks like a real one in every list.
        raise ValueError(
            "content is required for a new entry. To change metadata on an "
            "existing entry, pass its id as entryId with an empty content."
        )
    if entryId:
        new_id = mem._diary_id(user, timestamp)
        if entryId != new_id:
            await mem.db_delete_diary(entryId, user)
    client_id = None
    context_id = None
    if client or context:
        scope = await mem.resolve_write_scope(client, context, user)
        client_id = scope["clientId"]
        context_id = scope["contextId"]
    entry_ts = await mem.db_save_diary(content, user, timestamp, name, metadata=metadata, linked_facts=linked_facts, client_id=client_id, context_id=context_id)
    entry_id = mem._diary_id(user, entry_ts)
    return {"id": entry_id, "timestamp": entry_ts,
            "client": scope["clientName"] if client or context else None,
            "context": scope["contextName"] if client or context else None}

@mcp.tool()
@monitor_mcp_tool("diary_search_entries", context_provider=_current_user)
async def diary_search_entries(query: str, limit: int = 3, top_p: float = 0.4, client: Optional[str] = None, context: Optional[str] = None, after: Optional[str] = None, before: Optional[str] = None, person: Optional[str] = None):
    """Search diary entries by vector similarity.

    Scope (`client`, `context`) PRIORITISES, never filters; other/unscoped entries still return, ranked lower.
    Narrowing (`after`, `before`, `person`) REMOVES entries; explicit after/before win over date phrasing.

    Args:
        query: topic keywords or date string (e.g. "SAP evaluation", "May 2026"); avoid long natural-language questions.
        limit: max results (default 3).
        top_p: similarity threshold (default 0.4).
        client: optional client to prioritise; abbreviations resolve. Never filters.
        context: optional project within client, weighted double.
        after/before: inclusive ISO date/datetime; date-only covers whole day.
        person: mention filter by person name.

    Returns: entries with id, timestamp, date, name, content (a preview - the body is capped, never returned whole), score, mentions, keywords, clientName, clientId, contextName, contextId, metadata, scopeStrength, scope. Use `id` with diary_delete_entry or diary_save_entry."""
    return await mem.db_search_diary(query, _current_user(), limit, top_p, client, context, after=after, before=before, person=person)

@mcp.tool()
@monitor_mcp_tool("list_diary_entries", context_provider=_current_user)
async def list_diary_entries(fromTs: Optional[str] = None, toTs: Optional[str] = None):
    """List diary entries in a time range, newest first.

    Args:
        fromTs: ISO-8601 start (default 30 days ago).
        toTs: ISO-8601 end (default now).

    Returns: list of {id, timestamp, name, original_file, client, context}. `client`/`context` are stored spellings (null when unclassified/generic - a real outcome) and can be passed back to diary_save_entry. Entries are keyed by timestamp, not filename."""
    return mem.db_list_diary_entries(_current_user(), fromTs, toTs)

@mcp.tool()
@monitor_mcp_tool("diary_delete_entry", context_provider=_current_user)
async def diary_delete_entry(entryId: str):
    """Delete a diary entry by its ID.

    - entryId: the 'id' field returned by diary_save_entry or diary_search_entries.
    - Returns a confirmation message, or an error if the entry was not found.
    """
    try:
        deleted = await mem.db_delete_diary(entryId, _current_user())
    except PermissionError as e:
        return f"Error: {e} (write access required)."
    if not deleted:
        return f"Entry '{entryId}' not found or does not belong to the current user."
    return f"Deleted diary entry {entryId}"
    
@mcp.tool()
@monitor_mcp_tool("find_duplicates", context_provider=_current_user)
async def find_duplicates(category: str = "People", limit: int = 50, threshold: float = 0.75, max_cluster: int = 4):
    """Find likely-duplicate record clusters for review. NOT a plain cosine scan.

    Candidates are filtered to **compatible client and project scope** first, then scored by blended evidence (vector + name/alias/email). Clusters require a threshold-qualified core member to avoid weak chains.

    Before merging: check scope tiers - the same person or project name can legitimately exist under different clients. Use `suggest_merge` to compare, then `merge_facts` to execute.

    Args:
        category: category to search (default 'People').
        limit: max items to fetch (default 50).
        threshold: starting similarity threshold (default 0.75); raised iteratively if clusters exceed max_cluster.
        max_cluster: max items per cluster (default 4).

    Returns: clusters with avg_similarity, record scope, and basic recommendation (never a finished merge)."""
    try:
        return await mem.db_find_duplicates(_current_user(), category, limit, threshold, max_cluster)
    except Exception as e:
        logger.exception(f"Error in find_duplicates: {e}")
        return f"Error: {str(e)}"

@mcp.tool()
@monitor_mcp_tool("merge_facts", context_provider=_current_user)
async def merge_facts(masterId: str, duplicateIds: List[str], mergedName: str, mergedText: str):
    """Execute a reviewed merge. **Irreversible.**

    Before calling: run `find_duplicates` then `suggest_merge` first, confirm same scope tiers, and get confirmation. Caller must provide consolidated mergedName/mergedText preserving every detail.

    Behavior: updates master with mergedName/mergedText; moves all graph relationships from duplicates to master; deletes duplicate nodes; records pending Qdrant deletions for reconcile. Requires Neo4j APOC.

    Args:
        masterId: surviving record id.
        duplicateIds: record ids to merge into master.
        mergedName: consolidated name.
        mergedText: consolidated Markdown text (bold labels/bullets; People facts keep Role/Company/Domain/Notes).

    Returns: success/error message."""
    user = _current_user()
    try:
        master_id, duplicate_ids = await execute_merge(
            masterId,
            duplicateIds,
            mergedName,
            mergedText,
            user,
            mem.db_get_fact_by_id,
            mem.db_update_memory,
            mem.db_merge_memories,
        )
    except ValueError as exc:
        return f"Error: {exc}"
    return f"Successfully merged {len(duplicate_ids)} facts into {master_id}"

# The review prompt for a duplicate cluster; the records are rendered into the
# user turn, so only the reviewer's instruction lives here.
REVIEW_SYSTEM = load_prompt("merge/review-system")

@mcp.tool()
@monitor_mcp_tool("suggest_merge", context_provider=_current_user)
async def suggest_merge(cluster_json: str):
    """Compare a duplicate cluster; it does **not** choose the master and does not merge.

    Args:
        cluster_json: JSON array of full record dicts (from find_duplicates) or string IDs (fetched automatically).

    Returns: records sorted by completeness with `suggested_master_id` and graph relationships.

    Before deciding: review all text/fields, check scope tiers (same name in different clients may not be duplicates), then call `merge_facts` with consolidated mergedName/mergedText preserving every unique fact."""
    import json

    try:
        records = json.loads(cluster_json)
    except Exception as e:
        return f"Error parsing cluster JSON: {e}"

    if not isinstance(records, list) or not records:
        return "Empty or invalid cluster data."

    # Ensure we have full records. If items are plain strings or dicts missing 'text', fetch them.
    if records:
        user = _current_user()
        fetched = []
        for r in records:
            if isinstance(r, str):
                rid = r
            elif isinstance(r, dict) and "id" in r and "text" not in r:
                rid = r["id"]
            elif isinstance(r, dict) and "text" in r:
                fetched.append(r)
                continue
            else:
                logger.warning(f"suggest_merge: skipping invalid record format: {r!r}")
                continue

            result = mem.db_get_fact_by_id(rid, user)
            if result:
                fetched.append(result)
            else:
                # Fallback to search if not found by direct ID (might be in Qdrant but not Neo4j)
                search_res = await mem.db_search_memories(rid, user, limit=1, top_p=0.0)
                if search_res and isinstance(search_res, list):
                    fetched.append(search_res[0])
        records = fetched

    analyzed = []
    for r in records:
        if not isinstance(r, dict):
            logger.warning(f"suggest_merge: skipping non-dict record: {r!r}")
            continue
        text = r.get("text") or ""
        non_empty = sum(1 for v in r.values() if v not in (None, "", []))
        analyzed.append({
            "id": r.get("id"),
            "name": r.get("name", ""),
            "text": text,
            "date": r.get("date") or r.get("updatedAt") or "",
            "extra_fields": {k: v for k, v in r.items() if k not in ("id", "name", "text", "date", "updatedAt", "similarity")},
            "_completeness": {"text_length": len(text), "non_empty_fields": non_empty},
        })

    analyzed.sort(key=lambda x: (x["_completeness"]["non_empty_fields"], x["_completeness"]["text_length"]), reverse=True)
    top = analyzed[0]

    llm_review = None
    review_records = []
    for record in analyzed:
        review_record = dict(record)
        review_record["text"] = (review_record.get("text") or "")[:2000]
        review_record["extra_fields"] = str(review_record.get("extra_fields") or "")[:2000]
        review_records.append(review_record)
    review_payload = json.dumps(review_records, ensure_ascii=True)
    review_prompt = (
        "Analyze this candidate cluster. Do not execute any merge. "
        "Use decision=review when evidence is incomplete or ambiguous.\n\n"
        f"RECORDS:\n{review_payload}"
    )
    try:
        raw_review = await mem.get_llm_response(
            review_prompt,
            system=REVIEW_SYSTEM,
            model=mem.LARGE_MODEL, base_url=mem.LARGE_LLM_URL,
            num_predict=500,
        )
        match = re.search(r"\{.*\}", raw_review, re.DOTALL)
        if match:
            parsed = json.loads(match.group())
            valid_ids = {record["id"] for record in analyzed}
            if (
                parsed.get("decision") in {"merge", "review", "separate"}
                and parsed.get("recommended_master_id") in valid_ids | {None}
                and isinstance(parsed.get("confidence"), (int, float))
            ):
                llm_review = parsed
    except Exception as exc:
        logger.warning(f"suggest_merge: LLM review failed: {type(exc).__name__}: {exc}")

    return {
        "record_count": len(analyzed),
        "records_by_completeness": analyzed,
        "suggested_master_id": top["id"],
        "suggested_master_name": top["name"],
        "llm_review": llm_review,
        "note": (
            "The completeness ranking is only a fallback. Treat the LLM review as advisory, "
            "verify all records and scope, then call merge_facts only after confirmation."
        ),
    }

@mcp.tool()
@monitor_mcp_tool("list_clients", context_provider=_current_user)
async def list_clients():
    """List all clients (organisations) and their project contexts for this vault.

    Every fact, diary entry and merge is scoped to one of these clients and
    (optionally) one of its contexts. Always call this first when you need exact
    client/context spellings for `add_fact`, `diary_save_entry`, `search_facts`,
    or `diary_search_entries` - abbreviations like "DB" usually resolve, but the
    stored name ("Deutsche Bank (DB)") is what lands in records. Returns clients
    with `active` and `statusPinned` (manually pinned inactive clients still
    match when asked for explicitly).
    """
    return mem.db_list_clients(_current_user())

@mcp.tool()
@monitor_mcp_tool("create_client", context_provider=_current_user)
async def create_client(name: str):
    """
    Create a new client explicitly.
    'name' is the client organization name (e.g. "Deutsche Bank").
    Returns the client ID. Idempotent — returns existing client if name matches.
    """
    user = _current_user()
    existing = mem.db_resolve_client(name, user)
    if existing:
        return {"id": existing["id"], "name": existing["name"], "created": False}
    client_id = await mem.db_create_client(name, user)
    return {"id": client_id, "name": name.strip(), "created": True}
@mcp.tool()
@monitor_mcp_tool("find_skills", context_provider=_current_user)
async def find_skills():
    """
    Scan the skills/ directory and list all available skill workflows.

    Returns one entry per skill with its name and description, so a caller can
    decide which workflow it needs without loading all of them — discovery
    that answers with three opaque filenames costs one `get_skill_workflow`
    call per skill and still tells the reader nothing. Descriptions come from
    each file's YAML front matter, falling back to its opening heading: a
    skill is discoverable the moment its `.md` exists, whether or not the
    author remembered the metadata.
    """
    return skill_catalogue.list_skills()

@mcp.tool()
@monitor_mcp_tool("get_skill_workflow", context_provider=_current_user)
async def get_skill_workflow(skillName: str):
    """
    Retrieve the detailed markdown workflow for a specific skill.
    Allows the LLM to understand and execute complex workflows stored as documentation.
    """
    import os
    # Resolve through the catalogue rather than joining the argument into a
    # path: `skillName` comes from a model, and a name like `../../etc/passwd`
    # would otherwise be read and returned. Only a real skill resolves.
    known = {entry["name"] for entry in skill_catalogue.list_skills()}
    if skillName not in known:
        hint = ", ".join(sorted(known)) or "none found"
        return f"Skill '{skillName}' not found. Available: {hint}."
    path = os.path.join(skill_catalogue.default_skills_dir(), f"{skillName}.md")
    with open(path, "r", encoding="utf-8") as f:
        return f.read()
# ---------------------------------------------------------------------------
# Action items
#
# Commitments are the one thing a consultant is actually measured on, and until
# now they existed only as bullets inside a diary body. This tool reads the
# register the diary save path fills; writes happen in the dashboard/API.
# ---------------------------------------------------------------------------

def _action_scope_ids(client, context, user):
    """Resolve client/context *names* to ids, without creating anything.

    A typo must not mint a Client (the duplicate is permanent: the classifier
    only ever picks from existing names, so the near-miss copy never gets
    linked), so an unknown name resolves to no id and the filter widens rather
    than silently matching nothing.
    """
    if not client and not context:
        return None, None
    wanted_client = (client or "").strip().lower()
    wanted_context = (context or "").strip().lower()
    client_id = context_id = None
    for row in mem.db_list_clients(user) or ():
        name = str(row.get("name") or "").strip().lower()
        if wanted_client and (name == wanted_client or wanted_client in name):
            client_id = row.get("id")
        if wanted_context:
            for ctx in row.get("contexts") or ():
                if str(ctx.get("name") or "").strip().lower() == wanted_context:
                    context_id = ctx.get("id")
                    client_id = client_id or row.get("id")
    return client_id, context_id


def _format_action_items(rows, heading="Action Items"):
    if not rows:
        return "_No action items._"
    lines = [f"## {heading}\n"]
    buckets = (("Overdue", []), ("This week and later", []), ("No due date", []))
    for row in rows:
        item = mem.describe_action_item(row)
        due = item.get("dueAt")
        if not due:
            buckets[2][1].append(item)
        elif item.get("overdue"):
            buckets[0][1].append(item)
        else:
            buckets[1][1].append(item)
    for title, items in buckets:
        if not items:
            continue
        lines.append(f"### {title}\n")
        for item in items:
            owner = f" — **{item['owner']}**" if item.get("owner") else ""
            due = f" — due `{str(item['dueAt'])[:10]}`" if item.get("dueAt") else ""
            scope = ""
            if item.get("clientName"):
                scope = f" — {item['clientName']}"
                if item.get("contextName"):
                    scope += f" / {item['contextName']}"
            # The read half of RAISED_IN: a commitment is only as good as the
            # meeting it can be traced back to, so the row names the record the
            # text was extracted from. `list_diary_entries` / `get_diary_entry`
            # take this id; a manual item has none and says nothing.
            source = ""
            if item.get("sourceId") and item.get("sourceLabel") != "manual":
                kind = ("diary entry" if str(item.get("sourceLabel")).lower()
                        in ("diary", "diaryentry", "diary_entry") else "fact")
                source = f" — raised in {kind} `{item['sourceId']}`"
            lines.append(f"- `{item['status']}` {item['text']}{owner}{due}{scope}{source} "
                         f"_(id: {item['id']})_")
        lines.append("")
    return "\n".join(lines)


@mcp.tool()
@monitor_mcp_tool("list_action_items", context_provider=_current_user)
async def list_action_items(client: Optional[str] = None,
                            context: Optional[str] = None,
                            status: Optional[str] = None,
                            dueBefore: Optional[str] = None):
    """List commitments (from diary `## Actions` / `## Open Questions`).

    `client`/`context` FILTER (not scope-priority): other engagements are wrong answers. Unknown client name widens to whole vault to avoid typo-as-empty.

    Args:
        client: client name (abbreviations resolve).
        context: project within client.
        status: open|done|dropped. Default: open when no scope given; all statuses when scoped.
        dueBefore: ISO date; keep items due on or before it.

    Returns: Markdown grouped Overdue / This week and later / No due date; each row carries id."""
    user = _current_user()
    client_id, context_id = _action_scope_ids(client, context, user)
    rows = mem.db_list_action_items(user, client_id=client_id, context_id=context_id,
                                    status=status, due_before=dueBefore)
    heading = "Action Items"
    if client:
        heading = f"Action Items — {client}"
    return _format_action_items(rows, heading)


def _format_decisions(rows, heading="Decisions"):
    """Render the log newest-first, with what replaced what.

    Ordering is chronological, not grouped by status: a decision log is read as
    a history, and "what did we decide in March, and what changed in June?" is
    the question it answers. Grouping by status would put every superseded row
    in one place, which is exactly the reading that loses the sequence.
    """
    if not rows:
        return "_No decisions recorded._"
    lines = [f"## {heading}\n"]
    for row in rows:
        item = mem.describe_decision(row)
        decider = f" — **{item['decider']}**" if item.get("decider") else ""
        when = f" — {item['decidedAt']}" if item.get("decidedAt") else ""
        scope = ""
        if item.get("clientName"):
            scope = f" — {item['clientName']}"
            if item.get("contextName"):
                scope += f" / {item['contextName']}"
        marker = ""
        if item.get("superseded"):
            marker = " ~~(superseded)~~"
        elif item.get("status") and item["status"] != "active":
            marker = f" _({item['status']})_"
        line = (f"- {item['text']}{decider}{when}{scope}{marker} "
                f"_(id: {item['id']})_")
        lines.append(line)
        if item.get("replaces"):
            lines.append("  - replaced: " + "; ".join(
                str(x) for x in item["replaces"] if x))
    lines.append("")
    return "\n".join(lines)


@mcp.tool()
@monitor_mcp_tool("list_decisions", context_provider=_current_user)
async def list_decisions(client: Optional[str] = None,
                         context: Optional[str] = None,
                         status: Optional[str] = None,
                         includeSuperseded: bool = True):
    """List engagement decisions, newest first (from diary `## Decisions`).

    `client`/`context` FILTER (not scope-priority): other engagements are wrong answers. Unknown client name widens to whole vault to avoid typo-as-empty.

    Args:
        client: client name (abbreviations resolve).
        context: project within client.
        status: active|superseded|reversed|withdrawn.
        includeSuperseded: keep replaced decisions (default true) to preserve history.

    Returns: Markdown rows with id; superseded rows name what replaced them."""
    user = _current_user()
    client_id, context_id = _action_scope_ids(client, context, user)
    rows = mem.db_list_decisions(user, client_id=client_id, context_id=context_id,
                                 status=status, include_inactive=includeSuperseded)
    heading = "Decisions"
    if client:
        heading = f"Decisions — {client}"
    return _format_decisions(rows, heading)


@mcp.tool()
@monitor_mcp_tool("stakeholder_roster", context_provider=_current_user)
async def stakeholder_roster(client: str, context: Optional[str] = None):
    """List engagement stakeholders with role and last-mentioned date (from diary MENTIONS edges).

    Args:
        client: client name (exact/known spelling; unknown is error, not nearest-match).
        context: optional project name within client.

    Returns: Markdown roster; last spoken = newest mentioning diary entry/days since. No date means unmeasured (not stale). Ordered quietest-first; `MEM_ROSTER_STALE_DAYS` flags stale contacts."""
    clients = mem.db_list_clients(_current_user()) or []
    wanted = (client or "").strip().lower()
    found = None
    for row in clients:
        if (row.get("name") or "").strip().lower() == wanted:
            found = row
            break
    if found is None:
        for row in clients:
            name = (row.get("name") or "").strip().lower()
            if wanted and (wanted in name or name in wanted):
                found = row
                break
    if found is None:
        known = ", ".join(sorted(row.get("name") or "?" for row in clients)) or "none"
        return f"No client matches '{client}'. Known clients: {known}."

    context_id = None
    if context:
        wanted_context = context.strip().lower()
        for row in found.get("contexts") or ():
            if (row.get("name") or "").strip().lower() == wanted_context:
                context_id = row.get("id")
                break
        if context_id is None:
            known = ", ".join(row.get("name") or "?" for row in found.get("contexts") or ()) or "none"
            return (f"No project matches '{context}' under {found.get('name')}. "
                    f"Known projects: {known}.")

    try:
        roster = mem.db_stakeholder_roster(_current_user(), client_id=found["id"],
                                           context_id=context_id)
    except ValueError as e:
        return f"Could not read the roster: {e}"
    if not roster.get("ok", True) and not roster.get("rows"):
        return roster.get("markdown") or "_The roster could not be read._"

    try:
        actions = mem.db_list_action_items(_current_user(), client_id=found["id"],
                                           context_id=context_id, status="open")
    except Exception as exc:                              # noqa: BLE001
        logger.warning("roster: open commitments unavailable: %s", exc)
        actions = []
    return mem.attach_open_actions(roster, actions).get("markdown") or ""


_TIMELINE_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_TIMELINE_KIND_LABEL = {
    "diary": "meeting",
    "decision": "decision",
    "action": "commitment",
    "fact": "record",
}


def _short_day(value) -> str:
    """`2026-11-12T…` -> `12 Nov`. Anything unparseable renders as nothing."""
    day = str(value or "")[:10]
    if len(day) < 10 or day[4:5] != "-":
        return ""
    try:
        month = int(day[5:7])
    except ValueError:
        return ""
    if not 1 <= month <= 12:
        return ""
    try:
        number = int(day[8:10])
    except ValueError:
        return ""
    return f"{number} {_TIMELINE_MONTHS[month - 1]}"


def _format_timeline(payload, heading="Timeline") -> str:
    """Render a timeline payload as Markdown, newest month first.

    Only the conversation is printed: meetings, with the people in them, and
    decisions. Closed commitments and added records stay in the payload for
    the dashboard panel, but a chat answer that leads with a commitment log
    buries the conversations the timeline exists to tell -- the commitment
    register and the records themselves answer those questions directly.
    """
    summary = payload.get("summary") or {}
    lines = [f"## {heading}", ""]

    note = payload.get("note")
    if note:
        lines.extend([f"_{note}_", ""])

    counts = []
    for kind, label in (("diary", "meetings"), ("decision", "decisions")):
        value = summary.get(kind) or 0
        if value:
            counts.append(f"{value} {label}")
    if counts:
        lines.extend([" · ".join(counts), ""])

    shown = 0
    for group in payload.get("months") or ():
        events = [event for event in group.get("events") or ()
                  if (event.get("kind") or "diary") not in ("action", "fact")]
        if not events:
            continue
        lines.append(f"### {group.get('label') or 'Undated'}")
        lines.append("")
        for event in events:
            shown += 1
            when = _short_day(event.get("at"))
            kind = _TIMELINE_KIND_LABEL.get(event.get("kind") or "", "entry")
            title = (event.get("title") or "").strip() or "(untitled)"
            row = f"- **{when}** — {title} *({kind})*" if when else f"- {title} *({kind})*"
            people = [p for p in (event.get("participants") or ()) if p]
            if event.get("kind") == "diary" and people:
                row += " — with " + ", ".join(people)
            if event.get("kind") == "decision":
                who = (event.get("decider") or "").strip()
                status = (event.get("status") or "active").strip()
                bits = [b for b in (who, "" if status == "active" else status) if b]
                if bits:
                    row += " — " + ", ".join(bits)
                if event.get("id"):
                    row += f" _({event['id']})_"
            lines.append(row)
            for nested in event.get("decisions") or ():
                nested_title = (nested.get("title") or "").strip() or "(untitled)"
                extra = (nested.get("decider") or "").strip()
                suffix = f" — {extra}" if extra else ""
                lines.append(f"  - _decided:_ {nested_title}{suffix}")
        lines.append("")
    if not shown:
        lines.append("_Nothing recorded for this engagement yet._")
    return "\n".join(lines).rstrip() + "\n"


def _resolve_scope(client: str, context, user):
    """Resolve names to `(client_row, context_id, error)`.

    An unknown name is an error rather than a nearest-match: a timeline is read
    out loud, so landing on the wrong engagement is worse than refusing.
    """
    clients = mem.db_list_clients(user) or []
    wanted = (client or "").strip().lower()
    found = None
    for row in clients:
        if (row.get("name") or "").strip().lower() == wanted:
            found = row
            break
    if found is None:
        for row in clients:
            name = (row.get("name") or "").strip().lower()
            if wanted and (wanted in name or name in wanted):
                found = row
                break
    if found is None:
        known = ", ".join(sorted(row.get("name") or "?" for row in clients)) or "none"
        return None, None, f"No client matches '{client}'. Known clients: {known}."

    if not context:
        return found, None, None

    wanted_context = context.strip().lower()
    for row in found.get("contexts") or ():
        if (row.get("name") or "").strip().lower() == wanted_context:
            return found, row.get("id"), None
    known = ", ".join(row.get("name") or "?" for row in found.get("contexts") or ()) or "none"
    return found, None, (f"No project matches '{context}' under {found.get('name')}. "
                         f"Known projects: {known}.")


@mcp.tool()
@monitor_mcp_tool("client_timeline", context_provider=_current_user)
async def client_timeline(client: str, context: Optional[str] = None, limit: int = 200):
    """Chronological engagement timeline of meetings and decisions, grouped by month.

    Args:
        client: client name.
        context: optional project name within client.
        limit: max events (default 200).

    Scope read from FOR_CLIENT/IN_CONTEXT edges. Returns Markdown newest-month-first, undated last; each meeting names the people in it and decisions carry ids; closed commitments and added records are not listed. Shared engagements omit owner's private decision/commitment registers and state that."""
    user = _current_user()
    found, context_id, error = _resolve_scope(client, context, user)
    if error:
        return error

    try:
        payload = mem.db_engagement_timeline(
            user, client_id=found["id"], context_id=context_id or "", limit=limit)
    except ValueError as e:
        return f"Could not build the timeline: {e}"
    except RuntimeError as e:
        return f"Could not build the timeline: {e}"

    heading = found.get("name") or client
    project = None
    for row in found.get("contexts") or ():
        if context_id and row.get("id") == context_id:
            project = row.get("name")
            break
    if project:
        heading = f"{heading} / {project}"
    return _format_timeline(payload, heading)


_DELIVERABLE_KIND_LABEL = {
    "assessment": "assessment",
    "roadmap": "roadmap",
    "deck": "deck",
    "report": "report",
    "other": "deliverable",
}


def _format_deliverables(rows, heading="Deliverables"):
    """One line per artifact, newest first, with the state that matters.

    The status is printed for every row because "was this sent" is the question
    the register exists to answer, and a list of names does not answer it.
    """
    if not rows:
        return "_No artifacts recorded for this engagement yet._"
    lines = ["## " + heading, ""]
    for item in rows:
        kind = _DELIVERABLE_KIND_LABEL.get(item.get("kind") or "other", "deliverable")
        when = (item.get("deliveredAt") or "")[:10]
        prefix = "**%s**" % when if when else "_undated_"
        status = item.get("statusLabel") or item.get("status") or "draft"
        lines.append("- %s — %s (%s), %s" % (prefix, item.get("name"), kind, status))
        lines.append("  _(id: %s)_" % item.get("id"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Skills & Resources
# ---------------------------------------------------------------------------
from mcp_skills import register_skills
register_skills(mcp)
