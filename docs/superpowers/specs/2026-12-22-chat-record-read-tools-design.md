# Chat record read tools - design

**Intent.** The dashboard chat can search, list and explore, but it cannot open
one record by id. It also cannot read a long record at all: tool results are
capped at 6000 characters (`MAX_TOOL_RESULT_CHARS` in
`mem-mcp/src/mem_mcp/api/chat_manager.py`) and truncated from the end. The model
needs a by-id read of a fact or diary entry's content and metadata, with
`from`/`to` limiters so it can page through long content.

**Approach chosen (user-approved).** Two tools, not one:

- `get_fact(factId, from?, to?)`
- `get_diary_entry(entryId, from?, to?)`

One `read_record(id, …)` was rejected: an id carries no kind, so misses and
wrong-kind errors get muddier. Two tools match the existing per-kind naming.

## Shape

- `from` / `to` are **character offsets into the content** (`text` for a fact,
  `content` for a diary entry). Defaults: `from=0`, `to=from+4000`. Both are
  clamped to `[0, len(content)]`; an inverted window (`to < from`) is an
  error naming the length, while an empty window (`to == from`) renders the
  metadata with an empty body.
- **Metadata is always returned in full** - never sliced by the window.
- The response is **Markdown** (house style): a heading, the content slice, a
  meta line with the id and scope, metadata bullets, and - when content
  remains - an explicit continuation line: total length and the exact next call
  (e.g. `read on with from=4000`). The 6000-char result cap remains a backstop.
- **Scope is enforced** exactly like the existing `get_fact_neighborhood`
  adapter: a fact must be in the selected client/project scope
  (`_root_in_scope`); a diary entry must match the selected client/context
  (`_entry_in_scope`). Out-of-scope answers the existing refusal wording;
  an unknown id answers "not found".
- **Visibility is the existing by-id semantics**: facts go through
  `db_get_fact_by_id` (already sharing-aware). Diary needs a full read helper
  next to `db_get_diary_entry` (which returns identity fields only and stays
  untouched for `diary_save_entry`): one entry's content, name, timestamp,
  parsed metadata and scope names, using the same widen-then-filter sharing
  rule as `db_list_diary_entries`.

## Non-goals

- No new MCP-server tool and no REST endpoint - chat only.
- No change to search/list tools, the 6000-char cap, or the diary write paths.
- No slicing of metadata, no line-based windows (character offsets only).

## Files

- `mem-mcp/src/mem_mcp/api/chat_manager.py` - two `ChatTool` entries, their
  adapters and Markdown formatting; register the diary read in `_tool_functions`.
- `mem-mcp/src/mem_mcp/domain/diary_manager.py` - the full by-id diary read.
- `mem-mcp/tests/test_chat.py` - windowing, full metadata, continuation line,
  scope refusal, not-found, bad window, Markdown shape.
