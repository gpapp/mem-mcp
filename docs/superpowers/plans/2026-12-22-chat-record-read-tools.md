# Chat Record Read Tools Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the dashboard chat two by-id read tools - `get_fact` and `get_diary_entry` - that return a record's content and metadata as Markdown, with `from`/`to` character windows so a long record can be paged instead of truncated.

**Architecture:** Two `ChatTool` entries in `chat_manager.py`, each a thin adapter over an existing or new by-id read. The fact path reuses the sharing-aware `db_get_fact_by_id`; the diary path gets a new full-read helper next to the identity-only `db_get_diary_entry`. A shared window helper slices only the content; metadata is always rendered whole, and a continuation line tells the model the next `from`.

**Tech Stack:** Python 3, pytest-style `unittest`, FastAPI app internals; no new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-22-chat-record-read-tools-design.md`

## Global Constraints

- Chat-only: no new MCP-server tool, no REST endpoint, no write-path change.
- `from`/`to` slice the content only (`text` for a fact, `content` for a diary entry); metadata is never sliced.
- Character offsets, not lines; defaults `from=0`, `to=from+4000`; clamped to `[0, len]`.
- Results are Markdown, no emoji, and the 6000-char `cap_result` backstop stays.
- The new diary helper is a plain sync read - never `await` it (shipping that as `await` blew up in production: "object dict can't be used in 'await' expression").
- Leave `db_get_diary_entry`'s shape untouched - `diary_save_entry` depends on it.
- Scope is enforced like `get_fact_neighborhood`: refusal wording for out-of-scope, "not found" for unknown ids.
- Tests run from `mem-mcp/` with the repo venv: `/data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_chat`
- After edits run `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check`.

## Review Focus

The input classes most likely to bite, each pinned by a test in the owning task:

1. **Inverted or absurd windows** (`to <= from`, `from` past the end, negative values) - must clamp or answer a clear message, never raise.
2. **Non-string metadata values** (neo4j `DateTime`, nested dicts from node properties) - rendered with `str()`, never a crash.
3. **Unknown id vs out-of-scope id** - two distinct messages, and the not-found case must not reveal the record.
4. **Window boundaries** - `to == len` yields no continuation line; an empty slice at the end renders cleanly.
5. **A shared/granted record whose primary scope is hidden** - refused by scope, never silently read.

---

### Task 1: `get_fact` with a content window

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/chat_manager.py` (window helpers, adapter, `CHAT_TOOLS` entry)
- Test: `mem-mcp/tests/test_chat.py`

**Interfaces:**
- Consumes: `fns["get_fact_by_id"](fact_id) -> Optional[dict]` (returns the full Fact node dict: `id, name, text, category, date?, metadata?, ...`), `fns["client_items"](client_id)` / `fns["context_items"](context_id)` for the existing `_root_in_scope`.
- Produces: `DEFAULT_READ_WINDOW = 4000`, `_slice_window(content: str, start, end) -> tuple[str, int, int]` (returns `(slice, start, stop)`; raises `ValueError` with a user-readable message for non-integer or **inverted** windows - `to < from`; an empty window `to == from` is not an error and renders the metadata with an empty body), `_continuation_note(total: int, stop: int) -> str` (empty string when nothing remains), `_format_record_read(record: dict, body: str, stop: int, total: int) -> str` (the shared Markdown renderer). Task 2 reuses all of them.

- [ ] **Step 1: Write the failing tests**

Add to `AdapterTests` in `mem-mcp/tests/test_chat.py`, and update `RegistryTests.test_registry_is_exactly_the_six_read_only_tools` to `..._seven_...` with `"get_fact"` added to the expected set:

```python
def test_get_fact_renders_markdown_with_metadata_and_no_note(self):
    fact = {"id": "f1", "name": "Acme kickoff", "text": "Short body.",
            "category": "Notes", "date": "2026-01-05"}
    result = asyncio.run(chat_manager.dispatch_tool(
        "get_fact", {"factId": "f1"}, chat_manager.Scope(),
        {"get_fact_by_id": lambda fid: fact}))
    self.assertTrue(result.startswith("### Acme kickoff"))
    self.assertIn("Short body.", result)
    self.assertIn("`f1`", result)
    self.assertIn("Notes", result)
    self.assertNotIn("Read on with", result)

def test_get_fact_windows_content_and_keeps_metadata_whole(self):
    fact = {"id": "f1", "name": "Long", "text": "x" * 10000,
            "metadata": {"owner": "Gergely"}}
    result = asyncio.run(chat_manager.dispatch_tool(
        "get_fact", {"factId": "f1", "from": 4000, "to": 4500},
        chat_manager.Scope(), {"get_fact_by_id": lambda fid: fact}))
    self.assertIn("x" * 500, result)
    self.assertNotIn("x" * 501, result)          # exactly the window
    self.assertIn("owner", result)               # metadata untouched
    self.assertIn("10000 characters total", result)
    self.assertIn("from=4500", result)           # continuation line

def test_get_fact_at_the_exact_end_has_no_continuation(self):
    fact = {"id": "f1", "name": "N", "text": "abc"}
    result = asyncio.run(chat_manager.dispatch_tool(
        "get_fact", {"factId": "f1", "from": 1, "to": 3},
        chat_manager.Scope(), {"get_fact_by_id": lambda fid: fact}))
    self.assertIn("bc", result)
    self.assertNotIn("Read on with", result)

def test_get_fact_reports_not_found_and_out_of_scope_distinctly(self):
    missing = asyncio.run(chat_manager.dispatch_tool(
        "get_fact", {"factId": "f9"}, chat_manager.Scope(),
        {"get_fact_by_id": lambda fid: None}))
    self.assertEqual(missing, "Fact f9 was not found.")
    fact = {"id": "f1", "name": "N", "text": "t"}
    refused = asyncio.run(chat_manager.dispatch_tool(
        "get_fact", {"factId": "f1"},
        chat_manager.Scope(client_id="c1", client="Acme"),
        {"get_fact_by_id": lambda fid: fact, "client_items": lambda cid: {"facts": []}}))
    self.assertEqual(refused, "That fact is outside the selected client/project scope.")

def test_get_fact_rejects_an_inverted_window_without_raising(self):
    fact = {"id": "f1", "name": "N", "text": "y" * 50}
    result = asyncio.run(chat_manager.dispatch_tool(
        "get_fact", {"factId": "f1", "from": 40, "to": 10},
        chat_manager.Scope(), {"get_fact_by_id": lambda fid: fact}))
    self.assertIn("Nothing to read", result)
    self.assertIn("50 characters", result)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd mem-mcp && MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_chat.AdapterTests tests.test_chat.RegistryTests -v`
Expected: FAIL - `Unknown tool: get_fact.` and the registry-set mismatch.

- [ ] **Step 3: Implement**

In `chat_manager.py`:

```python
DEFAULT_READ_WINDOW = 4000

def _slice_window(content, start, end):
    """(slice, start, stop) for one read window. Raises ValueError on a bad range."""
    length = len(content)
    try:
        start = 0 if start is None else int(start)
        end = None if end is None else int(end)
    except (TypeError, ValueError):
        raise ValueError("from and to must be integers (character offsets).")
    start = max(0, min(start, length))
    stop = length if end is None else max(0, min(end, length))
    if stop < start:
        raise ValueError(f"Nothing to read: from={start} but to={stop} "
                         f"(content is {length} characters).")
    return content[start:stop], start, stop

def _continuation_note(total, stop):
    if stop >= total:
        return ""
    return f"_Read on with from={stop} - {total} characters total._"
```

Adapter:

```python
async def _get_fact(args, scope, fns):
    fact_id = args["factId"]
    record = fns["get_fact_by_id"](fact_id)
    if not record:
        return f"Fact {fact_id} was not found."
    if not _root_in_scope(fact_id, scope, fns):
        return "That fact is outside the selected client/project scope."
    content = record.get("text") or ""
    try:
        body, _, stop = _slice_window(content, args.get("from"), args.get("to"))
    except ValueError as exc:
        return str(exc)
    return _format_record_read(record, body, stop, len(content))
```

`_format_record_read(record, body, stop, total)` is a small Markdown renderer: `### {name or "(unnamed)"}`, blank line, body when non-empty, blank line, a meta line `` 🔑 ``-free - `` `{id}` · {category} · {date} `` - then one `- **key**: value` bullet per remaining property (skip `id, name, text, category, userId, updatedAt, timestamp`), flattening a nested `metadata` dict into the same bullets, values via `str()`. End with `_continuation_note(total, stop)` when non-empty.

Register in `CHAT_TOOLS` (after `get_fact_neighborhood`):

```python
"get_fact": ChatTool(
    name="get_fact",
    description=("Read one fact by id: its content and metadata as Markdown. "
                 "Long content is windowed with from/to character offsets."),
    parameters={
        "type": "object",
        "properties": {
            "factId": {"type": "string"},
            "from": {"type": "integer", "minimum": 0},
            "to": {"type": "integer", "minimum": 0},
        },
        "required": ["factId"],
    },
    adapter=_get_fact,
),
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd mem-mcp && MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_chat -v`
Expected: PASS (all, including the pre-existing tests).

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/chat_manager.py mem-mcp/tests/test_chat.py
git commit -m "chat: read a fact by id with a content window"
```

---

### Task 2: `get_diary_entry` with a content window

**Files:**
- Modify: `mem-mcp/src/mem_mcp/domain/diary_manager.py` (full by-id read)
- Modify: `mem-mcp/src/mem_mcp/api/chat_manager.py` (adapter, `CHAT_TOOLS`, `_tool_functions`)
- Test: `mem-mcp/tests/test_chat.py`

**Interfaces:**
- Consumes: `_slice_window`, `_continuation_note` from Task 1; `_entry_in_scope(entry, scope)` (existing).
- Produces: `db_read_diary_entry(entry_id: str, user_id: str) -> Optional[dict]` - a plain sync read returning `{id, name, timestamp, content, metadata (dict), client, context, ownerUserId?}`, sharing-aware like `db_list_diary_entries` (widen by readable owners, then filter). Registered in `_tool_functions` as `"get_diary_entry": lambda entry_id: dm.db_read_diary_entry(entry_id, user)`.

- [ ] **Step 1: Write the failing tests**

Update `RegistryTests.test_registry_is_exactly_the_seven_...` to eight with `"get_diary_entry"`, and add:

```python
def test_get_diary_entry_renders_markdown_with_metadata(self):
    entry = {"id": "d1", "name": "Standup", "timestamp": "2026-01-05T09:00:00",
             "content": "Body text.", "metadata": {"attendees": "A, B"},
             "client": "Acme", "context": None}
    result = asyncio.run(chat_manager.dispatch_tool(
        "get_diary_entry", {"entryId": "d1"}, chat_manager.Scope(client="Acme"),
        {"get_diary_entry": lambda eid: entry}))
    self.assertTrue(result.startswith("### Standup"))
    self.assertIn("2026-01-05T09:00:00", result)
    self.assertIn("attendees", result)
    self.assertIn("Body text.", result)

def test_get_diary_entry_windows_content_only(self):
    entry = {"id": "d1", "name": "Long", "timestamp": "t", "content": "z" * 9000,
             "metadata": {"k": "v"}}
    result = asyncio.run(chat_manager.dispatch_tool(
        "get_diary_entry", {"entryId": "d1", "from": 100, "to": 200},
        chat_manager.Scope(), {"get_diary_entry": lambda eid: entry}))
    self.assertIn("z" * 100, result)
    self.assertNotIn("z" * 101, result)
    self.assertIn("k", result)
    self.assertIn("from=200", result)

def test_get_diary_entry_refuses_out_of_scope_and_unknown_ids(self):
    entry = {"id": "d1", "name": "N", "timestamp": "t", "content": "c",
             "client": "Other", "context": None}
    refused = asyncio.run(chat_manager.dispatch_tool(
        "get_diary_entry", {"entryId": "d1"}, chat_manager.Scope(client="Acme"),
        {"get_diary_entry": lambda eid: entry}))
    self.assertEqual(refused, "That diary entry is outside the selected client/project scope.")
    missing = asyncio.run(chat_manager.dispatch_tool(
        "get_diary_entry", {"entryId": "d9"}, chat_manager.Scope(),
        {"get_diary_entry": lambda eid: None}))
    self.assertEqual(missing, "Diary entry d9 was not found.")
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd mem-mcp && MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_chat.AdapterTests tests.test_chat.RegistryTests -v`
Expected: FAIL - `Unknown tool: get_diary_entry.` and the registry-set mismatch.

- [ ] **Step 3: Implement `db_read_diary_entry` in `diary_manager.py`**

Plain sync function (like `db_get_diary_entry`, NOT a coroutine). One Cypher read by id, widened to readable owners, shaped after `db_list_diary_entries`:

```python
def db_read_diary_entry(entry_id: str, user_id: str) -> Optional[dict]:
    """One diary entry in full - content, metadata, timestamp and scope names.

    Sharing-aware like db_list_diary_entries: widen to readable owners, then
    filter through the grant's scope ids. db_get_diary_entry stays the
    identity-only read for diary_save_entry; this one is for readers.
    """
    neo4j_driver = get_neo4j()
    if not neo4j_driver:
        raise RuntimeError("Neo4j not connected.")
    owner_ids = sharing.readable_owner_ids(user_id)
    scope_map = sharing.accessible_owner_scope(user_id)
    owners = scope_map["owners"] if scope_map else None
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
        if owner != user_id and not _shared_record_visible(
            owner,
            (row.get("clientId"),) if row.get("clientId") else (),
            (row.get("contextId"),) if row.get("contextId") else (),
            set(), owners,
        ):
            return None
        raw_meta = row.get("metadata")
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
        return {
            "id": row["id"],
            "name": row.get("name") or "Unnamed",
            "timestamp": str(row["timestamp"]) if row.get("timestamp") else "",
            "content": row.get("content") or "",
            "metadata": meta,
            "client": row.get("clientName") or None,
            "context": row.get("contextName") or None,
            "ownerUserId": owner if owner != user_id else None,
        }
```

(Adjust names to the module's actual sharing helpers if they differ; `_shared_record_visible` and the widen-then-filter pattern are already in this module from `db_list_diary_entries`.)

- [ ] **Step 4: Implement the chat side**

In `_tool_functions` add `"get_diary_entry": lambda entry_id: dm.db_read_diary_entry(entry_id, user)` (import `diary_manager as dm`). Adapter:

```python
async def _get_diary_entry(args, scope, fns):
    entry_id = args["entryId"]
    entry = fns["get_diary_entry"](entry_id)
    if not entry:
        return f"Diary entry {entry_id} was not found."
    if not _entry_in_scope(entry, scope):
        return "That diary entry is outside the selected client/project scope."
    content = entry.get("content") or ""
    try:
        body, _, stop = _slice_window(content, args.get("from"), args.get("to"))
    except ValueError as exc:
        return str(exc)
    return _format_record_read(entry, body, stop, len(content))
```

`CHAT_TOOLS` entry mirroring Task 1's, with `entryId` required and the description "Read one diary entry by id: content and metadata as Markdown. Long content is windowed with from/to character offsets."

- [ ] **Step 5: Run to verify they pass**

Run: `cd mem-mcp && MEM_REGISTRATION_ENABLED= /data/opt/mem-mcp/.venv/bin/python3 -m unittest tests.test_chat -v`
Expected: PASS. Also run `python -m py_compile mem-mcp/src/mem_mcp/domain/diary_manager.py mem-mcp/src/mem_mcp/api/chat_manager.py`.

- [ ] **Step 6: Commit**

```bash
git add mem-mcp/src/mem_mcp/domain/diary_manager.py mem-mcp/src/mem_mcp/api/chat_manager.py mem-mcp/tests/test_chat.py
git commit -m "chat: read a diary entry by id with a content window"
```

---

## Self-review notes

- Spec coverage: two tools (Tasks 1-2), window semantics + metadata-whole + continuation line (both tasks' tests), scope refusal and not-found wording (both), sharing-aware diary read (Task 2), Markdown house style (both), no MCP/endpoint changes (Global Constraints).
- The existing `test_registry_is_exactly_the_six_read_only_tools` changes set membership - that is the feature's contract, not a where-only test edit.
- `_format_record_read` is shared by both tools: Task 1 defines it, Task 2 reuses it - the Interfaces block carries it.
