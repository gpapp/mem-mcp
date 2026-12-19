# Rebuild Note: Single Pass Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make "Rebuild note" reconstruct the whole note from the whole transcript in as few LLM calls as the context allows, without O(N²) history growth, and with answers that fail loudly instead of truncating silently.

**Architecture:** Three independent changes in the live-notes path: (1) size-packed rebuild windows in `live_notes.py`/`live_manager.py` backed by a budget-derived cap; (2) no history carry between rebuild windows plus a single structure repair at the end; (3) a JSON response format, escape-tolerant extraction, and an explicit `num_ctx`. Incremental note jobs keep their current behaviour.

**Tech Stack:** Python 3.11/3.14, stdlib unittest, Neo4j/Qdrant via the mem-mcp managers, Ollama and an OpenAI-compatible endpoint for LLM calls.

**Spec:** `docs/superpowers/specs/2026-12-19-rebuild-note-single-pass-design.md`

## Global Constraints

- Rebuild = note job with `mode == "all"`; incremental = `mode == "unconsumed"`. Only rebuild behaviour changes.
- Audio priority stays absolute: no work while `LIVE_GATE.is_recording(user_id)` is true.
- Never split or drop a segment when packing windows.
- No change to the note JSON contract (`parse_note_json`), the note tools, or the template catalog.
- Reconstruction keeps `SMALL_MODEL`/`SMALL_LLM_URL`; note calls keep `LARGE_MODEL`/`LARGE_LLM_URL`.
- Tests run from `mem-mcp/` as dotted modules (`python3 -m unittest tests.test_live_notes -v`).
- Every changed Python file passes `python3 -m py_compile <file>`.
- `git -c core.whitespace=cr-at-eol diff --check` is clean before each commit.
- Do not touch Docker or the databases directly.

## Review Focus

1. **A transcript larger than one window:** packing must open a second window at the cap without losing or splitting a block. Pinned in Task 1.
2. **A maximal working note:** the reserve must keep at least `LIVE_MIN_NUM_PREDICT` tokens for the answer. Pinned in Task 1.
3. **A server that rejects the JSON schema:** the existing format fallback must retry without it and the job must still succeed. The fallback is already pinned by `tests.test_llm_reliability` (format posted, retried without it, warning logged); Task 3 pins that the note call passes a format at all.
4. **The OpenAI-compatible endpoint returning prose anyway:** the strict parse must raise `LiveNoteError` after the retry, not crash. Pinned in Task 3.
5. **Incremental note jobs:** continuation history and per-window structure repair must be unchanged. Pinned in Task 2.

---

## File Structure

- `mem-mcp/src/mem_mcp/api/live_notes.py` - dependency-light helpers: `segment_windows` option, `rebuild_window_chars`, `build_note_response_format`, escape sanitising in `_json_object`.
- `mem-mcp/src/mem_mcp/api/live_manager.py` - `_refresh_note` windowing/history/re-format, `_call_live_llm` options.
- `mem-mcp/tests/test_live_notes.py` - pure-helper tests.
- `mem-mcp/tests/test_live_transcript.py` - note-job harness tests.
- `docs/live-notes.md`, `docs/critical-config.md` - documentation.

---

### Task 1: Size-packed rebuild windows

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py` (`segment_windows` at 1305-1340; new constant/helper near it)
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (`_refresh_Note` windowing, ~4268-4290)
- Test: `mem-mcp/tests/test_live_notes.py`

**Interfaces:**
- Consumes: `LIVE_WINDOW`, `LIVE_CONTEXT_TOKENS`, `LIVE_MIN_NUM_PREDICT`, `LIVE_PROMPT_CHARS_PER_TOKEN` (live_notes.py:46-49, 63).
- Produces:
  - `segment_windows(segments, window=None, close_on_boundary=True) -> list[list[dict]]`
  - `REBUILD_RESERVE_TOKENS = 8192`
  - `rebuild_window_chars() -> int` = `max(LIVE_WINDOW, int((LIVE_CONTEXT_TOKENS - LIVE_MIN_NUM_PREDICT - REBUILD_RESERVE_TOKENS) * LIVE_PROMPT_CHARS_PER_TOKEN))`

- [ ] **Step 1: Write the failing tests**

In `tests/test_live_notes.py`, add `class SegmentWindowPackingTests(unittest.TestCase)`:

```python
def _segment(self, i, text, boundary=True):
    return {"id": f"s{i}", "text": text, "speaker": "S1",
            "startSec": i, "endSec": i + 1, "segment_boundary": boundary}

def test_boundary_still_closes_by_default(self):
    segments = [self._segment(i, "x" * 100) for i in range(3)]
    self.assertEqual(len(ln.segment_windows(segments, window=1000)), 3)

def test_rebuild_packs_boundary_segments_into_one_window(self):
    segments = [self._segment(i, "x" * 100) for i in range(3)]
    windows = ln.segment_windows(segments, window=1000, close_on_boundary=False)
    self.assertEqual(len(windows), 1)
    self.assertEqual([s["id"] for s in windows[0]], ["s0", "s1", "s2"])

def test_packing_opens_a_second_window_at_the_cap(self):
    segments = [self._segment(i, "x" * 400) for i in range(3)]
    windows = ln.segment_windows(segments, window=1000, close_on_boundary=False)
    self.assertEqual([[s["id"] for s in w] for w in windows],
                     [["s0", "s1"], ["s2"]])

def test_packing_never_splits_a_segment(self):
    segments = [self._segment(0, "x" * 900), self._segment(1, "x" * 900)]
    windows = ln.segment_windows(segments, window=1000, close_on_boundary=False)
    self.assertEqual([[len(w), sum(len(s["text"]) for s in w)] for w in windows],
                     [[1, 900], [1, 900]])

def test_rebuild_window_chars_floors_at_live_window(self):
    with mock.patch.object(ln, "LIVE_CONTEXT_TOKENS", 1000):
        self.assertEqual(ln.rebuild_window_chars(), ln.LIVE_WINDOW)

def test_rebuild_window_chars_reserves_min_predict(self):
    chars = ln.rebuild_window_chars()
    self.assertLessEqual(
        ln.estimate_prompt_tokens(chars) + ln.LIVE_MIN_NUM_PREDICT,
        ln.LIVE_CONTEXT_TOKENS)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_live_notes.SegmentWindowPackingTests -v`
Expected: FAIL - `segment_windows() got an unexpected keyword argument 'close_on_boundary'` and `module 'live_notes' has no attribute 'rebuild_window_chars'`.

- [ ] **Step 3: Implement**

`live_notes.py`: add `close_on_boundary=True` to `segment_windows` and use it where the boundary currently forces a close:

```python
if close_on_boundary and segment.get("segment_boundary"):
    windows.append(current)
    current = []
```

Add next to the constants:

```python
REBUILD_RESERVE_TOKENS = 8192

def rebuild_window_chars():
    """Chars of transcript a rebuild window may carry, from the note budget."""
    room = LIVE_CONTEXT_TOKENS - LIVE_MIN_NUM_PREDICT - REBUILD_RESERVE_TOKENS
    return max(LIVE_WINDOW, int(room * LIVE_PROMPT_CHARS_PER_TOKEN))
```

`live_manager.py` `_refresh_note`: replace the windowing call so a rebuild packs by size and ignores block boundaries:

```python
if rebuilding:
    windows = segment_windows(segments, window=rebuild_window_chars(),
                              close_on_boundary=False)
else:
    windows = segment_windows(segments)
```

(keep the existing general-note single-window shortcut above it unchanged). Import `rebuild_window_chars` from live_notes alongside the other names.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_live_notes -v`
Expected: PASS, whole module green.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_notes.py mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_notes.py
git commit -m "feat(live): pack rebuild note windows by size"
```

---

### Task 2: No history carry and one structure repair per rebuild

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (`_refresh_note`: history append ~4628, re-format call ~4558-4566, start ~4205-4230)
- Test: `mem-mcp/tests/test_live_transcript.py`

**Interfaces:**
- Consumes: Task 1's packed windows; `_history_messages_for_job`, `clear_note_history`, `_reformat_note` as they exist.
- Produces: no new functions - behaviour only.

- [ ] **Step 1: Write the failing tests**

In `tests/test_live_transcript.py` `NoteFromTranscriptTests`, using `_NoteJobHarness`:

```python
def test_rebuild_does_not_carry_window_turns(self):
    # two size-packed windows; the harness records history_seed per call
    harness = _NoteJobHarness(self._two_window_blocks(),
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace(), mode="all")
    self.assertGreaterEqual(len(harness.calls), 2)
    self.assertEqual(harness.calls[1]["history_seed"], [])

def test_rebuild_clears_the_continuation_cache(self):
    harness = _NoteJobHarness(self._two_window_blocks(),
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace(), mode="all")
    self.assertEqual(harness.cleared_history, ["t-1"])

def test_rebuild_reformats_once_after_the_last_window(self):
    harness = _NoteJobHarness(self._two_window_blocks(),
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace(), mode="all")
    self.assertEqual(len(harness.reformats), 1)

def test_incremental_still_carries_history_and_reformats_per_window(self):
    harness = _NoteJobHarness(self._two_window_blocks(unnoted=True))
    harness.run_job(harness.namespace(), mode="unconsumed")
    self.assertTrue(harness.calls[1]["history_seed"])
```

Adapt `_NoteJobHarness` following the file's own conventions: `run_job(namespace)` already exists; add `history_seed` to the fake `call_live_llm` record, a fake `clear_note_history` recording ids in `self.cleared_history`, and a fake `_reformat_note` recording into `self.reformats`. Helpers such as `_two_window_blocks` are yours to write from the existing `block(...)`/`raw(...)` helpers; no assertion may be weakened (R3: adapt the fake, never the assertion).

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_live_transcript.NoteFromTranscriptTests -v`
Expected: FAIL - second window's `history_seed` is non-empty, `cleared_history` is `[]`, and 2 reformats instead of 1.

- [ ] **Step 3: Implement in `_refresh_note`**

- At the start, after `rebuilding` is computed: `if rebuilding: clear_note_history(transcription_id)`.
- Where a window's turn is appended to `history` (~4628): `if not rebuilding: history.append(...)`.
- Where `_reformat_note` is called per window (~4558-4566): `if not rebuilding: ...`; after the window loop and before the job ends: `if rebuilding and note_structure_problem(working_note_text): await _reformat_note(...)` with the same arguments the per-window call used.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_live_transcript tests.test_live_notes -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_transcript.py
git commit -m "fix(live): rebuild note without carrying window history"
```

---

### Task 3: JSON response format, tolerant escapes, explicit num_ctx

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py` (`_json_object` 1004-1027; new `build_note_response_format`)
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (window call ~4513-4523; `_turns` options ~3890)
- Test: `mem-mcp/tests/test_live_notes.py`, `mem-mcp/tests/test_live_transcript.py`

**Interfaces:**
- Consumes: `_call_live_llm(..., response_format=None, ...)` (already exists, live_manager.py:3794); `LIVE_CONTEXT_TOKENS`.
- Produces: `build_note_response_format() -> dict` (JSON schema for `parse_note_json`'s contract).

- [ ] **Step 1: Write the failing tests**

`tests/test_live_notes.py`:

```python
class JsonObjectEscapeTests(unittest.TestCase):
    def test_invalid_escape_is_tolerated(self):
        self.assertEqual(ln._json_object('{"text": "a\\eb"}'), {"text": "a\\eb"})

    def test_truncated_json_still_fails(self):
        with self.assertRaises(ValueError) as caught:
            ln._json_object('{"text": "abc\\')
        self.assertIn("no JSON object", str(caught.exception))

class NoteResponseFormatTests(unittest.TestCase):
    def test_schema_matches_the_note_contract(self):
        schema = ln.build_note_response_format()
        self.assertEqual(schema["type"], "object")
        self.assertEqual(set(schema["required"]) - {"referencedFactIds"},
                         {"title", "text"})
```

`tests/test_live_transcript.py`:

```python
def test_note_window_call_passes_response_format(self):
    harness = _NoteJobHarness([block("b1", 1, 0, "hello", source_ids=["s1"])],
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace())
    self.assertIsNotNone(harness.calls[0]["response_format"])

def test_note_call_requests_the_live_context(self):
    # lifts _call_live_llm with a fake get_llm_response capturing options
    ...
    self.assertEqual(captured["options"]["num_ctx"], ln.LIVE_CONTEXT_TOKENS)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_live_notes.JsonObjectEscapeTests tests.test_live_notes.NoteResponseFormatTests -v`
Expected: FAIL - invalid escape raises `JSONDecodeError`, and `build_note_response_format` is missing.

- [ ] **Step 3: Implement**

`live_notes.py`:

```python
def build_note_response_format():
    """JSON schema for the note answer; mirrors parse_note_json."""
    return {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "text": {"type": "string"},
            "referencedFactIds": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["title", "text"],
    }

def _sanitize_json_escapes(payload):
    """Double a backslash that starts an invalid JSON escape."""
    return re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', payload)
```

In `_json_object`, before each `json.loads(...)` attempt, pass the payload through `_sanitize_json_escapes` (the second, `strict=False` attempt may become redundant - keep it if any test depends on it, otherwise remove it with the test run as evidence).

`live_manager.py`:
- Window call (~4513-4523): add `response_format=build_note_response_format(),` next to `parse=parse_answer`.
- `_turns` (~3890): `options={**sampling, "num_ctx": LIVE_CONTEXT_TOKENS},` (import `LIVE_CONTEXT_TOKENS` if not already imported).

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_live_notes tests.test_live_transcript -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_notes.py mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_notes.py mem-mcp/tests/test_live_transcript.py
git commit -m "fix(live): constrain note answers and pass the live context"
```

---

### Task 4: Documentation and full verification

**Files:**
- Modify: `docs/live-notes.md`
- Modify: `docs/critical-config.md`

- [ ] **Step 1: Update `docs/live-notes.md`**

In the note-update section (anchor on the existing Rebuild bullet): rebuild packs blocks by size into as few windows as the note budget allows (boundaries ignored, blocks never split), does not carry window turns as history, clears the continuation history when it starts, passes a JSON response format, and repairs the note structure once at the end. State that incremental updates still carry history. In the LLM section, note that live calls send `num_ctx = MEM_LIVE_CONTEXT_TOKENS`.

- [ ] **Step 2: Update `docs/critical-config.md`**

In the live-notes knob list, say that `MEM_LIVE_CONTEXT_TOKENS` is both the budgeting assumption and the `num_ctx` the Ollama request asks for, so it must match the served context.

- [ ] **Step 3: Run the full documented suite**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_matching_regressions tests.test_embedding_reliability tests.test_chunking tests.test_cypher_safety tests.test_backup_compression tests.test_people_extraction tests.test_graph_scope tests.test_mobile_layout tests.test_llm_reliability tests.test_env_wiring tests.test_status_monitor tests.test_sessions tests.test_auth_guard tests.test_google_auth tests.test_registration tests.test_vault_migration tests.test_sharing tests.test_share_endpoints tests.test_sharing_readpaths tests.test_live_notes tests.test_live_transcript tests.test_skill_catalogue tests.test_action_items tests.test_briefing tests.test_roster tests.test_model_bench tests.test_decision_log tests.test_timeline tests.test_deliverables tests.test_asr_corrections tests.test_docs_trees`
Expected: `OK`, no failures.

- [ ] **Step 4: Commit**

```bash
git add docs/live-notes.md docs/critical-config.md
git commit -m "docs(live): rebuild packs windows, keeps no history, constrains answers"
```
