"""Memory, duplicate-cluster and category routes.

The fact CRUD routes, the duplicate scan/draft/merge endpoints and the
category list live on `router`. The merge-draft budget constants and the
request models they validate travel with them.

This module must never import gui.py: the dependency direction is
gui -> routes_memories -> deps / auth / domain modules.
"""

import json
import os
import re
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import memory as mem
from auth import _service_unavailable
from deps import _require_admin, _require_user
from matching_utils import (MergeDraftTooLarge, execute_merge,
                             format_people_merge_text, merge_draft_output_budget)
from migrate_client_context import reclassify_single_fact
from prompts import load_prompt

# The draft is the ONE LLM call that json.dumps the full text of every selected
# record with no cap, so its output budget cannot come from a window either. It
# comes from what the context has left: merge_draft_output_budget() returns
# context - prompt and the caller passes that straight to num_predict.
#
# This used to be a constant, and the constant was the bug. Measured on real
# facts, nemotron-3-nano:4b spends 2,776 output tokens on a four-record draft
# and 5,657 on twelve (temperature 0.0, so min == max over runs). A constant of
# 4,000 served the four-record case it was measured on and truncated the
# twelve-record one: the model ran out of budget mid-JSON, never emitted the
# closing brace, `re.search(r"\{.*\}")` matched nothing, and the guard that was
# meant to prevent it had only checked that the *prompt* fit. The 900 it
# replaced failed the same way, one cluster smaller. Do not reinstate a literal
# budget here -- the output need scales with the selection, so a constant is
# either too small for the largest allowed cluster or wastefully large for the
# smallest.
#
# This floor buys no extra budget. It is what turns "this cannot finish" into a
# refusal: below it no draft can complete, so the answer is a 400 naming the
# record count, not a 502 that reads as an LLM fault.
MERGE_DRAFT_MIN_NUM_PREDICT = int(os.getenv("MEM_MERGE_MIN_NUM_PREDICT") or 3000)

# Must track OLLAMA_CONTEXT_LENGTH on the ollama service. The draft prompt is
# uncapped by design, so *some* bound has to live in code -- the alternative is
# a selection that is arithmetically impossible to serve.
MERGE_CONTEXT_TOKENS = int(os.getenv("MEM_MERGE_CONTEXT_TOKENS") or 16332)

# Conservative chars-per-token for the budget check. Measured on this vault's
# real merge prompts: 3.21 at 6.7k chars, 3.31 at 43.5k -- the ratio *drifts
# down* as the prompt grows, so a ratio that is safe on small prompts is not
# safe on large ones. Rounded down to 3.0 so the estimate errs toward
# rejecting a request that would not have fit anyway. This is a budget guard,
# not a tokenizer; being wrong here costs a clear 400, not a silent truncation.
MERGE_PROMPT_CHARS_PER_TOKEN = 3.0

# The advertised max_cluster range used to be 2-20, which is a lie -- and it is
# the *answer* that stops being servable first, not the prompt. Measured prompt
# tokens for cumulative prefixes of the 20 longest facts: 4 -> 3,783, 8 -> 6,393,
# 12 -> 8,801, 18 -> 12,167, 20 -> 13,123. Against the 16,332 ceiling that
# leaves 7,531 at twelve records, and a twelve-record draft measures 5,657
# output tokens, so the largest allowed selection completes with room to spare.
# Eighteen records would leave 4,165 against an output need that grows with the
# selection -- a truncation wearing a number. The cap is enforced on the draft
# request too, not only on the scan, since the draft endpoint is a separate POST
# and used to accept any number of records.
MERGE_MAX_CLUSTER = int(os.getenv("MEM_MERGE_MAX_CLUSTER") or 12)

# The two merge-draft system prompts (People vs general records). They are
# chosen by category at the call site, not assembled.
MERGE_DRAFT_PEOPLE_SYSTEM = load_prompt("merge/draft-people-system")
MERGE_DRAFT_SYSTEM = load_prompt("merge/draft-system")

# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class MemoryCreate(BaseModel):
    text: str
    name: Optional[str] = None
    category: str = "General"
    tags: Optional[str] = ""
    client: Optional[str] = None
    context: Optional[str] = None

    class Config:
        extra = "allow"


class MemoryUpdate(BaseModel):
    text: Optional[str] = None
    name: Optional[str] = None
    category: Optional[str] = None
    tags: Optional[str] = None
    client: Optional[str] = None
    context: Optional[str] = None

    class Config:
        extra = "allow"


class MemoryLink(BaseModel):
    sourceId: str
    targetId: str
    relType: str = "KNOWS"


class MemoryMerge(BaseModel):
    masterId: str
    duplicateIds: list[str]
    mergedName: str
    mergedText: str


class MemoryMergeDraft(BaseModel):
    factIds: list[str]


class ScopeUpdate(BaseModel):
    clientId: Optional[str] = None
    contextId: Optional[str] = None


router = APIRouter()


@router.put("/api/memories/{memory_id}", response_class=JSONResponse)
async def api_update_memory(memory_id: str, request: Request, body: MemoryUpdate):
    try:
        # Build metadata from tags and any extra fields
        all_fields = body.dict()
        metadata = {"tags": [t.strip() for t in (all_fields.pop("tags", "") or "").split(",") if t.strip()]}
        for std_key in ("text", "name", "category", "tags"):
            all_fields.pop(std_key, None)
        for k, v in all_fields.items():
            if v is not None and v != "":
                metadata[k] = v
        user_id = _require_user(request)
        found = await mem.db_update_memory(memory_id, body.name, body.text, body.category, user_id, metadata)
        if not found:
            raise HTTPException(status_code=404, detail="Memory not found or access denied.")
        if body.client:
            c = mem.db_resolve_client(body.client, user_id)
            client_id = c["id"] if c else await mem.db_create_client(body.client, user_id)
            await mem.link_fact_to_client(memory_id, client_id, user_id)
            if body.context:
                cx = mem.db_resolve_context(body.context, client_id, user_id)
                context_id = cx["id"] if cx else await mem.db_create_context(body.context, client_id, user_id)
                await mem.link_fact_to_context(memory_id, context_id, user_id)
        return {"id": memory_id, "name": body.name, "text": body.text, "category": (body.category.strip().capitalize() if body.category else "General"), "metadata": metadata}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/memories", response_class=JSONResponse)
async def api_list_memories(request: Request):
    """List all memories for the current user."""
    try:
        return mem.db_list_memories(_require_user(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/duplicates", response_class=JSONResponse)
async def api_find_duplicates(
    request: Request,
    category: str = "People",
    limit: int = 50,
    threshold: float = 0.75,
    max_cluster: int = 4,
):
    """Find scope-compatible duplicate clusters for the current user."""
    try:
        if not 2 <= max_cluster <= MERGE_MAX_CLUSTER:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"max_cluster must be between 2 and {MERGE_MAX_CLUSTER}. "
                    "Larger clusters are arithmetically impossible to serve: the "
                    "merge draft sends the full text of every selected record in "
                    "one uncapped prompt, and past this size the prompt alone "
                    "exceeds the model's context window."
                ),
            )
        if not 0.0 <= threshold <= 1.0:
            raise HTTPException(status_code=400, detail="threshold must be between 0 and 1")
        return await mem.db_find_duplicates(
            _require_admin(request), category.strip() or "People", limit, threshold, max_cluster
        )
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/duplicates/merge", response_class=JSONResponse)
async def api_merge_duplicates(request: Request, body: MemoryMerge):
    """Merge a manually reviewed duplicate cluster."""
    try:
        user_id = _require_admin(request)
        master_id, duplicate_ids = await execute_merge(
            body.masterId,
            body.duplicateIds,
            body.mergedName,
            body.mergedText,
            user_id,
            mem.db_get_fact_by_id,
            mem.db_update_memory,
            mem.db_merge_memories,
        )
        return {"masterId": master_id, "duplicateIds": duplicate_ids}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/duplicates/draft", response_class=JSONResponse)
async def api_generate_duplicate_draft(request: Request, body: MemoryMergeDraft):
    """Generate an editable merge draft from explicitly selected fact records."""
    user_id = _require_admin(request)
    fact_ids = list(dict.fromkeys(str(fact_id).strip() for fact_id in body.factIds if str(fact_id).strip()))
    if len(fact_ids) < 2:
        raise HTTPException(status_code=400, detail="Select at least two records")
    if len(fact_ids) > MERGE_MAX_CLUSTER:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Select at most {MERGE_MAX_CLUSTER} records for one draft. Past "
                "that, the prompt and the answer together exceed the model's "
                "context window, and the draft is truncated mid-JSON instead of "
                "returned. This is the same cap the scan uses -- split the cluster."
            ),
        )

    records = [mem.db_get_fact_by_id(fact_id, user_id) for fact_id in fact_ids]
    if any(record is None for record in records):
        raise HTTPException(status_code=400, detail="Every selected record must belong to the current user")

    prompt_records = [
        {
            "id": record["id"],
            "name": record.get("name") or "",
            "text": record.get("text") or "",
            "category": record.get("category") or "",
            "client": record.get("clientName") or "",
            "context": record.get("contextName") or "",
            "metadata": record.get("metadata") or {},
        }
        for record in records
    ]
    is_people = all((record.get("category") or "").casefold() == "people" for record in records)
    system = (MERGE_DRAFT_PEOPLE_SYSTEM if is_people else MERGE_DRAFT_SYSTEM)
    prompt = (
        "Create an editable merge draft from exactly these selected records. "
        "The draft MUST retain all information from all records; completeness is more important than brevity. "
        "Readable paragraph structure is required: separate distinct topics with blank lines. "
        "Do not mention the merge process in the result.\n\n"
        f"SELECTED RECORDS:\n{json.dumps(prompt_records, ensure_ascii=True, default=str)}"
    )
    try:
        # Refuse an over-budget selection instead of letting it fail as a 502.
        # The prompt is uncapped by construction, so a large enough selection is
        # a client error with a known remedy (merge in smaller batches), not an
        # LLM failure. Estimated, not tokenized -- see MERGE_PROMPT_CHARS_PER_TOKEN.
        # The helper returns the whole remainder, so the budget the guard checked
        # and the budget the model is given cannot drift apart: the call cannot
        # be reached unless the helper returned.
        num_predict = merge_draft_output_budget(
            len(prompt),
            context_tokens=MERGE_CONTEXT_TOKENS,
            min_predict=MERGE_DRAFT_MIN_NUM_PREDICT,
            chars_per_token=MERGE_PROMPT_CHARS_PER_TOKEN,
        )
        raw = await mem.get_llm_response(
            prompt, system=system, model=mem.LARGE_MODEL, base_url=mem.LARGE_LLM_URL,
            num_predict=num_predict,
        )
        match = re.search(r"\{.*\}", raw or "", re.DOTALL)
        if not match:
            raise ValueError("LLM returned no JSON draft")
        draft = json.loads(match.group())
        name = str(draft.get("name") or "").strip()
        if is_people:
            text = format_people_merge_text(
                draft.get("role"), draft.get("company"),
                draft.get("domain"), draft.get("notes")
            )
        else:
            text = str(draft.get("text") or "").strip()
        if not name or not text:
            raise ValueError("LLM returned an incomplete draft")
        return {"factIds": fact_ids, "mergedName": name, "mergedText": text}
    except MergeDraftTooLarge as exc:
        # Must precede the ValueError handler below: MergeDraftTooLarge is a
        # ValueError, so the wrong order silently turns this refusal back into
        # the 502 it exists to avoid.
        raise HTTPException(
            status_code=400,
            detail=(
                f"These {len(fact_ids)} records are too large to merge in one draft "
                f"(~{exc.prompt_tokens} prompt tokens leave {exc.available} to write "
                f"with, and a complete draft needs {exc.min_predict}). Select fewer "
                f"records -- about {exc.source_chars} characters of source text fits "
                f"in a single draft at the current settings."
            ),
        )
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=502, detail=f"Could not generate merge draft: {exc}")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/memories/{memory_id}", response_class=JSONResponse)
async def api_get_memory(memory_id: str, request: Request):
    """Fetch a single memory enriched with links and metadata."""
    user_id = _require_user(request)
    # We use db_list_memories and filter to reuse the complex enrichment logic
    # which handles Neo4j link aggregation and property cleaning.
    all_m = mem.db_list_memories(user_id)
    m = next((x for x in all_m if x["id"] == memory_id), None)
    if not m:
        raise HTTPException(status_code=404, detail="Memory not found or access denied.")
    return m


@router.post("/api/memories/{memory_id}/reclassify", response_class=JSONResponse)
async def api_reclassify_memory(memory_id: str, request: Request):
    """Re-run the Ollama scope classifier on a single fact and return the updated item."""
    user_id = _require_user(request)
    try:
        await reclassify_single_fact(memory_id, user_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
    # Re-fetch enriched item and emit SSE so other tabs update.
    all_m = mem.db_list_memories(user_id)
    m = next((x for x in all_m if x["id"] == memory_id), None)
    if not m:
        raise HTTPException(status_code=404, detail="Memory not found after reclassification.")
    await mem.publish_db_event(user_id, "memory_changed", {"action": "update", "id": memory_id,
                                                            "category": m.get("category"), "name": m.get("name")})
    return m


class FactRelevant(BaseModel):
    clientId: str


@router.post("/api/memories/{memory_id}/relevant", response_class=JSONResponse, status_code=201)
async def api_add_memory_relevant(memory_id: str, request: Request, body: FactRelevant):
    """Add a RELEVANT_TO link from a fact to a client."""
    try:
        await mem.db_add_fact_relevant(memory_id, body.clientId, _require_user(request))
        return {"status": "linked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.delete("/api/memories/{memory_id}/relevant/{client_id}", response_class=JSONResponse)
async def api_remove_memory_relevant(memory_id: str, client_id: str, request: Request):
    """Remove a RELEVANT_TO link from a fact to a client."""
    try:
        await mem.db_remove_fact_relevant(memory_id, client_id, _require_user(request))
        return {"status": "unlinked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/memories", response_class=JSONResponse, status_code=201)
async def api_create_memory(request: Request, body: MemoryCreate):
    try:
        user_id = _require_user(request)
        metadata = {"tags": [t.strip() for t in body.tags.split(",") if t.strip()]} if body.tags else {}
        client_id = None
        context_id = None
        if body.client:
            c = mem.db_resolve_client(body.client, user_id)
            client_id = c["id"] if c else await mem.db_create_client(body.client, user_id)
        if body.context and client_id:
            cx = mem.db_resolve_context(body.context, client_id, user_id)
            context_id = cx["id"] if cx else await mem.db_create_context(body.context, client_id, user_id)
        doc_id = await mem.db_add_memory(body.text, body.category, user_id, metadata, name=body.name, client_id=client_id, context_id=context_id)
        return {
            "id": doc_id, "text": body.text, "name": body.name,
            "category": body.category.strip().capitalize(), "metadata": metadata,
            "clientId": client_id, "clientName": c["name"] if client_id and c else None,
            "contextId": context_id, "contextName": cx["name"] if context_id and cx else None,
        }
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.post("/api/memories/link", response_class=JSONResponse, status_code=201)
async def api_link_memory(request: Request, body: MemoryLink):
    try:
        await mem.db_link_facts(body.sourceId, body.targetId, body.relType, {}, _require_user(request))
        return {"status": "linked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


class MemoryUnlink(BaseModel):
    sourceId: str
    targetId: str
    relType: Optional[str] = None


@router.delete("/api/memories/link", response_class=JSONResponse)
async def api_unlink_memory(request: Request, body: MemoryUnlink):
    try:
        await mem.db_unlink_facts(body.sourceId, body.targetId, body.relType or "", _require_user(request))
        return {"status": "unlinked"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.delete("/api/memories/{memory_id}", response_class=JSONResponse)
async def api_delete_memory(memory_id: str, request: Request):
    try:
        await mem.db_delete_memory(memory_id, _require_user(request))
        return {"deleted": memory_id}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.get("/api/categories", response_class=JSONResponse)
async def api_list_categories(request: Request):
    try:
        return mem.db_list_categories(_require_user(request))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)


@router.put("/api/memories/{memory_id}/scope", response_class=JSONResponse)
async def api_set_memory_scope(memory_id: str, request: Request, body: ScopeUpdate):
    """Replace a fact's client/project assignment (null clears that side)."""
    try:
        try:
            scope = await mem.db_set_fact_scope(memory_id, body.clientId, body.contextId, _require_user(request))
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        if scope is None:
            raise HTTPException(status_code=404, detail="Memory not found or access denied.")
        return {"id": memory_id, **scope}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        raise _service_unavailable(e)
