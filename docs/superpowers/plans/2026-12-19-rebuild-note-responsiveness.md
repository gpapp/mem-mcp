# Rebuild Note Responsiveness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make a long-note rebuild faster and legible: no tool rounds, progress events, a pinned cache-friendly prefix, a skip when the note is already up to date (with a force path), a capped answer size, and a fixed escape-unaware JSON sanitiser.

**Architecture:** Five small changes around the rebuild path: an escape-aware sanitiser in `live_notes.py`; a leaner rebuild window call in `_refresh_note` (no tools, capped `num_predict`, prefix pinned by tests); progress fields on the existing `live_note_job` SSE payload plus one dashboard label; an up-to-date check in `start_note_job` with a `force` flag through the reprocess route and the Rebuild button; documentation and the full suite. Incremental note jobs are behaviourally unchanged.

**Tech Stack:** Python 3.11/3.14, stdlib unittest, Neo4j/Qdrant via the mem-mcp managers, Ollama and an OpenAI-compatible endpoint, vanilla JS in `dashboard.html`.

**Spec:** `docs/superpowers/specs/2026-12-19-rebuild-note-responsiveness-design.md`

## Global Constraints

- Rebuild = note job with `mode == "all"`; incremental = `mode == "unconsumed"`. Only rebuild behaviour changes.
- Audio priority stays absolute: the recording check in `start_note_job` runs before anything else can skip or start a job.
- An already-running job wins over a new request: the running-job check stays before the up-to-date check.
- No change to the note JSON contract, the note tools themselves, or the template catalog.
- `num_ctx` stays caller-side in `live_manager`; note calls keep `LARGE_MODEL`/`LARGE_LLM_URL`, reconstruction keeps `SMALL_MODEL`/`SMALL_LLM_URL`.
- Tests run from `mem-mcp/` as dotted modules (`python3 -m unittest tests.test_live_notes -v`).
- Every changed Python file passes `python3 -m py_compile <file>`.
- `git -c core.whitespace=cr-at-eol diff --check` is clean before each commit.
- Do not touch Docker or the databases directly.

## Review Focus

1. **A note that contains a Windows path or a Markdown escape** (`C:\Users`, `\*`): it must still parse. The previous sanitiser doubled backslashes it should have left alone. Pinned in Task 1.
2. **Two rebuild clicks in a row:** the second must see `up_to_date`, not start a second job or collide with the first. Pinned in Task 4.
3. **A rebuild on a transcription that has no note yet:** it must not skip. Pinned in Task 4.
4. **A rebuild requested while recording:** it must still be refused, even when it would be a no-op skip. Pinned in Task 4.
5. **An incremental note job:** tools, continuation history and per-window repair must be unchanged. Pinned in Tasks 2 and 3.
6. **Progress events from another transcription:** a background rebuild must not paint progress into a tab viewing a different one. Covered by the existing `activeLiveTranscriptionId` guard in `onLiveJobEvent` (dashboard.html:4486); no new pin needed, but the payload must keep carrying `transcriptionId`.

---

## File Structure

- `mem-mcp/src/mem_mcp/api/live_notes.py` - dependency-light helpers: `_sanitize_json_escapes` (escape-aware), `note_predict_cap`.
- `mem-mcp/src/mem_mcp/api/live_manager.py` - `_refresh_note` window call (tools, cap, progress), `_job_public` progress fields, `start_note_job` up-to-date check.
- `mem-mcp/src/mem_mcp/api/gui.py` - `LiveReprocessRequest.force` and the 200 response for an up-to-date job.
- `mem-mcp/templates/dashboard.html` - progress label and the force re-post in `rebuildLiveNote`.
- `mem-mcp/tests/test_live_notes.py` - pure-helper tests.
- `mem-mcp/tests/test_live_transcript.py` - note-job harness tests.
- `docs/live-notes.md`, `docs/critical-config.md`, `docs/features.md` - documentation.

---

### Task 1: Escape-aware JSON sanitiser

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py` (`_sanitize_json_escapes` ~1010-1012, used in `_json_object` ~1031)
- Test: `mem-mcp/tests/test_live_notes.py` (`JsonObjectEscapeTests`)

**Interfaces:**
- Consumes: nothing new.
- Produces: `_sanitize_json_escapes(payload: str) -> str` - leaves valid escapes and even backslash runs untouched, doubles only the last backslash of an odd run when the following character is not a valid escape opener (or is `u` without four hex digits).

- [ ] **Step 1: Write the failing tests**

Add to `JsonObjectEscapeTests` in `tests/test_live_notes.py` (raw strings keep the JSON text exact):

```python
def test_escaped_backslash_before_a_letter_is_kept(self):
    self.assertEqual(ln._json_object(r'{"text": "C:\\Users"}'),
                     {"text": "C:\\Users"})

def test_doubled_backslash_before_markdown_is_kept(self):
    self.assertEqual(ln._json_object(r'{"text": "use \\* for emphasis"}'),
                     {"text": r"use \* for emphasis"})

def test_unicode_escape_without_hex_digits_is_tolerated(self):
    self.assertEqual(ln._json_object(r'{"text": "a \underline b"}'),
                     {"text": r"a \underline b"})
```

Keep the existing invalid-escape and truncation tests untouched.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_live_notes.JsonObjectEscapeTests -v`
Expected: FAIL - the three new tests raise `LiveNoteError: ... not valid JSON: Invalid \escape`.

- [ ] **Step 3: Implement**

Replace the one-line regex with an escape-aware scan (the algorithm the tests do not determine):

```python
def _sanitize_json_escapes(payload):
    """Double a backslash that starts an invalid JSON escape.

    A run of backslashes is pairs of literal backslashes when its length is
    even, so only the last backslash of an odd run can start an escape - and
    it is doubled only when the next character is not a valid escape opener
    (or is a \\u without four hex digits after it).
    """
    hexdigits = set("0123456789abcdefABCDEF")
    out = []
    i, n = 0, len(payload)
    while i < n:
        if payload[i] != "\\":
            out.append(payload[i])
            i += 1
            continue
        j = i
        while j < n and payload[j] == "\\":
            j += 1
        run = j - i
        nxt = payload[j] if j < n else ""
        bad = bool(nxt) and run % 2 == 1 and (
            nxt not in '"\\/bfnrt'
            or (nxt == "u" and (len(payload[j + 1:j + 5]) < 4
                               or any(c not in hexdigits
                                      for c in payload[j + 1:j + 5]))))
        out.append("\\" * (run + 1 if bad else run))
        i = j
    return "".join(out)
```

In `_json_object`, pass the extracted object through it before parsing: `payload = _sanitize_json_escapes(text[start:end + 1])`. Keep both `json.loads` attempts (the `strict=False` retry still tolerates raw control characters).

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_live_notes -v`
Expected: PASS, whole module green.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_notes.py mem-mcp/tests/test_live_notes.py
git commit -m "fix(live): sanitise JSON escapes without breaking valid ones"
```

---

### Task 2: Lean rebuild windows - no tools, capped answer, pinned prefix

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py` (`note_predict_cap` next to `rebuild_window_chars` ~69)
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (`_refresh_note` tools ~4549-4550 and call ~4552-4562, budget ~4413-4416/4425-4428)
- Test: `mem-mcp/tests/test_live_notes.py`, `mem-mcp/tests/test_live_transcript.py`

**Interfaces:**
- Consumes: `rebuild_window_chars()` (already exists), the existing `_NoteJobHarness` recordings.
- Produces: `note_predict_cap() -> int` - `int(LIVE_NOTE_MAX_CHARS / LIVE_PROMPT_CHARS_PER_TOKEN) + LIVE_MIN_NUM_PREDICT` (5500 at defaults).

- [ ] **Step 1: Write the failing tests**

`tests/test_live_notes.py`:

```python
def test_note_predict_cap_covers_a_maximal_note(self):
    self.assertGreaterEqual(
        ln.note_predict_cap(),
        ln.estimate_prompt_tokens(ln.LIVE_NOTE_MAX_CHARS) + ln.LIVE_MIN_NUM_PREDICT)
```

`tests/test_live_transcript.py` (in the note-job test class):

```python
def test_rebuild_windows_carry_no_tools(self):
    harness = _NoteJobHarness([block("b1", 1, 0, "hello", source_ids=["s1"])],
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace(), mode="all")
    self.assertTrue(harness.calls)
    self.assertTrue(all(call["tools"] is None for call in harness.calls))

def test_incremental_windows_keep_tools(self):
    harness = _NoteJobHarness([block("b1", 1, 0, "hello", source_ids=["s1"])],
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace())
    self.assertTrue(harness.calls[0]["tools"])

def test_rebuild_windows_share_one_prefix(self):
    harness = _NoteJobHarness(self._two_window_blocks(),
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace(), mode="all")
    self.assertGreaterEqual(len(harness.calls), 2)
    first, second = harness.calls[0], harness.calls[1]
    self.assertEqual(first["system"], second["system"])
    self.assertEqual(first["tools"], second["tools"])

def test_rebuild_window_answer_is_capped(self):
    harness = _NoteJobHarness([block("b1", 1, 0, "hello", source_ids=["s1"])],
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    with mock.patch.object(lm, "note_predict_cap", return_value=1234):
        harness.run_job(harness.namespace(), mode="all")
    self.assertEqual(harness.calls[0]["num_predict"], 1234)
```

Adapt the harness fakes to record `tools`, `system` and `num_predict` (the 4th positional of `_call_live_llm`); never weaken an assertion.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_live_notes tests.test_live_transcript -v`
Expected: FAIL - `note_predict_cap` missing; rebuild calls carry tools; the cap is not applied.

- [ ] **Step 3: Implement**

`live_notes.py`:

```python
def note_predict_cap():
    """Most tokens a note answer needs: a maximal note plus the floor margin."""
    return (int(LIVE_NOTE_MAX_CHARS / LIVE_PROMPT_CHARS_PER_TOKEN)
            + LIVE_MIN_NUM_PREDICT)
```

`live_manager.py`, import `note_predict_cap` from live_notes, then in `_refresh_note`:

```python
# A rebuild is a full rewrite: every tool round re-sends the whole prompt,
# and template selection already ran before the loop. No tools also keeps
# the request prefix (system message, tools) identical across windows so
# the server can reuse its KV cache.
tools = [] if rebuilding else note_tools(
    include_fact_tools=not general_note, include_template_tool=True)
```

and where the budget is passed as `num_predict`:

```python
window_budget = budget["budget"]
if rebuilding:
    window_budget = min(window_budget, note_predict_cap())
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_live_notes tests.test_live_transcript -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_notes.py mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/tests/test_live_notes.py mem-mcp/tests/test_live_transcript.py
git commit -m "perf(live): rebuild windows without tools, with a capped answer"
```

---

### Task 3: Rebuild progress events

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (`_job_public` ~2330-2356, window loop in `_refresh_note`)
- Modify: `mem-mcp/templates/dashboard.html` (`renderLiveJob`)
- Test: `mem-mcp/tests/test_live_transcript.py`

**Interfaces:**
- Consumes: `_announce(job)` (live_manager.py:2367) and the `_NoteJobHarness`.
- Produces: `_job_public(job)` carries `window` (1-based index of the window being processed, 0 when none) and `windows` (total windows in this run); the job dict is announced at each window start.

- [ ] **Step 1: Write the failing tests**

```python
def test_job_public_carries_window_progress(self):
    public = lm._job_public({"window": 2, "windows": 3})
    self.assertEqual((public["window"], public["windows"]), (2, 3))

def test_job_public_defaults_window_progress_to_zero(self):
    public = lm._job_public({})
    self.assertEqual((public["window"], public["windows"]), (0, 0))

def test_rebuild_announces_each_window(self):
    harness = _NoteJobHarness(self._two_window_blocks(),
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace(), mode="all")
    announced = [(e.get("window"), e.get("windows"))
                 for e in harness.job_events if e.get("window")]
    self.assertIn((1, 2), announced)
    self.assertIn((2, 2), announced)
```

Adapt the harness to record `_announce` payloads into `self.job_events`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_live_transcript -v`
Expected: FAIL - `KeyError: 'window'` / empty `job_events`.

- [ ] **Step 3: Implement**

- `_job_public`: add `"window": int(job.get("window") or 0),` and `"windows": int(job.get("windows") or 0),`.
- `_refresh_note`, at the top of the window loop: `job["window"] = window_index + 1`, `job["windows"] = len(windows)`, then `_announce(job)`.
- `dashboard.html`, in `renderLiveJob`: where the running phase label is rendered, append the window counter when `job.window && job.windows > 1`, e.g. `' · window ' + job.window + '/' + job.windows`. Keep it inside the existing label-building expression; no new DOM nodes.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_live_transcript -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/templates/dashboard.html mem-mcp/tests/test_live_transcript.py
git commit -m "feat(live): show rebuild progress per window"
```

---

### Task 4: Skip up-to-date rebuilds, with a force path

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (`start_note_job` 2582-2660)
- Modify: `mem-mcp/src/mem_mcp/api/gui.py` (`LiveReprocessRequest` 3205, reprocess route 3783-3825)
- Modify: `mem-mcp/templates/dashboard.html` (`rebuildLiveNote` 4878-4917)
- Test: `mem-mcp/tests/test_live_transcript.py`

**Interfaces:**
- Consumes: `db_list_transcript_blocks` blocks carrying `notedRevision`/`modifiedRevision` (the selector at live_manager.py:1412), `_job_public`.
- Produces: `start_note_job(transcription_id, user_id, mode="unconsumed", force=False)`; a synthetic public job with `status == "up_to_date"`; `LiveReprocessRequest.force: bool = False`; the route answers 200 for an up-to-date job and 202 otherwise.

- [ ] **Step 1: Write the failing tests**

```python
def test_rebuild_skips_when_every_block_is_noted(self):
    harness = _NoteJobHarness(
        [block("b1", 1, 0, "hello", source_ids=["s1"],
               notedRevision=2, modifiedRevision=2)],
        note={"id": "note-1", "name": "Live notes", "text": "Old"})
    job = harness.run_job(harness.namespace(), mode="all")
    self.assertEqual(job["status"], "up_to_date")
    self.assertEqual(harness.calls, [])

def test_forced_rebuild_still_runs(self):
    harness = _NoteJobHarness(
        [block("b1", 1, 0, "hello", source_ids=["s1"],
               notedRevision=2, modifiedRevision=2)],
        note={"id": "note-1", "name": "Live notes", "text": "Old"})
    harness.run_job(harness.namespace(), mode="all", force=True)
    self.assertTrue(harness.calls)

def test_rebuild_with_a_pending_block_runs(self):
    harness = _NoteJobHarness([block("b1", 1, 0, "hello", source_ids=["s1"])],
                              note={"id": "note-1", "name": "Live notes", "text": ""})
    harness.run_job(harness.namespace(), mode="all")
    self.assertTrue(harness.calls)

def test_rebuild_without_a_note_does_not_skip(self):
    harness = _NoteJobHarness(
        [block("b1", 1, 0, "hello", source_ids=["s1"],
               notedRevision=2, modifiedRevision=2)], note=None)
    harness.run_job(harness.namespace(), mode="all")
    self.assertTrue(harness.calls)
```

Adapt the harness so `run_job` accepts `force` and returns `start_note_job`'s result; adapt `block(...)` only if it cannot take the revision overrides.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_live_transcript -v`
Expected: FAIL - `run_job() got an unexpected keyword argument 'force'`; the up-to-date rebuild still calls the model.

- [ ] **Step 3: Implement**

`live_manager.py`, in `start_note_job` (add `force: bool = False`), after `blocks` are loaded:

```python
if (mode == "all" and not force and note and blocks
        and all(int(b.get("notedRevision") or 0)
                == int(b.get("modifiedRevision") or 0) for b in blocks)):
    return _job_public({
        "transcriptionId": transcription_id,
        "userId": user_id,
        "mode": mode,
        "status": "up_to_date",
        "phase": "done",
        "noteId": note["id"],
        "changed": False,
    })
```

`gui.py`: `force: bool = False` on `LiveReprocessRequest`; pass `body.force` to `mem.start_note_job(...)`; after the None check, `if job.get("status") == "up_to_date": return JSONResponse(status_code=200, content={"job": job})`.

`dashboard.html` `rebuildLiveNote`: capture the URL once, post `{mode: 'all'}`, and when `data.job && data.job.status === 'up_to_date'` confirm "The note is already up to date. Rebuild it anyway?" and, if accepted, re-post `{mode: 'all', force: true}` before the existing handling.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_live_transcript -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add mem-mcp/src/mem_mcp/api/live_manager.py mem-mcp/src/mem_mcp/api/gui.py mem-mcp/templates/dashboard.html mem-mcp/tests/test_live_transcript.py
git commit -m "feat(live): skip up-to-date rebuilds unless forced"
```

---

### Task 5: Documentation and full verification

**Files:**
- Modify: `docs/live-notes.md`
- Modify: `docs/features.md`
- Modify: `docs/critical-config.md`

- [ ] **Step 1: Update `docs/live-notes.md`**

In the note-update section: a rebuild runs no tools (template selection happens once before the windows), shows per-window progress, skips when nothing is pending unless forced, and caps its answer at a maximal note; the request prefix is identical across windows so the server can reuse its KV cache.

- [ ] **Step 2: Update `docs/features.md`**

In the feature contract that documents the Rebuild note action (search `docs/features.md` for "Rebuild"): the up-to-date response and the force path.

- [ ] **Step 3: Update `docs/critical-config.md`**

One line: `MEM_LIVE_NOTE_MAX_CHARS` also caps a rebuild window's `num_predict`, so raising it raises the worst-case answer cost.

- [ ] **Step 4: Run the full documented suite**

Run: `cd mem-mcp && python3 -m unittest -v tests.test_matching_regressions tests.test_embedding_reliability tests.test_chunking tests.test_cypher_safety tests.test_backup_compression tests.test_people_extraction tests.test_graph_scope tests.test_mobile_layout tests.test_llm_reliability tests.test_env_wiring tests.test_status_monitor tests.test_sessions tests.test_auth_guard tests.test_google_auth tests.test_registration tests.test_vault_migration tests.test_sharing tests.test_share_endpoints tests.test_sharing_readpaths tests.test_live_notes tests.test_live_transcript tests.test_skill_catalogue tests.test_action_items tests.test_briefing tests.test_roster tests.test_model_bench tests.test_decision_log tests.test_timeline tests.test_deliverables tests.test_asr_corrections tests.test_docs_trees`
Expected: `OK`, no failures.

- [ ] **Step 5: Commit**

```bash
git add docs/live-notes.md docs/features.md docs/critical-config.md
git commit -m "docs(live): rebuild without tools, with progress, skip and cap"
```
